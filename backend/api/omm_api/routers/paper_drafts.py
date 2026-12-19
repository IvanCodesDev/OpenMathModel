"""Project editor drafts have a revision independent of immutable stage outputs."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field
from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ..db import get_session
from ..deps import AuthContext, get_auth_context
from ..errors import ConflictError
from ..orm import PaperEditorDraftRow
from .projects import get_owned_project

router = APIRouter(prefix="/v1/projects", tags=["paper-editor"])


class PaperEditorDraft(BaseModel):
    revision: int
    html: str | None


class PaperEditorSave(BaseModel):
    base_revision: int = Field(ge=0)
    html: str | None = Field(max_length=4_000_000)


def _current(session: Session, project_id: str) -> PaperEditorDraft:
    row = session.get(PaperEditorDraftRow, project_id, populate_existing=True)
    if row is None:
        return PaperEditorDraft(revision=0, html=None)
    return PaperEditorDraft(revision=row.revision, html=row.html)


@router.get("/{project_id}/paper-draft")
def get_draft(
    project_id: str,
    response: Response,
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    session: Annotated[Session, Depends(get_session)],
) -> PaperEditorDraft:
    get_owned_project(session, ctx, project_id)
    response.headers["Cache-Control"] = "private, no-store"
    return _current(session, project_id)


@router.put("/{project_id}/paper-draft")
def save_draft(
    project_id: str,
    payload: PaperEditorSave,
    response: Response,
    ctx: Annotated[AuthContext, Depends(get_auth_context)],
    session: Annotated[Session, Depends(get_session)],
) -> PaperEditorDraft:
    get_owned_project(session, ctx, project_id)
    response.headers["Cache-Control"] = "private, no-store"
    # SQL Integer stores revisions. Never send a larger client cursor to the driver.
    if payload.base_revision > 2**31 - 1:
        raise ConflictError("草稿版本超出范围，请重新读取当前版本。", _current(session, project_id).model_dump())
    table = PaperEditorDraftRow.__table__
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    # Two devices can both obtain revision zero before either one creates the row.
    session.execute(
        insert(table)
        .values(project_id=project_id, revision=0, html=None)
        .on_conflict_do_nothing(index_elements=[table.c.project_id])
    )
    session.execute(
        update(table)
        .where(
            table.c.project_id == project_id,
            table.c.revision == payload.base_revision,
            table.c.revision < 2**31 - 1,
            table.c.html.is_distinct_from(payload.html),
        )
        .values(revision=table.c.revision + 1, html=payload.html)
    )
    result = _current(session, project_id)
    # A retried save can have an older revision and still match the stored document.
    if payload.base_revision > result.revision or result.html != payload.html:
        raise ConflictError("另一台设备已更新草稿，请选择要保留的版本。", result.model_dump())
    # The editor only acknowledges a saved revision after its transaction is durable.
    session.commit()
    return result
