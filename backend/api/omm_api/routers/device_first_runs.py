"""Owner-requested isolated first executions and device-authenticated transport."""

import hashlib
import time
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from ..db import get_session
from ..deps import AuthContext, get_auth_context
from ..device_first_artifacts import FirstRunArtifacts, enqueue_first_artifacts
from ..device_first_jobs import (
    RUNTIME_RECHECK_SECONDS,
    enqueue_first,
    expire_first,
    pinned_cuda_target,
)
from ..device_leases import Lease, current_lease, digest
from ..device_profiles import FirstRunReadiness, first_run_readiness, first_run_readiness_batch
from ..device_script import inspect_first_run, verify_first_run
from ..device_types import LEASE_SECONDS, MAX_ATTEMPTS, IsolatedCudaTarget
from ..errors import ApiError, ConflictError, NotFoundError
from ..events import lock_run
from ..orm import DeviceFirstRunRow as Job
from ..orm import DeviceHarnessInvocationRow as Invocation
from ..orm import ExecutorDeviceRow, TaskRunRow
from .device_probes import bearer, device_auth, owned_device
from .stage_outputs import uploaded_archive
from .task_runs import get_owned_run

router = APIRouter(prefix="/v1", tags=["device-execution"])
JOBS = "/task-runs/{run_id}/device-first-runs"
BASE = "/device-first-runs/{job_id}"
Database = Annotated[Session, Depends(get_session)]
Owner = Annotated[AuthContext, Depends(get_auth_context)]
Device = Annotated[ExecutorDeviceRow, Depends(device_auth)]
ZIP_TYPE = "application/zip"
ZIP_SCHEMA = {"content": {ZIP_TYPE: {"schema": {"type": "string", "format": "binary"}}}}
ZIP_BODY = {"requestBody": {"required": True, **ZIP_SCHEMA}}
HASH_HEADER = {"schema": {"type": "string", "pattern": "^[0-9a-f]{64}$"}}


class FirstRunView(BaseModel):
    id: str
    run_id: str
    device_id: str
    language: Literal["python", "r"]
    task_sha256: str
    code_sha256: str
    status: Literal["queued", "leased", "completed", "failed", "cancelled"]
    attempts: int
    error: str | None
    failure_reason: Literal["failed", "unsupported", "expired", "runtime_lost"] | None
    result_sha256: str | None
    readiness: FirstRunReadiness | None = None
    requires_cuda: bool = False
    cuda_target: IsolatedCudaTarget | None = None


class FirstFailure(Lease):
    message: str = Field(min_length=1, max_length=500)
    reason: Literal["failed", "unsupported", "runtime_lost"] = "failed"


class RetryFirst(BaseModel):
    expected_attempts: int = Field(ge=1, le=2**31 - 1 - MAX_ATTEMPTS)


def _owned(db, ctx, run_id, job_id, *, reconcile=True):
    get_owned_run(db, ctx, run_id)
    scope = and_(Job.id == job_id, Job.run_id == run_id)
    if reconcile:
        expire_first(db, scope, int(time.time()))
    job = db.scalar(select(Job).where(scope))
    if job is None:
        raise NotFoundError("建模任务没有这项设备执行记录")
    return job


def _job_view(db, job, readiness_by_id=None):
    view = FirstRunView.model_validate(job, from_attributes=True)
    if job.cuda_image is not None:
        view.cuda_target = pinned_cuda_target(job)
    if job.status in ("queued", "leased"):
        view.readiness = (
            first_run_readiness(db, job) if readiness_by_id is None else readiness_by_id.get(job.id)
        )
    return view


def _change(db, device, job_id, lease, **values):
    count = db.scalar(
        update(Job)
        .where(*current_lease(device, job_id, lease, Job))
        .values(**values)
        .returning(Job.attempts)
        .execution_options(synchronize_session=False)
    )
    if count is None:
        raise ConflictError("设备执行租约已失效")


def _finished(db, device, job_id, lease, status, *conditions):
    return db.scalar(
        select(Job.id).where(
            Job.id == job_id,
            Job.device_id == device.id,
            Job.lease_hash == digest(lease),
            Job.status == status,
            *conditions,
        )
    )


def _active_target(db, ctx, run_id, device_id):
    run = get_owned_run(db, ctx, run_id)
    if lock_run(db, run_id) is None:
        raise NotFoundError("任务不存在")
    db.refresh(run)
    device = owned_device(device_id, ctx, db)
    if run.status == "CANCELLED" or not device.token_hash:
        raise ConflictError("需要有效的设备配对和未取消的建模任务")
    return run, device


@router.post(JOBS + "/from-artifacts", response_model=FirstRunView)
def enqueue_artifacts(
    run_id: str,
    device_id: Annotated[str, Query(min_length=1, max_length=64)],
    body: FirstRunArtifacts,
    request: Request,
    ctx: Owner,
    db: Database,
):
    run, device = _active_target(db, ctx, run_id, device_id)
    try:
        job = enqueue_first_artifacts(db, run, device, request.app.state.blobs, body)
    except ValueError as exc:
        raise ApiError(422, "INVALID_FIRST_ARTIFACTS", str(exc)) from exc
    return _job_view(db, job)


@router.post(JOBS, response_model=FirstRunView, openapi_extra=ZIP_BODY)
async def enqueue(
    run_id: str,
    device_id: Annotated[str, Query(min_length=1, max_length=64)],
    request: Request,
    ctx: Owner,
    db: Database,
):
    # Check ownership before receiving an archive. Never hold the device or run row
    # lock while the client streams or while we validate the ZIP.
    get_owned_run(db, ctx, run_id)
    if not db.scalar(
        select(ExecutorDeviceRow.id).where(
            ExecutorDeviceRow.id == device_id,
            ExecutorDeviceRow.owner == ctx.user.id,
        )
    ):
        raise NotFoundError("设备不存在")
    db.commit()  # Release the preflight connection before waiting for the upload.
    async with uploaded_archive(request) as (archive, _):

        def store():
            try:
                task, task_sha256 = inspect_first_run(archive)
                if task.invocation_id is not None:
                    raise ValueError("Harness 任务必须由建模步骤派发")
            except ValueError as exc:
                raise ApiError(422, "INVALID_FIRST_TASK", str(exc)) from exc
            package = archive.read_bytes()
            run, device = _active_target(db, ctx, run_id, device_id)
            job = enqueue_first(db, run, device, task, task_sha256, package)
            return _job_view(db, job)

        return await run_in_threadpool(store)


@router.get(JOBS, response_model=list[FirstRunView])
def list_jobs(
    run_id: str,
    ctx: Owner,
    db: Database,
    response: Response,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0, le=2**31 - 1),
):
    get_owned_run(db, ctx, run_id)
    response.headers["Cache-Control"] = "private, no-store"
    scope = Job.run_id == run_id
    expire_first(db, scope, int(time.time()))
    jobs = db.scalars(
        select(Job).where(scope).order_by(Job.created_at.desc(), Job.id).offset(offset).limit(limit)
    ).all()
    pending = [job for job in jobs if job.status in ("queued", "leased")]
    waiting = first_run_readiness_batch(db, pending)
    return [_job_view(db, job, waiting) for job in jobs]


@router.get(JOBS + "/{job_id}", response_model=FirstRunView)
def job_status(run_id: str, job_id: str, ctx: Owner, db: Database, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return _job_view(db, _owned(db, ctx, run_id, job_id))


@router.post(JOBS + "/{job_id}/cancel", response_model=FirstRunView)
def cancel(run_id: str, job_id: str, ctx: Owner, db: Database):
    get_owned_run(db, ctx, run_id)
    scope = and_(Job.id == job_id, Job.run_id == run_id)
    db.execute(
        update(Job)
        .where(scope, Job.status.in_(("queued", "leased")))
        .values(status="cancelled", lease_hash=None, lease_until=0)
    )
    job = db.scalar(select(Job).where(scope))
    if job is None:
        raise NotFoundError("建模任务没有这项设备执行记录")
    if job.status != "cancelled":
        raise ConflictError("设备任务已结束")
    return _job_view(db, job)


@router.post(JOBS + "/{job_id}/retry", response_model=FirstRunView)
def retry(run_id: str, job_id: str, body: RetryFirst, ctx: Owner, db: Database):
    get_owned_run(db, ctx, run_id)
    run = lock_run(db, run_id)
    if db.scalar(
        select(Invocation.job_id).where(Invocation.run_id == run_id, Invocation.job_id == job_id)
    ):
        raise ConflictError("此作业由建模步骤管理。修复后的脚本将以新调用重新执行。")
    target = db.scalar(select(Job.device_id).where(Job.id == job_id, Job.run_id == run_id))
    if target is None:
        raise NotFoundError("建模任务没有这项设备执行记录")
    device = owned_device(target, ctx, db)
    if not run or run.status == "CANCELLED" or not device.token_hash:
        raise ConflictError("需要有效的设备配对和未取消的建模任务")
    expire_first(db, Job.id == job_id, int(time.time()))
    db.execute(
        update(Job)
        .where(
            Job.id == job_id,
            Job.status == "failed",
            Job.attempts == body.expected_attempts,
            Job.run_id.in_(select(TaskRunRow.id).where(TaskRunRow.status != "CANCELLED")),
            Job.device_id.in_(
                select(ExecutorDeviceRow.id).where(ExecutorDeviceRow.token_hash.is_not(None))
            ),
        )
        .values(
            status="queued",
            retry_from=body.expected_attempts,
            runtime_returns=0,
            lease_hash=None,
            lease_until=0,
            error=None,
            failure_reason=None,
        )
    )
    job = db.get(Job, job_id)
    if job.retry_from != body.expected_attempts or job.status == "cancelled":
        raise ConflictError("设备任务状态或领取次数已变化")
    return _job_view(db, job)


@router.get(
    JOBS + "/{job_id}/result",
    response_class=Response,
    responses={200: {**ZIP_SCHEMA, "headers": {"X-Result-Sha256": HASH_HEADER}}},
)
def result(run_id: str, job_id: str, ctx: Owner, db: Database):
    job = _owned(db, ctx, run_id, job_id)
    if job.status != "completed" or job.result is None:
        raise ConflictError("设备尚未提交通过完整性校验的结果")
    return Response(
        job.result,
        media_type=ZIP_TYPE,
        headers={
            "Cache-Control": "private, no-store",
            "X-Result-Sha256": job.result_sha256,
            "Content-Disposition": f'attachment; filename="{job.id}-result.zip"',
        },
    )


@router.get(
    JOBS + "/{job_id}/package",
    response_class=Response,
    responses={
        200: {
            **ZIP_SCHEMA,
            "headers": {"X-Task-Sha256": HASH_HEADER, "X-Content-Sha256": HASH_HEADER},
        }
    },
)
def owner_package(run_id: str, job_id: str, ctx: Owner, db: Database):
    """Download the original sealed source and inputs for independent verification."""
    return _package_response(_owned(db, ctx, run_id, job_id, reconcile=False))


def _package_response(job):
    content = job.package
    return Response(
        content,
        media_type=ZIP_TYPE,
        headers={
            "Cache-Control": "private, no-store",
            "X-Task-Sha256": job.task_sha256,
            "X-Content-Sha256": hashlib.sha256(content).hexdigest(),
            "Content-Disposition": f'attachment; filename="{job.id}-task.zip"',
        },
    )


@router.post(
    BASE + "/package",
    response_class=Response,
    responses={
        200: {
            **ZIP_SCHEMA,
            "headers": {"X-Task-Sha256": HASH_HEADER, "X-Content-Sha256": HASH_HEADER},
        }
    },
)
def package(job_id: str, body: Lease, device: Device, db: Database):
    _change(db, device, job_id, body.lease, lease_until=int(time.time()) + LEASE_SECONDS)
    return _package_response(db.get(Job, job_id))


@router.post(BASE + "/heartbeat", status_code=204)
def heartbeat(job_id: str, body: Lease, device: Device, db: Database):
    try:
        _change(db, device, job_id, body.lease, lease_until=int(time.time()) + LEASE_SECONDS)
    except ConflictError:
        if not _finished(db, device, job_id, body.lease, "completed"):
            raise


@router.post(BASE + "/fail", status_code=204)
def fail(job_id: str, body: FirstFailure, device: Device, db: Database):
    status = "queued" if body.reason == "runtime_lost" else "failed"
    returned = {}
    if status == "queued":
        # Keep the hash until the next claim so repeating a lost acknowledgement is harmless.
        returned = {
            "runtime_returns": Job.runtime_returns + 1,
            "lease_until": int(time.time()) + RUNTIME_RECHECK_SECONDS,
        }
    try:
        _change(
            db,
            device,
            job_id,
            body.lease,
            status=status,
            error=body.message,
            failure_reason=body.reason,
            **returned,
        )
    except ConflictError:
        if not _finished(
            db,
            device,
            job_id,
            body.lease,
            status,
            Job.error == body.message,
            Job.failure_reason == body.reason,
        ):
            raise


@router.post(BASE + "/result", status_code=204, openapi_extra=ZIP_BODY)
async def submit(
    job_id: str,
    request: Request,
    lease: Annotated[str, Header(alias="X-First-Run-Lease", min_length=1, max_length=128)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
):
    factory = request.app.state.db.session_factory

    def authorized(db):
        device = device_auth(credentials, db)
        job = db.scalar(
            select(Job).where(
                Job.id == job_id,
                Job.device_id == device.id,
                Job.lease_hash == digest(lease),
                or_(
                    Job.status == "completed",
                    and_(Job.status == "leased", Job.lease_until > int(time.time())),
                ),
            )
        )
        if job is None:
            raise ConflictError("设备执行租约已失效")
        return device, job

    def preflight():
        with factory.begin() as db:
            authorized(db)

    await run_in_threadpool(preflight)
    async with uploaded_archive(request) as (archive, sha256):

        def finish():
            # No row locks during decompression; repeat credential and lease checks
            # after verification so a concurrent cancellation fences late results.
            with factory.begin() as db:
                _, job = authorized(db)
                if job.status == "completed":
                    if job.result_sha256 != sha256:
                        raise ConflictError("该租约已经提交了不同的结果包")
                    return
                bundle = Path(archive).with_name("task.zip")
                bundle.write_bytes(job.package)
                target = pinned_cuda_target(job)
            try:
                verify_first_run(bundle, archive, job_id=job.id, run_id=job.run_id, cuda_target=target)
            except ValueError as exc:
                raise ApiError(422, "INVALID_FIRST_RESULT", str(exc)) from exc
            data = archive.read_bytes()
            with factory.begin() as db:
                device, job = authorized(db)
                try:
                    _change(
                        db,
                        device,
                        job.id,
                        lease,
                        status="completed",
                        result=data,
                        result_sha256=sha256,
                    )
                except ConflictError:
                    if not _finished(
                        db, device, job.id, lease, "completed", Job.result_sha256 == sha256
                    ):
                        raise

        await run_in_threadpool(finish)
