from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Query, Request, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..api_models import ArtifactPreview, ArtifactText, AttachmentParseResult
from ..artifact_text import NEGATIVE_TEXT_CACHE_TTL as NEGATIVE_TEXT_CACHE_TTL
from ..artifact_text import load_content, ocr_api, read_cached_text
from ..db import get_session
from ..deps import AuthContext, get_auth_context
from ..doc_text import extract_text
from ..errors import ApiError, NotFoundError
from ..orm import ArtifactRow, ArtifactTextRow, ProjectRow
from ..serialize import artifact_file_name
from ..table_preview import PREVIEW_DEFAULT_ROWS, is_previewable_table, parse_table_preview

router = APIRouter(prefix="/v1/artifacts", tags=["artifacts"])

def _artifact_text_response(row: ArtifactRow, cached: ArtifactTextRow) -> ArtifactText:
    return ArtifactText(
        artifact_id=row.id,
        name=row.name,
        media_type=row.media_type or "application/octet-stream",
        status=cached.status,
        engine=cached.engine,
        characters=cached.characters,
        segments=cached.segments,
        images=cached.images,
        detail=cached.detail,
        text=cached.text,
    )


@router.post("/parse", response_model=AttachmentParseResult)
async def parse_attachment_adhoc(
    request: Request,
    file: UploadFile = File(...),
    _ctx: AuthContext = Depends(get_auth_context),
) -> AttachmentParseResult:
    """对话附件的即席解析（ADR-0010 批次三）：不落库、不建产物。

    对话历史保存在页面内存、服务端无状态；随消息提供的附件也保持同样姿态——
    解析一次、返回文本、什么都不留。抽取链路与产物正文完全相同（含可选的
    远程 OCR），图片和扫描件因此也能转成模型可读的 Markdown。
    """

    content = await file.read()
    name = file.filename or "attachment"
    media_type = file.content_type or "application/octet-stream"
    settings = request.app.state.settings
    if len(content) > settings.attachment_text_max_bytes:
        return AttachmentParseResult(
            name=name,
            media_type=media_type,
            status="unsupported",
            engine="none",
            characters=0,
            text="",
            detail=f"文件超过正文抽取上限 {settings.attachment_text_max_bytes} 字节",
        )
    # 抽取必须离开事件循环：远程 OCR/大 PDF 是同步慢活（可达数十秒），在 async
    # 端点里直跑会冻结整个 API（健康检查、对话、SSE 全部停摆）。
    extraction = await run_in_threadpool(
        extract_text,
        content,
        name,
        media_type,
        ocr_languages=settings.ocr_languages,
        ocr_api=ocr_api(settings),
    )
    return AttachmentParseResult(
        name=name,
        media_type=media_type,
        status=extraction.status,
        engine=extraction.engine,
        characters=extraction.characters,
        segments=extraction.segments,
        images=extraction.images,
        detail=extraction.detail,
        text=extraction.text,
    )


def _get_owned_artifact(session: Session, ctx: AuthContext, artifact_id: str) -> ArtifactRow:
    row = session.execute(
        select(ArtifactRow)
        .join(ProjectRow, ProjectRow.id == ArtifactRow.project_id)
        .where(ArtifactRow.id == artifact_id, ProjectRow.owner == ctx.user.id)
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"产物不存在：{artifact_id}")
    return row


@router.get("/{artifact_id}/download")
def download_artifact(
    artifact_id: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> Response:
    row = _get_owned_artifact(session, ctx, artifact_id)
    # 下载即核验：内容哈希必须与登记值一致（主规划 §19 哈希校验）
    content = load_content(request.app.state.blobs, row)

    filename = quote(row.name or artifact_id)
    return Response(
        content=content,
        media_type=row.media_type or "application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{filename}",
            "X-Content-Sha256": row.sha256,
        },
    )


@router.get("/{artifact_id}/preview", response_model=ArtifactPreview)
def preview_artifact_table(
    artifact_id: str,
    request: Request,
    rows: int = PREVIEW_DEFAULT_ROWS,
    offset: int = Query(0, ge=0),
    sheet: str | None = None,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> ArtifactPreview:
    """按数据行偏移预览分隔文本、JSON 或 XLSX。工作簿默认读取首张工作表。"""

    row = _get_owned_artifact(session, ctx, artifact_id)
    filename = artifact_file_name(row)
    if not is_previewable_table(row.kind, filename, row.media_type):
        raise ApiError(
            409,
            "ARTIFACT_PREVIEW_UNSUPPORTED",
            "支持预览分隔文本、XLSX 和 JSON",
            {"artifact_id": artifact_id, "kind": row.kind, "media_type": row.media_type},
        )
    content = load_content(request.app.state.blobs, row)
    try:
        preview = parse_table_preview(content, filename, rows, offset=offset, sheet=sheet)
    except ValueError as exc:
        raise ApiError(422, "ARTIFACT_PREVIEW_INVALID", str(exc), {"artifact_id": artifact_id}) from exc
    return ArtifactPreview(
        artifact_id=row.id,
        name=row.name,
        media_type=row.media_type or "application/octet-stream",
        size_bytes=row.size_bytes,
        sha256=row.sha256,
        encoding=preview.encoding,
        delimiter=preview.delimiter,
        columns=preview.columns,
        rows=preview.rows,
        row_count=preview.row_count,
        truncated=preview.truncated,
        format=preview.format,
        offset=preview.offset,
        sheet=preview.sheet,
        sheets=preview.sheets,
    )


@router.get("/{artifact_id}/text", response_model=ArtifactText)
def read_artifact_text(
    artifact_id: str,
    request: Request,
    refresh: bool = False,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> ArtifactText:
    """读取附件正文；首次访问时现场抽取并缓存。

    抽取放在读取时而不是上传时：上传路径要对用户即时响应，而几十兆的 PDF 抽一遍
    要好几秒。产物内容寻址、字节不可变，因此抽一次可以一直复用；没抽出正文的
    负结果只在 TTL 内复用（见 NEGATIVE_TEXT_CACHE_TTL），``refresh=true``
    用于服务端补装了 OCR 或解析依赖之后立即重跑。
    """

    row = _get_owned_artifact(session, ctx, artifact_id)
    cached = read_cached_text(
        session, row, request.app.state.settings, request.app.state.blobs,
        refresh=refresh, extractor=extract_text,
    )
    return _artifact_text_response(row, cached)
