"""Versioned, node-local review overlay for modeling-v2.

Print the proposal with python -m omm_agent_core.review_patch. Only the
deployment may supply the exact approved digest when creating a new run.
The scheduler's state transitions, gates and retry budgets are unchanged.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .graph import GraphScheduler, modeling_v2

APPROVAL_ENV = "OMM_REVIEW_PATCH_SHA256"
PIN = "_review_patch"
VERSION = "review-v1"
DELETION_THRESHOLD = 0.05
# These instructions are part of the approved proposal, never task input.
ROLES = {
    "reproduction": (
        "复现性复核。"
        "检查随机种子、输入版本、指标定义与复跑差异。区分缺失证据、数值冲突和运行耗时。"
    ),
    "sampling": (
        "样本偏差复核。"
        "比对删行分母、目标列插补和训练验证隔离。仅凭删行比例不能判定存在偏差。"
    ),
    "comparison": (
        "评价口径复核。"
        "对照登记的判据检查计算口径与目标泄漏。如有基线，核对候选模型与基线的样本和切分。"
    ),
    "sensitivity": (
        "稳健性复核。"
        "核对失败项的阈值、扰动范围和结论边界。真实的阴性结果本身不构成实现缺陷。"
    ),
    "visual": (
        "图表溯源复核。"
        "逐图核对输入数据、单位、分组与作图逻辑，不得推断未看到的图像内容。"
    ),
}
RULES = {
    "cleaning_review": ("data_preparation", "sampling", ("target_imputed", "rows_deleted")),
    "experiment_review": ("experimenting", "comparison", ("criteria_registered", "static_warning")),
    "robustness_review": ("validating", "sensitivity", ("failed_checks",)),
    "paper_figure_review": ("paper_writing", "visual", ("multiple_figures",)),
}


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def proposal() -> dict[str, Any]:
    graph = modeling_v2()
    for node_id, _, _ in RULES.values():
        graph.node(node_id)
    return {
        "base": graph.workflow_version,
        "base_sha256": _digest(graph.to_dict()),
        "version": VERSION,
        "roles": dict(ROLES),
        "rules": {
            stage: {"node": node, "role": role, "any": list(signals)}
            for stage, (node, role, signals) in RULES.items()
        },
        "priority": ["rerun_discrepancy", "previous_veto", "stage_risk"],
        "rows_deleted_above": DELETION_THRESHOLD,
        "specialist": {
            "after": "primary_accept",
            "calls_per_round": 1,
            "tools": [],
            "max_rounds": 2,
        },
        "merge": "located_major_or_blocker_veto",
        "reproduction_resolution": "confirmed_matching_rerun_only",
    }


def approval() -> dict[str, str]:
    patch = proposal()
    return {"base": patch["base"], "version": VERSION, "sha256": _digest(patch)}


class PatchApprovalError(ValueError):
    """Deployment approval is stale or targets another graph."""


def pin_inputs(inputs: dict[str, Any], scheduler: object, approved_sha256: str) -> dict[str, Any]:
    """Ignore any caller-supplied pin. A configured but stale approval fails closed."""
    clean = {key: value for key, value in inputs.items() if key != PIN}
    if not approved_sha256:
        return clean
    expected = approval()
    if approved_sha256 != expected["sha256"]:
        raise PatchApprovalError("Review patch approval does not match the proposed version")
    if (
        not isinstance(scheduler, GraphScheduler)
        or scheduler.spec.to_dict() != modeling_v2().to_dict()
    ):
        raise PatchApprovalError("Review patch requires the original modeling-v2 graph")
    clean[PIN] = expected
    return clean


if __name__ == "__main__":
    print(
        json.dumps({"proposal": proposal(), "approval": approval()}, ensure_ascii=False, indent=2)
    )
