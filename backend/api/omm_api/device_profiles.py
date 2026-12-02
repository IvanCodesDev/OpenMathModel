"""Self-reported capabilities of a paired worker and its server-timestamped claim."""

from __future__ import annotations

import time
from typing import Literal

from omm_agent_tools.device_cuda_preflight import CUDA_DEVICE_PATTERN, CUDA_IMAGE_PATTERN
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, update

from .device_types import (
    CudaCapability,
    IsolatedCudaTarget,
    IsolationProfile,
    ProfileRuntime,
    ScriptLanguage,
)
from .device_types import ExecutorProfile as ExecutorProfile
from .device_types import RuntimeInfo as RuntimeInfo
from .orm import (
    DeviceExperimentRow,
    DeviceHarnessInvocationRow,
    DeviceOutputChunkRow,
    ExecutorDeviceRow,
    ExperimentDeviceDefaultRow,
)

PROFILE_ONLINE_SECONDS = 120
PROFILE_TOUCH_SECONDS = 30


class ExecutionReceipt(BaseModel):
    device_id: str
    claimed_at: int
    profile_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    profile: ExecutorProfile


class IsolatedCudaCheck(BaseModel):
    """Device-clock time and result of the fixed Podman/CDI test, independent of task routing."""

    model_config = ConfigDict(extra="forbid", strict=True)
    image: str = Field(pattern=CUDA_IMAGE_PATTERN)
    device: str = Field(pattern=CUDA_DEVICE_PATTERN)
    checked_at: int = Field(ge=1, le=2**63 - 1)
    cuda: CudaCapability | None


class FirstRunCapabilities(BaseModel):
    enabled: bool
    isolation: IsolationProfile | None = None
    isolated_runtimes: dict[ScriptLanguage, ProfileRuntime] = Field(default_factory=dict)
    harness_first_runs: bool = False
    isolated_cuda_preflight: IsolatedCudaCheck | None = None

    isolated_cuda_first_runs: bool = False

    def cuda_target(self, now: int) -> IsolatedCudaTarget | None:
        check = self.isolated_cuda_preflight
        if (self.enabled and self.harness_first_runs and self.isolated_cuda_first_runs
                and check and check.cuda and -60 <= now - check.checked_at <= 360):
            return IsolatedCudaTarget(image=check.image, device=check.device)
        return None

    def available_languages(self) -> tuple[str, ...]:
        if not self.enabled or not self.isolation:
            return ()
        return tuple(
            name
            for name, runtime in self.isolated_runtimes.items()
            if runtime.available and runtime.version.strip()
        )


class FirstRunObservation(FirstRunCapabilities):
    observed_at: int
    fresh: bool


def record_first_run_probe(device, capabilities: FirstRunCapabilities | None, now: int) -> None:
    payload = capabilities.model_dump() if capabilities is not None else None
    if payload is None:
        device.first_run_probe = None
        device.first_run_probe_at = None
    elif (
        payload != device.first_run_probe
        or now - (device.first_run_probe_at or 0) >= PROFILE_TOUCH_SECONDS
    ):
        device.first_run_probe = payload
        device.first_run_probe_at = now


class DeviceInventoryItem(BaseModel):
    device_id: str
    state: Literal["pairing", "expired", "revoked", "unreported", "online", "offline"]
    last_seen_at: int | None
    profile: ExecutorProfile | None
    experiment_default: bool = False
    experiment_default_requires_cuda: bool = False
    first_run_probe: FirstRunObservation | None = None


def inventory_item(
    device, now: int, *, default_device_id: str | None = None,
    default: ExperimentDeviceDefaultRow | None = None,
) -> DeviceInventoryItem:
    if not device.token_hash:
        if not device.pairing_hash:
            state = "revoked"
        else:
            state = "pairing" if device.pairing_until > now else "expired"
    elif not device.profile:
        state = "unreported"
    elif (device.last_seen_at or 0) + PROFILE_ONLINE_SECONDS > now:
        state = "online"
    else:
        state = "offline"
    observation = None
    if (
        device.token_hash
        and device.first_run_probe is not None
        and device.first_run_probe_at is not None
    ):
        observation = FirstRunObservation(
            **device.first_run_probe,
            observed_at=device.first_run_probe_at,
            fresh=device.first_run_probe_at + PROFILE_ONLINE_SECONDS > now,
        )
    selected = device.id == (default.device_id if default is not None else default_device_id)
    return DeviceInventoryItem(
        device_id=device.id,
        state=state,
        last_seen_at=device.last_seen_at,
        profile=device.profile,
        experiment_default=selected,
        experiment_default_requires_cuda=selected and default is not None and default.requires_cuda,
        first_run_probe=observation,
    )


class FirstRunReadiness(BaseModel):
    code: Literal[
        "unreported",
        "offline",
        "probe_stale",
        "platform_unsupported",
        "isolation_disabled",
        "policy_unavailable",
        "harness_unsupported",
        "language_unavailable",
        "cuda_unavailable",
        "runtime_recheck",
        "ready",
        "revoked",
        "leased",
        "finished",
    ]
    message: str
    observed_at: int | None
    last_seen_at: int | None
    retry_at: int | None = None


def _unsupported_first_run_platform(profile: dict | None) -> bool:
    if not profile:
        return False
    system = profile.get("os", "").strip().lower()
    machine = profile.get("architecture", "").strip().lower()
    # Mirrors the fixed platform check for linux-bubblewrap-v1. A compatible
    # platform still needs a successful isolated interpreter probe.
    return bool(system and machine) and (system != "linux" or machine not in {"x86_64", "amd64"})


def _first_readiness(job, device, needs_harness, now):
    observed_at = device.first_run_probe_at if device else None
    seen = device.last_seen_at if device else None
    retry_at = None
    if job.status == "leased":
        code, message = "leased", "设备已领取实验，正在等待结果。"
    elif job.status != "queued":
        code, message = "finished", "本次设备执行已结束。"
    elif device is None or device.token_hash is None:
        code, message = "revoked", "设备配对已撤销。"
    elif seen is not None and seen + PROFILE_ONLINE_SECONDS <= now:
        code, message = "offline", "等待已配对设备恢复在线。"
    elif job.failure_reason == "runtime_lost" and job.lease_until > now:
        code, message = "runtime_recheck", "隔离运行时暂时不可用，等待设备重新自检。"
        retry_at = job.lease_until
    elif device.first_run_probe is None or observed_at is None:
        code, message = "unreported", "等待设备上报隔离首次执行能力。"
    elif observed_at + PROFILE_ONLINE_SECONDS <= now:
        code, message = "probe_stale", "设备在线，等待更新隔离运行时的自检记录。"
    else:
        capability = FirstRunCapabilities.model_validate(device.first_run_probe)
        languages = capability.available_languages()
        # Older standalone-only reports contain the isolation policy without
        # the Harness capability. Keep their existing language/upgrade diagnostics.
        if job.requires_cuda:
            target = capability.cuda_target(now)
            code = "cuda_unavailable"
            if not capability.isolated_cuda_first_runs:
                message = "设备尚未开启隔离 GPU 首跑。启动执行器时需同时指定 --isolated-first-runs 和 --isolated-cuda-image。"
            elif target is None:
                check = capability.isolated_cuda_preflight
                message = (
                    "等待设备更新 GPU 自检时间，请确认设备时钟与服务端一致。"
                    if check and check.cuda
                    else "指定镜像与显卡未通过容器自检，等待设备恢复。"
                )
            elif job.cuda_image and (target.image, target.device) != (
                job.cuda_image,
                job.cuda_device,
            ):
                message = (
                    f"等待原执行环境。镜像为 {job.cuda_image}，显卡选择器为 {job.cuda_device}。"
                )
            else:
                code, message = "ready", "隔离 GPU 已就绪，等待设备领取实验。"
        elif (
            job.language not in languages
            and (not capability.isolation or capability.harness_first_runs)
            and _unsupported_first_run_platform(device.profile)
        ):
            code, message = (
                "platform_unsupported",
                "当前执行器平台不支持隔离首次执行。可在本机 Linux x86_64 虚拟机中配对执行器并用 "
                "--isolated-first-runs 启动。请将实验分配给该设备。",
            )
        elif not capability.enabled:
            code, message = (
                "isolation_disabled",
                "设备在线，需以 --isolated-first-runs 启动执行器。",
            )
        elif not capability.isolation:
            code, message = "policy_unavailable", "等待设备上报受支持的隔离执行环境。"
        elif needs_harness and not capability.harness_first_runs:
            code, message = "harness_unsupported", "请更新设备执行器以支持 Harness 首次执行。"
        elif job.language not in languages:
            language = "Python" if job.language == "python" else "R"
            code, message = "language_unavailable", f"等待设备的隔离 {language} 运行时通过自检。"
        else:
            code, message = "ready", "隔离运行时已就绪，等待设备领取实验。"
    return FirstRunReadiness(
        code=code,
        message=message,
        observed_at=observed_at,
        last_seen_at=seen,
        retry_at=retry_at,
    )


def first_run_readiness_batch(db, jobs, *, now=None):
    if not jobs:
        return {}
    now = int(time.time()) if now is None else now
    devices = {
        d.id: d
        for d in db.scalars(
            select(ExecutorDeviceRow).where(
                ExecutorDeviceRow.id.in_({job.device_id for job in jobs})
            )
        )
    }
    harness_jobs = set(
        db.scalars(
            select(DeviceHarnessInvocationRow.job_id).where(
                DeviceHarnessInvocationRow.job_id.in_([job.id for job in jobs])
            )
        )
    )
    return {
        job.id: _first_readiness(job, devices.get(job.device_id), job.id in harness_jobs, now)
        for job in jobs
    }


def first_run_readiness(db, job, *, now=None) -> FirstRunReadiness:
    return first_run_readiness_batch(db, [job], now=now)[job.id]


def register_profile(db, device, profile: ExecutorProfile, now: int) -> None:
    payload = profile.model_dump()
    if payload != device.profile:
        device.profile = payload
        device.last_seen_at = now
        reject_unsupported_jobs(db, device)


def supports(profile: dict, method: str) -> bool:
    return method in profile["methods"] and bool(
        profile["languages"].get("python", {}).get("available")
    )


def reject_unsupported_jobs(db, device) -> None:
    if not device.profile:
        return
    methods = [method for method in device.profile["methods"] if supports(device.profile, method)]
    rejected = db.scalars(
        update(DeviceExperimentRow)
        .where(
            DeviceExperimentRow.device_id == device.id,
            DeviceExperimentRow.status == "queued",
            DeviceExperimentRow.spec["method"].as_string().not_in(methods),
        )
        .values(status="failed", error="设备当前环境不支持该实验方法，请更新设备后重试")
        .returning(DeviceExperimentRow.id)
    ).all()
    if rejected:
        db.execute(delete(DeviceOutputChunkRow).where(DeviceOutputChunkRow.job_id.in_(rejected)))
