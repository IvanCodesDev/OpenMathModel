"""Contiguous, lease-fenced staging for the declared device artifacts."""

import base64
import binascii
import hashlib
import io
import time

from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update

from .device_experiment import OutputName, output_names
from .device_leases import LEASE_SECONDS, current_lease, digest
from .device_reproduction import CHUNK_BYTES, MAX_ROWS_BYTES, output_size_limit
from .errors import ApiError, ConflictError
from .orm import DeviceExperimentAttemptRow as Attempt
from .orm import DeviceExperimentRow as Job
from .orm import DeviceOutputChunkRow as Chunk


class RowFile(BaseModel):
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0, le=MAX_ROWS_BYTES)


class NamedFile(RowFile):
    name: OutputName


class LeasedFile(RowFile):
    lease: str = Field(min_length=1, max_length=128)


class UploadPosition(LeasedFile):
    discard_prefix_sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")


class RowChunk(LeasedFile):
    offset: int = Field(ge=0, lt=MAX_ROWS_BYTES)
    data: str = Field(min_length=1, max_length=4 * ((CHUNK_BYTES + 2) // 3))
    chunk_sha256: str = Field(pattern="^[0-9a-f]{64}$")


class Position(BaseModel):
    next_offset: int


class Checkpoint(Position):
    prefix_sha256: str


def receive(
    db, device, job_id: str, body: UploadPosition | RowChunk, name: OutputName | None = None
) -> Position:
    # The conditional write fences concurrent chunks, cancellation and lease rollover on both DBs.
    if not db.execute(
        update(Job)
        .where(*current_lease(device, job_id, body.lease, Job))
        .values(lease_until=int(time.time()) + LEASE_SECONDS)
    ).rowcount:
        raise ConflictError("领取凭据已失效")
    attempt = db.scalar(select(Attempt).where(Attempt.job_id == job_id, Attempt.status == "leased"))
    if attempt is None or bool(attempt.chunked_outputs) != (name is not None):
        raise ConflictError("本次领取未协商此上传方式")
    name = name or "rows.csv"
    if name not in output_names(db.get(Job, job_id).spec, multi=True, rows=attempt.chunked_rows):
        raise ConflictError("本次任务清单未声明该文件")
    if body.size_bytes > output_size_limit(name):
        raise ConflictError("文件大小超出该产物的上限")
    scope = (Chunk.job_id == job_id, Chunk.name == name)
    last = db.execute(
        select(Chunk.offset, Chunk.file_sha256, Chunk.total_size, Chunk.lease_hash)
        .where(*scope)
        .order_by(Chunk.offset.desc())
        .limit(1)
    ).first()
    if last and (last.file_sha256 != body.sha256 or last.total_size != body.size_bytes):
        if last.lease_hash == digest(body.lease):
            raise ConflictError("上传期间文件摘要或长度已变化")
        db.execute(delete(Chunk).where(*scope))
        last = None
    if last and last.lease_hash != digest(body.lease):
        db.execute(
            update(Chunk)
            .where(*scope, Chunk.offset == last.offset)
            .values(lease_hash=digest(body.lease))
        )
    next_offset = min(last.offset + CHUNK_BYTES, body.size_bytes) if last else 0
    if isinstance(body, UploadPosition):
        checksum = hashlib.sha256()
        for part in db.scalars(
            select(Chunk.content)
            .where(*scope)
            .order_by(Chunk.offset)
            .execution_options(yield_per=8)
        ):
            checksum.update(part)
        if body.discard_prefix_sha256 is not None:
            if body.discard_prefix_sha256 != checksum.hexdigest():
                raise ConflictError("待清除的分块已发生变化")
            db.execute(delete(Chunk).where(*scope))
            return Checkpoint(next_offset=0, prefix_sha256=hashlib.sha256().hexdigest())
        return Checkpoint(next_offset=next_offset, prefix_sha256=checksum.hexdigest())

    try:
        raw = base64.b64decode(body.data, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ApiError(422, "INVALID_CHUNK", "分块编码无效") from exc
    if (
        body.offset % CHUNK_BYTES
        or len(raw) != min(CHUNK_BYTES, body.size_bytes - body.offset)
        or hashlib.sha256(raw).hexdigest() != body.chunk_sha256
        or not raw
    ):
        raise ConflictError("分块位置、长度或摘要不匹配")
    if body.offset < next_offset:
        prior = db.get(Chunk, (job_id, name, body.offset))
        if prior is None or prior.content != raw:
            raise ConflictError("已接收位置的内容不同")
    elif body.offset == next_offset:
        db.add(
            Chunk(
                job_id=job_id,
                name=name,
                offset=body.offset,
                file_sha256=body.sha256,
                total_size=body.size_bytes,
                lease_hash=digest(body.lease),
                content=raw,
            )
        )
        next_offset += len(raw)
    else:
        raise ConflictError("请从已确认的位置续传")
    return Position(next_offset=next_offset)


def assemble(db, job_id: str, descriptor: RowFile, name: OutputName = "rows.csv") -> bytes:
    stream = io.BytesIO()
    parts = db.execute(
        select(Chunk.offset, Chunk.content, Chunk.file_sha256, Chunk.total_size)
        .where(Chunk.job_id == job_id, Chunk.name == name)
        .order_by(Chunk.offset)
        .execution_options(yield_per=8)
    )
    for offset, content, sha, size in parts:
        if (
            offset != stream.tell()
            or sha != descriptor.sha256
            or size != descriptor.size_bytes
            or offset + len(content) > size
        ):
            raise ConflictError("产物分块登记不一致")
        stream.write(content)
    result = stream.getvalue()
    if (
        len(result) != descriptor.size_bytes
        or hashlib.sha256(result).hexdigest() != descriptor.sha256
    ):
        raise ConflictError("产物尚未传完或完整性核验失败")
    return result
