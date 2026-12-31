"""Pure reference calculations for explicitly specified, bounded tabular tasks.

These functions also travel in the standalone validation script. They never import,
read or evaluate the experiment program. Configuration contains input roles and
requested conventions, not expected observations or computed answers.
"""
from __future__ import annotations

import csv
import io
import math
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable
from datetime import date
from fractions import Fraction
from itertools import combinations, pairwise
from typing import Any

Reference = tuple[dict[str, Any], list[dict[str, Any]], str]


RESULT_CHAR_LIMIT = 2_000_000


def read_records(text: str, *, limit: int = 400_000) -> list[dict[str, str]]:
    if not text or len(text) > limit or "\x00" in text:
        raise ValueError("表格缺失或超出复算范围")
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
    columns = next(reader, [])
    if not 1 <= len(columns) <= 32 or len(set(columns)) != len(columns) or not all(columns):
        raise ValueError("无法唯一识别表头")
    records: list[dict[str, str]] = []
    # A cumulative time can contain 119 integer places, plus the decimal
    # separator and up to 12 fractional places in the generated CSV.
    width = 144 if limit > 400_000 else 128
    for row in reader:
        if not row:
            continue
        if len(records) >= 25_000 or any(len(v) > width for v in row):
            raise ValueError("记录超出复算范围")
        records.append(dict(zip(columns, row, strict=True)))
    if not records:
        raise ValueError("没有数据行")
    return records


def number(token: str) -> Fraction:
    if not re.fullmatch(r"-?\d{1,15}(?:\.\d{1,32})?(?:[eE][+-]?\d{1,2})?", token, re.ASCII):
        raise ValueError("需要明确的十进制值")
    return Fraction(token)


def fifo(rows: list[dict[str, str]], spec: dict[str, Any]) -> Reference:
    key, arrival, service = spec["fields"]
    if not all(re.fullmatch(r"0|[1-9]\d{0,14}", row[key], re.ASCII) for row in rows):
        raise ValueError("同刻标识没有明确的数字顺序")
    events = sorted((number(r[arrival]), int(r[key]), number(r[service])) for r in rows)
    if len({i for _, i, _ in events}) != len(rows) or any(
        t < 0 or d < 0 for t, _, d in events
    ):
        raise ValueError("事件序号不唯一或包含负时间")
    out: list[dict[str, Any]] = [{key: str(i)} for _, i, _ in events]
    metrics = {}
    for servers, name in zip(spec["servers"], spec["metrics"], strict=True):
        free = [Fraction(0)] * servers
        total = Fraction(0)
        for row, (t, _, duration) in zip(out, events, strict=True):
            index = min(range(servers), key=free.__getitem__)
            start = max(t, free[index])
            free[index] = start + duration
            row[name] = start - t
            # Equal waiting times can hide a violation of the tie-breaking rule.
            row[f"server_{servers}"] = index + 1
            total += start - t
        metrics[name] = total / len(events)
    return metrics, out, key


def weighted_ranks(rows: list[dict[str, str]], spec: dict[str, Any]) -> Reference:
    key, x, y = spec["fields"]
    scores = {r[key]: (number(r[x]), number(r[y])) for r in rows}
    k = spec["top"]
    if len(scores) != len(rows) or len(rows) < k or not all(key.strip() for key in scores):
        raise ValueError("评价对象重复、缺失或不足")
    numeric = spec.get("integer_id", False)
    if numeric and any(not re.fullmatch(r"0|[1-9][0-9]{0,30}", label) for label in scores):
        raise ValueError("题面要求整数编号，无法确定排序")
    columns = list(zip(*scores.values(), strict=True))
    ranges = [(min(c), max(c) - min(c)) for c in columns]
    if any(not width for _, width in ranges):
        raise ValueError("常量列没有约定归一化规则")
    normalized = {
        label: [(v - lo) / width for v, (lo, width) in zip(pair, ranges, strict=True)]
        for label, pair in scores.items()
    }
    weights = list(map(number, spec["weights"]))
    table: dict[str, dict[str, Any]] = {i: {key: i} for i in normalized}
    top = []
    for name in ("main", "sensitivity"):
        values = {i: a * weights[0] + b * weights[1] for i, (a, b) in normalized.items()}
        ordered = sorted(values, key=lambda i: (-values[i], int(i) if numeric else i))
        top.append(set(ordered[:k]))
        for rank, label in enumerate(ordered, 1):
            table[label]["rank_" + name] = rank
            table[label]["score_" + name] = values[label]
        weights.reverse()
    score, overlap = spec["metrics"]
    metrics = {score: max(row["score_main"] for row in table.values()),
               overlap: len(top[0] & top[1])}
    return metrics, list(table.values()), key


def calendar_day(text: str) -> date:
    """Accept exactly the two registered forms on every Python version."""
    if re.fullmatch(r"[0-9]{8}", text):
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    elif not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        raise ValueError("输入不是逐日日期")
    return date.fromisoformat(text)


def rolling(rows: list[dict[str, str]], spec: dict[str, Any]) -> Reference:
    day, response = spec["fields"]
    # Sort by calendar day but preserve the actual observation key. Both
    # 20240229 and 2024-02-29 are valid unambiguous ISO dates.
    data = sorted((calendar_day(r[day]), number(r[response]), r[day]) for r in rows)
    size, window = spec["size"], spec["window"]
    if len(rows) < size + window or any(
        (b[0] - a[0]).days != 1 for a, b in pairwise(data)
    ):
        raise ValueError("日期不连续或可用历史不足")
    out = []
    totals = [Fraction(0), Fraction(0)]
    for i in range(len(data) - size, len(data)):
        _, actual, ident = data[i]
        history = [v for _, v, _ in data[i - window:i]]
        yesterday, average = history[-1], sum(history, Fraction(0)) / window
        totals[0] += abs(yesterday - actual)
        totals[1] += abs(average - actual)
        out.append({day: ident, "actual": actual, "predicted_last": yesterday,
                    "predicted_mean": average})
    return dict(zip(spec["metrics"], [s / size for s in totals], strict=True)), out, day


def majority(rows: list[dict[str, str]], spec: dict[str, Any]) -> Reference:
    group, feature, target = spec["fields"]
    ids = sorted({r[group] for r in rows})
    if not all(key.strip() for key in ids) or len(ids) <= spec["groups"]:
        raise ValueError("分组不完整")
    selected = set(ids[-spec["groups"]:])
    train = [r for r in rows if r[group] not in selected]
    test = [r for r in rows if r[group] in selected]
    labels = sorted({r[target] for r in rows})
    if (labels != ["1", "2"] or any(not r[feature].strip() for r in rows)
            or (spec.get("binary_feature") and any(r[feature] not in ("1", "2") for r in rows))):
        raise ValueError("类别与题意不符")
    overall = Counter(r[target] for r in train)
    votes = Counter((r[feature], r[target]) for r in train)
    predictions = {r[feature]: "1" if votes[r[feature], "1"] >= votes[r[feature], "2"] else "2"
                   for r in train}
    baseline = "1" if overall["1"] >= overall["2"] else "2"
    matrix = Counter((r[target], predictions[r[feature]]) for r in test)
    a, b, n = spec["metrics"]
    metrics = {a: Fraction(sum(r[target] == baseline for r in test), len(test)),
               b: Fraction(sum(matrix[v, v] for v in labels), len(test)), n: len(test)}
    result = [{"actual": i, "pred_1": matrix[i, "1"], "pred_2": matrix[i, "2"]}
              for i in labels]
    return metrics, result, "actual"


def rolling_interval(
    first: date, last: date, size: int, start: date, stop: date, cutoff: date,
) -> str:
    return (
        f"测试期从 {first} 到 {last}，共 {size} 天。"
        f"首个预测窗口从 {start} 到 {stop}，"
        f"末次预测只使用截至 {cutoff} 的实测历史。"
    )


def measured_scope(
    rows: list[dict[str, str]], spec: dict[str, Any], reference: Reference,
) -> str:
    """Summarize exact checks of the raw records for a targeted review.

    These are descriptive measurements, not extra pass/fail criteria. Do not
    interpolate arbitrary source text or infer population-level properties.
    """
    _, table, _ = reference
    fields = spec["fields"]
    if "groups" in spec:
        group, feature, target = fields
        groups = sorted({r[group] for r in rows})
        test_groups = set(groups[-spec["groups"]:])
        train = [r for r in rows if r[group] not in test_groups]
        test = [r for r in rows if r[group] in test_groups]
        total = Counter(r[target] for r in train)
        votes = Counter((r[feature], r[target]) for r in train)
        unseen = {r[feature] for r in test} - {r[feature] for r in train}
        parts = [
            f"原表共 {len(groups)} 组、{len(rows)} 行，训练集 {len(groups) - len(test_groups)} 组、"
            f"{len(train)} 行，测试集 {len(test_groups)} 组、{len(test)} 行，两集无共同组。",
            f"测试集中未在训练集出现的 {feature} 取值有 {len(unseen)} 个。",
            f"训练集全局 {target} 为 1 和 2 的票数依次为 {total['1']} 和 {total['2']}。",
        ]
        if spec.get("binary_feature"):
            for value in ("1", "2"):
                parts.append(
                    f"训练集中 {feature}={value} 时，两类票数依次为 "
                    f"{votes[value, '1']} 和 {votes[value, '2']}。"
                )
        return "".join(parts)
    if "window" in spec:
        days = sorted(calendar_day(r[fields[0]]) for r in rows)
        start = len(rows) - spec["size"]
        return rolling_interval(
            days[start], days[-1], spec["size"], days[start - spec["window"]],
            days[start - 1], days[-2],
        )
    if "servers" in spec:
        return "".join(
            f"{servers} 个服务台时，等待时间为零的记录有 "
            f"{sum(r[name] == 0 for r in table)} 条，平均值的分母为 {len(table)}。"
            for servers, name in zip(spec["servers"], spec["metrics"], strict=True)
        )
    if "weights" in spec:
        limits = []
        for column in fields[1:]:
            values = [number(r[column]) for r in rows]
            limits.append(f"{column} 列最小值和最大值分别为 {min(values)} 和 {max(values)}。")
        return "".join(limits)
    if "budget" in spec:
        miles = sorted(number(r[fields[3]]) for r in rows)
        budget = number(spec["budget"])
        # Count each feasible pair once, independently of the objective ordering.
        feasible = sum(bisect_right(miles, budget - m, 0, i) for i, m in enumerate(miles))
        return (
            f"{len(rows)} 条记录有 {math.comb(len(rows), 2)} 个不同编号的无序对，"
            f"其中里程不超过 {spec['budget']} 英里的有 {feasible} 对。"
        )
    return ""


def observe_populated(
    rows: list[dict[str, str]], spec: dict[str, Any], _kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    """Check every cell of the supplied table, without inferring a missing-value code."""
    columns = spec["fields"]
    expected = set(columns)
    if (not rows or not expected or len(expected) != len(columns)
            or any(row.keys() != expected for row in rows)):
        raise ValueError("原表列与登记的输入字段不符")
    blank = [sum(not row[key].strip() for row in rows) for key in columns]
    counts = "、".join(f"{key} {n} 个" for key, n in zip(columns, blank, strict=True))
    return (
        sum(blank), "原表中空白单元格数",
        f"逐格核对原表 {len(rows)} 行，空串和纯空白均计入。各列空白数为{counts}。"
        "未判断特殊缺失编码、漏采或离群值。",
    )


def observe_daily(
    rows: list[dict[str, str]], spec: dict[str, Any], _kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    days = sorted(calendar_day(r[spec["fields"][0]]) for r in rows)
    count = sum((b - a).days != 1 for a, b in pairwise(days))
    name = "日期间隔不等于一天的相邻对数"
    detail = (f"已按日期排序，核查 {len(days)} 行中相邻日期的间隔，含重复日期。"
              "仅判断原表首末日期间的连续性，不推断观测期外有无漏采。")
    return count, name, detail


def observe_history(
    rows: list[dict[str, str]], spec: dict[str, Any], _kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    days = sorted(calendar_day(r[spec["fields"][0]]) for r in rows)
    start = len(days) - spec["size"]
    if start < 0:
        raise ValueError("测试期不足")
    first = days[start]
    before = {d for d in days[:start] if 1 <= (first - d).days <= spec["window"]}
    count = spec["window"] - len(before)
    name = "首个测试日之前所需窗口的缺少日期数"
    detail = (f"首个测试日为 {first}，在它之前的 {spec['window']} 天中，"
              f"有 {len(before)} 个不同日期实际出现。只核对预测时已有的历史。")
    return count, name, detail


def observe_available_history(
    rows: list[dict[str, str]], spec: dict[str, Any], _kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    """Count usable dates before the first target independently of adjacency."""
    key, response = spec["fields"]
    ordered = sorted((calendar_day(r[key]), r[response]) for r in rows)
    size, required = spec["size"], spec["window"]
    if not 0 < size <= len(ordered) or required < 1:
        raise ValueError("缺少测试日期或窗口定义")
    first = ordered[-size][0]
    valid: set[date] = set()
    seen: set[date] = set()
    for day, token in ordered:
        if day >= first:
            break
        if day in seen:
            valid.discard(day)
            continue
        seen.add(day)
        try:
            number(token)
        except ValueError:
            continue
        valid.add(day)
    return (
        max(required - len(valid), 0), "测试期前有效观测天数与所需下限相比的缺口",
        f"首个测试日 {first} 之前共 {len(seen)} 个日期，"
        f"其中 {len(valid)} 天有唯一且可解析的 {response}，要求至少 {required} 天。"
        "仅统计可用天数，不判断临近窗口是否连续。",
    )


def observe_daily_values(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    day, response = spec["fields"]
    ordered = sorted((calendar_day(r[day]), r[response]) for r in rows)
    start = len(ordered) - spec["size"]
    if start < 0 or not spec["size"] or not spec["window"]:
        raise ValueError("缺少测试日期或窗口定义")
    # A contiguous test slice alone does not prove that its first
    # prediction had access to the preceding observation.
    required = {"daily_values": 0, "test_values": 0, "test_lags": 1,
                "training_window": spec["window"], "prediction_history": spec["window"]}[kind]
    gap = max(0, required - start)
    if kind == "daily_values":
        subset = ordered
        label = "原表"
    elif kind == "test_values":
        subset = ordered[start:]
        label = f"测试期最后 {spec['size']} 天"
    elif kind == "test_lags":
        subset = ordered[max(0, start - 1):]
        label = f"测试期 {spec['size']} 天及首日前一天"
    elif kind == "prediction_history":
        # Consecutive overlapping windows cover [first - window, last).
        # Check the interval to the final target date, never its response.
        subset = ordered[max(0, start - required):-1]
        label = f"全部 {spec['size']} 个测试日各自前 {required} 天的历史并集"
    else:
        subset = ordered[max(0, start - required):start]
        label = f"首个测试日前 {required} 天的训练窗口"
    intervals = sum((b[0] - a[0]).days != 1 for a, b in pairwise(subset))
    # A row slice can silently drop one of two observations on the
    # earliest required day. That day must still have a unique value.
    if kind != "daily_values" and start > required and subset:
        intervals += int(ordered[start - required - 1][0] == subset[0][0])
    if kind in ("training_window", "prediction_history") and subset:
        boundary = start if kind == "training_window" else -1
        intervals += int((ordered[boundary][0] - subset[-1][0]).days != 1)
    invalid = 0
    for _, token in subset:
        try:
            number(token)
        except ValueError:
            invalid += 1
    count = gap + intervals + invalid
    name = f"{label}的记录缺口、异常日期间隔与无效数值合计"
    detail = (f"按 {day} 排序，检查{label}共 {len(subset)} 行。"
              f"历史行数不足 {gap} 行，日期间隔不为一天 {intervals} 处，"
              f"{response} 缺失或非数值 {invalid} 行。未评价数值是否离群。")
    if kind == "training_window" and subset:
        detail += (
            f"首个测试日为 {ordered[start][0]}，"
            f"所查历史自 {subset[0][0]} 至 {subset[-1][0]}，不含当日实测值。"
        )
    return count, name, detail


def observe_nonnegative(
    rows: list[dict[str, str]], spec: dict[str, Any], _kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    arrival, service = spec["fields"][1:]
    count = sum(number(r[arrival]) < 0 or number(r[service]) < 0 for r in rows)
    name = f"{arrival} 或 {service} 为负数的行数"
    detail = f"原表 {len(rows)} 行按题面单位逐项对照零值，允许多个对象在同一时刻到达。"
    return count, name, detail


def observe_time_domain(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    """Check one event field at original precision, before any time rounding."""
    role, sign, domain = kind.split("_")
    column = spec["fields"][{"arrival": 1, "service": 2}[role]]
    values = [number(row[column]) for row in rows]
    positive = sign == "positive"
    integral = domain == "integer"
    violations = sum(
        value < 0 or (positive and value == 0) or (integral and value.denominator != 1)
        for value in values
    )
    label = ("正" if positive else "非负") + ("整数" if integral else "数")
    name = f"{column} 不符合{label}条件的记录数"
    detail = (
        f"原表 {len(rows)} 行，{column} 负值 {sum(v < 0 for v in values)} 个、"
        f"零值 {sum(v == 0 for v in values)} 个、"
        f"非整数 {sum(v.denominator != 1 for v in values)} 个。"
        "按原值检查，同一行至多计一次。"
    )
    return violations, name, detail


def observe_positive_capacity(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    column = spec["fields"][2]
    capacities = [number(r[column]) for r in rows]
    if kind == "capacity_floor":
        return (
            sum(v < 1 for v in capacities), f"{column} 小于 1 的记录数",
            f"逐一核对原表 {len(rows)} 行，最小值为 {min(capacities)}。此项只核对下界。",
        )
    count = sum(v <= 0 or v.denominator != 1 for v in capacities)
    name = f"{column} 不是正整数的记录数"
    detail = f"检查原表 {len(rows)} 行的分母，实测最小值为 {min(capacities)}。"
    return count, name, detail


def observe_pair_fields(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    # The optimizer itself permits zero cost and zero flow. A strictly
    # positive premise needs its own measurement even after a successful run.
    positive = kind == "positive_fields"
    columns = spec["fields"][1:] if positive or kind == "numeric_measures" else spec["fields"]
    failures = 0
    for row in rows:
        for field in columns:
            try:
                value = number(row[field])
            except ValueError:
                failures += 1
            else:
                failures += int(positive and value <= 0)
    requirement = "可解析为正数" if positive else "可解析为数值"
    return (
        failures, f"原表不满足“{requirement}”的单元格数",
        f"逐项检查 {len(rows)} 行的 {'、'.join(columns)}，要求非空且{requirement}。"
        "只核对十进制取值，不能排除特殊编码或离群值。",
    )


def observe_integer_ids(
    rows: list[dict[str, str]], spec: dict[str, Any], _kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    key = spec["fields"][0]
    ids = {int(row[key]) for row in rows if re.fullmatch(r"[1-9]\d{0,14}|0", row[key], re.ASCII)}
    scope = ""
    if len(spec["fields"]) == 4 and "budget" in spec and len(rows) == len(ids) >= 2:
        n = len(ids)
        first, last = min(ids), max(ids)
        scope = (
            f"原表编号从 {first} 到 {last}，区间内未出现的整数有 {last - first + 1 - n} 个。"
            f"以原表记录为候选，有 {n * (n - 1) // 2} 个不同的无序对。"
            "复算按记录配对，编号用于判重、排序和处理并列，不依赖编号连续。"
            "这不能证明现实采集无遗漏。"
        )
    return (
        len(rows) - len(ids), f"{key} 编号格式错误或重复的行数",
        f"按非负整数编号检查原表 {len(rows)} 行，得到 {len(ids)} 个不同编号。"
        "编号最多 15 位且无前导零，重复从第二次起计。" + scope,
    )


def observe_candidate_pool(
    rows: list[dict[str, str]], spec: dict[str, Any], _kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    """Check the proposed single-item screen against pairs of unfiltered rows."""
    key, _, capacity, cost = spec["fields"]
    limit = number(spec["budget"])
    if not 2 <= len(rows) <= 500 or len({int(r[key]) for r in rows}) != len(rows):
        raise ValueError("候选记录数或编号不符合要求")
    lengths = [number(r[cost]) for r in rows]
    lanes = [number(r[capacity]) for r in rows]
    if min(lengths) < 0 or any(n <= 0 or n.denominator != 1 for n in lanes):
        raise ValueError("单段筛选需要非负里程与正整数车道数")
    pool = {i for i, (n, m) in enumerate(zip(lanes, lengths, strict=True)) if n >= 1 and m <= limit}
    feasible = lost = 0
    for i, j in combinations(range(len(rows)), 2):
        if lengths[i] + lengths[j] <= limit:
            feasible += 1
            lost += int(i not in pool or j not in pool)
    if not feasible:
        raise ValueError("原表中没有可行组合")
    detail = (
        f"原表 {len(rows)} 段，按 {capacity}≥1 且 {cost}≤{spec['budget']} 英里"
        f"得到 {len(pool)} 个单段候选，排除 {len(rows) - len(pool)} 段。"
        f"未预筛时逐对检查，有 {feasible} 对符合总里程上限，其中 {lost} 对未被候选集覆盖。"
        "单段满足条件不代表任意组合可行。"
    )
    return lost, "按单段条件预筛会遗漏的可行组合数", detail


def observe_feasible(
    rows: list[dict[str, str]], spec: dict[str, Any], _kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    identifier, _, _, cost = spec["fields"]
    candidates = sorted((number(r[cost]), int(r[identifier])) for r in rows)
    if len(candidates) < 2 or len({k for _, k in candidates}) != len(rows):
        raise ValueError("候选记录不足或编号重复")
    shortest = candidates[0][0] + candidates[1][0]
    limit = number(spec["budget"])
    count = int(shortest > limit)
    # Count feasible partners on the sorted costs independently of the
    # optimizer's search and tie breaking. Equal costs remain separate rows.
    upper = len(candidates) - 1
    eligible = 0
    for i, (length, _) in enumerate(candidates):
        while upper > i and length + candidates[upper][0] > limit:
            upper -= 1
        if upper <= i:
            break
        eligible += upper - i
    if bool(eligible) != (count == 0):
        raise ValueError("可行组合计数与最小总里程不一致")
    pairs = len(rows) * (len(rows) - 1) // 2
    name = "无可行组合的指示值"
    detail = (f"不同编号的两项最小总里程为 {shortest} 英里，"
              f"与上限 {spec['budget']} 英里比较，超过时记 1，否则记 0。"
              f"按原表里程排序并独立计数，{pairs} 个无序对中有 {eligible} 个满足上限。")
    return count, name, detail


def observe_partition(
    rows: list[dict[str, str]], spec: dict[str, Any], _kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    """Audit the supplied groups, independently of row order or group size."""
    group = spec["fields"][0]
    ids = sorted({r[group] for r in rows})
    size = spec["groups"]
    if not 0 < size < len(ids) or any(not g.strip() for g in ids):
        raise ValueError("整组留出需要非空组名及训练、测试两部分")
    # Assign rows at the ordered group boundary, then compare the resulting
    # groups and counts to the requested suffix. A group may have many rows.
    boundary = ids[-size]
    training = Counter(r[group] for r in rows if r[group] < boundary)
    testing = Counter(r[group] for r in rows if r[group] >= boundary)
    shared = set(training) & set(testing)
    misplaced = set(testing) ^ set(ids[-size:])
    detail = (
        f"复算按 {group} 字符串升序整组留出。原表 {len(ids)} 组、{len(rows)} 行，"
        f"训练集 {len(training)} 组、{sum(training.values())} 行，"
        f"测试集 {len(testing)} 组、{sum(testing.values())} 行。"
        f"共同组 {len(shared)} 个，测试组与末 {size} 组的对称差为 {len(misplaced)} 个。"
        "此项仅核对原表分组，不证明统计独立或原始采集完整。"
    )
    return len(shared | misplaced), f"整组划分中重叠或错分的 {group} 组数", detail


def observe_group_blocks(
    rows: list[dict[str, str]], spec: dict[str, Any], _kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    """Check original adjacency without sorting or conflating it with a split."""
    group = spec["fields"][0]
    blocks: Counter[str] = Counter()
    previous = None
    for row in rows:
        key = row[group]
        if not key.strip():
            raise ValueError("原始组号为空，无法判断组内记录是否相邻")
        if key != previous:
            blocks[key] += 1
            previous = key
    return (
        sum(n > 1 for n in blocks.values()), f"原表中分段出现的 {group} 组数",
        f"按原始行序扫描 {len(rows)} 行，{len(blocks)} 个不同组号对应 {sum(blocks.values())} 段。"
        "相邻性仅描述文件排列，不代表训练集与测试集是否重叠。",
    )


def observe_split_fields(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    group, feature, target = spec["fields"]
    groups = sorted({r[group] for r in rows})
    size = spec["groups"]
    if not 0 < size < len(groups) or any(not g.strip() for g in groups):
        raise ValueError("字段核对需要有效的训练组和测试组")
    if kind == "training":
        label, ids = "训练", set(groups[:-size])
    elif kind == "testing":
        label, ids = "测试", set(groups[-size:])
    else:
        raise ValueError("未指定字段核对范围")
    selected = [r for r in rows if r[group] in ids]
    missing = [r for r in selected if not r[feature].strip() or not r[target].strip()]
    count = len(missing)
    affected = len({r[group] for r in missing})
    name = f"{label}记录中指定字段缺失的行数"
    detail = (f"按组留出后逐行检查{label}集 {len(ids)} 组、{len(selected)} 行的 "
              f"{feature} 和 {target}，空白计缺失。按 {group} 汇总，"
              f"含缺失的组数为 {affected}，两字段均有值的组数为 {len(ids) - affected}。"
              "仅限已提供的行，无法判断是否漏采。")
    # Only enrich the independent receipt. The earlier measurement also
    # forms part of the historical experiment's evidence digest.
    if _comparisons is not None and spec.get("binary_feature") and all(
        r[k] in ("1", "2") for r in selected for k in (feature, target)
    ):
        tally = Counter((row[feature], row[target]) for row in selected)
        detail += f"按 {feature} 分组，{target} 取 1、2 的计数依次为" + "，".join(
            f"{feature}={v} 时 {tally[v, '1']}、{tally[v, '2']}" for v in ("1", "2")
        ) + "。计数不用于判定异常。"
    return count, name, detail


def observe_seen(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    group, feature = spec["fields"][:2]
    ids = sorted({r[group] for r in rows})
    # Code validity is a separate measurement. Keep both differences
    # available even when an earlier input check found a malformed code.
    if not 0 < spec["groups"] < len(ids):
        raise ValueError("覆盖核对需要非空的训练集和测试集")
    holdout = set(ids[-spec["groups"]:])
    train_values = {r[feature] for r in rows if r[group] not in holdout}
    test_values = {r[feature] for r in rows if r[group] in holdout}
    only_train = len(train_values - test_values)
    only_test = len(test_values - train_values)
    if kind == "seen":
        count = only_test
        name = f"测试集中未见于训练集的 {feature} 取值数"
    elif kind == "seen_in_test":
        count = only_train
        name = f"训练集中未见于测试集的 {feature} 取值数"
    else:
        raise ValueError("未指定取值覆盖方向")
    coverage = "两组取值集合相同" if test_values == train_values else "两组取值集合不同"
    detail = (f"按 {group} 整组划分，{feature} 在训练集有 {len(train_values)} 个不同值，"
              f"在测试集有 {len(test_values)} 个不同值。{coverage}，"
              f"仅在训练集出现的有 {only_train} 个，"
              f"仅在测试集出现的有 {only_test} 个。只比较取值覆盖，不推断分布相同。")
    return count, name, detail


def comparison_differences(
    comparisons: list[dict[str, Any]] | None, required: set[str],
) -> int:
    """Use the actual independent comparisons, never a reported score or run status."""
    compared = [c for c in comparisons or [] if c["id"] in required]
    if (len(compared) != len(required) or {c["id"] for c in compared} != required
            or any(type(c["value"]) is not int or c["value"] < 0
                   or c["passed"] is not (c["value"] == 0)
                   or c["operator"] != "==" or type(c["threshold"]) is not int
                   or c["threshold"] != 0 for c in compared)):
        raise ValueError("缺少按原始记录独立复算的完整核对记录")
    return sum(c["value"] for c in compared)


def observe_queue_order(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    """Verify unique ordering keys and real assignments, without inventing a tie."""
    key, arrival, _ = spec["fields"]
    times = [number(row[arrival]) for row in rows]
    if not rows or any(not re.fullmatch(r"0|[1-9][0-9]{0,14}", row[key]) for row in rows):
        raise ValueError("到达顺序缺少可比较的整数编号")
    order = [(time, int(row[key])) for time, row in zip(times, rows, strict=True)]
    duplicate = len(order) - len(set(order))
    repeated = len(times) - len(set(times))
    required = {"recalc_rows", "recalc_keys"}
    settings = list(zip(spec["servers"], spec["metrics"], strict=True))
    if kind != "queue_order":
        # Each assumption names a concrete server count. Do not attribute
        # a second scenario's discrepancies to the first or vice versa.
        settings = [settings[{"dispatch_first": 0, "dispatch_second": 1}[kind]]]
    for n, metric in settings:
        required.update((f"recalc_column_server_{n}", "recalc_column_" + metric))
    differences = comparison_differences(comparisons, required)
    # The registered FIFO rule compares (arrival, integer identifier), then
    # (free time, station number). Station numbers are unique by construction.
    configurations = "、".join(str(n) for n, _ in settings)
    detail = (
        f"按原始精度比较 ({arrival}, {key})，{len(rows)} 行中排序键重复 {duplicate} 行。"
        f"同刻到达的后续记录有 {repeated} 行。同刻按整数编号升序，"
        "可用时刻并列时按不同台号升序。"
        f"按 {configurations} 个服务台核对行数、编号、选台与逐人等待，复算差异共 {differences} 项。"
        "仅核对规则在本表的执行，不证明现实排队行为。"
    )
    if not repeated:
        detail += "原表没有同时到达的样本，未实测该情形。"
    return duplicate + differences, "到达排序键冲突和选台、等待记录差异项合计", detail


def observe_daily_partition(
    rows: list[dict[str, str]], spec: dict[str, Any], _kind: str,
    comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    start = len(rows) - spec["size"]
    if start < spec["window"]:
        raise ValueError("划分前可用历史不足")
    count, _, detail = observe_daily_values(rows, spec, "daily_values", None)
    different = comparison_differences(
        comparisons, {"recalc_rows", "recalc_keys", "recalc_column_actual"},
    )
    detail += (
        f"前 {start} 天作历史，最后 {spec['size']} 天作测试。"
        f"交付表行数、测试日期键及实测列与复算结果共 {different} 项差异。"
    )
    return count + different, "原表逐日记录与测试期划分的差异项合计", detail


def observe_predictions(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    size, window = spec["size"], spec["window"]
    if size < 1 or window < 1 or len(rows) < size + window:
        raise ValueError("测试日期或预测历史不足")
    column, label = {
        "mean_predictions": ("predicted_mean", f"此前 {window} 天的实测均值"),
        "lag_predictions": ("predicted_last", "前一天的实测值"),
    }[kind]
    # rolling() rejects missing or duplicate dates. compare_results() matches
    # the original keys even if the rows in the delivery have been reordered.
    count = comparison_differences(
        comparisons, {"recalc_rows", "recalc_keys", "recalc_column_" + column},
    )
    name = f"{column} 结果行数、日期键和逐日预测的差异项合计"
    detail = (
        f"按原表最后 {size} 天逐日核对 {column} 与{label}，按交付精度计差。"
        "仅核对结果，不能据此证明程序未读取未来数据。"
    )
    return count, name, detail


def observe_unique(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    column = spec["fields"][0]
    values = [r[column] for r in rows]
    distinct = {v for v in values if v.strip()}
    count = len(values) - len(distinct)
    name = f"{column} 空白或重复的记录数"
    detail = (f"原表 {len(values)} 行按字符串判重，非空的不同标识有 {len(distinct)} 个。"
              "重复标识自第二次起计数，不推断标识背后的真实身份。")
    if kind == "unique_scores":
        required = {"recalc_rows", "recalc_keys", "recalc_column_score_main",
                    "recalc_column_score_sensitivity", "recalc_metric_top_score"}
        if not spec.get("weights"):
            raise ValueError("缺少按原始记录复算的得分或编号核对记录")
        different = comparison_differences(comparisons, required)
        name = f"{column} 标识与两套得分复核的差异项合计"
        detail += (
            f"原表标识空白或重复 {count} 项。逐一按编号核对两套得分，"
            f"连同结果行数、标识和主方案最高分，按交付精度共 {different} 项差异。"
            "只核对本批计算，不评价指标选取是否合理。"
        )
        count += different
    return count, name, detail


def observe_binary(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    group, feature, label = spec["fields"]
    if not spec.get("binary_feature"):
        raise ValueError("题面未约定二值特征编码")
    scope = "原表"
    if kind in ("binary_train", "binary_test"):
        groups = sorted({r[group] for r in rows})
        if not all(g.strip() for g in groups) or not 0 < spec["groups"] < len(groups):
            raise ValueError("无法按题面划分训练集和测试集")
        held = set(groups[-spec["groups"]:])
        test = kind == "binary_test"
        rows = [r for r in rows if (r[group] in held) == test]
        scope = "测试集" if test else "训练集"
    count = sum(any(r[c] not in ("1", "2") for c in (feature, label)) for r in rows)
    name = f"{feature} 或 {label} 不符合编码的记录数"
    detail = f"逐行检查{scope} {len(rows)} 行的两个字段，只允许题面指定的 1 和 2。"
    if scope != "原表":
        name = scope + "中 " + name
        detail += "有效值仅指符合编码，不能据此确认原始记录无误或采集完整。"
    return count, name, detail


def observe_binary_input(
    rows: list[dict[str, str]], spec: dict[str, Any], _kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    group, feature, target = spec["fields"]
    if not spec.get("binary_feature") or not rows:
        raise ValueError("需要原始分组记录及题面明确给出的二值编码")
    blank = invalid = count = 0
    for row in rows:
        missing = not row[group].strip()
        miscoded = any(row[k] not in ("1", "2") for k in (feature, target))
        blank += missing
        invalid += miscoded
        count += missing or miscoded
    name = "分组标识缺失或分类编码无效的记录数"
    detail = (f"核对原表 {len(rows)} 行，{group} 空白 {blank} 行，"
              f"{feature} 或 {target} 不属于 1、2 的有 {invalid} 行，同一行只计一次。"
              "仅核对标识和编码，未判断是否离群。")
    return count, name, detail


def observe_varying(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    columns = spec["fields"][1:]
    widths = []
    invalid = []
    for column in columns:
        numeric_values = []
        for row in rows:
            try:
                numeric_values.append(number(row[column]))
            except ValueError:
                if kind != "numeric_varying":
                    raise
        invalid.append(len(rows) - len(numeric_values))
        # A range computed only from the nonmissing subset is not evidence.
        widths.append(max(numeric_values) - min(numeric_values) if not invalid[-1] else None)
    if kind == "numeric_varying":
        description = "、".join(str(w) if w is not None else "未计算" for w in widths)
        return (
            sum(not w for w in widths), "含无效数值或极差为零的指标列数",
            f"逐项核对原表 {len(rows)} 行。{columns[0]}、{columns[1]} 两列空白或非数值"
            f"分别有 {invalid[0]}、{invalid[1]} 个，极差依次为 {description}。"
            "不跳过无效值计算极差，不判断是否离群。",
        )
    count = sum(width == 0 for width in widths)
    name = "参与极差标准化的常量列数"
    detail = (f"按原表 {len(rows)} 行实测 {', '.join(columns)} 两列的数值极差，"
              f"依次为 {widths[0]} 和 {widths[1]}。常量列的极差为零。")
    return count, name, detail


def observe_numeric_columns(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    fields = spec["fields"][1:]
    if len(fields) != (1 if kind == "daily_counts" else 2):
        raise ValueError("数值核对与登记的字段数不一致")
    invalid = []
    for field in fields:
        count = 0
        for row in rows:
            try:
                value = number(row[field])
            except ValueError:
                count += 1
            else:
                if (kind in ("nonnegative_counts", "daily_counts")
                        and (value < 0 or value.denominator != 1)):
                    count += 1
        invalid.append(count)
    if kind == "daily_counts":
        return (
            invalid[0], f"{fields[0]} 不是非负整数的记录数",
            f"逐行核对原表 {len(rows)} 行的 {fields[0]}。"
            "空白、无法解析、负数及非零小数部分均记为不符，零值允许。"
            "只查计数格式和取值，不判断是否漏报或异常。",
        )
    x, y = fields
    if kind == "nonnegative_counts":
        return (
            sum(invalid), "两项指标中不是非负整数的单元格数",
            f"逐项核对原表 {len(rows)} 行。{x} 有 {invalid[0]} 个、{y} 有 {invalid[1]} 个"
            "空白、无法解析、为负或有非零小数部分的单元格。",
        )
    return (
        sum(invalid), "原表两项指标的空白或非数值单元格数",
        f"逐项核对 {len(rows)} 行。{x} 有 {invalid[0]} 个、{y} 有 {invalid[1]} 个空白或"
        "非数值单元格。有效数值只表示可按十进制读取，未判断是否离群。",
    )


def observe_zero_columns(
    rows: list[dict[str, str]], spec: dict[str, Any], kind: str,
    _comparisons: list[dict[str, Any]] | None,
) -> tuple[int, str, str]:
    """A constant nonzero column also prevents min-max normalization."""
    _, x, y = spec["fields"]
    columns = [[number(row[key]) for row in rows] for key in (x, y)]
    widths = [max(values) - min(values) for values in columns]
    zeros = sum(not any(values) for values in columns)
    constant = sum(width == 0 for width in widths)
    detail = (
        f"按原表 {len(rows)} 行核对 {x}, {y}。全零列 {zeros} 列，"
        f"非零常量列 {constant - zeros} 列。两列极差依次为 {widths[0]} 和 {widths[1]}。"
        "个别零值不等于全零列。判断标准化能否执行还须检查非零常量列。"
    )
    if kind == "scalable":
        return constant, "全零列与非零常量列合计", detail
    return zeros, "原表两项指标的全零列数", detail


# Only the requested functions from this registry are embedded in a standalone
# verification script. Keep each function independent of the others.
_Observer = Callable[
    [list[dict[str, str]], dict[str, Any], str, list[dict[str, Any]] | None],
    tuple[int, str, str],
]
OBSERVATIONS: dict[str, _Observer] = {
    "populated": observe_populated,
    "daily": observe_daily,
    "history": observe_history,
    "available_history": observe_available_history,
    "daily_values": observe_daily_values,
    "daily_partition": observe_daily_partition,
    "test_values": observe_daily_values,
    "daily_counts": observe_numeric_columns,
    "test_lags": observe_daily_values,
    "training_window": observe_daily_values,
    "prediction_history": observe_daily_values,
    "mean_predictions": observe_predictions,
    "lag_predictions": observe_predictions,
    "nonnegative": observe_nonnegative,
    **{
        f"{role}_{sign}_{domain}": observe_time_domain
        for role in ("arrival", "service")
        for sign in ("nonnegative", "positive")
        for domain in ("integer", "number")
    },
    "positive_capacity": observe_positive_capacity,
    "capacity_floor": observe_positive_capacity,
    "candidate_pool": observe_candidate_pool,
    "queue_order": observe_queue_order,
    "dispatch_first": observe_queue_order,
    "dispatch_second": observe_queue_order,
    "positive_fields": observe_pair_fields,
    "numeric_fields": observe_pair_fields,
    "numeric_measures": observe_pair_fields,
    "integer_ids": observe_integer_ids,
    "feasible": observe_feasible,
    "training": observe_split_fields,
    "testing": observe_split_fields,
    "partition": observe_partition,
    "group_blocks": observe_group_blocks,
    "seen": observe_seen,
    "seen_in_test": observe_seen,
    "unique": observe_unique,
    "unique_scores": observe_unique,
    "binary": observe_binary,
    "binary_input": observe_binary_input,
    "binary_train": observe_binary,
    "binary_test": observe_binary,
    "varying": observe_varying,
    "numeric_varying": observe_varying,
    "numeric_columns": observe_numeric_columns,
    "nonnegative_counts": observe_numeric_columns,
    "zero_columns": observe_zero_columns,
    "scalable": observe_zero_columns,
}


def check_observations(
    rows: list[dict[str, str]], spec: dict[str, Any], tests: dict[str, str],
    comparisons: list[dict[str, Any]] | None = None,
    *, supporting: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Scan observed rows only. No inference about missing events or external coverage."""
    checks = []
    jobs = [
        ({"id": f"observed_{i}", "assumption_id": key}, kind)
        for i, (key, kind) in enumerate(tests.items())
    ]
    # A partial observation has no assumption_id. A passing field check
    # must not turn a broader, unresolved premise into a verified one.
    jobs.extend(({"id": f"support_{kind}"}, kind) for kind in dict.fromkeys(supporting or []))
    for identity, kind in jobs:
        scan = OBSERVATIONS.get(kind)
        if scan is None:
            raise ValueError("未知的观测检查")
        count, name, detail = scan(rows, spec, kind, comparisons)
        checks.append(dict(**identity, name=name, value=count, threshold=0, operator="==",
                           passed=count == 0, detail=detail))
    return checks


def pair_gain(rows: list[dict[str, str]], spec: dict[str, Any]) -> Reference:
    key, flow, capacity, cost = spec["fields"]
    if len(rows) > 500:
        raise ValueError("组合规模超出直接枚举范围")
    choices = []
    for row in rows:
        if not all(re.fullmatch(r"[1-9]\d{0,14}|0", row[k], re.ASCII) for k in (key, capacity)):
            raise ValueError("编号或容量不符合整数约定")
        n = int(row[capacity])
        if n <= 0 or number(row[cost]) < 0 or number(row[flow]) < 0:
            raise ValueError("容量或成本无效")
        choices.append((int(row[key]), number(row[cost]), number(row[flow]) / (n * (n + 1))))
    if len({v[0] for v in choices}) != len(rows):
        raise ValueError("候选编号重复")
    limit = number(spec["budget"])
    gain, used, i, j = min(
        (-(a[2] + b[2]), a[1] + b[1], a[0], b[0])
        for a, b in combinations(sorted(choices), 2) if a[1] + b[1] <= limit
    )
    objective, total = spec["metrics"]
    metrics = {objective: -gain, total: used}
    return metrics, [{**metrics, key + "1": i, key + "2": j}], ""


def compare_results(
    reference: Reference, delivered: list[dict[str, str]], reported: dict[str, Any], places: int,
) -> list[dict[str, Any]]:
    """Count disagreements, retaining the measured values and the zero-error criterion."""
    expected, table, key = reference
    checks = []

    def check(code: str, name: str, count: int) -> None:
        checks.append(dict(id="recalc_" + code, name=name, value=count, threshold=0,
                           operator="==", passed=count == 0,
                           detail=f"{name}为 {count}，按原始记录独立复算。"))

    def differs(actual: Any, wanted: Any) -> bool:
        if isinstance(wanted, str):
            return not isinstance(actual, str) or actual != wanted
        if isinstance(actual, bool) or not isinstance(actual, (str, float, int)):
            return True
        try:
            value: Fraction | int | float
            if isinstance(actual, str):
                # Fixed-point formatting can expand a compact input such as
                # 1e60. Accept the bounded expansion only in result cells.
                expanded = re.fullmatch(r"-?[0-9]{16,120}(?:\.[0-9]{1,12})?", actual)
                value = Fraction(actual) if expanded else number(actual)
            else:
                value = actual
            if isinstance(wanted, int):
                return value != wanted
            v = float(value)
        except (ValueError, TypeError, OverflowError):
            return True
        if not math.isfinite(v):
            return True
        # Do not allow a large magnitude to turn a whole unit into rounding noise.
        # A correctly rounded binary float is accepted at its native precision.
        if isinstance(actual, float) and v == float(wanted):
            return False
        exact = Fraction(str(value))
        return bool(abs(exact - wanted) > Fraction(1, 2 * 10 ** places))

    check("rows", "结果表行数差", abs(len(delivered) - len(table)))
    extra = set(delivered[0]).difference(table[0]) if delivered else set()
    if extra:
        check("extra_columns", "未登记且无法复核的结果列数", len(extra))
    if key:
        indexed = {r.get(key): r for r in delivered}
        check("keys", "缺失或重复的结果标识数",
              sum(r[key] not in indexed for r in table) + len(delivered) - len(indexed))
        ordered = [indexed.get(r[key], {}) for r in table]
    else:
        ordered = delivered or [{}]
    for column in table[0]:
        if column == key:
            continue
        count = sum(differs(a.get(column), b[column]) for a, b in zip(ordered, table, strict=False))
        check("column_" + column, column + " 列不一致行数", count)
    for name, value in expected.items():
        check("metric_" + name, name + " 指标不一致项数", int(differs(reported.get(name), value)))
    return checks
