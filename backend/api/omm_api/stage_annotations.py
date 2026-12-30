"""Personal annotations scoped to a project owner and a saved stage version."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import Select, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, defer

from .errors import ApiError, ConflictError, IdempotencyKeyReusedError, NotFoundError
from .orm import ProjectRow, StageAnnotationRow, StageOutputRow, TaskRunRow
from .stage_versions import MAX_STAGE_VERSION, verified_stage_content

UTC = timezone.utc  # noqa: UP017 (Python 3.10)

Text = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=2000, pattern=r"^[^\x00]+$"),
]
A = StageAnnotationRow
S = StageOutputRow


class AnnotationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(strict=True, ge=1, le=MAX_STAGE_VERSION)
    path: str = Field(default="", max_length=512, pattern=r"^(?:/[^\x00]*)?$")
    text: Text


class AnnotationAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(strict=True, ge=1, lt=MAX_STAGE_VERSION)
    action: Literal["resolve", "reopen"]


class AnnotationInfo(BaseModel):
    id: str
    node: str
    version: int
    run_id: str
    path: str
    content_hash: str
    text: str
    revision: int
    resolved: bool
    created_at: datetime
    updated_at: datetime


class AnnotationPage(BaseModel):
    items: list[AnnotationInfo]
    next_offset: int | None


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _validate_anchor(stage: StageOutputRow, path: str) -> None:
    try:
        value: Any = verified_stage_content(stage)
    except ValueError as exc:
        raise ConflictError(str(exc)) from exc
    for token in path.split("/")[1:]:
        if re.search(r"~(?![01])", token):
            raise ApiError(422, "INVALID_POINTER", "路径中的 ~ 必须写成 ~0 或 ~1。")
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif (
            isinstance(value, list)
            and re.fullmatch(r"0|[1-9][0-9]*", key)
            and int(key) < len(value)
        ):
            value = value[int(key)]
        else:
            raise NotFoundError("该版本没有这个批注位置。")


def _info(row: StageAnnotationRow, stage: StageOutputRow) -> AnnotationInfo:
    return AnnotationInfo(
        id=row.id,
        node=stage.node,
        version=stage.version,
        run_id=stage.run_id,
        path=row.path,
        content_hash=row.content_hash,
        text=row.text,
        revision=row.revision,
        resolved=row.resolved,
        created_at=_utc(row.created_at),
        updated_at=_utc(row.updated_at),
    )


def _owned(user: str) -> Select[tuple[StageAnnotationRow, StageOutputRow]]:
    return (
        select(A, S)
        .join(S, A.stage_output_id == S.id)
        .join(TaskRunRow, S.run_id == TaskRunRow.id)
        .join(ProjectRow, TaskRunRow.project_id == ProjectRow.id)
        .where(ProjectRow.owner == user)
        .options(defer(S.content))
    )


def _lookup(
    db: Session, user: str, annotation_id: str, run_id: str | None
) -> tuple[StageAnnotationRow, StageOutputRow]:
    query = _owned(user).where(A.id == annotation_id)
    if run_id is not None:
        query = query.where(S.run_id == run_id)
    found = db.execute(query).one_or_none()
    if found is None:
        raise NotFoundError("找不到这条批注。")
    return found[0], found[1]


def get_annotation(
    db: Session, user: str, annotation_id: str, *, run_id: str | None = None
) -> AnnotationInfo:
    return _info(*_lookup(db, user, annotation_id, run_id))


def list_annotations(
    db: Session,
    user: str,
    *,
    project_id: str | None = None,
    run_id: str | None = None,
    node: str | None = None,
    version: int | None = None,
    resolved: bool | None = None,
    offset: int = 0,
    limit: int = 20,
) -> AnnotationPage:
    query = _owned(user)
    if project_id is not None:
        query = query.where(ProjectRow.id == project_id)
    if run_id is not None:
        query = query.where(S.run_id == run_id)
    if node is not None:
        query = query.where(S.node == node)
    if version is not None:
        query = query.where(S.version == version)
    if resolved is not None:
        query = query.where(A.resolved == resolved)
    rows = db.execute(
        query.order_by(A.created_at.desc(), A.id.desc()).offset(offset).limit(limit + 1)
    ).all()
    return AnnotationPage(
        items=[_info(a, stage) for a, stage in rows[:limit]],
        next_offset=offset + limit if len(rows) > limit else None,
    )


def _digest(*parts: object) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def create_annotation(
    db: Session,
    user: str,
    run_id: str,
    node: str,
    payload: AnnotationCreate,
    token: str,
) -> AnnotationInfo:
    stage = db.scalar(
        select(S)
        .join(TaskRunRow, S.run_id == TaskRunRow.id)
        .join(ProjectRow, TaskRunRow.project_id == ProjectRow.id)
        .where(
            ProjectRow.owner == user,
            S.run_id == run_id,
            S.node == node,
            S.version == payload.version,
        )
        .with_for_update(read=True, of=TaskRunRow)
    )
    if stage is None:
        raise NotFoundError("找不到指定的阶段版本。")
    _validate_anchor(stage, payload.path)
    key = "ann_" + _digest(user, run_id, token)[:24]
    # Match private notes already stored by the 0.1.10 preview.
    fingerprint = _digest(stage.id, {**payload.model_dump(), "reviewer_id": None})
    now = datetime.now(UTC)
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    stmt = insert(A).values(
        id=key,
        stage_output_id=stage.id,
        request_hash=fingerprint,
        content_hash=stage.content_hash,
        path=payload.path,
        text=payload.text,
        revision=1,
        resolved=False,
        created_at=now,
        updated_at=now,
    )
    db.execute(stmt.on_conflict_do_nothing(index_elements=["id"]))
    # Desktop SQLite does not enforce foreign keys. Once the insert owns
    # the writer lock, recheck for a purge between validation and that lock.
    if (
        db.get_bind().dialect.name == "sqlite"
        and db.scalar(select(S.id).where(S.id == stage.id, S.content_hash == stage.content_hash))
        is None
    ):
        db.rollback()
        raise NotFoundError("找不到指定的阶段版本。")
    row = db.get(A, key)
    if row is None:
        raise NotFoundError("找不到指定的阶段版本。")
    if row.request_hash != fingerprint:
        raise IdempotencyKeyReusedError()
    return _info(row, stage)


def change_annotation(
    db: Session,
    user: str,
    annotation_id: str,
    payload: AnnotationAction,
    *,
    run_id: str | None = None,
) -> AnnotationInfo:
    row, stage = _lookup(db, user, annotation_id, run_id)
    if row.revision != payload.revision:
        raise ConflictError("批注已更新，请重新查看。")
    resolved = payload.action == "resolve"
    if row.resolved == resolved:
        raise ConflictError("批注已处于目标状态。")
    changed = db.scalar(
        update(A)
        .where(A.id == row.id, A.revision == payload.revision)
        .values(resolved=resolved, revision=row.revision + 1, updated_at=datetime.now(UTC))
        .returning(A)
        .execution_options(populate_existing=True)
    )
    if changed is None:
        raise ConflictError("批注已更新，请重新查看。")
    return _info(changed, stage)
