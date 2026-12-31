"""Ground claims about verified assumptions in the selected plan and current checks."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .frozen_numbers import current_check_rows


@dataclass(frozen=True)
class AssumptionGap:
    premise: str
    scope: str


def _only_missing_evidence(key: str, premise: str, scope: str) -> bool:
    # A reportable scope can also cite measurements (e.g. a row count) or
    # another check. In that case retain the entire statement for table review.
    prefix = f"假设 {key}：{premise}"
    if len(scope) > 512 or not scope.startswith(prefix) or len(scope.splitlines()) != 1:
        return False
    reason = scope[len(prefix):]
    if not re.fullmatch(
        r"缺少对[\u4e00-\u9fffA-Za-z0-9_]{1,80}，无法确认是否[\u4e00-\u9fffA-Za-z0-9_]{1,80}。",
        reason,
    ):
        return False
    if re.search(r"实测|相比|高于|低于|超过|达到|等于|优于|劣于|已通过|已验证", scope):
        return False
    # A window length already in the premise is a qualifier, not a new result.
    windows = set(re.findall(r"(?<![\d.])\d+[天日]", premise))
    return set(re.findall(r"\d+[天日]?", reason)) <= windows


def reviewed_gaps(
    validation: Mapping[str, Any], reviewed: Sequence[Mapping[str, str]], *,
    plan_text: str, summary_text: str,
) -> dict[str, AssumptionGap]:
    """Bind an untested premise to the current review, never to an old summary alone."""
    checks = current_check_rows(validation)
    report = validation.get("robustness") or {}
    if (not reviewed or not checks or report.get("limitations") != reviewed
            or len(checks) != len(report["checks"])):
        return {}
    coverage = [row for row in report.get("assumption_coverage") or ()
                if isinstance(row, Mapping) and isinstance(row.get("id"), str)]
    counts = Counter(row["id"] for row in coverage)
    scopes = {item["id"]: item["scope"] for item in reviewed if item["kind"] == "evidence_gap"}
    missing = report.get("unverified_assumptions") or {}
    if not isinstance(missing, Mapping) or len({item["id"] for item in reviewed}) != len(reviewed):
        return {}
    result = {}
    for row in coverage:
        key, premise = row["id"], str(row.get("text") or "").strip()
        scope = scopes.get(f"assumption:{key}", "")
        if (not re.fullmatch(r"[A-Za-z]\w{0,31}", key) or counts[key] != 1 or not premise
                or row.get("status") != "to_verify" or row.get("passed", False) is not None
                or row.get("check_ids") != [] or not str(missing.get(key) or "").strip()
                or any(check.get("assumption_id") == key for _, check in checks)
                or not _only_missing_evidence(key, premise, scope)
                or f"{key}「{premise}」缺少完整的逐项检验依据" not in summary_text
                or scope.rstrip("。；") not in summary_text):
            continue
        rows = [line for line in plan_text.splitlines() if line.startswith(f"- {key}【")]
        if (len(rows) != 1 or not rows[0].startswith(f"- {key}【待检验｜")
                or rows[0].partition("】")[2].partition("（依据：")[0] != premise):
            continue
        result[key] = AssumptionGap(premise, scope)
    return result


def gap_lines(text: str, gaps: Mapping[str, AssumptionGap]) -> dict[int, AssumptionGap]:
    """Recognize exact reviewed disclosures or their standalone bullets under a negative lead-in."""
    if not gaps:
        return {}
    result = {}
    in_list = False
    fence = ""
    for index, raw in enumerate(text.splitlines()):
        line = raw.rstrip()
        if line.lstrip().startswith(("```", "~~~")):
            marker = line.lstrip()[:3]
            fence = "" if marker == fence else fence or marker
            in_list = False
            continue
        if fence or not line:
            continue
        bullet = re.fullmatch(r"- 假设 (\w+)：(.+)", line)
        if not bullet:
            in_list = (not line.startswith((" ", "\t", ">", "#", "|"))
                       and bool(re.search(r"(?:^|[。！？])当前检验未覆盖以下假设：$", line)))
            continue
        gap = gaps.get(bullet[1])
        if not gap:
            continue
        if line == "- " + gap.scope:
            result[index] = gap
        elif in_list:
            # Allow CJK spacing around a number, never join split digits or identifiers.
            pair = (bullet[2], gap.premise)
            if any(re.search(r"[\w.]\s+[\w.]", s, re.ASCII) for s in pair):
                continue
            if len({"".join(s.split()).rstrip("；。") for s in pair}) == 1:
                result[index] = gap
    return result


def expand_gap_disclosures(
    sections: Sequence[Mapping[str, Any]], gaps: Mapping[str, AssumptionGap],
) -> list[Mapping[str, Any]]:
    """Complete a unique generated bullet in place. Ambiguous disclosures stay untouched."""
    texts = [str(section.get("content") or "") for section in sections]
    body = "\n".join(texts)
    locations = [gap_lines(text, gaps) for text in texts]
    counts = Counter(gap for found in locations for gap in found.values())
    updated = list(sections)
    for index, found in enumerate(locations):
        lines = texts[index].splitlines(keepends=True)
        for offset, gap in found.items():
            if counts[gap] == 1 and gap.scope not in body:
                line = lines[offset]
                lines[offset] = "- " + gap.scope + line[len(line.rstrip()):]
        if "".join(lines) != texts[index]:
            updated[index] = {**sections[index], "content": "".join(lines)}
    return updated


@dataclass(frozen=True)
class AssumptionEvidence:
    passed: tuple[str, ...]
    failed: tuple[str, ...]
    incomplete: tuple[str, ...]
    check_ids: frozenset[str] = frozenset()
    independent_recount: bool = False
    rate_formats: tuple[tuple[str, str, str], ...] = ()
    plan_texts: tuple[tuple[str, str], ...] = ()

    def select(self, ids: set[str]) -> AssumptionEvidence | None:
        if not ids:
            return self
        # An unfamiliar ID may belong to a different version or to a quoted example.
        if ids.difference(self.passed, self.failed, self.incomplete):
            return None
        return AssumptionEvidence(
            tuple(i for i in self.passed if i in ids),
            tuple(i for i in self.failed if i in ids),
            tuple(i for i in self.incomplete if i in ids),
        )

    @property
    def summary(self) -> str:
        parts = []
        if self.passed:
            parts.append(f"{_subject(self.passed)}的关联检查均通过")
        if self.failed:
            parts.append(f"{_subject(self.failed)}存在未通过的检查")
        if self.incomplete:
            parts.append(f"{_subject(self.incomplete)}缺少完整的逐项检验依据")
        return "按本轮检验记录，" + "，".join(parts)


def _subject(ids: tuple[str, ...]) -> str:
    # Legacy IDs may include arbitrary text. Never interpolate it into a manuscript.
    if len(ids) > 8 or not all(re.fullmatch(r"[A-Za-z][\w-]{0,23}", i, re.ASCII) for i in ids):
        return "部分假设"
    return "假设 " + "、".join(ids) + " "


def _checked_value(key: str, shown: str, checks: Sequence[Mapping[str, Any]]) -> bool:
    rows = [c for c in checks if c.get("name") == key or c.get("id") == key]
    if len(rows) != 1:
        return False
    row = rows[0]
    return bool(
        row.get("passed") is True and row.get("name") == key
        and row.get("operator") == "==" and row.get("value") == row.get("threshold") == 0
        and row.get("detail") == f"复算 {shown}，交付 {shown}"
    )


def _checked_count(
    key: str, metrics: Mapping[str, Any], checks: Sequence[Mapping[str, Any]],
) -> int | None:
    value = metrics.get(key)
    if (type(value) is int and 0 <= value < 10**15
            and _checked_value(key, str(value), checks)):
        return value
    return None


def _rate_formats(
    metrics: Mapping[str, Any] | None,
    checks: Sequence[Mapping[str, Any]],
    places: int | None,
    decimal_metric: str,
) -> tuple[tuple[str, str, str], ...]:
    """Align precision only when the current checks identify the measured rate."""
    if not places or not isinstance(metrics, Mapping):
        return ()
    candidates: dict[str | tuple[str, str], list[tuple[str, str, str]]] = {}

    def label(raw: object) -> str:
        # Normalize only a separator at the group/metric boundary. Joining
        # arbitrary fragments could collapse two distinct metric names.
        text = str(raw)
        if decimal_metric and text.endswith(decimal_metric):
            group = text.removesuffix(decimal_metric).rstrip(" _")
            if re.fullmatch(r"总体|[A-Za-z一-鿿]{1,8}组", group):
                return group + decimal_metric
        return text

    for key, value in metrics.items():
        named = bool(decimal_metric and str(key).endswith(decimal_metric))
        if not named and not re.search(r"(?:^|_)(?:rate|ratio|proportion)$", str(key), re.I):
            continue
        if type(value) not in (int, float) or not 0 <= value <= 1:
            continue
        bound = [check for check in checks if check.get("id") == key]
        if named:
            # Localized metrics may have a script-specific check ID. Join
            # only a unique exact name, never a fragment or conflicting ID.
            target = label(key)
            if sum(label(other) == target for other in metrics) != 1:
                continue
            by_name = [check for check in checks if label(check.get("name")) == target]
            if len(by_name) != 1 or (bound and bound != by_name):
                continue
            bound = by_name
        name = ""
        if len(bound) == 1:
            row = bound[0]
            if (
                row["passed"]
                and row.get("operator") == "=="
                and row.get("value") == row.get("threshold") == 0
            ):
                name = str(row.get("name") or "")
        if named and name:
            name = label(name)
        # Percentages can only be rewritten when the task specifies [0,1]
        # and an independent zero-difference check names this exact group.
        if decimal_metric and name.endswith(decimal_metric) and (not named or name == label(key)):
            full = format(value, f".{places}f")
            if Decimal(full) == Decimal(str(value)):
                percent = format(Decimal(full) * 100, "f").rstrip("0").rstrip(".") + "%"
                candidates.setdefault((name, percent), []).append((name, percent, full))
            # A model may copy extra digits from stdout. Only narrow an
            # exact named value if both sides of the checked comparison
            # explicitly recorded the requested, rounded result.
            receipt = re.fullmatch(
                r"复算\s*([01]\.\d{1,15})\s*[,，]\s*交付\s*([01]\.\d{1,15})",
                str(bound[0].get("detail") or ""),
            )
            if receipt and Decimal(receipt[1]) == Decimal(receipt[2]) == Decimal(full):
                # Bind a rate following two counts only to that exact group and
                # independently checked pair. Never match an isolated suffix.
                counted = ""
                if named and decimal_metric in ("合格率", "通过率"):
                    group = name.removesuffix(decimal_metric)
                    total = _checked_count(group + "样本数", metrics, checks)
                    hits = _checked_count(group + decimal_metric[:-1] + "数", metrics, checks)
                    if (group and total and hits is not None and hits <= total
                            and hits / total == value):
                        counted = f"{name}/{total}/{hits}"
                for width in range(places + 1, 15):
                    shown = format(value, f".{width}f")
                    candidates.setdefault((name, shown), []).append((name, shown, full))
                    if counted:
                        candidates.setdefault((counted, shown), []).append((counted, shown, full))
        if named:
            continue
        # An unverified or failed metric with the same prefix also makes it ambiguous.
        for width in range(4, places):
            short = format(value, f".{width}f")
            candidates.setdefault(short, []).append((name, short, format(value, f".{places}f")))
    return tuple(rows[0] for rows in candidates.values() if len(rows) == 1 and rows[0][0])


def requires_field_scan(text: str) -> bool:
    return bool(re.search(r"(?:无|不存在|没有|不含)(?:任何)?(?:缺失|空值|异常格式)", text))


def unsupported_quality_check(text: str, bound: Sequence[Mapping[str, Any]]) -> bool:
    """Matching group totals alone says nothing about missing or malformed cells."""
    if not bound or not requires_field_scan(text):
        return False
    for check in bound:
        label = str(check.get("name") or check.get("id") or "").strip()
        if not re.search(
            r"(?:样本数|样本量|通过数|合格数|通过率|合格率|场次|胜场数?|胜率)(?:差异|误差)?$", label
        ):
            return False
        detail = str(check.get("detail") or "")
        if re.search(r"缺失|空值|异常|格式|无效|missing|invalid", label + detail, re.I):
            return False
    return True


def assumption_evidence(
    assumptions: Sequence[Mapping[str, Any]],
    validation: Mapping[str, Any],
    *,
    independent_recount: bool = False,
    metrics: Mapping[str, Any] | None = None,
    rate_places: int | None = None,
    decimal_metric: str = "",
) -> AssumptionEvidence | None:
    """Confirmed premises are not tests. A pass in one lane cannot clear another."""
    ids = tuple(dict.fromkeys(row["id"] for row in assumptions))
    if not ids:
        return None
    lanes = validation.get("lane_outputs")
    runs = list(lanes.values()) if isinstance(lanes, Mapping) and lanes else [validation]
    missing: set[str] = set()
    failed: set[str] = set()
    check_ids: set[str] = set()
    formats: tuple[tuple[str, str, str], ...] = ()
    for run in runs:
        if not isinstance(run, Mapping):
            missing.update(ids)
            continue
        report = run.get("robustness")
        if not isinstance(report, Mapping):
            missing.update(ids)
            continue
        checks = [c for _, c in current_check_rows(run) if c.get("id")]
        if independent_recount and not lanes:
            formats = _rate_formats(metrics, checks, rate_places, decimal_metric)
        check_ids.update(str(c["id"]) for c in checks)
        for ident in ids:
            bound = [c for c in checks if c.get("assumption_id") == ident]
            if independent_recount and any(
                row["id"] == ident and unsupported_quality_check(str(row.get("text") or ""), bound)
                for row in assumptions
            ):
                missing.add(ident)
            if any(not c["passed"] for c in bound):
                failed.add(ident)
            if not bound or ident in (report.get("unverified_assumptions") or {}):
                missing.add(ident)
                continue
            # Do not trust a stale coverage summary, or silently drop missing checks.
            expected = {str(c["id"]) for c in bound}
            if len(expected) != len(bound) or ident in (report.get("uncovered_focus") or ()):
                missing.add(ident)
            for row in report.get("assumption_coverage") or ():
                if isinstance(row, Mapping) and row.get("id") == ident:
                    recorded = row.get("check_ids")
                    if (
                        row.get("passed") is not True
                        or not isinstance(recorded, list)
                        or len(recorded) != len(expected)
                        or set(map(str, recorded)) != expected
                    ):
                        missing.add(ident)
    return AssumptionEvidence(
        tuple(i for i in ids if i not in missing and i not in failed),
        tuple(i for i in ids if i in failed),
        tuple(i for i in ids if i in missing and i not in failed),
        frozenset(check_ids),
        independent_recount,
        formats,
        tuple((row["id"], str(row.get("text") or "")) for row in assumptions),
    )


# Match categorical verdicts, not conditionals, instructions or questions.
_ID = r"[A-Za-z]+\d+"
_LABELED_ID = rf"{_ID}（[^（）\n。；]{{1,100}}）"
_ID_SERIES = rf"{_LABELED_ID}(?:[ \t]*(?:、|，以及|和|及|与)[ \t]*{_LABELED_ID}){{0,15}}"
_MIXED_LIST = re.compile(
    r"(?P<start>^|[。；])(?P<space>[ \t]*)(?:所有|全部)(?:模型)?假设中[，,][ \t]*"
    rf"(?P<passed>{_ID_SERIES})[ \t]*(?:均|都)已?通过(?:验证|检验)[，,]但未对[ \t]*"
    rf"(?P<missing>{_ID_SERIES})[ \t]*进行独立(?:检验|验证)"
    r"(?:[，,]因此相关假设仍存在未覆盖风险)?(?=。)"
)
_MISSING_LIST = re.compile(
    r"(?P<start>^|[。；])(?P<space>[ \t]*)本轮(?:检验|复算)未覆盖以下假设：\s*"
    rf"(?P<items>{_LABELED_ID}(?:(?:、|，以及|和|及)\s*{_LABELED_ID}){{1,15}})"
    r"(?:等)?(?=。)"
)
_SPAN = rf"{_ID}(?:\s*[-–—至到]\s*{_ID})?"
_IDS = rf"{_SPAN}(?:\s*[、和与及]\s*{_SPAN})*"


def _claim_ids(text: str) -> set[str] | None:
    """Expand only unambiguous ranges; select() must find every ID in the current plan."""
    if not text:
        return set()
    ids = set()
    for entry in re.split(r"\s*[、和与及]\s*", text):
        if re.fullmatch(_ID, entry):
            ids.add(entry)
            continue
        match = re.fullmatch(
            r"([A-Za-z]+)([1-9][0-9]{0,5})\s*[-–—至到]\s*\1([1-9][0-9]{0,5})", entry,
        )
        if not match:
            return None
        start, end = int(match[2]), int(match[3])
        if not start < end < start + 100:
            return None
        ids.update(f"{match[1]}{i}" for i in range(start, end + 1))
    return ids


_CLAIM = re.compile(
    r"(?P<start>^|[。！？；])(?P<space>[ \t]*)"
    r"(?P<claim>(?:(?:所有|全部|各项)(?:的)?(?:模型|建模)?假设|(?:模型|建模)?假设(?=均|都|全部)"
    rf"|(?:模型)?假设\s*(?P<ids>{_IDS})\s*(?:「[^」\n]{{1,120}}」\s*)?"
    rf"|(?P<leading>{_IDS})\s*(?:等[\u4e00-\u9fff]{{0,10}}?)?假设)"
    r"(?:均|都|全部|同样|亦)?(?:已经|已)?"
    r"(?:(?P<negative>未(?:能)?通过(?:检验|验证|复核))|"
    r"(?:(?:基于|经过?|通过)(?:实验|检验|复核|数据清洗|与|和|及|程序|结果|数据|的){1,10})?"
    r"(?:得到(?:了)?(?:验证|实证支持)|获得验证|通过(?:了)?(?:本轮)?(?:全部检验项|检验|实测验证|验证|复核)|验证通过|验证|成立))"
    r"(?:(?:[，,]表明数据结构与处理逻辑符合题面要求"
    r"|(?P<guarantee>[，,](?:确保|保证|证明)了数据质量与分组逻辑的正确性))(?=[。；]|$))?)"
    r"(?=[，,。；！]|\r?$)(?![，,]\s*(?:才|则|方可|是否|能否|就能))",
    re.MULTILINE,
)
_PATH = r"robustness\.[A-Za-z_][\w-]*\.passed"
_INTERNAL_REF = re.compile(
    r"[（(](?:见\s*(?:VALIDATING\.robustness\.checks|robustness\s*检验明细)"
    rf"|(?:见\s*)?{_PATH}(?:[、，,]\s*{_PATH})*\s*等?)[）)]"
)
_RECOUNT_METHOD = re.compile(
    r"(?P<start>^|[。；])(?:检验结论表明[，,])?"
    r"(?:(?P<before>清洗与分组(?:逻辑正确|方法有效)[，,]))?"
    r"(?P<claim>(?:所有|全部|各项)(?:实验|关键|统计)?指标(?:均|都)?"
    r"与(?:原始数据|原始计算结果|复算结果|独立复算结果)一致)"
    r"(?P<after>[，,](?:表明|说明)清洗与分组(?:方法有效|逻辑正确)(?:[，,]结果可复现)?)?"
    r"(?=。|；|$)"
)
_RECOUNT_OVERREACH = re.compile(
    r"(?P<fact>(?:^|[。；])(?:检验结果显示，)?(?:所有|全部|各项|上述)?(?:关键|统计|核心)?指标"
    r"(?:均|都|全部)?(?:已)?(?:通过(?:了)?一致性(?:检验|检查|复核)|通过独立复核|可复现|"
    r"在(?:独立)?(?:复核|复算|检验)中通过(?:，未发现偏差)?|"
    r"(?:经|在)(?:独立)?(?:复核|复算|检验)(?:中)?一致(?:，未发现不一致项)?|"
    r"与原始计算结果一致(?:，未发现偏差)?))"
    r"[，,](?:(?:分组逻辑与计数一致[，,])?未发现明显数据清洗错误或逻辑偏差|"
    r"(?:这)?(?:说明|表明|证明)(?:了)?"
    r"(?:(?:实验|统计|模型)?结果(?:稳定可靠|具有稳健性|稳健可靠)|统计过程(?:一致)?可靠(?:且可复现)?|"
    r"统计口径与计算逻辑(?:准确可靠|可靠))|"
    r"(?:确认统计过程可复现[，,])?未发现数据格式或字段值异常导致的误判风险)(?=。|；|$)"
)
# A detailed recount can end with an unsupported guarantee even when the
# preceding sentence contains valid measurements. Preserve that evidence.
_RECOUNT_GUARANTEE = re.compile(
    r"[，,](?:确认|表明|证明|说明)?(?:统计逻辑与计算过程无误|清洗与分组逻辑正确|"
    r"(?:统计过程可重复、)?(?:统计过程|统计方法|统计结果|结果)(?:准确|稳定)?可靠|"
    r"分组逻辑与计算方法准确无误)(?=。|；|$)"
)
_RECOUNT_BASIS = re.compile(
    r"(?:^|[，,])(?:所有|全部|各项|上述)(?:统计|实验|关键|核心)?指标(?:均|都)?"
    r"通过独立(?:复算|复核)(?:验证)?一致$|"
    r"(?:逐项|独立)复核[，,]共\s*\d{1,6}\s*项(?:检查|检验)全部通过$|"
    r"(?:所有|全部|各项)指标均通过复核[，,]包括[^。；！？]{1,120}对应指标亦一致$|"
    r"独立复核脚本[^。；！？]{0,60}一致性检验[^。；！？]{0,60}检查全部通过"
    r"(?:[，,]包括[^。；！？]{1,250}等关键数值)?$|"
    r"(?:(?:复算|复核)(?:值|结果)与交付(?:值|结果)|交付(?:值|结果)与(?:复算|复核)(?:值|结果))"
    r"(?:完全)?(?:吻合|一致)(?:[，,]表明统计过程可复现)?$|"
    r"独立复算[，,]结果与交付值完全一致$|分别与复算值一致$|"
    r"复核脚本独立运行[，,]计算值与交付值逐一比对[，,]结果均一致$"
)
_RATE = re.compile(
    r"(?:^|[，；。])\s*"
    r"(?P<label>[\u4e00-\u9fff]{1,12}率|比例)(?:为|是|：|:)\s*"
    r"(?:\$p(?:[\^_](?:[A-Za-z]|\{(?:\\text\{[A-Za-z]+\}|[A-Za-z]+)\}))?\s*=\s*)?"
    r"(?P<number>[01]\.\d{2,14})(?=\$?\s*(?:[。；，,;]|$))"
)
_GROUP_COUNTS = (
    r"(?P<group>\w{1,12})样本数为?\s*(?P<n>[0-9]{1,15})，"
    r"(?P<kind>合格|通过)数为?\s*(?P<k>[0-9]{1,15})，(?P=kind)率为?\s*"
    r"(?P<number>[01]\.\d{2,14})(?=[。；]|$)"
)
_SUMMARY_RATE = re.compile(r"(?:^|[。；])\s*" + _GROUP_COUNTS)
_COUNTED_RATE = re.compile(
    r"(?:^|[。；])\s*(?:清洗后数据共\s*(?P<rows>[0-9]{1,15})\s*条记录，其中)?"
    + _GROUP_COUNTS
)
_PERCENT_RATE = re.compile(
    r"(?P<lead>(?:^|[，,；。])\s*(?:而|其中)?)"
    r"(?P<group>总体|[A-Za-z\u4e00-\u9fff]{1,8}组)(?P<subject>任务|样本)?"
    r"(?P<metric>通过率|胜率|准确率|合格率|比例|比率)(?:为|是|高达|达到)\s*"
    r"(?P<percent>(?:100|[0-9]{1,2})(?:\.\d{1,12})?)\s*[%％](?=\s*(?:[。；，,;]|$))"
)
_QUOTED = re.compile(r'`+[^`]*`+|“[^”]*”|「[^」]*」|"[^"]*"')


def checked_validation_summary(
    text: str, validation: Mapping[str, Any], metrics: Mapping[str, Any],
) -> str:
    """Repair one transcribed count only in a fully corroborated provisional summary."""
    if validation.get("verdict") != "pass" or not isinstance(metrics, Mapping):
        return text
    checks = [row for _, row in current_check_rows(validation)]
    if not checks or not all(c["passed"] for c in checks):
        return text
    if _QUOTED.search(text) or "\n" in text:
        return text

    def correct(m: re.Match[str]) -> str:
        group = m["group"]
        total = _checked_count(group + "样本数", metrics, checks)
        hits = _checked_count(group + m["kind"] + "数", metrics, checks)
        name = group + m["kind"] + "率"
        rate = metrics.get(name)
        if (not total or hits is None or hits > total
                or type(rate) not in (float, int) or hits / total != rate
                or format(rate, f".{len(m['number']) - 2}f") != m["number"]
                or not _checked_value(name, m["number"], checks)):
            return m[0]
        if str(hits) == m["k"] and str(total) != m["n"]:
            field, actual = "n", total
        elif str(total) == m["n"] and int(m["k"]) > total:
            field, actual = "k", hits
        else:
            return m[0]
        start = m.start(field) - m.start()
        return m[0][:start] + str(actual) + m[0][start + len(m[field]):]

    return _SUMMARY_RATE.sub(correct, text)


def review_assumptions(text: str, evidence: AssumptionEvidence) -> tuple[str, list[str]]:
    """Return a proposed local edit and the unsupported phrases, without changing the input."""
    problems: list[str] = []

    def mixed_list(match: re.Match[str]) -> str:
        # Do not accept a fabricated description just because the ID exists.
        # Only restate a complete partition whose measurement links agree.
        if not evidence.independent_recount or not evidence.check_ids or evidence.failed:
            return match[0]
        items = re.findall(rf"({_ID})（([^（）]+)）", match["passed"])
        missing = re.findall(rf"({_ID})（([^（）]+)）", match["missing"])
        labels = items + missing
        plan = dict(evidence.plan_texts)
        if (len(labels) != len(plan) or len(plan) != len(evidence.plan_texts)
                or len({key for key, _ in labels}) != len(plan)
                or {key for key, _ in items} != set(evidence.passed)
                or {key for key, _ in missing} != set(evidence.incomplete)
                or not all(plan.get(key) for key, _ in labels)
                or all(label.strip() in plan[key] for key, label in labels)
                or any(re.search(r"[“”「」\x60]|如果|可能|建议|若", label) for _, label in labels)):
            return match[0]
        problems.append(match[0].lstrip("。；"))
        return match["start"] + match["space"] + evidence.summary

    def missing_list(match: re.Match[str]) -> str:
        # The model can reuse real IDs for unrelated premises. Keep only
        # confirmed coverage facts when the glosses cannot be traced back.
        if not evidence.independent_recount or not evidence.check_ids:
            return match[0]
        items = re.findall(rf"({_ID})（([^（）]+)）", match["items"])
        ids = {key for key, _ in items}
        if len(items) != len(ids) or not ids.issubset(evidence.incomplete):
            return match[0]
        originals = [pair for pair in evidence.plan_texts if pair[0] in ids]
        plan = dict(originals)
        if len(originals) != len(ids) or plan.keys() != ids or not all(plan.values()):
            return match[0]
        if all(label.strip() in plan[key] for key, label in items):
            return match[0]
        problems.append(match[0].lstrip("。；"))
        names = "、".join(key for key, _ in items)
        return match["start"] + match["space"] + f"本轮复算缺少对方案中假设 {names} 的完整检验依据"

    def replace(match: re.Match[str]) -> str:
        ids = _claim_ids(match["ids"] or match["leading"] or "")
        if ids is None:
            return match[0]
        selected = evidence.select(ids)
        if not selected:
            return match[0]
        contradicted = selected.passed if match["negative"] else selected.failed
        # A verified range establishes only the checks linked to those IDs.
        # Do not turn it into a guarantee about the entire training dataset.
        overreach = (match["guarantee"] and ids and not match["negative"] and selected.passed
                     and evidence.independent_recount and evidence.check_ids)
        if not (contradicted or selected.incomplete or overreach):
            return match[0]
        problems.append(match["claim"])
        return match["start"] + match["space"] + selected.summary

    def render_path(match: re.Match[str]) -> str:
        ids = {path.split(".")[1] for path in re.findall(_PATH, match[0])}
        if not evidence.check_ids or not ids.issubset(evidence.check_ids):
            return match[0]
        return "（见本轮检验明细）"

    def narrow(match: re.Match[str]) -> str:
        if not evidence.independent_recount:
            return match[0]
        problems.append(match[0].lstrip("。；"))
        return match["fact"] + "，仅限于样本内一致性"

    def narrow_method(match: re.Match[str]) -> str:
        if not evidence.independent_recount or not (match["before"] or match["after"]):
            return match[0]
        problems.append(match[0].lstrip("。；"))
        return match["start"] + match["claim"] + "，仅限于样本内一致性"

    def trim_guarantee(match: re.Match[str]) -> str:
        if not evidence.independent_recount:
            return match[0]
        context = match.string[max(0, match.start() - 450):match.start()]
        sentence = re.split(r"[。；！？]", context)[-1]
        if (not _RECOUNT_BASIS.search(sentence)
                or re.search(
                    r"不能|无法|并非|未必|若|假设|是否|例如|手工|人工|如果|并不|不一致", sentence,
                )
                or _QUOTED.search(sentence)):
            return match[0]
        problems.append(match[0][1:])
        return ""

    def decimal_rate(match: re.Match[str]) -> str:
        context = re.split(r"[。；！？]", match.string[:match.start() + 1])[-1]
        if re.search(r"假设|若|如[果例]|是否|例如|并非|不能|无法|未必|不代表", context):
            return match[0]
        label = match["group"] + match["metric"]
        number = Decimal(match["percent"])
        for name, short, full in evidence.rate_formats:
            if name == label and short.endswith("%") and Decimal(short[:-1]) == number:
                problems.append(match[0].lstrip("。；，,"))
                return (match["lead"] + match["group"] + (match["subject"] or "")
                        + match["metric"] + "为 " + full)
        return match[0]

    def expand_rate(match: re.Match[str]) -> str:
        if match.re is _COUNTED_RATE:
            if match["rows"] and (match["group"] != "总体" or match["rows"] != match["n"]):
                return match[0]
            key = f"{match['group']}{match['kind']}率/{match['n']}/{match['k']}"
            for name, short, full in evidence.rate_formats:
                if name == key and short == match["number"]:
                    problems.append(match[0].lstrip("。；"))
                    return match[0][:-len(short)] + full
            return match[0]
        for name, short, full in evidence.rate_formats:
            if short != match["number"] or not name.endswith(match["label"]):
                continue
            if len(short) > len(full):
                if name != match["label"] or "$" in match[0]:
                    continue
                problems.append(match[0].lstrip("。；，,"))
            return match[0][: -len(short)] + full
        return match[0]

    def prose(
        line: str, pattern: re.Pattern[str], edit: Callable[[re.Match[str]], str],
    ) -> str:
        # Match against the whole line so a closing quote cannot create a sentence boundary.
        protected = [m.span() for m in _QUOTED.finditer(line)]

        def guarded(match: re.Match[str]) -> str:
            if any(start <= match.start() < end for start, end in protected):
                return match[0]
            return edit(match)

        return pattern.sub(guarded, line)

    lines = []
    fence = ""
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            fence = "" if marker == fence else fence or marker
        elif (
            not fence
            and not stripped.startswith((">", "|"))
            and not line.startswith(("    ", "\t"))
        ):
            line = prose(line, _INTERNAL_REF, render_path)
            if evidence.rate_formats:
                line = prose(line, _COUNTED_RATE, expand_rate)
                line = prose(line, _RATE, expand_rate)
                line = prose(line, _PERCENT_RATE, decimal_rate)
            line = prose(line, _RECOUNT_OVERREACH, narrow)
            line = prose(line, _RECOUNT_METHOD, narrow_method)
            line = prose(line, _RECOUNT_GUARANTEE, trim_guarantee)
            line = prose(line, _MIXED_LIST, mixed_list)
            line = prose(line, _MISSING_LIST, missing_list)
            line = prose(line, _CLAIM, replace)
        lines.append(line)
    return "".join(lines), problems
