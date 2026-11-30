"""Bounded previews and exact record lookups for adopted CSV and TSV artifacts."""
from __future__ import annotations

import csv
import json
import re
from collections.abc import Mapping
from typing import TextIO

from omm_agent_skills.paper_query_count import short_integer_quote, valid_evidence_quote


def table_preview(stream: TextIO, delimiter: str, limit: int) -> tuple[str, bool, dict | None]:
    prefix = stream.read(limit + 1)
    truncated = len(prefix) > limit
    stream.seek(0)
    consumed = 0
    boundary = 0

    def lines():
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
                start_row: int, limit: int, record: int | None = None, quote: str = "", *, json_values=False) -> dict:
    """Row numbers count non-empty data records, including records with embedded newlines."""
    if quote != "" and not valid_evidence_quote(quote, json_values=json_values):
        raise ValueError("按原文定位须提供至少四个字符的连续表内引文")
    integer = (re.compile(r"(?<![A-Za-z0-9_.+−-])" + quote + r"(?![A-Za-z0-9_]|\.[0-9])")
               if json_values and short_integer_quote(quote) else None)
    physical_lines = []

    def capture_lines():
        for line in stream:
            physical_lines.append(line)
            yield line

    reader = csv.reader(capture_lines() if quote and not integer else stream, delimiter=delimiter, strict=True)
    header = next(reader, [])
    if integer and "value" not in header:
        raise ValueError("JSON 指针表缺少 value 列")
    value_index = header.index("value") if integer else None
    physical_lines.clear()
    if not header or len(set(header)) != len(header):
        raise ValueError("结果表缺少可唯一定位的列名")
    if (not isinstance(filters, Mapping) or any(key not in header or not isinstance(value, str)
                                               for key, value in filters.items())
            or not isinstance(columns, list) or any(name not in header for name in columns)
            or len(set(columns)) != len(columns)):
        raise ValueError("筛选条件须使用原始列名和字符串值，返回列须来自表头且不能重复")
    if type(start_row) is not int or start_row < 1 or type(limit) is not int or limit < 1:
        raise ValueError("起始记录号与窗口长度须为正整数")
    if record is not None and (type(record) is not int or record < 1 or start_row != 1):
        raise ValueError("record 须为正整数，单条定位请省略 start_row")
    limit = min(limit, 16)
    selected = [i for i, name in enumerate(header) if not columns or name in columns]
    conditions = [(header.index(key), value) for key, value in filters.items()]
    records, matched, chars = 0, 0, 0
    # A single explicitly projected integer column can support an exact total.
    # Empty, decimal, missing, or overlong cells invalidate the whole total.
    total = 0 if len(columns) == 1 else None
    rows = []
    next_row = None
    for row in reader:
        recorded_text = "".join(physical_lines) if quote else ""
        physical_lines.clear()
        if not row:
            continue
        records += 1
        if len(row) != len(header):
            raise ValueError("记录的列数与表头不一致")
        if record is not None and records != record:
            continue
        if integer:
            if not integer.search(row[value_index]):
                continue
        elif quote and quote not in recorded_text and not any(quote in cell for cell in row):
            continue
        if any(row[index] != value for index, value in conditions):
            continue
        matched += 1
        if total is not None:
            cell = row[selected[0]]
            total = total + int(cell) if re.fullmatch(r"[+-]?[0-9]{1,64}", cell) else None
        if records < start_row or next_row is not None:
            continue
        values = {header[i]: row[i] for i in selected}
        text = json.dumps(values, ensure_ascii=False)
        if len(rows) >= limit or chars + len(text) > 8000:
            if not rows:
                raise ValueError("单条记录超出窗口大小，请减少返回列")
            next_row = records
            continue
        rows.append({"row": records, "text": text})
        chars += len(text)
    result = {"rows": rows, "column_indices": [i + 1 for i in selected], "matched": matched, "next_row": next_row}
    if total is not None and matched:
        result["integer_sum"] = str(total)
    return result
