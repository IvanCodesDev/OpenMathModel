"""Opt-in Linux confinement for a new, unregistered device script."""

from __future__ import annotations

import base64
import json
import math
import os
import platform
import stat
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path, PurePosixPath

from .runners import (
    LANGUAGE_SPECS,
    CompletedRun,
    LanguageProbe,
    ProcessLimits,
    _parse_probe_output,
    run_process_tree,
)

ISOLATION_PROFILE = "linux-bubblewrap-v1"
_MIB = 1024 * 1024
_FILE_LIMIT = 8 * _MIB
_TOTAL_LIMIT = 32 * _MIB
_EXECUTABLES = {"python": "/usr/bin/python3", "r": "/usr/lib/R/bin/exec/R"}
_GUEST = Path(__file__).with_name("_device_isolation_guest.py")
_BWRAP = "/usr/bin/bwrap"
_DEFAULT_LIMITS = ProcessLimits()


class IsolationUnavailable(ValueError):  # noqa: N818
    """The device cannot launch a process under the promised policy."""


def _check_runtime(language: str) -> None:
    if language not in _EXECUTABLES:
        raise ValueError("隔离执行只支持 Python 和 R")
    if sys.platform != "linux" or platform.machine().lower() not in {"x86_64", "amd64"}:
        raise IsolationUnavailable("隔离首次执行需要 Linux x86_64 设备")
    for executable in (_BWRAP, "/usr/bin/python3", _EXECUTABLES[language]):
        if not Path(executable).is_file() or not os.access(executable, os.X_OK):
            raise IsolationUnavailable(f"隔离运行时缺少 {executable}")


def _check_members(work: Path, sources: Sequence[str], outputs: Sequence[str]) -> None:
    names = [*sources, *outputs]
    if len(sources) > 17 or len(outputs) > 16 or len(set(names)) != len(names):
        raise ValueError("任务文件清单无效")
    for name in names:
        rel = PurePosixPath(name)
        if (
            not name
            or len(name) > 240
            or rel.is_absolute()
            or rel.as_posix() != name
            or any(part.startswith(".") for part in rel.parts)
            or "\\" in name
            or "\x00" in name
            or name == "."
        ):
            raise ValueError("任务文件须使用相对路径")
        path = work / name
        if path.resolve() != path:
            raise ValueError("任务文件包含符号链接")
        if name in sources and not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("任务输入须为普通文件")
        if name in outputs and path.exists():
            raise ValueError("任务输出须使用新文件名")


def _command(
    language: str,
    work: Path,
    script: str,
    inputs: Sequence[str],
    outputs: Sequence[str],
    cpu: int,
    memory: int,
    *, allow_network: bool = False,
) -> list[str]:
    command = [
        _BWRAP,
        "--unshare-user",
        "--disable-userns",
        "--unshare-pid",
        *([] if allow_network else ["--unshare-net"]),
        "--unshare-ipc",
        "--unshare-uts",
        "--new-session",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--clearenv",
    ]
    if allow_network:
        for config in ("/etc/resolv.conf", "/etc/ssl/certs/ca-certificates.crt"):
            if Path(config).is_file():
                command += ["--ro-bind", config, config]
    # Distribution-owned runtime only. No home, worker venv, installation
    # directory, /run sockets, /proc, or host temp directory enters this namespace.
    python = Path("/usr/bin/python3").resolve()
    command += ["--ro-bind", str(python), "/usr/bin/python3"]
    runtime_dirs = [
        "/usr/lib/x86_64-linux-gnu",
        "/usr/lib64",
        "/usr/lib/python3",
        f"/usr/lib/{python.name}",
        "/usr/share/zoneinfo",
    ]
    if language == "r":
        runtime_dirs += ["/usr/lib/R", "/usr/share/R", "/usr/share/fonts"]
    for directory in runtime_dirs:
        if Path(directory).is_dir():
            command += ["--ro-bind", directory, directory]
    for name in ("lib", "lib64"):
        if Path(f"/usr/{name}").is_dir():
            command += ["--symlink", f"usr/{name}", f"/{name}"]
    # Debian's libblas/liblapack SONAME links pass through /etc/alternatives.
    # Mount only their selected library targets, never the host configuration tree.
    for name in ("libblas.so.3", "liblapack.so.3", "libopenblas.so.0"):
        alternative = Path("/etc/alternatives") / f"{name}-x86_64-linux-gnu"
        target = alternative.resolve()
        if target.is_relative_to("/usr/lib/x86_64-linux-gnu") and target.is_file():
            command += ["--ro-bind", str(target), str(alternative)]
    # A safe R system environment, excluding the operator's site/user profiles.
    renviron = "/usr/lib/R/etc/Renviron.ucf"
    if language == "r" and Path(renviron).is_file():
        command += ["--ro-bind", renviron, "/etc/R/Renviron"]
    for node in ("null", "zero", "urandom", "random"):
        command += ["--dev-bind", f"/dev/{node}", f"/dev/{node}"]
    command += [
        "--ro-bind",
        str(_GUEST),
        "/runner.py",
        "--size",
        str(64 * _MIB),
        "--tmpfs",
        "/work",
        "--size",
        str(32 * _MIB),
        "--tmpfs",
        "/tmp",
    ]
    for name in (script, *inputs):
        command += ["--ro-bind", str(work / name), f"/work/{name}"]
    for directory in sorted({str(PurePosixPath(name).parent) for name in outputs} - {"."}):
        command += ["--dir", f"/work/{directory}"]
    env = {
        "PATH": "/usr/bin",
        "HOME": "/tmp",
        "TMPDIR": "/tmp",
        "LC_ALL": "C.UTF-8",
        "MPLCONFIGDIR": "/tmp/mpl",
        "MPLBACKEND": "Agg",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
    }
    if language == "r":
        env.update(
            R_HOME="/usr/lib/R",
            LD_LIBRARY_PATH="/usr/lib/R/lib",
            R_SHARE_DIR="/usr/share/R/share",
            R_INCLUDE_DIR="/usr/share/R/include",
            R_DOC_DIR="/usr/share/R/doc",
        )
    for key, value in env.items():
        command += ["--setenv", key, value]
    command += [
        "--remount-ro",
        "/",
        "--chdir",
        "/work",
        "--",
        "/usr/bin/python3",
        "-I",
        "-B",
        "/runner.py",
        json.dumps(
            [language, script, list(outputs), cpu, memory, *([True] if allow_network else [])]
        ),
    ]
    return command


def _publish_outputs(work: Path, outputs: Sequence[str], encoded: list[str]) -> None:
    if len(encoded) != len(outputs):
        raise ValueError("隔离执行返回的产物清单不符")
    remaining = _TOTAL_LIMIT
    written: list[Path] = []
    try:
        for name, item in zip(outputs, encoded, strict=True):
            limit = min(_FILE_LIMIT, remaining)
            if not isinstance(item, str) or len(item) > 4 * ((limit + 2) // 3):
                raise ValueError("隔离执行返回的产物超限")
            data = base64.b64decode(item, validate=True)
            if len(data) > limit:
                raise ValueError("隔离执行返回的产物超限")
            remaining -= len(data)
            destination = work / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("xb") as stream:
                written.append(destination)
                stream.write(data)
    except BaseException:
        for path in written:
            path.unlink(missing_ok=True)
        raise


def run_isolated_script(
    language: str,
    *,
    work: Path,
    script: str,
    inputs: Sequence[str],
    outputs: Sequence[str],
    timeout_s: float,
    should_stop: Callable[[], bool] | None = None,
    process_limits: ProcessLimits = _DEFAULT_LIMITS,
    allow_network: bool = False,
) -> CompletedRun:
    """Run a verified, staged task. Export declared output bytes on success."""
    _check_runtime(language)
    if not math.isfinite(timeout_s) or not 0 < timeout_s <= 300:
        raise ValueError("隔离执行时限须在 300 秒以内")
    work = work.resolve(strict=True)
    _check_members(work, [script, *inputs], outputs)
    cpu = min(process_limits.cpu_seconds or math.ceil(timeout_s), 300)
    memory = min(process_limits.memory_mib or 1024, 1024)
    # Base64 plus two JSON-escaped UTF-8 log prefixes.
    output_limit = 4 * ((_TOTAL_LIMIT + 2) // 3) + _MIB
    try:
        result = run_process_tree(
            _command(
                language, work, script, inputs, outputs, cpu, memory, allow_network=allow_network
            ),
            cwd="/",
            env={},
            timeout_s=timeout_s,
            should_stop=should_stop,
            output_limit=output_limit,
        )
    except OSError as error:
        raise IsolationUnavailable(f"无法启动隔离执行器 ({error})") from error
    if result.stopped or result.timed_out:
        return CompletedRun(None, "", result.stderr[-2000:], result.timed_out, result.stopped)
    if result.returncode:
        raise IsolationUnavailable(f"隔离执行器启动或回传失败 ({result.stderr[-2000:]})")
    try:
        report = json.loads(result.stdout)
        code, stdout, stderr, encoded = (
            report[k] for k in ("returncode", "stdout", "stderr", "outputs")
        )
        if (
            type(code) is not int
            or not isinstance(encoded, list)
            or not all(isinstance(log, str) and len(log) <= 33 * 1024 for log in (stdout, stderr))
        ):
            raise ValueError("隔离回传记录无效")
        if code == 0:
            _publish_outputs(work, outputs, encoded)
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError("无法读取隔离执行结果") from error
    return CompletedRun(
        code,
        stdout,
        stderr,
        False,
        resources={
            "isolation": ISOLATION_PROFILE,
            **({"network": "operator-enabled"} if allow_network else {}),
            "cpu_seconds_limit": cpu,
            "memory_mib_limit": memory,
        },
    )


def probe_isolated_language(
    language: str, *, should_stop: Callable[[], bool] | None = None
) -> LanguageProbe:
    """Cold-probe the actual interpreter, mounts, filter and library inventory."""
    try:
        _check_runtime(language)
        spec = LANGUAGE_SPECS[language]
        # R loads package namespaces during discovery, including on a cold device.
        timeout = 90 if language == "r" else 30
        # The existing inventory programs are embedded after -c / -e.
        source = spec.probe_argv[-1]
        with tempfile.TemporaryDirectory(prefix="omm-isolation-probe-") as scratch:
            work = Path(scratch)
            (work / spec.script_name).write_text(source, encoding="utf-8")
            result = run_isolated_script(
                language,
                work=work,
                script=spec.script_name,
                inputs=[],
                outputs=[],
                timeout_s=timeout,
                should_stop=should_stop,
            )
        if result.stopped:
            raise IsolationUnavailable("隔离解释器自检已停止")
        version, packages, versions = _parse_probe_output(result.stdout)
        if result.timed_out:
            raise IsolationUnavailable(f"隔离解释器自检超过 {timeout} 秒")
        if result.returncode != 0 or not version:
            detail = (result.stderr.strip() or result.stdout.strip())[-1000:]
            reason = f"退出码 {result.returncode}" if result.returncode else "未返回解释器版本"
            raise IsolationUnavailable(f"隔离解释器自检失败 ({reason}) {detail}".rstrip())
        return LanguageProbe(
            language,
            True,
            version,
            _EXECUTABLES[language],
            packages,
            ISOLATION_PROFILE,
            tuple(sorted(versions.items())) if versions is not None else None,
        )
    except (ValueError, OSError) as error:
        return LanguageProbe(language, False, None, None, (), str(error))
