"""Read visual problem attachments referenced by a run from its own project's artifact store."""
from __future__ import annotations

from pathlib import PurePath
from typing import Any

from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from .artifact_text import read_cached_text
from .blobstore import ArtifactBlobStore
from .config import Settings
from .errors import ApiError
from .orm import ArtifactRow

_VISUAL_SUFFIXES = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
_MAX_VISUAL_ATTACHMENTS = 5


def read_problem_materials(
    db: Engine, blobs: ArtifactBlobStore, settings: Settings, project_id: str, entries: list[Any],
) -> tuple[list[Any], list[dict[str, Any]]]:
    """Build transient prompt inputs and content-free provenance for the stage result."""
    materials, sources = [], []
    seen: set[str] = set()
    with Session(db) as session:
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("artifact_id"):
                materials.append(entry)
                continue
            ident = str(entry["artifact_id"])
            if ident in seen:
                continue
            seen.add(ident)
            row = session.scalar(select(ArtifactRow).where(
                ArtifactRow.id == ident, ArtifactRow.project_id == project_id,
                ArtifactRow.producer_step.is_(None),
            ))
            if row is None:
                if PurePath(str(entry.get("name") or "").lower()).suffix in _VISUAL_SUFFIXES:
                    materials.append({**entry, "excerpt": "当前项目无法核验该上传原件。"})
                else:
                    materials.append(entry)
                continue
            mime = (row.media_type or "").lower().split(";", 1)[0]
            if PurePath(row.name.lower()).suffix not in _VISUAL_SUFFIXES and (
                mime != "application/pdf" and not mime.startswith("image/")
            ):
                materials.append(entry)
                continue
            if len(sources) >= _MAX_VISUAL_ATTACHMENTS:
                materials.append({**entry, "name": row.name, "excerpt": "本轮视觉附件数量已达上限，原件尚未读取。"})
                continue
            evidence: dict[str, Any] = {"artifact_id": ident, "sha256": row.sha256, "name": row.name}
            sources.append(evidence)
            try:
                cached = read_cached_text(session, row, settings, blobs)
            except ApiError:
                evidence["status"] = "unavailable"
                materials.append({"name": row.name, "excerpt": "无法读取或校验上传原件。"})
                continue
            is_pdf = mime == "application/pdf" or row.name.lower().endswith(".pdf")
            evidence.update(status=cached.status, engine=cached.engine,
                            page_count=cached.segments if is_pdf else 1)
            recognized = cached.engine in {"ocr", "paddleocr-api", "pdf+ocr"}
            if recognized:
                evidence["ocr_confidence"] = None  # Neither configured text API reports calibrated scores.
            citation = f"原件 {ident}，SHA-256 {row.sha256}。"
            text = cached.text or ""
            if recognized and not is_pdf and text:
                text = "【第 1 页 · OCR 待核对】\n" + text
            if cached.detail:
                citation += cached.detail + "。"
            if not text:
                excerpt = str(entry.get("excerpt") or "").strip()
                text = f"以下为客户端摘录，未经原件核对：{excerpt}" if excerpt else "当前无可核验正文。"
            if recognized:
                citation += "OCR 未提供校准置信度；公式、单位和无法辨认的图形须与原页核对。"
            materials.append({"name": row.name, "excerpt": citation + "\n" + text, "page_layout": True})
    return materials, sources
