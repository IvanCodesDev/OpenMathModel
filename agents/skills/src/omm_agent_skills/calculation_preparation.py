"""Lossless preparation for a single, explicitly specified calculation.

Only inspect the inputs here. The experiment and independent verifier remain
responsible for the split, model, outputs and any sensitivity analysis.
"""
from __future__ import annotations

import inspect
import json
import re
from collections.abc import Callable, Sequence
from itertools import pairwise
from typing import Any

from .calculation_checks import calendar_day, number, read_records
from .calculation_protocol import calculation_input, daily_subject


def inspect_columns(rows: list[dict[str, str]], rules: dict[str, Any]) -> None:
    """Check field roles without fitting, imputing, deduplicating or sorting the output."""
    fields = rules["fields"]
    if not rows or set(rows[0]) != set(fields):
        raise ValueError("实际表头与登记的输入字段不一致")
    key = fields[0]
    if rules["unique"] and len({r[key] for r in rows}) != len(rows):
        raise ValueError("编号有重复")
    for row in rows:
        if any(not value.strip() for value in row.values()):
            raise ValueError("存在空白字段")
        for field in rules["numeric"]:
            value = number(row[field])
            if field in rules["nonnegative"] and value < 0:
                raise ValueError(f"{field} 出现负数")
            if field == rules.get("daily_count") and (value < 0 or value.denominator != 1):
                raise ValueError(f"{field} 须为非负计数")
        for field in rules["integers"]:
            if not re.fullmatch(r"0|[1-9][0-9]{0,14}", row[field]):
                raise ValueError(f"{field} 须为非负整数")
        if rules["positive"] and row[rules["positive"]] == "0":
            raise ValueError("容量必须为正")
        if any(row[field] not in ("1", "2") for field in rules["binary"]):
            raise ValueError("类别编码不符合题面")
    if rules["daily"]:
        days = sorted(calendar_day(r[key]) for r in rows)
        if any((b - a).days != 1 for a, b in pairwise(days)):
            raise ValueError("日期有重复或不连续")


def preparation_script(
    goal: str, files: Sequence[str], uploads: Any, reader: Callable[[str], str],
    row_count: int | None,
) -> str:
    """Offer the first sandbox attempt only for unchanged, fully profiled input."""
    if (type(row_count) is not int or row_count < 1 or len(files) != 1
            or not re.search(
                r"(?:^|[。；，,\n])\s*(?:仅|只)?使用\s*Python\s*标准库(?=[。；，,\s]|$)",
                goal, re.I,
            )
            or re.search(
                r"清洗|预处理|插补|补全|填充|异常|离群|纠正|修正|替换|拆分|合并|改名|重命名|"
                r"缩尾|抽样|去掉|可视化|绘图|插图|作图|图表|标记|缺测|过滤|另存|导出原表|"
                r"预先|重排|改写|删除|导出清单|pandas|numpy|scipy|第三方|再用|另用",
                goal, re.I,
            )):
        return ""
    source = calculation_input(goal, files, uploads, reader)
    if not source or len(source.rows) != row_count:
        return ""
    spec = source.spec
    fields = spec["fields"]
    key, kind = fields[0], source.method.__name__
    numeric = [] if kind == "majority" else fields[1:]
    integers = [key] if kind in ("pair_gain", "fifo") or spec.get("integer_id") else []
    capacity = fields[2] if kind == "pair_gain" else ""
    if capacity:
        integers.append(capacity)
    binary = fields[1:] if spec.get("binary_feature") else fields[2:] if kind == "majority" else []
    rules = dict(
        fields=fields, unique=kind != "majority", numeric=numeric,
        nonnegative=numeric if kind in ("fifo", "pair_gain") else [],
        integers=integers, positive=capacity, binary=binary, daily=kind == "rolling",
    )
    # Only a declared count supports this first-attempt check. The name of a
    # column, its observed range, or the suffix in 指数/系数 is insufficient.
    # Accept integer-valued decimals without rewriting their representation.
    if kind == "rolling" and daily_subject(goal, fields[1]) in {
        "人数", "报告数", "次数", "订单数", "件数", "条数", "例数", "笔数", "人次总数",
    }:
        rules["daily_count"] = fields[1]
    try:
        inspect_columns(source.rows, rules)
        checks: tuple[Callable[..., Any], ...] = (read_records, number, inspect_columns)
        if rules["daily"]:
            checks += (calendar_day,)
        functions = "\n\n".join(inspect.getsource(f) for f in checks)
    except (ValueError, TypeError, OSError, OverflowError):
        return ""
    config = dict(path=source.path, sha256=source.digest, rules=rules)
    settings = json.dumps(config, ensure_ascii=False)
    return _IMPORTS + functions + f"\nconfig = json.loads({settings!r})\n" + _RUN


_IMPORTS = '''"""核对题面指定的原始字段，保留全部记录、原值和原顺序。"""
import csv, hashlib, io, json, re
from datetime import date
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from typing import Any

'''

_RUN = '''
source = Path(config["path"])
raw = source.read_bytes()
if hashlib.sha256(raw).hexdigest() != config["sha256"]:
    raise ValueError("原表与登记版本不一致")
rows = read_records(raw.decode("utf-8-sig"))
inspect_columns(rows, config["rules"])

output = Path("cleaned") / source.name
output.parent.mkdir(exist_ok=True)
output.write_bytes(raw)
saved = output.read_bytes()
if saved != raw:
    raise ValueError("清洗表没有完整保留上传记录")
metrics = dict(rows_before=len(rows), rows_after=len(read_records(saved.decode("utf-8-sig"))),
               imputed_columns=[])
print("OMM_METRICS_JSON:", json.dumps(metrics, ensure_ascii=False))
'''
