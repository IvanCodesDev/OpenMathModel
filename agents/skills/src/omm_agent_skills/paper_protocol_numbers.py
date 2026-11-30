"""Traceable numbers from the adopted experiment's fold sizes and percentile calls."""

from __future__ import annotations

import ast
import math
import operator
from collections import Counter
from collections.abc import Mapping


def _fold_complements(metrics):
    protocol = metrics.get("evaluation_protocol")
    if not isinstance(protocol, Mapping):
        return
    sizes, count = protocol.get("fold_sizes"), protocol.get("n_folds")
    if (
        type(count) is not int
        or count < 2
        or not isinstance(sizes, list)
        or len(sizes) != count
        or any(type(size) is not int or size <= 0 for size in sizes)
    ):
        return
    total = sum(sizes)
    if any(
        key in row and (type(row[key]) is not int or row[key] != total)
        for row in (protocol, metrics)
        for key in ("n_train", "train_rows")
    ):
        return
    seen = set()
    for index, size in enumerate(sizes):
        if size in seen:
            continue
        seen.add(size)
        path = "metrics.evaluation_protocol.fold_sizes"
        yield (
            f"derived.fold_complement.{index}",
            f"第 {index + 1} 折以外各折的样本数之和 = 各折合计 {total} - 本折 {size}",
            total - size,
            path + f" (sum - [{index}])",
        )


_ARITHMETIC = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}


def _constant(node, names):
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        try:
            return float(node.value)
        except OverflowError:
            return None
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _constant(node.operand, names)
        if value is not None:
            return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp) and type(node.op) in _ARITHMETIC:
        left, right = _constant(node.left, names), _constant(node.right, names)
        if left is not None and right is not None:
            try:
                return _ARITHMETIC[type(node.op)](left, right)
            except ArithmeticError:
                return None
    return None


def _percentiles(code, ident):
    # Only direct module-level NumPy calls with literal arithmetic. Never execute the script.
    tree = ast.parse(code)
    bindings = Counter()
    replaced_percentile = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bindings[node.id] += 1
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    return
                bindings[alias.asname or alias.name.split(".")[0]] += 1
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            bindings[node.name] += 1
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "percentile"
            and isinstance(node.ctx, (ast.Store, ast.Del))
            and isinstance(node.value, ast.Name)
        ):
            replaced_percentile.add(node.value.id)
    aliases, names, seen = set(), {}, set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            aliases.update(a.asname or a.name for a in stmt.names if a.name == "numpy")
        if not isinstance(stmt, ast.Assign):
            continue
        rhs = stmt.value
        for target in stmt.targets:
            if isinstance(target, ast.Name) and bindings[target.id] == 1:
                value = _constant(rhs, names)
                if value is not None and math.isfinite(value):
                    names[target.id] = value
        if not isinstance(rhs, ast.Call) or not isinstance(rhs.func, ast.Attribute):
            continue
        owner = rhs.func.value
        if (
            rhs.func.attr != "percentile"
            or not isinstance(owner, ast.Name)
            or owner.id not in aliases
            or bindings[owner.id] != 1
            or owner.id in replaced_percentile
        ):
            continue
        q = (
            rhs.args[1]
            if len(rhs.args) > 1
            else next((kw.value for kw in rhs.keywords if kw.arg == "q"), None)
        )
        for index, expr in enumerate(q.elts if isinstance(q, (ast.List, ast.Tuple)) else [q]):
            value = _constant(expr, names)
            if value is None or not 0 <= value <= 100 or value in seen:
                continue
            seen.add(value)
            yield (
                f"derived.percentile.{stmt.lineno}.{index}",
                f"NumPy 百分位参数 q = {ast.unparse(expr)}",
                value,
                f"artifact:{ident}#L{stmt.lineno}",
            )


def protocol_numbers(experiment, evidence=None):
    report = experiment.get("sandbox_report") or {}
    if not isinstance(report, Mapping) or report.get("status") != "passed":
        return
    metrics = experiment.get("metrics")
    if isinstance(metrics, Mapping):
        yield from _fold_complements(metrics)
    if not evidence:
        return
    ident = report.get("final_code_artifact")
    verified = any(
        row.get("artifact_id") == ident
        and row.get("stage") == "EXPERIMENTING"
        and row.get("execution_status") == "passed"
        and row.get("hash_verified") is True
        and row.get("included") is True
        and row.get("truncated") is False
        and str(row.get("name", "")).lower().endswith(".py")
        for row in evidence.get("manifest", ())
    )
    if not ident or not verified:
        return
    code = next(
        (s.get("text") for s in evidence.get("sources", ()) if s.get("id") == f"artifact:{ident}"),
        None,
    )
    if isinstance(code, str):
        try:
            yield from _percentiles(code, ident)
        except (SyntaxError, ValueError, ArithmeticError, RecursionError):
            return
