"""Schedule first executions against a specific owner's isolated device runtime."""

import time
from collections.abc import Collection

from omm_agent_tools.device_isolation import ISOLATION_PROFILE
from sqlalchemy import and_, case, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .device_types import LEASE_SECONDS, MAX_ATTEMPTS, IsolatedCudaTarget
from .errors import ConflictError
from .ids import new_id
from .orm import DeviceFirstRunRow as Job
from .orm import DeviceHarnessInvocationRow as Invocation
from .orm import ExecutorDeviceRow, ProjectRow, TaskRunRow

RUNTIME_RECHECK_SECONDS = 15


def pinned_cuda_target(job) -> IsolatedCudaTarget | None:
    if not job.requires_cuda:
        return None
    return IsolatedCudaTarget(image=job.cuda_image, device=job.cuda_device)


def enqueue_first(
    db, run, device, task, task_sha256: str, package: bytes, *, cuda_target=None
) -> Job:
    """Deduplicate concurrent submissions by the manifest binding all source bytes."""
    values = dict(
        id=new_id("first"),
        run_id=run.id,
        device_id=device.id,
        language=task.language,
        requires_cuda=bool(task.requires_cuda),
        cuda_image=cuda_target.image if cuda_target else None,
        cuda_device=cuda_target.device if cuda_target else None,
        task_sha256=task_sha256,
        code_sha256=task.script.sha256,
        package=package,
        status="queued",
        attempts=0,
        retry_from=0,
        lease_until=0,
        created_at=int(time.time()),
    )
    table = Job.__table__
    source = (
        select(*(literal(value, type_=table.c[key].type) for key, value in values.items()))
        .select_from(TaskRunRow)
        .join(ProjectRow)
        .join(ExecutorDeviceRow, ExecutorDeviceRow.owner == ProjectRow.owner)
        .where(
            TaskRunRow.id == run.id,
            TaskRunRow.status != "CANCELLED",
            ExecutorDeviceRow.id == device.id,
            ExecutorDeviceRow.token_hash.is_not(None),
        )
    )
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    db.execute(
        insert(table)
        .from_select(list(values), source)
        .on_conflict_do_nothing(index_elements=["run_id", "device_id", "task_sha256"])
    )
    row = db.scalar(
        select(Job).where(
            Job.run_id == run.id, Job.device_id == device.id, Job.task_sha256 == task_sha256
        )
    )
    if row is None:
        raise ConflictError("设备已撤销配对或建模任务已取消")
    return row


def expire_first(db: Session, scope, now: int) -> None:
    expired = (scope, Job.status == "leased", Job.lease_until <= now)
    if not db.scalar(select(select(Job.id).where(*expired).exists())):
        return
    exhausted = Job.attempts - Job.runtime_returns >= Job.retry_from + MAX_ATTEMPTS
    db.execute(
        update(Job)
        .where(*expired)
        .values(
            status=case((exhausted, "failed"), else_="queued"),
            error=case((exhausted, "执行器已达到租约过期次数上限"), else_=None),
            failure_reason=case((exhausted, "expired"), else_=None),
            lease_hash=None,
            lease_until=0,
        )
    )


def cancel_first(db: Session, *, run_id: str | None = None, device_id: str | None = None) -> None:
    if (run_id is None) == (device_id is None):
        raise ValueError("需要一个取消范围")
    scope = Job.run_id == run_id if run_id is not None else Job.device_id == device_id
    db.execute(
        update(Job)
        .where(scope, Job.status.in_(("queued", "leased")))
        .values(
            status="cancelled",
            lease_hash=None,
            lease_until=0,
        )
    )


def _claimable(device, now):
    owned_runs = (
        select(TaskRunRow.id)
        .join(ProjectRow)
        .where(ProjectRow.owner == device.owner, TaskRunRow.status != "CANCELLED")
    )
    return (
        Job.device_id == device.id,
        Job.run_id.in_(owned_runs),
        Job.status == "queued",
        Job.lease_until <= now,
        Job.attempts - Job.runtime_returns < Job.retry_from + MAX_ATTEMPTS,
    )


def _eligible(languages, cuda_target):
    cpu = and_(Job.requires_cuda.is_(False), Job.language.in_(languages))
    if cuda_target is None:
        return cpu
    target_matches = and_(
        Job.cuda_image == cuda_target.image, Job.cuda_device == cuda_target.device
    )
    return or_(
        cpu, and_(Job.requires_cuda.is_(True), or_(Job.cuda_image.is_(None), target_matches))
    )


def first_candidate(
    db: Session,
    device,
    languages: Collection[str],
    now: int,
    *,
    harness_first_runs: bool = False,
    cuda_target=None,
):
    expire_first(db, Job.device_id == device.id, now)
    candidate = select(literal("first_run").label("kind"), Job.id, Job.created_at).where(
        *_claimable(device, now), _eligible(languages, cuda_target)
    )
    if not harness_first_runs:
        candidate = candidate.where(
            ~select(Invocation.job_id).where(Invocation.job_id == Job.id).exists()
        )
    return candidate


def reserve_first(
    db: Session,
    device,
    job_id: str,
    lease: str,
    lease_hash: str,
    now: int,
    *,
    return_runtime: bool = False,
    languages=(),
    cuda_target=None,
):
    binding = {}
    if cuda_target:
        binding = {
            "cuda_image": case((Job.requires_cuda.is_(True), cuda_target.image), else_=None),
            "cuda_device": case((Job.requires_cuda.is_(True), cuda_target.device), else_=None),
        }
    # Return only metadata. RETURNING the mapped entity could load both archive columns.
    row = (
        db.execute(
            update(Job)
            .where(Job.id == job_id, *_claimable(device, now), _eligible(languages, cuda_target))
            .values(
                **binding,
                status="leased",
                lease_hash=lease_hash,
                lease_until=now + LEASE_SECONDS,
                attempts=Job.attempts + 1,
                error=None,
                failure_reason=None,
            )
            .returning(
                Job.run_id, Job.language, Job.code_sha256, Job.task_sha256, Job.requires_cuda
            )
            .execution_options(synchronize_session=False)
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    job = dict(row, kind="first_run", id=job_id, lease=lease, isolation=ISOLATION_PROFILE)
    if job.pop("requires_cuda"):
        job.update(isolation="linux-podman-cdi-v1", cuda_target=cuda_target.model_dump())
    if return_runtime:
        job["return_runtime"] = True
    return job
