"""Bind personal method templates to project-owned source tables, never to a preview."""

from __future__ import annotations

import csv
import hashlib
import json
from typing import Any

from pydantic import Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from .blobstore import ArtifactBlobStore, local_content_digest
from .errors import ApiError, NotFoundError
from .method_templates import Digest, MethodGuide, TemplateInfo, _file, _sha, get_template
from .orm import ArtifactRow, ProjectRow
from .serialize import artifact_file_name
from .template_rules import (
    InputReport,
    StrictModel,
    TableBinding,
    TemplateDefinition,
    inspect_input,
)
from .workbook_input import TABLE_BYTES_LIMIT, TABLE_FILE_LIMIT, table_attachments


class TemplateSelection(StrictModel):
    template_id: str = Field(min_length=1, max_length=80)
    template_sha256: Digest
    artifact_sha256: Digest
    binding: TableBinding


class TemplateCheck(StrictModel):
    selection: TemplateSelection
    filename: str
    report: InputReport
    review_required: list[str]


class TemplateSnapshot(StrictModel):
    """Kept in the run, including when the owner later removes a personal template."""

    definition: TemplateDefinition
    guide: MethodGuide
    check: TemplateCheck
    sha256: Digest


def _read(blobs: ArtifactBlobStore, row: ArtifactRow) -> tuple[str, bytes]:
    digest = local_content_digest(row.uri, row.sha256)
    if not digest or row.status != "READY":
        raise ApiError(409, "TEMPLATE_INPUT_UNAVAILABLE", "原始数据文件尚不可核对。")
    if (row.size_bytes or 0) > TABLE_BYTES_LIMIT:
        raise ApiError(413, "TEMPLATE_INPUT_TOO_LARGE", "原始数据文件超过 10 MB。")
    try:
        handle = blobs.open(digest)
        if handle is not None:
            with handle:
                content = handle.read(TABLE_BYTES_LIMIT + 1)
            if (len(content) <= TABLE_BYTES_LIMIT and row.size_bytes in (None, len(content))
                    and hashlib.sha256(content).hexdigest() == digest):
                return digest, content
    except OSError as exc:
        raise ApiError(503, "TEMPLATE_INPUT_READ_ERROR", "暂时无法读取原始数据。") from exc
    raise ApiError(409, "TEMPLATE_INPUT_DAMAGED", "原始数据缺失或与登记信息不一致。")


def check_template(
    db: Session, blobs: ArtifactBlobStore, owner: str, info: TemplateInfo,
    binding: TableBinding, *, project_id: str | None = None,
) -> TemplateCheck:
    if info.guide is None:
        raise ApiError(409, "TEMPLATE_GUIDE_CHANGED", "请先核对本机方法卡及适用条件。")
    query = (
        select(ArtifactRow)
        .join(ProjectRow, ProjectRow.id == ArtifactRow.project_id)
        .where(
            ProjectRow.owner == owner, ArtifactRow.id == binding.artifact_id,
            ArtifactRow.kind == "dataset", ArtifactRow.run_id.is_(None),
        )
    )
    if project_id is not None:
        query = query.where(ArtifactRow.project_id == project_id)
    row = db.scalar(query)
    if row is None:
        raise NotFoundError("找不到项目中的原始数据表。")
    name = artifact_file_name(row)
    digest, content = _read(blobs, row)
    try:
        report = inspect_input(info.definition, binding, content, name)
    except (UnicodeError, csv.Error) as exc:
        raise ApiError(422, "TEMPLATE_DATA_INVALID", "请核对 CSV 的编码、列数和引号。") from exc
    except ValueError as exc:
        # CSV parser messages constructed by the rules contain no cell values.
        message = "无法核对所选工作表，请检查表名、表头和完整性。"
        if not name.lower().endswith(".xlsx") or str(exc).startswith("请指定工作簿"):
            message = str(exc)
        raise ApiError(422, "TEMPLATE_DATA_INVALID", message) from exc
    except Exception as exc:
        # Workbook decoders may include worksheet data or a local path in exceptions.
        if not name.lower().endswith(".xlsx"):
            raise
        raise ApiError(422, "TEMPLATE_DATA_INVALID", "无法读取原始工作簿。") from exc
    return TemplateCheck(
        selection=TemplateSelection(
            template_id=info.id, template_sha256=info.sha256, artifact_sha256=digest,
            binding=binding.model_copy(update={"sheet": report.sheet}),
        ),
        filename=name, report=report, review_required=info.guide.assumptions,
    )


def require_attachment(
    check: TemplateCheck, entries: Any, *, for_planning: bool = False,
) -> None:
    """Do not apply results to a renamed, substituted or ambiguous table."""
    tables = list(table_attachments(entries))
    selected = check.selection
    linked = [item for item, _ in tables if item.get("artifact_id") == selected.binding.artifact_id]
    if (len(linked) != 1 or linked[0].get("name") != check.filename
            or linked[0].get("sha256", selected.artifact_sha256) != selected.artifact_sha256):
        raise ApiError(422, "TEMPLATE_ATTACHMENT_REQUIRED", "请在本次任务中附上核对过的原始文件。")
    if sum(name.casefold() == check.filename.casefold() for _, name in tables) != 1:
        raise ApiError(422, "TEMPLATE_NAME_AMBIGUOUS", "有多份同名原表，请区分文件名后重新核对。")
    if for_planning:
        # The stage may skip invalid predecessors. Require a slot even when all succeed.
        preceding: set[str] = set()
        for item, _ in tables:
            if item is linked[0]:
                break
            preceding.add(str(item.get("artifact_id") or ""))
        if len(preceding) >= TABLE_FILE_LIMIT:
            raise ApiError(
                422, "TEMPLATE_ATTACHMENT_LIMIT",
                f"请将核对过的原始文件放在本次任务的前 {TABLE_FILE_LIMIT} 份数据表中。",
            )


def pin_template(
    db: Session, blobs: ArtifactBlobStore, owner: str, project_id: str, params: dict[str, Any],
) -> dict[str, Any]:
    try:
        selected = TemplateSelection.model_validate(params["method_template"])
    except ValidationError as exc:
        raise ApiError(422, "TEMPLATE_SELECTION_INVALID", "请提供核对后返回的模板选择。") from exc
    info = get_template(db, owner, selected.template_id)
    if info.sha256 != selected.template_sha256 or info.guide is None:
        raise ApiError(409, "TEMPLATE_CHANGED", "模板或方法卡已更新，请重新核对。")
    check = check_template(db, blobs, owner, info, selected.binding, project_id=project_id)
    if selected != check.selection:
        raise ApiError(409, "TEMPLATE_INPUT_CHANGED", "本次数据与已核对的文件或工作表不一致。")
    require_attachment(check, params.get("attachment_metadata"), for_planning=True)
    if check.report.status != "matched":
        raise ApiError(
            422, "TEMPLATE_MISMATCH", "数据不满足所选模板的输入条件。", check.report.model_dump(),
        )
    data = {
        "definition": info.definition.model_dump(), "guide": info.guide.model_dump(),
        "check": check.model_dump(),
    }
    return TemplateSnapshot.model_validate({**data, "sha256": _sha(data)}).model_dump()


def verified_snapshot(snapshot: Any) -> TemplateSnapshot | None:
    """Read the task's saved template independently of subsequent library changes."""
    try:
        record = TemplateSnapshot.model_validate(snapshot)
    except ValidationError:
        return None
    check = record.check
    selected = check.selection
    if (record.sha256 != _sha(record.model_dump(exclude={"sha256"}))
            or record.guide.method_id != record.definition.method_id
            or selected.template_sha256 != _file(
                record.definition, _sha(record.guide.model_dump()),
            ).sha256
            or check.report.status != "matched" or check.report.sheet != selected.binding.sheet
            or {c.role: c.column for c in check.report.columns} != selected.binding.columns
            or check.review_required != record.guide.assumptions):
        return None
    return record


def planning_template(snapshot: Any, sources: list[dict[str, str]]) -> str:
    """Supply a bounded planning hint only after the same table is actually staged."""
    record = verified_snapshot(snapshot)
    if not record:
        return ""
    check = record.check
    selected = check.selection
    attached = [
        source for source in sources
        if source.get("artifact_id") == selected.binding.artifact_id
    ]
    same_name = [
        item for item in sources if item.get("name", "").casefold() == check.filename.casefold()
    ]
    if (len(attached) != 1 or len(same_name) != 1
            or attached[0].get("name") != check.filename
            or attached[0].get("sha256") != selected.artifact_sha256):
        return ""
    # The template title and user-defined labels are display text, not
    # instructions. Exclude them and all source rows from model context.
    data = {
        "method": record.guide.method_id, "title": record.guide.title,
        "source": check.filename, "sheet": check.report.sheet, "rows": check.report.rows,
        "columns": selected.binding.columns, "assumptions": record.guide.assumptions,
        "limitations": record.guide.limitations, "workflow": record.guide.workflow,
        "validation": record.guide.validation,
    }
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
