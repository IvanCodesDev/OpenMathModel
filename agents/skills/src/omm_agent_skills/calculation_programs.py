"""Portable experiment implementations, independent from the reference calculators.

Each function is shipped as source with its parameters. It operates on the CSV
in the execution workspace and never receives expected results or predictions.
"""
from __future__ import annotations

import heapq
import inspect
import json
from collections import defaultdict
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any

Experiment = tuple[list[dict[str, Any]], dict[str, Any]]


def simulate(rows: list[dict[str, str]], config: dict[str, Any]) -> Experiment:
    identifier, time, duration = config["fields"]
    rows.sort(key=lambda r: (Decimal(r[time]), int(r[identifier])))
    table: list[dict[str, Any]] = [{identifier: r[identifier]} for r in rows]
    for n, label in zip(config["servers"], config["metrics"], strict=True):
        # The heap compares time first, then the one-based station number.
        available = [(Decimal(0), station) for station in range(1, n + 1)]
        for customer, result in zip(rows, table, strict=True):
            arrival = Decimal(customer[time])
            service = Decimal(customer[duration])
            if min(arrival, service) < 0:
                raise ValueError("时间必须非负")
            ready, station = heapq.heappop(available)
            waiting = max(Decimal(0), ready - arrival)
            result[label] = waiting
            result[f"server_{n}"] = station
            heapq.heappush(available, (arrival + waiting + service, station))
    metrics = {k: sum(r[k] for r in table) / len(table) for k in config["metrics"]}
    return table, metrics


def predict(rows: list[dict[str, str]], config: dict[str, Any]) -> Experiment:
    day, target = config["fields"]
    rows.sort(key=lambda r: _prediction_day(r[day]))
    cut = len(rows) - config["size"]
    window = config["window"]
    if cut < window:
        raise ValueError("测试开始前历史不足")
    history = [Decimal(row[target]) for row in rows[cut - window:cut]]
    table: list[dict[str, Any]] = []
    for row in rows[cut:]:
        # Predict before appending today's observation.
        previous = history[-1]
        average = sum(history) / window
        observed = Decimal(row[target])
        table.append({day: row[day], "actual": observed, "predicted_last": previous,
                      "predicted_mean": average})
        history = [*history[1:], observed]
    a, b = config["metrics"]
    last = sum(abs(r["predicted_last"] - r["actual"]) for r in table)
    mean = sum(abs(r["predicted_mean"] - r["actual"]) for r in table)
    return table, {a: last / len(table), b: mean / len(table)}


def _prediction_day(key: str) -> date:
    if len(key) == 8 and key.isascii() and key.isdecimal():
        return date(int(key[:4]), int(key[4:6]), int(key[6:]))
    if len(key) != 10 or key[4] != "-" or key[7] != "-":
        raise ValueError("日期格式不符")
    return date.fromisoformat(key)


def rank(rows: list[dict[str, str]], config: dict[str, Any]) -> Experiment:
    identifier, x, y = config["fields"]
    table: list[dict[str, Any]] = [{identifier: r[identifier]} for r in rows]
    values = {}
    for field in (x, y):
        column = [Decimal(r[field]) for r in rows]
        lo, hi = min(column), max(column)
        if hi <= lo:
            raise ValueError("极差必须为正")
        values[field] = [v - lo for v in column], hi - lo
    left, width_x = values[x]
    right, width_y = values[y]
    wx, wy = map(Decimal, config["weights"])
    keys = [int(r[identifier]) if config.get("integer_id") else r[identifier] for r in rows]
    for scenario, a, b in (("main", wx, wy), ("sensitivity", wy, wx)):
        # Compare numerators over the common denominator to preserve ties.
        scores = [a * u * width_y + b * v * width_x for u, v in zip(left, right, strict=True)]
        order = sorted(range(len(rows)), key=lambda i: (-scores[i], keys[i]))
        for position, index in enumerate(order, 1):
            table[index]["rank_" + scenario] = position
            table[index]["score_" + scenario] = scores[index] / (width_x * width_y)
    table.sort(key=lambda row: row["rank_main"])
    main = {r[identifier] for r in table if r["rank_main"] <= config["top"]}
    alternate = {r[identifier] for r in table if r["rank_sensitivity"] <= config["top"]}
    a_key, b_key = config["metrics"]
    return table, {a_key: table[0]["score_main"], b_key: len(main.intersection(alternate))}


def classify(rows: list[dict[str, str]], config: dict[str, Any]) -> Experiment:
    group, feature, label = config["fields"]
    groups = sorted({row[group] for row in rows})
    training = set(groups[:-config["groups"]])
    votes: dict[str, int] = defaultdict(int)
    balance = 0
    test = []
    for row in rows:
        if row[group] in training:
            delta = 1 if row[label] == "1" else -1
            balance += delta
            votes[row[feature]] += delta
        else:
            test.append(row)
    # A nonnegative balance includes the specified tie in favour of class 1.
    base = "1" if balance >= 0 else "2"
    table: list[dict[str, Any]] = []
    for actual in ("1", "2"):
        items = [r for r in test if r[label] == actual]
        if any(r[feature] not in votes for r in items):
            raise ValueError("测试类别在训练集中没有记录")
        first = sum(votes[r[feature]] >= 0 for r in items)
        table.append(dict(actual=actual, pred_1=first, pred_2=len(items) - first))
    a, b, size = config["metrics"]
    correct = sum(r["pred_" + r["actual"]] for r in table)
    baseline = sum(r[label] == base for r in test)
    n = len(test)
    return table, {a: Decimal(baseline) / n, b: Decimal(correct) / n, size: n}


# Nonnegative lengths ensure an over-budget segment has no feasible partner.
# Validate every row even after finding a feasible pair.
def choose(rows: list[dict[str, str]], config: dict[str, Any]) -> Experiment:
    identifier, volume, capacity, distance = config["fields"]
    max_length = Decimal(config["budget"])
    options = []
    for row in rows:
        count = int(row[capacity])
        flow, length = Decimal(row[volume]), Decimal(row[distance])
        if count <= 0 or min(flow, length) < 0:
            raise ValueError("容量必须为正，里程和流量不得为负")
        if length > max_length:
            continue
        options.append((int(row[identifier]), length, flow, count * (count + 1)))
    options.sort()
    winner = None
    for pos, (i, cost_i, fi, di) in enumerate(options):
        for j, cost_j, fj, dj in options[pos + 1:]:
            cost = cost_i + cost_j
            if cost > max_length:
                continue
            numerator, denominator = fi * dj + fj * di, di * dj
            if winner is not None:
                best, divisor, previous_cost, first, second = winner
                advantage = numerator * divisor - best * denominator
                tied_later = advantage == 0 and (cost, i, j) >= (previous_cost, first, second)
                if advantage < 0 or tied_later:
                    continue
            winner = numerator, denominator, cost, i, j
    if winner is None:
        raise ValueError("没有可行组合")
    gain, divisor, used, first, second = winner
    benefit, amount = config["metrics"]
    metrics = {benefit: gain / divisor, amount: used}
    return [{**metrics, identifier + "1": first, identifier + "2": second}], metrics


def render_experiment(
    kind: str, spec: Mapping[str, Any], path: str, digest: str, places: int,
    *, legacy_dates: bool = False, legacy_pairs: bool = False,
) -> str:
    methods = {"fifo": simulate, "rolling": predict, "weighted_ranks": rank,
               "majority": classify, "pair_gain": choose}
    method = methods.get(kind)
    if not method:
        return ""
    try:
        functions = inspect.getsource(method)
        if method is choose and legacy_pairs:
            # Reconstruct only the known pre-screening version for provenance.
            # Never strip or normalize the archived artifact being checked.
            screening = "        if length > max_length:\n            continue\n"
            if functions.count(screening) != 1:
                return ""
            functions = functions.replace(screening, "")
        if method is predict:
            if legacy_dates:
                # Read-only provenance checks for archived Python 3.11+ experiments.
                functions = functions.replace(
                    "_prediction_day(r[day])", "date.fromisoformat(r[day])",
                )
            else:
                functions = inspect.getsource(_prediction_day) + "\n\n" + functions
        settings = repr(json.dumps(dict(spec, path=path, sha256=digest, places=places),
                                   ensure_ascii=False, allow_nan=False))
    except (TypeError, OSError, ValueError):
        return ""
    imports = {simulate: "import heapq", classify: "from collections import defaultdict",
               predict: "from datetime import date"}
    # The standard path stays byte-identical to scripts in existing runs.
    # An extended input can span 245 decimal positions. Comparing products
    # of two such differences plus a weight needs fewer than 600 digits.
    precision = 600 if spec.get("extended_precision") is True else 100
    return (
        "import csv, hashlib, io, json\nfrom decimal import Decimal, getcontext\n"
        "from pathlib import Path\nfrom typing import Any\n" + imports.get(method, "") + "\n\n"
        + "Experiment = tuple[list[dict[str, Any]], dict[str, Any]]\n\n"
        + functions + f"\nconfig = json.loads({settings})\n"
        + f"solve = {method.__name__}\n\ngetcontext().prec = {precision}" + _RUN
    )


_RUN = '''
data = Path(config["path"]).read_bytes()
if hashlib.sha256(data).hexdigest() != config["sha256"]:
    raise ValueError("输入与登记版本不同")
rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True))
table, metrics = solve(rows, config)
places = config["places"]
with open("results.csv", "w", encoding="utf-8", newline="") as output:
    writer = csv.DictWriter(output, fieldnames=list(table[0]))
    writer.writeheader()
    for row in table:
        writer.writerow({k: format(v, f".{places}f") if isinstance(v, Decimal) else v
                         for k, v in row.items()})
report = {k: float(round(v, places)) if isinstance(v, Decimal) else v for k, v in metrics.items()}
print("OMM_METRICS_JSON:", json.dumps(report, ensure_ascii=False, allow_nan=False))
'''
