"""Keep observed acceptance criteria stable across repairs and stage retries.

This is deliberately a bounded Python AST check, not a semantic code verifier.
Structured check thresholds work for every runner language.
"""
from __future__ import annotations

import ast
from collections.abc import Iterator, Mapping
from copy import deepcopy
import json
import math
import operator
import re
import symtable
from typing import Any, TypeGuard


_METRIC_FIELDS = ("value_metric", "threshold_metric")
_COMPARISONS = {"<": operator.lt, "<=": operator.le, ">": operator.gt,
                ">=": operator.ge, "==": operator.eq, "!=": operator.ne}


def _finite_number(value: object) -> TypeGuard[int | float]:
    return type(value) is int or (type(value) is float and math.isfinite(value))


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


def verdict_mismatch(row: Mapping[str, Any]) -> bool:
    """Check explicit numeric comparisons without guessing a legacy textual criterion."""
    op = row.get("operator")
    compare = _COMPARISONS.get(op.strip()) if isinstance(op, str) else None
    value, threshold = row.get("value"), row.get("threshold")
    passed = row.get("passed")
    return bool(
        compare and _finite_number(value) and _finite_number(threshold)
        and type(passed) is bool and passed != compare(value, threshold)
    )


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
            if verdict_mismatch(row):
                problems[key] = f"{key}：passed 与本次 value operator threshold 的计算结果不一致"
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


def _check_fields(node: ast.AST) -> dict[str, ast.expr]:
    if isinstance(node, ast.Dict):
        return {key.value: value for key, value in zip(node.keys, node.values, strict=True)
                if isinstance(key, ast.Constant) and isinstance(key.value, str)}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        return {arg.arg: arg.value for arg in node.keywords if arg.arg}
    return {}


def _required_links(statements: list[ast.stmt]) -> set[str]:
    """Only count a conditional link if both arms append it."""
    links: set[str] = set()
    for stmt in statements:
        match stmt:
            case ast.If(body=yes, orelse=no) if no:
                links.update(_required_links(yes) & _required_links(no))
            case ast.Expr(value=ast.Call(
                func=ast.Attribute(value=ast.Name(id="checks"), attr="append"), args=[record],
            )):
                key = _check_fields(record).get("assumption_id")
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    links.add(key.value.strip())
    return links


def literal_check_problem(source: str) -> str:
    """Reject contradictory declarations in an unmodified final report."""
    if (len(source) > 128 * 1024 or "unverified_assumptions" not in source
            or "checks" not in source or "OMM_METRICS_JSON:" not in source):
        return ""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return ""
    names = {"checks", "unverified_assumptions"}
    lists: dict[str, ast.List] = {}
    for stmt in tree.body:
        match stmt:
            case ast.Assign(targets=[ast.Name(id=name)], value=ast.List() as items):
                if name in names:
                    lists[name] = items
    if lists.keys() != names:
        return ""
    match tree.body[-1]:
        case ast.Expr(value=ast.Call(func=ast.Name(id="print"), args=[
            ast.Constant(value="OMM_METRICS_JSON:"), ast.Call(args=[payload]),
        ])):
            pass
        case _:
            return ""
    if isinstance(payload, ast.Name):
        report = payload.id
        if sum(isinstance(n, ast.Name) and n.id == report for n in ast.walk(tree)) != 2:
            return ""
        for stmt in tree.body:
            match stmt:
                case ast.Assign(targets=[ast.Name(id=name)], value=ast.Dict() as obj):
                    if name == report:
                        payload = obj
    fields = _check_fields(payload)
    if not all(isinstance(fields.get(k), ast.Name) and getattr(fields[k], "id", None) == k
               for k in names):
        return ""
    # An alias, removal or reassignment can invalidate an otherwise guaranteed conflict.
    appends = {
        n.func.value for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr == "append" and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "checks"
    }
    for name in names:
        refs = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == name
                and n not in appends and n is not fields[name]]
        if len(refs) != 1 or not isinstance(refs[0].ctx, ast.Store):
            return ""
    gaps = {key.value.strip() for item in lists["unverified_assumptions"].elts
            if isinstance(key := _check_fields(item).get("id"), ast.Constant)
            and isinstance(key.value, str) and key.value.strip()}
    for item in lists["checks"].elts:
        match _check_fields(item):
            case {"threshold": ast.Constant(value=None), "passed": ast.Constant(value=True)}:
                return (
                    f"第 {item.lineno} 行没有比较阈值却直接判定通过。"
                    "单独报告的目标值放入指标，检查须独立重算并按有依据的标准比较。"
                    "保留原有检查与失败项，不要为通过而编造阈值。"
                )
            case {"assumption_id": ast.Constant(value=str(key_id)),
                  "value": ast.Constant(), "threshold": ast.Constant(),
                  "passed": ast.Constant(value=True)} if key_id.strip() in gaps:
                return (
                    f"第 {item.lineno} 行将缺证假设 {key_id[:64]} 的实测值与通过结论写成常量。"
                    "保留缺证原因，不能用占位常量充当实测。用可复算的检查比较实际值，"
                    "只关联直接验证的假设，保留已有失败、阈值和方向。"
                )
    if conflicts := gaps & _required_links(tree.body):
        return (
            f"假设 {min(conflicts)[:64]} 在所有分支都关联检查，又声明缺证。"
            "请保留数值检查与真实失败，只有直接验证该假设的检查才能绑定其编号。"
            "若证据不足，保留缺证原因和实测结果，不把部分支持写成已经验证。"
        )
    return ""


def _conflicting_declarations(tree: ast.Module) -> str:
    """Catch a dormant gap branch even when a clean input never takes it.

    Only compare literal links appended to the two emitted lists. Mutually
    exclusive branches and dynamically assembled reports use runtime checks.
    """
    def appended(stmt: ast.stmt, name: str) -> dict[str, ast.expr]:
        match stmt:
            case ast.Expr(value=ast.Call(
                func=ast.Attribute(value=ast.Name(id=target), attr="append"), args=[item],
            )) if target == name:
                return _check_fields(item)
        return {}

    if not tree.body:
        return ""
    last = tree.body[-1]
    if not isinstance(last, ast.Expr):
        return ""
    lists = {"checks", "unverified_assumptions"}
    if not any(
        all(isinstance(fields.get(k), ast.Name) and getattr(fields[k], "id", None) == k
            for k in lists)
        for node in ast.walk(last) if (fields := _check_fields(node))
    ):
        return ""
    # Reassignments, removals or slice operations could invalidate earlier appends.
    for name in lists:
        writes = [n for n in ast.walk(tree) if isinstance(n, ast.Name)
                  and n.id == name and not isinstance(n.ctx, ast.Load)]
        if len(writes) != 1 or not any(
            isinstance(s, ast.Assign) and s.targets == writes and isinstance(s.value, ast.List)
            and not s.value.elts for s in tree.body
        ):
            return ""
    for n in ast.walk(tree):
        if (isinstance(n, (ast.Attribute, ast.Subscript)) and isinstance(n.value, ast.Name)
                and n.value.id in lists and getattr(n, "attr", None) != "append"):
            return ""
    measured: dict[str, int] = {}
    for stmt in tree.body:
        check = appended(stmt, "checks")
        link = check.get("assumption_id")
        if (isinstance(link, ast.Constant) and isinstance(link.value, str)
                and {"value", "threshold", "passed"} <= check.keys()):
            measured[link.value.strip()] = stmt.lineno
    for stmt in tree.body:
        candidates = stmt.body + stmt.orelse if isinstance(stmt, ast.If) else [stmt]
        for item in candidates:
            gap = appended(item, "unverified_assumptions").get("id")
            if not isinstance(gap, ast.Constant) or not isinstance(gap.value, str):
                continue
            key = gap.value.strip()
            if key and key in measured:
                return (
                    f"假设 {key[:64]} 在第 {measured[key]} 行已有实测检查，"
                    f"第 {item.lineno} 行又登记为缺证。实测失败也要保留原检查和失败值。"
                    "已有充分观测时去掉重复的缺证声明，不能删除失败项或改变阈值。"
                    "若证据不足则保留缺证说明，仅移除不适用的检查关联。"
                )
    return ""


def field_scan_outcome(reason: str) -> str:
    """Recognize an observation alone, never a statement about missing evidence."""
    subject = r"(?:原始|输入)?(?:数据文件|文件|数据|记录|表)中?"
    issues = r"(?:缺失值?|空值)(?:或(?:格式异常|异常格式))?"
    clean = subject + r"(?:无|没有|不存在)" + issues + r"(?:，可直接读取处理)?[。.]?"
    if re.fullmatch(clean, reason):
        return "clean"
    if re.fullmatch(subject + r"(?:有|存在|发现)" + issues + r"[。.]?", reason):
        return "dirty"
    return ""


def _field_scan_gap(tree: ast.Module) -> str:
    """Both outcomes of a measured field scan were filed as evidence gaps."""
    def gap(branch: list[ast.stmt]) -> tuple[str, str, str] | None:
        match branch:
            case [ast.Expr(value=ast.Call(
                func=ast.Attribute(value=target, attr="append"), args=[item], keywords=[],
            ))]:
                fields = _check_fields(item)
            case _:
                return None
        match target:
            case ast.Name(id="unverified_assumptions"):
                owner = ""
            case ast.Attribute(value=ast.Name(id="self"), attr="unverified_assumptions"):
                owner = "self"
            case _:
                return None
        match fields.get("id"), fields.get("reason"):
            case ast.Constant(value=str(key)), ast.Constant(value=str(reason)) if key.strip():
                return owner, key.strip(), reason.strip()
        return None

    # A scan can be inconclusive for either outcome (e.g. missing ground truth).
    # Only diagnose explicit opposite observations, not explanations of uncertainty.
    for node in ast.walk(tree):
        if not isinstance(node, ast.If) or not node.orelse:
            continue
        clean, dirty = gap(node.body), gap(node.orelse)
        if not clean or not dirty or clean[:2] != dirty[:2]:
            continue
        tests = node.test.values if isinstance(node.test, ast.BoolOp) and isinstance(
            node.test.op, ast.And
        ) else [node.test]
        if not all(isinstance(t, ast.Compare) and isinstance(t.left, (ast.Name, ast.Attribute))
                   and len(t.ops) == 1 and isinstance(t.ops[0], ast.Eq)
                   and isinstance(t.comparators[0], ast.Constant)
                   and t.comparators[0].value == 0 for t in tests):
            continue
        if field_scan_outcome(clean[2]) == "clean" and field_scan_outcome(dirty[2]) == "dirty":
            return (
                f"第 {node.lineno} 行把无缺失和有异常两种实测结果都登记为缺证。"
                f"若假设 {clean[1][:64]} 核对的是这些字段，在缺失和格式检查的 checks 字典中"
                f"填写 assumption_id={clean[1][:64]!r}，无论通过与否都保留实测值、原阈值和判定。"
                "不要把实测结论写入 unverified_assumptions。若确实缺证，具体说明缺少什么依据。"
            )
    return ""


def _field_read(expr: ast.expr, row: str, field: str) -> bool:
    match expr:
        case ast.Subscript(value=ast.Name(id=key), slice=ast.Constant(value=column)):
            return key == row and column == field
        case ast.Call(func=ast.Attribute(value=ast.Name(id=key), attr="get"),
                      args=[ast.Constant(value=column), *default], keywords=[]):
            return (key == row and column == field and (not default or (
                len(default) == 1 and isinstance(default[0], ast.Constant)
                and default[0].value in ("", None)
            )))
    return False


def _without_strip(expr: ast.expr) -> ast.expr:
    match expr:
        case ast.Call(func=ast.Attribute(value=value, attr="strip"), args=[], keywords=[]):
            return value
    return expr


def _nonempty_comparison(test: ast.expr) -> ast.expr:
    """Only strip presence guards on the exact operand compared with the hit code."""
    if not isinstance(test, ast.BoolOp) or not isinstance(test.op, ast.And):
        return test
    *guards, comparison = test.values
    if not isinstance(comparison, ast.Compare):
        return test
    operand = ast.dump(_without_strip(comparison.left))
    for guard in guards:
        if ast.dump(_without_strip(guard)) == operand:
            continue
        match guard:
            case ast.UnaryOp(op=ast.Not(), operand=ast.Call(
                func=ast.Attribute(value=value, attr="isspace"), args=[], keywords=[],
            )) if ast.dump(value) == operand:
                continue
        return test
    return comparison


def outcome_codes(expr: ast.expr, hit: str) -> bool:
    if not isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        return False
    values = [v.value for v in expr.elts if isinstance(v, ast.Constant)
              and isinstance(v.value, str)]
    return len(values) == len(expr.elts) and hit in values


def outcome_counters(
    tree: ast.Module, field: str, hit: str,
) -> Iterator[tuple[int, str, bool]]:
    """Trace direct reads into counters. A membership test is not itself a failure."""
    for loop in ast.walk(tree):
        if not isinstance(loop, ast.For) or not isinstance(loop.target, ast.Name):
            continue
        aliases: set[str] = set()
        for stmt in loop.body:
            # Only follow a direct field read, not a recoded or shadowed value.
            if isinstance(stmt, ast.If) and len(stmt.body) == 1:
                match _nonempty_comparison(stmt.test), stmt.body[0]:
                    case (ast.Compare(left=operand, ops=[op], comparators=[rhs]),
                          ast.AugAssign(target=ast.Name(id=name), op=ast.Add(),
                                        value=ast.Constant(value=1))):
                        operand = _without_strip(operand)
                        direct = _field_read(operand, loop.target.id, field)
                        alias_used = isinstance(operand, ast.Name) and operand.id in aliases
                        if direct or alias_used:
                            match op, rhs:
                                case ast.NotEq(), ast.Constant(value=value) if value == hit:
                                    yield stmt.lineno, name, False
                                case ast.NotIn(), _ if outcome_codes(rhs, hit):
                                    yield stmt.lineno, name, True
            for child in ast.walk(stmt):
                if isinstance(child, ast.Name) and not isinstance(child.ctx, ast.Load):
                    aliases.discard(child.id)
            match stmt:
                case ast.Assign(targets=[ast.Name(id=alias)], value=expr) if _field_read(
                    _without_strip(expr), loop.target.id, field
                ):
                    aliases.add(alias)


def _misclassified_outcomes(tree: ast.Module, goal: str) -> str:
    """Stop unsupported zero-error assertions before recording a spurious threshold."""
    from .rate_checks import open_outcome_rule

    rule = open_outcome_rule(goal)
    if not rule:
        return ""
    field, hit, _ = rule
    counters: set[str] = set()
    for node in ast.walk(tree):
        match _check_fields(node):
            case {"name": ast.Constant(value=str(label)), "value": ast.Name(id=counter),
                  "threshold": ast.Constant(value=0), "operator": ast.Constant(value="==" | "<=")}:
                if re.search(r"格式异常|格式错误|无效|非法|不合法", label):
                    counters.add(counter)
    for line, name, enumerated in outcome_counters(tree, field, hit):
        if name in counters:
            condition = "不在自行枚举的列表内" if enumerated else f"不等于「{hit}」"
            return (
                f"第 {line} 行把「{field}」{condition}的记录计入了格式错误 {name}。"
                f"题面仅规定「{hit}」计入分子，其他结果也计入分母。"
                "区分未命中、缺失和格式错误。只核验有明确依据的格式规则。"
                "不得过滤样本、写死零、删除已登记检查或放宽门槛。"
            )
    return ""


def _empty_check_return(tree: ast.Module, functions: list[ast.FunctionDef]) -> str:
    """Only flag an overwritten result built by direct, module-level compare calls."""
    for stmt in tree.body:
        match stmt:
            case ast.Assign(targets=[ast.Name(id="checks")], value=ast.Call(
                func=ast.Name(id=target),
            )):
                pass
            case _:
                continue
        writers = [fn for fn in functions if fn.name == target]
        if len(writers) != 1 or writers[0].decorator_list or target == "compare":
            continue
        fn = writers[0]
        body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
        match body:
            case [ast.Assign(targets=[ast.Name(id="checks")], value=ast.List(elts=[])),
                  *calls, ast.Return(value=ast.Name(id="checks"))]:
                pass
            case _:
                continue
        # No aliases, conditional paths, closures, explicit target arguments
        # or local mutations. In particular a nested compare can be correct.
        if not calls or not all(
            isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)
            and isinstance(s.value.func, ast.Name) and s.value.func.id == "compare"
            for s in calls
        ):
            continue
        if any((isinstance(n, ast.Name) and n.id == "checks")
               or (isinstance(n, ast.arg) and n.arg in {"checks", "compare"})
               for branch in [fn.args, *calls] for n in ast.walk(branch)):
            continue
        return (
            f"第 {stmt.lineno} 行用 {target} 返回的空列表覆盖了全局 checks。"
            f"第 {body[0].lineno} 行的局部 checks 从未追加检查，compare 写入的是全局列表。"
            f"把 compare 的定义移入 {target}，放在 checks = [] 之后和首次调用之前。"
            "只初始化一次，原样保留所有比较、编号、阈值与失败项。"
        )
    return ""


def _compare_scope_problem(tree: ast.Module, source: str) -> str:
    """A module-level compare cannot append to a caller's local list."""
    functions = [stmt for stmt in tree.body if isinstance(stmt, ast.FunctionDef)]
    helpers = [fn for fn in functions if fn.name == "compare"]
    if len(helpers) != 1 or helpers[0].decorator_list:
        return ""
    helper = helpers[0]
    if not any(isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
               and call.func.id == "compare" for call in ast.walk(tree)):
        return ""
    if any((isinstance(n, ast.Name) and n.id in {"globals", "exec", "locals", "vars"})
           or (isinstance(n, ast.alias) and n.name == "*") for n in ast.walk(tree)):
        return ""
    try:
        module = symtable.symtable(source, "<validation>", "exec")
    except (SyntaxError, ValueError, RecursionError):
        return ""
    for stmt in helper.body:
        match stmt:
            case ast.Expr(value=ast.Call(func=ast.Attribute(
                value=ast.Name(id="checks"), attr="append",
            ))):
                for block in module.get_children():
                    if (block.get_name() == "compare" and block.get_lineno() == helper.lineno
                            and "checks" in block.get_identifiers()
                            and block.lookup("checks").is_global()):
                        if "checks" in module.get_identifiers():
                            return _empty_check_return(tree, functions)
                        return (
                            f"第 {stmt.lineno} 行 compare 使用了未定义的全局 checks。"
                            "如果 checks 是主函数的局部列表，请把 compare 定义移到该函数内部，"
                            "放在 checks = [] 之后、首次调用之前，确保最终输出的是同一个列表。"
                        )
    return ""


def _fixed_unique_count(tree: ast.Module, goal: str) -> str:
    """A guessed total can be wrong, so matching observed totals alone is insufficient."""
    if "去重" not in goal:
        return ""
    # Resolve only single, unconditional module assignments before the check.
    # Do not infer the value of parameters, loop counters or conditional writes.
    writes: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            writes[node.id] = writes.get(node.id, 0) + 1
        elif isinstance(node, ast.alias):
            writes[node.asname or node.name.split(".")[0]] = 2
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            writes[node.name] = 2
    if "len" in writes:
        return ""
    bindings: dict[str, ast.expr] = {}
    declared = set(re.findall(r"(?<![\d.])[0-9]{1,15}(?![\d.])", goal))

    def resolve(expr: ast.expr) -> ast.expr:
        return bindings.get(expr.id, expr) if isinstance(expr, ast.Name) else expr

    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target = stmt.targets[0]
            if isinstance(target, ast.Name) and writes.get(target.id) == 1:
                bindings[target.id] = resolve(stmt.value)
        if not isinstance(stmt, (ast.Expr, ast.If, ast.Assign)):
            continue
        nodes = list(ast.walk(stmt))
        if any(isinstance(it, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                               ast.Lambda, ast.comprehension)) for it in nodes):
            continue
        for it in nodes:
            fields = _check_fields(it)
            check = fields.get("passed")
            if not (isinstance(check, ast.Compare) and len(check.ops) == 1
                    and isinstance(check.ops[0], ast.Eq)):
                continue
            label = " ".join(str(v.value) for k, v in fields.items()
                             if k in ("id", "name") and isinstance(v, ast.Constant))
            pattern = r"唯一.*数|不同键数|去重后.*数|unique.*count|count.*unique"
            if not re.search(pattern, label, re.I):
                continue
            measured, expected = resolve(check.left), resolve(check.comparators[0])
            if isinstance(measured, ast.Constant):
                measured, expected = expected, measured
            if (isinstance(measured, ast.Call) and isinstance(measured.func, ast.Name)
                    and measured.func.id == "len" and len(measured.args) == 1
                    and isinstance(expected, ast.Constant) and type(expected.value) is int
                    and expected.value > 1 and str(expected.value) not in declared):
                return (
                    f"第 {check.lineno} 行把去重后的记录数与题目没有指定的固定值比较。"
                    "从原表独立计算不同键数，与结果表读取的总体样本数比较。"
                    "如另有筛选条件，两边须采用相同的纳入规则。请勿猜测或抄写样本量。"
                )
    return ""


def independent_check_problem(source: str, *, observed_counts=(), goal: str = "") -> str:
    """Reject concrete self-comparisons in Python check records before execution."""
    if "passed" not in source and "compare" not in source:
        return ""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return ""
    if "unverified_assumptions" in source and (
        problem := _conflicting_declarations(tree) or _field_scan_gap(tree)
    ):
        return problem
    if ("compare" in source and "checks" in source
            and (problem := _compare_scope_problem(tree, source))):
        return problem
    if ("计入分母" in goal and ("!=" in source or "not" in source)
            and (problem := _misclassified_outcomes(tree, goal))):
        return problem
    if "fieldnames" in source and "保留原列" in goal and "results.csv" in source:
        from .source_preflight import mixed_reader_headers

        if problem := mixed_reader_headers(tree):
            return problem
    # The example in the task card is not an injected function. Only flag
    # bare top-level calls, and abstain on any possible local/import binding.
    call_site = next((
        stmt.lineno for stmt in tree.body
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
        and isinstance(stmt.value.func, ast.Name) and stmt.value.func.id == "compare"
        and len(stmt.value.args) >= 4
    ), None)
    if call_site and not any(
        (isinstance(node, ast.Name) and node.id == "compare" and isinstance(node.ctx, ast.Store))
        or (isinstance(node, ast.alias)
            and (node.asname or node.name.split(".")[0]) in ("compare", "*"))
        or getattr(node, "name", None) == "compare"
        for node in ast.walk(tree)
    ):
        return (
            f"第 {call_site} 行使用了未定义的 compare。示例函数不会自动加载。"
            "请先初始化 checks 并在首次调用前完整定义 compare，或直接逐项构造检查。"
            "CSV 单元格是字符串，请按题意转为数值再求差。"
        )
    if "passed" not in source:
        return ""
    # The prompt's compare(id, label, recomputed, delivered, ...) helper
    # can hide a literal behind a local variable outside the checks list.
    counts = {n for n in observed_counts if type(n) is int and n > 1}
    if counts:
        if problem := _fixed_unique_count(tree, goal):
            return problem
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

    # A scalar initialised to zero and never updated cannot measure a defect.
    # Stay at module scope and abstain on rebinding, dynamic writes or branches.
    top_level_checks = {
        arg for stmt in tree.body if isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Call) and isinstance(stmt.value.func, ast.Attribute)
        and stmt.value.func.attr == "append" for arg in stmt.value.args
    }
    zero_counters = {
        stmt.targets[0].id: stmt.targets[0] for stmt in tree.body
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name) and isinstance(stmt.value, ast.Constant)
        and type(stmt.value.value) in (int, float) and stmt.value.value == 0
    }
    for item in parents:
        if (isinstance(item, ast.Name) and not isinstance(item.ctx, ast.Load)
                and zero_counters.get(item.id) is not item):
            zero_counters.pop(item.id, None)
        elif isinstance(item, ast.alias):
            zero_counters.pop(item.asname or item.name.split(".")[0], None)
        elif isinstance(item, ast.Name) and item.id in {"exec", "globals", "locals", "vars"}:
            zero_counters.clear()

    def same_expression(left: ast.expr, right: ast.expr) -> bool:
        # Repeated next(), pop(), etc. can observe different values.
        return ast.dump(left) == ast.dump(right) and all(
            isinstance(call.func, ast.Name) and call.func.id in {"len", "float", "int", "abs", "round"}
            for call in ast.walk(left) if isinstance(call, ast.Call)
        )

    problems = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Dict, ast.Call)):
            continue
        fields = _check_fields(node)
        if not {"id", "value", "threshold", "passed"} <= fields.keys():
            continue
        value, threshold, passed = fields["value"], fields["threshold"], fields["passed"]
        fixed = isinstance(passed, ast.Constant) and passed.value is True
        if (isinstance(value, ast.Name) and value.id in zero_counters
                and isinstance(threshold, ast.Constant) and threshold.value == 0
                and zero_counters[value.id].lineno < node.lineno and isinstance(passed, ast.Compare)
                and same_expression(passed.left, value) and node in top_level_checks):
            return (
                f"第 {node.lineno} 行的 {value.id} 只初始化为 0，从未按数据更新。"
                "请逐行检查对应字段，实际累计异常次数，再用该计数与原阈值比较。"
                "保留原检查编号和比较方向。未定义格式规则时，说明缺少的依据，不要报告通过。"
            )
        if same_expression(value, threshold):
            problems.append(f"第 {node.lineno} 行用相同表达式作观测值和门槛")
        elif (isinstance(passed, ast.Compare) and len(passed.ops) == 1
              and same_expression(passed.left, passed.comparators[0])):
            problems.append(f"第 {node.lineno} 行的 passed 只和自身比较")
        elif fixed and not conditional(node):
            problems.append(f"第 {node.lineno} 行写死 passed=True")
    if not problems:
        return ""
    return ("、".join(problems[:6]) + "。请比较独立得到的量。"
            "不要在 if 和 else 分支分别填固定的 1 和 0。先计算差异数，再在分支外统一添加检查，"
            "例如两边键集合的差异数为 len(raw_keys ^ delivered_keys)。"
            "要检验唯一性，计算有效记录中的重复键个数；"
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
