"""Conservative Python checks for success-only populations in reported rates."""

from __future__ import annotations

import ast
import csv
import io
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from .csv_selection import FirstRecords, bound_csv_rows, first_record_key
from .source_preflight import csv_write_target

_RATE_COLUMN = re.compile(r"(?:率|比例|(?:^|[_ ])(?:rate|ratio|proportion))$", re.I)
_GROUP = re.compile(r"(\w+)[（(] *(\w+?) *(?:为|=) *(\w+) *[）)]")


def aggregate_scopes(goal: str) -> tuple[str, ...]:
    """One overall rate and explicitly named filters on one field, without an outer grouping."""
    if re.search(
        r"各|每(?!\w{1,12}一(?:条|行)(?:记录)?[，。；,])|逐|分组|分层|分别作答|第[\d一二三四五六七八九十]+问"
        r"|问题[\d一二三四五六七八九十]|按[^。，；\n]{1,30}(?:统计|计算|汇总|拆分|划分)"
        r"|明细|交叉|另[用按列]|分开|多表|对照组|宽表|表头|列名|字段名|分别(?:输出|导出|建模)",
        goal,
    ):
        return ()
    matches = re.findall(
        r"分别(?:统计|计算|汇总)([\w、（）()= ]{1,256})的([\w、]{1,80}率)(?=[。；，,\n]|$)", goal
    )
    if len(matches) != 1 or matches[0][1].count("率") != 1:
        return ()
    first, *groups = matches[0][0].split("、")
    overall = ("全体", "整体", "总体", "全部", "全样本", "全年", "全赛季")
    if not first.endswith(overall):
        return ()
    if len(groups) == 1:
        # A shared field declaration is safe only when the group names
        # explicitly repeat the values in the same order (e.g. A线和B线).
        pair = re.fullmatch(
            r"(\w+?) *(线|组|班|区|类|型) *(?:和|与|及) *(\w+?) *\2 *"
            r"[（(] *(\w+?) *(?:为|=) *\1 *或 *\3 *[）)]", groups[0],
        )
        if pair:
            groups = [f"{v}{pair[2]}（{pair[4]} 为 {v}）" for v in (pair[1], pair[3])]
    if len(groups) < 2:
        return ()
    labels, fields, values = [first], set(), set()
    for group in groups:
        match = _GROUP.fullmatch(group)
        if not match or match[1] in labels or match[3] in values:
            return ()
        labels.append(match[1])
        fields.add(match[2])
        values.add(match[3])
    return (first, *groups) if len(fields) == 1 else ()


def extra_id_breakdown(table: str, scopes: tuple[str, ...]) -> str | None:
    """Reject a wide summary repeated per identifier, not long or unrecognised tables."""
    if not scopes:
        return None
    rows = csv.reader(io.StringIO(table.lstrip("\ufeff"), newline=""), strict=True)
    try:
        header = next(rows, [])
        ids = [i for i, name in enumerate(header)
               if re.fullmatch(r"\w{0,60}(?:ID|Id|_id|编号)|id", name.strip())]
        rates = [i for i, name in enumerate(header) if _RATE_COLUMN.search(name.strip())]
        if len(ids) > 1 or len(rates) != len(scopes) or len(set(header)) != len(header):
            return None
        # An ID may be renamed to an arbitrary label. In that case require a
        # full set of rates with accompanying counts, and more distinct rows
        # than the entire list of requested scopes could account for.
        if not ids and (len(header) < 2 * len(rates) + 1 or 0 in rates):
            return None
        key = ids[0] if ids else 0
        seen = set()
        for row in rows:
            if not any(row):
                continue
            if len(row) != len(header) or not row[key].strip():
                return None
            if not all(re.fullmatch(r"(?:0(?:\.\d+)?|1(?:\.0+)?)", row[i].strip()) for i in rates):
                return None
            if not ids and sum(v.strip().isdigit() for i, v in enumerate(row)
                               if i and i not in rates) < len(rates):
                return None
            seen.add(row[key].strip())
            if len(seen) > (1 if ids else len(scopes)):
                label = header[key] if ids else "首列"
                return (
                    f"结果表按 {label} 拆出多行，每行又包含全部 {len(rates)} 个比例。"
                    "请在全表上只汇总题面列出的范围，不按额外编号拆分。每个范围各算一次分母和分子。"
                )
    except csv.Error:
        return None
    return None


def population_evidence(goal: str, raw: str, cleaned: str) -> dict[str, Any]:
    """Compare two complete, bounded CSVs by an explicit first-occurrence key.

    Report observations only, never infer an inclusion rule or approve a table.
    Decline ambiguous keys, changed identifiers and non-rectangular input.
    """
    try:
        tables = []
        for text in (raw, cleaned):
            reader = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
            header = next(reader, [])
            if not header or len(header) > 80 or len(set(header)) != len(header) or not all(header):
                return {}
            rows = [row for row in reader if row]
            if not rows or any(len(row) != len(header) for row in rows):
                return {}
            tables.append([dict(zip(header, row)) for row in rows])
    except csv.Error:
        return {}
    original, output = tables
    explicit = first_record_key(goal)
    keys = [
        name for name in original[0] if name in output[0] and len(name) <= 80
        and (name == explicit or re.search(
            r"(?<![A-Za-z0-9_])" + re.escape(name)
            + r"[\x60’”」 ]*(?:的)?(?:首次出现|第一次出现)", goal,
        ))
    ]
    if len(keys) != 1:
        return {}
    key = keys[0]
    first: dict[str, dict[str, str]] = {}
    for row in original:
        first.setdefault(row[key], row)
    kept = {row[key] for row in output}
    if any(not value.strip() for value in first) or not kept <= first.keys():
        return {}
    removed = [row for value, row in first.items() if value not in kept]
    fields = {}
    for name in original[0]:
        if name == key or name not in output[0] or name not in goal or len(name) > 80:
            continue
        try:
            values = [float(row[name]) for row in output]
            excluded = [float(row[name]) for row in removed if row[name].strip()]
        except ValueError:
            continue
        if not all(math.isfinite(value) for value in values + excluded):
            continue
        fields[name] = {"未保留的首条记录中空值数": len(removed) - len(excluded),
                        "未保留的首条记录中负值数": sum(x < 0 for x in excluded),
                        "保留值范围": [min(values), max(values)]}
        if len(fields) >= 8:
            break
    # Compare shared cells by their original key, even when the cleaned table
    # is sorted differently. Textual changes may just be number formatting.
    shared = [name for name in original[0] if name != key and name in output[0] and len(name) <= 80]
    differences = {
        name: sum(row[name] != first[row[key]][name] for row in output) for name in shared[:12]
    }
    numeric_differences = {}
    for name in fields:
        try:
            pairs = [(Decimal(row[name]), Decimal(first[row[key]][name])) for row in output]
        except InvalidOperation:
            continue
        if all(a.is_finite() and b.is_finite() for a, b in pairs):
            numeric_differences[name] = sum(a != b for a, b in pairs)
    return {"按题面首次出现键": key, "原始行数": len(original),
            "保留行与原表首条记录的逐列数值差异行数": numeric_differences,
            "保留行与原表首条记录的逐列文本差异行数": differences,
            "后续重复行数": len(original) - len(first), "不同键数": len(first),
            "清洗表未保留的键数": len(removed), "清洗表重复行数": len(output) - len(kept),
            "清洗表行数": len(output), "数值列对照": fields}


def specific_rate_precision(requirements: str) -> tuple[str, str] | None:
    """Only a single, explicitly named decimal rate can narrow a general precision claim."""
    if len(re.findall(r"位小数", requirements)) != 1:
        return None
    match = re.search(
        r"(?:^|[。；\n])\s*(胜率|准确率|合格率|通过率|比例|比率)"
        r"(?:以\s*0\s*(?:至|到|~)\s*1\s*的小数表示[，,]\s*)?"
        r"(?:保留|精确到)\s*([1-9]|1[0-5]|[一二两三四五六七八九十])\s*位小数\s*(?=[。；\n]|$)",
        requirements,
    )
    return (match[1], match[2]) if match else None


def rate_decimal_places(goal: str) -> int | None:
    """Recognize an explicit common scale, never infer one from example values."""
    if specific := specific_rate_precision(goal):
        digits = specific[1].replace("两", "二")
        return int(digits) if digits.isdigit() else "一二三四五六七八九十".index(digits) + 1
    scales: set[int] = set()
    for clause in re.split(r"[。；;，,（）()\n]", goal):
        if re.search(r"不(?:用|要|必)|无需|不要求|至少|最多|有效数字", clause):
            continue
        rules = re.findall(
            r"(?:比例|比率|各项率)\s*(?:保留|精确到)\s*([1-9]|1[0-5]|[一二三四五六七八九十])\s*位小数",
            clause.replace("两", "二"),
        )
        scales.update(int(n) if n.isdigit() else "一二三四五六七八九十".index(n) + 1 for n in rules)
    return scales.pop() if len(scales) == 1 else None


def rate_comparison_problem(checks: Iterable[Any], places: int) -> str | None:
    """Flag a failed equality between an unrounded rate and its exact CSV rendering.

    Never change the reported verdict or the acceptance threshold. The script
    must rerun the comparison on the requested scale, keeping its original ID.
    """
    for row in checks:
        if not isinstance(row, Mapping) or row.get("passed") is not False or row.get("operator") != "==":
            continue
        if "threshold_metric" in row or "value_metric" in row:
            continue
        if not re.search(r"比例|率|(?:^|[_ ])(?:rate|ratio|proportion)(?:$|[_ ])",
                         f"{row.get('id', '')} {row.get('name', '')}", re.I):
            continue
        value, threshold = row.get("value"), row.get("threshold")
        if not all(isinstance(v, (float, int)) and not isinstance(v, bool) and 0 <= v <= 1
                   for v in (value, threshold)):
            continue
        if value != threshold and float(format(value, f".{places}f")) == threshold:
            return (f"检查 {str(row.get('id'))[:80]} 把未舍入的比例与按 {places} 位小数显示的值直接判等。"
                    f'请将原表重算比例用 float(format(rate, ".{places}f")) 转成题面精度，'
                    "再与交付表实测值比较。保留原检查编号、阈值和方向，不要放宽容差。"
                    "仍有差异时如实报告失败。")
    return None


def _count_fields(
    header: list[str], metric: str, goal: str,
) -> tuple[int, int] | None:
    """Only bind named, unweighted counts with an explicit denominator rule."""
    if ("计入分母" not in goal or re.search(
        r"加权|平滑|校正|置信|预测|估计|截断|截尾|向下取整|向上取整|不计入分母", goal
    )):
        return None
    samples = {"样本数", "样本量", "sample_count", "total_samples"}
    passed = {"pass_count", "passed_count"}
    names = {
        "合格率": (
            {"合格数", "合格样本数", "合格件数", "qualified_count"} | passed,
            {"总件数"} | samples,
        ),
        "通过率": ({"通过数", "通过样本数"} | passed, samples),
        "胜率": (
            {"胜场", "胜场数", "wins", "win_count"},
            {"场次", "总场次", "比赛场次", "matches", "match_count"},
        ),
    }
    if metric not in names:
        return None
    hit, total = names[metric]
    hits = [i for i, col in enumerate(header) if col.lower() in hit]
    totals = [i for i, col in enumerate(header) if col.lower() in total]
    if len(hits) == len(totals) == 1:
        return hits[0], totals[0]
    return None


def open_outcome_rule(goal: str) -> tuple[str, str, str] | None:
    """A numerator and an inclusive denominator do not define a codebook."""
    conditions = re.findall(
        r"(?:^|[。；\n])\s*(\w+?)\s*为\s*(\w+?)\s*算(合格|通过)[，,]"
        r"(?:其余|其他|空白和其他结果)均?计入分母(?=[。；\n]|$)", goal,
    )
    if len(conditions) != 1 or re.search(
        r"加权|大小写|模糊|按比例|有效样本|排除|不计入分母|合法值|取值范围|白名单|仅允许"
        r"|字典|枚举|允许值|可选值|取值(?:为|仅|限定)|只能(?:是|为|取)|仅限于|非法值", goal
    ):
        return None
    field, positive, label = conditions[0]
    return field, positive, label


def explicit_outcome_rule(goal: str) -> tuple[str, str] | None:
    rule = specific_rate_precision(goal)
    condition = open_outcome_rule(goal)
    if not rule or not condition or condition[2] + "率" != rule[0]:
        return None
    return condition[0], condition[1]


def outcome_rule_note(goal: str) -> str:
    """Only a numerator was declared. Do not invent a binary data dictionary."""
    condition = open_outcome_rule(goal)
    if not condition:
        return ""
    field, hit, _ = condition
    return (
        f"\n题面规定「{field}」等于「{hit}」时计入分子，其余结果也计入分母。"
        "未命中本身不代表格式异常。不得自行限定两种合法取值，也不得据此新增无效值检查。"
        "仍须按题面检查字段、缺失和去重规则，保留已登记的检查。"
    )


def outcome_domain_review(goal: str, source: str, checks: Iterable[Mapping[str, Any]]) -> str:
    """Flag inferred code lists for review without discarding measured failures."""
    from .criteria import outcome_codes, outcome_counters

    rule = open_outcome_rule(goal)
    if not rule or len(source) > 128 * 1024 or "not" not in source:
        return ""
    field, positive, _ = rule
    if not any(
        field in str(row.get("name") or "")
        and re.search(r"非法|格式异常|格式错误|无效|不合法", str(row.get("name") or ""))
        and row.get("operator") in ("==", "<=") and row.get("threshold") == 0
        for row in checks
    ):
        return ""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return ""
    line = next((n for n, _, enum in outcome_counters(tree, field, positive) if enum), None)
    if line is None:
        # Unbound comparisons are review questions only, never grounds to block execution.
        for node in ast.walk(tree):
            match node:
                case ast.Compare(
                    left=ast.Subscript(value=ast.Name(), slice=ast.Constant(value=column)),
                    ops=[ast.NotIn()], comparators=[codes],
                ) if column == field and outcome_codes(codes, positive):
                    line = node.lineno
                    break
    if line is None:
        return ""
    return (
        f"\n第 {line} 行枚举 {field} 取值，另有格式检查要求错误数为零。"
        f"题面只指定 {positive} 计入分子，其他结果也计入分母。"
        "核对该列表与异常计数的关系及独立依据。样本中只出现这些值不能证明其他值非法。"
        "区分分母统计、缺失和格式检查，保留实测失败及已登记标准。"
    )


def first_record_groups(goal: str, profile: Mapping[str, Any]) -> dict[str, tuple[int, int]]:
    'Bind the explicit group labels to a complete, verified raw/retained profile.'
    scopes = aggregate_scopes(goal)
    groups = {}
    field = ""
    for scope in scopes[1:]:
        match = _GROUP.fullmatch(scope)
        if not match or (field and field != match[2]):
            return {}
        field = match[2]
        groups[match[1]] = match[3]
    if not groups or field not in profile:
        return {}
    pair = profile[field]
    if set(groups.values()) != set(pair["raw"]):
        return {}
    result = {}
    for label, code in groups.items():
        counts = pair["raw"][code], pair["first"].get(code, 0)
        result[label] = counts
        result[f"{label}（{code}）"] = counts
    return result


def input_field_observations(goal: str, raw: str, digest: str, before: int, after: int) -> str:
    """Measure the raw population, including duplicates. Do not infer a codebook."""
    key = first_record_key(goal)
    scopes = aggregate_scopes(goal)
    condition = explicit_outcome_rule(goal)
    if not key or not scopes or not condition:
        return ""
    groups = [_GROUP.fullmatch(scope) for scope in scopes[1:]]
    codes = {m[3] for m in groups if m}
    if not groups or not groups[0] or len(codes) != len(groups):
        return ""
    group, outcome = groups[0][2], condition[0]
    fields = {key, group, outcome}
    parsed = bound_csv_rows(raw, digest, before)
    if not parsed or len(fields) != 3 or not fields.issubset(parsed[0]):
        return ""
    header, rows = parsed
    k, g, y = map(header.index, (key, group, outcome))
    if len({row[k] for row in rows}) != after or any(
        not row[k] or row[k] != row[k].strip() for row in rows
    ):
        return ""
    empty = sum(not cell.strip() for row in rows for cell in row)
    other = sum(bool(row[g].strip()) and row[g] not in codes for row in rows)
    return (
        f"系统按去重前的上传原表逐行核对，文件校验值匹配。{before} 条数据记录均可按 CSV 解析，"
        f"每条 {len(header)} 列，空值或仅含空白字符的单元格共 {empty} 个。"
        f"{key} 有 {after} 个不同的非空原字符串，已核对清洗表保留各键的首条记录。"
        f"{group} 空白 {sum(not row[g].strip() for row in rows)} 行，"
        f"非空且不属于题面列举分组的有 {other} 行。"
        f"{outcome} 空白 {sum(not row[y].strip() for row in rows)} 行，未命中不等于格式错误。"
        "这些是输入检查，不能证明未约定的格式、样本独立性或实验计算正确。"
    )


def first_record_profile(
    goal: str, raw: str, rows: int | None, proof: Mapping[str, Any],
) -> dict[str, dict[str, dict[str, int]]]:
    """Count only the requested categorical fields, before and after first-row selection."""
    scopes = aggregate_scopes(goal)
    condition = explicit_outcome_rule(goal)
    selection = FirstRecords.capture(goal, raw, rows, descriptive_csv=True)
    if (not condition or not selection or not selection.preserve_values
            or proof.get("column") != selection.column
            or proof.get("duplicates") != selection.input_rows - len(selection.first)
            or len(scopes) < 2 or not (match := _GROUP.fullmatch(scopes[1]))):
        return {}
    group, target = match[2], condition[0]
    if (len({selection.column, group, target}) != 3
            or group not in selection.header or target not in selection.header):
        return {}
    # Repeated identical records also count in the original distribution.
    # The set of later conflicting rows would undercount them.
    reader = csv.reader(io.StringIO(raw.lstrip("\ufeff"), newline=""), strict=True)
    next(reader, None)
    try:
        original = [row for row in reader if row]
    except csv.Error:
        return {}
    if len(original) != rows or any(len(row) != len(selection.header) for row in original):
        return {}
    result = {}
    for field in (group, target):
        index = selection.header.index(field)
        counts = Counter(row[index] for row in original)
        if len(counts) > 8 or any(
            value and not re.fullmatch(r"[A-Za-z]{1,16}|[\u4e00-\u9fff]{1,5}|[01]", value)
            for value in counts
        ):
            return {}
        kept = Counter(row[index] for row in selection.first.values())
        result[field] = {"raw": dict(counts), "first": dict(kept)}
    return result


def first_record_counts(
    goal: str, scopes: tuple[str, ...], raw: str, rows: int | None,
) -> dict[str, tuple[int, int]]:
    """Independently recount a small, explicit, unweighted first-record breakdown."""
    if not scopes or not (condition := explicit_outcome_rule(goal)):
        return {}
    selection = FirstRecords.capture(goal, raw, rows, descriptive_csv=True)
    target, positive = condition
    if not selection or not selection.preserve_values or target not in selection.header:
        return {}
    groups: dict[str, str] = {}
    field = ""
    for scope in scopes[1:]:
        match = _GROUP.fullmatch(scope)
        if not match or (field and field != match[2]) or match[3] in groups:
            return {}
        field = match[2]
        groups[match[3]] = match[1]
    if field not in selection.header or len({selection.column, field, target}) != 3:
        return {}
    group_index = selection.header.index(field)
    result_index = selection.header.index(target)
    counts = {name: (0, 0) for name in (scopes[0], *groups.values())}
    for row in selection.first.values():
        value = row[result_index]
        if (row[group_index] not in groups or value != value.strip()
                or (value != positive and value.casefold() == positive.casefold())):
            return {}
        for name in (scopes[0], groups[row[group_index]]):
            n, k = counts[name]
            counts[name] = n + 1, k + int(value == positive)
    return counts


def _rate_fields(header: list[str], rule: tuple[str, str] | None) -> list[int]:
    if not rule or rule[0] in ("比率", "比例"):
        return [i for i, key in enumerate(header) if _RATE_COLUMN.search(key)]
    aliases = {
        "合格率": {"pass_rate", "qualified_rate"},
        "通过率": {"pass_rate"},
        "胜率": {"win_rate"},
        "准确率": {"accuracy", "accuracy_rate"},
    }
    return [
        i for i, name in enumerate(header)
        if name == rule[0] or name.lower().replace(" ", "_") in aliases.get(rule[0], set())
    ]


def _count(value: str) -> int | None:
    match = re.fullmatch(r"([0-9]{1,16})(?:\.0{1,16})?", value.strip())
    return int(match[1]) if match else None


def _summary_labels(
    goal: str, counts: Mapping[str, tuple[int, int]],
) -> dict[str, str]:
    """Resolve explicit field values as well as labels, without guessing translations."""
    direct = {name: name for name in counts}
    scopes = aggregate_scopes(goal)
    if not scopes or scopes[0] not in counts:
        return direct
    aliases = dict(direct)
    ambiguous: set[str] = set()

    def bind(key: str, name: str) -> None:
        if aliases.setdefault(key, name) != name:
            ambiguous.add(key)

    # Preserve case in field values. The codes 'a' and 'A' can be different groups.
    for scope in scopes[1:]:
        match = _GROUP.fullmatch(scope)
        if not match or match[1] not in counts:
            return direct
        bind(match[3], match[1])
    if scopes[0] in {"全体", "整体", "总体", "全部", "全样本"}:
        for token in ("Total", "Overall"):
            for spelling in (token, token.lower(), token.upper()):
                bind(spelling, scopes[0])
    return {key: name for key, name in aliases.items() if key not in ambiguous}


def summary_count_problem(
    table: str, counts: Mapping[str, tuple[int, int]], goal: str, *, complete: bool = False,
) -> str | None:
    """Compare only identifiable rows. The script must calculate the values itself."""
    if not counts or not (rule := specific_rate_precision(goal)):
        return None
    rows = csv.reader(io.StringIO(table.lstrip("\ufeff"), newline=""), strict=True)
    try:
        header = [col.strip() for col in next(rows, [])]
        if len(header) != len(set(header)) or not (indices := _count_fields(header, rule[0], goal)):
            return None
        labels = {"范围", "组别", "分组", "统计范围", "range", "scope", "group"}
        keys = [i for i, name in enumerate(header) if name.lower() in labels]
        if len(keys) != 1:
            return None
        hit, total = indices
        # Only enforce one row per scope for an identified four-column summary.
        strict = complete and len(header) == 4 and len(_rate_fields(header, rule)) == 1
        seen: set[str] = set()
        unknown = False
        aliases = _summary_labels(goal, counts)
        for row in rows:
            if not any(value.strip() for value in row):
                continue
            if len(row) != len(header):
                if strict:
                    return f"results.csv 第 {rows.line_num} 行列数与表头不符。"
                continue
            name = aliases.get("".join(row[keys[0]].split()))
            if name is None:
                unknown = True  # A translated label cannot prove a missing scope.
                continue
            if strict and name in seen:
                return f"results.csv 重复统计了「{name}」，每个范围只写一行。"
            seen.add(name)
            numbers = _count(row[total]), _count(row[hit])
            if None in numbers:
                if strict:
                    return f"results.csv 的「{name}」缺少有效的非负整数计数。"
                continue
            if numbers != counts[name]:
                return (
                    f"results.csv 的「{name}」计数与上传原表按键保留首条后的独立统计不符。"
                    "请按原字符串去重，并逐行核对分组和分子判定，未命中也计入分母。"
                    "读取带 BOM 的 UTF-8 表可用 utf-8-sig。不要硬编码计数。"
                )
        if strict and not unknown:
            missing = [name for name, (n, _) in counts.items() if n and name not in seen]
            if missing:
                return f"results.csv 缺少有样本的统计范围「{'、'.join(missing)}」，请补齐。"
    except csv.Error:
        return None
    return None


def _ratio_problem(
    row: list[str], counts: tuple[int, int], value: str, places: int,
) -> str | None:
    hit, total = counts
    if max(counts) >= len(row):
        return None
    numerator, denominator = _count(row[hit]), _count(row[total])
    if numerator is None or denominator is None:
        return None
    if numerator > denominator:
        return "分子计数大于分母，请核对范围与去重顺序"
    if not denominator:
        return None  # No convention for empty populations is implied.
    if not re.fullmatch(r"[+-]?[0-9]{1,16}\.[0-9]+", value):
        return None
    # Compare integers so exact halfway values can round either way.
    scaled = int(value.replace(".", ""))
    error = abs(scaled * denominator - numerator * 10**places)
    if 2 * error > denominator:
        return f"比例与本行计数 {numerator}/{denominator} 不符，请按同一范围复算并核对原表"
    return None


def format_summary_rate(source: str, goal: str) -> str:
    """Pad an exactly representable rate at the CSV writer only, never in metrics."""
    rule, places = specific_rate_precision(goal), rate_decimal_places(goal)
    if not rule or not places or "writerow" not in source:
        return source
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return source
    builtins = {"float", "int", "type", "round", "open"}
    for node in ast.walk(tree):
        if ((isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id in builtins)
                or (isinstance(node, ast.alias) and (node.asname or node.name) in builtins | {"*"})
                or getattr(node, "name", None) in builtins):
            return source
    for block in tree.body:
        match block:
            case ast.With(items=[ast.withitem(
                context_expr=call, optional_vars=ast.Name(id=stream),
            )], body=[
                ast.Assign(targets=[ast.Name(id=writer)], value=ast.Call(
                    func=ast.Attribute(value=ast.Name(id="csv"), attr="writer"),
                    args=[ast.Name(id=target)], keywords=[])),
                ast.Expr(value=ast.Call(func=ast.Attribute(
                    value=ast.Name(id=header_writer), attr="writerow"),
                    args=[ast.List(elts=header)])),
                *exports,
            ]) if (stream == target and writer == header_writer and exports
                   and (output := csv_write_target(tree, call)) and output.value == "results.csv"):
                pass
            case _:
                continue
        labels = [v.value for v in header
                  if isinstance(v, ast.Constant) and isinstance(v.value, str)]
        if len(labels) != len(header) or labels.count(rule[0]) != 1:
            return source
        if len(exports) == 1 and isinstance(exports[0], ast.For):
            exports = exports[0].body[-1:]
        # Work backwards in byte offsets. Discard all changes if even one row
        # does not use the declared schema or has a computed rate expression.
        lines = source.encode("utf-8").split(b"\n")
        for statement in reversed(exports):
            match statement:
                case ast.Expr(value=ast.Call(func=ast.Attribute(
                    value=ast.Name(id=row_writer), attr="writerow"),
                    args=[ast.List(elts=row)], keywords=[])) if row_writer == writer:
                    pass
                case _:
                    return source
            if len(row) != len(header) or any(isinstance(cell, ast.Starred) for cell in row):
                return source
            value = row[labels.index(rule[0])]
            if value.end_lineno != value.lineno or value.end_col_offset is None:
                return source
            if isinstance(value, ast.Name) and value.id.isascii():
                name = value.id
            elif isinstance(value, ast.Subscript):
                base: ast.expr = value
                while isinstance(base, ast.Subscript) and isinstance(base.slice, ast.Constant):
                    base = base.value
                if not isinstance(base, ast.Name):
                    return source
                name = "_rate"
            else:
                return source
            expression = (
                f'f"{{{name}:.{places}f}}" if type({name}) in (float, int) '
                f'and round({name}, {places}) == {name} else {name}'
            )
            line = lines[value.lineno - 1]
            start, end = value.col_offset, value.end_col_offset
            if isinstance(value, ast.Subscript):
                # Evaluate the original lookup exactly once, including on fallback.
                expression = f"(lambda {name}: {expression})({line[start:end].decode()})"
            lines[value.lineno - 1] = line[:start] + expression.encode() + line[end:]
        return b"\n".join(lines).decode("utf-8")
    return source


def rate_format_problem(table: str, places: int, *, goal: str = "") -> str | None:
    """Check CSV text before numeric conversion loses trailing zeroes."""
    rows = csv.reader(io.StringIO(table.lstrip("\ufeff"), newline=""), strict=True)
    try:
        header = [name.strip() for name in next(rows, [])]
        rule = specific_rate_precision(goal)
        fields = _rate_fields(header, rule)
        counts = _count_fields(header, rule[0], goal) if rule and len(fields) == 1 else None
        fractional = bool(rule and re.search(
            re.escape(rule[0]) + r"以\s*0\s*(?:至|到|~)\s*1\s*的小数表示", goal
        ))
        has_rows = False
        for row in rows:
            if not any(value.strip() for value in row):
                continue
            has_rows = True
            for i in fields:
                if i >= len(row):
                    return f"results.csv 第 {rows.line_num} 行缺少 {header[i][:80]} 列，请检查输出列数。"
                value = row[i].strip()
                if (fractional and counts and counts[1] < len(row)
                        and _count(row[counts[1]]) and (
                            len(value) > 64 or not re.fullmatch(
                                r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)[%％]?", value
                            )
                        )):
                    return f"results.csv 第 {rows.line_num} 行分母大于零，{header[i]}须为有限小数。"
                if (fractional and len(value) <= 64
                        and re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)[%％]?", value)
                        and (value.endswith(("%", "％")) or not 0 <= Decimal(value) <= 1)):
                    return (
                        f"results.csv 第 {rows.line_num} 行{header[i][:80]} 须用 0 到 1 的小数，"
                        "不能填写百分数或超出范围。"
                    )
                if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", value):
                    continue
                if not re.fullmatch(rf"[+-]?\d+\.\d{{{places}}}", value):
                    return (f"results.csv 第 {rows.line_num} 行的 {header[i][:80]} 列需保留 {places} 位小数。"
                            f'写 CSV 时用 format(rate, ".{places}f") 保留末尾的零。'
                            "保持原始计算和指标数值类型不变，重新运行完整脚本。")
                if (counts and rule and fractional
                        and (issue := _ratio_problem(row, counts, value, places))):
                    return f"results.csv 第 {rows.line_num} 行{rule[0]}校验失败，{issue}。"
        if not has_rows:
            return "results.csv 缺少数据行，请写出表头和实际统计结果。"
    except csv.Error:
        return "results.csv 无法按 CSV 解析，请检查分隔符和字段长度。"
    return None


def inconsistent_sample_size(metrics: Mapping[str, Any]) -> str | None:
    """Check explicit same-unit sample counts. Subgroups need not form a partition."""
    count_key = re.compile(r"(.+?)_?(sample_size|sample_count|样本量|样本数)$", re.I)
    groups: dict[str, dict[str, int]] = {}
    for name, value in metrics.items():
        entries = ((f"{name}_{k}", v) for k, v in value.items()) if isinstance(value, Mapping) else [(name, value)]
        for key, amount in entries:
            if not isinstance(key, str) or type(amount) not in (int, float):
                continue
            match = count_key.fullmatch(key.replace(" ", "_"))
            if not match or (isinstance(amount, float) and not amount.is_integer()):
                continue
            group, unit = match.groups()
            groups.setdefault(unit.lower(), {})[group.lower()] = int(amount)
    for counts in groups.values():
        for label in ("all", "total", "overall", "总体", "全体", "合计"):
            if label not in counts:
                continue
            largest = max(counts, key=counts.__getitem__)
            if counts[largest] > counts[label]:
                return (
                    f"总体样本量 {label}={counts[label]} 小于分组 {largest}={counts[largest]}。"
                    "逐行核对有效样本，同一有效记录同时计入总体和所属分组，"
                    "未命中记录也应计入分母。请重新计算并同步结果表与指标。"
                )
    return None


def _row_test(target: ast.expr, expr: ast.expr, *, negate: bool = False) -> str | None:
    if not (
        isinstance(target, ast.Name)
        and isinstance(expr, ast.Compare)
        and len(expr.ops) == 1
        and isinstance(expr.comparators[0], ast.Constant)
    ):
        return None
    left = expr.left
    cast = ""
    if (
        isinstance(left, ast.Call)
        and isinstance(left.func, ast.Name)
        and left.func.id in ("int", "float")
        and len(left.args) == 1
        and not left.keywords
    ):
        cast, left = left.func.id, left.args[0]
    if not (
        isinstance(left, ast.Subscript)
        and isinstance(left.value, ast.Name)
        and left.value.id == target.id
        and isinstance(left.slice, ast.Constant)
    ):
        return None
    op = type(expr.ops[0]).__name__
    if negate:
        opposite = {
            "Gt": "LtE",
            "Lt": "GtE",
            "GtE": "Lt",
            "LtE": "Gt",
            "Eq": "NotEq",
            "NotEq": "Eq",
        }
        if op not in opposite:
            return None
        op = opposite[op]
    return f"{cast}:{ast.dump(left.slice)}:{op}:{ast.dump(expr.comparators[0])}"


def _row_removal(stmt: ast.For) -> tuple[str, str] | None:
    """Match just 'for row in rows[:]: if ...: rows.remove(row)'."""
    match stmt:
        case ast.For(
            target=ast.Name(id=item),
            iter=ast.Subscript(
                value=ast.Name(id=table), slice=ast.Slice(lower=None, upper=None, step=None)
            ),
            body=[
                ast.If(
                    test=test,
                    orelse=[],
                    body=[
                        ast.Expr(
                            value=ast.Call(
                                func=ast.Attribute(value=ast.Name(id=dest), attr="remove"),
                                args=[ast.Name(id=removed)],
                                keywords=[],
                            )
                        )
                    ],
                )
            ],
            orelse=[],
        ):
            if (
                dest == table
                and removed == item
                and (key := _row_test(stmt.target, test, negate=True))
            ):
                return table, key
    return None


def _filtered_csv_rate(tree: ast.Module) -> tuple[int, str] | None:
    """Catch a writer and a scorer linked by the same intermediate CSV argument."""
    writers: dict[str, tuple[str, int]] = {}
    readers: dict[str, str] = {}
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or not fn.args.args:
            continue
        nodes = list(ast.walk(fn))
        opens = {n.args[0].id for n in nodes if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name) and n.func.id == "open"
                 and n.args and isinstance(n.args[0], ast.Name)}
        writes = [n for n in nodes if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                  and n.func.attr in ("writerow", "writerows")]
        divisions = {(n.left.id, n.right.id) for n in nodes if isinstance(n, ast.BinOp)
                     and isinstance(n.op, ast.Div) and isinstance(n.left, ast.Name)
                     and isinstance(n.right, ast.Name)}
        for branch in nodes:
            if not isinstance(branch, ast.If) or branch.orelse or len(branch.body) != 1:
                continue
            if not any(isinstance(n, ast.Compare) and isinstance(n.ops[0], (ast.Lt, ast.LtE, ast.Gt, ast.GtE))
                       for n in ast.walk(branch.test)):
                continue
            key = ast.dump(branch.test)
            match branch.body[0]:
                case ast.Expr(value=ast.Call(func=ast.Attribute(attr="writerow"))):
                    if len(writes) == 1 and len(fn.args.args) == 2 and fn.args.args[1].arg in opens:
                        writers[fn.name] = key, branch.lineno
                case ast.AugAssign(target=ast.Name(id=hit), op=ast.Add(), value=ast.Constant(value=1)):
                    if len(fn.args.args) != 1 or fn.args.args[0].arg not in opens:
                        continue
                    for loop in nodes:
                        if not isinstance(loop, ast.For) or branch not in loop.body:
                            continue
                        for stmt in loop.body:
                            match stmt:
                                case ast.AugAssign(target=ast.Name(id=total), op=ast.Add(), value=ast.Constant(value=1)):
                                    if (hit, total) in divisions:
                                        readers[fn.name] = key

    if not writers or not readers:
        return None
    for block in [tree.body, *(n.body for n in tree.body if isinstance(n, ast.If))]:
        written: dict[str, tuple[str, int]] = {}
        for stmt in block:
            for n in ast.walk(stmt):
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                    written.pop(n.id, None)
            if not isinstance(stmt, (ast.Expr, ast.Assign)) or not isinstance(stmt.value, ast.Call):
                continue
            call = stmt.value
            if not isinstance(call.func, ast.Name) or not call.args:
                continue
            name = call.func.id
            if name in writers and len(call.args) == 2 and isinstance(call.args[1], ast.Name):
                written[call.args[1].id] = writers[name]
            if name in readers and isinstance(call.args[0], ast.Name):
                source = written.get(call.args[0].id)
                if source and source[0] == readers[name]:
                    return source[1], (
                        "清洗写表和重新读表统计分子用了相同阈值。"
                        "请写入全部符合纳入标准的记录，仅在计算分子时使用命中阈值。"
                    )
    return None


def _counter(expr: ast.expr) -> tuple[str, str] | None:
    if (isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Name)
            and isinstance(expr.slice, (ast.Constant, ast.Name, ast.Subscript))):
        return expr.value.id, ast.dump(expr.slice)
    return None


def _cutoff(expr: ast.expr, *, complement: bool = False) -> tuple[str, type, str] | None:
    if not (isinstance(expr, ast.Compare) and len(expr.ops) == 1
            and isinstance(expr.comparators[0], ast.Constant)):
        return None
    match expr.left:
        case ast.Name() | ast.Call(func=ast.Name(id="float" | "int"), args=[ast.Name()], keywords=[]):
            pass
        case _:
            return None
    opposite = {ast.Gt: ast.LtE, ast.GtE: ast.Lt, ast.Lt: ast.GtE, ast.LtE: ast.Gt}
    op = type(expr.ops[0])
    if op not in opposite:
        return None
    return ast.dump(expr.left), opposite[op] if complement else op, ast.dump(expr.comparators[0])


def _streaming_rate(tree: ast.Module) -> tuple[int, str] | None:
    """Match consecutive skip, count, and hit updates followed by division within a group."""
    for block in (n.body for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.FunctionDef, ast.With))):
        for prev, result in zip(block, block[1:]):
            loop = prev.body[-1] if isinstance(prev, ast.With) else prev
            if not isinstance(loop, ast.For) or not isinstance(result, ast.Assign):
                continue
            ratios = {}
            for expr in ast.walk(result.value):
                if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
                    top, bottom = _counter(expr.left), _counter(expr.right)
                    if top and bottom and top[0] != bottom[0] and top[1] == bottom[1]:
                        ratios[top, bottom] = expr.lineno
            if not ratios:
                continue

            skipped = {}
            totals: set[tuple[str, str] | None] = set()
            for stmt in loop.body:
                match stmt:
                    case ast.If(test=cond, body=[ast.Continue()], orelse=[]):
                        tests = cond.values if isinstance(cond, ast.BoolOp) and isinstance(cond.op, ast.Or) else [cond]
                        skipped = {key: stmt.lineno for t in tests if (key := _cutoff(t, complement=True))}
                        totals.clear()
                        continue
                    case ast.Expr(value=ast.Call(func=ast.Attribute(attr="append"), args=[ast.Name()], keywords=[])):
                        continue
                    case ast.AugAssign(target=dst, op=ast.Add(), value=ast.Constant(value=1)):
                        totals.add(_counter(dst))
                        continue
                    case ast.AugAssign(target=dst, op=ast.Add(), value=ast.Call(
                        func=ast.Name(id="int"), args=[condition], keywords=[]
                    )):
                        hits = {_counter(dst)}
                    case ast.If(test=condition, body=body, orelse=[]):
                        hits = {_counter(item.target) for item in body if isinstance(item, ast.AugAssign)
                                and isinstance(item.op, ast.Add) and isinstance(item.value, ast.Constant)
                                and item.value.value == 1}
                        if len(hits) != len(body):
                            hits.clear()
                    case _:
                        skipped.clear()
                        totals.clear()
                        continue
                cutoff = _cutoff(condition)
                line = skipped.get(cutoff) if cutoff else None
                for (top, bottom), division in ratios.items():
                    if line and top in hits and bottom in totals:
                        return line, (
                            f"第 {line} 行的 continue 在累计分母前排除了所有未命中记录，"
                            f"第 {division} 行又按同一阈值计算比例。保留质量筛选，只在分子判断是否命中。"
                        )
    return None


def filtered_rate_denominator(tree: ast.Module) -> tuple[int, str] | None:
    """Detect an explicit success filter reused in the numerator over that same population.

    Track only straight-line assignments. A high rate by itself is never evidence.
    """
    # A population is identified by the current filter assignment and exact group slice.
    filtered: dict[str, tuple[set[str], int]] = {}
    counts: dict[str, tuple[int, str, bool]] = {}

    def predicate(expr: ast.expr) -> tuple[ast.expr, str] | None:
        if (
            isinstance(expr, ast.Compare)
            and len(expr.ops) == 1
            and isinstance(expr.comparators[0], ast.Constant)
            and isinstance(expr.left, ast.Subscript)
            and isinstance(expr.left.slice, ast.Constant)
        ):
            key = ast.dump(expr.left.slice) + ast.dump(expr.ops[0]) + ast.dump(expr.comparators[0])
            return expr.left.value, key
        return None

    def count(expr: ast.expr) -> tuple[int, str, bool] | None:
        if isinstance(expr, ast.Name):
            return counts.get(expr.id)
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "sum"
            and len(expr.args) == 1
            and not expr.keywords
            and isinstance(expr.args[0], ast.GeneratorExp)
        ):
            gen = expr.args[0]
            if len(gen.generators) != 1:
                return None
            loop = gen.generators[0]
            if not isinstance(loop.iter, ast.Name) or loop.iter.id not in filtered:
                return None
            if not loop.ifs:
                condition = gen.elt
            elif len(loop.ifs) == 1 and isinstance(gen.elt, ast.Constant) and gen.elt.value == 1:
                condition = loop.ifs[0]
            else:
                return None
            keys, line = filtered[loop.iter.id]
            # Match a within-group denominator only to the exact same group.
            # A threshold shared with the earlier filter contributes no new hits.
            tests = condition.values if (
                isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.And)
            ) else [condition]
            predicates = [_row_test(loop.target, test) for test in tests]
            if None in predicates:
                return None
            group = sorted(key for key in predicates if key and key not in keys)
            population = ast.dump(loop.iter) + (repr(group) if group else "")
            return line, population, len(group) < len(predicates)
        test = None
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "len"
            and len(expr.args) == 1
            and not expr.keywords
        ):
            frame = expr.args[0]
        elif (
            isinstance(expr, ast.Subscript)
            and isinstance(expr.value, ast.Attribute)
            and expr.value.attr == "shape"
            and isinstance(expr.slice, ast.Constant)
            and expr.slice.value == 0
        ):
            frame = expr.value.value
        elif (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "sum"
            and not expr.args
            and not expr.keywords
        ):
            test = predicate(expr.func.value)
            if not test:
                return None
            frame = test[0]
        else:
            return None

        base = frame.value if isinstance(frame, ast.Subscript) else frame
        if not isinstance(base, ast.Name) or base.id not in filtered:
            return None
        keys, line = filtered[base.id]
        if test:
            return (line, ast.dump(frame), True) if test[1] in keys else None
        if (isinstance(frame, ast.Subscript) and (mask := predicate(frame.slice))
                and ast.dump(mask[0]) == ast.dump(base) and mask[1] in keys):
            return line, ast.dump(base), True
        return line, ast.dump(frame), False

    for stmt in tree.body:
        if isinstance(stmt, ast.For) and (removal := _row_removal(stmt)):
            filtered.clear()
            filtered[removal[0]] = ({removal[1]}, stmt.lineno)
            continue
        if (
            not isinstance(stmt, ast.Assign)
            or len(stmt.targets) != 1
            or not isinstance(stmt.targets[0], ast.Name)
        ):
            if not isinstance(stmt, (ast.Import, ast.ImportFrom)):
                filtered.clear()
                # A saved scalar survives e.g. a results.csv writer between counting
                # and division. Discard counts touched by assignment or deletion.
                for node in ast.walk(stmt):
                    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                        counts.pop(node.id, None)
            continue
        name, value = stmt.targets[0].id, stmt.value
        if isinstance(value, ast.IfExp) and isinstance(value.orelse, ast.Constant):
            value = value.body
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "round"
            and value.args
        ):
            value = value.args[0]
        if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Div):
            top, bottom = count(value.left), count(value.right)
            if (
                top
                and bottom
                and top[2]
                and not bottom[2]
                and top[:2] == bottom[:2]
                and (any(word in name.lower() for word in ("rate", "ratio", "比例", "率"))
                     or name.lower().startswith("p_"))
            ):
                return (
                    top[0],
                    f"第 {stmt.lineno} 行的 {name} 在分子和分母重复使用相同筛选。"
                    f"删除第 {top[0]} 行对整表的命中筛选，保留未命中样本，仅在分子判断是否命中。"
                    "只把分母改写成 len(已过滤的表) 仍会出错。",
                )
        measured = count(value)
        filtered.pop(name, None)
        counts.pop(name, None)
        if measured:
            counts[name] = measured
        if (
            isinstance(value, ast.Subscript)
            and isinstance(value.value, ast.Name)
            and value.value.id == name
        ):
            test = predicate(value.slice)
            if test and isinstance(test[0], ast.Name) and test[0].id == name:
                filtered[name] = ({test[1]}, stmt.lineno)
        elif isinstance(value, ast.ListComp) and len(value.generators) == 1:
            loop = value.generators[0]
            if (
                isinstance(loop.target, ast.Name)
                and isinstance(value.elt, ast.Name)
                and loop.target.id == value.elt.id
            ):
                tests = [
                    item
                    for expr in loop.ifs
                    for item in (
                        expr.values
                        if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.And)
                        else [expr]
                    )
                ]
                keys = {key for expr in tests if (key := _row_test(loop.target, expr))}
                if keys:
                    filtered[name] = (keys, stmt.lineno)
    return _filtered_csv_rate(tree) or _streaming_rate(tree)
