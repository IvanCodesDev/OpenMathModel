"""Keep the coverage of a rolling forecast distinct from a claim about outliers."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from .calculation_checks import rolling
from .calculation_protocol import Calculation
from .calculation_receipts import DailySpan, daily_span, pending_verification, reviewed_rerun


def history_guidance(
    experiment: Mapping[str, Any], focus: Sequence[Mapping[str, Any]] = (),
) -> str:
    """The first reader has the input scan, not the later verification verdict."""
    record = experiment.get("calculation_record")
    if (experiment.get("implementation_method") != "registered_calculation"
            or not isinstance(record, Mapping) or record.get("method") != "rolling"):
        return ""
    generic = (
        "\n判读日期覆盖时，请写出原表扫描中相邻日期间隔异常、首个窗口缺少日期、"
        "缺失或非数值的实测数量。缺口数为零表示该项未发现缺口。"
        "区分首个预测窗口、每个测试日的历史窗口和原表范围。"
        "区间内逐日连续且数值可读，不能排除特殊编码、离群值或区间外漏采。"
        "若认定确有缺日或重复，指出相应的日期或计数依据。"
    )
    span = daily_span(record)
    inputs = experiment.get("replay_inputs")
    pins = inputs.get("attachments") if isinstance(inputs, Mapping) else None
    if (not span or not focus
            or not span.matches_scan(record, experiment.get("calculation_evidence"))
            or not isinstance(pins, list) or len(pins) != 1 or not isinstance(pins[0], Mapping)
            or not record.get("input_sha256") or pins[0].get("sha256") != record["input_sha256"]
            or not reviewed_rerun(experiment)):
        return generic
    spec = record["spec"]
    day, response = spec["fields"]
    readings = {
        # A registered rolling input has exactly two columns. Both parsers
        # reject empty cells, but a numeric sentinel can still be present.
        "populated": (f"原表仅含 {day} 和 {response} 两列。{span.input_rows} 行日期均能解析，"
                      f"{response} 缺失或非数值 0 行。这里只判断这两列的空白。"),
        "daily_values": (f"原表 {span.input_rows} 行，按 {day} 排序的日期间隔异常 0 处"
                         f"（含重复日期），{response} 缺失或非数值 0 行。"),
        "prediction_history": (f"{span.size} 个测试日各自前 {span.window} 天的历史均在原表内，"
                               f"覆盖连续 {span.size + span.window - 1} 天，"
                               "日期间隔异常 0 处，缺失或非数值 0 行。"),
        "training_window": (f"首个测试日 {span.first} 之前所需 {span.window} 个日期全部出现，"
                            f"从 {span.history_start} 开始。"),
    }
    lines = []
    for item in focus:
        key, text = item.get("id"), item.get("text")
        if (isinstance(key, str) and re.fullmatch(r"[A-Za-z][\w-]{0,35}", key)
                and isinstance(text, str)):
            kind = Calculation.input_observation(rolling, spec, "", text)
            if kind in readings:
                lines.append(f"{key}　{readings[kind]}")
    if not lines:
        return generic
    return (
        "\n\n上述假设对应的实验阶段原表扫描（另有后续独立复算）\n"
        + "\n".join(lines)
        + "\n逐项引用本条实测数值。条件风险不代表已出现缺失。数值可读不能排除特殊编码、"
        "离群值或区间外漏采，相关影响单列在 risks。"
    )


@dataclass(frozen=True)
class HistoryCoverage:
    window: int
    days: int
    full_series: bool
    populated_response: str = ""

    def statement(self) -> str:
        return (f"按原表独立复算，{self.days} 个测试日各自前 {self.window} 天"
                "均有连续的数值记录")


def history_coverage(
    verified: Mapping[str, Any], report: Mapping[str, Any],
) -> HistoryCoverage | None:
    """Read only a checked_calculation, with a linked, unambiguous zero-count scan.

    Having a sufficient first window, a contiguous test period, or the right
    number of output lines alone does not establish all preceding windows.
    """
    if (verified.get("method") != "rolling" or pending_verification(report)
            or not isinstance(report.get("assumption_coverage"), list)):
        return None
    spec = verified["spec"]
    span = daily_span(verified)
    days, window = spec["size"], spec["window"]
    date, response = spec["fields"]
    rows = {row["id"]: row for row in report["checks"]}
    complete = False
    populated_rows = 0
    daily_rows = 0
    for premise in report["assumption_coverage"]:
        kind = Calculation.input_observation(rolling, spec, "", premise["text"])
        if kind not in ("prediction_history", "daily_values", "populated"):
            continue
        keys = premise.get("check_ids")
        if premise.get("passed") is not True or not keys or len(keys) != 1:
            return None
        row = rows.get(keys[0])
        label = ("原表" if kind == "daily_values"
                 else f"全部 {days} 个测试日各自前 {window} 天的历史并集")
        if (not row or row.get("assumption_id") != premise["id"]
                or row.get("passed") is not True or row.get("operator") != "=="
                or not all(type(row.get(k)) in (int, float) and row[k] == 0
                           for k in ("value", "threshold"))
                or not isinstance(row.get("detail"), str)):
            return None
        if kind == "populated":
            cells = re.fullmatch(
                r"逐格核对原表 ([1-9][0-9]{0,4}) 行，空串和纯空白均计入。各列空白数为"
                rf"{re.escape(date)} 0 个、{re.escape(response)} 0 个。"
                r"未判断特殊缺失编码、漏采或离群值。",
                row["detail"],
            )
            if not cells or populated_rows or row.get("name") != "原表中空白单元格数":
                return None
            populated_rows = int(cells[1])
            continue
        if row.get("name") != label + "的记录缺口、异常日期间隔与无效数值合计":
            return None
        match = re.fullmatch(
            rf"按 {re.escape(date)} 排序，检查{label}共 ([1-9][0-9]{{0,4}}) 行。"
            rf"历史行数不足 0 行，日期间隔不为一天 0 处，{re.escape(response)} 缺失或非数值 0 行。"
            r"未评价数值是否离群。",
            row["detail"],
        )
        if not match:
            return None
        n = int(match[1])
        if kind == "daily_values":
            if not days + window <= n <= 25_000 or (span and n != span.input_rows):
                return None
            if daily_rows and daily_rows != n:
                return None
            daily_rows = n
        elif n != days + window - 1:
            return None
        complete = True
    if not complete or (populated_rows and daily_rows and populated_rows != daily_rows):
        return None
    column = response if daily_rows and populated_rows else ""
    return HistoryCoverage(window, days, bool(daily_rows), column)


FORECAST_SCREEN_LIMIT = (
    "原表各字段逐格非空，日期逐日连续，观测值均能解析为数值，"
    "这些检查不能排除离群值或特殊编码"
)
FORECAST_REPLAY_LIMIT = "预测值和实测值分别与各自的复算记录核对，复算一致不代表预测没有误差"
_EXCLUDES_EXTREMES = re.compile(
    r"原表中所有字段均非空白[，,]日期连续且\s*(?P<tick>\x60?)"
    r"(?P<field>[A-Za-z][A-Za-z0-9_]{0,40})(?P=tick)\s*字段为有效数值[，,]"
    r"未发现(?:离群值|异常值)(?:或非数值(?:型)?编码)?(?:[，,]符合模型假设要求)?"
)


def misread_daily_check(claim: str, receipt: HistoryCoverage) -> bool:
    """Match a single checked column, never prose quoted as code or another field."""
    return bool(receipt.full_series and receipt.populated_response
                and (match := _EXCLUDES_EXTREMES.fullmatch(claim))
                and match["field"] == receipt.populated_response)


_DATE = r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{8}|[0-9]{4}年[0-9]{1,2}月[0-9]{1,2}日)"
_TEST_RANGE = re.compile(
    r"(?:^|[，,])(?:本次|本轮|该)?(?P<scope>测试期|测试集|首个预测窗口|首个历史窗口)"
    r"(?:日期|范围|时间)?(?:为|是|从|自|[（(:：])"
    rf"(?P<first>{_DATE})(?:至|到|—|~|～)(?P<last>{_DATE})(?=[）)，,]|$)"
)
_FIRST_OR_LAST = re.compile(
    rf"(?:^|[，,])(?P<scope>首个测试日|最后一个测试日|末次预测只使用截至)"
    rf"(?:为|是)?(?P<stamp>{_DATE})(?:的实测历史)?(?=[，,]|$)"
)


def _date_matches(token: str, expected: date) -> bool:
    try:
        parts = re.findall(r"[0-9]+", token)
        if len(parts) == 3:
            return date(int(parts[0]), int(parts[1]), int(parts[2])) == expected
        return token == expected.isoformat().replace("-", "")
    except ValueError:
        return False


def calendar_issue(claim: str, span: DailySpan) -> str:
    """Do not let correct numbers in the wrong temporal roles pass a number audit."""
    if (re.search(r"如果|若|假设|建议|计划|例如|改为|是否|未必|并非|[“”「」\x22\x60？?]", claim)
            or re.search(r"[0-9]\s+[0-9]", claim)):
        return ""
    compact = "".join(claim.split())
    day = timedelta(days=1)
    for match in _TEST_RANGE.finditer(compact):
        a, b = ((span.history_start, span.first - day) if "窗口" in match["scope"]
                else (span.first, span.last))
        if not _date_matches(match["first"], a) or not _date_matches(match["last"], b):
            return span.interval()
    expected = {"首个测试日": span.first, "最后一个测试日": span.last,
                "末次预测只使用截至": span.last - day}
    if any(not _date_matches(m["stamp"], expected[m["scope"]])
           for m in _FIRST_OR_LAST.finditer(compact)):
        return span.interval()
    return ""


# Only an explicit assertion about the same measured window can be corrected.
# Claims about outside dates, special codes, imputation, or a different sample
# must remain intact for review. Preserve the entire conditional and its risk.
_GAP = re.compile(
    r"(?:(?:然而|但是|同时|此外)[，,])?(?:(?:(?:经)?(?:独立)?(?:检验|复核|检查)(?:也)?发现|"
    r"实验过程表明)[，,]?)?"
    r"在?(?:各|每个|首个)?测试(?:日|期开始)之?前的?\s*(?P<window>[1-9][0-9]{0,4})\s*[天日]"
    r"(?:内|中)?[，,]?(?:存在(?:部分日期)?(?:数据缺失|缺失数据|日期缺失|缺失记录)(?:的情况)?|"
    r"(?:出现了?|发现了?)(?:缺日|日期缺口|数据缺失))"
    r"(?:[，,](?:可能)?(?:影响了?|导致)\s*(?P<mean>[1-9][0-9]{0,4})\s*[日天]均值"
    r"(?:的有效性|计算不完整|无法计算))?"
)
_DUPLICATES = re.compile(
    r"(?P<lead>(?:(?:同时|此外)[，,])?)原表中未完全排除日期重复或数值异常的可能性"
    r"(?P<tail>[，,](?:因此|导致)?模型稳健性(?:存疑|有待进一步验证))?"
)


def history_correction(claim: str, receipt: HistoryCoverage) -> str | None:
    if ((matched := _GAP.fullmatch(claim)) and int(matched["window"]) == receipt.window
            and (not matched["mean"] or int(matched["mean"]) == receipt.window)):
        return receipt.statement()
    if receipt.full_series and (match := _DUPLICATES.fullmatch(claim)):
        return (match["lead"] + "原表日期逐日连续且未重复，尚不能排除数值异常"
                + ("，模型稳健性仍需另行检验" if match["tail"] else ""))
    return None


def protected_history(text: str) -> bool:
    """A condition or quotation can govern several semicolon-separated clauses."""
    return bool(re.search(r'["“”「」‘’\x60]|(?:^|\n)\s*>|是否|如果|若|并非|不代表|未必', text))


def reconcile_history(text: str, receipt: HistoryCoverage) -> str:
    """Correct isolated claims in the generated provisional narrative only."""
    if protected_history(text):
        return text
    parts = re.split(r"([。；;\n])", text)
    for i in range(0, len(parts), 2):
        claim = parts[i].strip()
        if len(claim) <= 512 and (fixed := history_correction(claim, receipt)):
            parts[i] = parts[i].replace(claim, fixed)
    return "".join(parts)
