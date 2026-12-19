"""Conservative Python checks for success-only populations in reported rates."""

from __future__ import annotations

import ast
import csv
import io
import math
import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any


def population_evidence(goal: str, raw: str, cleaned: str) -> dict:
    """Compare two complete, bounded CSVs by an explicit first-occurrence key.

    Report observations only, never infer an inclusion rule or approve a table.
    Decline ambiguous keys, changed identifiers and non-rectangular input.
    """
    try:
        tables = []
        for text in (raw, cleaned):
            reader = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
            header = next(reader, [])
            if not header or len(header) > 80 or len(set(header)) != len(header) or not all(header):
                return {}
            rows = [row for row in reader if row]
            if not rows or any(len(row) != len(header) for row in rows):
                return {}
            tables.append([dict(zip(header, row)) for row in rows])
    except csv.Error:
        return {}
    original, output = tables
    keys = [name for name in original[0] if name in output[0] and len(name) <= 80
            and re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"[`’”」 ]*(?:的)?(?:首次出现|第一次出现)", goal)]
    if len(keys) != 1:
        return {}
    key = keys[0]
    first = {}
    for row in original:
        first.setdefault(row[key], row)
    kept = {row[key] for row in output}
    if any(not value.strip() for value in first) or not kept <= first.keys():
        return {}
    removed = [row for value, row in first.items() if value not in kept]
    fields = {}
    for name in original[0]:
        if name == key or name not in output[0] or name not in goal or len(name) > 80:
            continue
        try:
            values = [float(row[name]) for row in output]
            excluded = [float(row[name]) for row in removed if row[name].strip()]
        except ValueError:
            continue
        if not all(math.isfinite(value) for value in values + excluded):
            continue
        fields[name] = {"未保留的首条记录中空值数": len(removed) - len(excluded),
                        "未保留的首条记录中负值数": sum(x < 0 for x in excluded),
                        "保留值范围": [min(values), max(values)]}
        if len(fields) >= 8:
            break
    # Compare shared cells by their original key, even when the cleaned table
    # is sorted differently. Textual changes may just be number formatting.
    shared = [name for name in original[0] if name != key and name in output[0] and len(name) <= 80]
    differences = {
        name: sum(row[name] != first[row[key]][name] for row in output) for name in shared[:12]
    }
    numeric_differences = {}
    for name in fields:
        try:
            pairs = [(Decimal(row[name]), Decimal(first[row[key]][name])) for row in output]
        except InvalidOperation:
            continue
        if all(a.is_finite() and b.is_finite() for a, b in pairs):
            numeric_differences[name] = sum(a != b for a, b in pairs)
    return {"按题面首次出现键": key, "原始行数": len(original),
            "保留行与原表首条记录的逐列数值差异行数": numeric_differences,
            "保留行与原表首条记录的逐列文本差异行数": differences,
            "后续重复行数": len(original) - len(first), "不同键数": len(first),
            "清洗表未保留的键数": len(removed), "清洗表重复行数": len(output) - len(kept),
            "清洗表行数": len(output), "数值列对照": fields}


def rate_decimal_places(goal: str) -> int | None:
    """Recognize an explicit common scale, never infer one from example values."""
    scales = set()
    for clause in re.split(r"[。；;，,（）()\n]", goal):
        if re.search(r"不(?:用|要|必)|无需|不要求|至少|最多|有效数字", clause):
            continue
        rules = re.findall(r"(?:比例|比率|各项率)\s*(?:保留|精确到)\s*"
                           r"([1-9]|1[0-5]|[一二三四五六七八九十])\s*位小数", clause.replace("两位", "二位"))
        scales.update(int(n) if n.isdigit() else "一二三四五六七八九十".index(n) + 1 for n in rules)
    return scales.pop() if len(scales) == 1 else None


def rate_comparison_problem(checks, places: int) -> str | None:
    """Flag a failed equality between an unrounded rate and its exact CSV rendering.

    Never change the reported verdict or the acceptance threshold. The script
    must rerun the comparison on the requested scale, keeping its original ID.
    """
    for row in checks:
        if not isinstance(row, Mapping) or row.get("passed") is not False or row.get("operator") != "==":
            continue
        if "threshold_metric" in row or "value_metric" in row:
            continue
        if not re.search(r"比例|率|(?:^|[_ ])(?:rate|ratio|proportion)(?:$|[_ ])",
                         f"{row.get('id', '')} {row.get('name', '')}", re.I):
            continue
        value, threshold = row.get("value"), row.get("threshold")
        if not all(type(v) in (float, int) and 0 <= v <= 1 for v in (value, threshold)):
            continue
        if value != threshold and float(format(value, f".{places}f")) == threshold:
            return (f"检查 {str(row.get('id'))[:80]} 把未舍入的比例与按 {places} 位小数显示的值直接判等。"
                    f'请将原表重算比例用 float(format(rate, ".{places}f")) 转成题面精度，'
                    "再与交付表实测值比较。保留原检查编号、阈值和方向，不要放宽容差。"
                    "仍有差异时如实报告失败。")
    return None


def rate_format_problem(table: str, places: int) -> str | None:
    """Check CSV text before numeric conversion loses trailing zeroes."""
    rows = csv.reader(io.StringIO(table.lstrip("\ufeff"), newline=""), strict=True)
    try:
        header = next(rows, [])
        fields = [i for i, key in enumerate(header)
                  if re.search(r"(?:率|比例|(?:^|[_ ])(?:rate|ratio|proportion))$", key.strip(), re.I)]
        has_rows = False
        for row in rows:
            if not any(value.strip() for value in row):
                continue
            has_rows = True
            for i in fields:
                if i >= len(row):
                    return f"results.csv 第 {rows.line_num} 行缺少 {header[i][:80]} 列，请检查输出列数。"
                value = row[i].strip()
                if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", value):
                    continue
                if not re.fullmatch(rf"[+-]?\d+\.\d{{{places}}}", value):
                    return (f"results.csv 第 {rows.line_num} 行的 {header[i][:80]} 列需保留 {places} 位小数。"
                            f'写 CSV 时用 format(rate, ".{places}f") 保留末尾的零。'
                            "保持原始计算和指标数值类型不变，重新运行完整脚本。")
        if not has_rows:
            return "results.csv 缺少数据行，请写出表头和实际统计结果。"
    except csv.Error:
        return "results.csv 无法按 CSV 解析，请检查分隔符和字段长度。"
    return None


def inconsistent_sample_size(metrics: Mapping[str, Any]) -> str | None:
    """Check explicit same-unit sample counts. Subgroups need not form a partition."""
    count_key = re.compile(r"(.+?)_?(sample_size|sample_count|样本量|样本数)$", re.I)
    groups: dict[str, dict[str, int]] = {}
    for name, value in metrics.items():
        entries = ((f"{name}_{k}", v) for k, v in value.items()) if isinstance(value, Mapping) else [(name, value)]
        for key, amount in entries:
            if not isinstance(key, str) or type(amount) not in (int, float):
                continue
            match = count_key.fullmatch(key.replace(" ", "_"))
            if not match or (isinstance(amount, float) and not amount.is_integer()):
                continue
            group, unit = match.groups()
            groups.setdefault(unit.lower(), {})[group.lower()] = int(amount)
    for counts in groups.values():
        for label in ("all", "total", "overall", "总体", "全体", "合计"):
            if label not in counts:
                continue
            largest = max(counts, key=counts.__getitem__)
            if counts[largest] > counts[label]:
                return (
                    f"总体样本量 {label}={counts[label]} 小于分组 {largest}={counts[largest]}。"
                    "逐行核对有效样本，同一有效记录同时计入总体和所属分组，"
                    "未命中记录也应计入分母。请重新计算并同步结果表与指标。"
                )
    return None


def _row_test(target: ast.expr, expr: ast.expr, *, negate: bool = False) -> str | None:
    if not (
        isinstance(target, ast.Name)
        and isinstance(expr, ast.Compare)
        and len(expr.ops) == 1
        and isinstance(expr.comparators[0], ast.Constant)
    ):
        return None
    left = expr.left
    cast = ""
    if (
        isinstance(left, ast.Call)
        and isinstance(left.func, ast.Name)
        and left.func.id in ("int", "float")
        and len(left.args) == 1
        and not left.keywords
    ):
        cast, left = left.func.id, left.args[0]
    if not (
        isinstance(left, ast.Subscript)
        and isinstance(left.value, ast.Name)
        and left.value.id == target.id
        and isinstance(left.slice, ast.Constant)
    ):
        return None
    op = type(expr.ops[0]).__name__
    if negate:
        opposite = {
            "Gt": "LtE",
            "Lt": "GtE",
            "GtE": "Lt",
            "LtE": "Gt",
            "Eq": "NotEq",
            "NotEq": "Eq",
        }
        if op not in opposite:
            return None
        op = opposite[op]
    return f"{cast}:{ast.dump(left.slice)}:{op}:{ast.dump(expr.comparators[0])}"


def _row_removal(stmt: ast.For) -> tuple[str, str] | None:
    """Match just 'for row in rows[:]: if ...: rows.remove(row)'."""
    match stmt:
        case ast.For(
            target=ast.Name(id=item),
            iter=ast.Subscript(
                value=ast.Name(id=table), slice=ast.Slice(lower=None, upper=None, step=None)
            ),
            body=[
                ast.If(
                    test=test,
                    orelse=[],
                    body=[
                        ast.Expr(
                            value=ast.Call(
                                func=ast.Attribute(value=ast.Name(id=dest), attr="remove"),
                                args=[ast.Name(id=removed)],
                                keywords=[],
                            )
                        )
                    ],
                )
            ],
            orelse=[],
        ):
            if (
                dest == table
                and removed == item
                and (key := _row_test(stmt.target, test, negate=True))
            ):
                return table, key
    return None


def _filtered_csv_rate(tree: ast.Module) -> tuple[int, str] | None:
    """Catch a writer and a scorer linked by the same intermediate CSV argument."""
    writers: dict[str, tuple[str, int]] = {}
    readers: dict[str, str] = {}
    for fn in tree.body:
        if not isinstance(fn, ast.FunctionDef) or not fn.args.args:
            continue
        nodes = list(ast.walk(fn))
        opens = {n.args[0].id for n in nodes if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name) and n.func.id == "open"
                 and n.args and isinstance(n.args[0], ast.Name)}
        writes = [n for n in nodes if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                  and n.func.attr in ("writerow", "writerows")]
        divisions = {(n.left.id, n.right.id) for n in nodes if isinstance(n, ast.BinOp)
                     and isinstance(n.op, ast.Div) and isinstance(n.left, ast.Name)
                     and isinstance(n.right, ast.Name)}
        for branch in nodes:
            if not isinstance(branch, ast.If) or branch.orelse or len(branch.body) != 1:
                continue
            if not any(isinstance(n, ast.Compare) and isinstance(n.ops[0], (ast.Lt, ast.LtE, ast.Gt, ast.GtE))
                       for n in ast.walk(branch.test)):
                continue
            key = ast.dump(branch.test)
            match branch.body[0]:
                case ast.Expr(value=ast.Call(func=ast.Attribute(attr="writerow"))):
                    if len(writes) == 1 and len(fn.args.args) == 2 and fn.args.args[1].arg in opens:
                        writers[fn.name] = key, branch.lineno
                case ast.AugAssign(target=ast.Name(id=hit), op=ast.Add(), value=ast.Constant(value=1)):
                    if len(fn.args.args) != 1 or fn.args.args[0].arg not in opens:
                        continue
                    for loop in nodes:
                        if not isinstance(loop, ast.For) or branch not in loop.body:
                            continue
                        for stmt in loop.body:
                            match stmt:
                                case ast.AugAssign(target=ast.Name(id=total), op=ast.Add(), value=ast.Constant(value=1)):
                                    if (hit, total) in divisions:
                                        readers[fn.name] = key

    if not writers or not readers:
        return None
    for block in [tree.body, *(n.body for n in tree.body if isinstance(n, ast.If))]:
        written: dict[str, tuple[str, int]] = {}
        for stmt in block:
            for n in ast.walk(stmt):
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                    written.pop(n.id, None)
            if not isinstance(stmt, (ast.Expr, ast.Assign)) or not isinstance(stmt.value, ast.Call):
                continue
            call = stmt.value
            if not isinstance(call.func, ast.Name) or not call.args:
                continue
            name = call.func.id
            if name in writers and len(call.args) == 2 and isinstance(call.args[1], ast.Name):
                written[call.args[1].id] = writers[name]
            if name in readers and isinstance(call.args[0], ast.Name):
                source = written.get(call.args[0].id)
                if source and source[0] == readers[name]:
                    return source[1], (
                        "清洗写表和重新读表统计分子用了相同阈值。"
                        "请写入全部符合纳入标准的记录，仅在计算分子时使用命中阈值。"
                    )
    return None


def _counter(expr: ast.expr) -> tuple[str, str] | None:
    if (isinstance(expr, ast.Subscript) and isinstance(expr.value, ast.Name)
            and isinstance(expr.slice, (ast.Constant, ast.Name, ast.Subscript))):
        return expr.value.id, ast.dump(expr.slice)
    return None


def _cutoff(expr: ast.expr, *, complement: bool = False) -> tuple[str, type, str] | None:
    if not (isinstance(expr, ast.Compare) and len(expr.ops) == 1
            and isinstance(expr.comparators[0], ast.Constant)):
        return None
    match expr.left:
        case ast.Name() | ast.Call(func=ast.Name(id="float" | "int"), args=[ast.Name()], keywords=[]):
            pass
        case _:
            return None
    opposite = {ast.Gt: ast.LtE, ast.GtE: ast.Lt, ast.Lt: ast.GtE, ast.LtE: ast.Gt}
    op = type(expr.ops[0])
    if op not in opposite:
        return None
    return ast.dump(expr.left), opposite[op] if complement else op, ast.dump(expr.comparators[0])


def _streaming_rate(tree: ast.Module) -> tuple[int, str] | None:
    """Match consecutive skip, count, and hit updates followed by division within a group."""
    for block in (n.body for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.FunctionDef, ast.With))):
        for prev, result in zip(block, block[1:]):
            loop = prev.body[-1] if isinstance(prev, ast.With) else prev
            if not isinstance(loop, ast.For) or not isinstance(result, ast.Assign):
                continue
            ratios = {}
            for expr in ast.walk(result.value):
                if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
                    top, bottom = _counter(expr.left), _counter(expr.right)
                    if top and bottom and top[0] != bottom[0] and top[1] == bottom[1]:
                        ratios[top, bottom] = expr.lineno
            if not ratios:
                continue

            skipped = {}
            totals = set()
            for stmt in loop.body:
                match stmt:
                    case ast.If(test=cond, body=[ast.Continue()], orelse=[]):
                        tests = cond.values if isinstance(cond, ast.BoolOp) and isinstance(cond.op, ast.Or) else [cond]
                        skipped = {key: stmt.lineno for t in tests if (key := _cutoff(t, complement=True))}
                        totals.clear()
                        continue
                    case ast.Expr(value=ast.Call(func=ast.Attribute(attr="append"), args=[ast.Name()], keywords=[])):
                        continue
                    case ast.AugAssign(target=dst, op=ast.Add(), value=ast.Constant(value=1)):
                        totals.add(_counter(dst))
                        continue
                    case ast.AugAssign(target=dst, op=ast.Add(), value=ast.Call(
                        func=ast.Name(id="int"), args=[condition], keywords=[]
                    )):
                        hits = {_counter(dst)}
                    case ast.If(test=condition, body=body, orelse=[]):
                        hits = {_counter(item.target) for item in body if isinstance(item, ast.AugAssign)
                                and isinstance(item.op, ast.Add) and isinstance(item.value, ast.Constant)
                                and item.value.value == 1}
                        if len(hits) != len(body):
                            hits.clear()
                    case _:
                        skipped.clear()
                        totals.clear()
                        continue
                line = skipped.get(_cutoff(condition))
                for (top, bottom), division in ratios.items():
                    if line and top in hits and bottom in totals:
                        return line, (
                            f"第 {line} 行的 continue 在累计分母前排除了所有未命中记录，"
                            f"第 {division} 行又按同一阈值计算比例。保留质量筛选，只在分子判断是否命中。"
                        )
    return None


def filtered_rate_denominator(tree: ast.Module) -> tuple[int, str] | None:
    """Detect an explicit success filter reused in the numerator over that same population.

    Track only straight-line assignments. A high rate by itself is never evidence.
    """
    # A population is identified by the current filter assignment and exact group slice.
    filtered: dict[str, tuple[set[str], int]] = {}
    counts: dict[str, tuple[int, str, bool]] = {}

    def predicate(expr: ast.expr) -> tuple[ast.expr, str] | None:
        if (
            isinstance(expr, ast.Compare)
            and len(expr.ops) == 1
            and isinstance(expr.comparators[0], ast.Constant)
            and isinstance(expr.left, ast.Subscript)
            and isinstance(expr.left.slice, ast.Constant)
        ):
            key = ast.dump(expr.left.slice) + ast.dump(expr.ops[0]) + ast.dump(expr.comparators[0])
            return expr.left.value, key
        return None

    def count(expr: ast.expr) -> tuple[int, str, bool] | None:
        if isinstance(expr, ast.Name):
            return counts.get(expr.id)
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "sum"
            and len(expr.args) == 1
            and not expr.keywords
            and isinstance(expr.args[0], ast.GeneratorExp)
        ):
            gen = expr.args[0]
            if len(gen.generators) != 1:
                return None
            loop = gen.generators[0]
            if not isinstance(loop.iter, ast.Name) or loop.iter.id not in filtered:
                return None
            if not loop.ifs:
                condition = gen.elt
            elif len(loop.ifs) == 1 and isinstance(gen.elt, ast.Constant) and gen.elt.value == 1:
                condition = loop.ifs[0]
            else:
                return None
            keys, line = filtered[loop.iter.id]
            # Match a within-group denominator only to the exact same group.
            # A threshold shared with the earlier filter contributes no new hits.
            tests = condition.values if (
                isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.And)
            ) else [condition]
            predicates = [_row_test(loop.target, test) for test in tests]
            if None in predicates:
                return None
            group = sorted(key for key in predicates if key and key not in keys)
            population = ast.dump(loop.iter) + (repr(group) if group else "")
            return line, population, len(group) < len(predicates)
        test = None
        if (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Name)
            and expr.func.id == "len"
            and len(expr.args) == 1
            and not expr.keywords
        ):
            frame = expr.args[0]
        elif (
            isinstance(expr, ast.Subscript)
            and isinstance(expr.value, ast.Attribute)
            and expr.value.attr == "shape"
            and isinstance(expr.slice, ast.Constant)
            and expr.slice.value == 0
        ):
            frame = expr.value.value
        elif (
            isinstance(expr, ast.Call)
            and isinstance(expr.func, ast.Attribute)
            and expr.func.attr == "sum"
            and not expr.args
            and not expr.keywords
        ):
            test = predicate(expr.func.value)
            if not test:
                return None
            frame = test[0]
        else:
            return None

        base = frame.value if isinstance(frame, ast.Subscript) else frame
        if not isinstance(base, ast.Name) or base.id not in filtered:
            return None
        keys, line = filtered[base.id]
        if test:
            return (line, ast.dump(frame), True) if test[1] in keys else None
        if (isinstance(frame, ast.Subscript) and (mask := predicate(frame.slice))
                and ast.dump(mask[0]) == ast.dump(base) and mask[1] in keys):
            return line, ast.dump(base), True
        return line, ast.dump(frame), False

    for stmt in tree.body:
        if isinstance(stmt, ast.For) and (removal := _row_removal(stmt)):
            filtered.clear()
            filtered[removal[0]] = ({removal[1]}, stmt.lineno)
            continue
        if (
            not isinstance(stmt, ast.Assign)
            or len(stmt.targets) != 1
            or not isinstance(stmt.targets[0], ast.Name)
        ):
            if not isinstance(stmt, (ast.Import, ast.ImportFrom)):
                filtered.clear()
                # A saved scalar survives e.g. a results.csv writer between counting
                # and division. Discard counts touched by assignment or deletion.
                for node in ast.walk(stmt):
                    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                        counts.pop(node.id, None)
            continue
        name, value = stmt.targets[0].id, stmt.value
        if isinstance(value, ast.IfExp) and isinstance(value.orelse, ast.Constant):
            value = value.body
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "round"
            and value.args
        ):
            value = value.args[0]
        if isinstance(value, ast.BinOp) and isinstance(value.op, ast.Div):
            top, bottom = count(value.left), count(value.right)
            if (
                top
                and bottom
                and top[2]
                and not bottom[2]
                and top[:2] == bottom[:2]
                and (any(word in name.lower() for word in ("rate", "ratio", "比例", "率"))
                     or name.lower().startswith("p_"))
            ):
                return (
                    top[0],
                    f"第 {stmt.lineno} 行的 {name} 在分子和分母重复使用相同筛选。"
                    f"删除第 {top[0]} 行对整表的命中筛选，保留未命中样本，仅在分子判断是否命中。"
                    "只把分母改写成 len(已过滤的表) 仍会出错。",
                )
        measured = count(value)
        filtered.pop(name, None)
        counts.pop(name, None)
        if measured:
            counts[name] = measured
        if (
            isinstance(value, ast.Subscript)
            and isinstance(value.value, ast.Name)
            and value.value.id == name
        ):
            test = predicate(value.slice)
            if test and isinstance(test[0], ast.Name) and test[0].id == name:
                filtered[name] = ({test[1]}, stmt.lineno)
        elif isinstance(value, ast.ListComp) and len(value.generators) == 1:
            loop = value.generators[0]
            if (
                isinstance(loop.target, ast.Name)
                and isinstance(value.elt, ast.Name)
                and loop.target.id == value.elt.id
            ):
                tests = [
                    item
                    for expr in loop.ifs
                    for item in (
                        expr.values
                        if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.And)
                        else [expr]
                    )
                ]
                keys = {key for expr in tests if (key := _row_test(loop.target, expr))}
                if keys:
                    filtered[name] = (keys, stmt.lineno)
    return _filtered_csv_rate(tree) or _streaming_rate(tree)
