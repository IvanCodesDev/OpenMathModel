"""Owner-scoped template library with portable JSON and versioned offline method cards."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from omm_agent_tools.knowledge import KnowledgeLibrary, load_knowledge_library
from pydantic import Field, ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .errors import ApiError, NotFoundError
from .orm import MethodTemplateRow as TemplateRow
from .template_rules import ColumnRule, StrictModel, TemplateDefinition

UTC = timezone.utc  # noqa: UP017 (Python 3.10)

MAX_TEMPLATE_BYTES = 64 * 1024
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", max_length=64)]
_PRIVATE = re.compile(r"mt_([0-9a-f]{64})")


class MethodGuide(StrictModel):
    method_id: str
    title: str
    assumptions: list[str]
    limitations: list[str]
    workflow: list[str]
    validation: list[str]


class TemplateFile(StrictModel):
    format: Literal["openmathmodel.method-template.v1"]
    definition: TemplateDefinition
    guide_sha256: Digest
    sha256: Digest


class TemplateInfo(StrictModel):
    id: str
    origin: Literal["builtin", "personal"]
    definition: TemplateDefinition
    sha256: Digest
    guide_sha256: Digest
    guide_status: Literal["current", "changed", "unavailable"]
    guide: MethodGuide | None


class TemplateSummary(StrictModel):
    id: str
    origin: Literal["builtin", "personal"]
    name: str
    method_id: str
    sha256: Digest
    guide_status: Literal["current", "changed", "unavailable"]


class TemplatePage(StrictModel):
    items: list[TemplateSummary]
    total: int
    offset: int
    limit: int
    guide_available: bool


def _builtins() -> dict[str, TemplateDefinition]:
    def varying(role: str, label: str) -> ColumnRule:
        return ColumnRule(role=role, label=label, kind="number", min_distinct=2)

    predictor = varying("x", "解释变量")
    features = [varying("x1", "特征一"), varying("x2", "特征二")]
    definitions = [
        ("linear-regression", "一元线性回归", 3, [predictor, varying("y", "连续响应")]),
        ("logistic-regression", "二分类逻辑回归", 4, [
            predictor, ColumnRule(role="y", label="类别", kind="category",
                                  min_distinct=2, max_distinct=2),
        ]),
        ("arima", "等间隔日历序列预测", 3, [
            ColumnRule(role="date", label="日期", kind="date", regular_dates=True, unique=True),
            varying("value", "观测值"),
        ]),
        ("kmeans", "双特征聚类", 3, features),
        ("principal-component-analysis", "双指标主成分分析", 3, features),
        ("topsis", "双指标综合评价", 2, [
            ColumnRule(role="id", label="评价对象", kind="category", unique=True),
            varying("x1", "指标一"), varying("x2", "指标二"),
        ]),
        ("queueing-theory", "到达与服务记录分析", 2, [
            ColumnRule(role="arrival", label="到达时刻", kind="number", minimum="0"),
            ColumnRule(role="service", label="服务耗时", kind="number", minimum="0"),
        ]),
        ("shortest-path", "非负边权路径分析", 1, [
            ColumnRule(role="start", label="起点", kind="category"),
            ColumnRule(role="end", label="终点", kind="category"),
            ColumnRule(role="weight", label="边权", kind="number", minimum="0"),
        ]),
    ]
    return {
        key: TemplateDefinition(
            name=name, method_id="method:" + key, min_rows=rows, columns=columns,
        )
        for key, name, rows, columns in definitions
    }


BUILTINS = _builtins()


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _guide(library: KnowledgeLibrary, method_id: str) -> MethodGuide | None:
    card = library.read(method_id)
    if not card or card.get("kind") != "method" or card.get("id") != method_id:
        return None
    sections = card.get("sections") or {}

    def lines(section: str, field: str) -> list[str]:
        return [r["text"] for r in sections.get(section, []) if r.get("field") == field]

    # Only the relevant, first-party text is pinned. Code examples, links
    # and related case lists are not part of a template or a planning prompt.
    guide = MethodGuide(
        method_id=method_id, title=card["title"], assumptions=lines("selection", "assumptions"),
        limitations=lines("selection", "limitations"), workflow=lines("procedure", "workflow"),
        validation=lines("validation", "robustness"),
    )
    return guide if guide.assumptions and guide.workflow and guide.validation else None


def _file(definition: TemplateDefinition, guide_digest: str) -> TemplateFile:
    fields = {
        "format": "openmathmodel.method-template.v1",
        "definition": definition.model_dump(),
        "guide_sha256": guide_digest,
    }
    return TemplateFile.model_validate({**fields, "sha256": _sha(fields)})


def _info(
    library: KnowledgeLibrary, definition: TemplateDefinition, *,
    row: TemplateRow | None = None, builtin: str = "",
) -> TemplateInfo:
    guide = _guide(library, definition.method_id)
    current = _sha(guide.model_dump()) if guide else None
    digest = row.guide_digest if row else current
    if not digest:
        raise ApiError(409, "TEMPLATE_GUIDE_MISSING", "本机缺少模板所需的方法卡。")
    data = _file(definition, digest)
    if row and row.digest != data.sha256:
        raise ApiError(409, "TEMPLATE_DAMAGED", "已保存的模板内容与摘要不一致。")
    return TemplateInfo(
        id=builtin or "mt_" + data.sha256, origin="builtin" if builtin else "personal",
        definition=definition, sha256=data.sha256, guide_sha256=data.guide_sha256,
        guide_status="unavailable" if not guide else "current" if digest == current else "changed",
        guide=guide if digest == current else None,
    )


def _saved(library: KnowledgeLibrary, row: TemplateRow) -> TemplateInfo:
    try:
        definition = TemplateDefinition.model_validate(row.definition)
        return _info(library, definition, row=row)
    except ValidationError as exc:
        raise ApiError(409, "TEMPLATE_DAMAGED", "已保存的模板格式损坏。") from exc


def get_template(db: Session, owner: str, template_id: str) -> TemplateInfo:
    if template_id in BUILTINS:
        return _info(load_knowledge_library(), BUILTINS[template_id], builtin=template_id)
    match = _PRIVATE.fullmatch(template_id)
    row = db.get(TemplateRow, (owner, match[1])) if match else None
    if row is None:
        raise NotFoundError("找不到此方法模板。")
    return _saved(load_knowledge_library(), row)


def list_templates(db: Session, owner: str, *, offset: int, limit: int) -> TemplatePage:
    library = load_knowledge_library()
    builtins = [
        _info(library, definition, builtin=key) for key, definition in BUILTINS.items()
        if _guide(library, definition.method_id) is not None
    ]
    personal = TemplateRow.owner == owner
    count = db.scalar(select(func.count()).select_from(TemplateRow).where(personal)) or 0
    page = builtins[offset:offset + limit]
    if len(page) < limit:
        records = db.scalars(
            select(TemplateRow).where(personal)
            .order_by(TemplateRow.created_at.desc(), TemplateRow.digest)
            .offset(max(0, offset - len(builtins))).limit(limit - len(page))
        )
        page.extend(_saved(library, row) for row in records)
    return TemplatePage(
        items=[TemplateSummary(
            id=info.id, origin=info.origin, name=info.definition.name,
            method_id=info.definition.method_id, sha256=info.sha256, guide_status=info.guide_status,
        ) for info in page],
        total=count + len(builtins), offset=offset, limit=limit,
        guide_available=bool(builtins),
    )


def save_template(
    db: Session, owner: str, definition: TemplateDefinition, *, expected_guide: str | None = None,
) -> TemplateInfo:
    library = load_knowledge_library()
    info = _info(library, definition)
    if expected_guide is not None and info.guide_sha256 != expected_guide:
        raise ApiError(409, "TEMPLATE_GUIDE_CHANGED", "方法卡版本不同，请核对当前适用条件。")
    for key, builtin in BUILTINS.items():
        if definition == builtin:
            return _info(library, definition, builtin=key)
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    statement = insert(TemplateRow).values(
        owner=owner, digest=info.sha256, definition=definition.model_dump(),
        guide_digest=info.guide_sha256, created_at=datetime.now(UTC),
    )
    db.execute(statement.on_conflict_do_nothing(index_elements=["owner", "digest"]))
    return get_template(db, owner, info.id)


def remove_template(db: Session, owner: str, template_id: str) -> None:
    if template_id in BUILTINS:
        raise ApiError(409, "TEMPLATE_READ_ONLY", "内置模板不可移除。")
    match = _PRIVATE.fullmatch(template_id)
    if not match or not db.scalar(
        delete(TemplateRow).where(
            TemplateRow.owner == owner, TemplateRow.digest == match[1],
        ).returning(TemplateRow.digest)
    ):
        raise NotFoundError("找不到此方法模板。")


def export_template(info: TemplateInfo) -> bytes:
    return _canonical(_file(info.definition, info.guide_sha256).model_dump()) + b"\n"


def _unique_keys(entries: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(entries)
    if len(entries) != len(obj):
        raise ValueError("duplicate key")
    return obj


def import_template(db: Session, owner: str, payload: bytes) -> TemplateInfo:
    if len(payload) > MAX_TEMPLATE_BYTES:
        raise ApiError(413, "TEMPLATE_TOO_LARGE", "模板文件超过 64 KB。")
    try:
        value = json.loads(payload.decode("utf-8-sig"), object_pairs_hook=_unique_keys)
        data = TemplateFile.model_validate(value)
        expected = _file(data.definition, data.guide_sha256)
        if expected.sha256 != data.sha256:
            raise ValueError("digest mismatch")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ApiError(422, "INVALID_TEMPLATE", "模板格式、版本或内容摘要不正确。") from exc
    return save_template(db, owner, data.definition, expected_guide=data.guide_sha256)
