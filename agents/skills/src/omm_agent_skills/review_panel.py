"""Deterministic selection and reconciliation for the approved review-v1 overlay."""

from __future__ import annotations

from collections.abc import Mapping
from fractions import Fraction
from typing import Any

from omm_agent_core.review_patch import DELETION_THRESHOLD, PIN, RULES, approval

from .review import normalize_verdict

_DELETION_LIMIT = Fraction(str(DELETION_THRESHOLD))


def deletion_above_threshold(impact: Mapping[str, Any]) -> bool:
    """Compare measured counts before rounding the ratio for display and storage."""
    before, after = impact.get("rows_before"), impact.get("rows_after")
    if type(before) is int and type(after) is int and before > 0 and after >= 0:
        return (before - after) * _DELETION_LIMIT.denominator > before * _DELETION_LIMIT.numerator
    # Old snapshots and specialized callers may carry a ratio alone.
    return float(impact.get("rows_deleted_ratio") or 0) > DELETION_THRESHOLD


def panel_enabled(inputs: Mapping[str, Any]) -> bool:
    if PIN not in inputs:
        return False
    if inputs[PIN] != approval():
        # Never reinterpret a pinned run with a different set of specialist rules.
        raise ValueError("Unsupported or altered review patch in run snapshot")
    return True


def select_specialist(
    stage: str,
    material: Mapping[str, Any],
    rerun: Mapping[str, Any],
    *,
    criteria_registered: bool = False,
    static_warning: bool = False,
    previous_veto: str = "",
) -> tuple[str, str] | None:
    """Use only node-computed facts. Reviewer prose cannot request a specialist."""
    if stage not in RULES:
        return None
    _, role, triggers = RULES[stage]
    if rerun.get("executed") and rerun.get("consistent") is False:
        return "reproduction", "rerun_discrepancy"
    if previous_veto == role:
        return previous_veto, "previous_veto"
    impact = material.get("impact") or {}
    signals = {
        "target_imputed": bool(impact.get("imputed_target_columns")),
        "rows_deleted": deletion_above_threshold(impact),
        "criteria_registered": criteria_registered,
        "static_warning": static_warning,
        "failed_checks": (material.get("checks_failed") or 0) > 0,
        "multiple_figures": len(material.get("figures_wanted") or []) > 1,
    }
    return next(((role, reason) for reason in triggers if signals[reason]), None)


def merge_verdicts(
    primary: dict[str, Any], specialist: dict[str, Any], role: str
) -> dict[str, Any]:
    """Keep the main reviewer's checks. A reviewer cannot manufacture a successful check."""
    findings = list(primary["findings"])
    for index, item in enumerate(specialist["findings"], 1):
        findings.append({**item, "id": f"{role}-{index}"})
    merged = normalize_verdict(
        {
            "findings": findings,
            "summary": "；".join(s for s in [primary["summary"], specialist["summary"]] if s),
        }
    )
    if merged["verdict"] == "accept" and "reportable_checks" in primary:
        merged["reportable_checks"] = primary["reportable_checks"]
    return merged


def ungrounded_veto(verdict: dict[str, Any]) -> bool:
    return any(
        row["severity"] in ("blocker", "major") and not (row["location"] and row["fix_hint"])
        for row in verdict["findings"]
    )
