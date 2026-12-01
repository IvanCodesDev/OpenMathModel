"""Read-only snapshot used by the task API and task conversation."""

import time
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .device_experiment import SPEC, ExperimentSpec, OutputName, output_names
from .device_experiment_store import baseline_plan, find_job
from .device_profiles import inventory_item, supports
from .device_reproduction import CHUNK_BYTES
from .orm import DeviceExperimentAttemptRow as Attempt
from .orm import DeviceOutputChunkRow as Chunk
from .orm import ExecutorDeviceRow, StageOutputRow, TaskRunRow


class VerificationCheck(BaseModel):
    checked_at: int
    status: Literal["passed", "failed"]
    detail: str | None = None


class TransferFileStatus(BaseModel):
    name: OutputName
    received_bytes: int = 0
    size_bytes: int | None = None
    reused_bytes: int | None = None


class DeviceTransferStatus(BaseModel):
    attempt_id: int
    delivery: int
    files: list[TransferFileStatus]
    complete_files: int
    received_bytes: int
    total_bytes: int | None
    published: bool


class DeviceBaselineStatus(BaseModel):
    device_id: str
    device_state: Literal[
        "online", "offline", "unreported", "revoked", "missing", "pairing", "expired"
    ]
    selection: Literal["specified", "compatible", "reassigned"]
    assignment_version: int
    spec: ExperimentSpec
    phase: Literal[
        "planned",
        "queued",
        "leased",
        "lease_expired",
        "returned",
        "verified",
        "adopted",
        "verification_failed",
        "failed",
        "cancelled",
    ]
    message: str
    job_id: str | None = None
    artifact_id: str | None = None
    report_sha256: str | None = None
    error: str | None = None
    last_verification: VerificationCheck | None = None
    adopted_version: int | None = None
    transfer: DeviceTransferStatus | None = None


def transfer_status(db, job) -> DeviceTransferStatus | None:
    # An explicit repair resets the retry budget and can reuse a delivery number.
    attempt = db.scalar(
        select(Attempt)
        .where(Attempt.job_id == job.id, Attempt.delivery == job.attempts)
        .order_by(Attempt.id.desc())
        .limit(1)
    )
    if not attempt or not attempt.chunked_outputs:
        return None
    names = output_names(job.spec, multi=True, rows=attempt.chunked_rows)
    files = {name: TransferFileStatus(name=name) for name in names}
    published = attempt.status == "completed"
    if published:
        refs = attempt.output_files or ()
        if len(refs) != len(names):
            return None
        for name, ref in zip(names, refs, strict=True):
            if not isinstance(ref, dict) or ref.get("name") != name:
                return None
            size = ref.get("size_bytes")
            if type(size) is not int or size <= 0:
                return None
            files[name].size_bytes = files[name].received_bytes = size
    elif job.status in ("leased", "queued"):
        # Contiguous chunks allow metadata-only accounting, including the short final chunk.
        parts = db.execute(
            select(Chunk.name, Chunk.total_size, func.max(Chunk.offset))
            .where(Chunk.job_id == job.id)
            .group_by(Chunk.name, Chunk.total_size)
        )
        for name, size, last in parts:
            if name in files:
                files[name].size_bytes = size
                files[name].received_bytes = min(size, last + CHUNK_BYTES)
    for record in attempt.execution_events or ():
        event = record["event"]
        if event["kind"] == "output_transferred":
            files[event["name"]].reused_bytes = event["reused_bytes"]
    sizes = [item.size_bytes for item in files.values()]
    return DeviceTransferStatus(
        attempt_id=attempt.id,
        delivery=attempt.delivery,
        files=list(files.values()),
        complete_files=sum(f.received_bytes == f.size_bytes for f in files.values()),
        received_bytes=sum(f.received_bytes for f in files.values()),
        total_bytes=None if None in sizes else sum(sizes),
        published=published,
    )


def baseline_status(db: Session, run: TaskRunRow) -> DeviceBaselineStatus | None:
    plan = baseline_plan(db, run)
    if not plan:
        return None
    now = int(time.time())
    spec = SPEC.validate_python(plan["spec"])
    device = db.get(ExecutorDeviceRow, plan["device_id"])
    device_state = inventory_item(device, now).state if device is not None else "missing"
    job = find_job(db, run, plan["device_id"], spec)
    detail = {
        "device_id": plan["device_id"],
        "device_state": device_state,
        "spec": spec,
        "selection": plan.get("selection", "specified"),
        "assignment_version": plan.get("assignment_version", 1),
    }
    if job is None:
        phase, message = "planned", "方案已固定设备和输入，基线作业尚未派发。"
        if run.status == "CANCELLED":
            phase, message = "cancelled", "任务已取消，设备基线未派发。"
        elif run.current_node == "EXPERIMENTING":
            if device_state in ("revoked", "missing"):
                phase, message = (
                    "failed",
                    "原设备已失去配对，实验无法派发。可改派给另一台已配对设备。",
                )
            elif device.profile and not supports(device.profile, spec.method):
                phase, message = "failed", "设备当前无法执行已选方法。可恢复设备环境或改派设备。"
    elif job.status == "queued":
        phase, message = (
            "queued",
            {
                "online": "设备基线已排队，等待在线设备领取。",
                "offline": "设备基线已排队，等待配对设备重新上线。",
            }.get(device_state, "设备基线已排队，等待配对设备领取。"),
        )
    elif job.status == "leased":
        phase, message = (
            ("leased", "设备已领取基线作业，正在等待回传。")
            if job.lease_until > now
            else ("lease_expired", "设备作业的租约已到期，等待调度器处理。")
        )
    elif job.status == "completed":
        last_check = db.scalar(
            select(Attempt.last_verification)
            .where(
                Attempt.job_id == job.id,
                Attempt.artifact_id == job.artifact_id,
                Attempt.output_sha256 == job.output_sha256,
                Attempt.status == "completed",
            )
            .order_by(Attempt.id.desc())
            .limit(1)
        )
        baseline = StageOutputRow.content["device_baseline"]
        version = db.scalar(
            select(StageOutputRow.version)
            .where(
                StageOutputRow.run_id == run.id,
                StageOutputRow.node == "EXPERIMENTING",
                StageOutputRow.status == "current",
                baseline["job_id"].as_string() == job.id,
                baseline["artifact_id"].as_string() == job.artifact_id,
                baseline["sha256"].as_string() == job.output_sha256,
            )
            .order_by(StageOutputRow.version.desc())
            .limit(1)
        )
        detail.update(last_verification=last_check, adopted_version=version)
        if last_check and last_check["status"] == "failed":
            phase, message = "verification_failed", "设备报告最近一次复核失败。"
            detail["error"] = last_check.get("detail")
        elif version is not None:
            phase, message = "adopted", f"实验阶段的当前版本 v{version} 已采用复核后的设备报告。"
        elif last_check and last_check["status"] == "passed":
            phase, message = "verified", "设备报告已通过原始数据复算。"
        else:
            phase, message = "returned", "设备报告已回传，尚无独立复核记录。"
    elif job.status == "cancelled":
        phase = "cancelled"
        message = (
            "原设备已解绑，基线作业已取消。可改派给另一台已配对设备。"
            if device_state == "revoked" and run.status != "CANCELLED"
            else "设备基线作业已取消。"
        )
    else:
        phase, message = "failed", "设备基线作业执行失败。"
        detail["error"] = job.error
    if job is not None:
        detail.update(job_id=job.id, artifact_id=job.artifact_id, report_sha256=job.output_sha256)
        transfer = transfer_status(db, job)
        detail["transfer"] = transfer
        if transfer and transfer.received_bytes and phase in ("leased", "queued", "lease_expired"):
            message += (
                f" 服务端已收 {transfer.received_bytes:,} 字节，"
                f"{transfer.complete_files}/{len(transfer.files)} 个文件已传齐。"
            )
    return DeviceBaselineStatus(**detail, phase=phase, message=message)
