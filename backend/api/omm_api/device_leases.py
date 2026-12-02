"""Lease expiry shared by the API and workflow runner."""

import hashlib
import secrets
import time

from pydantic import BaseModel, Field
from sqlalchemy import and_, case, delete, func, literal, or_, select, union_all, update
from sqlalchemy.orm import Session

from .device_experiment import SPEC, DeviceTaskManifest
from .device_first_jobs import cancel_first, first_candidate, reserve_first
from .device_harness import release_run_journal
from .device_replay_jobs import cancel_replays, release_replays, replay_candidate, reserve_replay
from .device_types import LEASE_SECONDS, MAX_ATTEMPTS, ReplayProgram
from .device_profiles import (
    ExecutionReceipt,
    ExecutorProfile,
    register_profile,
    reject_unsupported_jobs,
)
from .orm import DeviceExperimentAttemptRow as Attempt
from .orm import DeviceExperimentRow, ExecutorDeviceRow
from .orm import DeviceOutputChunkRow as Chunk
from .orm import DeviceProbeRow as Probe
from .orm import DeviceReplayJobRow as Replay

class Lease(BaseModel):
    lease: str = Field(min_length=1, max_length=128)


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def current_lease(device, job_id: str, lease: str, model=Probe):
    return (
        model.id == job_id,
        model.device_id == device.id,
        model.status == "leased",
        model.lease_hash == digest(lease),
        model.lease_until > int(time.time()),
    )


def reconcile_leases(db: Session, device_id: str, now: int, model=Probe) -> None:
    exhausted = model.attempts >= MAX_ATTEMPTS
    values = {"status": case((exhausted, "failed"), else_="queued"), "lease_hash": None}
    if model is DeviceExperimentRow:
        values["error"] = case((exhausted, "设备领取后多次未能完成，租约已过期"), else_=None)
    change = (
        update(model)
        .where(
            model.device_id == device_id,
            model.status == "leased",
            model.lease_until <= now,
        )
        .values(**values)
    )
    if model is Probe:
        db.execute(change)
    else:
        expired = db.execute(change.returning(model.id, model.lease_until)).all()
        for job_id, expired_at in expired:
            finish_attempt(db, job_id, "expired", expired_at)
        if expired:
            reject_unsupported_jobs(db, db.get(ExecutorDeviceRow, device_id))


def finish_attempt(db: Session, job_id: str, status: str, ended_at: int, **result) -> None:
    # Job transitions have already fenced the lease. Pre-migration jobs can have no row.
    db.execute(
        update(Attempt)
        .where(Attempt.job_id == job_id, Attempt.status == "leased")
        .values(status=status, ended_at=ended_at, **result)
    )
    # Only an expired retryable job may resume staged data on the next lease.
    discard = delete(Chunk).where(Chunk.job_id == job_id)
    if status == "expired":
        discard = discard.where(
            Chunk.job_id.in_(
                select(DeviceExperimentRow.id).where(DeviceExperimentRow.status == "failed")
            )
        )
    db.execute(discard)


def cancel_device_jobs(
    db: Session, *, run_id: str | None = None, device_id: str | None = None
) -> None:
    if (run_id is None) == (device_id is None):
        raise ValueError("需要一个取消范围")
    cancel_first(db, run_id=run_id, device_id=device_id)
    if run_id is None:
        release_replays(db, Replay.device_id == device_id, "revoked", int(time.time()))
    else:
        cancel_replays(db, Replay.run_id == run_id, int(time.time()))
        release_run_journal(db, run_id)
    for model in (Probe, DeviceExperimentRow):
        scope = model.run_id == run_id if run_id is not None else model.device_id == device_id
        db.execute(
            update(model)
            .where(scope, model.status.in_(("queued", "leased")))
            .values(status="cancelled", lease_hash=None)
        )
        if model is DeviceExperimentRow:
            db.execute(
                delete(Chunk).where(
                    Chunk.job_id.in_(select(model.id).where(scope, model.status == "cancelled"))
                )
            )
            db.execute(
                update(Attempt)
                .where(
                    Attempt.job_id.in_(select(model.id).where(scope, model.status == "cancelled")),
                    Attempt.status == "leased",
                )
                .values(status="cancelled", ended_at=int(time.time()))
            )


def claim_next(
    db: Session,
    device,
    models: tuple,
    profile: ExecutorProfile | None = None,
    *,
    multi_output: bool = False,
    chunked_rows: bool = False,
    chunked_outputs: bool = False,
    execution_events: bool = False,
    replay_programs: tuple[ReplayProgram, ...] = (),
    native_cuda_evidence: bool = False,
    first_languages: tuple[str, ...] = (),
    harness_first_runs: bool = False,
    return_first_runtime: bool = False,
    first_cuda_target=None,
) -> dict | None:
    """Reserve the oldest eligible job across the requested queues in one transaction."""
    now = int(time.time())
    if profile is not None:
        register_profile(db, device, profile, now)
    work = [
        select(model.id)
        .where(
            model.device_id == device.id,
            or_(
                model.status == "queued",
                and_(model.status == "leased", model.lease_until <= now),
            ),
        )
        .exists()
        for model in models
    ]
    programs = [
        (p.language, p.code_sha256)
        for p in replay_programs
        if profile and p.language in profile.languages and profile.languages[p.language].available
    ]
    ready = []
    if first_languages or first_cuda_target:
        candidate = first_candidate(
            db,
            device,
            first_languages,
            now,
            harness_first_runs=harness_first_runs,
            cuda_target=first_cuda_target,
        )
        work.append(candidate.exists())
        ready.append(candidate)
    if programs:
        fingerprint = profile.digest()
        candidate = replay_candidate(
            db, device, programs, fingerprint, now, native_cuda=native_cuda_evidence,
        )
        work.append(candidate.exists())
        ready.append(candidate)
    if not db.scalar(select(or_(*work))):
        return None
    for model in models:
        reconcile_leases(db, device.id, now, model)
        kind = "probe" if model is Probe else "experiment"
        # Profile-less clients predate additional methods and only implement linear regression.
        candidate = select(literal(kind).label("kind"), model.id, model.created_at).where(
            model.device_id == device.id,
            model.status == "queued",
            model.attempts < MAX_ATTEMPTS,
        )
        if model is DeviceExperimentRow and profile is None:
            method = func.coalesce(model.spec["method"].as_string(), "linear-regression-v1")
            candidate = candidate.where(method == "linear-regression-v1")
        if model is DeviceExperimentRow and (
            not chunked_outputs or profile is None or "csv-views-v1" not in profile.methods
        ):
            candidate = candidate.where(
                func.coalesce(model.spec["method"].as_string(), "linear-regression-v1")
                != "csv-views-v1"
            )
        ready.append(candidate)
    candidates = union_all(*ready).subquery()
    first = db.execute(
        select(candidates.c.kind, candidates.c.id)
        .order_by(candidates.c.created_at, candidates.c.id)
        .limit(1)
    ).first()
    if first is None:
        return None
    kind, job_id = first
    lease = secrets.token_urlsafe(24)
    if kind == "first_run":
        return reserve_first(
            db,
            device,
            job_id,
            lease,
            digest(lease),
            now,
            return_runtime=return_first_runtime,
            languages=first_languages,
            cuda_target=first_cuda_target,
        )
    if kind == "replay":
        return reserve_replay(
            db,
            device,
            job_id,
            lease,
            digest(lease),
            fingerprint,
            now,
            native_cuda=native_cuda_evidence,
        )
    model = Probe if kind == "probe" else DeviceExperimentRow
    values = {
        "status": "leased",
        "lease_hash": digest(lease),
        "lease_until": now + LEASE_SECONDS,
        "attempts": model.attempts + 1,
    }
    if model is DeviceExperimentRow:
        values["execution_receipt"] = (
            ExecutionReceipt(
                device_id=device.id,
                claimed_at=now,
                profile_sha256=profile.digest(),
                profile=profile,
            ).model_dump()
            if profile is not None
            else None
        )
    reserved = db.scalar(
        update(model)
        .where(
            model.id == job_id,
            model.device_id == device.id,
            model.status == "queued",
            model.attempts < MAX_ATTEMPTS,
        )
        .values(**values)
        .returning(model.attempts)
        .execution_options(synchronize_session=False)
    )
    if reserved is None:
        return None
    job = {"id": job_id, "kind": kind, "lease": lease}
    if model is DeviceExperimentRow:
        job["spec"] = db.get(model, job_id).spec
        if multi_output or chunked_outputs:
            job["task"] = DeviceTaskManifest.from_spec(
                SPEC.validate_python(job["spec"]),
                chunked_rows=chunked_rows,
                chunked_outputs=chunked_outputs,
            ).model_dump()
        outputs = job.get("task", {}).get("outputs", [])
        has_rows = "rows.csv" in outputs
        retained = outputs if chunked_outputs else (["rows.csv"] if has_rows else [])
        db.execute(delete(Chunk).where(Chunk.job_id == job_id, Chunk.name.not_in(retained)))
        events_enabled = chunked_outputs and execution_events
        if events_enabled:
            job["execution_events"] = True
        db.add(
            Attempt(
                job_id=job_id,
                delivery=reserved,
                execution_events=[] if events_enabled else None,
                status="leased",
                output_files=[] if outputs else None,
                chunked_rows=has_rows,
                chunked_outputs=chunked_outputs,
                claimed_at=now,
                execution_receipt=values["execution_receipt"],
            )
        )
    return job
