"""Owner-issued device credentials and durable, device-specific environment probes."""

import secrets
import time
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import get_session
from ..deps import AuthContext, get_auth_context
from ..device_defaults import (
    clear_experiment_device_default,
    default_experiment_device,
    set_experiment_device_default,
)
from ..device_leases import (
    LEASE_SECONDS,
    Lease,
    cancel_device_jobs,
    claim_next,
    current_lease,
    digest,
    reconcile_leases,
)
from ..device_profiles import (
    PROFILE_TOUCH_SECONDS,
    DeviceInventoryItem,
    ExecutorProfile,
    RuntimeInfo,
    inventory_item,
    record_first_run_probe,
    register_profile,
)
from ..errors import ApiError, ConflictError, NotFoundError
from ..events import lock_run
from ..ids import new_id
from ..orm import DeviceProbeRow as Probe
from ..orm import ExecutorDeviceRow as Device
from .task_runs import get_owned_run

router = APIRouter(prefix="/v1", tags=["device-execution"])
bearer = HTTPBearer(auto_error=False, scheme_name="ExecutorDevice")


class Pairing(BaseModel):
    code: str = Field(min_length=1, max_length=128)


class ExperimentDefaultOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    requires_cuda: bool = False


class ProbeReport(BaseModel):
    languages: dict[str, RuntimeInfo] = Field(min_length=1, max_length=16)


class ProbeResult(ProbeReport, Lease):
    pass


class PairingIssued(Pairing):
    device_id: str
    expires_at: int


class DeviceCredential(BaseModel):
    device_id: str
    token: str


class ClaimedProbe(Lease):
    id: str


class ClaimResponse(BaseModel):
    job: ClaimedProbe | None


class ProbeView(BaseModel):
    id: str
    run_id: str
    device_id: str
    status: str
    attempts: int
    result: ProbeReport | None


def device_auth(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_session),
) -> Device:
    device = None
    if credentials:
        device = db.scalar(
            select(Device)
            .where(Device.token_hash == digest(credentials.credentials))
            .with_for_update()
        )
    if device is None:
        raise ApiError(401, "INVALID_DEVICE_TOKEN", "设备凭据无效")
    now = int(time.time())
    if device.profile and now - (device.last_seen_at or 0) >= PROFILE_TOUCH_SECONDS:
        # Successful heartbeats also count while a long computation is running.
        device.last_seen_at = now
    return device


@router.get("/executor-devices", response_model=list[DeviceInventoryItem])
def list_devices(ctx: AuthContext = Depends(get_auth_context), db: Session = Depends(get_session)):
    now = int(time.time())
    default = default_experiment_device(db, ctx.user.id)
    devices = db.scalars(select(Device).where(Device.owner == ctx.user.id).order_by(Device.id))
    return [inventory_item(device, now, default=default) for device in devices]


@router.put("/executor-devices/self/profile", response_model=DeviceInventoryItem)
def update_profile(
    profile: ExecutorProfile,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    now = int(time.time())
    register_profile(db, device, profile, now)
    return inventory_item(device, now, default=default_experiment_device(db, device.owner))


@router.post("/executor-devices", status_code=201, response_model=PairingIssued)
def pair_device(ctx: AuthContext = Depends(get_auth_context), db: Session = Depends(get_session)):
    code = secrets.token_urlsafe(24)
    device = Device(
        id=new_id("dev"),
        owner=ctx.user.id,
        pairing_hash=digest(code),
        pairing_until=int(time.time()) + 600,
    )
    db.add(device)
    return {"device_id": device.id, "code": code, "expires_at": device.pairing_until}


@router.post("/executor-devices/activate", response_model=DeviceCredential)
def activate_device(body: Pairing, db: Session = Depends(get_session)):
    token = secrets.token_urlsafe(32)
    device_id = db.scalar(
        update(Device)
        .where(Device.pairing_hash == digest(body.code), Device.pairing_until > int(time.time()))
        .values(pairing_hash=None, token_hash=digest(token))
        .returning(Device.id)
    )
    if device_id is None:
        raise ApiError(401, "INVALID_PAIRING_CODE", "配对码无效或已过期")
    return {"device_id": device_id, "token": token}


def owned_device(device_id: str, ctx: AuthContext, db: Session) -> Device:
    device = db.scalar(
        select(Device).where(Device.id == device_id, Device.owner == ctx.user.id).with_for_update()
    )
    if device is None:
        raise NotFoundError("设备不存在")
    return device


@router.delete("/executor-devices/{device_id}", status_code=204)
def revoke_device(
    device_id: str, ctx: AuthContext = Depends(get_auth_context), db: Session = Depends(get_session)
):
    device = owned_device(device_id, ctx, db)
    device.token_hash = device.pairing_hash = None
    record_first_run_probe(device, None, int(time.time()))
    clear_experiment_device_default(db, device.owner, device.id)
    cancel_device_jobs(db, device_id=device_id)


@router.put("/executor-devices/{device_id}/experiment-default", status_code=204)
def set_default_device(
    device_id: str,
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    db: Annotated[Session, Depends(get_session)],
    options: ExperimentDefaultOptions | None = None,
):
    device = owned_device(device_id, ctx, db)
    set_experiment_device_default(
        db, ctx.user.id, device.id, requires_cuda=options.requires_cuda if options else False
    )


@router.delete("/executor-devices/{device_id}/experiment-default", status_code=204)
def clear_default_device(
    device_id: str, ctx: AuthContext = Depends(get_auth_context), db: Session = Depends(get_session)
):
    device = owned_device(device_id, ctx, db)
    clear_experiment_device_default(db, ctx.user.id, device.id)


def view(job: Probe):
    return {
        "id": job.id,
        "run_id": job.run_id,
        "device_id": job.device_id,
        "status": job.status,
        "attempts": job.attempts,
        "result": job.result,
    }


@router.put("/task-runs/{run_id}/device-probes/{device_id}", response_model=ProbeView)
def enqueue(
    run_id: str,
    device_id: str,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_session),
):
    run = get_owned_run(db, ctx, run_id)
    lock_run(db, run_id)
    db.refresh(run)
    device = owned_device(device_id, ctx, db)
    reconcile_leases(db, device_id, int(time.time()))
    existing = select(Probe).where(Probe.run_id == run.id, Probe.device_id == device.id)
    job = db.scalar(existing)
    if job is None:
        if device.token_hash is None:
            raise ConflictError("请先完成设备配对")
        if run.status == "CANCELLED":
            raise ConflictError("任务已取消")
        job = Probe(
            id=new_id("probe"),
            run_id=run.id,
            device_id=device.id,
            created_at=int(time.time()),
            status="queued",
            attempts=0,
            lease_until=0,
        )
        try:
            with db.begin_nested():
                db.add(job)
                db.flush()
        except IntegrityError:
            job = db.scalars(existing).one()
    return view(job)


@router.get("/task-runs/{run_id}/device-probes/{device_id}", response_model=ProbeView)
def read_probe(
    run_id: str,
    device_id: str,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_session),
):
    get_owned_run(db, ctx, run_id)
    reconcile_leases(db, owned_device(device_id, ctx, db).id, int(time.time()))
    job = db.scalar(select(Probe).where(Probe.run_id == run_id, Probe.device_id == device_id))
    if job is None:
        raise NotFoundError("探测任务不存在")
    return view(job)


@router.post("/device-probes/claim", response_model=ClaimResponse)
def claim(device: Device = Depends(device_auth), db: Session = Depends(get_session)):
    record_first_run_probe(device, None, int(time.time()))
    return {"job": claim_next(db, device, (Probe,))}


@router.post("/device-probes/{job_id}/heartbeat", status_code=204)
def heartbeat(
    job_id: str,
    body: Lease,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    updated = db.execute(
        update(Probe)
        .where(*current_lease(device, job_id, body.lease))
        .values(lease_until=int(time.time()) + LEASE_SECONDS)
    )
    if not updated.rowcount:
        raise ConflictError("领取凭据已失效")


@router.post("/device-probes/{job_id}/result", status_code=204)
def finish(
    job_id: str,
    body: ProbeResult,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    result = body.model_dump(exclude={"lease"})
    updated = db.execute(
        update(Probe)
        .where(*current_lease(device, job_id, body.lease))
        .values(status="completed", result=result)
    )
    if not updated.rowcount:
        prior = db.scalar(
            select(Probe).where(
                Probe.id == job_id,
                Probe.device_id == device.id,
                Probe.lease_hash == digest(body.lease),
                Probe.status == "completed",
            )
        )
        if prior is None or prior.result != result:
            raise ConflictError("领取凭据已失效或回执不一致")
