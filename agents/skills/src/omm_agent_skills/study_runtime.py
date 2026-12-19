"""Standard-library runner embedded verbatim in standalone experiment scripts."""


def _omm_group_scores(observed, groups, metric, score):
    """Validate sufficient statistics for the original, unweighted validation split."""
    import math
    import numbers

    if not isinstance(observed, dict) or observed.keys() != groups:
        raise ValueError("return validation group counts and scores for all registered groups")
    result = {}
    for name in sorted(groups):
        pair = observed[name]
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("group statistics must be [count, score]")
        count, value = pair
        if (
            isinstance(count, bool)
            or not isinstance(count, numbers.Integral)
            or not 0 < count <= 2**53
        ):
            raise ValueError("each validation group must have a positive integer count")
        if isinstance(value, bool) or not isinstance(value, numbers.Real):
            raise ValueError("invalid group score")
        value = float(value)
        if not math.isfinite(value) or value < 0:
            raise ValueError("invalid group error")
        if metric == "accuracy" and (
            value > 1
            or not math.isclose(
                value * int(count), round(value * int(count)), rel_tol=0, abs_tol=1e-6
            )
        ):
            raise ValueError("group accuracy must correspond to an integer number correct")
        result[name] = [int(count), value]
    counts = {name: pair[0] for name, pair in result.items()}
    if not math.isclose(_omm_mix(result, counts, metric), score, abs_tol=1e-10, rel_tol=1e-7):
        raise ValueError("group scores do not reproduce the original validation score")
    return result, counts


def _omm_mix(groups, weights, metric):
    import math

    total = math.fsum(weights.values())
    if metric == "rmse":
        # Pool squared errors. Averaging group roots would underestimate the loss.
        return math.hypot(*(math.sqrt(w / total) * groups[g][1] for g, w in weights.items()))
    return math.fsum((w / total) * groups[g][1] for g, w in weights.items())


def _omm_trials(plan, evaluate):
    """Schedule paired validation trials. On the host evaluate only reads the ledger."""
    import hashlib
    import itertools
    import json
    import math
    import statistics

    seeds = plan["seeds"]
    rows = []
    splits = {}
    shifts = plan.get("distribution_shifts", {})
    metric = plan["metric"].lower()
    group_counts = {}

    def measure(kind, label, params, disabled=None):
        scores = []
        for seed in seeds:
            outcome = evaluate(dict(params), disabled, seed)
            if shifts:
                score, split, observed = outcome
            else:
                score, split = outcome
            if isinstance(score, (bool, str, bytes)):
                raise ValueError("score must be a finite validation number")
            score = float(score)
            if not math.isfinite(score):
                raise ValueError("non-finite validation score")
            if (
                not isinstance(split, str)
                or not split.strip()
                or len(split) > 128
                or split.strip().lower() in {"test", "holdout", "test_set"}
            ):
                raise ValueError("return a short nonempty validation split fingerprint")
            if splits.setdefault(seed, split) != split:
                raise ValueError("validation split changed within a paired seed")
            extra = {}
            if shifts:
                groups, counts = _omm_group_scores(
                    observed, next(iter(shifts.values())).keys(), metric, score
                )
                if group_counts.setdefault(seed, counts) != counts:
                    raise ValueError("validation group counts changed within a paired seed")
                extra["groups"] = groups
            scores.append(score)
            rows.append(
                dict(
                    kind=kind,
                    label=label,
                    params=params,
                    disabled=disabled,
                    seed=seed,
                    split=split,
                    score=score,
                    **extra,
                )
            )
        return scores

    grid = plan["grid"]
    direction = plan["direction"]
    candidates = {}
    means = {}
    for index, values in enumerate(itertools.product(*grid.values()), 1):
        label = f"grid_{index}"
        params = dict(zip(grid, values, strict=True))
        scores = measure("grid", label, params)
        candidates[label] = (params, scores)
        means[label] = statistics.mean(scores)
    # Dict insertion order fixes the tie-break independently of model narration.
    winner = (min if direction == "min" else max)(means, key=means.get)
    best, reference = candidates[winner]
    sign = 1 if direction == "min" else -1

    def contrast(scores):
        losses = [sign * (new - old) for new, old in zip(scores, reference, strict=True)]
        return dict(
            mean=statistics.mean(scores),
            degradation=statistics.mean(losses),
            paired_sd=statistics.pstdev(losses),
        )

    ablations = {}
    for name in plan["ablations"]:
        ablations[name] = contrast(measure("ablation", name, best, name))
    sensitivity = {}
    singles = {}
    for name, offsets in plan["sensitivity"].items():
        changes = []
        for offset in offsets:
            value = best[name] + offset
            variant = {**best, name: value}
            scores = measure("sensitivity", name, variant)
            singles[name, offset] = scores
            changes.append(dict(value=value, offset=offset, **contrast(scores)))
        sensitivity[name] = changes

    interactions = []
    for a, b in plan.get("interactions", []):
        for da, db in itertools.product(plan["sensitivity"][a], plan["sensitivity"][b]):
            variant = {**best, a: best[a] + da, b: best[b] + db}
            scores = measure("interaction", f"{a}+{b}", variant)
            # Signed difference of differences, paired before aggregation.
            excess = [
                sign * ((joint - first) - (second - base))
                for joint, first, second, base in zip(
                    scores, singles[a, da], singles[b, db], reference, strict=True
                )
            ]
            interactions.append(
                dict(
                    offsets={a: da, b: db},
                    interaction=statistics.mean(excess),
                    interaction_sd=statistics.pstdev(excess),
                    **contrast(scores),
                )
            )

    digest = hashlib.sha256(
        json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    split_digest = hashlib.sha256(json.dumps(splits, sort_keys=True).encode()).hexdigest()
    study = dict(
        plan_sha256=digest,
        splits_sha256=split_digest,
        evaluations=len(rows),
        seeds=seeds,
        trial_scores=[row["score"] for row in rows],
        selected_params=best,
        validation_mean=means[winner],
        validation_sd=statistics.pstdev(reference),
        validation_worst=(max if direction == "min" else min)(reference),
        ablations=ablations,
        sensitivity=sensitivity,
    )
    if interactions:
        study["interactions"] = interactions
    if shifts:
        matched = [r["groups"] for r in rows if r["kind"] == "grid" and r["label"] == winner]
        scenarios = {}
        for name, weights in shifts.items():
            scores = [_omm_mix(groups, weights, metric) for groups in matched]
            scenarios[name] = dict(scores=scores, **contrast(scores))
        study["distribution_shifts"] = scenarios
        study["selected_groups"] = matched
        study["worst_shift"] = max(scenarios, key=lambda n: scenarios[n]["degradation"])
    selection = dict(
        metric=plan["metric"], direction=direction, split="validation", candidate_scores=means
    )
    return dict(model_selected=winner, model_selection=selection, experiment_study=study), rows


def _omm_execute(plan, evaluate, finalize):
    import json
    import random
    import sys

    def reset(seed):
        random.seed(seed)
        if "numpy" in sys.modules:
            sys.modules["numpy"].random.seed(seed)

    def paired(params, disabled, seed):
        reset(seed)
        return evaluate(params, disabled, seed)

    summary, rows = _omm_trials(plan, paired)
    reset(plan["seeds"][0])
    metrics = finalize(dict(summary["experiment_study"]["selected_params"]))
    if not isinstance(metrics, dict) or not metrics or metrics.keys() & summary.keys():
        raise ValueError(
            "omm_finalize must return a nonempty metrics dict without reserved selection keys"
        )

    def scalar(value):
        if "numpy" in sys.modules and isinstance(value, sys.modules["numpy"].generic):
            return value.item()
        raise TypeError("return JSON-compatible metrics")

    line = json.dumps(
        {**metrics, **summary},
        default=scalar,
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    with open("results_study.json", "w", encoding="utf-8") as handle:
        json.dump(dict(plan=plan, trials=rows), handle, allow_nan=False, ensure_ascii=False)
    print("OMM_METRICS_JSON:", line)
