"""Conservative Python data-flow checks for explicitly partitioned holdout data.

Recognizes split/partition/subset/set train/test filters, follows common array and
dataframe transformations, and inspects local helper calls. It is not a proof of
isolation: dynamic code, external helpers and implicit row-index splits still
require independent review. Merely reading or predicting the holdout is allowed.
"""
from __future__ import annotations

import ast
import re

from .baseline_checks import baseline_leaks

_SPLIT_COLUMNS = {"split", "partition", "subset", "set"}
_TRAIN = {"train", "training"}
_TEST = {"test", "testing", "holdout"}
_READERS = {"read_csv", "read_excel", "read_parquet", "read_table", "read_json"}
_FITTERS = {"fit", "fit_transform", "fit_predict", "partial_fit", "lstsq", "OLS", "WLS", "GLM"}


def holdout_leaks(tree: ast.Module) -> list[tuple[int, str]]:
    """Return concrete call sites whose training inputs include fixed test rows."""
    return sorted(set(_Flow(tree).run()) | set(baseline_leaks(tree.body)))


class _Flow:
    def __init__(self, tree: ast.Module):
        self.tree = tree
        self.functions = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        self.fixed: set[str] = set()
        self.leaks: dict[int, str] = {}
        self.active: set[str] = set()
        self.masks: dict[str, tuple[set[str], str]] = {}
        self.defaults: dict[str, dict[str, set[str]]] = {}
        self.baselines_in_helpers: dict[ast.FunctionDef, dict[int, str]] = {}

    def run(self) -> list[tuple[int, str]]:
        # First discover fixed partitions, then inspect all training calls,
        # including ones written above the test-set assignment.
        self.block(self.tree.body, {})
        self.leaks.clear()
        self.masks.clear()
        self.defaults.clear()
        self.block(self.tree.body, {})
        return sorted(self.leaks.items())

    @staticmethod
    def call_name(node: ast.Call) -> str:
        return node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")

    def partition(self, node: ast.AST, env: dict[str, set[str]]) -> tuple[set[str], str] | None:
        if isinstance(node, ast.Name):
            return self.masks.get(node.id)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitAnd):
            # Additional row restrictions cannot introduce heldout rows.
            left_partition = self.partition(node.left, env)
            right_partition = self.partition(node.right, env)
            return left_partition or right_partition
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "eq" and len(node.args) == 1):
            node = ast.Compare(left=node.func.value, ops=[ast.Eq()], comparators=node.args)
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
            left, right = node.left, node.comparators[0]
            if isinstance(left, ast.Constant):
                left, right = right, left
            if isinstance(left, ast.Subscript) and isinstance(left.slice, ast.Constant):
                column = left.slice.value
            elif isinstance(left, ast.Attribute):
                column = left.attr
            else:
                return None
            if (column in _SPLIT_COLUMNS and isinstance(right, ast.Constant)
                    and isinstance(right.value, str) and right.value.lower() in _TRAIN | _TEST):
                source = self.expr(left.value, env)
                self.fixed.update(source)
                return source, right.value.lower()
        return None

    def expr(self, node: ast.AST | None, env: dict[str, set[str]]) -> set[str]:
        if node is None:
            return set()
        if isinstance(node, ast.Name):
            return set(env.get(node.id, ()))
        if isinstance(node, ast.Subscript):
            mask = node.slice.elts[0] if isinstance(node.slice, ast.Tuple) else node.slice
            partition = self.partition(mask, env)
            source = self.expr(node.value, env)
            if partition and source == partition[0]:
                return set() if partition[1] in _TRAIN else source
            return source | self.expr(node.slice, env)
        if isinstance(node, ast.Call):
            name = self.call_name(node)
            if name in _READERS:
                return {f"data:{node.lineno}:{node.col_offset}"}
            receiver = self.expr(node.func.value, env) if isinstance(node.func, ast.Attribute) else set()
            args = [self.expr(arg, env) for arg in node.args]
            kwargs = {kw.arg: self.expr(kw.value, env) for kw in node.keywords}
            inputs = set().union(*args, *kwargs.values())
            if name == "len":
                return set()  # Row counts are metadata, not observations.
            if name == "query" and node.args and isinstance(node.args[0], ast.Constant):
                match = re.fullmatch(r"\s*(split|partition|subset|set)\s*==\s*['\"](train|training|test|testing|holdout)['\"]\s*",
                                     str(node.args[0].value), re.I)
                if match:
                    self.fixed.update(receiver)
                    return set() if match[2].lower() in _TRAIN else receiver
            fitting = name in _FITTERS or name.startswith("fit_")
            if (fitting or name == "train_test_split") and inputs & self.fixed:
                self.leaks[node.lineno] = (
                    f"{name}(…) 的输入含固定测试集或未排除测试集的全量数据；"
                    "拟合、重切分与重采样只能使用原训练集，测试集保留用于最终评估"
                )
            if fitting:
                # Fitted coefficients/models are not row collections.
                return set()
            if name in self.functions and name not in self.active:
                function = self.functions[name]
                if function not in self.baselines_in_helpers:
                    self.baselines_in_helpers[function] = dict(baseline_leaks(function.body))
                self.leaks.update(self.baselines_in_helpers[function])
                local = dict(env)
                params = function.args.posonlyargs + function.args.args
                defaults = self.defaults.get(name, {})
                for index, param in enumerate(params):
                    local[param.arg] = args[index] if index < len(args) else kwargs.get(param.arg, defaults.get(param.arg, set()))
                for param in function.args.kwonlyargs:
                    local[param.arg] = kwargs.get(param.arg, defaults.get(param.arg, set()))
                previous_masks = dict(self.masks)
                self.active.add(name)
                try:
                    return self.block(function.body, local)
                finally:
                    self.active.remove(name)
                    self.masks = previous_masks
            return receiver | inputs
        if isinstance(node, ast.Attribute):
            if node.attr in {"shape", "size", "ndim"}:
                return set()
            return self.expr(node.value, env)
        # Index arrays, concatenations, arithmetic and containers preserve origins.
        return set().union(*(self.expr(child, env) for child in ast.iter_child_nodes(node)))

    def assign(self, target: ast.AST, value: set[str], env: dict[str, set[str]]) -> None:
        if isinstance(target, ast.Name):
            env[target.id] = set(value)
            self.masks.pop(target.id, None)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for item in target.elts:
                self.assign(item, value, env)

    def block(self, statements: list[ast.stmt], env: dict[str, set[str]]) -> set[str]:
        returned: set[str] = set()
        for stmt in statements:
            if isinstance(stmt, ast.FunctionDef):
                params = stmt.args.posonlyargs + stmt.args.args
                defaults = {param.arg: self.expr(value, env) for param, value in
                            zip(params[len(params) - len(stmt.args.defaults):], stmt.args.defaults)}
                defaults.update({param.arg: self.expr(value, env) for param, value in
                                 zip(stmt.args.kwonlyargs, stmt.args.kw_defaults) if value is not None})
                self.defaults[stmt.name] = defaults
                continue
            if isinstance(stmt, (ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                value = self.expr(stmt.value, env)
                mask = self.partition(stmt.value, env) if stmt.value else None
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                for target in targets:
                    if (isinstance(target, (ast.Tuple, ast.List)) and isinstance(stmt.value, (ast.Tuple, ast.List))
                            and len(target.elts) == len(stmt.value.elts)):
                        for element, item in zip(target.elts, stmt.value.elts):
                            self.assign(element, self.expr(item, env), env)
                        continue
                    self.assign(target, value, env)
                    if mask and isinstance(target, ast.Name):
                        self.masks[target.id] = mask
            elif isinstance(stmt, ast.Return):
                returned |= self.expr(stmt.value, env)
            elif isinstance(stmt, ast.If):
                self.expr(stmt.test, env)
                left, right = dict(env), dict(env)
                returned |= self.block(stmt.body, left) | self.block(stmt.orelse, right)
                for key in left.keys() | right.keys():
                    env[key] = left.get(key, set()) | right.get(key, set())
            elif isinstance(stmt, (ast.For, ast.While)):
                # One symbolic iteration; join with the zero-iteration path.
                loop_env = dict(env)
                if isinstance(stmt, ast.For):
                    self.assign(stmt.target, self.expr(stmt.iter, env), loop_env)
                else:
                    self.expr(stmt.test, env)
                returned |= self.block(stmt.body, loop_env) | self.block(stmt.orelse, loop_env)
                for key, value in loop_env.items():
                    env[key] = env.get(key, set()) | value
            elif isinstance(stmt, (ast.Try, ast.With)):
                if isinstance(stmt, ast.With):
                    for resource in stmt.items:
                        self.expr(resource.context_expr, env)
                returned |= self.block(stmt.body, env)
                if isinstance(stmt, ast.Try):
                    for handler in stmt.handlers:
                        returned |= self.block(handler.body, env)
                    returned |= self.block(stmt.orelse, env) | self.block(stmt.finalbody, env)
            else:
                self.expr(stmt, env)
        return returned
