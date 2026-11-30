"""Deterministic consistency checks for reported model-selection evidence."""

import math
import re
from collections.abc import Mapping

_CV_SPLITS = frozenset(
    {
        "cv",
        "cross_validation",
        "k_fold",
        "kfold",
        "stratified_k_fold",
        "stratified_kfold",
        "group_k_fold",
        "group_kfold",
        "loo",
        "loocv",
        "logo",
        "loao",
        "leave_one_out",
        "leave_one_group_out",
        "leave_one_artifact_out",
    }
)


def selection_split(value: object) -> str | None:
    """Normalize explicit CV names without guessing unknown or test-set protocols.

    Generated scripts often report the concrete splitter rather than the broad
    category. Keep the original metric payload for review and freezing; this
    only checks whether its declared split belongs to the allowed category.
    """
    if not isinstance(value, str):
        return None
    key = re.sub(r"[\s-]+", "_", value.strip().lower())
    if key in _CV_SPLITS:
        return "cv"
    return key if key in ("train", "validation") else None


def selection_problem(metrics: Mapping) -> str | None:
    if "model_selected" not in metrics and "model_selection" not in metrics:
        return None  # Non-comparative tasks need not claim model selection.
    evidence = metrics.get("model_selection")
    if not isinstance(evidence, Mapping):
        return "model_selected 缺少 model_selection 比较依据，不能把模型名称写死后宣称已择优"
    scores = evidence.get("candidate_scores")
    if (
        not isinstance(scores, Mapping)
        or not scores
        or any(
            not isinstance(k, str)
            or not k.strip()
            or isinstance(v, bool)
            or not isinstance(v, (int, float))
            or (isinstance(v, float) and not math.isfinite(v))
            for k, v in scores.items()
        )
    ):
        return "model_selection.candidate_scores 必须是候选名到有限实测数值的非空映射"
    if evidence.get("direction") not in ("min", "max"):
        return "model_selection.direction 必须明确 min 或 max"
    if selection_split(evidence.get("split")) is None:
        return (
            "model_selection.split 必须声明 train/cv/validation 或明确的交叉验证方式"
            "（如 leave_one_group_out）；未知划分不能推定为交叉验证，不能用固定 test 择优"
        )
    if not isinstance(evidence.get("metric"), str) or not evidence["metric"].strip():
        return "model_selection.metric 必须说明比较指标"
    selected = metrics.get("model_selected")
    if not isinstance(selected, str) or selected not in scores:
        return "model_selected 必须对应 candidate_scores 中的候选名"
    best = (min if evidence["direction"] == "min" else max)(scores.values())
    if scores[selected] != best:
        return (
            f"model_selected={selected} 与 {evidence['direction']} 比较结果不一致，"
            "须由实测分数计算选中模型"
        )
    return None
