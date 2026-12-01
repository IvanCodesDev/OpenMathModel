"""Self-reported capabilities of a paired worker and its server-timestamped claim."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import delete, update

from .device_types import ExecutorProfile as ExecutorProfile
from .device_types import RuntimeInfo as RuntimeInfo
from .orm import DeviceExperimentRow, DeviceOutputChunkRow

PROFILE_ONLINE_SECONDS = 120
PROFILE_TOUCH_SECONDS = 30


class ExecutionReceipt(BaseModel):
    device_id: str
    claimed_at: int
    profile_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    profile: ExecutorProfile


class DeviceInventoryItem(BaseModel):
    device_id: str
    state: Literal["pairing", "expired", "revoked", "unreported", "online", "offline"]
    last_seen_at: int | None
    profile: ExecutorProfile | None


def inventory_item(device, now: int) -> DeviceInventoryItem:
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
    return DeviceInventoryItem(
        device_id=device.id, state=state, last_seen_at=device.last_seen_at, profile=device.profile
    )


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
