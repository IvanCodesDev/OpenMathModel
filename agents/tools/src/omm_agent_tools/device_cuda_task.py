"""Execute a pinned Python experiment in a disposable local Podman/CDI container."""

import base64
import json
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from . import device_cuda_preflight as cuda
from .python_runner import parse_native_cuda
from .runners import CompletedRun


class CudaTaskSetupError(ValueError):
    """The selected isolated runtime could not start or pass its fixed probe."""


def run_cuda_task(
    *,
    image: str,
    device: str,
    sources: Mapping[str, bytes],
    script: str,
    outputs: Sequence[str],
    timeout_s: int,
    memory_mib: int,
    file_limit: int,
    total_limit: int,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[str, str, dict, CompletedRun, dict[str, bytes]]:
    cuda.validate_cuda_target(image, device)
    if not 0 < timeout_s <= 300 or not 0 < memory_mib <= 2048:
        raise ValueError("无效的隔离运行配额")
    for name in [*sources, *outputs]:
        if "\\" in name or ":" in name or any(part in {"", ".", ".."} for part in name.split("/")):
            raise ValueError("无效的任务文件路径")
    if script not in sources or "/" in script or not script.endswith(".py"):
        raise ValueError("隔离 CUDA 任务需要 Python 脚本")
    helper = Path(__file__).with_name("_device_cuda_task_guest.py").read_text(encoding="utf8")
    python = ["python3", "-I", "-B", "-X", "utf8"]
    with tempfile.TemporaryDirectory(prefix="omm-cdi-task-") as scratch:
        inputs = Path(scratch).resolve() / "inputs"
        inputs.mkdir()
        if ":" in str(inputs) and not inputs.drive:
            raise ValueError("任务暂存路径不能包含冒号")
        for name, data in sources.items():
            target = inputs / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            target.chmod(0o644)
        # The private outer directory stays 0700. The mounted subtree must
        # also be readable by the mapped, unprivileged container user.
        for path in [inputs, *inputs.rglob("*")]:
            if path.is_dir():
                path.chmod(0o755)
        ready = False
        try:
            with cuda.cuda_container(
                image, device, timeout_s, should_stop, inputs=inputs, memory_mib=memory_mib
            ) as (cid, checked):
                checked(["start", cid], "隔离容器启动失败")
                cmd = ["exec", cid, *python, "-c"]
                measured = checked(
                    [*cmd, cuda.CUDA_PROBE_PROGRAM.read_text(encoding="utf8"), str(memory_mib)],
                    "隔离 GPU 实测失败",
                ).stdout
                facts = parse_native_cuda(measured)
                if facts is None:
                    raise ValueError("隔离环境未返回有效 CUDA 实测数据")
                runtime = json.loads(measured)
                if not all(
                    isinstance(runtime.get(key), str) and runtime[key].strip()
                    for key in ("python", "architecture")
                ):
                    raise ValueError("容器未返回 Python 版本及系统架构")
                ready = True
                checked(
                    [*cmd, helper, "prepare", json.dumps(list(sources)), json.dumps(outputs)],
                    "任务输入准备失败",
                )
                # Run the script in a separate exec session from the trusted probe.
                process = checked(
                    ["exec", "--workdir=/tmp/omm-experiment", cid, *python, "./" + script],
                    "隔离 Python 脚本失败",
                    output_limit=32768,
                )
                files = {}
                remaining = total_limit
                for name in outputs:
                    limit = min(file_limit, remaining)
                    encoded = checked(
                        [*cmd, helper, "export", name, str(limit)],
                        "导出声明文件失败",
                        output_limit=((limit + 2) // 3) * 4,
                    ).stdout
                    data = base64.b64decode(encoded, validate=True)
                    if len(data) > limit:
                        raise ValueError("输出超过任务配额")
                    files[name] = data
                    remaining -= len(data)
                return runtime["python"], runtime["architecture"], facts, process, files
        except cuda.CudaContainerUnavailableError as exc:
            if not ready:
                raise CudaTaskSetupError(str(exc)) from exc
            raise ValueError(str(exc)) from exc
