"""Bounded previews and exact record lookups for adopted CSV and TSV artifacts."""
from __future__ import annotations

import csv
import json
import re
from collections.abc import Iterator, Mapping
from typing import Any, TextIO

from omm_agent_skills.paper_query_count import short_integer_quote, valid_evidence_quote


def table_preview(
    stream: TextIO, delimiter: str, limit: int,
) -> tuple[str, bool, dict[str, Any] | None]:
    prefix = stream.read(limit + 1)
    truncated = len(prefix) > limit
    stream.seek(0)
    consumed = 0
    boundary = 0

    def lines() -> Iterator[str]:
        nonlocal consumed
        for line in stream:
            consumed += len(line)
            yield line

    reader = csv.reader(lines(), delimiter=delimiter, strict=True)
    try:
        columns = next(reader, [])
        if consumed <= limit:
            boundary = consumed
        addressable = (any(name.strip() for name in columns) and len(set(columns)) == len(columns)
                       and sum(map(len, columns)) + len(columns) <= 4096)
        records = 0
        for row in reader:
            if consumed <= limit:
                boundary = consumed
            if row:
                records += 1
                addressable = addressable and len(row) == len(columns)
    except csv.Error:
        # The artifact remains readable as text; ambiguous records cannot be cited by row.
        return prefix[:boundary] if truncated else prefix, truncated, None
    table = {"columns": columns, "rows": records} if addressable else None
    return prefix[:boundary] if truncated else prefix, truncated, table


def query_table(stream: TextIO, delimiter: str, filters: Mapping[str, str], columns: list[str],
                start_row: int, limit: int, record: int | None = None, quote: str = "", *,
                json_values: bool = False) -> dict[str, Any]:
    return query_table_pages(stream, delimiter, filters, columns, start_row, limit, record, quote,
                             json_values=json_values, page_count=1)[0]


def query_table_pages(
    stream: TextIO, delimiter: str, filters: Mapping[str, str], columns: list[str],
    start_row: int, limit: int, record: int | None = None, quote: str = "", *,
    json_values: bool = False, page_count: int,
) -> list[dict[str, Any]]:
    """Row numbers count non-empty data records, including records with embedded newlines."""
    result = query_table_batch(
        stream, delimiter,
        [dict(filters=filters, columns=columns, start_row=start_row, limit=limit,
              record=record, quote=quote)],
        json_values=json_values, page_count=page_count,
    )[0]
    if isinstance(result, ValueError):
        raise result
    return result


_INTEGER_CELL = re.compile(r"[+-]?[0-9]{1,64}")
_DECIMAL_CELL = re.compile(r"[+-]?[0-9]{1,64}\.([0-9]{1,24})")


def _fixed_total(total: int, scale: int) -> str:
    """Render the scaled integer without float conversion or decimal-context rounding."""
    digits = str(abs(total)).zfill(scale + 1)
    value = (digits[:-scale] + "." + digits[-scale:]).rstrip("0").rstrip(".")
    return ("-" if total < 0 else "") + value


class _Selection:
    """One independently paged result, sharing only the input scan with other selections."""

    def __init__(
        self, header: list[str], *, json_values: bool, page_count: int,
        filters: Mapping[str, str], columns: list[str], start_row: int = 1, limit: int = 8,
        record: int | None = None, quote: str = "",
    ) -> None:
        if quote != "" and not valid_evidence_quote(quote, json_values=json_values):
            raise ValueError("按原文定位须提供至少四个字符的连续表内引文")
        self.integer = (
            re.compile(r"(?<![A-Za-z0-9_.+−-])" + quote + r"(?![A-Za-z0-9_]|\.[0-9])")
            if json_values and short_integer_quote(quote) else None
        )
        if self.integer and "value" not in header:
            raise ValueError("JSON 指针表缺少 value 列")
        self.value_index = header.index("value") if self.integer else 0
        if (not isinstance(filters, Mapping)
                or any(k not in header or not isinstance(v, str) for k, v in filters.items())
                or not isinstance(columns, list) or any(name not in header for name in columns)
                or len(set(columns)) != len(columns)):
            raise ValueError("筛选条件须使用原始列名和字符串值，返回列须来自表头且不能重复")
        if type(start_row) is not int or start_row < 1 or type(limit) is not int or limit < 1:
            raise ValueError("起始记录号与窗口长度须为正整数")
        if record is not None and (type(record) is not int or record < 1 or start_row != 1):
            raise ValueError("record 须为正整数，单条定位请省略 start_row")
        self.header = header
        self.record = record
        self.quote = quote
        self.start = start_row
        self.limit = min(limit, 16)
        self.page_count = page_count
        self.selected = [i for i, name in enumerate(header) if not columns or name in columns]
        self.conditions = [(header.index(key), value) for key, value in filters.items()]
        self.matched = self.chars = 0
        self.total: int | None = 0 if len(columns) == 1 else None
        self.scale = 0
        self.allow_decimal = not json_values
        self.pages: list[dict[str, Any]] = [{"rows": [], "next_row": None}]
        self.error: ValueError | None = None

    def _add(self, cell: str) -> None:
        if self.total is None:
            return
        if _INTEGER_CELL.fullmatch(cell):
            self.total += int(cell) * 10 ** self.scale
        elif self.allow_decimal and (match := _DECIMAL_CELL.fullmatch(cell)):
            scale = len(match[1])
            if scale > self.scale:
                self.total *= 10 ** (scale - self.scale)
                self.scale = scale
            self.total += int(cell.replace(".", "")) * 10 ** (self.scale - scale)
        else:
            # One missing, annotated or out-of-bounds cell invalidates the
            # entire total, including cells beyond the last visible window.
            self.total = None

    def visit(self, number: int, row: list[str], raw: str) -> None:
        if self.error or (self.conditions and any(row[i] != v for i, v in self.conditions)):
            return
        if self.integer:
            if not self.integer.search(row[self.value_index]):
                return
        elif self.quote and self.quote not in raw and not any(self.quote in cell for cell in row):
            return
        self.matched += 1
        # Counts and sums cover the entire selection, even after its window fills.
        if self.total is not None:
            self._add(row[self.selected[0]])
        page = self.pages[-1]
        if number < self.start or page["next_row"] is not None:
            return
        text = json.dumps({self.header[i]: row[i] for i in self.selected}, ensure_ascii=False)
        if len(page["rows"]) >= self.limit or self.chars + len(text) > 8000:
            if not page["rows"]:
                self.error = ValueError("单条记录超出窗口大小，请减少返回列")
                return
            page["next_row"] = number
            # A later oversized row must not erase preceding windows.
            if len(self.pages) == self.page_count or len(text) > 8000:
                return
            page = {"rows": [], "next_row": None}
            self.pages.append(page)
            self.chars = 0
        page["rows"].append({"row": number, "text": text})
        self.chars += len(text)

    def finish(self) -> list[dict[str, Any]] | ValueError:
        if self.error:
            return self.error
        for page in self.pages:
            page.update(column_indices=[i + 1 for i in self.selected], matched=self.matched)
            if self.total is not None and self.matched:
                if self.scale:
                    page["decimal_sum"] = _fixed_total(self.total, self.scale)
                else:
                    page["integer_sum"] = str(self.total)
        return self.pages


def query_table_batch(
    stream: TextIO, delimiter: str, queries: list[dict[str, Any]], *,
    json_values: bool = False, page_count: int = 1,
) -> list[list[dict[str, Any]] | ValueError]:
    """One bounded scan. Invalid selectors fail separately, malformed tables fail together."""
    if type(page_count) is not int or page_count < 1 or not 1 <= len(queries) * page_count <= 16:
        raise ValueError("Expected 1 to 16 evidence windows")
    physical_lines: list[str] = []

    def capture_lines() -> Iterator[str]:
        for line in stream:
            physical_lines.append(line)
            yield line

    capture = any(q.get("quote") for q in queries)
    reader = csv.reader(capture_lines() if capture else stream, delimiter=delimiter, strict=True)
    header = next(reader, [])
    physical_lines.clear()
    if not header or len(set(header)) != len(header):
        raise ValueError("结果表缺少可唯一定位的列名")

    ordered: list[_Selection | ValueError] = []
    by_record: dict[int, list[_Selection]] = {}
    by_column: dict[int, dict[str, list[_Selection]]] = {}
    unfiltered: list[_Selection] = []
    for query in queries:
        try:
            item = _Selection(header, json_values=json_values, page_count=page_count, **query)
        except ValueError as error:
            ordered.append(error.with_traceback(None))
            continue
        ordered.append(item)
        if item.record is not None:
            by_record.setdefault(item.record, []).append(item)
        elif item.conditions:
            # Dispatch once per distinct leading column, not once per filter value.
            column, value = item.conditions.pop(0)
            by_column.setdefault(column, {}).setdefault(value, []).append(item)
        else:
            unfiltered.append(item)
    number = 0
    for row in reader:
        raw = "".join(physical_lines) if capture else ""
        physical_lines.clear()
        if not row:
            continue
        number += 1
        if len(row) != len(header):
            raise ValueError("记录的列数与表头不一致")
        for item in unfiltered:
            item.visit(number, row, raw)
        for item in by_record.get(number, ()):
            item.visit(number, row, raw)
        for column, groups in by_column.items():
            for item in groups.get(row[column], ()):
                item.visit(number, row, raw)
    return [s if isinstance(s, ValueError) else s.finish() for s in ordered]
