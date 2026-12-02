# 本文件由 scripts/generate_python.py 从 schemas/v1 生成，禁止手改。
# 重新生成：packages/contracts/.venv/Scripts/python scripts/generate_python.py

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel, conint, constr


class Status(Enum):
    """
    passed=全部断言通过；failed=断言未全过或运行失败（明细见 assertions 与 attempts）。
    """

    passed = "passed"
    failed = "failed"


class AssertionResult(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    id: str = Field(..., description="断言标识（父节点任务卡中的编号）。")
    passed: bool
    detail: str = Field(
        ..., description="断言的判定说明；失败时必须携带可定位的差异信息。"
    )


class OutputDirectory(RootModel[constr(min_length=1, max_length=240)]):
    root: constr(min_length=1, max_length=240)


class Isolation(Enum):
    linux_bubblewrap_v1 = "linux-bubblewrap-v1"
    linux_podman_cdi_v1 = "linux-podman-cdi-v1"


class MeasuredCuda(BaseModel):
    """
    固定的本地镜像和设备选择器，以及容器内 PyTorch CUDA 探测值。
    """

    model_config = ConfigDict(
        extra="forbid",
    )
    image: constr(pattern=r"^sha256:[0-9a-f]{64}$")
    device: constr(
        pattern=r"^(?:0|[1-9][0-9]{0,4}|GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})$"
    )
    device_name: constr(min_length=1, max_length=128)
    compute_capability: constr(pattern=r"^[0-9]{1,2}\.[0-9]{1,2}$")
    total_memory_mib: conint(ge=1, le=16777216)
    torch_version: constr(min_length=1, max_length=64)
    cuda_version: constr(min_length=1, max_length=32)


class Usage(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    runs: conint(ge=0) = Field(..., description="沙箱运行次数。")
    tokens: conint(ge=0) = Field(..., description="本任务消耗的 LLM tokens。")
    duration_ms: conint(ge=0)


class ExecutionDevice(BaseModel):
    """
    已核验的设备首跑环境、任务清单 SHA-256 与结果 ZIP 的 SHA-256。历史报告与本地运行可省略。
    """

    model_config = ConfigDict(
        extra="forbid",
    )
    device_id: constr(min_length=1, max_length=64)
    job_id: constr(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    system: Literal["Linux"]
    architecture: constr(max_length=64)
    output_directories: list[OutputDirectory] | None = Field(
        None,
        description="隔离执行器在启动脚本前创建的输出父目录，复算可据此还原初始工作目录。",
        max_length=16,
    )
    isolation: Isolation
    package_versions: dict[
        constr(pattern=r"^[a-zA-Z0-9_.-]{1,64}$"), constr(min_length=1, max_length=128)
    ] = Field(..., max_length=32)
    task_sha256: constr(pattern=r"^[0-9a-f]{64}$")
    result_sha256: constr(pattern=r"^[0-9a-f]{64}$")
    cuda: MeasuredCuda | None = None


class EnvFingerprint(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    runtime: str = Field(..., description="语言运行时（如 python）。")
    version: str = Field(..., description="运行时版本号。")
    deps_hash: str = Field(
        ...,
        description="运行时探测到的软件包名称清单摘要。设备执行记录另含实测包版本。",
    )
    execution_device: ExecutionDevice | None = None


class SandboxRunReport(BaseModel):
    """
    沙盒 Agent 的执行报告（设计 D1.4）：一次「写码→运行→读产物→修复」任务的可审计结论。验收以 assertions 为准（父节点给定的确定性校验），不接受模型自述成功；父节点从 metrics_source_artifact 读真实数字拼 StageOutput（数字冻结纪律的源头）。
    """

    model_config = ConfigDict(
        extra="forbid",
    )
    status: Status = Field(
        ...,
        description="passed=全部断言通过；failed=断言未全过或运行失败（明细见 assertions 与 attempts）。",
    )
    attempts: conint(ge=1) = Field(
        ..., description="实际执行的运行轮数（R2 修复每轮计一次）。"
    )
    final_code_artifact: str = Field(
        ..., description="最终版本代码的 artifact id（可复现入口）。"
    )
    produced_artifacts: list[str] = Field(
        ..., description="本次任务产出的全部 artifact id 列表；无产物为空列表。"
    )
    adopted_artifacts: list[str] | None = Field(
        None,
        description="本轮最终采用的产物版本 id，属于 produced_artifacts 的子集。同名文件仅保留采用版本，已清理的失败产物不在此列；旧运行可缺省。论文与后续阶段优先使用此清单。",
    )
    metrics_source_artifact: str | None = Field(
        ...,
        description="唯一指标来源的 artifact id（如 metrics.json）；无指标类任务（纯清洗/渲染）为 null。",
    )
    assertions: list[AssertionResult] = Field(
        ...,
        description="验收断言逐条结果（断言由父节点给定）；空列表 = 父节点未给断言（仅以运行成功为准，须在消费方显式声明）。",
    )
    seeds: dict[str, int | str] = Field(
        ...,
        description="本次运行使用的显式随机种子（名称 → 值），可复现性硬要求（§7.3）。",
    )
    env_fingerprint: EnvFingerprint
    usage: Usage
