"""Trusted stdlib-only supervisor. Invoked by bubblewrap inside its private mounts."""

import base64
import ctypes
import errno
import json
import os
import resource
import selectors
import stat
import subprocess
import sys
from pathlib import Path

MIB = 1024 * 1024
FILE_LIMIT = 8 * MIB
TOTAL_LIMIT = 32 * MIB
LOG_LIMIT = 32 * 1024


def _limit(resource_id, value):
    _, hard = resource.getrlimit(resource_id)
    bounded = value if hard == resource.RLIM_INFINITY else min(value, hard)
    resource.setrlimit(resource_id, (bounded, bounded))


def _apply_policy(cpu, memory, allow_network=False):
    """Set hard resource limits and the inherited single-process network policy."""
    _limit(resource.RLIMIT_CPU, cpu)
    _limit(resource.RLIMIT_AS, memory * MIB)
    _limit(resource.RLIMIT_FSIZE, FILE_LIMIT)
    # Base R checks the descriptor ceiling during interpreter startup.
    _limit(resource.RLIMIT_NOFILE, 512)
    _limit(resource.RLIMIT_CORE, 0)
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    policy = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not policy:
        raise OSError("seccomp initialization failed")
    # No worker processes or threads: the CPU/address-space ceilings apply to
    # the entire script. Pin supported architectures on the host side.
    blocked = (
        "socketpair io_uring_setup io_uring_enter io_uring_register "
        "fork vfork clone clone3 unshare setns mount umount2 "
        "ptrace process_vm_readv process_vm_writev pidfd_open pidfd_getfd pidfd_send_signal "
        "kill tkill tgkill rt_sigqueueinfo rt_tgsigqueueinfo "
        "shmget msgget semget memfd_create bpf perf_event_open "
        "keyctl add_key request_key userfaultfd open_by_handle_at"
    )
    try:
        if allow_network:
            # Permit client IP sockets only. The host network namespace may also
            # contain local IPC sockets, which remain outside the task's grants.
            class ArgComparison(ctypes.Structure):
                _fields_ = [("arg", ctypes.c_uint), ("op", ctypes.c_int),
                            ("a", ctypes.c_uint64), ("b", ctypes.c_uint64)]
            add_array = lib.seccomp_rule_add_array
            add_array.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int,
                                  ctypes.c_uint, ctypes.POINTER(ArgComparison)]
            socket_nr = lib.seccomp_syscall_resolve_name(b"socket")
            # libseccomp LT=2, EQ=4, GT=6. Linux x86_64 AF_INET=2, AF_INET6=10.
            denied = [(2, 2), (6, 10), *((4, value) for value in range(3, 10))]
            for op, value in denied:
                comparison = ArgComparison(0, op, value, 0)
                if add_array(
                    policy, 0x00050000 | errno.EPERM, socket_nr, 1, ctypes.byref(comparison)
                ):
                    raise OSError("IP client policy unavailable")
            blocked += " listen accept accept4"
        else:
            blocked += " socket"
        for name in blocked.split():
            number = lib.seccomp_syscall_resolve_name(name.encode("ascii"))
            deny = 0x00050000 | errno.EPERM  # SCMP_ACT_ERRNO(EPERM)
            if number < 0 or lib.seccomp_rule_add(policy, deny, number, 0) != 0:
                raise OSError(f"unable to restrict {name}")
        # libseccomp sets no_new_privs before loading the filter.
        if lib.seccomp_load(policy) != 0:
            raise OSError("seccomp policy unavailable")
    finally:
        lib.seccomp_release(policy)


def _logs(process):
    saved = {}
    with selectors.DefaultSelector() as selector:
        for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
            saved[name] = bytearray()
            selector.register(stream, selectors.EVENT_READ, name)
        while selector.get_map():
            for key, _ in selector.select():
                block = os.read(key.fd, 16384)
                if not block:
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                else:
                    log = saved[key.data]
                    log.extend(block[: LOG_LIMIT + 1 - len(log)])
    return {
        name: data[:LOG_LIMIT].decode("utf-8", "replace")
        + ("…[truncated]" if len(data) > LOG_LIMIT else "")
        for name, data in saved.items()
    }


def _outputs(names):
    encoded = []
    remaining = TOTAL_LIMIT
    for name in names:
        target = Path("/work") / name
        # The child has exited, with no ability to leave descendants.
        if target.resolve() != target or not stat.S_ISREG(target.lstat().st_mode):
            raise ValueError(f"missing or non-regular result: {name}")
        limit = min(FILE_LIMIT, remaining)
        with target.open("rb") as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"oversized result: {name}")
        remaining -= len(data)
        encoded.append(base64.b64encode(data).decode("ascii"))
    return encoded


def main():
    language, script, outputs, cpu, memory, *network = json.loads(sys.argv[1])
    allow_network = network == [True]
    if language == "python":
        command = ["/usr/bin/python3", "-I", "-B", "-X", "utf8", f"/work/{script}"]
    else:
        # Bypass R's shell launcher: R itself executes under the single-process policy.
        command = ["/usr/lib/R/bin/exec/R", "--no-echo", "--vanilla", f"--file=/work/{script}"]
    with subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        preexec_fn=lambda: _apply_policy(cpu, memory, allow_network),
    ) as process:
        response = _logs(process)
        response["returncode"] = process.wait()
    response["outputs"] = []
    if response["returncode"] == 0:
        try:
            response["outputs"] = _outputs(outputs)
        except (OSError, ValueError, RuntimeError) as error:
            response.update(returncode=1, stderr=str(error))
    json.dump(response, sys.stdout, ensure_ascii=True)


if __name__ == "__main__":
    main()
