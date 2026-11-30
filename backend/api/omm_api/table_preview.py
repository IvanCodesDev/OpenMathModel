"""Read a page of records from a verified table artifact."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from itertools import islice
from typing import Any, Literal, cast

from .json_table import JsonValue, iter_json_records, parse_json, scalar_text
from .workbook_input import checked_workbook_size, open_workbook, worksheet_header

PREVIEW_DEFAULT_ROWS = 20
PREVIEW_MAX_ROWS = 200
_CELL_MAX_CHARS = 200
_COUNT_LIMIT_BYTES = 10 * 1024 * 1024
_TEXT_MEDIA_TYPES = {"application/csv", "application/vnd.ms-excel", "application/octet-stream"}
PreviewFormat = Literal["delimited", "json", "xlsx"]


@dataclass(frozen=True)
class TablePreview:
    encoding: str
    delimiter: str
    columns: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    row_count: int | None = None
    truncated: bool = False
    format: PreviewFormat = "delimited"
    offset: int = 0
    sheet: str | None = None
    sheets: list[str] = field(default_factory=list)


def is_previewable_table(kind: str | None, name: str | None, media_type: str | None) -> bool:
    lowered = str(name or "").lower()
    media = str(media_type or "").lower().partition(";")[0].strip()
    if lowered.endswith((".xls", ".xlsm", ".xlsb", ".ods", ".parquet")):
        return False
    if str(kind or "") == "table" or lowered.endswith((".xlsx", ".json")):
        return True
    return lowered.endswith((".csv", ".tsv", ".txt")) and (
        media.startswith("text/") or media in _TEXT_MEDIA_TYPES or not media
    )


def _decode(content: bytes) -> tuple[str, str]:
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return content.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return content.decode("latin-1"), "latin-1"


def _sniff_delimiter(sample: str, name: str | None) -> str:
    if sample.strip():
        try:
            return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
        except csv.Error:
            pass
    return "\t" if str(name or "").lower().endswith(".tsv") else ","


def _clip(cell: str) -> str:
    # JSON permits escaped lone surrogates, which cannot be serialized as UTF-8.
    prefix = cell[:_CELL_MAX_CHARS].encode("utf-8", "backslashreplace").decode("utf-8")
    if len(cell) > _CELL_MAX_CHARS or len(prefix) > _CELL_MAX_CHARS:
        return prefix[: _CELL_MAX_CHARS - 1] + "…"
    return prefix


def _page(
    records: Iterable[Sequence[str]], offset: int, limit: int, count_all: bool
) -> tuple[list[list[str]], int | None, bool]:
    page = []
    count = 0
    for record in records:
        count += 1
        if offset < count <= offset + limit:
            page.append([_clip(cell) for cell in record])
        elif count > offset + limit and not count_all:
            return page, None, True
    return page, count if count_all else None, count > offset + limit


def _delimited_preview(content: bytes, name: str | None, offset: int, limit: int) -> TablePreview:
    text, encoding = _decode(content)
    delimiter = _sniff_delimiter(text[: 64 * 1024], name)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    try:
        columns = [_clip(cell.strip()) for cell in next(reader, [])]
        page, count, more = _page(
            (r for r in reader if any(c.strip() for c in r)),
            offset,
            limit,
            len(content) <= _COUNT_LIMIT_BYTES,
        )
    except csv.Error as exc:
        raise ValueError(f"无法读取分隔文本 ({exc})") from exc
    for row in page:
        if columns and len(row) > len(columns):
            row[len(columns) - 1 :] = [_clip(delimiter.join(row[len(columns) - 1 :]))]
        row.extend([""] * (len(columns) - len(row)))
    return TablePreview(encoding, delimiter, columns, page, count, more, offset=offset)


def _record_columns(root: list[JsonValue]) -> list[str] | None:
    keys: dict[str, None] = {}
    for item in root:
        if not isinstance(item, dict):
            return None
        for key, value in item.items():
            if isinstance(value, (dict, list)):
                return None
            keys[key] = None
            if len(keys) > 200:
                return None
    return list(keys) if keys or not root else None


def _json_preview(content: bytes, offset: int, limit: int) -> TablePreview:
    encoding = json.detect_encoding(content)
    root = parse_json(content.decode(encoding))
    columns = _record_columns(root) if isinstance(root, list) else None
    if columns is None:
        columns = ["json_pointer", "value", "value_type"]
        page, count, more = _page(
            iter_json_records(root), offset, limit, len(content) <= _COUNT_LIMIT_BYTES
        )
    else:
        items = cast(list[dict[str, JsonValue]], root)  # _record_columns checked each item
        count = len(items)
        page = [
            [_clip(scalar_text(row[key])) if key in row else "" for key in columns]
            for row in items[offset : offset + limit]
        ]
        more = offset + limit < count
    return TablePreview(
        encoding, "", [_clip(c) for c in columns], page, count, more, "json", offset
    )


def _workbook_records(values: Any, formulas: Any) -> Iterator[list[str]]:
    start = worksheet_header(values)
    formulas.reset_dimensions()
    scanned = 0
    for row, source in islice(zip(values.rows, formulas.rows, strict=True), start, None):
        scanned += max(len(row), 1)
        if scanned > 4_000_000:
            raise ValueError("工作表超过可处理的 400 万个单元格")
        record = []
        for value, formula in zip(row, source, strict=True):
            cell = value.value
            if cell is None and formula.data_type == "f":
                cell = getattr(formula.value, "text", formula.value)
            record.append("" if cell is None else str(cell))
        if any(record):
            yield record


def _workbook_preview(
    content: bytes, selected: str | None, offset: int, limit: int
) -> TablePreview:
    expanded = checked_workbook_size(content)
    with (
        closing(open_workbook(content, data_only=True)) as values,
        closing(open_workbook(content, data_only=False)) as formulas,
    ):
        sheets = [ws.title for ws in values.worksheets]
        if not sheets:
            raise ValueError("工作簿没有可读取的工作表")
        sheet = sheets[0] if selected is None else selected
        if sheet not in sheets:
            raise ValueError("指定的工作表不存在")
        reader = _workbook_records(values[sheet], formulas[sheet])
        columns = [_clip(c.strip()) for c in next(reader, [])]
        page, count, more = _page(reader, offset, limit, expanded <= _COUNT_LIMIT_BYTES)
        width = max([len(columns), *(len(row) for row in page)])
        columns.extend([""] * (width - len(columns)))
        for row in page:
            row.extend([""] * (width - len(row)))
    return TablePreview("", "", columns, page, count, more, "xlsx", offset, sheet, sheets)


def parse_table_preview(
    content: bytes,
    name: str | None = None,
    rows: int = PREVIEW_DEFAULT_ROWS,
    *,
    offset: int = 0,
    sheet: str | None = None,
) -> TablePreview:
    limit = max(1, min(int(rows), PREVIEW_MAX_ROWS))
    if offset < 0:
        raise ValueError("行偏移必须为非负整数")
    lowered = str(name or "").lower()
    if lowered.endswith(".xlsx"):
        try:
            return _workbook_preview(content, sheet, offset, limit)
        except ValueError:
            raise
        except Exception as exc:
            # ZIP, XML and workbook structure errors originate in different reader libraries.
            raise ValueError("无法读取 XLSX 工作簿") from exc
    if sheet is not None:
        raise ValueError("只有 XLSX 工作簿支持选择工作表")
    if lowered.endswith(".json"):
        try:
            return _json_preview(content, offset, limit)
        except RecursionError as exc:
            raise ValueError("JSON 嵌套过深") from exc
    return _delimited_preview(content, name, offset, limit)
