"""Windows process-tree ownership and aggregate budgets for a single execution.

The isolated bootstrap joins the job before it starts the requested interpreter.
Only the controller keeps a job handle during execution, so losing the controller
also terminates the workload. This module is loaded only on Windows.
"""

import ctypes
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from ctypes import wintypes
from typing import Any, TypeVar, cast

_Buffer = TypeVar("_Buffer", bound=ctypes.Structure)


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64),
        ("job_time", ctypes.c_int64),
        ("flags", wintypes.DWORD),
        ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t),
        ("active_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority", wintypes.DWORD),
        ("scheduling", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits),
        ("io_counters", ctypes.c_uint64 * 6),
        ("process_memory", ctypes.c_size_t),
        ("job_memory", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t),
        ("peak_job_memory", ctypes.c_size_t),
    ]


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("user_time", ctypes.c_int64),
        ("kernel_time", ctypes.c_int64),
        ("period_user_time", ctypes.c_int64),
        ("period_kernel_time", ctypes.c_int64),
        ("page_faults", wintypes.DWORD),
        ("total", wintypes.DWORD),
        ("active", wintypes.DWORD),
        ("terminated", wintypes.DWORD),
    ]


_kernel = ctypes.WinDLL("kernel32", use_last_error=True)


def _function(name: str, result: type, *args: type) -> Callable[..., Any]:
    function = getattr(_kernel, name)
    function.restype = result
    function.argtypes = args
    return cast(Callable[..., Any], function)


_handle = wintypes.HANDLE
_ptr = ctypes.c_void_p
_u32 = wintypes.DWORD
_bool = wintypes.BOOL
_create = _function("CreateJobObjectW", _handle, _ptr, wintypes.LPCWSTR)
_open = _function("OpenJobObjectW", _handle, _u32, _bool, wintypes.LPCWSTR)
_close = _function("CloseHandle", _bool, _handle)
_set = _function("SetInformationJobObject", _bool, _handle, ctypes.c_int, _ptr, _u32)
_query = _function("QueryInformationJobObject", _bool, _handle, ctypes.c_int, _ptr, _u32, _ptr)
_assign = _function("AssignProcessToJobObject", _bool, _handle, _handle)
_current = _function("GetCurrentProcess", _handle)
_terminate = _function("TerminateJobObject", _bool, _handle, wintypes.UINT)


def _check(result: int) -> int:
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


class WindowsJob:
    def __init__(self, handle: int, name: str) -> None:
        self.handle = handle
        self.name = name

    def command(self, command: Sequence[str]) -> list[str]:
        return [sys.executable, "-I", "-S", "-B", __file__, self.name, *command]

    def terminate(self) -> None:
        _check(_terminate(self.handle, 1))

    def _read(self, info_class: int, buffer: _Buffer) -> _Buffer:
        _check(_query(self.handle, info_class, ctypes.byref(buffer), ctypes.sizeof(buffer), None))
        return buffer

    def cpu_limit_reached(self, seconds: int) -> bool:
        return self._read(1, _Accounting()).user_time >= seconds * 10_000_000

    def finish(self) -> dict[str, Any]:
        accounting = self._read(1, _Accounting())
        if accounting.active:
            self.terminate()
            deadline = time.monotonic() + 5
            while accounting.active:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Windows job did not finish terminating")
                time.sleep(0.01)
                accounting = self._read(1, _Accounting())
        limits = self._read(9, _ExtendedLimits())
        return {
            "backend": "windows_job",
            "user_cpu_seconds": accounting.user_time / 10_000_000,
            "peak_committed_bytes": limits.peak_job_memory,
            "cpu_limit_seconds": limits.basic.job_time // 10_000_000
            if limits.basic.flags & 4
            else None,
            "memory_limit_mib": limits.job_memory // (1024 * 1024)
            if limits.basic.flags & 0x200
            else None,
        }


@contextmanager
def windows_job(cpu_seconds: int | None, memory_mib: int | None) -> Iterator[WindowsJob]:
    name = "Local\\OpenMathModel-" + uuid.uuid4().hex
    handle = _check(_create(None, name))
    try:
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if cpu_seconds is not None:
            limits.basic.flags |= 0x4  # JOB_OBJECT_LIMIT_JOB_TIME
            limits.basic.job_time = cpu_seconds * 10_000_000
        if memory_mib is not None:
            limits.basic.flags |= 0x200  # JOB_OBJECT_LIMIT_JOB_MEMORY
            memory_bytes = memory_mib * 1024 * 1024
            if memory_bytes > ctypes.c_size_t(-1).value:
                raise OSError("Memory limit exceeds the native size supported by this interpreter")
            limits.job_memory = memory_bytes
        _check(_set(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
        yield WindowsJob(handle, name)
    finally:
        _close(handle)


if __name__ == "__main__":
    # Keep all paths/arguments separate and inherit the already filtered environment.
    handle = _check(_open(1, False, sys.argv[1]))  # JOB_OBJECT_ASSIGN_PROCESS
    try:
        _check(_assign(handle, _current()))
    finally:
        _close(handle)
    raise SystemExit(subprocess.call(sys.argv[2:], stdin=subprocess.DEVNULL))
