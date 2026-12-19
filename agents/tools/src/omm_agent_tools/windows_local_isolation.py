"""Offline CPU tasks in a per-execution Windows AppContainer and bounded Job Object."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from . import _windows_appcontainer as appcontainer
from .runners import (
    LANGUAGE_SPECS,
    LanguageProbe,
    ProcessLimits,
    _parse_probe_output,
    resolve_executable,
    run_process_tree,
)

ISOLATION_PROFILE = "windows-appcontainer-job-v1"
_LAUNCHER = Path(appcontainer.__file__).resolve()


def _acl(path, *args):
    program = Path(os.environ["SYSTEMROOT"]) / "System32" / "icacls.exe"
    result = subprocess.run(
        [str(program), str(path), *args],
        capture_output=True,
        timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise OSError(f"Cannot apply the AppContainer ACL to {path.name} ({result.returncode})")


def _python_runtime(destination):
    # A per-user Python installation is normally inaccessible to AppContainers.
    # Copy only the interpreter and its standard library into a private read-only
    # directory. Never grant access to the installed environment or site-packages.
    source = Path(sys.base_prefix)
    destination.mkdir()
    for path in [source / "python.exe", *source.glob("*.dll")]:
        shutil.copyfile(path, destination / path.name)
    ignore = shutil.ignore_patterns("__pycache__", "site-packages", "tests", "test")
    shutil.copytree(source / "DLLs", destination / "DLLs", ignore=ignore)
    library = destination / "Lib"
    library.mkdir()
    for name in sys.stdlib_module_names:
        module = source / "Lib" / name
        if module.is_dir():
            shutil.copytree(module, library / name, ignore=ignore)
        elif module.with_suffix(".py").is_file():
            shutil.copyfile(module.with_suffix(".py"), (library / name).with_suffix(".py"))
    return str(destination / "python.exe")


def _execute(
    language, work, sources, limits, timeout, should_stop, *, probe=False, allow_network=False
):
    if language not in ("python", "r"):
        raise ValueError("Windows 隔离执行支持 Python 和 R")
    if should_stop and should_stop():
        raise ValueError("设备执行已停止")
    cpu = min(limits.cpu_seconds or timeout, timeout)
    memory = min(limits.memory_mib or 1024, 1024)
    spec = LANGUAGE_SPECS[language]
    with (
        tempfile.TemporaryDirectory(prefix="omm-local-runtime-") as scratch,
        appcontainer.profile(allow_network) as sid,
    ):
        if language == "python":
            binary = _python_runtime(Path(scratch) / "runtime")
            _acl(Path(binary).parent, "/grant", f"*{sid}:(OI)(CI)RX")
        else:
            binary = resolve_executable(spec)
            if not binary:
                raise OSError("未找到本机 Rscript")
        # Inputs were copied and hash-checked by the device controller. Protect
        # them before granting the fresh SID access to create files in the work tree.
        for name in sources:
            _acl(work / name, "/inheritance:d", "/grant:r", f"*{sid}:R")
        _acl(work, "/grant", f"*{sid}:(OI)(CI)M")
        _acl(work, "/setintegritylevel", "(OI)(CI)L")
        temp = Path(scratch) / "temp"
        temp.mkdir()
        _acl(temp, "/grant", f"*{sid}:(OI)(CI)M")
        _acl(temp, "/setintegritylevel", "(OI)(CI)L")
        system = os.environ["SYSTEMROOT"]
        env = {
            "SYSTEMROOT": system,
            "WINDIR": system,
            "TEMP": str(temp),
            "TMP": str(temp),
            "HOME": str(temp),
            "R_USER": str(temp),
            "R_LIBS_USER": str(temp / "empty"),
            "PATH": str(Path(binary).parent) + os.pathsep + str(Path(system) / "System32"),
            "OPENBLAS_NUM_THREADS": "1",
            "OMP_NUM_THREADS": "1",
        }
        for name in (
            "LOCALAPPDATA",
            "APPDATA",
            "USERPROFILE",
            "ProgramData",
            "ProgramFiles",
            "ProgramFiles(x86)",
            "SYSTEMDRIVE",
            "ALLUSERSPROFILE",
        ):
            if name in os.environ:
                env[name] = os.environ[name]
        if probe:
            command = [part.replace("{executable}", binary) for part in spec.probe_argv]
        else:
            command = spec.command(binary, str(work / sources[0]), cwd=work)
        done = run_process_tree(
            [
                sys.executable,
                "-I",
                "-S",
                "-B",
                str(_LAUNCHER),
                sid,
                "online" if allow_network else "offline",
                *command,
            ],
            cwd=str(work),
            env=env,
            timeout_s=timeout,
            should_stop=should_stop,
            output_limit=32 * 1024,
            process_limits=ProcessLimits(cpu, memory),
        )
        resources = {
            **(done.resources or {}),
            "isolation": ISOLATION_PROFILE,
            **({"network": "operator-enabled"} if allow_network else {}),
            "cpu_seconds_limit": cpu,
            "memory_mib_limit": memory,
        }
        return replace(done, resources=resources)


def probe_isolated_language(language, *, should_stop=None):
    try:
        with tempfile.TemporaryDirectory(prefix="omm-app-probe-") as directory:
            done = _execute(
                language, Path(directory), [], ProcessLimits(), 90, should_stop, probe=True
            )
        version, packages, versions = _parse_probe_output(done.stdout)
        if not done.returncode and not done.stopped and not done.timed_out and version:
            return LanguageProbe(
                language,
                True,
                version,
                LANGUAGE_SPECS[language].label,
                packages,
                ISOLATION_PROFILE,
                tuple(sorted((versions or {}).items())),
            )
        detail = done.stderr[-600:] or f"AppContainer interpreter exited with {done.returncode}"
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        detail = str(exc)
    return LanguageProbe(language, False, None, None, (), detail)


def run_isolated_script(
    language,
    *,
    work,
    script,
    inputs,
    outputs,
    timeout_s,
    should_stop,
    process_limits,
    allow_network=False,
):
    result = _execute(
        language,
        work,
        [script, *inputs],
        process_limits,
        timeout_s,
        should_stop,
        allow_network=allow_network,
    )
    if result.returncode == 0:
        for name in outputs:
            path = work / name
            if path.resolve() != path or path.lstat().st_nlink != 1:
                raise ValueError("隔离输出必须是工作目录内独立的普通文件")
    return result
