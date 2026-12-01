"""Change a pending baseline's executor while keeping the approved input and method pinned."""

import time

from omm_agent_core import TaskState
from sqlalchemy import update
from sqlalchemy.orm import Session

from .device_experiment import SPEC
from .device_experiment_store import (
    enqueue_spec,
    find_job,
    keep_verified_result,
    paired_device,
    pinned_input,
    retry_baseline,
)
from .device_leases import finish_attempt
from .device_profiles import supports
from .device_workflow_status import DeviceBaselineStatus, baseline_status
from .engine_glue import open_engine
from .errors import ConflictError
from .events import lock_run
from .orm import TaskRunRow


def reassign_baseline(
    db: Session,
    run: TaskRunRow,
    device_id: str,
    expected_version: int,
    blobs,
) -> DeviceBaselineStatus:
    if db.get_bind().dialect.name == "sqlite":
        # Serialize the compare-and-swap before reading the current assignment.
        db.execute(
            update(TaskRunRow)
            .where(TaskRunRow.id == run.id)
            .values(current_node=TaskRunRow.current_node)
        )
    else:
        lock_run(db, run.id)
    db.refresh(run)
    status = baseline_status(db, run)
    if status is None:
        raise ConflictError("此任务未配置设备基线")
    if status.device_id == device_id and status.assignment_version in (
        expected_version,
        expected_version + 1,
    ):
        return status
    if status.assignment_version != expected_version:
        raise ConflictError("设备指派已变化，请读取最新状态")
    if run.current_node != TaskState.EXPERIMENTING.value or run.status not in (
        "RUNNING",
        "PAUSED",
        "FAILED",
    ):
        raise ConflictError("仅可在实验阶段改派尚未采用的设备基线")

    engine, snapshot = open_engine(db, run)
    plan = snapshot.inputs["device_baseline"]
    if snapshot.outputs.get("EXPERIMENTING", {}).get("device_baseline"):
        raise ConflictError("当前实验已采用设备报告")
    if any(
        step.state is TaskState.EXPERIMENTING and step.status.value == "RUNNING"
        for step in snapshot.steps
    ):
        raise ConflictError("当前实验步骤已经开始")
    device = paired_device(db, run, device_id)
    spec = SPEC.validate_python(plan["spec"])
    if device.profile and not supports(device.profile, spec.method):
        raise ConflictError("目标设备当前环境不支持该实验方法")
    old = find_job(db, run, plan["device_id"], spec)
    if old is not None:
        # Serialize result publication against cancellation. A returned, valid result wins.
        db.refresh(old, with_for_update=True)
        old.workflow_wait = False
        if old.status == "completed" and keep_verified_result(blobs, db, old):
            raise ConflictError("原设备已有可复核报告，可继续采用")
        if old.status in ("queued", "leased"):
            old.status, old.lease_hash = "cancelled", None
            finish_attempt(db, old.id, "cancelled", int(time.time()), error="用户改派设备")
            db.flush()

    target_job, created = enqueue_spec(db, run, device.id, spec)
    if not created:
        retry_baseline(db, run, {**plan, "device_id": device.id}, blobs)
    target_job.workflow_wait = target_job.status in ("queued", "leased")
    pinned_input(blobs, db, target_job)
    engine.reassign_device_baseline(snapshot, device.id)
    if run.status == "FAILED":
        engine.retry(snapshot)
    db.flush()
    return baseline_status(db, run)
