"""Leased, authenticated transport for background experiment reproductions."""

import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.orm import Session

from ..db import get_session
from ..deps import AuthContext, get_auth_context
from ..device_leases import LEASE_SECONDS, Lease, current_lease, digest
from ..device_replay_jobs import (
    cancel_replays,
    enqueue_stage,
    expire_replays,
    finish_replay_attempt,
    replay_attempt_limit,
)
from ..device_types import MAX_ATTEMPTS
from ..errors import ApiError, ConflictError, NotFoundError
from ..events import lock_run
from ..orm import DeviceReplayAttemptRow as Attempt
from ..orm import DeviceReplayJobRow as Job
from ..orm import ExecutorDeviceRow, StageOutputRow, TaskRunRow
from ..stage_versions import verified_stage_content
from .device_probes import bearer, device_auth
from .stage_outputs import checked_result, replay_package, uploaded_archive
from .task_runs import get_owned_run

router = APIRouter(prefix="/v1", tags=["device-execution"])
BASE = "/device-replays/{job_id}"
JOBS = "/task-runs/{run_id}/stage-outputs/EXPERIMENTING/replay-jobs"
OwnerSession = Annotated[AuthContext, Depends(get_auth_context)]
DatabaseSession = Annotated[Session, Depends(get_session)]
PairedDevice = Annotated[ExecutorDeviceRow, Depends(device_auth)]


class ReplayJobView(BaseModel):
    id: str
    run_id: str
    stage_output_id: str
    stage_version: int
    lane_id: str | None
    device_id: str | None
    status: Literal["queued", "leased", "completed", "failed", "cancelled", "unavailable"]
    attempts: int
    language: str | None
    code_sha256: str | None
    result_sha256: str | None
    error: str | None
    requires_cuda: bool = False

    @classmethod
    def for_run(cls, job: Job, run: TaskRunRow):
        view = cls.model_validate(job, from_attributes=True)
        view.requires_cuda = _requires_cuda(job, run)
        return view


def _requires_cuda(job: Job, run: TaskRunRow) -> bool:
    return job.language == "python" and (run.params or {}).get("device_replay") == "cuda"


class ReplayFailure(Lease):
    message: str = Field(min_length=1, max_length=500)
    reason: Literal["failed", "unsupported", "withdrawn"] = "failed"


class ReplayAttemptView(BaseModel):
    delivery: int
    device_id: str
    profile_sha256: str
    status: Literal[
        "leased",
        "expired",
        "revoked",
        "failed",
        "unsupported",
        "withdrawn",
        "completed",
        "cancelled",
    ]
    claimed_at: int
    ended_at: int | None
    error: str | None


class RetryReplay(BaseModel):
    expected_attempts: int = Field(ge=1, le=2**31 - 1 - MAX_ATTEMPTS)


def _lock_replay_run(db: Session, ctx: AuthContext, run_id: str) -> TaskRunRow:
    run = get_owned_run(db, ctx, run_id)
    if lock_run(db, run_id) is None:
        raise NotFoundError("任务不存在")
    db.refresh(run)
    if run.status == "CANCELLED":
        raise ConflictError("该建模任务已取消")
    return run


@router.get(JOBS, response_model=list[ReplayJobView])
def list_jobs(
    run_id: str,
    ctx: OwnerSession,
    db: DatabaseSession,
    response: Response,
    version: int | None = Query(None, ge=1, le=2**31 - 1),
    lane_id: str | None = Query(None, min_length=1, max_length=200),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=2**31 - 1),
):
    run = get_owned_run(db, ctx, run_id)
    response.headers["Cache-Control"] = "private, no-store"
    scope = Job.run_id == run_id
    expire_replays(db, scope, int(time.time()))
    query = select(Job).where(scope)
    if version is not None:
        query = query.where(Job.stage_version == version)
    if lane_id is not None:
        query = query.where(Job.lane_id == lane_id)
    rows = db.scalars(
        query.order_by(Job.stage_version.desc(), Job.lane_id).offset(offset).limit(limit)
    )
    return [ReplayJobView.for_run(row, run) for row in rows]


@router.post(JOBS, response_model=list[ReplayJobView])
def schedule_version(
    run_id: str,
    ctx: OwnerSession,
    db: DatabaseSession,
    version: int = Query(ge=1, le=2**31 - 1),
    lane_id: str | None = Query(None, min_length=1, max_length=200),
):
    """Schedule an existing version once, preserving each lane's previous result or lease."""
    run = _lock_replay_run(db, ctx, run_id)
    stage = db.scalar(
        select(StageOutputRow).where(
            StageOutputRow.run_id == run.id,
            StageOutputRow.node == "EXPERIMENTING",
            StageOutputRow.version == version,
        )
    )
    if stage is None:
        raise NotFoundError("该实验版本不存在")
    try:
        verified_stage_content(stage)
    except ValueError as exc:
        raise ConflictError(str(exc)) from exc
    try:
        enqueue_stage(db, run, stage, lane_id=lane_id)
    except ValueError as exc:
        raise NotFoundError(str(exc)) from exc
    jobs = select(Job).where(Job.stage_output_id == stage.id)
    if lane_id is not None:
        jobs = jobs.where(Job.lane_id == lane_id)
    rows = db.scalars(jobs.order_by(Job.lane_id)).all()
    if not rows:
        raise ConflictError("该实验版本在排队前已被取消或清理")
    return [ReplayJobView.for_run(row, run) for row in rows]


@router.get(JOBS + "/{job_id}/attempts", response_model=list[ReplayAttemptView])
def attempts(
    run_id: str,
    job_id: str,
    ctx: OwnerSession,
    db: DatabaseSession,
    response: Response,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=2**31 - 1),
):
    get_owned_run(db, ctx, run_id)
    response.headers["Cache-Control"] = "private, no-store"
    scope = and_(Job.id == job_id, Job.run_id == run_id)
    if db.scalar(select(Job.id).where(scope)) is None:
        raise NotFoundError("该任务没有这项复算作业")
    expire_replays(db, scope, int(time.time()))
    return db.scalars(
        select(Attempt)
        .where(Attempt.job_id == job_id)
        .order_by(Attempt.delivery)
        .offset(offset)
        .limit(limit)
    ).all()


@router.post(JOBS + "/{job_id}/cancel", response_model=ReplayJobView)
def cancel_job(
    run_id: str,
    job_id: str,
    ctx: OwnerSession,
    db: DatabaseSession,
):
    run = get_owned_run(db, ctx, run_id)
    scope = and_(Job.id == job_id, Job.run_id == run_id)
    cancel_replays(db, scope, int(time.time()))
    row = db.scalar(select(Job).where(scope))
    if row is None:
        raise NotFoundError("该任务没有这项复算作业")
    if row.status != "cancelled":
        raise ConflictError("该复算作业已结束")
    return ReplayJobView.for_run(row, run)


@router.post(JOBS + "/{job_id}/retry", response_model=ReplayJobView)
def retry_job(
    run_id: str,
    job_id: str,
    body: RetryReplay,
    ctx: OwnerSession,
    db: DatabaseSession,
):
    run = _lock_replay_run(db, ctx, run_id)
    scope = and_(Job.id == job_id, Job.run_id == run_id)
    expire_replays(db, scope, int(time.time()))
    # The attempt observed by the owner fences duplicate or delayed requests.
    db.execute(
        update(Job)
        .where(
            scope,
            Job.status == "failed",
            Job.attempts == body.expected_attempts,
            Job.run_id.in_(select(TaskRunRow.id).where(TaskRunRow.status != "CANCELLED")),
        )
        .values(
            status="queued",
            retry_from=body.expected_attempts,
            device_id=None,
            lease_hash=None,
            lease_until=0,
            task_sha256=None,
            error=None,
        )
    )
    row = db.scalar(select(Job).where(scope))
    if row is None:
        raise NotFoundError("该任务没有这项复算作业")
    if row.retry_from != body.expected_attempts or row.status == "cancelled":
        raise ConflictError("该复算作业的状态或领取次数已变化")
    return ReplayJobView.for_run(row, run)


def _change(db, device, job_id, lease, **values):
    delivery = db.scalar(
        update(Job)
        .where(*current_lease(device, job_id, lease, Job))
        .values(**values)
        .returning(Job.attempts)
        .execution_options(synchronize_session=False)
    )
    if delivery is None:
        raise ConflictError("设备复算租约已失效")
    return delivery


@router.post(
    BASE + "/package",
    response_class=Response,
    responses={
        200: {"content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}
    },
)
def download(
    job_id: str,
    body: Lease,
    request: Request,
    device: PairedDevice,
    db: DatabaseSession,
    preserve_output_layout: bool = False,
):
    job = db.scalar(select(Job).where(*current_lease(device, job_id, body.lease, Job)))
    if job is None:
        raise ConflictError("设备复算租约已失效")
    run = db.get(TaskRunRow, job.run_id)
    if run is None:
        raise ConflictError("复算所属任务已被清理")
    try:
        package = replay_package(
            db,
            run,
            request.app.state.blobs,
            job.stage_version,
            job.lane_id,
            job=job,
            preserve_output_layout=preserve_output_layout,
        )
    except NotFoundError as exc:
        raise ConflictError("复算所属实验版本已被清理") from exc
    except ConflictError as exc:
        raise ApiError(422, "REPLAY_UNAVAILABLE", exc.message) from exc
    manifest_hash = package.headers["X-Task-Sha256"]
    pinned = db.scalar(
        update(Job)
        .where(
            *current_lease(device, job_id, body.lease, Job),
            or_(Job.task_sha256.is_(None), Job.task_sha256 == manifest_hash),
        )
        .values(task_sha256=manifest_hash, lease_until=int(time.time()) + LEASE_SECONDS)
        .returning(Job.id)
        .execution_options(synchronize_session=False)
    )
    if pinned is None:
        raise ConflictError("设备复算租约已失效或已领取不同的复算任务包")
    return package


@router.post(BASE + "/heartbeat", status_code=204)
def heartbeat(
    job_id: str,
    body: Lease,
    device: PairedDevice,
    db: DatabaseSession,
):
    try:
        _change(db, device, job_id, body.lease, lease_until=int(time.time()) + LEASE_SECONDS)
    except ConflictError:
        # The worker keeps renewing during upload. Its last heartbeat can arrive just
        # after the server committed that same lease's successful result.
        if not db.scalar(
            select(Job.id).where(
                Job.id == job_id,
                Job.device_id == device.id,
                Job.lease_hash == digest(body.lease),
                Job.status == "completed",
            )
        ):
            raise


@router.post(BASE + "/fail", status_code=204)
def fail(
    job_id: str,
    body: ReplayFailure,
    device: PairedDevice,
    db: DatabaseSession,
):
    if db.scalar(
        select(Attempt.delivery).where(
            Attempt.job_id == job_id,
            Attempt.device_id == device.id,
            Attempt.status == body.reason,
            Attempt.lease_hash == digest(body.lease),
            Attempt.error == body.message,
        )
    ):
        return
    values = {"status": "failed", "error": body.message}
    if body.reason in ("unsupported", "withdrawn"):
        limit = replay_attempt_limit(withdrawing=body.reason == "withdrawn")
        values.update(
            status=case((Job.attempts >= limit, "failed"), else_="queued"),
            lease_hash=None,
            lease_until=0,
            device_id=None,
            task_sha256=None,
        )
    delivery = _change(db, device, job_id, body.lease, **values)
    finish_replay_attempt(db, job_id, delivery, body.reason, int(time.time()), body.message)


@router.post(
    BASE + "/result",
    status_code=204,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
)
async def submit(
    job_id: str,
    request: Request,
    lease: Annotated[str, Header(alias="X-Replay-Lease", min_length=1, max_length=128)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
):
    factory = request.app.state.db.session_factory

    def authorized_job(db):
        device = device_auth(credentials, db)
        row = db.scalar(
            select(Job)
            .with_for_update()
            .where(
                Job.id == job_id,
                Job.device_id == device.id,
                Job.lease_hash == digest(lease),
                or_(
                    Job.status == "completed",
                    and_(Job.status == "leased", Job.lease_until > int(time.time())),
                ),
            )
        )
        if row is None or row.task_sha256 is None:
            raise ConflictError("设备复算租约已失效或尚未领取任务包")
        return device, row

    def preflight():
        with factory.begin() as db:
            authorized_job(db)

    await run_in_threadpool(preflight)
    async with uploaded_archive(request) as (archive, sha256):

        def finish():
            with factory.begin() as db:
                device, job = authorized_job(db)
                if job.status == "completed":
                    if job.result_sha256 != sha256:
                        raise ConflictError("该租约已经提交了不同的结果包")
                    return
                run = db.get(TaskRunRow, job.run_id)
                if run is None:
                    raise ConflictError("复算所属任务已被清理")
                try:
                    report = checked_result(
                        db,
                        run,
                        request.app.state.blobs,
                        archive,
                        sha256,
                        expected_task_sha256=job.task_sha256,
                    )
                except NotFoundError as exc:
                    raise ConflictError("复算所属实验版本已被清理") from exc
                except ConflictError as exc:
                    raise ApiError(422, "REPLAY_UNAVAILABLE", exc.message) from exc
                environment = report.device_reported_environment
                if _requires_cuda(job, run) and not (environment and environment.cuda):
                    raise ApiError(
                        422, "REPLAY_CUDA_REQUIRED", "该 Python 复算需要 CUDA 张量自检记录",
                    )
                if (
                    report.task_sha256 != job.task_sha256
                    or report.coverage != "all_adopted_outputs"
                    or report.stage_output_id != job.stage_output_id
                    or report.lane_id != job.lane_id
                ):
                    raise ApiError(422, "REPLAY_TASK_MISMATCH", "结果未对应领取的完整实验任务")
                delivery = _change(
                    db, device, job_id, lease, status="completed", result_sha256=sha256
                )
                finish_replay_attempt(db, job.id, delivery, "completed", int(time.time()))

        await run_in_threadpool(finish)
