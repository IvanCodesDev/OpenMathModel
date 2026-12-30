"""Private library, file exchange and input checks. No model calls."""

import hashlib
from typing import Annotated

from fastapi import APIRouter, Depends, File, Query, Request, Response, UploadFile
from sqlalchemy.orm import Session

from ..db import get_session
from ..deps import AuthContext, get_auth_context
from ..method_templates import (
    MAX_TEMPLATE_BYTES,
    TemplateFile,
    TemplateInfo,
    TemplatePage,
    export_template,
    get_template,
    import_template,
    list_templates,
    remove_template,
    save_template,
)
from ..template_inputs import TemplateCheck, check_template
from ..template_rules import TableBinding, TemplateDefinition


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(
    prefix="/v1/method-templates", tags=["method-templates"], dependencies=[Depends(_private)],
)
Auth = Annotated[AuthContext, Depends(get_auth_context)]
Db = Annotated[Session, Depends(get_session)]


@router.get("")
def templates(
    ctx: Auth, db: Db, offset: int = Query(0, ge=0, le=2**31 - 1),
    limit: int = Query(20, ge=1, le=100),
) -> TemplatePage:
    """列出本机可用的内置模板和当前用户的个人模板。"""
    return list_templates(db, ctx.user.id, offset=offset, limit=limit)


@router.post("")
def create_template(payload: TemplateDefinition, ctx: Auth, db: Db) -> TemplateInfo:
    """按字段条件创建个人模板。相同定义和方法版本复用同一条记录。"""
    return save_template(db, ctx.user.id, payload)


@router.post("/import")
def upload_template(file: Annotated[UploadFile, File()], ctx: Auth, db: Db) -> TemplateInfo:
    """导入本地 JSON 文件，核验格式、内容摘要和方法卡版本。"""
    return import_template(db, ctx.user.id, file.file.read(MAX_TEMPLATE_BYTES + 1))


@router.get("/{template_id}")
def template_details(template_id: str, ctx: Auth, db: Db) -> TemplateInfo:
    return get_template(db, ctx.user.id, template_id)


@router.get("/{template_id}/export", response_model=TemplateFile)
def download_template(template_id: str, ctx: Auth, db: Db) -> Response:
    """仅导出模板定义与版本摘要，文件不含源数据或项目绑定。"""
    info = get_template(db, ctx.user.id, template_id)
    content = export_template(info)
    return Response(content, media_type="application/json", headers={
        "Cache-Control": "private, no-store",
        "Content-Disposition": f'attachment; filename="{info.id}.json"',
        "X-Content-Sha256": hashlib.sha256(content).hexdigest(),
    })


@router.post("/{template_id}/check")
def check_template_input(
    template_id: str, binding: TableBinding, request: Request, ctx: Auth, db: Db,
) -> TemplateCheck:
    """按角色绑定数据列。整表检查通过后仍需判断方法假设。"""
    return check_template(
        db, request.app.state.blobs, ctx.user.id,
        get_template(db, ctx.user.id, template_id), binding,
    )


@router.delete("/{template_id}", status_code=204)
def delete_template(template_id: str, ctx: Auth, db: Db) -> Response:
    remove_template(db, ctx.user.id, template_id)
    return Response(status_code=204, headers={"Cache-Control": "private, no-store"})
