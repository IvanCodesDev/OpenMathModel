"""Deterministic consistency checks for reported model-selection evidence."""
import math
from collections.abc import Mapping


def selection_problem(metrics: Mapping) -> str | None:
    if "model_selected" not in metrics and "model_selection" not in metrics:
        return None  # Non-comparative tasks need not claim model selection.
    evidence = metrics.get("model_selection")
    if not isinstance(evidence, Mapping):
        return "model_selected 缺少 model_selection 比较依据，不能把模型名称写死后宣称已择优"
    scores = evidence.get("candidate_scores")
    if not isinstance(scores, Mapping) or not scores or any(
        not isinstance(k, str) or not k.strip() or isinstance(v, bool)
        or not isinstance(v, (int, float)) or (isinstance(v, float) and not math.isfinite(v)) for k, v in scores.items()
    ):
        return "model_selection.candidate_scores 必须是候选名到有限实测数值的非空映射"
    if evidence.get("direction") not in ("min", "max"):
        return "model_selection.direction 必须明确 min 或 max"
    if evidence.get("split") not in ("train", "cv", "validation"):
        return "model_selection.split 必须是 train/cv/validation，不能用固定 test 择优"
    if not isinstance(evidence.get("metric"), str) or not evidence["metric"].strip():
        return "model_selection.metric 必须说明比较指标"
    selected = metrics.get("model_selected")
    if not isinstance(selected, str) or selected not in scores:
        return "model_selected 必须对应 candidate_scores 中的候选名"
    best = (min if evidence["direction"] == "min" else max)(scores.values())
    if scores[selected] != best:
        return f"model_selected={selected} 与 {evidence['direction']} 比较结果不一致，须由实测分数计算选中模型"
    return None
