"""Recognize scores that use their own observations as predictions or to fit a baseline."""

import ast
import re
from collections.abc import Iterator

_ERRORS = {"mean_squared_error", "root_mean_squared_error", "mean_absolute_error", "rmse", "mae"}
_SPLIT = {"val", "valid", "validation", "test", "holdout"}


def _words(label: str) -> set[str]:
    separated = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", label)
    return set(re.findall(r"[a-z0-9]+", separated.lower()))


def _held_out(label: str) -> bool:
    return bool(_words(label) & _SPLIT) or any(term in label for term in ("验证", "测试", "留出"))


class _Bindings:
    """Bind each name at its point of use so later reassignments do not change a fit."""

    def __init__(self) -> None:
        self.names: dict[str, ast.expr] = {}
        self.refs: dict[ast.Name, ast.expr] = {}

    def resolve(self, expr: ast.expr) -> ast.expr:
        if isinstance(expr, ast.Name):
            return self.refs.get(expr, expr)
        return expr

    def values(self, expr: ast.expr) -> ast.expr:
        expr = self.resolve(expr)
        while (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr in {"copy", "to_numpy"}
            and not expr.args
            and not expr.keywords
        ):
            expr = self.resolve(expr.func.value)
        return expr

    def capture(self, expr: ast.expr) -> None:
        for node in ast.walk(expr):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                self.refs[node] = self.names.setdefault(node.id, node)

    def target(self, expr: ast.expr) -> tuple[object, ...]:
        """Identify the exact fitted values. Different filters are different targets."""
        expr = self.values(expr)
        if isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Constant):
            return self.target(expr.value), expr.slice.value
        if isinstance(expr, ast.Subscript) and isinstance(expr.slice, ast.Name):
            return self.target(expr.value), self.resolve(expr.slice)
        return (expr,)

    def held_out_column(self, expr: ast.expr) -> bool:
        """Follow aliases and literal selections; every item in a vector must come from holdout."""
        pending = [expr]
        visited: set[ast.expr] = set()
        while pending:
            item = pending.pop()
            if item in visited:
                continue
            visited.add(item)
            if isinstance(item, ast.Name) and _held_out(item.id):
                continue
            source = self.resolve(item)
            if source is not item:
                pending.append(source)
            elif isinstance(item, ast.Subscript) and isinstance(item.slice, ast.Constant):
                pending.append(item.value)
            elif isinstance(item, ast.Attribute) and item.attr in {"values", "iloc", "loc"}:
                pending.append(item.value)
            elif isinstance(item, (ast.List, ast.Tuple)) and item.elts:
                pending.extend(item.elts)
            else:
                return False
        return True

    def observed(self, expr: ast.expr) -> Iterator[tuple[object, ...]]:
        expr = self.values(expr)
        yield self.target(expr)
        if isinstance(expr, ast.Subscript):
            selector = expr.slice
            if isinstance(expr.value, ast.Attribute) and expr.value.attr in {"iloc", "loc"}:
                if not isinstance(selector, ast.Tuple):
                    yield from self.observed(expr.value.value)
                elif expr.value.attr == "loc" and len(selector.elts) == 2:
                    column = selector.elts[1]
                    if isinstance(column, ast.Constant):
                        for table in self.observed(expr.value.value):
                            yield table, column.value
            elif isinstance(selector, ast.Constant):
                # Keep the column identity even when its table is a row subset.
                for table in self.observed(expr.value):
                    yield table, selector.value
            elif isinstance(selector, (ast.Compare, ast.Slice, ast.Name)):
                yield from self.observed(expr.value)

    def repeated_selection_note(self, truth: ast.expr) -> str:
        vector = self.values(truth)
        if not isinstance(vector, (ast.List, ast.Tuple)) or len(vector.elts) < 2:
            return ""
        if not all(isinstance(item, ast.Name) for item in vector.elts):
            return ""
        selections = [self.values(item) for item in vector.elts]
        if not all(isinstance(item, ast.Subscript) for item in selections):
            return ""
        expressions = {ast.unparse(item) for item in selections}
        if len(expressions) == 1:
            expression = expressions.pop()
            excerpt = expression if len(expression) <= 120 else expression[:117] + "..."
            return (f"。{len(selections)} 项真值使用了相同的索引表达式 {excerpt}，"
                    "请逐项对照实体、时间及原表字段")
        return ""

    def copied_truth(self, truth: ast.expr, prediction: ast.expr) -> bool:
        """Match direct vector aliases, optionally indexed at the very same position."""
        if isinstance(truth, ast.Subscript) and isinstance(prediction, ast.Subscript):
            if not (isinstance(truth.slice, ast.Name) and isinstance(prediction.slice, ast.Name)
                    and truth.slice.id == prediction.slice.id):
                return False
            truth, prediction = truth.value, prediction.value
        if not isinstance(truth, ast.Name) or not isinstance(prediction, ast.Name):
            return False
        predicted = _words(prediction.id)
        return (bool(_words(truth.id) & {"actual", "observed", "truth", "true"})
                and bool(predicted & {"prediction", "predictions", "pred", "predicted", "forecast"})
                and "oracle" not in predicted
                and self.resolve(truth) is self.resolve(prediction))

    def statistic(self, expr: ast.expr) -> tuple[ast.expr, int, str] | None:
        expr = self.resolve(expr)
        if (
            isinstance(expr, ast.Subscript)
            and isinstance(expr.value, ast.Attribute)
            and expr.value.attr in {"loc", "iloc"}
        ):
            return self.statistic(expr.value.value)
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Mult):
            # [constant] * count broadcasts the fitted statistic over predictions.
            for side, count in ((expr.left, expr.right), (expr.right, expr.left)):
                count = self.resolve(count)
                known_count = (isinstance(count, ast.Constant) and type(count.value) is int) or (
                    isinstance(count, ast.Call)
                    and isinstance(count.func, ast.Name)
                    and count.func.id == "len"
                )
                if isinstance(side, ast.List) and len(side.elts) == 1 and known_count:
                    return self.statistic(side.elts[0])
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
            name = expr.func.attr
            if name in {"mean", "median"} and not expr.keywords:
                if not expr.args:
                    return expr.func.value, expr.lineno, name
                if (
                    len(expr.args) == 1
                    and isinstance(expr.func.value, ast.Name)
                    and expr.func.value.id in {"np", "numpy"}
                ):
                    return expr.args[0], expr.lineno, name
            if name == "fillna" and len(expr.args) == 1 and isinstance(expr.args[0], ast.Constant):
                return self.statistic(expr.func.value)
            if name in {"Series", "DataFrame", "repeat"} and expr.args:
                return self.statistic(expr.args[0])
            if name in {"full", "full_like"} and len(expr.args) >= 2:
                return self.statistic(expr.args[1])
        return None

    def check_score(self, label: str, expr: ast.expr) -> Iterator[tuple[int, str]]:
        if not (_words(label) & {"error", "rmse", "mse", "mae"} or "误差" in label):
            return
        # Follow the loss expression itself. Centering an unrelated feature
        # inside model.predict(...) is not evidence about the fitted target.
        pending = [expr]
        visited: set[ast.expr] = set()
        words = _words(label)
        model_score = bool(words & (_SPLIT | {"model", "cv"})) and not words & {"oracle", "sanity", "identity"}
        while pending:
            node = self.resolve(pending.pop())
            if node in visited:
                continue
            visited.add(node)
            pairs: tuple[tuple[ast.expr, ast.expr], ...]
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub):
                pairs = ((node.left, node.right), (node.right, node.left))
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
                pending.append(node.left)
                continue
            elif isinstance(node, (ast.ListComp, ast.GeneratorExp)):
                # Only descend into a rowwise loss. A comprehension can shadow a
                # surrounding prediction or observation with an unrelated local value.
                bound = {n.id for gen in node.generators for n in ast.walk(gen.target) if isinstance(n, ast.Name)}
                indices = {s.slice for s in ast.walk(node.elt) if isinstance(s, ast.Subscript)}
                if model_score and all(n in indices for n in ast.walk(node.elt) if isinstance(n, ast.Name) and n.id in bound):
                    pending.append(node.elt)
                continue
            elif isinstance(node, ast.Call):
                name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                if name in {"float", "sqrt", "square", "mean", "nanmean", "abs", "absolute"}:
                    if node.args:
                        pending.append(node.args[0])
                    elif isinstance(node.func, ast.Attribute):
                        pending.append(node.func.value)
                    continue
                if name not in _ERRORS:
                    continue
                keywords = {kw.arg: kw.value for kw in node.keywords}
                truth_arg = node.args[0] if node.args else keywords.get("y_true")
                pred_arg = node.args[1] if len(node.args) > 1 else keywords.get("y_pred")
                if truth_arg is None or pred_arg is None:
                    continue
                pairs = ((truth_arg, pred_arg),)
            else:
                continue
            for truth, prediction in pairs:
                if model_score and self.copied_truth(truth, prediction):
                    yield node.lineno, "模型误差直接用实测序列作为同位置的预测。请从独立的输入生成预测，再与对应观测配对评分。"
                fit = self.statistic(prediction)
                if fit:
                    target, line, method = fit
                    base = truth
                    while isinstance(base, (ast.Attribute, ast.Subscript)):
                        base = base.value
                    named_holdout = isinstance(base, ast.Name) and _held_out(base.id)
                    scored_holdout = (
                        _held_out(label) or named_holdout or self.held_out_column(truth)
                    )
                    if scored_holdout and self.target(target) in self.observed(truth):
                        yield (
                            node.lineno,
                            (
                                f"验证或测试误差使用的常数预测在第 {line} 行对含评分样本的目标序列"
                                f"调用了 {method}()。请用训练集估计基线并在原留出集重新计算误差"
                                + self.repeated_selection_note(truth)
                            ),
                        )


def baseline_leaks(statements: list[ast.stmt]) -> Iterator[tuple[int, str]]:
    bindings = _Bindings()
    for stmt in statements:
        if isinstance(stmt, ast.If):
            yield from baseline_leaks(stmt.body)
            yield from baseline_leaks(stmt.orelse)
        if (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
                and isinstance(stmt.value.func, ast.Attribute) and stmt.value.func.attr == "fit"
                and isinstance(stmt.value.func.value, ast.Name) and not stmt.value.keywords
                and all(isinstance(arg, ast.Name) for arg in stmt.value.args)):
            # Fitting an estimator does not rebind its caller's feature/target names.
            bindings.names.pop(stmt.value.func.value.id, None)
            continue
        if not isinstance(stmt, (ast.Assign, ast.AnnAssign)) or not stmt.value:
            # Avoid carrying uncertain aliases through branches or mutations.
            bindings.names.clear()
            continue
        expr = stmt.value
        bindings.capture(expr)
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        for target in targets:
            if isinstance(target, ast.Name):
                yield from bindings.check_score(target.id, expr)
                bindings.names[target.id] = bindings.resolve(expr)
            else:
                bindings.names.clear()
        if isinstance(expr, ast.Dict):
            for key, value in zip(expr.keys, expr.values, strict=True):
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    yield from bindings.check_score(key.value, value)
