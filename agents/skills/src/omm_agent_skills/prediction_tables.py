"""Check whether a row-level forecast export can be joined back to its observations."""
from __future__ import annotations

import ast
import csv
import io
import re
from decimal import Decimal, InvalidOperation

from omm_agent_core.csv_coverage import csv_coverage

_OBSERVED = {"actual", "observed", "y_true", "实测值", "真值"}
# Match value columns conservatively. A forecast_date or prediction_id can
# itself identify a sample and must remain among the possible join keys.
_PREDICTION = re.compile(r"(?:^|_)(?:prediction|predicted|forecast|pred)(?:_value)?$|预测值$", re.I)


def monthly_coverage_note(text: str, months: object) -> str:
    """Describe a complete small result table without treating input duration as output coverage."""
    summary = csv_coverage(io.StringIO(text.lstrip("\ufeff"), newline=""))
    return coverage_summary_note(summary, months)


def coverage_summary_note(summary: dict, months: object) -> str:
    if type(months) not in (int, float) or months <= 1 or (isinstance(months, float) and not months.is_integer()):
        return ""
    if not summary:
        return ""
    rows, columns = summary["rows"], summary["columns"]
    periods = summary["distinct_months"]
    if summary["truncated"]:
        if periods is None or periods < months:
            observed = f"，已见 {periods} 个不同年月" if periods is not None else ""
            return f"results.csv 仅核对前 {rows} 条记录{observed}。全表对指标 n_months={int(months)} 的覆盖情况待核实。"
        return ""
    if periods is not None and periods < months:
        return (f"指标 n_months={int(months)}，results.csv 中 {rows} 条数据记录仅含"
                f" {periods} 个不同年月。请核对输入时段、实际输出的月份和缺测情况。")
    if rows < months and columns < months:
        return (f"指标 n_months={int(months)}，本次 results.csv 有 {rows} 条数据记录、{columns} 列。"
                "请区分输入覆盖期与输出粒度。若报告逐月结果，请提供可按月份核对的明细；"
                "若交付汇总值，请注明汇总时段。")
    return ""


def composite_merge_keys(code: str) -> list[tuple[str, ...]]:
    """Use only explicit multi-column joins. A dataframe's row order is not a key."""
    if "merge" not in code:
        return []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []
    keys = []
    for call in ast.walk(tree):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "merge"):
            continue
        for kw in call.keywords:
            if kw.arg != "on" or not isinstance(kw.value, (ast.List, ast.Tuple)):
                continue
            if not all(isinstance(col, ast.Constant) and isinstance(col.value, str) for col in kw.value.elts):
                continue
            fields = tuple(dict.fromkeys(col.value for col in kw.value.elts))
            if len(fields) > 1 and fields not in keys:
                keys.append(fields)
    return keys


def prediction_key_problem(text: str, keys: list[tuple[str, ...]], *, truncated: bool = False) -> str:
    """Require concrete conflicting rows; skip aggregates and tables with other possible identifiers."""
    if truncated:
        text = text.rpartition("\n")[0]
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
    try:
        header = next(reader, [])
        if not header or len(set(header)) != len(header):
            return ""
        observed = [i for i, field in enumerate(header) if field.casefold() in _OBSERVED]
        predicted = {i for i, field in enumerate(header) if _PREDICTION.search(field)}
        if len(observed) != 1 or not predicted:
            return ""
        identity = [i for i in range(len(header)) if i not in observed and i not in predicted]
        present = {header[i] for i in identity}
        join_key = next((key for key in keys if present and present <= set(key)), None)
        if join_key is None:
            return ""
        seen = {}
        for number, row in enumerate(reader, 1):
            if len(row) != len(header):
                continue
            sample = tuple(row[i] for i in identity)
            actual = row[observed[0]].strip()
            if not actual or not all(sample):
                continue
            try:
                numeric = Decimal(actual)
            except InvalidOperation:
                pass  # Non-numeric class labels compare as strings.
            else:
                if not numeric.is_finite():
                    continue
                actual = numeric
            previous, first_row = seen.setdefault(sample, (actual, number))
            if previous != actual:
                missing = "、".join(k for k in join_key if k not in present)
                columns = "、".join(header[i] for i in identity)
                reason = f"脚本的合表键还包含 {missing}。" if missing else "这组键无法唯一识别实测样本。"
                return (f"results.csv 第 {first_row}、{number} 条数据记录的 {columns} 相同，实测值却不同。"
                        f"{reason}请从相应样本保留完整键或其他可核验的唯一标识，"
                        "让下游按键配对预测与真值。")
    except csv.Error:
        pass
    return ""
