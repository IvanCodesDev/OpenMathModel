"""Win32 AppContainer profile and launcher. The launcher already belongs to a Job Object."""

import ctypes
import os
import subprocess
import sys
import uuid
from contextlib import contextmanager
from ctypes import wintypes as w

ptr = ctypes.c_void_p
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
security = ctypes.WinDLL("advapi32", use_last_error=True)
userenv = ctypes.WinDLL("userenv", use_last_error=True)


def api(dll, name, returns, *args):
    function = getattr(dll, name)
    function.restype, function.argtypes = returns, args
    return function


def check(ok):
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())


create_profile = api(
    userenv,
    "CreateAppContainerProfile",
    w.LONG,
    w.LPCWSTR,
    w.LPCWSTR,
    w.LPCWSTR,
    ptr,
    w.DWORD,
    ctypes.POINTER(ptr),
)
delete_profile = api(userenv, "DeleteAppContainerProfile", w.LONG, w.LPCWSTR)
sid_string = api(security, "ConvertSidToStringSidW", w.BOOL, ptr, ctypes.POINTER(w.LPWSTR))
parse_sid = api(security, "ConvertStringSidToSidW", w.BOOL, w.LPCWSTR, ctypes.POINTER(ptr))
free_sid = api(security, "FreeSid", ptr, ptr)
free_local = api(kernel, "LocalFree", ptr, ptr)
close_handle = api(kernel, "CloseHandle", w.BOOL, w.HANDLE)


class SidAndAttributes(ctypes.Structure):
    _fields_ = [("sid", ptr), ("attributes", w.DWORD)]


@contextmanager
def network_capability(enabled):
    if not enabled:
        yield None
        return
    sid = ptr()
    check(parse_sid("S-1-15-3-1", ctypes.byref(sid)))  # internetClient
    try:
        yield ctypes.pointer(SidAndAttributes(sid, 4))  # SE_GROUP_ENABLED
    finally:
        free_local(sid)


@contextmanager
def profile(allow_network=False):
    # Never open an existing profile. A different task must not inherit its
    # package directory, loopback exemptions or previously granted filesystem ACLs.
    name = "OpenMathModel.Trial." + uuid.uuid4().hex
    sid = ptr()
    with network_capability(allow_network) as grant:
        status = create_profile(name, name, name, grant, int(allow_network), ctypes.byref(sid))
    if status < 0:
        raise OSError(f"CreateAppContainerProfile failed (0x{status & 0xFFFFFFFF:08x})")
    try:
        text = w.LPWSTR()
        check(sid_string(sid, ctypes.byref(text)))
        try:
            yield text.value
        finally:
            free_local(text)
    finally:
        free_sid(sid)
        status = delete_profile(name)
        if status < 0:
            raise OSError(f"DeleteAppContainerProfile failed (0x{status & 0xFFFFFFFF:08x})")


class Startup(ctypes.Structure):
    _fields_ = [
        ("cb", w.DWORD),
        ("reserved", w.LPWSTR),
        ("desktop", w.LPWSTR),
        ("title", w.LPWSTR),
        ("x", w.DWORD),
        ("y", w.DWORD),
        ("width", w.DWORD),
        ("height", w.DWORD),
        ("chars_x", w.DWORD),
        ("chars_y", w.DWORD),
        ("fill", w.DWORD),
        ("flags", w.DWORD),
        ("show", w.WORD),
        ("size", w.WORD),
        ("data", ptr),
        ("stdin", w.HANDLE),
        ("stdout", w.HANDLE),
        ("stderr", w.HANDLE),
    ]


class StartupEx(ctypes.Structure):
    _fields_ = [("base", Startup), ("attributes", ptr)]


class Capabilities(ctypes.Structure):
    _fields_ = [
        ("package_sid", ptr),
        ("capabilities", ptr),
        ("count", w.DWORD),
        ("reserved", w.DWORD),
    ]


class ProcessInfo(ctypes.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


def launch(package_sid, command, grant=None):
    import msvcrt

    init = api(
        kernel,
        "InitializeProcThreadAttributeList",
        w.BOOL,
        ptr,
        w.DWORD,
        w.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    )
    update = api(
        kernel,
        "UpdateProcThreadAttribute",
        w.BOOL,
        ptr,
        w.DWORD,
        ctypes.c_size_t,
        ptr,
        ctypes.c_size_t,
        ptr,
        ptr,
    )
    destroy = api(kernel, "DeleteProcThreadAttributeList", None, ptr)
    create = api(
        kernel,
        "CreateProcessW",
        w.BOOL,
        w.LPCWSTR,
        w.LPWSTR,
        ptr,
        ptr,
        w.BOOL,
        w.DWORD,
        ptr,
        w.LPCWSTR,
        ptr,
        ptr,
    )
    wait = api(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
    exit_code = api(kernel, "GetExitCodeProcess", w.BOOL, w.HANDLE, ctypes.POINTER(w.DWORD))
    size = ctypes.c_size_t()
    init(None, 2, 0, ctypes.byref(size))
    attrs = ctypes.create_string_buffer(size.value)
    check(init(attrs, 2, 0, ctypes.byref(size)))
    sid = ptr()
    try:
        check(parse_sid(package_sid, ctypes.byref(sid)))
        caps = Capabilities(sid, ctypes.cast(grant, ptr), int(bool(grant)), 0)
        check(update(attrs, 0, 0x20009, ctypes.byref(caps), ctypes.sizeof(caps), None, None))
        handles = (w.HANDLE * 3)(*(msvcrt.get_osfhandle(fd) for fd in (0, 1, 2)))
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        check(update(attrs, 0, 0x20002, handles, ctypes.sizeof(handles), None, None))
        startup = StartupEx()
        startup.base.cb, startup.base.flags = ctypes.sizeof(startup), 0x100  # STARTF_USESTDHANDLES
        startup.base.stdin, startup.base.stdout, startup.base.stderr = handles
        startup.attributes = ctypes.cast(attrs, ptr)
        info = ProcessInfo()
        check(
            create(
                command[0],
                ctypes.create_unicode_buffer(subprocess.list2cmdline(command)),
                None,
                None,
                True,
                0x08080000,
                None,
                os.getcwd(),
                ctypes.byref(startup),
                ctypes.byref(info),
            )
        )
        try:
            if wait(info.process, 0xFFFFFFFF) != 0:
                raise ctypes.WinError(ctypes.get_last_error())
            code = w.DWORD()
            check(exit_code(info.process, ctypes.byref(code)))
            return code.value
        finally:
            close_handle(info.thread)
            close_handle(info.process)
    finally:
        if sid:
            free_local(sid)
        destroy(attrs)


if __name__ == "__main__":
    with network_capability(sys.argv[2] == "online") as grant:
        sys.exit(launch(sys.argv[1], sys.argv[3:], grant))
