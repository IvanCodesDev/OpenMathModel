"""Verified artifact bytes and shared extraction cache for conversations and problem analysis."""
from __future__ import annotations

import hashlib
import re
import threading
import zlib
from datetime import timedelta
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from omm_contracts import ArtifactStatus

from .blobstore import ArtifactBlobStore, local_content_digest
from .config import Settings
from .doc_text import Extraction, OcrApi, extract_text
from .errors import ApiError
from .orm import ArtifactRow, ArtifactTextRow
from .serialize import as_utc, utcnow


#: 没抽出正文的缓存（empty/unsupported/failed）只短期复用：解析后端修复缺陷或
#: 补装 OCR 依赖后，旧的空结果应自动重跑而不是永久挡路（2026-08 曾有版面检测
#: 缺陷期写入的 empty 缓存在修复后仍长期生效）。成功正文因内容寻址不可变，永久复用。
NEGATIVE_TEXT_CACHE_TTL = timedelta(hours=1)


def _text_cache_reusable(cached: ArtifactTextRow, row: ArtifactRow) -> bool:
    if cached.text and (row.name.lower().endswith(".pdf") or row.media_type == "application/pdf"):
        if not re.match(r"^【第 \d+ 页 · (?:文字层|OCR 待核对)】\n", cached.text):
            return False  # Legacy extractions merged the pages and cannot substantiate a page number.
    retry_partial = cached.status == "partial" and "未取得可核验文字的页码" in (cached.detail or "")
    if cached.status in ("ready", "partial") and not retry_partial:
        return True
    created_at = as_utc(cached.created_at)
    return created_at is not None and utcnow() - created_at < NEGATIVE_TEXT_CACHE_TTL


#: 同一附件的正文抽取在进程内串行化（按 artifact_id 分条带的锁，常量内存）。
#: 真实事故路径：扫描件 PDF 逐页远程 OCR 超过前端 180 秒预算 → 浏览器中止并
#: 重发 /text；同步端点不会因客户端断开而停止，于是两次抽取并行、OCR 配额烧
#: 两遍，最后两边都 INSERT 同一主键，后提交者在请求会话 commit 时撞唯一约束
#: 变成 500。条带数取 64：不同附件撞同一条带只是多等一会儿，不影响正确性。
_TEXT_LOCK_STRIPES = 64
_TEXT_LOCKS = tuple(threading.Lock() for _ in range(_TEXT_LOCK_STRIPES))


def _text_lock(artifact_id: str) -> threading.Lock:
    return _TEXT_LOCKS[zlib.crc32(artifact_id.encode("utf-8")) % _TEXT_LOCK_STRIPES]


def _load_text_cache(session: Session, artifact_id: str) -> ArtifactTextRow | None:
    """读缓存行；``populate_existing`` 绕过会话身份映射，拿到别的请求刚提交的版本。"""
    return session.execute(
        select(ArtifactTextRow)
        .where(ArtifactTextRow.artifact_id == artifact_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def ocr_api(settings: Settings) -> OcrApi:
    """远程 OCR 连接配置；key 未配置时 doc_text 侧按功能关闭处理。"""

    return OcrApi(
        base_url=settings.ocr_api_base_url,
        model=settings.ocr_api_model,
        api_key=settings.ocr_api_key,
        timeout_seconds=settings.ocr_api_timeout_seconds,
    )


def load_content(blobs: ArtifactBlobStore, row: ArtifactRow) -> bytes:
    """按登记哈希取回内容并核验；与下载走同一条校验路径。"""

    if row.status != ArtifactStatus.READY.value:
        raise ApiError(404, "ARTIFACT_CONTENT_MISSING", "该产物没有可读的内容对象")
    sha256 = local_content_digest(row.uri, row.sha256)
    if sha256 is None:
        raise ApiError(404, "ARTIFACT_CONTENT_MISSING", "该产物没有可读的内容对象")
    try:
        handle = blobs.open(sha256)
        if handle is None:
            raise ApiError(404, "ARTIFACT_CONTENT_MISSING", "产物内容对象缺失")
        with handle:
            content = handle.read()
    except OSError as exc:
        raise ApiError(404, "ARTIFACT_CONTENT_MISSING", "产物内容对象不可读") from exc
    if hashlib.sha256(content).hexdigest() != row.sha256:
        raise ApiError(500, "ARTIFACT_CORRUPTED", "产物内容与登记哈希不一致，已拒绝返回")
    return content


def read_cached_text(
    session: Session, row: ArtifactRow, settings: Settings, blobs: ArtifactBlobStore,
    *, refresh: bool = False, extractor: Callable[..., Extraction] = extract_text,
) -> ArtifactTextRow:
    """Read a project-authorized row; a cache write commits this session."""
    artifact_id = row.id
    cached = session.get(ArtifactTextRow, artifact_id)
    if cached is not None and not refresh and _text_cache_reusable(cached, row):
        return cached

    with _text_lock(artifact_id):
        # 等锁期间另一请求可能已经抽完并提交：重读一次，命中就直接复用，
        # 绝不对同一份字节再抽第二遍（远程 OCR 按页计费）。
        cached = _load_text_cache(session, artifact_id)
        if cached is not None and not refresh and _text_cache_reusable(cached, row):
            return cached

        size = row.size_bytes or 0
        if size > settings.attachment_text_max_bytes:
            extraction_status, engine, text = "unsupported", "none", ""
            detail = f"文件超过正文抽取上限 {settings.attachment_text_max_bytes} 字节，仅保留原文件"
            segments = None
            images = None
        else:
            extraction = extractor(
                load_content(blobs, row),
                row.name,
                row.media_type or "",
                ocr_languages=settings.ocr_languages,
                ocr_api=ocr_api(settings),
            )
            extraction_status, engine, text = extraction.status, extraction.engine, extraction.text
            detail, segments, images = extraction.detail, extraction.segments, extraction.images

        if cached is None:
            cached = ArtifactTextRow(artifact_id=artifact_id, created_at=utcnow())
            session.add(cached)
        cached.status = extraction_status
        cached.engine = engine
        cached.characters = len(text)
        cached.segments = segments
        cached.images = images
        cached.detail = detail[:500] if detail else None
        cached.text = text
        cached.created_at = utcnow()
        # 提交必须落在锁内：只 flush 的话，排队的下一个请求拿到锁时读不到这行
        # （事务未提交），会照样再抽一遍并在自己的 commit 上撞主键。
        session.commit()

    return cached
