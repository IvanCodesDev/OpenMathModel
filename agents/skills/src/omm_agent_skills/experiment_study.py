"""Bounded Python studies. Only JSON evidence crosses back from the sandbox."""

import hashlib
import json
import math
import re
from functools import lru_cache
from pathlib import Path

from .study_runtime import _omm_trials

_BEGIN = "# --- OMM managed study v1 ---"
_END = "# --- end OMM managed study ---"
_FIELDS = {
    "grid",
    "metric",
    "direction",
    "seeds",
    "ablations",
    "sensitivity",
    "max_evaluations",
    "interactions",
    "distribution_shifts",
}


def _name(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z_]\w{0,39}", value)


def _number(value):
    return type(value) in (float, int) and abs(value) <= 1e100


def _axis(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 24:
        return False
    if not (
        all(_number(v) for v in values)
        or all(isinstance(v, bool) for v in values)
        or all(isinstance(v, str) and v.strip() and len(v) <= 48 for v in values)
    ):
        return False
    return len(set(values)) == len(values)


def _interactions(pairs, sensitivity):
    if not isinstance(pairs, list) or len(pairs) > 12:
        raise ValueError("interactions 应为参数对列表，联合扰动最多 12 组")
    result = []
    for pair in pairs:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not all(map(_name, pair))
            or pair[0] == pair[1]
            or not set(pair) <= sensitivity.keys()
        ):
            raise ValueError("每对交互参数须为两个已登记单参数扰动的不同参数")
        ordered = sorted(pair)
        if ordered in result:
            raise ValueError("交互参数对不能重复或反向重复")
        result.append(ordered)
    count = sum(len(sensitivity[a]) * len(sensitivity[b]) for a, b in result)
    if count > 12:
        raise ValueError("所有参数对的联合扰动组合不能超过 12 组")
    return sorted(result), count


def _shifts(scenarios, metric, direction):
    if not isinstance(scenarios, dict) or len(scenarios) > 8:
        raise ValueError("distribution_shifts 最多包含 8 个群体占比情景")
    if scenarios and (metric.lower(), direction) not in {
        ("mae", "min"),
        ("mse", "min"),
        ("rmse", "min"),
        ("accuracy", "max"),
    }:
        raise ValueError("群体重加权仅支持最小化 MAE、MSE、RMSE 或最大化 accuracy")
    groups = None
    for name, shares in scenarios.items():
        if (
            not _name(name)
            or not isinstance(shares, dict)
            or not 2 <= len(shares) <= 8
            or not all(isinstance(g, str) and re.fullmatch(r"[\w-]{1,32}", g) for g in shares)
            or not all(_number(w) and 0 <= w <= 1 for w in shares.values())
            or not math.isclose(math.fsum(shares.values()), 1, abs_tol=1e-10, rel_tol=0)
        ):
            raise ValueError("每个情景须指定 2 至 8 个群体的非负占比，总和为 1")
        if groups is not None and shares.keys() != groups:
            raise ValueError("各情景必须覆盖相同的群体")
        groups = shares.keys()
    return {name: dict(sorted(shares.items())) for name, shares in sorted(scenarios.items())}


def study_plan(raw):
    """Normalize before either submitting work or generating any source."""
    if not isinstance(raw, dict) or raw.keys() - _FIELDS:
        raise ValueError("experiment_study 必须是只含已知字段的对象")
    metric, direction = raw.get("metric"), raw.get("direction")
    if not _name(metric) or direction not in ("min", "max"):
        raise ValueError("需要指标名 metric 和优化方向 direction（min 或 max）")
    grid = raw.get("grid")
    if (
        not isinstance(grid, dict)
        or not 1 <= len(grid) <= 8
        or not all(_name(k) and _axis(v) for k, v in grid.items())
    ):
        raise ValueError("grid 需要 1 至 8 个参数，每个参数提供同类型且不重复的有限候选值")
    count = math.prod(map(len, grid.values()))
    if not 2 <= count <= 24:
        raise ValueError("网格须包含 2 至 24 组候选参数")
    seeds = raw.get("seeds", [42])
    if (
        not isinstance(seeds, list)
        or not 1 <= len(seeds) <= 8
        or not all(type(s) is int and 0 <= s < 2**32 for s in seeds)
        or len(set(seeds)) != len(seeds)
    ):
        raise ValueError("seeds 需要 1 至 8 个不重复的 uint32 种子")
    ablations = raw.get("ablations", [])
    if (
        not isinstance(ablations, list)
        or len(ablations) > 8
        or not all(map(_name, ablations))
        or len(set(ablations)) != len(ablations)
    ):
        raise ValueError("ablations 最多包含 8 个不同的组件名")
    sensitivity = raw.get("sensitivity", {})
    if not isinstance(sensitivity, dict) or not sensitivity.keys() <= grid.keys():
        raise ValueError("sensitivity 只能扰动网格内的数值参数")
    for key, offsets in sensitivity.items():
        if (
            not _axis(offsets)
            or not all(map(_number, offsets + grid[key]))
            or 0 in offsets
            or any(len({v, *(v + d for d in offsets)}) != len(offsets) + 1 for v in grid[key])
        ):
            raise ValueError("敏感性分析须指定有限、非零且可区分的数值增量")
    pairs, joint = _interactions(raw.get("interactions", []), sensitivity)
    shifts = _shifts(raw.get("distribution_shifts", {}), metric, direction)
    limit = raw.get("max_evaluations", 64)
    if type(limit) is not int or not 1 <= limit <= 64:
        raise ValueError("max_evaluations 应为 1 至 64 的整数")
    total = (count + len(ablations) + sum(map(len, sensitivity.values())) + joint) * len(seeds)
    if total > limit:
        raise ValueError(f"每次运行需 {total} 次验证评估，超过上限 {limit}")
    return dict(
        metric=metric,
        direction=direction,
        grid=dict(sorted(grid.items())),
        seeds=seeds,
        ablations=ablations,
        sensitivity=dict(sorted(sensitivity.items())),
        max_evaluations=limit,
        **({"interactions": pairs} if pairs else {}),
        **({"distribution_shifts": shifts} if shifts else {}),
    )


def study_brief(plan):
    shifts = plan.get("distribution_shifts")
    returns = " (验证指标数值, 验证划分指纹字符串)。"
    if shifts:
        groups = list(next(iter(shifts.values())))
        returns = (
            " (验证指标数值, 验证划分指纹字符串, 分组统计字典)。"
            f"每次验证按 {groups} 分组，每个样本恰属一组。"
            "字典的每个值为 [该组样本数, 该组实测指标]，使用未舍入的分数。"
            "每组至少一条，不能虚构或填零。分组依据不得随模型参数变化。"
            "框架自动按目标占比计算情景得分，回调只报告原始分布。"
        )
    return (
        "\n本次已登记自动参数实验，以下约定优先于常规指标打印要求。固定计划为 "
        + json.dumps(plan, ensure_ascii=False)
        + "\n定义两个函数，框架在脚本末尾自动调用。"
        "不要手写搜索循环、调用函数或打印 OMM_METRICS_JSON。"
        "\n1. omm_evaluate(params, disabled, seed) 每次独立拟合并返回"
        + returns
        + "只在原训练集内划分验证集，按 seed 固定切分，指纹只取验证行标识，不能包含参数或分数。"
        "使用传入的参数字典，disabled 为 None 时启用全部组件，用 == 匹配并移除单个组件。"
        "仅在拟合完成后读取模型系数。"
        "同种子须共享划分与评估口径，不得读测试标签或写文件。"
        "\n2. omm_finalize(params) 仅对胜出参数完成一次正式实验，保存 results.csv 等产物，"
        "返回含核心指标、实测基线和 checks 的非空字典。框架追加 model_selected、model_selection、"
        "experiment_study 并写入 results_study.json。不要返回模型对象或设置这些保留字段。"
        "说明中区分验证分与最终指标，degradation 为正表示变差。"
    )


def robustness_summary(study):
    """Carry signed effects and limitations into validation and writing."""
    lines = []
    if "interactions" in study:
        effects = study["interactions"]
        peak = max(effects, key=lambda row: abs(row["interaction"]))
        offsets = json.dumps(peak["offsets"], ensure_ascii=False)
        lines.append(
            f"共核对 {len(effects)} 组双参数扰动。交互效应绝对值最大的一组增量为 {offsets}，"
            f"联合退化量 {peak['degradation']:.6g}，扣除两项单独退化量后的差为 "
            f"{peak['interaction']:.6g}。正值表示额外退化，不代表统计显著。"
        )
    if "worst_shift" in study:
        name = study["worst_shift"]
        worst = study["distribution_shifts"][name]
        lines.append(
            f"假设各组内表现不变，登记占比中表现最差的情景为 {name}，"
            f"重加权验证均分 {worst['mean']:.6g}，相对原始验证的退化量 "
            f"{worst['degradation']:.6g}。该估计不能代表新分布实测结果。"
        )
    return lines


@lru_cache(maxsize=1)
def _runtime():
    return Path(__file__).with_name("study_runtime.py").read_text(encoding="utf-8")


def study_source(code, plan):
    """Attach before history and publication. A reviewed rerun stays byte-identical."""
    body, marker, tail = code.partition("\n" + _BEGIN + "\n")
    if marker and (not tail.rstrip().endswith(_END) or "\n" + _BEGIN + "\n" in tail):
        raise ValueError("请保留框架管理的实验尾段，或只提交用户脚本部分")
    call = f"_omm_execute({plan!r}, omm_evaluate, omm_finalize)"
    return f"{body.rstrip()}\n\n{_BEGIN}\n{_runtime()}\n{call}\n{_END}\n"


def study_excerpt(code, path):
    """Only elide the exact bundled library, retaining the callbacks and pinned invocation."""
    if _BEGIN not in code:
        return code
    library = f"\n{_BEGIN}\n{_runtime()}\n"
    head, marker, tail = code.partition(library)
    if not marker or not tail.startswith("_omm_execute(") or not tail.endswith(_END + "\n"):
        return code
    return (
        head
        + "\n# 已省略框架自带的实验调度函数，完整脚本可通过 ws_read 读取 "
        + path
        + "。按验证均分择优，之后才计算消融、扰动与重加权，最后调用一次 omm_finalize。\n"
        + tail
    )


def _canonical(data):
    return json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":"))


def verify_study(plan, evidence):
    """Reconstruct every expected variant from the scores without running user code."""
    try:
        if "results_study.json" not in evidence.files:
            return False, "缺少 results_study.json，请完整执行两个回调"
        text = evidence.read_text("results_study.json")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        run = evidence.last_run
        if not run or not any(
            run.artifact_paths.get(ref.artifact_id) == "results_study.json" and ref.sha256 == digest
            for ref in run.artifacts
        ):
            return False, "本轮未采集到与参数实验记录一致的产物"
        ledger = json.loads(text)
        if _canonical(ledger["plan"]) != _canonical(plan):
            return False, "参数实验计划发生变化"
        trials = ledger["trials"]
        if not isinstance(trials, list) or len(trials) > plan["max_evaluations"]:
            return False, "参数实验记录数量异常"
        rows = iter(trials)

        def recorded(params, disabled, seed):
            row = next(rows)
            if plan.get("distribution_shifts"):
                return row["score"], row["split"], row["groups"]
            return row["score"], row["split"]

        summary, expected = _omm_trials(plan, recorded)
        if _canonical(expected) != _canonical(trials):
            return False, "参数实验记录缺失或与配对顺序、条件不符"
        for key, value in summary.items():
            if _canonical(evidence.metrics.get(key)) != _canonical(value):
                return False, f"{key} 与逐次验证记录不符"
        return True, f"已核对 {len(trials)} 次验证记录，选中 {summary['model_selected']}"
    except (KeyError, StopIteration, ValueError, TypeError, OverflowError, OSError, RecursionError):
        return False, "参数实验记录不可读、不完整或验证划分不一致"
