"""Resolve model judgements against recorded validation evidence, including old runs."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def validation_decision(outputs: Mapping[str, Any]) -> tuple[str, str]:
    verdict = str(outputs.get("verdict") or "")
    summary = str(outputs.get("validation_summary") or "")
    report = outputs.get("robustness")
    if not isinstance(report, Mapping):
        return verdict, summary

    failed = [
        c for c in report.get("checks") or [] if isinstance(c, Mapping) and c.get("passed") is False
    ]
    recorded = [c for c in report.get("failed_checks") or [] if isinstance(c, Mapping)]
    declared = report.get("checks_failed")
    count = max(len(failed), len(recorded), declared if type(declared) is int else 0)
    scoped = {
        row["id"]
        for row in report.get("limitations") or []
        if isinstance(row, Mapping)
        and isinstance(row.get("id"), str)
        and row["id"]
        and row.get("kind") in ("negative_result", "evidence_gap")
        and row.get("scope")
    }
    ids = {row["id"] for row in failed + recorded if isinstance(row.get("id"), str)}
    if count and (len(ids) != count or not ids <= scoped):
        return "fail", f"独立复算有 {count} 项未通过，详见逐项检查。"
    if (
        report.get("criterion_issue")
        or report.get("execution_issue")
        or (report.get("executed") and report.get("status") == "failed")
    ):
        return "fail", "检验未能按要求完成，结果尚未核实。"
    if verdict == "pass":
        if scoped:
            return "concerns", "独立审稿已确认结论的适用范围，详见检验记录。"
        if report.get("executed") is False:
            return "concerns", "仅有模型判读，未执行独立复算。"
    return verdict, summary
