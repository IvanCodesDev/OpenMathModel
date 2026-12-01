"""Bounded, ordered execution events attached to one delivery of a device task."""

import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update

from .device_experiment import OutputName, output_names
from .device_leases import LEASE_SECONDS, Lease, current_lease
from .device_reproduction import CHUNK_BYTES, MAX_INPUT_BYTES, MAX_ROWS_BYTES, MAX_VIEWS
from .errors import ConflictError
from .orm import DeviceExperimentAttemptRow as Attempt
from .orm import DeviceExperimentRow as Job
from .orm import DeviceOutputChunkRow as Chunk

Digest = Annotated[str, Field(pattern="^[0-9a-f]{64}$")]


class InputVerified(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["input_verified"]
    sha256: Digest
    size_bytes: int = Field(gt=0, le=MAX_INPUT_BYTES)


class Computed(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["computation_finished"]
    source: Literal["computed", "local_cache"] = "computed"


class OutputTransferred(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["output_transferred"]
    name: OutputName
    sha256: Digest
    size_bytes: int = Field(gt=0, le=MAX_ROWS_BYTES)
    reused_bytes: int = Field(ge=0, le=MAX_ROWS_BYTES)


ExecutionEvent = Annotated[
    InputVerified | Computed | OutputTransferred, Field(discriminator="kind")
]
MAX_EVENTS = 2 + 2 + MAX_VIEWS


class EventBatch(Lease):
    first_seq: int = Field(ge=1, le=MAX_EVENTS)
    events: list[ExecutionEvent] = Field(min_length=1, max_length=MAX_EVENTS)


class ReceivedEvent(BaseModel):
    seq: int
    received_at: int
    event: ExecutionEvent


def append_events(db, device, job_id, batch: EventBatch) -> None:
    now = int(time.time())
    if not db.execute(
        update(Job)
        .where(*current_lease(device, job_id, batch.lease, Job))
        .values(lease_until=now + LEASE_SECONDS)
    ).rowcount:
        raise ConflictError("领取凭据已失效")
    attempt = db.scalar(select(Attempt).where(Attempt.job_id == job_id, Attempt.status == "leased"))
    if attempt is None or attempt.execution_events is None:
        raise ConflictError("本次领取未协商执行记录")
    history = list(attempt.execution_events)
    job = db.get(Job, job_id)
    declared = output_names(job.spec, multi=True, rows=attempt.chunked_rows)
    seen = {
        item["event"]["name"] for item in history if item["event"]["kind"] == "output_transferred"
    }
    for seq, event in enumerate(batch.events, batch.first_seq):
        data = event.model_dump()
        if seq <= len(history):
            if history[seq - 1]["event"] != data:
                raise ConflictError("同一执行记录序号的内容不一致")
            continue
        if seq != len(history) + 1 or seq > 2 + len(declared):
            raise ConflictError("执行记录序号不连续或超出任务范围")
        if isinstance(event, InputVerified):
            valid = seq == 1 and (event.sha256, event.size_bytes) == (
                job.spec["input_sha256"],
                job.spec["input_size"],
            )
        elif isinstance(event, Computed):
            valid = seq == 2
        else:
            if (
                seq <= 2
                or event.name not in declared
                or event.name in seen
                or event.reused_bytes > event.size_bytes
            ):
                raise ConflictError("文件执行记录与任务清单不符")
            last = db.execute(
                select(Chunk.offset, Chunk.total_size, Chunk.file_sha256)
                .where(Chunk.job_id == job_id, Chunk.name == event.name)
                .order_by(Chunk.offset.desc())
                .limit(1)
            ).first()
            valid = (
                last
                and (last.file_sha256, last.total_size) == (event.sha256, event.size_bytes)
                and last.offset == (event.size_bytes - 1) // CHUNK_BYTES * CHUNK_BYTES
            )
            seen.add(event.name)
        if not valid:
            raise ConflictError("执行记录与作业阶段或已接收文件不一致")
        history.append({"seq": seq, "received_at": now, "event": data})
    attempt.execution_events = history
