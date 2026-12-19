"""Ground claims about verified assumptions in the selected plan and current checks."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .frozen_numbers import current_check_rows


@dataclass(frozen=True)
class AssumptionEvidence:
    passed: tuple[str, ...]
    failed: tuple[str, ...]
    incomplete: tuple[str, ...]
    check_ids: frozenset[str] = frozenset()
    independent_recount: bool = False
    rate_formats: tuple[tuple[str, str, str], ...] = ()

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


def _rate_formats(metrics, checks, places):
    """Expand a rounded rate only when one measured result can supply the digits."""
    if not places or not isinstance(metrics, Mapping):
        return ()
    candidates = {}
    for key, value in metrics.items():
        if not re.search(r"(?:^|_)(?:rate|ratio|proportion)$", str(key), re.I):
            continue
        if type(value) not in (int, float) or not 0 <= value <= 1:
            continue
        bound = [check for check in checks if check.get("id") == key]
        name = ""
        if len(bound) == 1:
            row = bound[0]
            if (
                row["passed"]
                and row.get("operator") == "=="
                and row.get("value") == row.get("threshold") == 0
            ):
                name = str(row["name"])
        # An unverified or failed metric with the same prefix also makes it ambiguous.
        for width in range(4, places):
            short = format(value, f".{width}f")
            candidates.setdefault(short, []).append((name, short, format(value, f".{places}f")))
    return tuple(rows[0] for rows in candidates.values() if len(rows) == 1 and rows[0][0])


def assumption_evidence(
    assumptions: Sequence[Mapping[str, Any]],
    validation: Mapping[str, Any],
    *,
    independent_recount: bool = False,
    metrics: Mapping[str, Any] | None = None,
    rate_places: int | None = None,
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
    formats = ()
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
            formats = _rate_formats(metrics, checks, rate_places)
        check_ids.update(str(c["id"]) for c in checks)
        for ident in ids:
            bound = [c for c in checks if c.get("assumption_id") == ident]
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
    )


# Match categorical verdicts, not conditionals, instructions or questions.
_IDS = r"[A-Za-z]+\d+(?:\s*(?:、|和|与|及)\s*[A-Za-z]+\d+)*"
_CLAIM = re.compile(
    r"(?P<start>^|[。！？；])(?P<space>[ \t]*)"
    r"(?P<claim>(?:(?:所有|全部|各项)(?:的)?(?:模型|建模)?假设|(?:模型|建模)?假设(?=均|都|全部)"
    rf"|假设\s*(?P<ids>{_IDS})\s*|(?P<leading>{_IDS})\s*(?:等[\u4e00-\u9fff]{{0,10}}?)?假设)"
    r"(?:均|都|全部|同样|亦)?(?:已经|已)?"
    r"(?:(?P<negative>未(?:能)?通过(?:检验|验证|复核))|"
    r"(?:(?:基于|经过?|通过)(?:实验|检验|复核|数据清洗|与|和|及|程序|结果|数据|的){1,10})?"
    r"(?:得到(?:了)?(?:验证|实证支持)|获得验证|通过(?:了)?(?:检验|验证|复核)|验证通过|验证|成立)))"
    r"(?=[，,。；！]|\r?$)(?![，,]\s*(?:才|则|方可|是否|能否|就能))",
    re.MULTILINE,
)
_PATH = r"robustness\.[A-Za-z_][\w-]*\.passed"
_INTERNAL_REF = re.compile(
    r"[（(](?:见\s*(?:VALIDATING\.robustness\.checks|robustness\s*检验明细)"
    rf"|(?:见\s*)?{_PATH}(?:[、，,]\s*{_PATH})*\s*等?)[）)]"
)
_RECOUNT_OVERREACH = re.compile(
    r"(?P<fact>(?:^|[。；])(?:所有|全部|各项)?指标(?:均|都|全部)?(?:已)?"
    r"(?:通过(?:了)?一致性(?:检验|检查|复核)|(?:经|在)(?:独立)?(?:复核|复算|检验)(?:中)?一致(?:，未发现不一致项)?))"
    r"[，,](?:这)?(?:说明|表明|证明)(?:了)?"
    r"(?:(?:实验|统计|模型)?结果(?:稳定可靠|具有稳健性|稳健可靠)|统计口径与计算逻辑(?:准确可靠|可靠))(?=。|；|$)"
)
_RATE = re.compile(
    r"(?:^|[，；。])\s*"
    r"(?P<label>[\u4e00-\u9fff]{1,12}率|比例)(?:为|是|：|:)\s*"
    r"(?:\$p(?:[\^_](?:[A-Za-z]|\{(?:\\text\{[A-Za-z]+\}|[A-Za-z]+)\}))?\s*=\s*)?"
    r"(?P<number>[01]\.\d{4,14})(?=\$?\s*(?:[。；，,;]|$))"
)
_QUOTED = re.compile(r'`+[^`]*`+|“[^”]*”|「[^」]*」|"[^"]*"')


def review_assumptions(text: str, evidence: AssumptionEvidence) -> tuple[str, list[str]]:
    """Return a proposed local edit and the unsupported phrases, without changing the input."""
    problems: list[str] = []

    def replace(match: re.Match[str]) -> str:
        ids = set(re.findall(r"[A-Za-z]+\d+", match["ids"] or match["leading"] or ""))
        selected = evidence.select(ids)
        if not selected:
            return match[0]
        contradicted = selected.passed if match["negative"] else selected.failed
        if not (contradicted or selected.incomplete):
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

    def expand_rate(match: re.Match[str]) -> str:
        for name, short, full in evidence.rate_formats:
            if short == match["number"] and name.endswith(match["label"]):
                return match[0][: -len(short)] + full
        return match[0]

    def prose(line: str, pattern: re.Pattern[str], edit) -> str:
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
                line = prose(line, _RATE, expand_rate)
            line = prose(line, _RECOUNT_OVERREACH, narrow)
            line = prose(line, _CLAIM, replace)
        lines.append(line)
    return "".join(lines), problems
