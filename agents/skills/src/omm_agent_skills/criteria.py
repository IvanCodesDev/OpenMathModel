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
import operator
import re


_METRIC_FIELDS = ("value_metric", "threshold_metric")
_COMPARISONS = {"<": operator.lt, "<=": operator.le, ">": operator.gt,
                ">=": operator.ge, "==": operator.eq, "!=": operator.ne}


def _finite_number(value) -> bool:
    return type(value) in (int, float) and (type(value) is int or math.isfinite(value))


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
            # A measured baseline is an operand, not a fixed acceptance limit.
            # Only an explicit binding opts in; never guess from names/numbers.
            fields = ((*_METRIC_FIELDS, "operator", "direction")
                      if any(field in row for field in _METRIC_FIELDS)
                      else ("threshold", "operator", "direction"))
            result["check:" + key] = {
                name: row[name] for name in fields if name in row
            }
    return result


def _metric_binding_problems(metrics: Mapping) -> dict[str, str]:
    """Validate same-run operands and verdict, independently of the generator.

    This checks the emitted evidence, not whether a metric was honestly computed;
    execution, deterministic replay and independent code review still do that.
    """
    problems = {}
    seen = set()
    for row in metrics.get("checks") or []:
        if not isinstance(row, Mapping):
            continue
        key = "check:" + str(row.get("id") or "").strip()
        bound = any(field in row for field in _METRIC_FIELDS)
        if key in seen:
            problems[key] = f"{key}：检查 id 重复，不能用另一条记录覆盖原结果"
        seen.add(key)
        if not bound:
            continue
        names = [row.get(field) for field in _METRIC_FIELDS]
        if (key == "check:" or any(not isinstance(name, str) or not name.strip() for name in names)
                or names[0] == names[1]):
            problems[key] = f"{key}：实测比较须声明两个不同的顶层指标名 value_metric 与 threshold_metric"
            continue
        for field, name in zip(("value", "threshold"), names):
            value = metrics.get(name)
            if not _finite_number(value) or not _finite_number(row.get(field)) or row[field] != value:
                problems[key] = f"{key}：{field} 必须等于本次标记行顶层指标 {name} 的有限实测数值"
        compare = _COMPARISONS.get(row.get("operator")) if isinstance(row.get("operator"), str) else None
        if compare is None:
            problems[key] = f"{key}：实测比较的 operator 必须为 <、<=、>、>=、== 或 !="
        elif key not in problems and (type(row.get("passed")) is not bool
                                      or row["passed"] != compare(row["value"], row["threshold"])):
            problems[key] = f"{key}：passed 与本次 value operator threshold 的计算结果不一致"
    return problems


def python_criteria(code: str) -> dict:
    """Extract checks-list comparisons and unconditional module assertions.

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

    comparisons = []

    def remember_checks(root):
        comparisons.extend((node, dict(constants)) for node in ast.walk(root)
                           if isinstance(node, ast.Compare))

    def remember_assertion(node):
        # Only positive, mandatory conjuncts count. An OR, negation, conditional,
        # nested function or caught assertion does not establish this criterion.
        if isinstance(node, ast.Compare):
            comparisons.append((node, dict(constants)))
        elif isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            for value in node.values:
                remember_assertion(value)

    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = number(statement.value)
                    if target.id == "checks":
                        remember_checks(statement.value)
        elif isinstance(statement, ast.Assert):
            remember_assertion(statement.test)
        elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            call = statement.value
            if (isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == "checks" and call.func.attr in ("append", "extend")):
                for arg in call.args:
                    remember_checks(arg)
    result = {}
    for node, constants in comparisons:
        if len(node.ops) != 1:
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


def independent_check_problem(source: str, *, observed_counts=(), goal: str = "") -> str:
    """Reject concrete self-comparisons in Python check records before execution."""
    if "passed" not in source:
        return ""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return ""
    # The prompt's compare(id, label, recomputed, delivered, ...) helper
    # can hide a literal behind a local variable outside the checks list.
    counts = {n for n in observed_counts if type(n) is int and n > 1}
    if counts:
        counts.difference_update(int(n) for n in re.findall(r"(?<![\d.])[0-9]{1,15}(?![\d.])", goal))
        literals = {}
        for stmt in tree.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                literals[stmt.targets[0].id] = stmt.value
            if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
                continue
            call = stmt.value
            if not isinstance(call.func, ast.Name) or call.func.id != "compare" or len(call.args) < 4:
                continue
            label = " ".join(str(arg.value) for arg in call.args[:2] if isinstance(arg, ast.Constant))
            if not re.search(r"count|sample|unique|样本|单量|键数|数量|行数", label, re.I):
                continue
            for arg in call.args[2:4]:
                value = literals.get(arg.id) if isinstance(arg, ast.Name) else arg
                if isinstance(value, ast.Constant) and value.value in counts:
                    return (f"第 {call.lineno} 行用固定的样本计数作为比对值。两边都要从文件计算，"
                            "不要把原始去重键数与剔除无效记录之后的样本量相比。"
                            "核对去重请计算有效记录数减有效记录的不同键数，与零比较。")
    # A true result in one branch of an actual if/else may be legitimate.
    # Loops and helper functions alone do not make a constant into a test.
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}

    def conditional(node):
        while (node := parents.get(node)) is not None:
            if isinstance(node, (ast.If, ast.IfExp, ast.Match, ast.Try, ast.BoolOp)):
                return True
            if isinstance(node, (ast.ListComp, ast.GeneratorExp)) and any(g.ifs for g in node.generators):
                return True
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                break
        return False

    def same_expression(left, right):
        # Repeated next(), pop(), etc. can observe different values.
        return ast.dump(left) == ast.dump(right) and all(
            isinstance(call.func, ast.Name) and call.func.id in {"len", "float", "int", "abs", "round"}
            for call in ast.walk(left) if isinstance(call, ast.Call)
        )

    problems = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            fields = {key.value: value for key, value in zip(node.keys, node.values)
                      if isinstance(key, ast.Constant)}
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
            fields = {arg.arg: arg.value for arg in node.keywords}
        else:
            continue
        if not {"id", "value", "threshold", "passed"} <= fields.keys():
            continue
        value, threshold, passed = fields["value"], fields["threshold"], fields["passed"]
        fixed = isinstance(passed, ast.Constant) and passed.value is True
        if same_expression(value, threshold):
            problems.append(f"第 {node.lineno} 行用相同表达式作观测值和门槛")
        elif (isinstance(passed, ast.Compare) and len(passed.ops) == 1
              and same_expression(passed.left, passed.comparators[0])):
            problems.append(f"第 {node.lineno} 行的 passed 只和自身比较")
        elif fixed and not conditional(node):
            problems.append(f"第 {node.lineno} 行写死 passed=True")
    if not problems:
        return ""
    return ("、".join(problems[:6]) + "。请比较独立得到的量。要检验唯一性，计算有效记录中的重复键个数；"
            "要检验数值格式，逐项解析有效记录，计算残留无效值的个数。"
            "上述计数分别作为 value，以 0 为 threshold，passed 用实际比较表达式。"
            "不能实测的假设移入 unverified_assumptions 并说明原因。")


def copied_observations(comparisons: Mapping, metrics: Mapping, goal: str) -> str:
    """Catch repeated equality checks against literal observed results.

    Use for new independent checks only. A lone overlap outside a length
    check can be incidental. Leave user-specified targets, zero residuals,
    binary tests and tolerances alone.
    """
    observed = {n for n in metrics.values() if _finite_number(n) and n not in {0, 1, -1}}
    matches = {row["threshold"] for checks in comparisons.values() for row in checks
               if row["operator"] == "Eq" and row["threshold"] in observed}
    if not matches:
        return ""
    stated = {float(n) for n in re.findall(r"(?<![\d.])[+-]?[0-9]+(?:[.][0-9]+)?(?![\d.])", goal)}
    for expr, checks in comparisons.items():
        if expr.startswith("python:len(") and any(
            row["operator"] == "Eq" and row["threshold"] in matches - stated for row in checks
        ):
            return ("不能用实验中观察到的固定数值检查记录数。请读取实际交付的样本量与原表复算的有效样本量比较。"
                    "核实唯一性请计算有效记录的重复数：有效记录数减其中不同键的数量，应为零。"
                    "不要将过滤前的键数与过滤后的行数比较。")
    if len(matches - stated) < 2:
        return ""
    return ("多个相等性检查把实验实测值写成了固定常数。请从原始记录独立重算，"
            "用重算变量与只读结果表中的对应字段相减，检查绝对差是否为零或在指定精度内。"
            "不能只把结果表与预填数字比较。")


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
        expressions = {key[7:]: value for key, value in self.baseline.items() if key.startswith("python:")}
        if not required and not optional and not expressions:
            return ""
        return (
            "\n已登记的检查定义（不含测量结果）。必复检的 id、固定阈值或指标绑定及比较方向："
            + json.dumps(required, ensure_ascii=False, separators=(",", ":"))
            + "。按每个 id 的原含义实际计算 value，再按登记方向判断 passed。无法复检时在 not_rechecked 逐项给出 id 和原因。"
            + "\n其他阶段已定义的 id（仅在本阶段复用同一 id 时沿用）："
            + json.dumps(optional, ensure_ascii=False, separators=(",", ":"))
            + "\n固定 threshold 保持原值；带 value_metric/threshold_metric 的定义固定两个指标名与 operator，"
            "每次独立重算这两个顶层指标，value/threshold 分别取本轮实测值，passed 按 operator 计算。"
            "旧检查若仅登记了数字阈值，不得原地改为指标绑定：保留它作为历史固定门槛，"
            "另用新 id 增加本轮基线比较并声明两个指标绑定。历史门槛不能冒充本轮基线，"
            "新增比较也不能覆盖原检查的失败或把未复检项写成通过。"
            + "\n已登记的 Python 代码表达式："
            + json.dumps(expressions, ensure_ascii=False, separators=(",", ":"))
            + "。这些是代码中的表达式，不是 checks 的 id；仅添加同名 id 不能复检它们。"
            "Eq/NotEq/Lt/LtE/Gt/GtE 分别为 ==/!=/</<=/>/>=。保留表达式本身、比较方向和阈值，"
            "在模块顶层的 checks 列表或 checks.append/extend 中直接计算原比较并报告实际 passed；"
            "不要把比较全部藏进辅助函数。变量改名时先用本轮真实对象恢复旧变量别名，不能写死测量值。"
            "本次运行的 code 须包含完整计算与检查正文；只提交补丁或 runpy 启动器不能证明原表达式仍在。"
            "若先修改了工作区脚本，用 ws_read 读回完整正文，再将正文交给 python_run/code_run。"
            "例如原表达式 cond_scaled < 30，可写 "
            "checks.append({'id':'original_cond', 'value':float(cond_scaled), 'threshold':30, "
            "'operator':'<', 'passed':bool(cond_scaled < 30)})。"
            "示例变量和阈值须替换成上表要求；真实失败保持 passed=false，不能用抛异常来掩盖。"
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
        if _metric_binding_problems(metrics):
            return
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
        return frozenset({**self._violations(current, complete=True, skipped=self._declared_skips(metrics)),
                          **_metric_binding_problems(metrics)})

    def check(self, evidence) -> tuple[bool, str]:
        metrics = evidence.metrics or {}
        problem = self.problem({**self.code_current, **check_criteria(metrics)}, complete=True, skipped=self._declared_skips(metrics))
        bindings = _metric_binding_problems(metrics)
        if bindings:
            problem += "\n实测比较证据无效：" + "；".join(bindings.values())
        return (False, problem + self.repair_instructions()) if problem else (True, "已记录检查的阈值与比较方向保持一致")
