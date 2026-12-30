"""E6 evidence for a completed run, independent of the engine's decision to deliver.

This only reads recorded outcomes. It never approves an experiment, verifies
package bytes, changes a verdict or turns missing history into a clean audit.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from omm_agent_core import WORK_SEQUENCE
from omm_agent_core.validation import review_evidence_status

if TYPE_CHECKING:
    from .metrics import _Step

QUALITY_LABELS = {
    "clear": "复核通过且终稿零发现",
    "flagged": "存在未通过项或保留意见",
    "incomplete": "复核记录不全",
    "not_completed": "任务未完成",
}
REASON_LABELS = {
    "history": "阶段缺失或已重新执行",
    "experiment": "实验审稿或复跑未确认",
    "validation": "检验未明确通过",
    "verification": "检验审稿或复跑未确认",
    "checks": "缺少完整且一致的逐项检查",
    "failures": "存在未通过的检查",
    "coverage": "存在未核实的假设或登记项",
    "audit": "缺少终稿审计明细",
    "findings": "终稿有发现",
    "semantic": "终稿事实核对未完成",
    "sources": "来源未核实",
    "legacy": "报告未记录联合核对结果",
}
_WORK = tuple(state.value for state in WORK_SEQUENCE)
_REQUIRED = ("PAPER_WRITING", "VALIDATING", "EXPERIMENTING")


def _object(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _check_record(report: Mapping[str, Any]) -> str:
    checks = report.get("checks")
    total, failed = report.get("checks_total"), report.get("checks_failed")
    if (report.get("executed") is not True or type(total) is not int or total < 1
            or type(failed) is not int or not isinstance(checks, list) or len(checks) != total):
        return "checks"
    seen: set[str] = set()
    failures = 0
    for item in checks:
        row = _object(item)
        key, passed = row.get("id"), row.get("passed")
        if (not isinstance(key, str) or not key or key.strip() != key or key in seen
                or type(passed) is not bool):
            return "checks"
        seen.add(key)
        failures += int(not passed)
    if failed != failures or (not failures and report.get("failed_checks")):
        return "checks"
    if failures or report.get("status") == "failed":
        return "failures"
    if (report.get("status") != "passed" or report.get("criterion_issue")
            or report.get("execution_issue")):
        return "checks"
    return ""


def _uncovered(report: Mapping[str, Any]) -> bool:
    if (any(report.get(k) for k in (
        "uncovered_focus", "unverified_assumptions", "limitations", "not_rechecked",
    )) or _object(report.get("round_comparison")).get("not_rechecked")
            or _object(report.get("review")).get("reportable_checks")):
        return True
    covered = report.get("assumption_coverage")
    if not isinstance(covered, list):
        return True
    checks = report.get("checks")
    # Compare the exact links in both directions. A valid check from a
    # different premise, or only one of two registered checks, is insufficient.
    by_assumption: dict[str, set[str]] = {}
    for check in checks if isinstance(checks, list) else []:
        row = _object(check)
        ident = row.get("assumption_id")
        if ident is None:
            continue
        if (not isinstance(ident, str) or not ident or ident.strip() != ident
                or not isinstance(row.get("id"), str)):
            return True
        by_assumption.setdefault(ident, set()).add(row["id"])
    for item in covered:
        row = _object(item)
        ident, refs = row.get("id"), row.get("check_ids")
        if (not isinstance(ident, str) or row.get("passed") is not True
                or not isinstance(refs, list) or not refs
                or not all(isinstance(key, str) for key in refs)
                or len(set(refs)) != len(refs) or by_assumption.pop(ident, None) != set(refs)):
            return True
    return bool(by_assumption)


def review_quality(outcome: str, steps: Sequence[_Step]) -> dict[str, Any]:
    """Require the latest experiment, validation and manuscript in that order.

    A failed retry never falls back to the last successful paper. A paper-only
    revision can legitimately keep the preceding experiment and validation.
    """
    if outcome != "completed":
        return {"status": "not_completed", "reasons": []}
    latest: dict[str, _Step] = {}
    for step in reversed(steps):
        if step.state in _WORK:
            latest.setdefault(step.state, step)
            if len(latest) == len(_REQUIRED):
                break
    if tuple(latest) != _REQUIRED or any(s.status != "SUCCEEDED" for s in latest.values()):
        return {"status": "incomplete", "reasons": ["history"]}

    paper, validation, experiment = latest.values()
    outputs = validation.outputs or {}
    report = _object(outputs.get("robustness"))
    manuscript, metrics = paper.outputs or {}, paper.metrics or {}
    reasons: list[str] = []
    experiment_state = review_evidence_status(experiment.outputs or {}, require_count=True)
    verification_state = review_evidence_status(report, require_count=True)
    if experiment_state:
        reasons.append("experiment")
    if outputs.get("verdict") != "pass":
        reasons.append("validation")
    if verification_state:
        reasons.append("verification")
    if problem := _check_record(report):
        reasons.append(problem)
    if _uncovered(report):
        reasons.append("coverage")
    findings = manuscript.get("audit_findings")
    if not isinstance(findings, list) or not all(isinstance(row, Mapping) for row in findings):
        reasons.append("audit")
    elif findings:
        reasons.append("findings")
    status = metrics.get("semantic_review_status")
    calls = metrics.get("semantic_review_calls")
    if status == "findings" and "findings" not in reasons:
        reasons.append("findings")
    elif status not in ("checked", "findings") or type(calls) is not int or calls <= 0:
        reasons.append("semantic")
    sources = _object(manuscript.get("source_evidence"))
    if sources.get("status") != "verified" or sources.get("problems") or sources.get("issues"):
        reasons.append("sources")
    flagged = ("flagged" in (experiment_state, verification_state)
               or outputs.get("verdict") in ("fail", "concerns")
               or any(code in reasons for code in ("failures", "findings", "coverage")))
    return {"status": "flagged" if flagged else "incomplete" if reasons else "clear",
            "reasons": reasons}


def batch_review_quality(reports: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Use a joint count, never the product or minimum of marginal rates."""
    counts = dict.fromkeys(QUALITY_LABELS, 0)
    reasons: Counter[str] = Counter()
    for report in reports:
        run = _object(report.get("run"))
        item = _object(run.get("review_quality"))
        status, codes = item.get("status"), item.get("reasons")
        if run.get("outcome") != "completed":
            status, codes = "not_completed", []
        elif (status not in ("clear", "flagged", "incomplete") or not isinstance(codes, list)
              or (status == "clear") != (not codes)
              or not all(isinstance(key, str) and key in REASON_LABELS for key in codes)):
            status, codes = "incomplete", ["legacy"]
        counts[status] += 1
        reasons.update(set(codes))
    return {"counts": counts, "reasons": dict(sorted(reasons.items()))}
