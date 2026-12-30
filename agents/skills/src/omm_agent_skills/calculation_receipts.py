"""Join a registered experiment to an independently constructed verification program."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from omm_agent_core.validation import review_evidence_status

from . import calculation_checks as calc
from .calculation_protocol import Calculation, bind_calculation


@dataclass(frozen=True)
class RankAgreement:
    """Membership and equal positions are separate facts, even at full overlap."""

    rows: int
    cutoff: int
    common: int
    same_top: int
    changed: int

    def describe(self) -> str:
        top = f"交换权重前后，前 {self.cutoff} 名"
        if not self.common:
            top += "没有共同成员"
        elif self.common == self.cutoff and self.same_top == self.cutoff:
            top += "的成员和顺序均相同"
        else:
            top += f"有 {self.common} 个共同成员，"
            top += f"其中 {self.same_top} 个名次不变" if self.same_top else "名次均有变化"
        if not self.changed:
            return f"{top}。全表 {self.rows} 个对象的名次均相同。"
        return f"{top}。全表 {self.rows} 个对象中，{self.changed} 个对象的名次发生变化。"


def rank_agreement(record: Mapping[str, Any]) -> RankAgreement | None:
    """Reject impossible counts or a record with incompatible rank columns."""
    spec, metrics = record.get("spec"), record.get("metrics")
    counts, rows = record.get("rank_counts"), record.get("rows")
    if (record.get("method") != "weighted_ranks" or not isinstance(spec, Mapping)
            or not isinstance(metrics, Mapping) or not isinstance(counts, Mapping)):
        return None
    columns, fields = record.get("columns"), spec.get("fields")
    if (not isinstance(fields, list) or len(fields) != 3 or not fields[0]
            or columns != [fields[0], "rank_main", "score_main", "rank_sensitivity",
                           "score_sensitivity"]
            or spec.get("metrics") != ["top_score", "overlap"]):
        return None
    cutoff, common = spec.get("top"), metrics.get("overlap")
    same, changed = counts.get("same_top"), counts.get("changed")
    if (type(rows) is not int or type(cutoff) is not int
            or type(same) is not int or type(changed) is not int
            or not 1 <= cutoff <= rows <= 25_000
            or (type(common) is not int and type(common) is not float)
            or not 0 <= same <= common <= cutoff
            or int(common) != common or common < 2 * cutoff - rows):
        return None
    # Each departing member and each replacement change their rank. When
    # the sets coincide, each block is a permutation with no single move.
    changed_outside = changed - (cutoff - same)
    if (not cutoff - common <= changed_outside <= rows - cutoff
            or (common == cutoff and 1 in (cutoff - same, changed_outside))):
        return None
    return RankAgreement(rows, cutoff, int(common), same, changed)


@dataclass(frozen=True)
class ClassificationCounts:
    """Test predictions and truth labels, pinned to the same calculation as the metrics."""

    baseline: int
    matrix: tuple[int, int, int, int]

    @property
    def actual(self) -> tuple[int, int]:
        a, b, c, d = self.matrix
        return a + b, c + d

    @property
    def correct(self) -> tuple[int, int]:
        return self.actual[self.baseline - 1], self.matrix[0] + self.matrix[3]


def classification_counts(record: Mapping[str, Any]) -> ClassificationCounts | None:
    """Read a verified record only if the independent class totals reconcile exactly."""
    if (record.get("method") != "majority" or record.get("rows") != 2
            or record.get("columns") != ["actual", "pred_1", "pred_2"]):
        return None
    detail = record.get("class_counts")
    spec, metrics, places = record.get("spec"), record.get("metrics"), record.get("places")
    if (not isinstance(detail, Mapping) or not isinstance(spec, Mapping)
            or not isinstance(metrics, Mapping) or type(places) is not int
            or not 0 <= places <= 12):
        return None
    votes, cells = detail.get("training"), detail.get("matrix")
    keys = spec.get("metrics")
    if (not isinstance(votes, list) or len(votes) != 2
            or not isinstance(cells, list) or len(cells) != 4
            or any(type(n) is not int or n < 0 for n in (*votes, *cells))
            or not 0 < sum(votes) < sum(votes) + sum(cells) <= 25_000
            or not isinstance(keys, list) or len(keys) != 3 or keys[2] != "n_test"
            or not all(isinstance(k, str) and k in metrics for k in keys)
            or len(set(keys)) != 3 or type(metrics["n_test"]) is not int
            or metrics["n_test"] != sum(cells)):
        return None
    a, b, c, d = cells
    counts = ClassificationCounts(1 if votes[0] >= votes[1] else 2, (a, b, c, d))
    for name, hits in zip(keys[:2], counts.correct, strict=True):
        value = metrics[name]
        if (type(value) not in (int, float) or not 0 <= value <= 1
                or abs(Fraction(str(value)) - Fraction(hits, sum(cells)))
                > Fraction(1, 2 * 10**places)):
            return None
    return counts


def calculation_record(
    calculation: Calculation, metrics: Mapping[str, Any], *, include_rank_counts: bool = True,
) -> dict[str, Any]:
    """The experiment node can issue this only for the executed registered script."""
    _, rows, _ = calculation.reference
    # Identifiers are result cells, not scalar metrics. Carry them through the
    # independently recomputed binding without promoting them to measurements.
    selected = []
    counts = {}
    ranking = {}
    key = calculation.spec["fields"][0]
    if calculation.method.__name__ == "weighted_ranks":
        selected = [r[key] for r in rows if r["rank_main"] == 1]
        if include_rank_counts:
            cutoff = calculation.spec["top"]
            ranking = {
                "same_top": sum(
                    r["rank_main"] == r["rank_sensitivity"] <= cutoff for r in rows
                ),
                "changed": sum(r["rank_main"] != r["rank_sensitivity"] for r in rows),
            }
    elif calculation.method.__name__ == "pair_gain":
        selected = [rows[0][key + suffix] for suffix in ("1", "2")]
    elif calculation.method.__name__ == "majority" and calculation.training_votes:
        counts = {"training": list(calculation.training_votes),
                  "matrix": [r[k] for r in rows for k in ("pred_1", "pred_2")]}
    return {
        "method": calculation.method.__name__,
        "input_sha256": calculation.digest,
        "spec": calculation.spec,
        "places": calculation.places,
        "metrics": {k: metrics[k] for k in calculation.spec["metrics"]},
        "columns": list(rows[0]),
        "rows": len(rows),
        **({"selected_ids": selected} if selected else {}),
        **({"class_counts": counts} if counts else {}),
        **({"rank_counts": ranking} if ranking else {}),
    }


def reviewed_rerun(stage: Mapping[str, Any]) -> bool:
    """Only cite results that pass the same contradiction checks as run reports."""
    return not review_evidence_status(stage)


def calculation_binding(
    record: Mapping[str, Any], artifact_id: str, digest: str, evidence: str,
) -> str:
    """Include the raw input, rule parameters, measured values and exact adopted result.

    The verifier derives this from its own binding of the question and raw
    input. It must never copy the record attached to the experiment.
    """
    data = json.dumps([record, artifact_id, digest, evidence], ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf8")).hexdigest()


def _valid_record(record: dict[str, Any]) -> bool:
    """Check the shape used by paper consumers before trusting a joined receipt.

    This is not a substitute for recomputing the results from the raw file.
    In particular, a matching digest alone does not make a Boolean a count,
    a partial schema usable or an unknown method a registered calculation.
    """
    method, spec = record.get("method"), record.get("spec")
    places, rows = record.get("places"), record.get("rows")
    widths = {"fifo": 3, "majority": 3, "weighted_ranks": 3, "rolling": 2, "pair_gain": 4}
    if (not isinstance(method, str) or method not in widths or not isinstance(spec, Mapping)
            or type(rows) is not int or not 1 <= rows <= 25_000
            or type(places) is not int or not 0 <= places <= 12
            or not isinstance(record.get("input_sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", record["input_sha256"])):
        return False
    fields, keys = spec.get("fields"), spec.get("metrics")
    if (not isinstance(fields, list) or len(fields) != widths[method]
            or not isinstance(keys, list) or len(keys) != (3 if method == "majority" else 2)
            or not all(isinstance(n, str) and re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,40}", n)
                       for n in (*fields, *keys))
            or len(set(fields)) != len(fields) or len(set(keys)) != len(keys)
            or any(type(spec[k]) is not bool for k in (
                "integer_id", "match_roles", "point_outcome", "binary_feature", "daily_traffic",
                "extended_precision",
            ) if k in spec)):
        return False
    key = fields[0]
    selected = record.get("selected_ids")
    if method not in ("weighted_ranks", "pair_gain") and "selected_ids" in record:
        return False
    if method == "rolling":
        if (type(spec.get("size")) is not int or rows != spec["size"]
                or type(spec.get("window")) is not int or not 0 < spec["window"] <= 25_000 - rows):
            return False
        columns = [key, "actual", "predicted_last", "predicted_mean"]
    elif method == "majority":
        if (type(spec.get("groups")) is not int or not 0 < spec["groups"] < 25_000
                or rows != 2 or keys[2] != "n_test"):
            return False
        columns = ["actual", "pred_1", "pred_2"]
    elif method == "fifo":
        servers = spec.get("servers")
        if (not isinstance(servers, list) or len(servers) != 2
                or not all(type(n) is int and 1 <= n <= 64 for n in servers)
                or servers[0] == servers[1]
                or spec.get("time_unit") not in (None, "毫秒", "秒", "分钟", "小时")):
            return False
        columns = [key, keys[0], f"server_{servers[0]}", keys[1], f"server_{servers[1]}"]
    elif method == "pair_gain":
        if (rows != 1 or keys != ["best_gain", "total_miles"]
                or not isinstance(spec.get("budget"), str)
                or not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,6})?", spec["budget"])
                or not isinstance(selected, list) or len(selected) != 2
                or not all(type(i) is int for i in selected)
                or not 0 <= selected[0] < selected[1] < 10**15):
            return False
        columns = [*keys, key + "1", key + "2"]
    else:
        weights = spec.get("weights")
        if (keys != ["top_score", "overlap"]
                or type(spec.get("top")) is not int or not 1 <= spec["top"] <= rows
                or not isinstance(weights, list) or len(weights) != 2
                or not all(isinstance(w, str) and re.fullmatch(r"0\.[0-9]{1,8}", w)
                           for w in weights)
                or sum(map(Fraction, weights)) != 1
                or not isinstance(selected, list) or len(selected) != 1
                or not isinstance(selected[0], str) or not selected[0].strip()):
            return False
        columns = [key, "rank_main", "score_main", "rank_sensitivity", "score_sensitivity"]
    return record.get("columns") == columns and len(set(columns)) == len(columns)


def _check_links(report: Mapping[str, Any], expected: set[str], method: str) -> bool:
    """Separate required comparisons, direct observations and partial supporting checks."""
    observed: dict[str, str] = {}
    for row in report["checks"]:
        key, assumption = row["id"], row.get("assumption_id")
        if key in expected:
            if assumption is not None:
                return False
        elif key in {"support_partition", "support_testing"} and method == "majority":
            if assumption is not None or not report.get("unverified_assumptions"):
                return False
        elif (re.fullmatch(r"observed_\d+", key) and isinstance(assumption, str)
              and assumption.strip() and assumption not in observed):
            observed[assumption] = key
        else:
            return False
    if set(observed.values()) != {f"observed_{i}" for i in range(len(observed))}:
        return False
    # Some older records only have the check rows. They can attest to the
    # calculation, but the full replay still requires coverage for every premise.
    if "assumption_coverage" not in report:
        return True
    coverage = report["assumption_coverage"]
    if not isinstance(coverage, list):
        return False
    linked: set[str] = set()
    for item in coverage:
        if not isinstance(item, Mapping):
            return False
        ident = item.get("id")
        if (not isinstance(ident, str) or not ident.strip() or ident in linked
                or not isinstance(item.get("text"), str) or not item["text"].strip()):
            return False
        linked.add(ident)
        if ident in observed:
            if item.get("passed") is not True or item.get("check_ids") != [observed[ident]]:
                return False
        elif item.get("passed") is not None or item.get("check_ids") != []:
            return False
    return linked.issuperset(observed)


def checked_calculation(
    experiment: Mapping[str, Any], report: Mapping[str, Any],
) -> dict[str, Any] | None:
    """A stale or partial verification must not stand in for the current computation."""
    output = experiment.get("calculation_output_sha256")
    record = experiment.get("calculation_record")
    evidence = experiment.get("calculation_evidence")
    inputs = experiment.get("replay_inputs")
    paths = experiment.get("adopted_output_paths")
    if (not isinstance(record, dict) or not _valid_record(record)
            or not isinstance(output, Mapping) or len(output) != 1
            or not isinstance(evidence, str) or not evidence.strip()
            or not isinstance(inputs, Mapping) or not isinstance(paths, Mapping)
            or experiment.get("implementation_method") != "registered_calculation"
            or report.get("verification_method") != "raw_table_recalculation"
            or report.get("status") != "passed" or report.get("executed") is not True
            or type(report.get("checks_failed")) is not int or report.get("checks_failed") != 0
            or report.get("failed_checks")
            or report.get("execution_issue") or report.get("criterion_issue")
            or not reviewed_rerun(experiment) or not reviewed_rerun(report)):
        return None
    ident, digest = next(iter(output.items()))
    pins = inputs.get("attachments")
    if (not isinstance(ident, str) or not ident or not isinstance(digest, str)
            or not re.fullmatch("[0-9a-f]{64}", digest)
            or not isinstance(pins, list) or len(pins) != 1 or not isinstance(pins[0], Mapping)
            or not pins[0].get("sha256") or pins[0]["sha256"] != record.get("input_sha256")
            or paths.get(ident) not in ("results.csv", "results/results.csv")):
        return None
    metrics = experiment.get("metrics")
    try:
        expected_binding = calculation_binding(record, ident, digest, evidence)
        if (report.get("calculation_binding") != expected_binding
                or not isinstance(metrics, Mapping) or not metrics
                or metrics != record.get("metrics")
                or not all(type(v) in (float, int) and math.isfinite(v)
                           and type(v) is type(record["metrics"][k])
                           for k, v in metrics.items())):
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    # Only the exact registered script can issue the binding above. Check the
    # reported comparisons too, including the first column in keyless tables.
    spec = record["spec"]
    columns = record["columns"]
    rows = report.get("checks")
    if (set(spec["metrics"]) != set(metrics)
            or not isinstance(rows, list) or not rows or type(report.get("checks_total")) is not int
            or report.get("checks_total") != len(rows)
            or any(not isinstance(c, Mapping) or c.get("passed") is not True
                   or not isinstance(c.get("id"), str) or not c["id"].strip() for c in rows)
            or len({c["id"] for c in rows}) != len(rows)):
        return None
    ids = {c["id"] for c in rows if c.get("operator") == "==" and all(
        type(c.get(k)) in (float, int) and c[k] == 0 for k in ("value", "threshold")
    )}
    expected = {"recalc_rows", *("recalc_metric_" + k for k in metrics)}
    if record.get("method") != "pair_gain":
        expected.add("recalc_keys")
        columns = columns[1:]
    expected.update("recalc_column_" + k for k in columns)
    if (len(ids) != len(rows) or not expected <= ids
            or not _check_links(report, expected, record["method"])
            or ("class_counts" in record and not classification_counts(record))
            or ("rank_counts" in record and not rank_agreement(record))):
        return None
    return {**record, "artifact_id": ident, "sha256": digest}


def pending_verification(report: Mapping[str, Any]) -> bool:
    """Current success cannot retire an earlier failed check that was not repeated."""
    comparison = report.get("round_comparison")
    if comparison is not None and (
        not isinstance(comparison, Mapping)
        or comparison.get("not_rechecked") or comparison.get("still_failing")
    ):
        return True
    return any(report.get(key) for key in (
        "not_rechecked", "uncovered_focus", "unverified_assumptions", "limitations",
    ))


def replay_registered_checks(
    goal: str,
    experiment: Mapping[str, Any],
    validation: Mapping[str, Any],
    focus: Sequence[Mapping[str, Any]],
    original: bytes,
    table: bytes,
) -> dict[str, Any]:
    """Recompute registered comparisons in process without executing archived verifier code.

    The caller verifies the adopted stage versions, plan and delivery. A successful
    experiment replay alone cannot establish that the original checks were measured.
    """
    report = validation.get("robustness")
    if (not isinstance(report, Mapping)
            or not (record := checked_calculation(experiment, report))):
        raise ValueError("No reviewed raw-table verification bound to this experiment")
    if (validation.get("verdict") != "pass" or pending_verification(report)
            or report.get("review", {}).get("reportable_checks")):
        raise ValueError("Validation has outstanding qualifications or unverified assumptions")
    if (hashlib.sha256(original).hexdigest() != record["input_sha256"]
            or hashlib.sha256(table).hexdigest() != record["sha256"]):
        raise ValueError("Registered calculation input or output digest mismatch")
    uploads = experiment["replay_inputs"]["attachments"]
    filename = "data/" + str(uploads[0].get("name") or "")
    text = original.decode("utf-8-sig")
    bound = bind_calculation(goal, [filename], uploads, lambda _: text)
    metrics = experiment["metrics"]
    # A legacy receipt did not bind positional counts. Reproduce the original
    # fields only, never backfill the numbers into a previous manuscript.
    if (not bound or set(bound.spec["metrics"]) != set(metrics)
            or calculation_record(
                bound, metrics, include_rank_counts="rank_counts" in record,
            ) != experiment["calculation_record"]):
        raise ValueError("The recorded calculation does not match the task and source")

    if (not isinstance(focus, (list, tuple))
            or any(not isinstance(row, Mapping) or not all(
                isinstance(row.get(k), str) and row[k].strip() for k in ("id", "text")
            ) for row in focus)):
        raise ValueError("Invalid adopted assumption ID or text")
    statements = {row["id"]: row["text"] for row in focus}
    scans = bound.observation_types(list(statements), statements)
    if len(scans) != len(focus):
        raise ValueError("The adopted plan has assumptions without a unique registered check")
    outputs = calc.read_records(table.decode("utf-8-sig"), limit=calc.RESULT_CHAR_LIMIT)
    fresh = calc.compare_results(bound.reference, outputs, metrics, bound.places)
    observed = calc.check_observations(calc.read_records(text), bound.spec, scans, fresh)
    fresh.extend(observed)
    archived = {row["id"]: row for row in report["checks"]}
    if set(archived) != {row["id"] for row in fresh}:
        raise ValueError("Recorded and recomputed check IDs differ")
    for row in fresh:
        stored = archived[row["id"]]
        if (row["passed"] is not True
                or any(stored.get(k) != row.get(k) for k in (
                    "value", "threshold", "operator", "passed", "assumption_id",
                ))
                or any(type(stored.get(k)) not in (int, float) for k in ("value", "threshold"))):
            raise ValueError(f"Measured check differs from the original: {row['id']}")
    coverage = report.get("assumption_coverage", [])
    if not isinstance(coverage, list) or len(coverage) != len(observed) or any(
        not isinstance(prior, Mapping)
        or prior.get("id") != now["assumption_id"] or prior.get("passed") is not True
        or prior.get("text") != statements[now["assumption_id"]]
        or prior.get("check_ids") != [now["id"]]
        for prior, now in zip(coverage, observed, strict=True)
    ):
        raise ValueError("Recorded assumption coverage differs from the adopted plan")
    return {
        "method": record["method"], "result_rows": len(outputs),
        "input_sha256": record["input_sha256"], "result_sha256": record["sha256"],
        "checks": [row["id"] for row in fresh],
        "assumptions": {row["assumption_id"]: row["id"] for row in observed},
    }
