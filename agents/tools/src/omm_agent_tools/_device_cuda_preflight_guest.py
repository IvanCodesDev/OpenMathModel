"""Fixed Podman diagnostic, executed inside the chosen local image only."""

import json
import os
import re
import socket
import stat
import sys
from pathlib import Path


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


RUNTIME_FILES = {
    "/etc/hostname",
    "/etc/hosts",
    "/etc/resolv.conf",
    "/etc/passwd",
    "/etc/group",
    "/run/.containerenv",
}
MASKED_FILES = {
    "/proc/interrupts",
    "/proc/kcore",
    "/proc/keys",
    "/proc/latency_stats",
    "/proc/timer_list",
    "/proc/timer_stats",
    "/proc/sched_debug",
    "/proc/scsi/scsi",
}
MASKED_DIRS = {
    "/proc/acpi",
    "/proc/asound",
    "/proc/scsi",
    "/sys/firmware",
    "/sys/devices/virtual/powercap",
    "/sys/kernel/debug",
    "/sys/kernel/tracing",
    "/sys/fs/selinux",
}


def driver_file(target: str) -> bool:
    name = target.rsplit("/", 1)[-1].lower()
    if target in {"/usr/share/nvidia/nvoptix.bin", "/etc/OpenCL/vendors/nvidia.icd"}:
        return True
    if re.fullmatch(
        r"/(?:usr/)?lib/firmware/nvidia/[a-zA-Z0-9._-]+/(?:gsp|ucodes)[\w.-]*\.bin", target
    ):
        return True
    if target.startswith(("/lib/", "/lib64/", "/usr/lib/", "/usr/lib64/")) and re.fullmatch(
        r"lib(?:egl|gl|glesv1_cm|glesv2|glx|gldispatch|opencl|opengl)\.so(?:\.[0-9]+)*", name
    ):
        return True
    return (
        "nvidia" in name or name.startswith(("libcuda", "libnvcuvid", "libnvoptix"))
    ) and target.startswith(("/usr/", "/lib/", "/lib64/", "/etc/vulkan/", "/etc/glvnd/"))


def device_node(target: str) -> bool:
    return (
        re.fullmatch(
            r"/dev/(null|zero|full|random|urandom|tty|nvidia[0-9]+|nvidiactl|nvidia-uvm"
            r"(-tools)?|nvidia-modeset|nvidia-caps/nvidia-cap[0-9]+|dri/(card|renderD)[0-9]+)",
            target,
        )
        is not None
    )


def check_mounts(task_inputs: bool = False) -> None:
    found_inputs = False
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ", 1)
        fields = left.split()
        target = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
        options = fields[5].split(",")
        fs_type = right.split()[0]
        if target == "/":
            continue
        if task_inputs and target == "/run/omm-inputs" and "ro" in options:
            found_inputs = True
            continue
        if fs_type in {"proc", "sysfs", "cgroup2", "devpts", "mqueue"} and target in {
            "/proc",
            "/sys",
            "/sys/fs/cgroup",
            "/dev/pts",
            "/dev/mqueue",
            "/proc/asound",
            "/proc/bus",
            "/proc/fs",
            "/proc/irq",
            "/proc/sys",
            "/proc/sysrq-trigger",
        }:
            continue
        if fs_type == "tmpfs" and (
            target in {"/tmp", "/dev", "/dev/shm"} or (target in MASKED_DIRS and "ro" in options)
        ):
            continue
        entry = Path(target)
        details = entry.stat()
        if stat.S_ISCHR(details.st_mode):
            if device_node(target):
                continue
            if target in MASKED_FILES and details.st_rdev == os.makedev(1, 3):
                continue
        if stat.S_ISREG(details.st_mode) and (
            target in RUNTIME_FILES or ("ro" in options and driver_file(target))
        ):
            continue
        raise ValueError("unexpected container mount")
    require(not task_inputs or found_inputs, "readonly task inputs required")


def check_isolation(task_inputs: bool = False, memory_mib: int = 2048) -> None:
    require(os.getuid() == os.getgid() == 65534, "unexpected user")
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    for key in ("CapEff", "CapPrm", "CapBnd", "CapAmb"):
        require(int(status[key], 16) == 0, "capabilities retained")
    require(int(status["NoNewPrivs"]) == 1 and int(status["Seccomp"]) == 2, "process restrictions")
    require(os.statvfs("/").f_flag & os.ST_RDONLY, "writable root")
    require({name for _, name in socket.if_nameindex()} <= {"lo"}, "network interfaces")
    check_mounts(task_inputs)
    cgroup = Path("/sys/fs/cgroup")
    require(Path("/proc/self/cgroup").read_text().strip() == "0::/", "private cgroup required")
    quota, period = (cgroup / "cpu.max").read_text().split()
    require(quota.isdecimal() and 0 < int(quota) <= int(period), "CPU quota")
    for name, low, high in (
        ("memory.max", 1, memory_mib * 1024**2),
        ("memory.swap.max", 0, 0),
        ("pids.max", 1, 64),
    ):
        value = (cgroup / name).read_text().strip()
        require(value.isdecimal() and low <= int(value) <= high, name + " limit")


def probe(task_inputs: bool = False, memory_mib: int = 2048) -> dict[str, object]:
    check_isolation(task_inputs, memory_mib)
    nodes = [
        p
        for p in Path("/dev").glob("nvidia*")
        if re.fullmatch(r"nvidia[0-9]+", p.name) and stat.S_ISCHR(p.stat().st_mode)
    ]
    require(len(nodes) == 1, "single NVIDIA device node required")
    import torch

    require(torch.version.cuda and torch.cuda.device_count() == 1, "single CUDA device required")
    values = torch.tensor([17, 25], dtype=torch.int64, device="cuda:0")
    require(values.is_cuda and values.sum().item() == 42, "CUDA arithmetic")
    gpu = torch.cuda.get_device_properties(0)
    return {
        "cuda": True,
        "device_name": gpu.name,
        "compute_capability": f"{gpu.major}.{gpu.minor}",
        "total_memory_mib": gpu.total_memory // (1024 * 1024),
        "torch_version": str(torch.__version__),
        "cuda_version": torch.version.cuda,
    }


if __name__ == "__main__":
    try:
        if len(sys.argv) == 2:
            import platform

            print(
                json.dumps(
                    {
                        **probe(True, int(sys.argv[1])),
                        "python": platform.python_version(),
                        "architecture": platform.machine(),
                    }
                )
            )
        else:
            print(json.dumps(probe()))
    except Exception as exc:
        print(
            f"CUDA preflight: {' '.join(str(exc).split())[:120] or type(exc).__name__}",
            file=sys.stderr,
        )
        sys.exit(1)
