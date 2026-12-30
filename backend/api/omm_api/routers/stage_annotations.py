"""Owner-only stage version annotations."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from ..db import get_session
from ..deps import AuthContext, get_auth_context
from ..stage_annotations import (
    AnnotationAction,
    AnnotationCreate,
    AnnotationInfo,
    AnnotationPage,
    change_annotation,
    create_annotation,
    get_annotation,
    list_annotations,
)
from ..stage_versions import MAX_STAGE_VERSION


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/v1", tags=["stage-annotations"], dependencies=[Depends(_private)])
Auth = Annotated[AuthContext, Depends(get_auth_context)]
Db = Annotated[Session, Depends(get_session)]


@router.post("/task-runs/{run_id}/stage-outputs/{node}/annotations")
def add_stage_annotation(
    run_id: str,
    node: str,
    payload: AnnotationCreate,
    ctx: Auth,
    db: Db,
    key: Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9_-]{8,128}$")],
) -> AnnotationInfo:
    """将个人批注绑定到已保存的阶段版本。"""
    return create_annotation(db, ctx.user.id, run_id, node, payload, "api:" + key)


class AnnotationQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str | None = Field(default=None, min_length=1, max_length=64)
    run_id: str | None = Field(default=None, min_length=1, max_length=64)
    node: str | None = Field(default=None, min_length=1, max_length=50)
    version: int | None = Field(default=None, ge=1, le=MAX_STAGE_VERSION)
    resolved: bool | None = None
    offset: int = Field(default=0, ge=0, le=MAX_STAGE_VERSION)
    limit: int = Field(default=20, ge=1, le=100)


@router.get("/stage-annotations")
def list_stage_annotations(
    ctx: Auth, db: Db, filters: Annotated[AnnotationQuery, Query()]
) -> AnnotationPage:
    """按创建时间倒序查看自己的批注。"""
    return list_annotations(db, ctx.user.id, **filters.model_dump())


@router.get("/stage-annotations/{annotation_id}")
def read_stage_annotation(annotation_id: str, ctx: Auth, db: Db) -> AnnotationInfo:
    """查看自己的批注。"""
    return get_annotation(db, ctx.user.id, annotation_id)


@router.patch("/stage-annotations/{annotation_id}")
def update_stage_annotation(
    annotation_id: str,
    ctx: Auth,
    db: Db,
    payload: AnnotationAction,
) -> AnnotationInfo:
    """解决或重开个人批注。过期的修订号会被拒绝。"""
    return change_annotation(db, ctx.user.id, annotation_id, payload)
