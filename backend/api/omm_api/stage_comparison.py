"""Read-only comparison of two persisted versions belonging to an authorized run."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .errors import ConflictError, NotFoundError
from .orm import StageOutputRow
from .stage_versions import verified_stage_content

UTC = timezone.utc  # noqa: UP017 (Python 3.10)


class VersionInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    version: int
    schema_id: str
    content_hash: str
    status: str
    created_at: datetime
    producer_step_id: str | None

    @field_validator("created_at")
    @classmethod
    def as_utc(cls, value: datetime) -> datetime:
        # SQLite returns the UTC timestamp without its original offset.
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


class VersionHistory(BaseModel):
    run_id: str
    node: str
    versions: list[VersionInfo]
    next_before: int | None


ChangeKind = Literal["added", "removed", "changed", "reordered"]


class Change(BaseModel):
    kind: ChangeKind
    before_path: str | None
    after_path: str | None
    before: str | None
    after: str | None
    truncated: bool
    delta: str | None


class Comparison(BaseModel):
    run_id: str
    node: str
    base: VersionInfo
    target: VersionInfo
    lane_id: str | None
    counts: dict[str, int]
    changes: list[Change]
    next_offset: int | None


def history(
    session: Session, run_id: str, node: str, *, before: int | None = None, limit: int = 20
) -> VersionHistory:
    # Select only the index. Bodies (including large code blocks) are read on comparison.
    row = StageOutputRow
    query = select(*(getattr(row, k) for k in VersionInfo.model_fields)).where(
        row.run_id == run_id, row.node == node
    )
    if before is not None:
        query = query.where(row.version < before)
    rows = session.execute(query.order_by(row.version.desc()).limit(limit + 1)).all()
    versions = [VersionInfo.model_validate(item) for item in rows[:limit]]
    return VersionHistory(
        run_id=run_id,
        node=node,
        versions=versions,
        next_before=versions[-1].version if len(rows) > limit else None,
    )


_MISSING = object()
_PREVIEW = 180
_PRIORITY = {
    key: i
    for i, key in enumerate(
        (
            "metrics",
            "verdict",
            "recommended_plan_id",
            "plans",
            "title",
            "abstract",
            "sections",
            "subquestions",
            "approach_summary",
            "profile_summary",
            "lane_outputs",
        )
    )
}


def _path(parent: str, key: str) -> str:
    return parent + "/" + key.replace("~", "~0").replace("/", "~1")


def _ids(items: list[Any], field: str) -> dict[str, int] | None:
    result = {}
    for index, item in enumerate(items):
        key = item.get(field) if isinstance(item, dict) else None
        if not isinstance(key, str) or not key or key in result:
            return None
        result[key] = index
    return result


def _walk(
    a: Any, b: Any, left: str = "", right: str = ""
) -> Iterator[tuple[ChangeKind, str | None, str | None, Any, Any]]:
    if a is _MISSING:
        yield "added", None, right, a, b
    elif b is _MISSING:
        yield "removed", left, None, a, b
    elif isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(a.keys() | b.keys(), key=lambda k: (_PRIORITY.get(k, 100), k)):
            yield from _walk(
                a.get(key, _MISSING), b.get(key, _MISSING), _path(left, key), _path(right, key)
            )
    elif isinstance(a, list) and isinstance(b, list):
        old, new = _ids(a, "id"), _ids(b, "id")
        if left == "/sections" and (old is None or new is None):
            old, new = _ids(a, "heading"), _ids(b, "heading")
        if old is not None and new is not None:
            # Compare only surviving IDs for a move. An insertion alone shifts indices.
            prior = [k for k in old if k in new]
            following = [k for k in new if k in old]
            if prior != following:
                yield "reordered", left, right, prior, following
            for key in [*new, *(k for k in old if k not in new)]:
                i, j = old.get(key), new.get(key)
                yield from _walk(
                    a[i] if i is not None else _MISSING,
                    b[j] if j is not None else _MISSING,
                    f"{left}/{i}",
                    f"{right}/{j}",
                )
        else:
            for i in range(max(len(a), len(b))):
                yield from _walk(
                    a[i] if i < len(a) else _MISSING,
                    b[i] if i < len(b) else _MISSING,
                    f"{left}/{i}",
                    f"{right}/{i}",
                )
    elif type(a) is not type(b) or a != b or (isinstance(a, float) and str(a) != str(b)):
        yield "changed", left, right, a, b


def _preview(value: Any, start: int) -> tuple[str | None, bool]:
    if value is _MISSING:
        return None, False
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if len(text) <= _PREVIEW:
        return text, False
    start = min(start, len(text) - _PREVIEW)
    return ("…" if start else "") + text[start : start + _PREVIEW] + (
        "…" if start + _PREVIEW < len(text) else ""
    ), True


def _change(kind: ChangeKind, left: str | None, right: str | None, a: Any, b: Any) -> Change:
    start = 0
    if isinstance(a, str) and isinstance(b, str):
        # Work in escaped JSON coordinates so quotes and line breaks don't shift the window.
        x, y = json.dumps(a, ensure_ascii=False), json.dumps(b, ensure_ascii=False)
        mismatch = next(
            (i for i, (p, q) in enumerate(zip(x, y, strict=False)) if p != q), min(len(x), len(y))
        )
        start = max(0, mismatch - 48)
    before, cut_a = _preview(a, start)
    after, cut_b = _preview(b, start)
    delta = None
    if type(a) in (int, float) and type(b) in (int, float):
        with localcontext() as ctx:
            x_num, y_num = Decimal(str(a)), Decimal(str(b))
            ctx.prec = (
                max(x_num.adjusted(), y_num.adjusted())
                - min(num.adjusted() - len(num.as_tuple().digits) for num in (x_num, y_num))
                + 2
            )
            delta = str(y_num - x_num)
    return Change(
        kind=kind,
        before_path=left,
        after_path=right,
        before=before,
        after=after,
        truncated=cut_a or cut_b,
        delta=delta,
    )


def compare(
    session: Session,
    run_id: str,
    node: str,
    base: int,
    target: int,
    *,
    lane_id: str | None = None,
    offset: int = 0,
    limit: int = 25,
) -> Comparison:
    rows = {
        row.version: row
        for row in session.scalars(
            select(StageOutputRow).where(
                StageOutputRow.run_id == run_id,
                StageOutputRow.node == node,
                StageOutputRow.version.in_((base, target)),
            )
        )
    }
    if base not in rows or target not in rows:
        raise NotFoundError("未找到指定的阶段版本，请先查看版本历史。")
    try:
        a, b = (verified_stage_content(rows[v]) for v in (base, target))
    except ValueError as exc:
        raise ConflictError(str(exc)) from exc
    if lane_id is not None:
        a, b = ((body.get("lane_outputs") or {}).get(lane_id, _MISSING) for body in (a, b))
        if a is _MISSING and b is _MISSING:
            raise NotFoundError("两个版本中都没有这个子问题。")
    counts = dict.fromkeys(("added", "removed", "changed", "reordered"), 0)
    changes = []
    for index, item in enumerate(_walk(a, b)):
        counts[item[0]] += 1
        if offset <= index < offset + limit:
            changes.append(_change(*item))
    return Comparison(
        run_id=run_id,
        node=node,
        lane_id=lane_id,
        base=VersionInfo.model_validate(rows[base]),
        target=VersionInfo.model_validate(rows[target]),
        counts=counts,
        changes=changes,
        next_offset=offset + limit if offset + limit < sum(counts.values()) else None,
    )
