"""Join a registered experiment to an independently constructed verification program."""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from fractions import Fraction
from typing import Any

from omm_agent_core.validation import review_evidence_status

from . import calculation_checks as calc
from .calculation_protocol import Calculation, bind_calculation, delivery_statement


@dataclass(frozen=True)
class TimeCounts:
    """Descriptive counts for one nonnegative time column, before simulation."""

    rows: int
    zero: int
    fractional: int

    def describe(self, column: str) -> str:
        return (
            f"原表 {column} 共 {self.rows} 行，其中负值 0 行、零值 {self.zero} 行、"
            f"正值 {self.rows - self.zero} 行。正值中含非零小数部分的有 {self.fractional} 行。"
        )


def time_measurements(record: Mapping[str, Any]) -> dict[str, TimeCounts]:
    """Do not use a partial profile, or infer actual times from simulated waits."""
    spec, rows = record.get("spec"), record.get("rows")
    counts = record.get("time_counts")
    if (record.get("method") != "fifo" or type(rows) is not int or not 1 <= rows <= 25_000
            or not isinstance(spec, Mapping) or not isinstance(counts, Mapping)):
        return {}
    fields = spec.get("fields")
    if (not isinstance(fields, list) or len(fields) != 3
            or any(not isinstance(k, str) or not re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,40}", k)
                   for k in fields) or len(set(fields)) != 3 or set(counts) != set(fields[1:])):
        return {}
    result = {}
    for column in fields[1:]:
        pair = counts[column]
        if (not isinstance(pair, Mapping) or set(pair) != {"zero", "fractional"}
                or any(type(n) is not int or not 0 <= n <= rows for n in pair.values())
                or pair["zero"] + pair["fractional"] > rows):
            return {}
        result[column] = TimeCounts(rows, pair["zero"], pair["fractional"])
    return result


@dataclass(frozen=True)
class DailySpan:
    """Inclusive test bounds. Each prediction uses strictly earlier observations."""

    first: date
    last: date
    input_rows: int
    window: int

    @property
    def size(self) -> int:
        return (self.last - self.first).days + 1

    @property
    def history_start(self) -> date:
        return self.first - timedelta(days=self.window)

    def interval(self) -> str:
        day = timedelta(days=1)
        return calc.rolling_interval(
            self.first, self.last, self.size, self.history_start, self.first - day, self.last - day,
        )

    def matches_scan(self, record: Mapping[str, Any], evidence: object) -> bool:
        """Cross-check the structured bounds against the three raw-input scans."""
        if not isinstance(evidence, str):
            return False
        fields = record["spec"].get("fields")
        if (not isinstance(fields, list) or len(fields) != 2 or fields[0] == fields[1]
                or not all(isinstance(s, str) and re.fullmatch(r"[A-Za-z][\w]{0,40}", s, re.ASCII)
                           for s in fields)):
            return False
        day, value = fields
        lines = evidence.splitlines()
        columns = [day, "actual", "predicted_last", "predicted_mean"]
        if (len(lines) != 5 or record.get("columns") != columns
                or lines[0] != delivery_statement(self.size, columns)
                or lines[1] != self.interval()):
            return False
        return (
            lines[2] == (
                "原表扫描实测日期间隔不等于一天的相邻对数为 0。"
                f"已按日期排序，核查 {self.input_rows} 行中相邻日期的间隔，含重复日期。"
                "仅判断原表首末日期间的连续性，不推断观测期外有无漏采。"
            )
            and lines[3] == (
                "原表扫描实测首个测试日之前所需窗口的缺少日期数为 0。"
                f"首个测试日为 {self.first}，在它之前的 {self.window} 天中，"
                f"有 {self.window} 个不同日期实际出现。只核对预测时已有的历史。"
            )
            and lines[4] == (
                "原表扫描实测原表的记录缺口、异常日期间隔与无效数值合计为 0。"
                f"按 {day} 排序，检查原表共 {self.input_rows} 行。"
                "历史行数不足 0 行，日期间隔不为一天 0 处，"
                f"{value} 缺失或非数值 0 行。未评价数值是否离群。"
            )
        )


def daily_span(record: Mapping[str, Any]) -> DailySpan | None:
    """Check range, cardinality and the availability of a full first window."""
    raw = record.get("daily_span")
    spec = record.get("spec")
    if (record.get("method") != "rolling" or not isinstance(spec, Mapping)
            or not isinstance(raw, Mapping) or set(raw) != {"first", "last", "input_rows"}
            or type(record.get("rows")) is not int or type(spec.get("size")) is not int
            or type(spec.get("window")) is not int or type(raw["input_rows"]) is not int
            or not 0 < record["rows"] == spec["size"] < raw["input_rows"] <= 25_000
            or not 0 < spec["window"] <= raw["input_rows"] - spec["size"]
            or not all(isinstance(raw[k], str) for k in ("first", "last"))):
        return None
    try:
        first, last = (calc.calendar_day(raw[k]) for k in ("first", "last"))
    except ValueError:
        return None
    if (first.isoformat() != raw["first"] or last.isoformat() != raw["last"]
            or (last - first).days + 1 != record["rows"]
            or last.toordinal() < raw["input_rows"]):
        return None
    return DailySpan(first, last, raw["input_rows"], spec["window"])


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
class VotePartition:
    """Rows of each table are feature values. Columns are observed outcomes."""

    training: tuple[tuple[int, int], tuple[int, int]]
    testing: tuple[tuple[int, int], tuple[int, int]]
    groups: tuple[int, int]

    @property
    def predictions(self) -> tuple[int | None, ...]:
        return tuple(None if a + b == 0 else (1 if a >= b else 2) for a, b in self.training)


def _vote_partition(
    detail: object, spec: Mapping[str, Any], votes: list[int], cells: list[int],
) -> VotePartition | None:
    """Rebuild every cell from training decisions and a separate held-out histogram."""
    if (spec.get("binary_feature") is not True or not isinstance(detail, Mapping)
            or set(detail) != {"training_groups", "training", "testing"}):
        return None
    x, y = detail["training"], detail["testing"]
    train, test = detail["training_groups"], spec.get("groups")
    if (not isinstance(x, list) or not isinstance(y, list) or len(x) != 4 or len(y) != 4
            or any(type(n) is not int or not 0 <= n <= 25_000 for n in (*x, *y))
            or type(train) is not int or type(test) is not int
            or not 1 <= train <= sum(x) or not 1 <= test <= sum(y)
            or [x[0] + x[2], x[1] + x[3]] != votes):
        return None
    result = VotePartition(
        ((x[0], x[1]), (x[2], x[3])), ((y[0], y[1]), (y[2], y[3])), (train, test),
    )
    matrix = [0, 0, 0, 0]
    for decision, (a, b) in zip(result.predictions, result.testing, strict=True):
        if decision is None:
            if a or b:
                return None
            continue
        matrix[decision - 1] += a
        matrix[decision + 1] += b
    return result if matrix == cells else None


@dataclass(frozen=True)
class ClassificationCounts:
    """Test predictions and truth labels, pinned to the same calculation as the metrics."""

    baseline: int
    matrix: tuple[int, int, int, int]
    training: tuple[int, int]
    partition: VotePartition | None = None

    @property
    def actual(self) -> tuple[int, int]:
        a, b, c, d = self.matrix
        return a + b, c + d

    @property
    def correct(self) -> tuple[int, int]:
        return self.actual[self.baseline - 1], self.matrix[0] + self.matrix[3]

    def describe(self, feature: str, target: str) -> str:
        a, b = self.training
        facts = [f"给定原表共 {a + b + sum(self.matrix)} 行。训练集 {a + b} 行，"
                 f"{target}=1、2 分别为 {a}、{b} 行，全局基线预测 {self.baseline}。"]
        if part := self.partition:
            facts.append(f"训练集 {part.groups[0]} 组，测试集 {part.groups[1]} 组。")
            for i, (pair, pred, held) in enumerate(zip(
                part.training, part.predictions, part.testing, strict=True,
            ), 1):
                if pred is not None:
                    facts.append(f"{feature}={i} 时，训练集两类票数为 {pair[0]}、{pair[1]}，"
                                 f"预测 {pred}，测试集两类实测数为 {held[0]}、{held[1]}。")
        facts.append(f"基线和按 {feature} 计票分别命中 {self.correct[0]}、{self.correct[1]} 行，"
                     f"分母均为 {sum(self.matrix)}。计票只用训练行。"
                     "频数描述限于提供的记录，不能确认原表之外是否漏采或观测是否异常。")
        return "".join(facts)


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
    part = None
    if "split_counts" in record:
        part = _vote_partition(record["split_counts"], spec, votes, cells)
        if not part:
            return None
    counts = ClassificationCounts(
        1 if votes[0] >= votes[1] else 2, (a, b, c, d), (votes[0], votes[1]), part,
    )
    for name, hits in zip(keys[:2], counts.correct, strict=True):
        value = metrics[name]
        if (type(value) not in (int, float) or not 0 <= value <= 1
                or abs(Fraction(str(value)) - Fraction(hits, sum(cells)))
                > Fraction(1, 2 * 10**places)):
            return None
    return counts


def calculation_record(
    calculation: Calculation, metrics: Mapping[str, Any], *, include_rank_counts: bool = True,
    include_time_counts: bool = True, include_split_counts: bool = True,
    include_daily_span: bool = True,
) -> dict[str, Any]:
    """The experiment node can issue this only for the executed registered script."""
    _, rows, _ = calculation.reference
    # Identifiers are result cells, not scalar metrics. Carry them through the
    # independently recomputed binding without promoting them to measurements.
    selected = []
    counts = {}
    ranking = {}
    span = {}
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
    elif calculation.method == calc.rolling and include_daily_span:
        # The registered calculator has already sorted and checked each
        # calendar day. Preserve observed endpoints, including leap days.
        span = {
            "first": calc.calendar_day(rows[0][key]).isoformat(),
            "last": calc.calendar_day(rows[-1][key]).isoformat(),
            "input_rows": calculation.input_rows,
        }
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
        **({"split_counts": {
            "training_groups": calculation.split_counts["training_groups"],
            "training": list(calculation.split_counts["training"]),
            "testing": list(calculation.split_counts["testing"]),
        }} if include_split_counts and calculation.split_counts else {}),
        **({"rank_counts": ranking} if ranking else {}),
        **({"daily_span": span} if span else {}),
        **({"time_counts": {k: dict(v) for k, v in calculation.time_counts.items()}}
           if include_time_counts and calculation.time_counts else {}),
    }


def reconstructed_record(
    calculation: Calculation, metrics: Mapping[str, Any], previous: object,
) -> dict[str, Any]:
    """Recreate the historical field set, deriving all values from the input."""
    def enabled(key: str) -> bool:
        return not isinstance(previous, Mapping) or key in previous

    return calculation_record(
        calculation, metrics, include_rank_counts=enabled("rank_counts"),
        include_time_counts=enabled("time_counts"), include_split_counts=enabled("split_counts"),
        include_daily_span=enabled("daily_span"),
    )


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
    if "time_counts" in record and not time_measurements(record):
        return False
    if "daily_span" in record and not daily_span(record):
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
            or not isinstance(evidence, str)
            or not evidence.startswith(delivery_statement(record["rows"], record["columns"]))
            or not isinstance(inputs, Mapping) or not isinstance(paths, Mapping)
            or experiment.get("implementation_method") != "registered_calculation"
            or report.get("verification_method") != "raw_table_recalculation"
            or report.get("status") != "passed" or report.get("executed") is not True
            or type(report.get("checks_failed")) is not int or report.get("checks_failed") != 0
            or report.get("failed_checks")
            or report.get("execution_issue") or report.get("criterion_issue")
            or not reviewed_rerun(experiment) or not reviewed_rerun(report)):
        return None
    if "daily_span" in record:
        span = daily_span(record)
        if not span or not span.matches_scan(record, evidence):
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
            or (("class_counts" in record or "split_counts" in record)
                and not classification_counts(record))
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
    evidence = experiment.get("calculation_evidence")
    bound = bind_calculation(
        goal, [filename], uploads, lambda _: text, recorded_evidence=evidence,
    )
    metrics = experiment["metrics"]
    if (not bound or bound.evidence_note() != evidence
            or set(bound.spec["metrics"]) != set(metrics)
            or reconstructed_record(bound, metrics, record) != experiment["calculation_record"]):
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
