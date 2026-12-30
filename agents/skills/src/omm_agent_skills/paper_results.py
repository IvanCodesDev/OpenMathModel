"""Check explicit, standalone result statements against this run's own records."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

from .calculation_checks import number
from .calculation_claims import (
    IDENTICAL_RANKS,
    numeric_role_issue,
    quality_claim_problem,
    rank_equivalence_problem,
    rank_text_fields,
)
from .calculation_receipts import (
    ClassificationCounts,
    RankAgreement,
    checked_calculation,
    classification_counts,
    rank_agreement,
)
from .criteria import verdict_mismatch
from .frozen_numbers import current_check_rows, raw_recalculation
from .paper_calculations import (
    calculation_prose_problem,
    forecast_span_issue,
    summary_table,
    unsupported_feature_strength,
    unsupported_model_stability,
)

_SPLITS = {
    "train": "训练集", "training": "训练集", "test": "测试集",
    "val": "验证集", "valid": "验证集", "validation": "验证集",
}
_NAMES = {
    "均方根误差": "rmse", "均方误差": "mse", "平均绝对误差": "mae",
    "准确率": "accuracy", "召回率": "recall", "精确率": "precision", "决定系数": "r2",
}
_METRIC = r"(?:rmse|mse|mae|r2|accuracy|recall|precision|auc|f1)"
_SPLIT = "(?:" + "|".join(_SPLITS) + ")"
_KEY = re.compile(rf"({_SPLIT})_({_METRIC})|({_METRIC})_({_SPLIT})", re.I | re.ASCII)
_VALUE = re.compile(
    rf"(?:(?P<split>训练集|测试集|验证集)\s*(?:上|的|上的)?\s*"
    rf"(?P<metric>{_METRIC}|{'|'.join(_NAMES)})|(?P<key>{_KEY.pattern}))"
    r"\s*(?:为|等于|=|＝|：|:)\s*(?P<value>[-−]?\d{1,16}(?:\.\d{1,16})?)",
    re.I | re.ASCII,
)
_ALL_PASSED = re.compile(
    r"(?:本轮|本次)?(?:(?:所有|全部|各项)(?:的)?稳健性(?:检验|检查|测试)(?:均|都)?"
    r"|稳健性(?:检验|检查|测试)(?:全部|均|都))(?:已)?通过"
)
_REPLAY_AS_ROBUSTNESS = re.compile(
    r"(?:(?:本次|本轮)?模型(?:的)?稳健性(?:已)?(?:通过|经)(?:沙盒复跑|独立复算)(?:得到)?验证"
    r"|(?:本次|本轮)?(?:沙盒复跑|独立复算)(?:验证|证明)(?:了)?模型(?:的)?稳健性)"
    r"(?:[，,]未发现异常波动或计算偏差)?"
    r"|(?:所有|全部)计算结果均通过独立(?:复核|复算)[，,]稳健性(?:检验|检查)显示"
    r"各项指标与结果表均一致(?:[，,]未发现异常)?"
    r"|一致性(?:检验|检查)(?:全部|均)通过[，,](?:表明|证明|说明)结果稳定可靠"
)
# An explicit prediction target, not a question, limitation, or proposal for future work.
_MATCH_PREDICTION = re.compile(
    r"(?:本文|本研究)(?:基于多数胜方(?:规则|策略)构建(?:了)?(?:一个)?"
    r"|构建(?:了)?(?:一个)?基于多数胜方(?:规则|策略)的)"
    r"分类(?:基线)?模型[，,]?(?:用于|以)预测每场比赛的(?:胜者|胜方)"
)
REPLAY_LIMIT = "同一批数据的独立复算结果一致，尚不能据此判断模型在输入变化时的稳定性"
REPLAY_OUTPUTS = "交付表与汇总指标分别按规定精度核对，均与独立复算结果一致"
_TABLE_AS_REFERENCE = re.compile(
    r"(?:本轮|本次)实验结果经独立复核[，,](?:所有|全部)关键指标(?:均)?与交付表一致"
)
_RERUN_AS_CERTAINTY = re.compile(
    r"(?:(?:沙盒复跑|(?:本轮)?独立复算的?)一致性检查共\s*([1-9][0-9]{0,5})\s*项[，,](?:全部|均)通过"
    r"|本轮独立复算的\s*([1-9][0-9]{0,5})\s*项一致性检查均通过)"
    r"[，,](?:表明|证明|说明)模型实现与结果输出无偏差"
)
_REPLAY_GUARANTEE = re.compile(
    r"(?:所有|各项)(?:关键字段与)?汇总指标均与(?:原始记录|独立复算结果|复算结果)一致"
    r"[，,](?:表明|证明|说明)(?:计算过程|计算逻辑|计算结果)(?:完全)?无误"
)
_MISSING_SCREEN = re.compile(
    r"(?:^|[；。，,])\s*(?:尚|并)?未(?:"
    r"(?:进行|开展|执行|提供)(?:异常|离群)值(?:检测|检验|排查)(?:方法或结果|结果)?"
    r"|对(?:异常|离群)值进行(?:系统性|明确|专门)?(?:检测|检验|排查|筛查|识别)(?:[或和与]处理)?"
    r"|指定(?:离群|异常)值判断标准)(?=[；。，,]|$)"
)
# These are the scope boundaries printed by the registered missing-value
# counters. Keep other mentions for review, including a test in the same row.
_NO_SCREEN = re.compile(r"(?:未评价数值是否离群|未判断是否离群)。")
_OUTLIER_ASSURANCE = re.compile(
    r"(?P<prefix>(?:实验过程中)?未发现违反题面约束的情况[，,])?"
    r"(?:数据完整性良好[，,])?(?:未出现|不存在|无)(?:异常|离群)值(?:或缺失记录)?"
)
# Mixed sentences may contain genuine measured extremes. Ask for a revision
# without rewriting them or treating a high/low value as an anomaly.
_UNTESTED_EXTREMES = re.compile(
    r"(?:尽管|虽然|虽|当前|本轮)?(?:尚)?未(?:直接)?(?:检测|检验|排查)(?:该假设)?[，,]"
    r"(?:但|却)(?:通过|经)?独立复(?:算|核)(?:确认|验证|证明)(?:了)?"
    r"(?:标准化(?:过程|结果)?|排序(?:结果)?|排名)(?:并)?未受(?:到)?(?:异常|离群|极端)值影响"
    r"|(?:离群|异常)值[，,](?:尽管|虽然|虽)?未(?:直接)?(?:检测|检验|排查)[，,]"
    r"但(?:其)?(?:最大值|最小值|极差)[^。；！？]{1,90}在合理范围内[，,]未见明显异常"
)
_UNSUPPORTED_SCREEN = re.compile(
    r"(?:^|[，,])(?:未发现|未见)(?:明显)?(?:离群值(?:或异常数据)?|异常值|异常数据)(?=[，,]|$)"
)


def _untested_extremes(claim: str) -> bool:
    # A contradictory caveat after an assertion cannot qualify its premise.
    match = _UNSUPPORTED_SCREEN.search(claim) or _UNTESTED_EXTREMES.search(claim)
    return bool(match and not re.search(
        r"不能|无法|不足以|不代表|若|假如|误称|错误|不应|不可|没有证据",
        claim[:match.end()],
    ))


# Keep the limitation intact. A replay can establish agreement for this run,
# but cannot establish the absence of all computation errors.
_AGREEMENT = "本轮独立复算与交付结果一致"
_LIMIT = r"[，,]但未考虑(?P<subject>[\u4e00-\u9fff、]{2,40})[，,]存在一定的局限性"
_REPLAY_WITH_LIMIT = re.compile(r"模型执行过程一致且无计算错误(?P<limit>" + _LIMIT + ")")
REPLAY_LIMITATION = re.compile(_AGREEMENT + _LIMIT + r"[。；]?")


def provisional_cautions(validation: Mapping[str, Any]) -> list[str]:
    """Current qualitative objections are not measurements or previous-round evidence."""
    checks = validation.get("checks")
    if not raw_recalculation(validation) or not isinstance(checks, list):
        return []
    notes = []
    for check in checks:
        if not isinstance(check, Mapping) or check.get("result") not in ("warn", "fail"):
            continue
        note = check.get("note")
        if isinstance(note, str) and note.strip():
            notes.append(note.strip())
    review = validation.get("observation_review")
    risks = validation.get("risks")
    if isinstance(risks, list):
        include_all = isinstance(review, Mapping) and review.get("scope_questions")
        # A passing initial verdict can still document missing screening.
        # Keep those qualifications separate from observed numeric values.
        notes.extend(r.strip() for r in risks if isinstance(r, str) and r.strip()
                     and (include_all or _MISSING_SCREEN.search(r)))
    return list(dict.fromkeys(notes))


def caution_material(validation: Mapping[str, Any]) -> str:
    """Give the writer and full reviewer the same limitations without adding numeric sources."""
    notes = provisional_cautions(validation)
    if not notes:
        return ""
    message = (
        "\n初评保留意见（仅供核对局限，不能作为实测值来源）。逐项对照随后实际执行的检验。"
        "未覆盖的事项不得声称已排除。保留全部记录、字段非空、异常值检测是不同的检查。"
    )
    if any(_MISSING_SCREEN.search(note) for note in notes):
        message += (
            "若后续仍无离群判据和实测结果，仅说明极端值的影响尚不确定。"
            "不能凭极值、极差非零或复算一致断言取值合理、没有异常或未受影响。"
        )
    parts = []
    remaining = 1500
    for note in notes:
        if len(note) > remaining:
            parts.append("其余意见见本轮检验记录，不能据此确认其他前提。")
            break
        parts.append(note)
        remaining -= len(note)
    return message + "\n" + "\n".join("- " + note for note in parts)


_CHECK_SUMMARY = re.compile(
    r"本轮(?:独立)?(?:检验|检查)共(?P<total>[1-9]\d{0,5})项[，,]"
    r"(?:全部通过(?:[，,]未发现(?:不一致项|计算或分组错误))?|"
    r"通过(?P<passed>\d{1,6})项[，,]未通过(?P<failed>\d{1,6})项)"
    r"(?:[，,]表明统计过程(?:可复现(?:，未发现数据处理错误或逻辑偏差)?|与结果具备一致性))?"
)
_REPLAY_COUNT = re.compile(
    r"(?:本次|本轮)?共执行(?:了)?([1-9][0-9]{0,5})项一致性检查"
    r"(?:[，,]包括表行数、列内容、指标值等)?[，,]全部通过"
)


def check_summary_counts(sentence: str) -> tuple[int, int, int] | None:
    """Match a standalone report of this run's counts, without group claims."""
    compact = "".join(sentence.split()).rstrip("。；")
    if replay := _REPLAY_COUNT.fullmatch(compact):
        return int(replay[1]), int(replay[1]), 0
    match = _CHECK_SUMMARY.fullmatch(compact)
    if not match:
        return None
    n = int(match["total"])
    return n, int(match["passed"] or n), int(match["failed"] or 0)


_METRIC_NAME = r"`[a-zA-Z][a-zA-Z0-9_]{0,40}`"
_NAMED_REPLAY = re.compile(
    r"独立复核脚本对交付表[ \t]*`results\.csv`[ \t]*与指标[ \t]*"
    rf"(?P<keys>{_METRIC_NAME}(?:[ \t]*、[ \t]*{_METRIC_NAME}){{0,11}})"
    r"[ \t]*进行一致性检验，共[ \t]*(?P<total>[1-9][0-9]{0,5})[ \t]*项全部通过"
    r"(?:，未发现计算错误或数据不一致问题)?[。；;]?"
)


def named_replay_summary(sentence: str) -> tuple[list[str], int] | None:
    """A claim about the check ledger. The named metrics need not be CSV columns."""
    match = _NAMED_REPLAY.fullmatch(sentence.strip())
    if not match:
        return None
    return [k[1:-1] for k in re.findall(_METRIC_NAME, match["keys"])], int(match["total"])


def _recorded_counts(
    validation: Mapping[str, Any], checks: Mapping[str, Any],
) -> tuple[int, int, int] | None:
    """Do not infer a complete count from a partial or contradictory receipt."""
    rows = current_check_rows(validation)
    if not rows or len(rows) != len(checks["checks"]):
        return None
    total, failed = checks.get("checks_total"), checks.get("checks_failed")
    if (type(total) is not int or type(failed) is not int or total != len(rows)
            or failed != sum(not row["passed"] for _, row in rows)):
        return None
    ids = set()
    for _, row in rows:
        key = row.get("id")
        if (not isinstance(key, str) or not key.strip() or key.strip() in ids
                or verdict_mismatch(row)):
            return None
        ids.add(key.strip())
    return total, total - failed, failed


@dataclass(frozen=True)
class _WaitReadout:
    rows: int
    unit: str
    means: dict[int, Decimal]


@dataclass(frozen=True)
class ResultEvidence:
    # Only one unambiguous scalar per split and metric, in its original unit.
    values: dict[tuple[str, str], str]
    check_correction: str
    counts: tuple[int, int, int] | None = None
    reproduced: dict[str, str] = field(default_factory=dict)
    recalculation_only: bool = False
    outliers_unresolved: bool = False
    raw_ranges: dict[str, str] = field(default_factory=dict)
    point_outcome: bool = False
    classification: ClassificationCounts | None = None
    verified_summary: str = ""
    lower_wait_with_one_more_station: bool = False
    positive_mae_days: int | None = None
    forecast_mae_only: bool = False
    weight_swap: bool = False
    checked_metrics: tuple[str, ...] = ()
    classification_feature: str = ""
    wait_comparison: bool = False
    wait_readout: _WaitReadout | None = None
    rank_overlap: tuple[int, int] | None = None
    rank_leader: tuple[str, str] | None = None
    rank_comparison: RankAgreement | None = None
    text_fields: tuple[str, str, str] | None = None
    forecast_spans: tuple[int, int] | None = None

    @staticmethod
    def _standalone(text: str, block: str) -> bool:
        if not block or text.count(block) != 1:
            return False
        before, _, after = text.partition(block)
        return bool(
            (not before or before.endswith("\n\n")) and (not after or after.startswith("\n\n"))
            and not re.search(r"(?m)^[ \t]*(?:\x60{3}|~{3})", before)
        )

    def has_summary(self, text: str) -> bool:
        """Match one complete block, without a second copy of any of its paragraphs."""
        return self._standalone(text, self.verified_summary) and all(
            text.count(part) == 1 for part in self.verified_summary.split("\n\n") if part
        )

    def lost_summary(self, original: str, candidate: str) -> bool:
        """Protect the verified content that the author actually started with.

        Earlier reports may have the exact metrics table without a later
        generated paragraph. Never require adding it or let a new edit use
        the shorter form to remove an existing verified comparison.
        """
        if self.has_summary(original):
            return not self.has_summary(candidate)
        table = self.verified_summary.partition("\n\n")[0]
        return self._standalone(original, table) and not self._standalone(candidate, table)


def _lower_wait_with_one_more_station(record: Mapping[str, Any]) -> bool:
    """Require a measured decrease, independent of the order of the two scenarios."""
    if record.get("method") != "fifo":
        return False
    spec = record["spec"]
    keys, counts = spec["metrics"], spec.get("servers")
    if (not isinstance(counts, list) or len(counts) != 2 or len(keys) != 2
            or not all(type(n) is int and 1 <= n <= 64 for n in counts)
            or abs(counts[0] - counts[1]) != 1):
        return False
    waits = {n: record["metrics"][k] for n, k in zip(counts, keys, strict=True)}
    return bool(0 <= waits[max(counts)] < waits[min(counts)])


def _raw_ranges(
    record: Mapping[str, Any], experiment: Mapping[str, Any], report: Mapping[str, Any],
) -> dict[str, str]:
    """Require the same raw-column scan in the bound experiment and its independent check."""
    fields = record["spec"].get("fields")
    if (record.get("method") != "weighted_ranks" or not isinstance(fields, list)
            or len(fields) != 3 or not all(isinstance(f, str) and f.isidentifier() for f in fields)
            or len(set(fields)) != 3 or type(record.get("rows")) is not int):
        return {}
    _, x, y = fields
    name = "参与极差标准化的常量列数"
    scans = [c for c in report["checks"] if c.get("name") == name]
    if len(scans) != 1:
        return {}
    check = scans[0]
    detail = check.get("detail")
    if (not isinstance(detail, str) or not re.fullmatch(r"observed_\d+", check["id"])
            or check.get("operator") != "==" or any(
                type(check.get(k)) not in (int, float) or check[k] != 0
                for k in ("value", "threshold")
            ) or f"原表扫描实测{name}为 0。{detail}" not in experiment["calculation_evidence"]):
        return {}
    width = r"([1-9][0-9]{0,255}(?:/[1-9][0-9]{0,255})?)"
    match = re.fullmatch(
        rf"按原表 {record['rows']} 行实测 {x}, {y} 两列的数值极差，"
        rf"依次为 {width} 和 {width}。常量列的极差为零。", detail,
    )
    return {x: match[1], y: match[2]} if match else {}


_FIELD = r"([A-Za-z][A-Za-z0-9_]{0,40}|`[A-Za-z][A-Za-z0-9_]{0,40}`)"
_WIDTH = r"([0-9]{1,24}(?:\.[0-9]{1,20}|/[1-9][0-9]{0,23})?)"
_SCALE_RANGES = re.compile(
    rf"(?:极差标准化|标准化|归一化)(?P<phase>前|后)[，,]?\s*{_FIELD}\s*[与和、]\s*{_FIELD}"
    rf"\s*(?:两?列)?的?极差(?:分别|依次)为\s*{_WIDTH}\s*[和与、]\s*{_WIDTH}"
    r"(?:[，,]满足非零条件(?:[，,]保证了计算的可行性)?)?"
)


def _range_statement(sentence: str, ranges: Mapping[str, str]) -> re.Match[str] | None:
    """Require exact agreement for both field/width pairs, in either order."""
    if not ranges or not (match := _SCALE_RANGES.fullmatch(sentence)):
        return None
    phase, x, y, first, second = match.groups()
    x, y = x.strip("`"), y.strip("`")
    if x == y or {x, y} != set(ranges):
        return None
    widths = Fraction(first), Fraction(second)
    # Nonconstant min-max scaled columns have width one. If the original
    # widths were both one as well, either wording is possible.
    if phase == "后" and widths == (Fraction(1), Fraction(1)):
        return None
    return match if widths == (Fraction(ranges[x]), Fraction(ranges[y])) else None


def measured_raw_ranges(sentence: str, ranges: Mapping[str, str]) -> bool:
    """Match both field names and both ranges, never a suffix of a larger claim."""
    match = _range_statement(sentence.strip().rstrip("。；"), ranges)
    return bool(match and match["phase"] == "前")


_INTERVAL = r"\[\s*(-?\d{1,15}(?:\.\d{1,32})?)\s*[,，]\s*(-?\d{1,15}(?:\.\d{1,32})?)\s*\]"
_INPUT_EXTREMA = re.compile(
    r"(?:极差标准化所用的|标准化前的)?原始数据范围(?:分别|依次)?为\s*"
    rf"{_FIELD}\s*的?\s*{_INTERVAL}\s*[和与、]\s*{_FIELD}\s*的?\s*{_INTERVAL}"
    r"(?:[，,](?:确保|保证)了标准化的可行性)?[。；]?"
)


def measured_input_extrema(
    sentence: str, extrema: Mapping[str, Any], ranges: Mapping[str, str],
) -> bool:
    """The input scan establishes locations, the independent check establishes widths."""
    if not extrema or not ranges or not (matched := _INPUT_EXTREMA.fullmatch(sentence)):
        return False
    x, low_x, high_x, y, low_y, high_y = matched.groups()
    x, y = x.strip("`"), y.strip("`")
    if x == y or {x, y} != set(extrema) or set(extrema) != set(ranges):
        return False
    for name, low, high in ((x, low_x, high_x), (y, low_y, high_y)):
        scan = extrema[name]
        if (not isinstance(scan, Mapping)
                or not all(isinstance(scan.get(k), str) for k in ("min", "max"))
                or not all(type(scan.get(k)) is int and scan[k] > 0
                           for k in ("min_row", "max_row"))):
            return False
        try:
            left, right = number(low), number(high)
            if (left != number(scan["min"]) or right != number(scan["max"])
                    or right <= left or right - left != Fraction(ranges[name])):
                return False
        except (ValueError, ZeroDivisionError):
            return False
    return True


_NAMED_VALUE = re.compile(
    r"(?P<key>[a-zA-Z_\u4e00-\u9fff][\w]{1,79}?)\s*(?:为|等于|=|＝|：|:)\s*"
    r"(?P<value>[-−]?[0-9]{1,16}(?:\.[0-9]{1,16})?)"
)


def reproduced_metrics(experiment: Mapping[str, Any]) -> dict[str, str]:
    """Bind exact keys only to accepted scalars reproduced by the same script."""
    report = experiment.get("sandbox_report")
    review = experiment.get("review")
    metrics = experiment.get("metrics")
    if (experiment.get("lane_outputs") or not isinstance(report, Mapping)
            or report.get("status") != "passed" or not report.get("final_code_artifact")
            or not isinstance(metrics, Mapping) or not isinstance(review, Mapping)
            or review.get("executed") is not True or review.get("verdict") != "accept"
            or review.get("stalemate") or review.get("blockers")):
        return {}
    rerun = review.get("rerun")
    if (not isinstance(rerun, Mapping) or rerun.get("executed") is not True
            or rerun.get("consistent") is not True or rerun.get("diff")):
        return {}
    other = rerun.get("metrics")
    if not isinstance(other, Mapping):
        return {}
    result: dict[str, str] = {}
    for key, value in metrics.items():
        if (isinstance(key, str) and type(value) in (int, float)
                and type(other.get(key)) in (int, float) and other[key] == value
                and re.fullmatch(r"-?[0-9]{1,16}(?:\.[0-9]{1,16})?", str(value))):
            result[key] = str(value)
    return result


def _rounded(recorded: str, token: str) -> bool:
    printed = Decimal(token.replace("−", "-"))
    expected = Decimal(recorded)
    try:
        return any(expected.quantize(printed, rounding=mode) == printed
                   for mode in (ROUND_HALF_EVEN, ROUND_HALF_UP))
    except InvalidOperation:
        return True  # No reliable comparison at this precision.


def _key(name: str) -> tuple[str, str] | None:
    match = _KEY.fullmatch(name.lower())
    if not match:
        return None
    return _SPLITS[match[1] or match[4]], match[2] or match[3]


def result_evidence(
    experiment: Mapping[str, Any], validation: Mapping[str, Any]
) -> ResultEvidence | None:
    # Each lane may use its own split and denominator. Never merge them by alias.
    if experiment.get("lane_outputs") or validation.get("lane_outputs"):
        return None
    metrics = experiment.get("metrics")
    report = experiment.get("sandbox_report") or {}
    values: dict[tuple[str, str], str] = {}
    seen = set()
    if (isinstance(metrics, Mapping) and isinstance(report, Mapping)
            and report.get("status") in (None, "passed")):
        ambiguous = set()
        for name, raw in metrics.items():
            key = _key(str(name).strip())
            if not key:
                # Another model or fold makes an unqualified split ambiguous.
                words = re.split(r"[._/-]", str(name).lower())
                if any(word in _SPLITS for word in words):
                    ambiguous.update(words)
                continue
            if key in seen:
                values.pop(key, None)
                continue
            seen.add(key)
            if type(raw) in (int, float) and re.fullmatch(r"-?\d{1,16}(?:\.\d{1,16})?", str(raw)):
                values[key] = str(raw)
        values = {key: v for key, v in values.items() if key[1] not in ambiguous}
    correction = ""
    counts = None
    recalculation_only = False
    point_outcome = False
    classification = None
    verified_summary = ""
    lower_wait = False
    wait_comparison = False
    wait_readout = None
    positive_mae_days = None
    forecast_mae_only = False
    forecast_spans = None
    weight_swap = False
    rank_overlap = None
    rank_leader = None
    rank_comparison = None
    text_fields = None
    checked_metrics: tuple[str, ...] = ()
    classification_feature = ""
    ranges = {}
    checks = validation.get("robustness")
    if isinstance(checks, Mapping):
        counts = _recorded_counts(validation, checks)
        if any(not row["passed"] for _, row in current_check_rows(validation)):
            correction = ("本轮一致性检查中有未通过的项目" if raw_recalculation(validation)
                          else "本轮稳健性检验中有未通过的项目")
        elif checks.get("executed") is False and not checks.get("checks"):
            correction = "本轮未执行稳健性检验"
        elif counts and (verified := checked_calculation(experiment, checks)):
            # A perturbation or a sensitivity run may be described elsewhere.
            # Only the registered reproduction checks are in scope here.
            recalculation_only = True
            checked_metrics = tuple(verified["spec"]["metrics"])
            weight_swap = verified["method"] == "weighted_ranks"
            if weight_swap and len(checked_metrics) == 2:
                rank_comparison = rank_agreement(verified)
                text_fields = rank_text_fields(verified)
                top = verified["spec"].get("top")
                overlap = verified["metrics"][checked_metrics[1]]
                if (type(top) is int and type(overlap) in (int, float)
                        and 0 <= overlap <= top and int(overlap) == overlap):
                    rank_overlap = top, int(overlap)
                    leaders = verified.get("selected_ids") or []
                    if isinstance(leaders, list) and len(leaders) == 1:
                        rank_leader = str(leaders[0]), str(verified["metrics"][checked_metrics[0]])
            point_outcome = (verified.get("method") == "majority"
                             and verified["spec"].get("point_outcome") is True)
            classification = classification_counts(verified)
            lower_wait = _lower_wait_with_one_more_station(verified)
            wait_comparison = verified["method"] == "fifo"
            if lower_wait and verified["spec"].get("time_unit") in ("秒", "分钟", "小时"):
                wait_readout = _WaitReadout(
                    verified["rows"], verified["spec"]["time_unit"],
                    {n: Decimal(str(verified["metrics"][k]))
                     for n, k in zip(verified["spec"]["servers"], checked_metrics, strict=True)},
                )
            if verified["method"] == "rolling":
                keys = verified["spec"]["metrics"]
                forecast_spans = verified["spec"]["size"], verified["spec"]["window"]
                forecast_mae_only = len(keys) == 2
                if len(keys) == 2 and all(verified["metrics"][key] > 0 for key in keys):
                    positive_mae_days = verified["spec"]["size"]
            verified_summary = summary_table(verified)
            if classification:
                classification_feature = verified["spec"]["fields"][1]
            ranges = _raw_ranges(verified, experiment, checks)
            correction = f"本轮独立复算的 {counts[0]} 项一致性检查均通过"
    reproduced = reproduced_metrics(experiment)
    if not (values or correction or counts or reproduced):
        return None
    # A warning about missing screening is not an observation of any outlier.
    # If a later test mentions outliers, leave reconciliation to semantic review.
    outliers_unresolved = (
        recalculation_only
        and any(_MISSING_SCREEN.search(n) for n in provisional_cautions(validation))
        and not any(re.search(r"异常值|离群|极端值|outlier",
                              _NO_SCREEN.sub("", str(row.get(k, ""))), re.I)
                    for _, row in current_check_rows(validation)
                    for k in ("name", "detail"))
    )
    return ResultEvidence(
        values, correction, counts, reproduced, recalculation_only, outliers_unresolved, ranges,
        point_outcome=point_outcome, classification=classification,
        verified_summary=verified_summary,
        lower_wait_with_one_more_station=lower_wait,
        positive_mae_days=positive_mae_days, forecast_mae_only=forecast_mae_only,
        weight_swap=weight_swap, checked_metrics=checked_metrics,
        rank_overlap=rank_overlap, rank_leader=rank_leader, rank_comparison=rank_comparison,
        text_fields=text_fields,
        classification_feature=classification_feature, forecast_spans=forecast_spans,
        wait_comparison=wait_comparison, wait_readout=wait_readout,
    )


def _copied_value(match: re.Match[str], evidence: ResultEvidence) -> str | None:
    if match["key"]:
        key = _key(match["key"])
    else:
        name = match["metric"].lower()
        key = match["split"], _NAMES.get(name, name)
    if not key or key not in evidence.values:
        return None
    recorded = evidence.values[key]
    printed = Decimal(match["value"].replace("−", "-"))
    # A legitimate lower-precision rendering may equal a different split exactly.
    if _rounded(recorded, match["value"]):
        return None
    # Do not guess what an unrecognized number means or convert percentages.
    if any(metric == key[1] and Decimal(value) == printed
           for (_, metric), value in evidence.values.items()):
        return recorded
    return None


_BASELINE_FREQUENCIES = re.compile(
    r"全局(?:多数)?基线(?:模型)?将(?:全部|所有)测试记录预测为类别([12])[，,]"
    r"(?:因此)?预测结果(?:集)?中类别1的频数为([0-9]{1,5})[，,]类别2为([0-9]{1,5})"
)
_MATRIX_HITS = re.compile(
    r"混淆矩阵显示[，,]?(?:分组模型|按发球方计票的模型)命中\s*([0-9]{1,5})\s*条[，,]"
    r"全局(?:基线)?模型命中\s*([0-9]{1,5})\s*条"
)
_MATRIX_LOCATION = re.compile(
    r"(?:混淆矩阵如表 *1 *所示|表 *1 *(?:展示|给出|列出)(?:了)?"
    r"(?:(?:按 *(?P<field>\w{1,64}) *)?分组计票的)?混淆矩阵)"
    r"，行(?P<axis>对应|表示)(?P<row>真实|预测)类别，列(?P=axis)(?P<col>真实|预测)类别"
)
# A writer may read both rows left-to-right as hit, miss. For class 2
# those labels are reversed. Require the full two rows and the diagonal.
_POINT_ROWS = re.compile(
    r"该矩阵显示，按发球方分组预测的模型在测试集中共命中([0-9]{1,6})条记录，"
    r"其中真实类别为1的记录有([0-9]{1,6})条被正确预测为1，([0-9]{1,6})条被错误预测为2；"
    r"真实类别为2的记录有([0-9]{1,6})条被正确预测为2，([0-9]{1,6})条被错误预测为1"
)
_WAIT_SIGNIFICANCE = re.compile(
    r"平均等待时间(?:可|能|能够)?显著(?:减少|降低|下降|缩短)"
    r"|显著(?:减少|降低|缩短)(?:了)?(?:旅客|顾客|客户)?(?:的)?平均等待时间"
)
_WAIT_INFERENCE = re.compile(
    r"(?:(?:实验|模拟)?结果(?:表明|显示)[，,]|(?:此|这一)差异表明[，,]?)?"
    r"(?:在(?:本次|当前)(?:数据|模拟)条件下[，,])?"
    r"(?:增设一个服务台|增加(?:一个服务台|服务台数量))(?:可|能|能够)?显著(?:缩短|降低)"
    r"(?:旅客|顾客|客户)?平均等待时间"
    r"(?:[，,](?:提升|提高)(?:服务|系统|运行|安检|排队)效率)?"
)


_MEAN_WAIT = (
    r"(单|双|[1-9]\d?个)服务台(?:的)?平均等待时间为"
    r"([0-9]{1,16}(?:\.[0-9]{1,12})?)(秒|分钟|小时)"
)
_WAIT_MEANS_INFERENCE = re.compile(
    r"(?:(?:实验|模拟)?结果(?:表明|显示)[，,])?"
    r"(?:在([1-9]\d{0,5})组(?:旅客)?到达与服务记录(?:的)?条件下[，,])?"
    + _MEAN_WAIT + r"[，,]" + _MEAN_WAIT
    + r"[，,](?:表明|说明|证明)增加服务台(?:数量)?(?:可|能|可以)?"
    r"显著(?:降低|缩短)(?:旅客)?平均等待时间"
)


def _measured_wait_scope(claim: str, evidence: _WaitReadout) -> str | None:
    """Retain both reported measurements verbatim, narrowing only the causal tail."""
    if "显著" not in claim or re.search(r"(?<=[0-9.])\s+(?=[0-9.])", claim):
        return None
    match = _WAIT_MEANS_INFERENCE.fullmatch("".join(claim.split()))
    if not match or (match[1] and int(match[1]) != evidence.rows):
        return None
    observed = set()
    for pos in (2, 5):
        label = match[pos]
        count = int(label[:-1]) if label.endswith("个") else {"单": 1, "双": 2}[label]
        if (match[pos + 2] != evidence.unit
                or Decimal(match[pos + 1]) != evidence.means.get(count)):
            return None
        observed.add(count)
    if observed != evidence.means.keys():
        return None
    end = max(claim.rfind("，"), claim.rfind(","))
    return (claim[:end] + "。本次模拟中，服务台较多时平均等待时间较短。"
            "仅凭两组均值不能判定统计显著性")


_PREDICTION_REPLAY = re.compile(
    r"(?:具体而言[，,])?交付表(?:`results\.csv`|results\.csv)?(?:中|的)?"
    r"(?P<days>[1-9]\d{0,5})行数据与原始记录独立复算一致[，,]"
    r"(?:各列|两种)?预测值与(?:实际值|实测值)(?:均|完全)?(?:无偏差|无误差|相同|一致)"
    r"(?:[，,]误差指标(?:亦|也)?与报告值相符)?"
)


_METRIC_EQUALITY = re.compile(
    r"\s*\\text\{(?P<key>[a-zA-Z][a-zA-Z0-9_]{1,79})\}\s*=\s*"
    r"(?P<value>-?\d{1,18}(?:\.\d{1,18})?)\s*"
)


def _metric_text(line: str, reproduced: Mapping[str, str]) -> str:
    """Escape literal underscores in independently reproduced inline equalities only."""
    if ("_" not in line or r"\text{" not in line or r"\$" in line or "$$" in line
            or "``" in line or r"\`" in line or line.count("`") % 2):
        return line
    runs = line.split("`")
    for i in range(0, len(runs), 2):
        parts = runs[i].split("$")
        if len(parts) % 2 == 0:
            return line
        for j in range(1, len(parts), 2):
            m = _METRIC_EQUALITY.fullmatch(parts[j])
            if m and "_" in m["key"] and reproduced.get(m["key"]) == m["value"]:
                parts[j] = parts[j].replace("_", r"\_")
        runs[i] = "$".join(parts)
    return "`".join(runs)


_BRACKET_NUMBER = r"[+-]?\d{1,18}(?:\.\d{1,18})?%?"
_NUMERIC_BRACKET = re.compile(
    rf"(?<![!\\\]])\[\s*{_BRACKET_NUMBER}(?:\s*[,，、]\s*{_BRACKET_NUMBER}){{0,9}}"
    r"\s*\](?!\s*[(\[:])"
)


def _numeric_context(line: str) -> bool:
    """Only plain intervals and citation numbers can safely abut a prose claim."""
    if any(c in line for c in '$|§“”「」‘’"<>'):
        return False
    remainder = _NUMERIC_BRACKET.sub("", line)
    if "[" in remainder or "]" in remainder:
        return False
    return "`" not in re.sub(r"`[A-Za-z][A-Za-z0-9_.-]{0,100}`", "", remainder)


def _audit_sentences(line: str) -> list[str]:
    """Read plain assertions beside citations or quoted names without editing the line."""
    if (line.lstrip().startswith((">", "#", "![")) or line.startswith(("    ", "\t"))
            or not _numeric_context(re.sub("[“”「」]", "", line))):
        return []
    # A full stop inside a quotation is not a sentence boundary in the
    # author's prose. Leave nested or unbalanced quotations to full review.
    masked = re.sub(r"“[^“”「」\n]*”|「[^“”「」\n]*」", "§", line)
    if re.search("[“”「」]", masked):
        return []
    pieces = re.split(r"([。；;！？?])", masked)
    return [
        pieces[i] for i in range(0, len(pieces), 2)
        if "§" not in pieces[i] and (i + 1 == len(pieces) or pieces[i + 1] not in ("?", "？"))
    ]


def _isolated_inline_math(line: str) -> bool:
    """Allow checking adjacent sentences only when splitting cannot enter a formula."""
    if any(marker in line for marker in ("$$", r"\$", "`", r"\(", r"\[", r"\)", r"\]")):
        return False
    parts = line.split("$")
    return len(parts) % 2 == 1 and all(
        body.strip() and not re.search(r"[。；;！？?]", body) for body in parts[1::2]
    )


_RANK_ASSURANCE = re.compile(
    r"(?:可见[，,])?"
    r"(?:主方案中[，,](?:球员|选手|对象)?(?P<leader>[A-Za-z0-9_.-]{1,80})"
    r"以综合得分(?P<score>\d{1,16}(?:\.\d{1,16})?)位居首位[，,])?"
    r"(?:两次(?:排名|评分)中[，,]?|两(?:次|种)(?:不同)?权重方案下)"
    r"前(?P<top>[一二两三四五六七八九十]|[1-9]\d{0,5})名(?:球员|选手|对象|成员)?"
    r"(?:完全一致|的?重合(?:人)?数为(?P<count>\d{1,6}))"
    r"[，,](?:表明|说明|证明)(?:该)?模型对权重(?:变化|变动)具有较高的?稳健性"
)


def _rank_scope(claim: str, evidence: ResultEvidence) -> str | None:
    """Narrow only a complete, checked overlap comparison, never a qualified claim."""
    if not evidence.rank_overlap or "稳健性" not in claim:
        return None
    match = _RANK_ASSURANCE.fullmatch("".join(claim.split()))
    if not match:
        return None
    if match["leader"] and (
        not evidence.rank_leader or match["leader"] != evidence.rank_leader[0]
        or match["leader"] not in claim or match["score"] not in claim
        or Decimal(match["score"]) != Decimal(evidence.rank_leader[1])
    ):
        return None
    top, common = evidence.rank_overlap
    labels = {str(top)}
    if 1 <= top <= 10:
        labels.add("一二三四五六七八九十"[top - 1])
    if match["top"].replace("两", "二") not in labels or int(match["count"] or top) != common:
        return None
    # Keep the author's count and precision. Equal membership does not imply equal ranks.
    split = max(claim.rfind("，"), claim.rfind(","))
    comparison = claim[:split].removesuffix("完全一致")
    if comparison != claim[:split]:
        if agreement := evidence.rank_comparison:
            if (agreement.cutoff, agreement.common) != (top, common):
                return None
            # A list can be identical as a set, yet in a different order.
            if agreement.same_top != common:
                return comparison + "相同，但名次顺序有变化"
        return comparison + "相同，仅凭成员重合不能判断其他权重下的结果"
    return comparison + "，这一比较只反映本次交换权重前后的成员重合情况"


def rank_validation_summary(text: str, comparison: RankAgreement) -> str:
    """Bound an unconditional reviewer statement without altering counts or caveats."""
    if not comparison.changed or re.search(r"[“”「」\x22\x60]|是否|如果|不能|假设|并非", text):
        return text
    # Restrict compound sentences to the familiar calculation / results
    # structure. A conditional or reported statement is not a direct claim.
    parts = re.split(r"([。；\n])", text)
    for i in range(0, len(parts), 2):
        clauses = parts[i].split("，")
        if len(clauses) != 1 and not re.match(r"(?:本次)?实验(?:严格)?按", clauses[0]):
            continue
        for j, clause in enumerate(clauses):
            if IDENTICAL_RANKS.fullmatch(clause.strip()):
                clauses[j] = comparison.describe().rstrip("。")
        parts[i] = "，".join(clauses)
    return "".join(parts)


_REPLAY_STABILITY = re.compile(
    r"(?:本次|本轮)?模型(?:的)?(?:稳健性良好|稳定性良好|运行稳定(?:、结果可信)?)"
)


def replay_validation_summary(text: str, evidence: ResultEvidence) -> str:
    """Keep the measured comparison and caveats when delimiting a replay-only claim."""
    if evidence.rank_comparison:
        text = rank_validation_summary(text, evidence.rank_comparison)
    if not (evidence.recalculation_only and evidence.counts and evidence.counts[0] > 0
            and evidence.counts == (evidence.counts[0], evidence.counts[0], 0)):
        return text
    # A quoted or conditional statement may span several sentences. Leave it intact.
    if re.search(r"[“”「」\x22\x60]|是否|如果|若|并非|不代表|尚不能|不足以|未必", text):
        return text
    parts = re.split(r"([。；\n])", text)
    for i in range(0, len(parts), 2):
        claim = parts[i].strip()
        first, sep, rest = claim.partition("，")
        if (not re.search(r"[？?！!]", claim) and _REPLAY_STABILITY.fullmatch(first)
                and (not sep or rest.startswith(("但需", "但仍")))):
            parts[i] = parts[i].replace(claim, REPLAY_LIMIT + sep + rest)
        elif (match := re.fullmatch(
            r"(?P<facts>[^？?！!]{1,256}，(?:与脚本输出一致|与独立复算结果一致))，"
            r"(?:表明|说明|证明)模型运行稳定、结果可信", claim,
        )) and not re.search(
            r"不|未|可能|假设|建议|应当|或许|认为|声称|要求|依赖|扰动|重采样", claim,
        ):
            parts[i] = parts[i].replace(claim, match["facts"] + "。" + REPLAY_LIMIT)
    return "".join(parts)


def review_results(
    text: str, evidence: ResultEvidence, *, audit_gaps: bool = False,
) -> tuple[str, list[str]]:
    """Only edit entire factual sentences. Leave prose with qualifiers for semantic review."""
    issues: list[str] = []
    has_matrix = bool(evidence.classification and evidence.has_summary(text)
                      and text.count("表 1 计算结果") == 1)

    def sentence(original: str, *, fields_only: bool, read_only: bool = False) -> str:
        claim = original.strip()
        if not claim or len(claim) > 512:
            return original
        if audit_gaps and (mismatch := forecast_span_issue(claim, evidence.forecast_spans)):
            issues.append(f"“{claim[:110]}”的预测范围需要核对。{mismatch}")
            return original
        if evidence.text_fields and (roles := numeric_role_issue(claim, evidence.text_fields)):
            if not read_only and (match := re.fullmatch(
                r"(?P<prefix>(?:此外，)?(?:原表中未发现空白或重复记录，)?)"
                r"所有字段均非空且可解析为数值(?:，进一步验证了数据质量)?", claim,
            )):
                key, x, y = evidence.text_fields
                issues.append(roles)
                return original.replace(
                    claim,
                    match["prefix"] + f"`{key}` 为标识，`{x}` 和 `{y}` 按数值读取并用于评分",
                )
            if audit_gaps:
                issues.append(f"“{claim[:110]}”与编号列冲突。{roles}")
            return original
        if audit_gaps and evidence.counts and (named := named_replay_summary(claim)):
            keys, total = named
            unknown = set(keys).difference(evidence.checked_metrics)
            if (evidence.counts != (total, total, 0) or len(set(keys)) != len(keys)
                    or (evidence.checked_metrics and unknown)):
                issues.append(
                    f"“{claim[:110]}”与本轮检验明细不符。请核对逐项复算的指标名、通过数与检查总数。"
                )
            return original
        if audit_gaps and evidence.outliers_unresolved and _untested_extremes(claim):
            issues.append(
                f"“{claim[:110]}”缺少离群判据和相应检验。可保留有来源的极值，"
                "不可仅凭极值或独立复算排除异常及其影响。"
            )
            return original
        if audit_gaps and evidence.recalculation_only and (problem := quality_claim_problem(claim)):
            issues.append(f"“{claim[:110]}”超出已核对的范围。{problem}")
            return original
        if evidence.rank_comparison and evidence.rank_comparison.changed:
            if not read_only and IDENTICAL_RANKS.fullmatch(claim):
                issues.append("两套排序有名次变化，已分别核对前列成员、前列名次和全表名次。")
                return original.replace(claim, evidence.rank_comparison.describe().rstrip("。"))
            if audit_gaps and (problem := rank_equivalence_problem(claim)):
                issues.append(f"“{claim[:110]}”与复算明细冲突。{problem}")
                return original
        if not read_only and (bounded := _rank_scope(claim, evidence)):
            issues.append("前列成员重合只描述本次权重交换，不能证明对其他权重也稳健。")
            return original.replace(claim, bounded)
        if (audit_gaps and (evidence.forecast_mae_only or evidence.weight_swap)
                and unsupported_model_stability(claim)):
            if evidence.weight_swap:
                issues.append(
                    f"“{claim[:110]}”超出本次权重互换的实测范围。"
                    "重合人数可以说明两组成员的交集大小，不能证明模型对其他权重也稳健。"
                )
                return original
            issues.append(
                f"“{claim[:110]}”缺少误差波动或扰动检验的证据。平均绝对误差衡量平均误差幅度，"
                "复算一致只能说明计算可复现，两者都不能证明预测更稳定。"
            )
            return original
        if audit_gaps and evidence.classification and unsupported_feature_strength(claim):
            issues.append(
                f"“{claim[:110]}”超出两项准确率和混淆矩阵的证据范围。"
                "请只比较本次留出组的表现，另句交代未测量特征依赖强度。"
            )
            return original
        if (audit_gaps and evidence.recalculation_only
                and not (evidence.wait_comparison and _WAIT_SIGNIFICANCE.search(claim))
                and (problem := calculation_prose_problem(
                    claim, weight_swap=evidence.weight_swap,
                    forecast_mae_only=evidence.forecast_mae_only,
                ))):
            issues.append(f"“{claim[:110]}”超出本轮复算的证据范围。{problem}")
            return original
        if read_only:
            return original
        match = _range_statement(claim, evidence.raw_ranges)
        if match and match["phase"] == "后":
            scaled = claim[:match.start("phase")] + "前" + claim[match.end("phase"):]
            issues.append("原表极差误写为归一化后的极差，已按两个字段的独立复算记录核对。")
            return original.replace(claim, scaled)
        if (evidence.positive_mae_days
                and (forecast := _PREDICTION_REPLAY.fullmatch("".join(claim.split())))
                and int(forecast["days"]) == evidence.positive_mae_days):
            # Positive MAE rules out perfect predictions, not zero signed bias.
            issues.append("交付表与复算一致，不能由此推断预测值等于实测值。")
            return original.replace(claim, (
                f"交付表的 {evidence.positive_mae_days} 行记录和汇总指标与独立复算一致。"
                "两种方法在测试期的平均绝对误差均大于零"
            ))
        if fields_only:
            return original
        if evidence.recalculation_only and evidence.counts and evidence.counts[2] == 0:
            # The delivered CSV need not contain any aggregate metric. Each
            # channel is compared to an independent result, not to the other.
            if evidence.checked_metrics and _TABLE_AS_REFERENCE.fullmatch(claim):
                issues.append("已按复算记录区分交付表核对与汇总指标核对。")
                return original.replace(claim, REPLAY_OUTPUTS)
            if rerun := _RERUN_AS_CERTAINTY.fullmatch(claim):
                if int(rerun[1] or rerun[2]) == evidence.counts[0] and evidence.check_correction:
                    issues.append("检查项数来自独立复算。复算一致不能保证实现没有偏差。")
                    return original.replace(claim, evidence.check_correction)
                if audit_gaps:
                    issues.append(f"“{claim}”未区分复跑与逐项检查，请查验检查总数及结论范围。")
                return original
        if evidence.wait_readout and (
            narrowed_wait := _measured_wait_scope(claim, evidence.wait_readout)
        ):
            issues.append("保留已核对的等待时间均值，不能据此推断统计显著性。")
            return original.replace(claim, narrowed_wait)
        if evidence.lower_wait_with_one_more_station and _WAIT_INFERENCE.fullmatch(claim):
            issues.append("两种配置的平均等待时间可直接比较，复算未证明统计显著性。")
            return original.replace(claim, (
                "本次模拟中，增加一个服务台后平均等待时间较短。"
                "仅凭这两组均值不能判定差异具有统计显著性"
            ))
        if audit_gaps and evidence.wait_comparison and any(
            _WAIT_SIGNIFICANCE.search(part)
            and not re.search(
                r"无法|不能|难以|不足以|是否|未能|假设|不代表|不意味|尚待|"
                r"未(?:证明|验证|检验)|(?:尚无|没有|缺乏)(?:充分)?证据", part,
            )
            for part in re.split(r"[，,]", claim)
        ):
            issues.append(
                f"“{claim[:110]}”缺少显著性检验。请按实测配置和单位陈述平均等待时间，"
                "不能把一次模拟的均值差异解释为统计显著。"
            )
            return original
        if evidence.classification:
            counts = evidence.classification
            hits = _MATRIX_HITS.fullmatch(claim)
            if (hits and (int(hits[2]), int(hits[1])) == counts.correct
                    and ("发球方" not in claim or evidence.point_outcome)):
                issues.append("矩阵只对应分组预测，已将全局基线命中数另行说明。")
                return original.replace(claim, (
                    f"分组模型的混淆矩阵对角线合计为 {counts.correct[1]} 条。"
                    f"另按全局基线计票，命中 {counts.correct[0]} 条"
                ))
            frequencies = _BASELINE_FREQUENCIES.fullmatch("".join(claim.split()))
            if (frequencies and int(frequencies[1]) == counts.baseline
                    and (int(frequencies[2]), int(frequencies[3])) == counts.actual
                    and min(counts.actual) > 0):
                # Only the interpretation is wrong. Retain the exact measured
                # counts and never infer a different model or a new split.
                issues.append("全局基线只预测一个类别，已将各行合计标为真实类别频数。")
                message = (
                    f"全局基线对所有测试记录均预测为类别 {counts.baseline}。"
                    "测试集中真实类别 1 和 2 的记录数分别为 "
                    f"{counts.actual[0]} 和 {counts.actual[1]}"
                )
                return original.replace(claim, message)
            if has_matrix and (location := _MATRIX_LOCATION.fullmatch(claim)):
                field_name = location["field"]
                if ((location["row"], location["col"]) != ("真实", "预测")
                        or (field_name and field_name != evidence.classification_feature)):
                    if audit_gaps:
                        issues.append("请对照本轮混淆矩阵核查分组字段和真实、预测类别的行列方向。")
                    return original
                feature = f"按 {field_name} " if field_name else ""
                issues.append("表 1 汇总两项准确率，混淆矩阵在表后单独列出。")
                return original.replace(
                    claim, f"{feature}分组计票的混淆矩阵列于表 1 之后，"
                    "行表示真实类别，列表示预测类别",
                )
        if evidence.point_outcome and _MATCH_PREDICTION.fullmatch(claim):
            issues.append("按比赛划分训练和测试记录，预测单位为每一分。")
            return original.replace("预测每场比赛的", "预测每一分的")
        # An exact all-pass claim can be reported with the observed counts.
        # Never infer an unrecorded rate from a rounded 100% or a subgroup.
        if (evidence.counts and evidence.counts[2] == 0 and re.fullmatch(
            r"(?:各组统计结果均通过独立复算验证一致，)?一致性检查通过率(?:为)?\s*100[%％]", claim
        )):
            total = evidence.counts[0]
            revised = f"本轮检验共 {total} 项，通过 {total} 项，未通过 0 项"
            issues.append(f"按本轮完整检验明细报告“{revised}”，避免另造百分比。")
            return original.replace(claim, revised)
        if (evidence.counts and (reported := check_summary_counts(claim))
                and (reported != evidence.counts or "表明统计过程" in "".join(claim.split())
                     or "未发现计算或分组错误" in "".join(claim.split()))):
            total, passed, failed = evidence.counts
            revised = f"本轮检验共 {total} 项，通过 {passed} 项，未通过 {failed} 项"
            issues.append(f"请按本轮检验明细报告“{revised}”，不能据此排除处理偏差。")
            return original.replace(claim, revised)
        if evidence.check_correction and _ALL_PASSED.fullmatch(claim):
            issues.append(f"“{claim}”与本轮记录不符。{evidence.check_correction}。")
            return original.replace(claim, evidence.check_correction)
        if evidence.recalculation_only and _REPLAY_AS_ROBUSTNESS.fullmatch(claim):
            issues.append(f"“{claim}”超出本轮复算范围。{REPLAY_LIMIT}。")
            return original.replace(claim, REPLAY_LIMIT)
        if evidence.recalculation_only and _REPLAY_GUARANTEE.fullmatch(claim):
            revised = "交付表和汇总指标在规定精度下与独立复算结果一致"
            issues.append(f"“{claim}”超出本轮复算范围。{revised}。")
            return original.replace(claim, revised)
        if evidence.recalculation_only and (limited := _REPLAY_WITH_LIMIT.fullmatch(claim)):
            revised = _AGREEMENT + limited["limit"]
            issues.append("已按复算记录说明一致性，保留方法局限。")
            return original.replace(claim, revised)
        if evidence.outliers_unresolved and (assurance := _OUTLIER_ASSURANCE.fullmatch(claim)):
            revised = (assurance["prefix"] or "") + "现有复算记录不足以排除异常值"
            issues.append(f"“{claim}”未保留初评中关于异常值检测的疑点。{revised}。")
            return original.replace(claim, revised)
        parts = re.split(r"([，,])", original)
        # A number appearing somewhere in the ledger is insufficient. Reconcile
        # the exact key and value together, never a substring or guessed alias.
        if evidence.reproduced:
            assignments = [_NAMED_VALUE.fullmatch(part.strip()) for part in parts[::2]]
            if all(m and m["key"] in evidence.reproduced for m in assignments):
                for i, m in enumerate(assignments):
                    if not m:
                        continue
                    actual = evidence.reproduced[m["key"]]
                    if not _rounded(actual, m["value"]):
                        corrected = m[0][:m.start("value")] + actual
                        issues.append(f"“{m[0]}”与实验及复跑记录不符，应为“{corrected}”。")
                        parts[2 * i] = parts[2 * i].replace(m[0], corrected)
                return "".join(parts)
        matches = [_VALUE.fullmatch(part.strip()) for part in parts[::2]]
        if not all(matches):
            return original
        for index, match in enumerate(matches):
            if match and (value := _copied_value(match, evidence)):
                revised = match[0][:match.start("value")] + value
                issues.append(f"“{match[0]}”引用了其他数据集的值。本轮记录为“{revised}”。")
                parts[index * 2] = parts[index * 2].replace(match[0], revised)
        return "".join(parts)

    lines = []
    fence = ""
    end_marker = ""
    tally_seen = False
    all_passed = bool(evidence.recalculation_only and evidence.counts and not evidence.counts[2])
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if not fence and not end_marker and stripped.startswith("#"):
            tally_seen = False
        if fence:
            if stripped.startswith(fence) and set(stripped.strip()) == {fence[0]}:
                fence = ""
        elif end_marker:
            if end_marker in stripped:
                end_marker = ""
        elif marker := re.match(r"(```+|~~~+)", stripped):
            fence = marker[0]
        elif stripped.startswith(("$$", r"\[")):
            end = "$$" if stripped.startswith("$$") else r"\]"
            if end not in stripped[2:]:
                end_marker = end
        elif "“" in line or "「" in line or (audit_gaps and "[" in line):
            if line.rfind("“") > line.rfind("”"):
                end_marker = "”"
            elif line.rfind("「") > line.rfind("」"):
                end_marker = "」"
            elif audit_gaps:
                for unquoted in _audit_sentences(line):
                    sentence(unquoted, fields_only=True, read_only=True)
        elif (not stripped.startswith((">", "#", "!["))
              and not line.startswith(("    ", "\t"))
              and not any(c in line for c in '|"§“”「」‘’[]<>')):
            if "$" in line:
                escaped = _metric_text(line, evidence.reproduced) if evidence.reproduced else line
                if escaped != line:
                    issues.append("行内公式中的指标名含未转义的下划线，已按原字段名排版。")
                    line, stripped = escaped, escaped.lstrip()
                if not _isolated_inline_math(line):
                    lines.append(line)
                    continue
            fields_only = "`" in line
            numeric_literals = False
            if fields_only:
                fields = line.replace("`results.csv`", "") if evidence.positive_mae_days else line
                remaining = re.sub(r"`[A-Za-z][A-Za-z0-9_.-]{0,100}`", "", fields)
                numeric_literals = "`" in remaining
                # A scalar in inline code should not mask a later sentence.
                # Keep the literal's own sentence and arbitrary code untouched.
                if (not (evidence.raw_ranges or all_passed or (audit_gaps and evidence.counts))
                        or "`" in re.sub(r"`[-+]?\d{1,16}(?:\.\d{1,16})?%?`", "", remaining)):
                    lines.append(line)
                    continue
            if (has_matrix and evidence.point_outcome and evidence.classification
                    and not fields_only and stripped.startswith("该矩阵显示")):
                pair, stop, tail = stripped.partition("。")
                rows = _POINT_ROWS.fullmatch("".join(pair.split())) if stop else None
                counts = evidence.classification
                a, b, c, d = counts.matrix
                if (rows and c != d and (not tail.strip() or tail.startswith("全局基线"))
                        and tuple(map(int, rows.groups())) == (counts.correct[1], a, b, c, d)):
                    issues.append("逐行复述把第二类的命中与错分颠倒，已按真实类别和预测类别核对。")
                    line = line[:len(line) - len(stripped)] + (
                        f"按发球方分组预测时，真实类别为 1 的记录中有 {a} 条命中、{b} 条错分，"
                        f"真实类别为 2 的记录中有 {d} 条命中、{c} 条错分。"
                    ) + tail
            pieces = re.split(r"([。；;！？?])", line)
            after_tally = False
            for i in range(0, len(pieces), 2):
                if "$" in pieces[i]:
                    after_tally = False
                    continue
                if numeric_literals and "`" in pieces[i]:
                    if audit_gaps and (i + 1 == len(pieces) or pieces[i + 1] not in ("?", "？")):
                        sentence(pieces[i], fields_only=True, read_only=True)
                    after_tally = False
                    continue
                if i + 1 == len(pieces) or pieces[i + 1] not in ("?", "？"):
                    pieces[i] = sentence(pieces[i], fields_only="`" in pieces[i])
                if not all_passed or i + 1 == len(pieces) or pieces[i + 1] != "。":
                    after_tally = False
                    continue
                # Some older prompts placed workflow instructions immediately
                # after a count. Remove only this exact echo and duplicate
                # standalone totals, never a qualified assertion or a failure.
                claim = pieces[i].strip()
                if after_tally and claim in ("未通过项：无", "本轮汇总优先于实验阶段旧检查数量"):
                    issues.append("已移除检验计数后重复的空列表或内部提示。")
                    pieces[i] = pieces[i + 1] = ""
                    continue
                after_tally = (
                    check_summary_counts(claim) == evidence.counts
                    and not re.search(r"表明|计算或分组错误", "".join(claim.split()))
                )
                if after_tally:
                    if tally_seen:
                        issues.append("同一章已报告本轮完整的检验计数。")
                        pieces[i] = pieces[i + 1] = ""
                    tally_seen = True
            line = "".join(pieces)
        lines.append(line)
    return "".join(lines), issues
