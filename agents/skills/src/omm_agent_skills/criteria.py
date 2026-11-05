"""Keep observed acceptance criteria stable across repairs and stage retries.

This is deliberately a bounded Python AST check, not a semantic code verifier.
Structured check thresholds work for every runner language.
"""
from __future__ import annotations

import ast
from collections.abc import Mapping
from copy import deepcopy
import json
import math


def _same(left, right) -> bool:
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return left.keys() == right.keys() and all(_same(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    if type(left) in (int, float) and type(right) in (int, float):
        return left == right
    return type(left) is type(right) and left == right


def _keeps_recorded_fields(before: Mapping, after: Mapping) -> bool:
    return all(field in after and _same(after[field], value) for field, value in before.items())


def check_criteria(metrics: Mapping) -> dict:
    result = {}
    for row in metrics.get("checks") or []:
        if not isinstance(row, Mapping) or "threshold" not in row:
            continue
        key = str(row.get("id") or "").strip()
        if key:
            result["check:" + key] = {
                name: row[name] for name in ("threshold", "operator", "direction") if name in row
            }
    return result


def python_criteria(code: str) -> dict:
    """Extract direct comparisons in checks lists, including named constants.

The identity comes from the tested expression, not a freely editable label
such as 'cond_scaled<30'. Dynamic thresholds and arbitrary helper functions
remain the independent reviewer's responsibility.
"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return {}
    constants = {}

    def number(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return node.value
        if isinstance(node, ast.Name):
            return constants.get(node.id)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = number(node.operand)
            if value is not None:
                return -value if isinstance(node.op, ast.USub) else value
        return None

    roots = []
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = number(statement.value)
                    if target.id == "checks":
                        roots.append((statement.value, dict(constants)))
        elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            call = statement.value
            if (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == "checks" and call.func.attr in ("append", "extend")):
                roots.extend((arg, dict(constants)) for arg in call.args)
    result = {}
    for root, constants in roots:
        for node in ast.walk(root):
            if not isinstance(node, ast.Compare) or len(node.ops) != 1:
                continue
            value = number(node.comparators[0])
            if value is None or (isinstance(value, float) and not math.isfinite(value)):
                continue
            if isinstance(node.left, ast.Constant):
                continue
            key = "python:" + ast.unparse(node.left)
            criterion = {"operator": type(node.ops[0]).__name__, "threshold": value}
            # Several bounds on one expression are tracked together.
            result.setdefault(key, [])
            if criterion not in result[key]:
                result[key].append(criterion)
    for values in result.values():
        values.sort(key=lambda item: (item["operator"], item["threshold"]))
    return result


class CriterionLedger:
    def __init__(self, baseline: Mapping | None = None, *, related_stage: Mapping | None = None,
                 initial: Mapping | None = None):
        self.baseline = deepcopy(dict(baseline or {}))
        # A stage need not run another stage's checks. Reusing a structured id
        # does carry over its known threshold and comparator. Python variable
        # names are local to their script.
        self.related = {key: deepcopy(value) for key, value in (related_stage or {}).items()
                        if key.startswith("check:") and isinstance(value, Mapping)}
        # After upgrading an old run, its latest experiment and validation
        # can already disagree. Restore the original published criterion.
        for key, record in (initial or {}).items():
            self.related[key] = deepcopy(record)
            if key in self.baseline:
                self.baseline[key] = deepcopy(record)
        self.code_current = {}

    def repair_instructions(self) -> str:
        required = {key[6:]: value for key, value in self.baseline.items() if key.startswith("check:")}
        optional = {key[6:]: value for key, value in self.related.items() if key[6:] not in required}
        if not required and not optional:
            return ""
        return (
            "\n已登记的检查定义（不含测量结果）。必复检的 id、阈值及比较方向："
            + json.dumps(required, ensure_ascii=False, separators=(",", ":"))
            + "。按每个 id 的原含义实际计算 value，再按登记方向判断 passed。无法复检时在 not_rechecked 逐项给出 id 和原因。"
            + "\n其他阶段已定义的 id（仅在本阶段复用同一 id 时沿用）："
            + json.dumps(optional, ensure_ascii=False, separators=(",", ":"))
        )

    def _violations(self, current: Mapping, *, complete: bool, skipped=()) -> dict:
        problems = {}
        for key in sorted(self.related.keys() & current.keys()):
            before, after = self.related[key], current[key]
            if not _keeps_recorded_fields(before, after):
                problems[key] = f"{key}：跨阶段沿用的原判据 {before}，本轮 {after}"
        for key, before in self.baseline.items():
            changed = key in current and not _same(current[key], before)
            if key.startswith("check:") and key in current:
                # Older measurements may not record the comparator. New evidence
                # may specify it, but must retain every already recorded field.
                changed = not _keeps_recorded_fields(before, current[key])
            elif key.startswith("python:") and key in current:
                changed = any(not any(_same(bound, candidate) for candidate in current[key]) for bound in before)
            if changed and key not in problems:
                problems[key] = f"{key}：原判据 {before}，本轮 {current[key]}"
            elif complete and key not in current and key not in skipped:
                problems[key] = f"{key}：原判据 {before} 本轮缺失"
        return problems

    def problem(self, current: Mapping, *, complete: bool = False, skipped=()) -> str:
        problems = self._violations(current, complete=complete, skipped=skipped)
        if not problems:
            return ""
        return ("验收判据发生变更或被删除：" + "；".join(problems.values())
                + "。保留原阈值、比较方向和检查，如实报告未通过；新判据只能作为补充分析，不能替换原检查来宣称通过。")

    def observe(self, code: str, metrics: Mapping, language: str) -> None:
        self.code_current = python_criteria(code) if language == "python" else {}
        valid_rows = []
        for row in metrics.get("checks") or []:
            if not isinstance(row, Mapping) or not isinstance(row.get("passed"), bool):
                continue
            value, threshold = row.get("value"), row.get("threshold")
            if type(value) not in (int, float) or (isinstance(value, float) and not math.isfinite(value)):
                continue
            if not (type(threshold) in (int, float) or (isinstance(threshold, str) and threshold.strip())):
                continue
            if isinstance(threshold, float) and not math.isfinite(threshold):
                continue
            valid_rows.append(row)
        current = {**self.code_current, **check_criteria({"checks": valid_rows})}
        skipped = self._declared_skips(metrics)
        # An incomplete or drifting candidate cannot add a new set of mandatory
        # criteria on every repair. The earlier ledger still governs this attempt.
        if self.problem(current, complete=True, skipped=skipped):
            return
        for key, value in current.items():
            # A bad first submission must not lock in the changed threshold.
            expected = {**value, **self.related[key]} if key in self.related else value
            before = self.baseline.setdefault(key, deepcopy(expected))
            if key.startswith("check:") and _keeps_recorded_fields(before, expected):
                before.update(deepcopy(expected))

    @staticmethod
    def _declared_skips(metrics: Mapping) -> set[str]:
        return {
            "check:" + str(row.get("id") or "").strip()
            for row in metrics.get("not_rechecked") or []
            if isinstance(row, Mapping) and str(row.get("reason") or "").strip()
        }

    def repair_gaps(self, evidence) -> frozenset[str]:
        metrics = evidence.metrics or {}
        if not metrics.get("checks"):
            return frozenset()
        current = {**self.code_current, **check_criteria(metrics)}
        return frozenset(self._violations(current, complete=True, skipped=self._declared_skips(metrics)))

    def check(self, evidence) -> tuple[bool, str]:
        metrics = evidence.metrics or {}
        problem = self.problem({**self.code_current, **check_criteria(metrics)}, complete=True, skipped=self._declared_skips(metrics))
        return (False, problem + self.repair_instructions()) if problem else (True, "已记录检查的阈值与比较方向保持一致")
