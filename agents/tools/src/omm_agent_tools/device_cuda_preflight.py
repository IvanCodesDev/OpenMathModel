"""Manage a local rootless Podman/CDI container and measure its selected GPU."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from ._device_cuda_preflight_guest import RUNTIME_FILES, device_node, driver_file
from .python_runner import parse_native_cuda
from .runners import run_process_tree

CUDA_IMAGE_PATTERN = r"^sha256:[0-9a-f]{64}$"
CUDA_DEVICE_PATTERN = (
    r"^(?:0|[1-9][0-9]{0,4}|GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})$"
)
CUDA_PROBE_PROGRAM = Path(__file__).with_name("_device_cuda_preflight_guest.py")
_PODMAN_PATH = "/usr/local/bin:/usr/bin:/bin"
_FLAGS = (
    "--pull=never",
    "--network=none",
    "--cgroupns=private",
    "--cgroups=enabled",
    "--pid=private",
    "--ipc=private",
    "--uts=private",
    "--userns=private",
    "--user=65534:65534",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    "--read-only",
    "--read-only-tmpfs=false",
    "--image-volume=ignore",
    "--tmpfs=/tmp:rw,nodev,nosuid,noexec,size=32m,mode=1777",
    "--shm-size=32m",
    "--memory=2g",
    "--memory-swap=2g",
    "--cpus=1",
    "--pids-limit=64",
    "--ulimit=core=0:0",
    "--no-healthcheck",
    "--http-proxy=false",
    "--sdnotify=ignore",
    "--systemd=false",
    "--restart=no",
    "--workdir=/",
    "--entrypoint=python3",
    "--env=PATH=/opt/conda/bin:/usr/local/bin:/usr/bin:/bin",
    "--env=HOME=/tmp",
    "--env=NVIDIA_VISIBLE_DEVICES=void",
    "--unsetenv=CUDA_VISIBLE_DEVICES",
    "--env=CUDA_CACHE_DISABLE=1",
    "--env=OMP_NUM_THREADS=1",
    "--env=OPENBLAS_NUM_THREADS=1",
)


class CudaContainerUnavailableError(Exception):
    pass


def _local_podman() -> str:
    if sys.platform != "linux":
        raise CudaContainerUnavailableError("需要 Linux 上的本机 rootless Podman")
    if os.geteuid() == 0:
        raise CudaContainerUnavailableError("请使用普通用户运行 rootless Podman")
    binary = shutil.which("podman", path=_PODMAN_PATH)
    if not binary:
        raise CudaContainerUnavailableError("未找到本机 Podman")
    return binary


def _validate_oci_mounts(config_path: str, cid: str, inputs: Path | None = None) -> None:
    path = Path(config_path)
    if not path.is_absolute() or path.name != "config.json" or cid not in path.parts:
        raise CudaContainerUnavailableError("无法定位本次容器的 OCI 配置")
    with path.open("rb") as stream:
        data = stream.read(2 * 1024**2 + 1)
    if len(data) > 2 * 1024**2:
        raise CudaContainerUnavailableError("OCI 配置超出自检大小限制")
    spec = json.loads(data)
    mounts = spec.get("mounts") if isinstance(spec, dict) else None
    if not isinstance(mounts, list):
        raise CudaContainerUnavailableError("OCI 挂载配置无效")
    # These kernel filesystems and the container's *own* generated shm/metadata
    # can be bind-mounted by rootless OCI runtimes. CDI driver mounts must be
    # individual read-only files. Host directories and IPC sockets are rejected.
    found_inputs = False
    for mount in mounts:
        if not isinstance(mount, dict) or not all(
            isinstance(mount.get(key), str) for key in ("type", "source", "destination")
        ):
            raise CudaContainerUnavailableError("OCI 挂载配置无效")
        source, dest, kind = mount["source"], mount["destination"], mount["type"]
        options = mount.get("options", [])
        if not isinstance(options, list):
            raise CudaContainerUnavailableError("OCI 挂载选项无效")
        if kind != "bind" and "bind" not in options and "rbind" not in options:
            allowed = {
                "proc": {"/proc"},
                "sysfs": {"/sys"},
                "devpts": {"/dev/pts"},
                "mqueue": {"/dev/mqueue"},
                "cgroup": {"/sys/fs/cgroup"},
                "cgroup2": {"/sys/fs/cgroup"},
                "tmpfs": {"/dev", "/tmp", "/dev/shm"},
            }
            if dest in allowed.get(kind, ()):
                continue
        elif source == dest and source in {"/sys", "/sys/fs/cgroup"} and "ro" in options:
            continue
        elif os.path.isabs(source):
            src = Path(source)
            if inputs is not None and dest == "/run/omm-inputs" and src == inputs:
                if "ro" not in options or "rw" in options or found_inputs:
                    raise CudaContainerUnavailableError("任务输入必须独立只读挂载")
                found_inputs = True
                continue
            if cid in src.parts:
                if dest == "/dev/shm" and src.name == "shm" and src.is_dir():
                    continue
                if dest in RUNTIME_FILES and src.is_file():
                    continue
            if source == dest and device_node(dest) and stat.S_ISCHR(src.stat().st_mode):
                continue
            if (
                driver_file(dest)
                and driver_file(str(src.resolve()))
                and "ro" in options
                and src.is_file()
            ):
                continue
        raise CudaContainerUnavailableError("OCI 配置包含未允许的宿主挂载")
    if inputs is not None and not found_inputs:
        raise CudaContainerUnavailableError("未找到本次任务的只读输入挂载")


@contextmanager
def cuda_container(
    image: str,
    device: str,
    timeout_s: float,
    should_stop: Callable[[], bool] | None,
    *,
    inputs: Path | None = None,
    memory_mib: int = 2048,
):
    """Yield a mount-checked container and a command runner sharing one deadline."""
    binary = _local_podman()
    deadline = time.monotonic() + timeout_s
    env = {
        k: os.environ[k]
        for k in (
            "HOME",
            "USER",
            "LOGNAME",
            "XDG_RUNTIME_DIR",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "DBUS_SESSION_BUS_ADDRESS",
        )
        if k in os.environ
    }
    env.update(PATH=_PODMAN_PATH, LC_ALL="C")

    # An empty hook directory keeps unrelated global OCI hooks out of this diagnostic.
    # CDI injection itself is performed by the selected local runtime.
    with tempfile.TemporaryDirectory(prefix="omm-cuda-hooks-") as hooks:
        cli = [binary, "--remote=false", f"--hooks-dir={hooks}"]

        def checked(args: list[str], failure: str, *, cleanup=False, output_limit=8192):
            remaining = 10.0 if cleanup else deadline - time.monotonic()
            if not cleanup and should_stop and should_stop():
                raise CudaContainerUnavailableError("容器操作已取消")
            if remaining <= 0:
                raise CudaContainerUnavailableError("容器操作超时")
            result = run_process_tree(
                cli + args,
                cwd="/",
                env=env,
                timeout_s=remaining,
                output_limit=output_limit,
                should_stop=None if cleanup else should_stop,
            )
            if result.stopped:
                raise CudaContainerUnavailableError("容器操作已取消")
            if result.timed_out:
                raise CudaContainerUnavailableError(failure if cleanup else "容器操作超时")
            if result.returncode != 0:
                detail = " ".join(result.stderr.split()).strip()[:160]
                raise CudaContainerUnavailableError(f"{failure} ({detail})" if detail else failure)
            return result

        def run(args, failure, **kwargs):
            return checked(args, failure, **kwargs).stdout.strip()

        info = run(
            ["info", "--format", "{{.Host.Security.Rootless}} {{.Host.CgroupVersion}}"],
            "无法读取本机 Podman 配置",
        )
        if info != "true v2":
            raise CudaContainerUnavailableError("需要 rootless Podman 和 cgroup v2")
        digest = image.removeprefix("sha256:")
        local = run(["image", "inspect", "--format", "{{.Id}}", digest], "找不到指定的本地镜像 ID")
        if local.removeprefix("sha256:") != digest:
            raise CudaContainerUnavailableError("本地镜像 ID 校验失败")

        label = "io.openmathmodel.cuda-preflight=" + uuid.uuid4().hex
        program = CUDA_PROBE_PROGRAM.read_text(encoding="utf-8")
        flags = list(_FLAGS)
        if inputs is not None:
            flags = [f for f in flags if not f.startswith(("--memory=", "--memory-swap="))]
            flags.extend(
                [
                    f"--memory={memory_mib}m",
                    f"--memory-swap={memory_mib}m",
                    "--log-driver=none",
                    f"--volume={inputs}:/run/omm-inputs:ro,Z",
                ]
            )
            program = "import signal; signal.pause()"
        try:
            cid = run(
                [
                    "create",
                    f"--label={label}",
                    *flags,
                    f"--device=nvidia.com/gpu={device}",
                    f"--timeout={math.ceil(timeout_s)}",
                    digest,
                    "-I",
                    "-B",
                    "-X",
                    "utf8",
                    "-c",
                    program,
                ],
                "无法创建隔离容器。请检查 CDI 设备与 cgroup 配额",
            )
            if not re.fullmatch("[0-9a-f]{64}", cid):
                raise CudaContainerUnavailableError("Podman 未返回有效容器 ID")
            # User-facing inspect .Mounts omits injected CDI and runtime mounts.
            # init resolves those into an OCI spec before starting the image's program.
            run(["init", cid], "无法初始化隔离容器。请检查 CDI 设备与 cgroup 配额")
            config = run(
                ["container", "inspect", "--format", "{{.OCIConfigPath}}", cid], "无法核实容器挂载"
            )
            _validate_oci_mounts(config, cid, inputs)
            yield cid, checked
        finally:
            # The create client can be interrupted after registering the container, before
            # reporting its ID. The single-use label identifies that container in either case.
            run(
                ["rm", "--force", "--time=0", "--ignore", "--filter", "label=" + label],
                "无法确认临时容器已清理",
                cleanup=True,
            )


def _probe(image, device, timeout_s, should_stop):
    with cuda_container(image, device, timeout_s, should_stop) as (cid, checked):
        stdout = checked(["start", "--attach", cid], "隔离环境或 CUDA 张量自检失败").stdout
        if checked(["wait", cid], "无法读取容器退出状态").stdout.strip() != "0":
            raise CudaContainerUnavailableError("容器中的 CUDA 自检未成功")
        facts = parse_native_cuda(stdout)
        if facts is None:
            raise CudaContainerUnavailableError("容器未返回有效 CUDA 实测数据")
        return facts


def validate_cuda_target(image: str, device: str) -> None:
    if not isinstance(image, str) or not re.fullmatch(CUDA_IMAGE_PATTERN, image):
        raise ValueError("需要 sha256: 加 64 位小写十六进制的本地镜像 ID")
    if not isinstance(device, str) or not re.fullmatch(CUDA_DEVICE_PATTERN, device):
        raise ValueError("需要单个 GPU 索引或完整 GPU UUID")


def probe_isolated_cuda(
    image: str,
    device: str = "0",
    *,
    timeout_s: float = 90,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, object]:
    """Measure one GPU from a local immutable image using only the bundled diagnostic."""
    try:
        validate_cuda_target(image, device)
        if type(timeout_s) not in (int, float) or not 0 < timeout_s <= 300:
            raise CudaContainerUnavailableError("自检时限须在 0 至 300 秒之间")
        facts = _probe(image, device, timeout_s, should_stop)
    except (CudaContainerUnavailableError, OSError, ValueError) as exc:
        return {"available": False, "reason": " ".join(str(exc).split())[:240]}
    return {
        "available": True,
        "reason": "固定 CUDA 张量与隔离检查通过",
        "image": image,
        "device": device,
        "cuda": facts,
    }
