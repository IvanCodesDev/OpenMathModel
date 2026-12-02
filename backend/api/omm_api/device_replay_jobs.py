"""Project completed experiment versions into the optional reproduction queue."""

import hashlib
import re
import time
from typing import Literal

from sqlalchemy import and_, case, func, literal, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .device_types import LEASE_SECONDS, MAX_ATTEMPTS, ReplayProgram
from .ids import new_id
from .orm import ArtifactRow, ExecutorDeviceRow, ProjectRow, StageOutputRow, TaskRunRow
from .orm import DeviceReplayAttemptRow as Attempt
from .orm import DeviceReplayJobRow as Job

CUDA_WITHDRAWAL_COOLDOWN_SECONDS = 15


def _requires_cuda():
    run = (
        select(TaskRunRow.id)
        .where(
            TaskRunRow.id == Job.run_id,
            TaskRunRow.params["device_replay"].as_string() == "cuda",
        )
        .correlate(Job)
        .exists()
    )
    return and_(Job.language == "python", run)


def replay_attempt_limit(*, withdrawing: bool = False):
    # retry_from belongs to the last explicit owner retry. Keep its idempotency
    # fence and the sequential delivery history independent of GPU availability.
    withdrawn = (
        select(func.count())
        .select_from(Attempt)
        .where(
            Attempt.job_id == Job.id,
            Attempt.delivery > Job.retry_from,
            Attempt.status == "withdrawn",
        )
        .correlate(Job)
        .scalar_subquery()
    )
    if withdrawing:
        # The attempt is still leased until the job transition succeeds.
        withdrawn = withdrawn + 1
    return Job.retry_from + MAX_ATTEMPTS + case((_requires_cuda(), withdrawn), else_=0)


def _program(db: Session, run: TaskRunRow, body: object) -> ReplayProgram:
    if not isinstance(body, dict) or not isinstance(body.get("replay_inputs"), dict):
        raise ValueError("该实验版本缺少固定输入快照")
    report = body.get("sandbox_report")
    if not isinstance(report, dict) or report.get("status") != "passed":
        raise ValueError("该实验版本缺少通过验收的脚本")
    paths, adopted = body.get("adopted_output_paths"), report.get("adopted_artifacts")
    if not (
        isinstance(adopted, list)
        and 1 <= len(adopted) <= 16
        and all(isinstance(item, str) for item in adopted)
        and isinstance(paths, dict)
        and set(paths) == set(adopted)
    ):
        raise ValueError("需要 1 至 16 项采用产物及其完整路径")
    language = body.get("language", "python")
    if language not in ("python", "r", "matlab"):
        raise ValueError("设备自动复算支持 Python、R 和本机 MATLAB")
    ident = report.get("final_code_artifact")
    row = db.get(ArtifactRow, ident) if isinstance(ident, str) else None
    if not (
        row
        and row.kind == "code"
        and row.run_id == run.id
        and row.project_id == run.project_id
        and row.status == "READY"
        and re.fullmatch("[0-9a-f]{64}", row.sha256 or "")
    ):
        raise ValueError("缺少本次实验已登记的最终脚本或摘要")
    return ReplayProgram(language=language, code_sha256=row.sha256)


def enqueue_stage(
    db: Session, run: TaskRunRow, stage: StageOutputRow, *, lane_id: str | None = None
) -> None:
    # Flush the parent and the preceding ARTIFACT_PRODUCED events before inserting jobs.
    db.flush()
    branches = stage.content.get("lane_outputs")
    lanes = branches if isinstance(branches, dict) and branches else {"": stage.content}
    if lane_id is not None:
        if lane_id not in lanes:
            raise ValueError("该实验版本没有指定的子问题")
        lanes = {lane_id: lanes[lane_id]}
    table = Job.__table__
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    for lane, body in lanes.items():
        values = dict(
            id=new_id("rep"),
            run_id=run.id,
            stage_output_id=stage.id,
            stage_version=stage.version,
            lane_id=lane or None,
            lane_key=hashlib.sha256(lane.encode()).hexdigest(),
            status="queued",
            created_at=int(time.time()),
            attempts=0,
            retry_from=0,
            lease_until=0,
        )
        try:
            if len(lane) > 200:
                raise ValueError("子问题标识超过设备复算清单的 200 字符上限")
            program = _program(db, run, body)
            values.update(program.model_dump())
        except ValueError as exc:
            values.update(status="unavailable", error=str(exc))
        # Concurrent requests may schedule the same historical stage, or a purge may
        # have removed it since lookup. Never resurrect a job or replace a live lease.
        source = (
            select(*(literal(value, type_=table.c[key].type) for key, value in values.items()))
            .select_from(StageOutputRow)
            .join(TaskRunRow)
            .where(
                StageOutputRow.id == stage.id,
                TaskRunRow.id == run.id,
                TaskRunRow.status != "CANCELLED",
            )
        )
        db.execute(
            insert(table)
            .from_select(list(values), source)
            .on_conflict_do_nothing(index_elements=[table.c.stage_output_id, table.c.lane_key])
        )


def finish_replay_attempt(
    db: Session, job_id: str, delivery: int, status: str, ended_at: int, error: str | None = None
) -> None:
    db.execute(
        update(Attempt)
        .where(
            Attempt.job_id == job_id,
            Attempt.delivery == delivery,
            Attempt.status == "leased",
        )
        .values(status=status, ended_at=ended_at, error=error)
    )


def release_replays(db: Session, scope, reason: Literal["expired", "revoked"], now: int) -> None:
    exhausted = Job.attempts >= replay_attempt_limit()
    candidates = update(Job).where(scope, Job.status == "leased")
    if reason == "expired":
        candidates = candidates.where(Job.lease_until <= now)
    rows = db.execute(
        candidates.values(
            device_id=None,
            lease_hash=None,
            lease_until=0,
            task_sha256=None,
            status=case((exhausted, "failed"), else_="queued"),
            error=case((exhausted, "设备领取后未完成。已达重试上限"), else_=None),
        ).returning(Job.id, Job.attempts)
    ).all()
    for job_id, delivery in rows:
        finish_replay_attempt(db, job_id, delivery, reason, now)


def expire_replays(db: Session, scope, now: int) -> None:
    expired = select(Job.id).where(scope, Job.status == "leased", Job.lease_until <= now)
    if db.scalar(select(expired.exists())):
        release_replays(db, scope, "expired", now)


def cancel_replays(db: Session, scope, now: int) -> None:
    rows = db.execute(
        update(Job)
        .where(scope, Job.status.in_(("queued", "leased")))
        .values(status="cancelled", lease_hash=None)
        .returning(Job.id, Job.attempts)
    ).all()
    for job_id, delivery in rows:
        if delivery:
            finish_replay_attempt(db, job_id, delivery, "cancelled", now)


def _claimable():
    return and_(Job.status == "queued", Job.attempts < replay_attempt_limit())


def replay_candidate(
    db: Session,
    device: ExecutorDeviceRow,
    programs: list[tuple[str, str]],
    fingerprint: str,
    now: int,
    *,
    native_cuda: bool = False,
):
    owned = select(TaskRunRow.id).join(ProjectRow).where(ProjectRow.owner == device.owner)
    scope = and_(Job.run_id.in_(owned), tuple_(Job.language, Job.code_sha256).in_(programs))
    expire_replays(db, scope, now)
    rejected_attempt = and_(Attempt.status == "unsupported", Attempt.profile_sha256 == fingerprint)
    if native_cuda:
        recent_withdrawal = and_(
            _requires_cuda(),
            Attempt.status == "withdrawn",
            Attempt.ended_at > now - CUDA_WITHDRAWAL_COOLDOWN_SECONDS,
        )
        rejected_attempt = or_(rejected_attempt, recent_withdrawal)
    else:
        scope = and_(scope, ~_requires_cuda())
    incompatible = (
        select(Attempt.job_id)
        .where(
            Attempt.job_id == Job.id,
            Attempt.device_id == device.id,
            rejected_attempt,
        )
        .exists()
    )
    return select(literal("replay").label("kind"), Job.id, Job.created_at).where(
        scope,
        ~incompatible,
        _claimable(),
    )


def reserve_replay(
    db: Session,
    device: ExecutorDeviceRow,
    job_id: str,
    lease: str,
    lease_hash: str,
    fingerprint: str,
    now: int,
    *,
    native_cuda: bool = False,
) -> dict | None:
    # Mutable predicates must apply directly to the row after a competing writer commits.
    job = db.scalars(
        update(Job)
        .where(Job.id == job_id, _claimable())
        .values(
            device_id=device.id,
            status="leased",
            lease_hash=lease_hash,
            lease_until=now + LEASE_SECONDS,
            attempts=Job.attempts + 1,
            task_sha256=None,
            error=None,
        )
        .returning(Job)
        .execution_options(synchronize_session=False)
    ).one_or_none()
    if job is None:
        return None
    db.add(
        Attempt(
            job_id=job.id,
            delivery=job.attempts,
            device_id=device.id,
            lease_hash=lease_hash,
            profile_sha256=fingerprint,
            claimed_at=now,
            status="leased",
        )
    )
    cuda_fields = {}
    if native_cuda and job.language == "python":
        cuda_fields["cuda_evidence"] = True
        mode = db.scalar(select(TaskRunRow.params["device_replay"].as_string()).where(
            TaskRunRow.id == job.run_id
        ))
        if mode == "cuda":
            cuda_fields["requires_cuda"] = True
    return dict(
        kind="replay",
        id=job.id,
        lease=lease,
        run_id=job.run_id,
        stage_output_id=job.stage_output_id,
        stage_version=job.stage_version,
        lane_id=job.lane_id,
        language=job.language,
        code_sha256=job.code_sha256,
        **cuda_fields,
    )
