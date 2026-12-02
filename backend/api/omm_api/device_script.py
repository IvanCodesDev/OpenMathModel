"""Execute a locally supplied, content-pinned modeling script and publish its declared outputs."""

from __future__ import annotations

import hashlib
import itertools
import os
import platform
import re
import stat
import struct
import tempfile
import unicodedata
import zipfile
import zlib
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Annotated, Literal

from omm_agent_core.modeling_lanes import LANE_TABLE_SUFFIXES
from omm_agent_tools import device_isolation
from omm_agent_tools.device_cuda_preflight import validate_cuda_target
from omm_agent_tools.device_cuda_task import run_cuda_task
from omm_agent_tools.python_runner import probe_native_cuda
from omm_agent_tools.runners import (
    LANGUAGE_SPECS,
    LanguageProbe,
    ProcessLimits,
    probe_language,
    run_process_tree,
    runner_env,
)
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_serializer, model_validator

from .device_types import (
    CudaCapability,
    FirstRunAssignment,
    IsolatedCudaTarget,
    ReplayAssignment,
    ReplayProgram,
)

MIB = 1024 * 1024
FILE_BYTES = 8 * MIB
TOTAL_BYTES = 32 * MIB
ARCHIVE_BYTES = TOTAL_BYTES + 2 * MIB


class ScriptRuntimeUnavailable(ValueError):
    """Another interpreter or dependency profile may be able to execute this program."""


class FirstRuntimeWithdrawn(ScriptRuntimeUnavailable):
    """The previously advertised isolation runtime can no longer start its interpreter."""


class ReplayCapabilityWithdrawn(ScriptRuntimeUnavailable):
    """An advertised prerequisite disappeared before this replay could start."""


class ReplayProgramWithdrawn(ReplayCapabilityWithdrawn):
    """The operator's current registration no longer grants execution."""


def _missing_dependency(language: str, stderr: str, runtime: LanguageProbe) -> str | None:
    if language == "python":
        match = re.fullmatch(
            r"ModuleNotFoundError: No module named '([A-Za-z0-9_.]+)'",
            stderr.rstrip().rsplit("\n", 1)[-1],
        )
    else:
        match = re.search(
            r"(?:there is no package called\s+|不存在叫)[‘'“\"]([A-Za-z0-9_.]+)[’'”\"]",
            stderr,
        )
    if (
        match
        and match[1] in LANGUAGE_SPECS[language].package_candidates
        and match[1] not in runtime.packages
    ):
        return match[1]
    return None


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
    run_id: str = Field(min_length=1, max_length=64)
    stage_output_id: str = Field(min_length=1, max_length=64)
    stage_version: int = Field(ge=1, le=2**31 - 1)
    code_artifact_id: str = Field(min_length=1, max_length=200)
    lane_id: str | None = Field(default=None, min_length=1, max_length=200)
    outputs: dict[TaskPath, StageOutputPin] = Field(default_factory=dict, max_length=16)
    output_directories: list[TaskPath] = Field(default_factory=list, max_length=16)

    @model_serializer(mode="wrap")
    def serialize_origin(self, handler):
        fields = handler(self)
        if not self.output_directories:
            fields.pop("output_directories", None)
        return fields


class ScriptTask(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal["openmathmodel/script-task/v1", "openmathmodel/script-task/v2"]
    requires_cuda: Literal[True] | None = None
    invocation_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    language: Literal["python", "r", "matlab"]
    script: PinnedFile
    inputs: list[PinnedFile] = Field(max_length=16)
    outputs: list[TaskPath] = Field(max_length=16)
    origin: StageOrigin | None = None
    timeout_seconds: int = Field(default=60, ge=1, le=3600)
    cpu_seconds: int | None = Field(default=None, ge=1, le=3600)
    memory_mib: int | None = Field(default=None, ge=1, le=2**31 - 1)

    @model_validator(mode="after")
    def check_files(self) -> ScriptTask:
        if self.requires_cuda and (
            self.version != "openmathmodel/script-task/v2" or self.language != "python"
        ):
            raise ValueError("Harness 隔离 GPU 任务需要 v2 Python 清单")
        if self.version == "openmathmodel/script-task/v1":
            if self.invocation_id is not None or not self.outputs:
                raise ValueError("v1 任务需要声明输出且不能绑定 Harness 调用")
        elif self.invocation_id is None or self.origin is not None:
            raise ValueError("v2 任务需要独立的 Harness 调用编号且不能绑定已采纳的阶段产物")
        names = [self.script.name, *(f.name for f in self.inputs), *self.outputs, "receipt.json"]
        if len({name.casefold() for name in names}) != len(names):
            raise ValueError("脚本、输入、输出和回执须使用不同的文件名")
        files = {name.casefold() for name in names}
        folders: dict[str, str] = {}
        parents = [parent for name in names for parent in Path(name).parents]
        for name in self.origin.output_directories if self.origin else ():
            directory = Path(name)
            parents.append(directory)
            parents.extend(directory.parents)
        for parent in parents:
            directory_name = parent.as_posix()
            key = directory_name.casefold()
            if key in files or folders.setdefault(key, directory_name) != directory_name:
                raise ValueError("任务文件与目录路径冲突")
        if "/" in self.script.name:
            raise ValueError("脚本须位于任务根目录")
        if self.origin and self.origin.outputs.keys() - set(self.outputs):
            raise ValueError("阶段产物超出声明的输出范围")
        extension = {"python": ".py", "r": ".r", "matlab": ".m"}[self.language]
        if self.language == "matlab" and not re.fullmatch(
            r"[A-Za-z][A-Za-z0-9_]{0,62}\.m", self.script.name
        ):
            raise ValueError("MATLAB 脚本名须为有效标识符并以 .m 结尾")
        if not self.script.name.lower().endswith(extension):
            raise ValueError("脚本扩展名与执行语言不一致")
        return self

    @model_serializer(mode="wrap")
    def serialize_task(self, handler):
        fields = handler(self)
        if self.requires_cuda is None:
            fields.pop("requires_cuda", None)
        # Older releases reconstruct the manifest bytes and compare their digest.
        if self.version == "openmathmodel/script-task/v1":
            fields.pop("invocation_id", None)
        return fields

    def check_output(self, name: str, digest: str) -> None:
        pin = self.origin.outputs.get(name) if self.origin else None
        if pin and pin.sha256 != digest:
            raise ValueError(f"{name} 与已采用阶段产物 {pin.artifact_id} 的 SHA-256 不同")


class OutputFile(PinnedFile):
    size_bytes: int = Field(ge=0, le=FILE_BYTES)


class ScriptEnvironment(BaseModel):
    """Inventory reported by the interpreter used for this execution."""

    model_config = ConfigDict(extra="forbid", strict=True)
    architecture: str = Field(max_length=64)
    package_versions: (
        dict[
            Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,64}$")],
            Annotated[str, Field(min_length=1, max_length=128)],
        ]
        | None
    ) = Field(default=None, max_length=32)
    cuda: CudaCapability | None = None

    @model_validator(mode="after")
    def compatible_torch_builds(self) -> ScriptEnvironment:
        if self.cuda is None:
            return self
        builds = set()
        toolkit = re.fullmatch(r"([0-9]{1,2})\.([0-9]{1,2})(?:\.[0-9]+)?", self.cuda.cuda_version)
        if toolkit:
            builds.add(f"cu{int(toolkit[1])}{int(toolkit[2])}")
        for version in (self.cuda.torch_version, (self.package_versions or {}).get("torch", "")):
            local_version = version.partition("+")[2].lower()
            for tag in re.split(r"[._-]", local_version):
                if tag == "cpu" or re.fullmatch(r"rocm[0-9]*", tag):
                    raise ValueError("CUDA 运行记录与 PyTorch 的 CPU 或 ROCm 构建不一致")
                if re.fullmatch(r"cu[0-9]{2,4}", tag):
                    builds.add(tag)
        if len(builds) > 1:
            raise ValueError("回执中的 PyTorch CUDA 构建版本不一致")
        return self

    @model_serializer(mode="wrap")
    def serialize_environment(self, handler):
        fields = handler(self)
        if self.cuda is None:
            fields.pop("cuda", None)
        return fields

    @classmethod
    def from_probe(cls, probe: LanguageProbe, cuda: dict | None = None) -> ScriptEnvironment:
        versions = probe.package_versions
        return cls(
            architecture=platform.machine(),
            package_versions=None if versions is None else dict(versions),
            cuda=cuda,
        )


class FirstExecution(BaseModel):
    """The paired device's claim about the isolated job that produced these files."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    run_id: str = Field(min_length=1, max_length=64)
    job_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    isolation: Literal["linux-bubblewrap-v1", "linux-podman-cdi-v1"]


def _architecture_matches(previous: str, current: str) -> bool | None:
    # platform.machine() reports different spellings on Windows and Linux.
    aliases = {"amd64": "x86_64", "arm64": "aarch64"}
    left, right = previous.strip().lower(), current.strip().lower()
    if not left or not right:
        return None
    return aliases.get(left, left) == aliases.get(right, right)


class ScriptReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[
        "openmathmodel/script-result/v1",
        "openmathmodel/script-result/v2",
        "openmathmodel/script-result/v3",
        "openmathmodel/script-result/v4",
        "openmathmodel/script-result/v5",
        "openmathmodel/script-result/v6",
    ]
    task_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    task: ScriptTask
    runtime_version: str = Field(min_length=1, max_length=200)
    system: str = Field(min_length=1, max_length=64)
    environment: ScriptEnvironment | None = None
    stdout: str
    stderr: str
    process_resources: dict[str, str | float | int | None] | None
    outputs: list[OutputFile] = Field(max_length=16)
    first_execution: FirstExecution | None = None

    @model_validator(mode="after")
    def check_environment_version(self) -> ScriptReceipt:
        resources = self.process_resources or {}
        harness_cuda = self.version == "openmathmodel/script-result/v5"
        if harness_cuda != bool(self.task.requires_cuda):
            raise ValueError("GPU 回执与任务清单要求不符")
        isolated_cuda = harness_cuda or self.version == "openmathmodel/script-result/v4"
        if isolated_cuda != (resources.get("isolation") == "linux-podman-cdi-v1"):
            raise ValueError("隔离 CUDA 策略与回执版本不符")
        if isolated_cuda:
            _check_first_task(self.task)
            if self.system != "Linux" or not self.environment or not self.environment.cuda:
                raise ValueError("隔离 CUDA 首跑缺少容器内的运行记录")
            if (self.environment.package_versions or {}).get(
                "torch"
            ) != self.environment.cuda.torch_version:
                raise ValueError("CUDA 实测版本与 PyTorch 软件包记录不符")
            validate_cuda_target(resources.get("image"), resources.get("device"))
            for key, ceiling in (
                ("memory_mib_limit", min(2048, self.task.memory_mib or 2048)),
                ("timeout_seconds", min(self.task.timeout_seconds, self.task.cpu_seconds or 300)),
            ):
                limit = resources.get(key)
                if type(limit) is not int or not 1 <= limit <= ceiling:
                    raise ValueError("隔离 CUDA 执行配额与清单不符")
        cpu_policies = {
            "Linux": device_isolation.ISOLATION_PROFILE,
            "Windows": "windows-appcontainer-job-v1",
        }
        cpu_isolated = self.version in (
            "openmathmodel/script-result/v3",
            "openmathmodel/script-result/v6",
        )
        if cpu_isolated != (resources.get("isolation") in cpu_policies.values()):
            raise ValueError("CPU 隔离策略与回执版本不符")
        network = resources.get("network", "denied")
        if network != "denied" and (
            self.version != "openmathmodel/script-result/v6" or network != "operator-enabled"
        ):
            raise ValueError("执行回执的网络策略无效")
        if self.version == "openmathmodel/script-result/v6":
            if (cpu_policies.get(self.system) != resources.get("isolation")
                    or self.task.timeout_seconds > 300 or self.task.language not in ("python", "r")
                    or not self.environment or self.environment.cuda):
                raise ValueError("本地 CPU 隔离回执与运行环境不符")
            for key, ceiling in (
                (
                    "cpu_seconds_limit",
                    min(self.task.cpu_seconds or 300, self.task.timeout_seconds, 300),
                ),
                ("memory_mib_limit", min(self.task.memory_mib or 1024, 1024)),
            ):
                value = resources.get(key)
                if type(value) is not int or not 1 <= value <= ceiling:
                    raise ValueError("本地 CPU 隔离执行配额与清单不符")
            if self.system == "Windows" and (
                resources.get("backend") != "windows_job"
                or resources.get("cpu_limit_seconds") != resources["cpu_seconds_limit"]
                or resources.get("memory_limit_mib") != resources["memory_mib_limit"]
            ):
                raise ValueError("Windows 隔离回执缺少 Job Object 实测配额")
        if (self.version != "openmathmodel/script-result/v1") != (self.environment is not None):
            raise ValueError("执行环境记录与回执版本不符")
        if (harness_cuda or self.version == "openmathmodel/script-result/v3") != (
            self.first_execution is not None
        ):
            raise ValueError("首次执行记录与回执版本不符")
        if (
            self.environment
            and self.environment.cuda
            and ((self.first_execution and not harness_cuda) or self.task.language != "python")
        ):
            raise ValueError("CUDA 环境记录需要原生 Python 或 CDI 隔离 Python 任务")
        if self.task.version == "openmathmodel/script-task/v2":
            if self.first_execution is None:
                raise ValueError("Harness 设备任务需要首次执行隔离记录")
            if self.environment is None or self.environment.package_versions is None:
                raise ValueError("Harness 设备任务需要隔离解释器的软件包版本记录")
        if self.first_execution:
            _check_first_task(self.task)
            if self.system != "Linux" or (self.process_resources or {}).get("isolation") != (
                self.first_execution.isolation
            ):
                raise ValueError("首次执行缺少对应的隔离运行环境记录")
        if self.environment and self.environment.package_versions:
            packages = LANGUAGE_SPECS[self.task.language].package_candidates
            if self.environment.package_versions.keys() - set(packages):
                raise ValueError("执行回执包含探测范围以外的软件包")
        return self

    def compare_environment(self, replay: ScriptReceipt) -> dict:
        return replay.compare_with_recorded(self.system, self.runtime_version, self.environment)

    def compare_with_recorded(
        self, system: str, runtime_version: str, previous: ScriptEnvironment | None
    ) -> dict:
        """Compare measured facts from the original execution with this replay."""
        current = self.environment
        packages = None
        if (
            previous
            and current
            and previous.package_versions is not None
            and current.package_versions is not None
        ):
            before, after = previous.package_versions, current.package_versions
            packages = {
                key: {"recorded": before.get(key), "replayed": after.get(key)}
                for key in sorted(before.keys() | after.keys())
                if before.get(key) != after.get(key)
            }
        return {
            "system_matches": system == self.system,
            "runtime_version_matches": runtime_version == self.runtime_version,
            "architecture_matches": _architecture_matches(
                previous.architecture, current.architecture
            )
            if previous and current
            else None,
            "package_version_changes": packages,
            "cuda_matches": previous.cuda == current.cuda
            if previous and current and previous.cuda and current.cuda
            else None,
        }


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
    if suffix not in (".py", ".r", ".m"):
        raise ValueError("脚本须为 .py、.R 或 .m")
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
        language={".py": "python", ".r": "r", ".m": "matlab"}[suffix],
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


def _check_bundle_names(task: ScriptTask) -> None:
    if any(
        n.split("/")[0].casefold() == "task.json"
        for n in [
            task.script.name,
            *(f.name for f in task.inputs),
            *task.outputs,
        ]
    ):
        raise ValueError("task.json 已由任务清单占用")


def bundle_task(manifest: Path, destination: Path) -> None:
    """Export only the verified files needed to execute this manifest elsewhere."""
    if destination.suffix.lower() != ".zip":
        raise ValueError("设备任务包需要 .zip 扩展名")
    raw = _read_file(manifest, 64 * 1024)
    task = ScriptTask.model_validate_json(raw)
    _check_bundle_names(task)
    with (
        _publish_new(destination) as temporary,
        zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        for name, data in itertools.chain([("task.json", raw)], _sources(task, manifest.parent)):
            info = zipfile.ZipInfo(name)  # Same manifest and files produce the same download.
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)


def _effective_limit(requested: int | None, key: str) -> int | None:
    configured = os.getenv(key)
    if configured is None:
        return requested
    maximum = int(configured)
    if maximum <= 0:
        raise ValueError(f"{key} 必须为正整数")
    return maximum if requested is None else min(requested, maximum)


def execute_local_task(
    manifest: Path, destination: Path, *, cuda_image: str | None = None, cuda_device: str = "0",
    isolated: bool = False,
    allow_network: bool = False,
) -> ScriptReceipt:
    with _local_manifest(manifest) as path:
        if allow_network and not isolated:
            raise ValueError("单独网络授权仅适用于本机隔离任务")
        if isolated and cuda_image is not None:
            raise ValueError("请选择一种隔离执行方式")
        if cuda_image is not None:
            return _execute_cuda_manifest(path, destination, cuda_image, cuda_device)
        return _execute_manifest(
            path,
            destination,
            isolated=isolated,
            observe_native_cuda=not isolated,
            allow_network=allow_network,
        )


def _execute_cuda_manifest(
    path: Path,
    destination: Path,
    image: str,
    device: str,
    *,
    first_execution: FirstExecution | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> ScriptReceipt:
    if destination.suffix.lower() != ".zip" or destination.exists():
        raise ValueError("请选择一个尚不存在的 .zip 结果文件")
    raw = _read_file(path, 64 * 1024)
    task = ScriptTask.model_validate_json(raw)
    if task.language != "python" or (
        task.version == "openmathmodel/script-task/v2"
        and not (task.requires_cuda and first_execution)
    ):
        raise ValueError("隔离 CUDA 首跑需要本地 Python 任务或具有 GPU 租约的 Harness 任务")
    _check_first_task(task)
    cpu = _effective_limit(task.cpu_seconds, "OMM_SANDBOX_CPU_SECONDS")
    timeout = min(task.timeout_seconds, cpu or task.timeout_seconds)
    memory = min(2048, _effective_limit(task.memory_mib, "OMM_SANDBOX_MEMORY_MIB") or 2048)
    version, arch, facts, process, files = run_cuda_task(
        image=image,
        device=device,
        sources=dict(_sources(task, path.parent)),
        script=task.script.name,
        outputs=task.outputs,
        timeout_s=timeout,
        memory_mib=memory,
        file_limit=FILE_BYTES,
        total_limit=TOTAL_BYTES,
        should_stop=should_stop,
    )
    receipt = ScriptReceipt(
        version="openmathmodel/script-result/v5"
        if first_execution
        else "openmathmodel/script-result/v4",
        first_execution=first_execution,
        task_sha256=hashlib.sha256(raw).hexdigest(),
        task=task,
        runtime_version=version,
        system="Linux",
        environment=ScriptEnvironment(
            architecture=arch, cuda=facts, package_versions={"torch": facts["torch_version"]}
        ),
        stdout=process.stdout,
        stderr=process.stderr,
        outputs=[],
        process_resources={
            "isolation": "linux-podman-cdi-v1",
            "image": image,
            "device": device,
            "timeout_seconds": timeout,
            "memory_mib_limit": memory,
        },
    )
    _publish_script_result(destination, receipt, lambda name, limit: files[name])
    return receipt


def registered_programs(directory: Path) -> list[ReplayProgram]:
    """Advertise only source bytes explicitly installed by the device operator."""
    meta = directory.lstat()
    if not stat.S_ISDIR(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & 0x400:
        raise ValueError("复算程序目录必须是本机普通目录")
    programs = []
    for path in directory.iterdir():
        suffix = path.suffix.lower()
        if suffix not in (".py", ".r", ".m"):
            continue
        if len(programs) >= 64:
            raise ValueError("一个设备最多登记 64 个复算脚本")
        data = _read_file(path, MIB)
        programs.append(
            ReplayProgram(
                language={".py": "python", ".r": "r", ".m": "matlab"}[suffix],
                code_sha256=hashlib.sha256(data).hexdigest(),
            )
        )
    return sorted(set(programs), key=lambda p: (p.language, p.code_sha256))


def execute_registered_replay(
    bundle: Path,
    destination: Path,
    assignment: ReplayAssignment,
    directory: Path,
    should_stop: Callable[[], bool],
) -> ScriptReceipt:
    with _local_manifest(bundle) as manifest:
        task = ScriptTask.model_validate_json(_read_file(manifest, 64 * 1024))
        program = ReplayProgram(language=task.language, code_sha256=task.script.sha256)
        if program.language != assignment.language or program.code_sha256 != assignment.code_sha256:
            raise ValueError("任务脚本与领取记录不一致")
        try:
            current = registered_programs(directory)
        except (OSError, ValueError) as exc:
            raise ReplayProgramWithdrawn("无法读取本机当前登记的复算程序") from exc
        if program not in current:
            raise ReplayProgramWithdrawn("本机登记的复算程序已移除或变更")
        origin = task.origin
        if (
            origin is None
            or origin.run_id != assignment.run_id
            or origin.stage_output_id != assignment.stage_output_id
            or origin.stage_version != assignment.stage_version
            or origin.lane_id != assignment.lane_id
            or origin.outputs.keys() != set(task.outputs)
        ):
            raise ValueError("任务包与领取的实验版本、分支或产物清单不一致")
        if (
            task.timeout_seconds > 300
            or task.script.name
            != (
                {"python": "experiment.py", "r": "experiment.R", "matlab": "experiment.m"}[
                    task.language
                ]
            )
        ):
            raise ValueError("自动复算任务的脚本名或时限不符合约定")
        if any(
            not f.name.startswith("data/") or Path(f.name).suffix.lower() not in LANE_TABLE_SUFFIXES
            for f in task.inputs
        ):
            raise ValueError("自动复算只接收 data 目录内的 CSV、TSV、XLSX 和 JSON 数据")
        if should_stop():
            raise ValueError("设备复算已停止")
        return _execute_manifest(
            manifest,
            destination,
            should_stop,
            observe_native_cuda=bool(assignment.cuda_evidence),
            requires_cuda=bool(assignment.requires_cuda),
        )


def _check_first_task(task: ScriptTask) -> None:
    if task.language not in ("python", "r"):
        raise ValueError("该隔离首跑执行器只支持 Python 和 R")
    if task.origin is not None:
        raise ValueError("首次执行任务不能绑定已采用的阶段产物")
    if task.script.name != {"python": "experiment.py", "r": "experiment.R"}[task.language]:
        raise ValueError("首次执行需要标准实验脚本名称")
    if task.timeout_seconds > 300:
        raise ValueError("首次执行的时限最多为 300 秒")
    roots = ("data/",)
    if task.version == "openmathmodel/script-task/v2":
        roots = ("data/", "cleaned/", "lane-inputs/")
    if any(
        not pin.name.startswith(roots) or Path(pin.name).suffix.lower() not in LANE_TABLE_SUFFIXES
        for pin in task.inputs
    ):
        raise ValueError(f"首次执行只接收 {'、'.join(roots)} 中的 CSV、TSV、XLSX 和 JSON 数据")


@contextmanager
def _first_manifest(bundle: Path) -> Iterator[tuple[Path, ScriptTask, str]]:
    if bundle.suffix.lower() != ".zip":
        raise ValueError("首次执行需要一个 .zip 任务包")
    with _local_manifest(bundle) as manifest:
        raw = _read_file(manifest, 64 * 1024)
        task = ScriptTask.model_validate_json(raw)
        _check_first_task(task)
        yield manifest, task, hashlib.sha256(raw).hexdigest()


def inspect_first_run(bundle: Path) -> tuple[ScriptTask, str]:
    """Verify all sources and pin the exact task.json bytes before enqueueing."""
    with _first_manifest(bundle) as (_, task, digest):
        return task, digest


def execute_first_run(
    bundle: Path,
    destination: Path,
    assignment: FirstRunAssignment,
    should_stop: Callable[[], bool],
) -> ScriptReceipt:
    with _first_manifest(bundle) as (manifest, task, digest):
        if (
            digest != assignment.task_sha256
            or task.script.sha256 != assignment.code_sha256
            or task.language != assignment.language
            or assignment.isolation
            != ("linux-podman-cdi-v1" if task.requires_cuda else device_isolation.ISOLATION_PROFILE)
            or bool(task.requires_cuda) != bool(assignment.cuda_target)
        ):
            raise ValueError("首次执行任务包与领取记录不一致")
        evidence = FirstExecution(
            run_id=assignment.run_id, job_id=assignment.id, isolation=assignment.isolation
        )
        if target := assignment.cuda_target:
            return _execute_cuda_manifest(
                manifest,
                destination,
                target.image,
                target.device,
                first_execution=evidence,
                should_stop=should_stop,
            )
        return _execute_manifest(manifest, destination, should_stop, first_execution=evidence)


def verify_first_run(
    bundle: Path,
    result: Path,
    *,
    job_id: str,
    run_id: str,
    cuda_target: IsolatedCudaTarget | None = None,
) -> ScriptReceipt:
    """Check the device's job association and file hashes without executing uploaded code."""
    with _first_manifest(bundle) as (manifest, _, _):
        receipt = _verify_manifest(manifest, result)
        expected = FirstExecution(
            run_id=run_id,
            job_id=job_id,
            isolation="linux-podman-cdi-v1" if cuda_target else device_isolation.ISOLATION_PROFILE,
        )
        if cuda_target and any(
            (receipt.process_resources or {}).get(key) != value
            for key, value in cuda_target.model_dump().items()
        ):
            raise ValueError("结果包的 GPU 镜像或设备与租约不一致")
        if receipt.first_execution != expected:
            raise ValueError("结果包缺少本次设备首次执行的隔离记录")
        return receipt


class CompletedFirstRun(BaseModel):
    """Fields used from the owner's job-status response, including older CPU jobs."""

    model_config = ConfigDict(strict=True)
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    run_id: str = Field(min_length=1, max_length=64)
    device_id: str = Field(min_length=1, max_length=64)
    status: Literal["completed"]
    task_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    code_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    result_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    requires_cuda: bool = False
    cuda_target: IsolatedCudaTarget | None = None

    @model_validator(mode="after")
    def check_target(self) -> CompletedFirstRun:
        if self.requires_cuda != (self.cuda_target is not None):
            raise ValueError("GPU 首跑记录必须包含首次领取时绑定的镜像与设备")
        return self


def verify_recorded_first_run(
    bundle: Path, result: Path, record_path: Path
) -> tuple[CompletedFirstRun, ScriptReceipt]:
    """Check the exact downloaded bytes against the owner's completed job without running code."""
    record = CompletedFirstRun.model_validate_json(_read_file(record_path, 64 * 1024))
    data = _read_file(result, ARCHIVE_BYTES)
    if hashlib.sha256(data).hexdigest() != record.result_sha256:
        raise ValueError("下载的结果 ZIP 与作业登记的 SHA-256 不一致")
    # Keep the bytes whose hash was checked stable throughout receipt verification.
    with tempfile.TemporaryDirectory(prefix="omm-first-verify-") as scratch:
        snapshot = Path(scratch) / "result.zip"
        snapshot.write_bytes(data)
        receipt = verify_first_run(
            bundle, snapshot, run_id=record.run_id, job_id=record.id, cuda_target=record.cuda_target
        )
    if (
        receipt.task_sha256 != record.task_sha256
        or receipt.task.script.sha256 != record.code_sha256
    ):
        raise ValueError("任务清单或实验脚本与作业登记的 SHA-256 不一致")
    return record, receipt


def _observe_replay_cuda(
    executable: str, should_stop: Callable[[], bool] | None,
) -> dict | None:
    if should_stop and should_stop():
        raise ValueError("设备复算已停止")
    cuda = probe_native_cuda(executable)
    if should_stop and should_stop():
        raise ValueError("设备复算已停止")
    return cuda


def _execute_manifest(
    manifest: Path,
    destination: Path,
    should_stop: Callable[[], bool] | None = None,
    *,
    first_execution: FirstExecution | None = None,
    isolated: bool = False,
    allow_network: bool = False,
    observe_native_cuda: bool = False,
    requires_cuda: bool = False,
) -> ScriptReceipt:
    if destination.suffix.lower() != ".zip" or destination.exists():
        raise ValueError("请选择一个尚不存在的 .zip 结果文件")
    raw = _read_file(manifest, 64 * 1024)
    task = ScriptTask.model_validate_json(raw)
    if task.requires_cuda:
        raise ValueError("GPU 任务需要在指定 CDI 容器内执行")
    if task.version == "openmathmodel/script-task/v2" and first_execution is None:
        raise ValueError("Harness 设备任务需要通过首次执行租约在隔离环境中运行")
    spec = LANGUAGE_SPECS[task.language]
    if allow_network and (not isolated or first_execution is not None):
        raise ValueError("配对设备首跑及复算不能授权联网")
    isolation_backend = device_isolation
    if isolated and first_execution is None and platform.system() == "Windows":
        from omm_agent_tools import windows_local_isolation as isolation_backend
    isolated = isolated or first_execution is not None
    if isolated:
        if should_stop and should_stop():
            raise ValueError("设备执行已停止")
        if first_execution:
            _check_first_task(task)
        elif task.language not in ("python", "r") or task.timeout_seconds > 300:
            raise ValueError("本地隔离执行支持不超过 300 秒的 Python 或 R 任务")
        runtime = isolation_backend.probe_isolated_language(task.language, should_stop=should_stop)
        if should_stop and should_stop():
            raise ValueError("设备执行已停止")
    else:
        runtime = probe_language(spec)
    if not runtime.available or runtime.executable is None or runtime.version is None:
        if first_execution:
            raise FirstRuntimeWithdrawn(runtime.detail)
        raise ScriptRuntimeUnavailable(runtime.detail)
    cuda = None
    if (
        (observe_native_cuda or requires_cuda)
        and not isolated
        and task.language == "python"
        and "torch" in runtime.packages
    ):
        cuda = _observe_replay_cuda(runtime.executable, should_stop)
    if requires_cuda and cuda is None:
        raise ReplayCapabilityWithdrawn(
            "本次复算要求原生 Python CUDA 环境。请检查 NVIDIA 驱动并通过 "
            "OMM_DEVICE_SCIENCE=cuda 配置安装 PyTorch 后重新运行设备自检。"
        )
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
        if isolated:
            if should_stop and should_stop():
                raise ValueError("设备执行已停止")
            try:
                done = isolation_backend.run_isolated_script(
                    task.language,
                    work=work,
                    script=task.script.name,
                    inputs=[item.name for item in task.inputs],
                    outputs=task.outputs,
                    timeout_s=task.timeout_seconds,
                    should_stop=should_stop,
                    **({"allow_network": True} if allow_network else {}),
                    process_limits=ProcessLimits(
                        min(limits.cpu_seconds or task.timeout_seconds, task.timeout_seconds),
                        min(limits.memory_mib or 1024, 1024),
                    ),
                )
            except device_isolation.IsolationUnavailable as exc:
                if should_stop and should_stop():
                    raise ValueError("设备执行已停止") from exc
                # An individual script can exceed limits even while the runtime is healthy.
                check = isolation_backend.probe_isolated_language(
                    task.language, should_stop=should_stop,
                )
                if should_stop and should_stop():
                    raise ValueError("设备执行已停止") from exc
                if first_execution and not check.available:
                    raise FirstRuntimeWithdrawn(check.detail) from exc
                raise ScriptRuntimeUnavailable(str(exc)) from exc
        else:
            if task.origin:
                for directory in task.origin.output_directories:
                    (work / directory).mkdir(parents=True, exist_ok=True)
            done = run_process_tree(
                spec.command(runtime.executable, str(work / task.script.name), cwd=work),
                cwd=str(work),
                env=runner_env(spec),
                timeout_s=task.timeout_seconds,
                should_stop=should_stop,
                output_limit=32 * 1024,
                process_limits=limits,
            )
        if done.stopped:
            raise ValueError("设备执行已停止" if first_execution else "设备复算已停止")
        if (
            requires_cuda
            and done.returncode != 0
            and _observe_replay_cuda(runtime.executable, should_stop) is None
        ):
            raise ReplayCapabilityWithdrawn("脚本退出后本机 CUDA 张量复查失败。设备需要重新自检。")
        if done.timed_out:
            raise ValueError(f"{spec.label} 运行超过 {task.timeout_seconds} 秒")
        if done.returncode != 0:
            missing = _missing_dependency(task.language, done.stderr, runtime)
            if missing and first_execution:
                raise ScriptRuntimeUnavailable(f"隔离环境的 {spec.label} 解释器缺少 {missing} 包")
            if task.language == "python" and missing == "torch":
                raise ScriptRuntimeUnavailable(
                    "当前 Python 解释器缺少 torch。在平台包中设置 OMM_DEVICE_SCIENCE=cuda 安装 "
                    "CUDA 版 PyTorch 后重新运行本机复算。"
                )
            if task.language == "python" and missing in (
                "numpy",
                "pandas",
                "scipy",
                "sklearn",
                "matplotlib",
            ):
                raise ScriptRuntimeUnavailable(
                    f"执行器缺少 {missing}。在平台包中设置 OMM_DEVICE_SCIENCE=1，"
                    "通用包使用 uv run --locked --extra science，再运行此任务。"
                )
            if missing:
                raise ScriptRuntimeUnavailable(f"当前 {spec.label} 解释器缺少 {missing} 包")
            raise ValueError(f"{spec.label} 退出码 {done.returncode}。{done.stderr[-2000:]}")

        receipt = ScriptReceipt(
            version=(
                "openmathmodel/script-result/v3"
                if first_execution
                else "openmathmodel/script-result/v6"
                if isolated
                else "openmathmodel/script-result/v2"
            ),
            task_sha256=hashlib.sha256(raw).hexdigest(),
            task=task,
            runtime_version=runtime.version,
            system=platform.system(),
            environment=ScriptEnvironment.from_probe(runtime, cuda),
            stdout=done.stdout,
            stderr=done.stderr,
            process_resources=done.resources,
            outputs=[],
            first_execution=first_execution,
        )
        _publish_script_result(destination, receipt, lambda name, limit: _read_file(
            _member_path(work, name), limit))
    return receipt


def _publish_script_result(
    destination: Path, receipt: ScriptReceipt, read_output: Callable[[str, int], bytes]
) -> None:
    with (
        _publish_new(destination) as temporary,
        zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive,
    ):
        remaining = TOTAL_BYTES
        for name in receipt.task.outputs:
            limit = min(FILE_BYTES, remaining)
            data = read_output(name, limit)
            if len(data) > limit:
                raise ValueError("任务输出超过文件大小限制")
            remaining -= len(data)
            digest = hashlib.sha256(data).hexdigest()
            receipt.task.check_output(name, digest)
            archive.writestr(name, data)
            receipt.outputs.append(OutputFile(name=name, size_bytes=len(data), sha256=digest))
        excluded = set() if receipt.first_execution else {"first_execution"}
        archive.writestr("receipt.json", receipt.model_dump_json(exclude=excluded).encode())


@contextmanager
def _open_bounded_archive(path: Path, member_counts: Collection[int]) -> Iterator[zipfile.ZipFile]:
    # The writer emits a single-volume ZIP with a standard, un-commented end record.
    # Bound the directory before ZipFile allocates one object per member.
    end = struct.Struct("<4s4H2IH")
    with path.open("rb") as stream:
        length = stream.seek(0, os.SEEK_END)
        if not end.size <= length <= ARCHIVE_BYTES:
            raise ValueError("ZIP 文件大小不符")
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
            or count not in member_counts
            or size > 64 * 1024
            or offset + size != length - end.size
        ):
            raise ValueError("ZIP 目录与任务不符")
        try:
            with zipfile.ZipFile(stream) as archive:
                if len(archive.infolist()) != count:
                    raise ValueError("ZIP 文件数与目录不符")
                yield archive
        except (zipfile.BadZipFile, RuntimeError, EOFError, zlib.error, struct.error) as exc:
            raise ValueError("ZIP 格式或校验无效") from exc


def _read_member(archive: zipfile.ZipFile, name: str, limit: int) -> bytes:
    info = archive.getinfo(name)
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise ValueError("ZIP 压缩方式不受支持")
    if info.file_size > limit:
        raise ValueError(f"{name} 超出文件大小限制")
    with archive.open(info) as stream:
        data = stream.read(info.file_size + 1)
    if len(data) != info.file_size:
        raise ValueError(f"{name} 与目录登记的大小不符")
    return data


def read_result_receipt(result: Path) -> ScriptReceipt:
    """Read the device's declaration. The server must independently reconstruct the task."""
    with _open_bounded_archive(result, range(1, 18)) as archive:
        if archive.namelist().count("receipt.json") != 1:
            raise ValueError("结果包需要唯一的 receipt.json")
        return ScriptReceipt.model_validate_json(_read_member(archive, "receipt.json", MIB))


def _unpack_sources(archive: zipfile.ZipFile, folder: Path) -> Path:
    if "task.json" not in archive.namelist():
        raise ValueError("任务包缺少 task.json")
    raw = _read_member(archive, "task.json", 64 * 1024)
    task = ScriptTask.model_validate_json(raw)
    _check_bundle_names(task)
    pins = [task.script, *task.inputs]
    expected = {"task.json", *(pin.name for pin in pins)}
    if len(archive.infolist()) != len(expected) or set(archive.namelist()) != expected:
        raise ValueError("任务包文件清单与任务不一致")
    remaining = TOTAL_BYTES
    for pin in pins:
        is_script = pin.name == task.script.name
        data = _read_member(archive, pin.name, MIB if is_script else min(FILE_BYTES, remaining))
        if hashlib.sha256(data).hexdigest() != pin.sha256:
            raise ValueError(f"{pin.name} 与任务登记的 SHA-256 不符")
        if not is_script:
            remaining -= len(data)
        target = folder / pin.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    manifest = folder / "task.json"
    manifest.write_bytes(raw)
    return manifest


@contextmanager
def _local_manifest(source: Path) -> Iterator[Path]:
    if source.suffix.lower() != ".zip":
        yield source
        return
    with tempfile.TemporaryDirectory(prefix="omm-task-source-") as scratch:
        with _open_bounded_archive(source, range(2, 19)) as archive:
            manifest = _unpack_sources(archive, Path(scratch))
        yield manifest


def verify_local_result(manifest: Path, result: Path, *, replay: bool = False) -> ScriptReceipt:
    """Verify result bytes against the task. Only an explicit replay executes the script."""
    if replay:
        original, _ = replay_local_result(manifest, result)
        return original
    with _local_manifest(manifest) as path:
        return _verify_manifest(path, result)


def _verify_manifest(manifest: Path, result: Path) -> ScriptReceipt:
    raw = _read_file(manifest, 64 * 1024)
    task = ScriptTask.model_validate_json(raw)
    with _open_bounded_archive(result, (len(task.outputs) + 1,)) as archive:
        expected = {*task.outputs, "receipt.json"}
        if len(archive.infolist()) != len(expected) or set(archive.namelist()) != expected:
            raise ValueError("结果包文件清单与任务不一致")
        receipt = ScriptReceipt.model_validate_json(_read_member(archive, "receipt.json", MIB))
        if receipt.task != task or receipt.task_sha256 != hashlib.sha256(raw).hexdigest():
            raise ValueError("结果包对应的任务清单不同")
        if [row.name for row in receipt.outputs] != task.outputs:
            raise ValueError("回执中的输出清单与任务不一致")
        remaining = TOTAL_BYTES
        for row in receipt.outputs:
            size = archive.getinfo(row.name).file_size
            if size != row.size_bytes or size > remaining:
                raise ValueError(f"{row.name} 文件大小与登记不符或超过总量限制")
            data = _read_member(archive, row.name, min(FILE_BYTES, remaining))
            remaining -= size
            if hashlib.sha256(data).hexdigest() != row.sha256:
                raise ValueError(f"{row.name} 与结果回执的 SHA-256 不符")
            task.check_output(row.name, row.sha256)
    return receipt


def replay_local_result(
    manifest: Path, result: Path, *, cuda_image: str | None = None, cuda_device: str | None = None,
    allow_network: bool = False,
) -> tuple[ScriptReceipt, ScriptReceipt]:
    """Return both observed receipts only after the cold run reproduced every file."""
    with _local_manifest(manifest) as path:
        receipt = _verify_manifest(path, result)
        recorded_network = (receipt.process_resources or {}).get("network") == "operator-enabled"
        if recorded_network != allow_network:
            raise ValueError("复算的显式网络授权必须与已核验回执一致")
        with tempfile.TemporaryDirectory(prefix="omm-replay-") as scratch:
            destination = Path(scratch) / "replayed.zip"
            if receipt.version in (
                "openmathmodel/script-result/v4",
                "openmathmodel/script-result/v5",
            ):
                if cuda_image != receipt.process_resources["image"]:
                    raise ValueError("隔离 CUDA 复算需要显式指定原回执的镜像 ID")
                if receipt.first_execution:
                    bound_device = receipt.process_resources["device"]
                    if cuda_device is not None and cuda_device != bound_device:
                        raise ValueError("Harness 复算需要首次领取时绑定的 GPU 设备选择器")
                    cuda_device = bound_device
                repeated = _execute_cuda_manifest(
                    path,
                    destination,
                    cuda_image,
                    "0" if cuda_device is None else cuda_device,
                    first_execution=receipt.first_execution,
                )
            elif cuda_image is not None:
                raise ValueError("该回执未记录隔离 CUDA 首跑")
            else:
                if (
                    receipt.version == "openmathmodel/script-result/v6"
                    and receipt.system != platform.system()
                ):
                    raise ValueError("本地隔离复算需要原回执的操作系统和隔离后端")
                repeated = _execute_manifest(
                    path,
                    destination,
                    first_execution=receipt.first_execution,
                    isolated=receipt.version == "openmathmodel/script-result/v6",
                    allow_network=allow_network,
                    observe_native_cuda=receipt.version in (
                        "openmathmodel/script-result/v1", "openmathmodel/script-result/v2",
                    ),
                )
        if repeated.task_sha256 != receipt.task_sha256:
            raise ValueError("复算期间任务清单发生变化")
        changed = [a.name for a, b in zip(receipt.outputs, repeated.outputs, strict=True) if a != b]
        if changed:
            raise ValueError("复算得到的文件内容不同 " + "、".join(changed))
    return receipt, repeated
