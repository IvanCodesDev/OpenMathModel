"""Execute a locally supplied, content-pinned modeling script and publish its declared outputs."""

import hashlib
import os
import platform
import re
import stat
import struct
import tempfile
import unicodedata
import zipfile
import zlib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal, Self

from omm_agent_tools.runners import (
    LANGUAGE_SPECS,
    ProcessLimits,
    probe_language,
    run_process_tree,
    runner_env,
)
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

MIB = 1024 * 1024
FILE_BYTES = 8 * MIB
TOTAL_BYTES = 32 * MIB


def portable_name(name: str) -> str:
    if (
        not 1 <= len(name) <= 96
        or name.startswith(".")
        or re.search(r'[<>:"/\\|?*\x00-\x1f\x7f]', name)
        or name.endswith((".", " "))
        or len(name.encode("utf-8")) > 255
        or not unicodedata.is_normalized("NFC", name)
        or PureWindowsPath(name).is_reserved()
        or (name.split(".", 1)[0].strip().upper() in {"CON", "AUX", "PRN", "NUL"})
    ):
        raise ValueError("需要一个可移植的文件名")
    return name


def portable_path(name: str) -> str:
    parts = name.split("/")
    if len(parts) > 8 or len(name) > 240:
        raise ValueError("任务文件路径过长")
    for part in parts:
        portable_name(part)
    return name


TaskPath = Annotated[str, AfterValidator(portable_path)]


class PinnedFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: TaskPath
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class StageOutputPin(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    artifact_id: str = Field(min_length=1, max_length=200)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class StageOrigin(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str
    stage_output_id: str
    stage_version: int = Field(ge=1)
    code_artifact_id: str
    lane_id: str | None = None
    outputs: dict[TaskPath, StageOutputPin] = Field(default_factory=dict, max_length=16)


class ScriptTask(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal["openmathmodel/script-task/v1"]
    language: Literal["python", "r"]
    script: PinnedFile
    inputs: list[PinnedFile] = Field(max_length=16)
    outputs: list[TaskPath] = Field(min_length=1, max_length=16)
    origin: StageOrigin | None = None
    timeout_seconds: int = Field(default=60, ge=1, le=3600)
    cpu_seconds: int | None = Field(default=None, ge=1, le=3600)
    memory_mib: int | None = Field(default=None, ge=1, le=2**31 - 1)

    @model_validator(mode="after")
    def check_files(self) -> Self:
        names = [self.script.name, *(f.name for f in self.inputs), *self.outputs, "receipt.json"]
        if len({name.casefold() for name in names}) != len(names):
            raise ValueError("脚本、输入、输出和回执须使用不同的文件名")
        files = {name.casefold() for name in names}
        folders: dict[str, str] = {}
        for name in names:
            for parent in Path(name).parents:
                directory = parent.as_posix()
                key = directory.casefold()
                if key in files or folders.setdefault(key, directory) != directory:
                    raise ValueError("任务文件与目录路径冲突")
        if "/" in self.script.name:
            raise ValueError("脚本须位于任务根目录")
        if self.origin and self.origin.outputs.keys() - set(self.outputs):
            raise ValueError("阶段产物超出声明的输出范围")
        extension = ".py" if self.language == "python" else ".r"
        if not self.script.name.lower().endswith(extension):
            raise ValueError("脚本扩展名与执行语言不一致")
        return self

    def check_output(self, name: str, digest: str) -> None:
        pin = self.origin.outputs.get(name) if self.origin else None
        if pin and pin.sha256 != digest:
            raise ValueError(f"{name} 与已采用阶段产物 {pin.artifact_id} 的 SHA-256 不同")


class OutputFile(PinnedFile):
    size_bytes: int = Field(ge=0, le=FILE_BYTES)


class ScriptReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal["openmathmodel/script-result/v1"] = "openmathmodel/script-result/v1"
    task_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    task: ScriptTask
    runtime_version: str
    system: str
    stdout: str
    stderr: str
    process_resources: dict[str, str | float | int | None] | None
    outputs: list[OutputFile]


def _read_file(path: Path, limit: int) -> bytes:
    meta = path.lstat()
    if not stat.S_ISREG(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"{path.name} 必须是普通文件")
    if meta.st_size > limit:
        raise ValueError(f"{path.name} 超出文件大小限制")
    with path.open("rb") as src:
        if not os.path.samestat(meta, os.fstat(src.fileno())):
            raise ValueError(f"{path.name} 读取期间文件发生变化")
        data = src.read(limit + 1)
    if len(data) != meta.st_size:
        raise ValueError(f"{path.name} 读取期间大小发生变化")
    return data


def _member_path(folder: Path, name: str) -> Path:
    target = folder / portable_path(name)
    for parent in target.parents:
        if parent == folder:
            break
        meta = parent.lstat()
        if not stat.S_ISDIR(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & 0x400:
            raise ValueError(f"{name} 的上级目录不是普通目录")
    return target


@contextmanager
def _publish_new(destination: Path) -> Iterator[Path]:
    if destination.exists():
        raise FileExistsError(f"{destination.name} 已存在")
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as tmp:
        temporary = Path(tmp.name)
    try:
        yield temporary
        # Both operations fail if a concurrent caller has already published the result.
        if os.name == "nt":
            temporary.rename(destination)
        else:
            os.link(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def prepare_local_task(
    manifest: Path,
    script: str,
    inputs: Sequence[str],
    outputs: Sequence[str],
    *,
    timeout_seconds: int = 60,
    cpu_seconds: int | None = None,
    memory_mib: int | None = None,
    origin: StageOrigin | None = None,
) -> ScriptTask:
    """Create the manifest beside the original, operator-selected files."""
    if manifest.suffix.lower() != ".json":
        raise ValueError("任务清单需要 .json 扩展名")
    script = portable_name(script)
    suffix = Path(script).suffix.lower()
    if suffix not in (".py", ".r"):
        raise ValueError("脚本须为 .py 或 .R")
    if len(inputs) > 16 or len(outputs) > 16:
        raise ValueError("最多允许 16 个输入和 16 个输出")
    if manifest.name.casefold() in {
        n.split("/")[0].casefold() for n in [script, *inputs, *outputs]
    }:
        raise ValueError("任务清单与任务文件重名")
    pins = []
    remaining = TOTAL_BYTES
    for name in inputs:
        data = _read_file(_member_path(manifest.parent, name), min(FILE_BYTES, remaining))
        remaining -= len(data)
        pins.append(PinnedFile(name=name, sha256=hashlib.sha256(data).hexdigest()))
    script_bytes = _read_file(manifest.parent / script, MIB)
    task = ScriptTask(
        version="openmathmodel/script-task/v1",
        language="python" if suffix == ".py" else "r",
        script=PinnedFile(name=script, sha256=hashlib.sha256(script_bytes).hexdigest()),
        inputs=pins,
        outputs=list(outputs),
        timeout_seconds=timeout_seconds,
        cpu_seconds=cpu_seconds,
        memory_mib=memory_mib,
        origin=origin,
    )
    with _publish_new(manifest) as temp:
        temp.write_bytes((task.model_dump_json(indent=2) + "\n").encode())
    return task


def _pinned_bytes(folder: Path, pin: PinnedFile, limit: int) -> bytes:
    data = _read_file(_member_path(folder, pin.name), limit)
    if hashlib.sha256(data).hexdigest() != pin.sha256:
        raise ValueError(f"{pin.name} 与任务登记的 SHA-256 不符")
    return data


def _sources(task: ScriptTask, folder: Path) -> Iterator[tuple[str, bytes]]:
    yield task.script.name, _pinned_bytes(folder, task.script, MIB)
    remaining = TOTAL_BYTES
    for pin in task.inputs:
        data = _pinned_bytes(folder, pin, min(FILE_BYTES, remaining))
        remaining -= len(data)
        yield pin.name, data


def bundle_task(manifest: Path, destination: Path) -> None:
    """Export only the verified files needed to execute this manifest elsewhere."""
    if destination.suffix.lower() != ".zip":
        raise ValueError("设备任务包需要 .zip 扩展名")
    raw = _read_file(manifest, 64 * 1024)
    task = ScriptTask.model_validate_json(raw)
    if any(
        n.split("/")[0].casefold() == "task.json"
        for n in [
            task.script.name,
            *(f.name for f in task.inputs),
            *task.outputs,
        ]
    ):
        raise ValueError("task.json 已由任务清单占用")
    with (
        _publish_new(destination) as temporary,
        zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        archive.writestr("task.json", raw)
        for name, data in _sources(task, manifest.parent):
            archive.writestr(name, data)


def _effective_limit(requested: int | None, key: str) -> int | None:
    configured = os.getenv(key)
    if configured is None:
        return requested
    maximum = int(configured)
    if maximum <= 0:
        raise ValueError(f"{key} 必须为正整数")
    return maximum if requested is None else min(requested, maximum)


def execute_local_task(manifest: Path, destination: Path) -> ScriptReceipt:
    if destination.suffix.lower() != ".zip" or destination.exists():
        raise ValueError("请选择一个尚不存在的 .zip 结果文件")
    raw = _read_file(manifest, 64 * 1024)
    task = ScriptTask.model_validate_json(raw)
    spec = LANGUAGE_SPECS[task.language]
    runtime = probe_language(spec)
    if not runtime.available or runtime.executable is None or runtime.version is None:
        raise ValueError(runtime.detail)
    limits = ProcessLimits(
        _effective_limit(task.cpu_seconds, "OMM_SANDBOX_CPU_SECONDS"),
        _effective_limit(task.memory_mib, "OMM_SANDBOX_MEMORY_MIB"),
    )
    with tempfile.TemporaryDirectory(prefix="omm-script-") as scratch:
        work = Path(scratch)
        for name, data in _sources(task, manifest.parent):
            target = work / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        done = run_process_tree(
            spec.command(runtime.executable, str(work / task.script.name)),
            cwd=str(work),
            env=runner_env(spec),
            timeout_s=task.timeout_seconds,
            output_limit=32 * 1024,
            process_limits=limits,
        )
        if done.timed_out:
            raise ValueError(f"{spec.label} 运行超过 {task.timeout_seconds} 秒")
        if done.returncode != 0:
            raise ValueError(f"{spec.label} 退出码 {done.returncode}。{done.stderr[-2000:]}")

        receipt = ScriptReceipt(
            task_sha256=hashlib.sha256(raw).hexdigest(),
            task=task,
            runtime_version=runtime.version,
            system=platform.system(),
            stdout=done.stdout,
            stderr=done.stderr,
            process_resources=done.resources,
            outputs=[],
        )
        with (
            _publish_new(destination) as temporary,
            zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive,
        ):
            remaining = TOTAL_BYTES
            for name in task.outputs:
                data = _read_file(_member_path(work, name), min(FILE_BYTES, remaining))
                remaining -= len(data)
                digest = hashlib.sha256(data).hexdigest()
                task.check_output(name, digest)
                archive.writestr(name, data)
                receipt.outputs.append(OutputFile(name=name, size_bytes=len(data), sha256=digest))
            archive.writestr("receipt.json", receipt.model_dump_json().encode())
    return receipt


@contextmanager
def _open_result_archive(path: Path, member_count: int) -> Iterator[zipfile.ZipFile]:
    # The writer emits a single-volume ZIP with a standard, un-commented end record.
    # Bound the directory before ZipFile allocates one object per member.
    end = struct.Struct("<4s4H2IH")
    with path.open("rb") as stream:
        length = stream.seek(0, os.SEEK_END)
        if not end.size <= length <= TOTAL_BYTES + 2 * MIB:
            raise ValueError("结果包大小不符")
        stream.seek(-end.size, os.SEEK_END)
        mark, disk, start_disk, local_count, count, size, offset, comment = end.unpack(
            stream.read(end.size)
        )
        if (
            mark != b"PK\x05\x06"
            or disk
            or start_disk
            or comment
            or local_count != count
            or count != member_count
            or size > 64 * 1024
            or offset + size != length - end.size
        ):
            raise ValueError("结果包目录与任务不符")
        with zipfile.ZipFile(stream) as archive:
            yield archive


def verify_local_result(manifest: Path, result: Path, *, replay: bool = False) -> ScriptReceipt:
    """Verify membership and bytes without extracting the archive or launching its contents."""
    raw = _read_file(manifest, 64 * 1024)
    task = ScriptTask.model_validate_json(raw)
    try:
        with _open_result_archive(result, len(task.outputs) + 1) as archive:
            expected = {*task.outputs, "receipt.json"}
            if len(archive.infolist()) != len(expected) or set(archive.namelist()) != expected:
                raise ValueError("结果包文件清单与任务不一致")
            if archive.getinfo("receipt.json").file_size > MIB:
                raise ValueError("结果回执超出大小限制")
            receipt = ScriptReceipt.model_validate_json(archive.read("receipt.json"))
            if receipt.task != task or receipt.task_sha256 != hashlib.sha256(raw).hexdigest():
                raise ValueError("结果包对应的任务清单不同")
            if [row.name for row in receipt.outputs] != task.outputs:
                raise ValueError("回执中的输出清单与任务不一致")
            remaining = TOTAL_BYTES
            for row in receipt.outputs:
                size = archive.getinfo(row.name).file_size
                if size != row.size_bytes or size > remaining:
                    raise ValueError(f"{row.name} 文件大小与登记不符或超过总量限制")
                remaining -= size
                if hashlib.sha256(archive.read(row.name)).hexdigest() != row.sha256:
                    raise ValueError(f"{row.name} 与结果回执的 SHA-256 不符")
                task.check_output(row.name, row.sha256)
    except (zipfile.BadZipFile, RuntimeError, EOFError, zlib.error, struct.error) as exc:
        raise ValueError("结果包格式或校验无效") from exc
    if replay:
        with tempfile.TemporaryDirectory(prefix="omm-replay-") as scratch:
            repeated = execute_local_task(manifest, Path(scratch) / "replayed.zip")
        if repeated.task_sha256 != receipt.task_sha256:
            raise ValueError("复算期间任务清单发生变化")
        changed = [a.name for a, b in zip(receipt.outputs, repeated.outputs, strict=True) if a != b]
        if changed:
            raise ValueError("复算得到的文件内容不同 " + "、".join(changed))
    return receipt
