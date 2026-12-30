"""Declarative input checks for method templates. Never run imported code or formulas."""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from itertools import islice
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .workbook_input import (
    TABLE_BYTES_LIMIT,
    checked_workbook_size,
    open_workbook,
    worksheet_header,
)

MAX_ROWS = 100_000
_MAX_CELLS = 1_000_000
_MAX_WIDTH = 256
_ROLE = r"^[a-z][a-z0-9_]{0,31}$"
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]{1,3})?")
Role = Annotated[str, Field(pattern=_ROLE, max_length=32)]
ColumnName = Annotated[str, Field(min_length=1, max_length=120)]
Limit = Annotated[str, Field(min_length=1, max_length=64)]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


def _label(text: str) -> str:
    if text != text.strip() or not text or any(
        unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in text
    ):
        raise ValueError("名称不能留空、带首尾空白或包含控制字符")
    return text


def _number(text: str) -> Decimal:
    if len(text) > 64 or not _NUMBER.fullmatch(text):
        raise ValueError("需要十进制数值")
    return Decimal(text)


class ColumnRule(StrictModel):
    role: Role
    label: str = Field(min_length=1, max_length=40)
    kind: Literal["number", "integer", "category", "date"]
    min_distinct: int = Field(default=1, ge=1, le=MAX_ROWS)
    max_distinct: int | None = Field(default=None, ge=1, le=MAX_ROWS)
    unique: bool = False
    allow_blank: bool = False
    # Decimal strings keep the bound identical across JSON parsers and exports.
    minimum: Limit | None = None
    maximum: Limit | None = None
    regular_dates: bool = False

    _check_label = field_validator("label")(_label)

    def check_capacity(self, rows: int) -> None:
        needed = max(
            self.min_distinct, 3 if self.regular_dates else 1,
            rows if (self.unique or self.regular_dates) and not self.allow_blank else 1,
        )
        if self.max_distinct is not None and self.max_distinct < needed:
            raise ValueError("行数、唯一性与取值数的条件相互冲突")
        if self.minimum is None or self.maximum is None:
            return
        low, high = _number(self.minimum), _number(self.maximum)
        if self.kind == "integer":
            first = int(low.to_integral_value(rounding=ROUND_CEILING))
            last = int(high.to_integral_value(rounding=ROUND_FLOOR))
            if last - first + 1 < needed:
                raise ValueError("整数范围内的可选取值数不足")
        elif low == high and needed > 1:
            raise ValueError("数值范围内只有一个可选取值")

    @model_validator(mode="after")
    def consistent(self) -> ColumnRule:
        if self.max_distinct is not None and self.max_distinct < self.min_distinct:
            raise ValueError("不同取值数的上下限相反")
        if self.minimum is not None or self.maximum is not None:
            if self.kind not in ("number", "integer"):
                raise ValueError("数值边界仅适用于数值列")
            low = _number(self.minimum) if self.minimum is not None else None
            high = _number(self.maximum) if self.maximum is not None else None
            if low is not None and high is not None and low > high:
                raise ValueError("数值范围的上下限相反")
        if self.regular_dates and (self.kind != "date" or self.allow_blank):
            raise ValueError("等间隔日期须为非空日期列")
        self.check_capacity(1)
        return self


class TemplateDefinition(StrictModel):
    name: str = Field(min_length=1, max_length=80)
    method_id: str = Field(pattern=r"^method:[a-z0-9]+(-[a-z0-9]+)*$", max_length=80)
    min_rows: int = Field(default=1, ge=1, le=MAX_ROWS)
    columns: list[ColumnRule] = Field(min_length=1, max_length=16)

    _check_name = field_validator("name")(_label)

    @model_validator(mode="after")
    def consistent(self) -> TemplateDefinition:
        if len({rule.role for rule in self.columns}) != len(self.columns):
            raise ValueError("字段角色不能重复")
        # All roles share one table. A different role may raise its minimum row count.
        rows = max([self.min_rows, *(max(c.min_distinct, 3 if c.regular_dates else 1)
                                    for c in self.columns)])
        if rows * len(self.columns) > _MAX_CELLS:
            raise ValueError("模板所需的最小数据量超过整表核对限额")
        for column in self.columns:
            column.check_capacity(rows)
        return self


class TableBinding(StrictModel):
    artifact_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    columns: dict[Role, ColumnName] = Field(min_length=1, max_length=16)
    sheet: str | None = Field(default=None, min_length=1, max_length=31)

    @model_validator(mode="after")
    def consistent(self) -> TableBinding:
        for key in self.columns.values():
            _label(key)
        if len(set(self.columns.values())) != len(self.columns):
            raise ValueError("不同角色须绑定不同的数据列")
        if self.sheet is not None:
            _label(self.sheet)
        return self


class Measurement(StrictModel):
    role: str
    column: str
    distinct: int
    blank: int
    invalid: int
    outside_bounds: int
    duplicates: int
    irregular: int
    problems: list[str]


class InputReport(StrictModel):
    status: Literal["matched", "mismatch"]
    rows: int
    sheet: str | None
    columns: list[Measurement]
    problems: list[str]


def _date(value: Any) -> date:
    if isinstance(value, datetime):
        if value.time() != time():
            raise ValueError("日期含有时分秒")
        return value.date()
    if isinstance(value, date):
        return value
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("日期须为 YYYY-MM-DD")
    return date.fromisoformat(value)


@dataclass
class _Column:
    rule: ColumnRule
    name: str
    distinct: set[Any] = field(default_factory=set)
    blank: int = 0
    invalid: int = 0
    outside: int = 0
    duplicates: int = 0
    irregular: int = 0
    last: date | None = None
    interval: int | None = None

    def __post_init__(self) -> None:
        self.low = _number(self.rule.minimum) if self.rule.minimum is not None else None
        self.high = _number(self.rule.maximum) if self.rule.maximum is not None else None

    def add(self, raw: Any) -> None:
        if raw is _INVALID_CELL:
            self.invalid += 1
            return
        value = "" if raw is None else str(raw).strip()
        if not value:
            self.blank += 1
            return
        if len(value) > 4096:
            raise ValueError("数据单元格过长")
        item: str | date | Decimal
        try:
            if self.rule.kind == "category":
                item = value
            elif self.rule.kind == "date":
                item = _date(raw if isinstance(raw, date) else value)
                if self.rule.regular_dates and self.last is not None:
                    step = (item - self.last).days
                    if self.interval is None:
                        self.interval = step
                    if step <= 0 or step != self.interval:
                        self.irregular += 1
                self.last = item
            else:
                item = _number(value)
                if self.rule.kind == "integer" and item != item.to_integral_value():
                    raise ValueError
                if ((self.low is not None and item < self.low)
                        or (self.high is not None and item > self.high)):
                    self.outside += 1
        except (ValueError, InvalidOperation):
            self.invalid += 1
            return
        if item in self.distinct:
            self.duplicates += 1
        else:
            self.distinct.add(item)

    def result(self) -> Measurement:
        rule = self.rule
        problems = []
        count = len(self.distinct)
        if self.blank and not rule.allow_blank:
            problems.append("blank")
        if self.invalid:
            problems.append("invalid")
        if self.outside:
            problems.append("outside_bounds")
        if self.duplicates and rule.unique:
            problems.append("duplicate")
        if count < rule.min_distinct:
            problems.append("too_few_distinct")
        if rule.max_distinct is not None and count > rule.max_distinct:
            problems.append("too_many_distinct")
        if rule.regular_dates and (count < 3 or self.irregular):
            problems.append("irregular_dates")
        return Measurement(
            role=rule.role, column=self.name, distinct=count, blank=self.blank,
            invalid=self.invalid, outside_bounds=self.outside, duplicates=self.duplicates,
            irregular=self.irregular, problems=problems,
        )


_INVALID_CELL = object()


def _worksheet_rows(sheet: Any) -> Iterator[list[Any]]:
    # Use the same caption detection as staging. Uncached and cached formulas
    # both require independent confirmation, even in a categorical field.
    start = worksheet_header(sheet)
    for row in islice(sheet.rows, start, None):
        yield [_INVALID_CELL if c.data_type in ("f", "e") else c.value for c in row]


def _measure(
    definition: TemplateDefinition, binding: TableBinding, records: Iterable[Sequence[Any]],
    *, sheet: str | None = None,
) -> InputReport:
    if set(binding.columns) != {r.role for r in definition.columns}:
        raise ValueError("请逐项绑定模板要求的全部字段，不能添加额外角色")
    reader = iter(records)
    raw = next(reader, ())
    if not 1 <= len(raw) <= _MAX_WIDTH:
        raise ValueError("数据表缺少表头或超过 256 列")
    headers: list[str] = []
    for cell in raw:
        if not isinstance(cell, str) or len(cell) > 120:
            raise ValueError("表头须为简短、非空的文字")
        headers.append(_label(cell.strip()))
    if len(set(headers)) != len(headers):
        raise ValueError("表头包含重名列，请先区分")
    if not set(binding.columns.values()) <= set(headers):
        raise ValueError("所选数据列在原表中不存在")
    columns = [
        (headers.index(binding.columns[r.role]), _Column(r, binding.columns[r.role]))
        for r in definition.columns
    ]
    rows = 0
    for rows, cells in enumerate(reader, 1):
        if rows > MAX_ROWS or rows * len(headers) > _MAX_CELLS:
            raise ValueError("数据超过整表核对限额，不能依据预览判定适用条件")
        if sheet is not None and len(cells) < len(headers):
            # XLSX omits empty trailing cells. Retain each missing value as
            # a blank for the appropriate rule, without shifting the row.
            cells = [*cells, *([None] * (len(headers) - len(cells)))]
        if len(cells) != len(headers):
            raise ValueError(f"第 {rows} 条数据与表头列数不一致")
        for index, column in columns:
            column.add(cells[index])
    measurements = [col.result() for _, col in columns]
    problems = ["too_few_rows"] if rows < definition.min_rows else []
    matched = not problems and not any(col.problems for col in measurements)
    return InputReport(
        status="matched" if matched else "mismatch", rows=rows, sheet=sheet,
        columns=measurements, problems=problems,
    )


def inspect_input(
    definition: TemplateDefinition, binding: TableBinding, content: bytes, filename: str,
) -> InputReport:
    """Measure all records or refuse the check. Do not return example field values."""
    if not content or len(content) > TABLE_BYTES_LIMIT:
        raise ValueError("需要非空且不超过 10 MB 的原始数据表")
    if filename.lower().endswith(".xlsx"):
        checked_workbook_size(content)
        with closing(open_workbook(content, data_only=False)) as workbook:
            names = [ws.title for ws in workbook.worksheets]
            sheet = binding.sheet or (names[0] if len(names) == 1 else None)
            if not sheet or sheet not in names:
                raise ValueError("请指定工作簿中唯一的目标工作表")
            return _measure(definition, binding, _worksheet_rows(workbook[sheet]), sheet=sheet)
    if not filename.lower().endswith(".csv") or binding.sheet is not None:
        raise ValueError("请使用 CSV 或 XLSX，只有工作簿可指定工作表")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("gbk")
    if "\x00" in text:
        raise ValueError("数据表包含空字符")
    return _measure(definition, binding, csv.reader(io.StringIO(text, newline=""), strict=True))
