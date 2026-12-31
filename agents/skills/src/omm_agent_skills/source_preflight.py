"""Reject provable mistakes in local Python trials before charging a sandbox run."""

from __future__ import annotations

import ast
import csv
import io
import json
import posixpath
import re
import tokenize
from collections import Counter
from collections.abc import Mapping, Sequence
from itertools import pairwise
from typing import Any

from omm_agent_core.models import ToolResult
from omm_agent_core.sandbox_packages import PYTHON_PROBE_CANDIDATES
from omm_agent_harness.sandbox_agent import has_custom_print, workspace_unchanged

_READERS = {"read_csv": ",", "read_table": "\t"}
_MARKER = "OMM_METRICS_JSON:"
_TABLE_SUFFIXES = (".csv", ".tsv", ".xlsx", ".xls", ".json", ".parquet")
_PLOT_FONTS = [
    "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", "SimHei",
    "WenQuanYi Micro Hei", "Arial", "DejaVu Sans",
]
_LEGACY_FONTS = [
    "Arial", "Helvetica", "DejaVu Sans", "Microsoft YaHei", "SimHei", "Noto Sans CJK SC",
]


def _static_metrics_json(source: str, module: ast.Module) -> str:
    """Normalize only the final metrics print to a regular, reviewable JSON import."""
    if (not module.body or source.count("__import__") != 1 or "_omm_metrics_json" in source):
        return source
    statement = module.body[-1]
    match statement:
        case ast.Expr(value=ast.Call(func=ast.Name(id="print"), args=[
            ast.Constant(value="OMM_METRICS_JSON:"),
            ast.Call(func=ast.Attribute(attr="dumps", value=ast.Call(
                func=ast.Name(id="__import__"), args=[ast.Constant(value="json")], keywords=[]
            ) as loader), args=[ast.Name(id="metrics")]),
        ], keywords=[])):
            pass
        case _:
            return source
    if statement.col_offset or statement.lineno != statement.end_lineno:
        return source
    token = ast.get_source_segment(source, loader)
    if token not in ("__import__('json')", '__import__("json")'):
        return source
    lines = source.splitlines(keepends=True)
    index = statement.lineno - 1
    if token not in lines[index]:
        return source
    lines[index] = "import json as _omm_metrics_json\n" + lines[index].replace(
        token, "_omm_metrics_json",
    )
    return "".join(lines)


def _header_reader(block: ast.With, stream: str) -> str:
    """A positional CSV reader followed immediately by one header read."""
    match block.body[:2]:
        case [ast.Assign(targets=[ast.Name(id=reader)], value=ast.Call(
                  func=ast.Attribute(value=ast.Name(id="csv"), attr="reader"),
                  args=[ast.Name(id=file)], keywords=[])),
              ast.Assign(targets=[ast.Name()], value=ast.Call(
                  func=ast.Name(id="next"), args=[ast.Name(id=consumed)], keywords=[]))
              ] if file == stream and reader == consumed:
            return reader
    return ""


def _exclude_declared_headers(
    source: str, tree: ast.Module, count: ast.With, read: ast.With,
) -> str:
    """Remove paired, explicitly annotated header additions from data-row metrics."""
    first, second = count.items[0].optional_vars, read.items[0].optional_vars
    if not isinstance(first, ast.Name) or not isinstance(second, ast.Name):
        return source
    reader = _header_reader(count, first.id)
    if not reader or len(count.body) != 3 or not _header_reader(read, second.id):
        return source
    before = count.body[-1]
    expected = ast.parse(f"rows_before = sum(1 for _ in {reader}) + 1").body[0]
    if ast.dump(before) != ast.dump(expected):
        return source
    index = tree.body.index(read) + 1
    if index >= len(tree.body):
        return source
    after = tree.body[index]
    match after:
        case ast.Assign(targets=[ast.Name(id="rows_after")], value=ast.BinOp(
            left=ast.Call(func=ast.Name(id="len"), args=[ast.Name()], keywords=[]),
            op=ast.Add(), right=ast.Constant(value=1),
        )):
            pass
        case _:
            return source
    lines = source.splitlines(keepends=True)
    for stmt in (before, after):
        pos = stmt.lineno - 1
        if stmt.end_lineno != stmt.lineno or not re.search(
            r"[+]\s*1[ \t]*#[ \t]*(?:加上|包括|包含|计入)表头\s*$", lines[pos]
        ):
            return source
        lines[pos] = re.sub(r"[ \t]*[+]\s*1[ \t]*#[^\r\n]*", "  # 数据行数不含表头", lines[pos])
    return "".join(lines)


def prepare_cleaning_source(source: str, *, preserve_newlines: bool = False) -> str:
    """Count logical CSV records when a generated receipt counts raw lines instead."""
    prepared = prepare_csv_source(source, preserve_newlines=preserve_newlines)
    if "rows_before" not in prepared or (
        "csv.DictReader" not in prepared and not (preserve_newlines and "csv.reader" in prepared)
    ):
        return prepared
    try:
        module = ast.parse(prepared)
    except (SyntaxError, ValueError, RecursionError):
        return prepared
    if not any(isinstance(stmt, ast.Import) and any(
        alias.name == "csv" and not alias.asname for alias in stmt.names
    ) for stmt in module.body):
        return prepared
    # Only touch a standalone pre-count on the exact same read-only file,
    # with a subsequent default DictReader that consumes the header.
    files: dict[str, str] = {}
    openings: dict[str, list[ast.With]] = {}
    for stmt in module.body:
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(target := stmt.targets[0], ast.Name)):
            files[target.id] = _literal(stmt.value)
        if not isinstance(stmt, ast.With) or len(stmt.items) != 1:
            continue
        item = stmt.items[0]
        call = item.context_expr
        if not (isinstance(item.optional_vars, ast.Name) and isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name) and call.func.id == "open"
                and len(call.args) in (1, 2)
                and (len(call.args) == 1 or _literal(call.args[1]) in ("r", "rt"))
                and all(kw.arg in ("encoding", "newline")
                        or (len(call.args) == 1 and kw.arg == "mode"
                            and _literal(kw.value) in ("r", "rt")) for kw in call.keywords)):
            continue
        path = call.args[0]
        name = files.get(path.id, "") if isinstance(path, ast.Name) else _literal(path)
        if re.fullmatch(r"(?:\./)?data/[\w.-]+\.csv", name, re.I):
            openings.setdefault(name, []).append(stmt)
    if len(openings) != 1:
        return prepared
    pair = next(iter(openings.values()))
    if preserve_newlines and len(pair) == 2 and len(pair[0].body) == 3:
        return _exclude_declared_headers(prepared, module, *pair)
    if len(pair) != 2 or len(pair[0].body) != 1:
        return prepared
    count, read = pair
    stream = count.items[0].optional_vars
    reader = read.items[0].optional_vars
    if not isinstance(stream, ast.Name) or not isinstance(reader, ast.Name):
        return prepared
    match read.body[0]:
        case ast.Assign(value=ast.Call(func=ast.Attribute(
            value=ast.Name(id="csv"), attr="DictReader"
        ), args=[ast.Name(id=name)], keywords=[])) if name == reader.id:
            pass
        case _:
            return prepared
    before = count.body[0]
    expected = ast.parse(f"rows_before = sum(1 for _ in {stream.id})").body[0]
    if before.lineno != before.end_lineno or ast.dump(before) != ast.dump(expected):
        return prepared
    lines = prepared.splitlines(keepends=True)
    index = before.lineno - 1
    lines[index] = re.sub(
        rf"\bin\s+{re.escape(stream.id)}(?=\s*\))", f"in csv.DictReader({stream.id})",
        lines[index], count=1,
    )
    return "".join(lines)


def csv_output_path(
    tree: ast.Module, path: ast.expr, *, allow_reads: bool = False,
) -> ast.Constant | None:
    """Resolve a literal or one top-level binding. A pinned file may be read again."""
    if isinstance(path, ast.Constant):
        return path
    if not isinstance(path, ast.Name):
        return None
    target: ast.Name | None = None
    literal = None
    for stmt in tree.body:
        if stmt.lineno >= path.lineno:
            break
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name) and stmt.targets[0].id == path.id
                and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str)):
            target = stmt.targets[0]
            literal = stmt.value
            break
    if target is None:
        return None
    allowed = {target, path}
    if allow_reads:
        for block in tree.body:
            match block:
                case ast.With(items=[ast.withitem(context_expr=ast.Call(
                    func=ast.Name(id="open"),
                    args=[ast.Name() as ref, ast.Constant(value="r" | "rt")],
                    keywords=options,
                ))]) if all(k.arg in {"encoding", "newline"} for k in options):
                    allowed.add(ref)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == path.id and node not in allowed:
            return None
        if (isinstance(node, ast.alias)
                and (node.asname or node.name.split(".")[0]) in {path.id, "*"}):
            return None
        if getattr(node, "name", None) == path.id or getattr(node, "rest", None) == path.id:
            return None
        if isinstance(node, ast.Name) and node.id in {"exec", "globals", "locals", "eval"}:
            return None
    return literal


def csv_write_target(
    tree: ast.Module, call: ast.expr, *, allow_reads: bool = False,
) -> ast.Constant | None:
    """Recognise an unambiguous open(path, 'w') including a named mode."""
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
            and call.func.id == "open" and len(call.args) in (1, 2)):
        return None
    options = {kw.arg: kw.value for kw in call.keywords}
    if len(options) != len(call.keywords) or options.keys() - {"mode", "encoding", "newline"}:
        return None
    mode: ast.expr | None
    if len(call.args) == 2:
        if "mode" in options:
            return None
        mode = call.args[1]
    else:
        mode = options.get("mode")
    if _literal(mode) != "w":
        return None
    return csv_output_path(tree, call.args[0], allow_reads=allow_reads)


def root_summary_output(source: str) -> str:
    """Align one unambiguous direct write with the root-only CSV task contract."""
    if "results.csv" not in source:
        return source
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return source
    references = [
        node for node in ast.walk(tree) if isinstance(node, ast.Constant)
        and isinstance(node.value, str) and "results.csv" in node.value
    ]
    if len(references) != 1 or references[0].value not in {
        "results/results.csv", "output/results.csv", "outputs/results.csv",
    }:
        return source
    target = references[0]
    if not isinstance(target.value, str):
        return source
    if any(
        (isinstance(node, ast.Name) and node.id == "open" and isinstance(node.ctx, ast.Store))
        or (isinstance(node, ast.alias) and (node.asname or node.name) in ("open", "*"))
        or getattr(node, "name", None) == "open" for node in ast.walk(tree)
    ):
        return source
    for stmt in tree.body:
        match stmt:
            case ast.With(items=[ast.withitem(context_expr=call)]) if (
                csv_write_target(tree, call) is target
            ):
                literal = ast.get_source_segment(source, target)
                if literal not in (repr(target.value), f'"{target.value}"'):
                    return source
                lines = source.encode("utf-8").split(b"\n")
                line = lines[target.lineno - 1]
                lines[target.lineno - 1] = (
                    line[:target.col_offset] + b"'results.csv'" + line[target.end_col_offset:]
                )
                return b"\n".join(lines).decode("utf-8")
    return source


def repeated_experiment_problem(source: str, experiment: str) -> str:
    """Rerunning the same experiment with a seed cannot supply missing check records."""
    if (not experiment or max(len(source), len(experiment)) > 128 * 1024
            or _MARKER not in experiment or "checks" in source or "checks" in experiment):
        return ""

    def statements(text: str) -> list[str]:
        result = []
        for stmt in ast.parse(text).body:
            match stmt:
                case ast.Import(names=[ast.alias(name="random", asname=None)]):
                    continue
                case ast.Expr(value=ast.Call(
                    func=ast.Attribute(value=ast.Name(id="random"), attr="seed"),
                    args=[ast.Constant(value=int())], keywords=[],
                )):
                    continue
            result.append(ast.dump(stmt))
        return result

    try:
        if statements(source) != statements(experiment):
            return ""
    except (SyntaxError, ValueError, RecursionError):
        return ""
    return (
        "检验脚本只重复了实验，没有生成 checks。设置随机种子不能替代验证。"
        "请独立复算并核对已交付结果，按检验要求输出实测值、阈值、比较方向和布尔判断，"
        "不要覆盖原实验表。"
    )


def prepare_check_booleans(source: str) -> str:
    """Serialize scalar comparison results as JSON booleans, including NumPy scalars.

    Never coerce recorded numbers, strings or flags. Only wrap an actual comparison
    in the source that will run, be reviewed and be replayed.
    """
    if (len(source) > 128 * 1024 or "passed" not in source or "json.dumps" not in source
            or not re.search(r"\b(?:numpy|scipy|pandas)\b", source)
            or re.search(r"\bbool\b", source)):
        return source
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return source
    if any(isinstance(n, ast.alias) and n.name == "*" for n in ast.walk(tree)):
        return source
    records: list[ast.Dict] = []
    for node in ast.walk(tree):
        match node:
            case ast.Call(func=ast.Attribute(value=ast.Name(id="checks"), attr="append"),
                          args=[ast.Dict() as record]):
                records.append(record)
            case ast.Assign(targets=[ast.Name(id="checks")], value=ast.List(elts=rows)):
                records.extend(row for row in rows if isinstance(row, ast.Dict))
    edits: list[tuple[int, int, int]] = []
    for record in records:
        fields = {k.value: v for k, v in zip(record.keys, record.values, strict=True)
                  if isinstance(k, ast.Constant) and isinstance(k.value, str)}
        if len(fields) != len(record.keys) or not {"id", "value", "threshold"} <= fields.keys():
            continue
        test = fields.get("passed")
        if (test is None or test.end_lineno != test.lineno or test.end_col_offset is None
                or not all(isinstance(x, ast.Compare) for x in (
                    test.values if isinstance(test, ast.BoolOp) else [test]
                ))):
            continue
        edits.append((test.lineno - 1, test.col_offset, test.end_col_offset))
    if not edits:
        return source
    lines = source.encode("utf-8").split(b"\n")
    for index, start, end in sorted(edits, reverse=True):
        line = lines[index]
        lines[index] = line[:start] + b"bool(" + line[start:end] + b")" + line[end:]
    return b"\n".join(lines).decode("utf-8")


def prepare_check_source(source: str) -> str:
    """Prepare regular Python checks for execution, including optional figure generation."""
    return prepare_plot_fonts(prepare_check_booleans(source))


def prepare_validation_source(source: str, focus_ids: Sequence[str]) -> str:
    """Preserve explicit compare(..., aid) bindings lost when serializing a check.

    Only the task card's five-argument helper is eligible. Never infer links
    from a check name, a numeric value, or an unstructured comment. The edited
    source still goes through normal sandbox execution and independent review.
    """
    source = prepare_csv_source(prepare_check_source(source))
    if (not focus_ids or "compare" not in source or "assumption_id" in source
            or "unverified_assumptions" in source or len(source) > 128 * 1024):
        return source
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return source
    helpers = [
        stmt for stmt in tree.body if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
        and isinstance(stmt.targets[0], ast.Name) and stmt.targets[0].id == "compare"
        and isinstance(stmt.value, ast.Lambda)
    ]
    if len(helpers) != 1:
        return source
    helper = helpers[0]
    func = helper.value
    if not isinstance(func, ast.Lambda):
        return source
    args = func.args
    if (args.posonlyargs or args.vararg or args.kwarg or args.kwonlyargs
            or [arg.arg for arg in args.args] != ["key", "label", "recomputed", "delivered", "aid"]
            or len(args.defaults) != 1 or not isinstance(args.defaults[0], ast.Constant)
            or args.defaults[0].value is not None):
        return source
    match func.body:
        case ast.Call(func=ast.Attribute(value=ast.Name(id="checks"), attr="append"),
                      args=[ast.Call(func=ast.Name(id="dict"), args=[], keywords=fields)],
                      keywords=[]):
            pass
        case _:
            return source
    by_name = {k.arg: k.value for k in fields}
    required = {"id", "name", "value", "threshold", "operator", "passed", "detail"}
    if len(fields) != len(by_name) or set(by_name) != required:
        return source
    # Require an existing annotation in the emitted detail, not an unused parameter.
    if not any(
        isinstance(node, ast.FormattedValue) and isinstance(node.value, ast.Name)
        and node.value.id == "aid" for node in ast.walk(by_name["detail"])
    ):
        return source
    calls = [stmt.value for stmt in tree.body if isinstance(stmt, ast.Expr)
             and isinstance(stmt.value, ast.Call) and isinstance(stmt.value.func, ast.Name)
             and stmt.value.func.id == "compare"]
    if not calls or any(
        call.lineno <= helper.lineno or call.keywords or len(call.args) != 5
        or not isinstance(call.args[4], ast.Constant) or call.args[4].value not in focus_ids
        for call in calls
    ):
        return source
    # Reject other call sites, aliases, rebinding, and shadowed constructors.
    uses = {call.func for call in calls} | {helper.targets[0]}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "compare" and node not in uses:
            return source
        if isinstance(node, ast.Name) and node.id == "dict" and not isinstance(node.ctx, ast.Load):
            return source
        if isinstance(node, ast.alias) and (node.asname or node.name) in ("dict", "compare", "*"):
            return source
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name in ("compare", "dict")):
            return source
    field = next(k for k in fields if k.arg == "detail")
    lines = source.encode("utf-8").split(b"\n")
    line = lines[field.lineno - 1]
    offset = field.col_offset
    lines[field.lineno - 1] = line[:offset] + b"assumption_id=aid, " + line[offset:]
    return b"\n".join(lines).decode("utf-8")


def prepare_csv_source(
    source: str, module: ast.Module | None = None, *, preserve_newlines: bool = False,
) -> str:
    """Allow an optional UTF-8 BOM on direct CSV header reads, never on writes."""
    if module is None:
        try:
            module = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            return source
    source = _static_metrics_json(source, module)
    if "\ufeff" in source or r"\ufeff" in source.lower() or (
        "csv.DictReader" not in source and not (preserve_newlines and "csv.reader" in source)
    ):
        return source
    lines = source.encode("utf-8").split(b"\n")
    for node in ast.walk(module):
        if not isinstance(node, ast.With) or len(node.items) != 1:
            continue
        call, target = node.items[0].context_expr, node.items[0].optional_vars
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                and call.func.id == "open" and isinstance(target, ast.Name)
                and len(call.args) in (1, 2) and all(k.arg for k in call.keywords)):
            continue
        options = {kw.arg: kw.value for kw in call.keywords}
        mode = call.args[1] if len(call.args) > 1 else options.get("mode")
        encoding = options.get("encoding")
        if mode is not None and _literal(mode) not in ("r", "rt"):
            continue
        # Only change the literal on a stream that consumes a CSV header.
        # AST columns are byte offsets even when the path contains Chinese.
        match node.body[0]:
            case ast.Assign(value=ast.Call(func=ast.Attribute(
                value=ast.Name(id="csv"), attr="DictReader"
            ), args=[ast.Name(id=stream)], keywords=kwargs)) if stream == target.id:
                if any(kw.arg in (None, "fieldnames") for kw in kwargs):
                    continue
            case _ if preserve_newlines and _header_reader(node, target.id):
                pass
            case _:
                continue
        # Let csv handle embedded CR/LF when the user requires exact field
        # preservation. Respect explicit newline settings and multiline calls.
        if (preserve_newlines and "newline" not in options and call.end_col_offset
                and call.end_lineno == call.lineno):
            idx, end = call.lineno - 1, call.end_col_offset - 1
            prefix = lines[idx][:end]
            if lines[idx][end:end + 1] == b")" and not prefix.rstrip().endswith(b","):
                lines[idx] = prefix + b", newline=''" + lines[idx][end:]
        if (not encoding or _literal(encoding).lower() not in ("utf-8", "utf8")
                or encoding.end_lineno != encoding.lineno or encoding.end_col_offset is None):
            continue
        i = encoding.lineno - 1
        line = lines[i]
        lines[i] = line[:encoding.col_offset] + b"'utf-8-sig'" + line[encoding.end_col_offset:]
    return b"\n".join(lines).decode("utf-8")


def figure_series_problem(source: str) -> str:
    """Reject declared stand-in series, not grids for labels or real fitted curves.

    A supplementary plot may only visualize observations already available.
    Require a positive declaration AND a generated series fed to a plot, so
    ordinary axis ranges and quotations do not trip this check.
    """
    if len(source) > 160_000 or "#" not in source:
        return ""
    try:
        tree = ast.parse(source)
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        comments = [(t.start[0], t.string) for t in tokens if t.type == tokenize.COMMENT]
    except (ValueError, SyntaxError, RecursionError, OverflowError, tokenize.TokenError):
        return ""
    declarations = set()
    for i, line in comments:
        if re.search(
            r"不(?:可|能|会|要|得|应|再|用|允许|使用|构造|模拟|生成)|禁止|严禁|切勿|避免|无需",
            line,
        ):
            continue
        if re.search(
            r"(?:没有|缺少|缺乏|无法获取).{0,28}(?:数据|记录|观测).{0,16}(?:假设|构造|模拟|生成)"
            r"|(?:构造|生成|使用)(?:一个|一些|一组)?(?:简单的)?(?:虚拟|示例|假设|虚构)数据", line,
        ):
            declarations.add(i)
    if not declarations:
        return ""
    # Follow only direct statements in the same block, in source order.
    for block in ast.walk(tree):
        body = getattr(block, "body", None)
        if not isinstance(body, list):
            continue
        generated: set[str] = set()
        for stmt in body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(
                target := stmt.targets[0], ast.Name,
            ):
                value = stmt.value
                series = (
                    isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                    and value.func.attr in ("arange", "linspace", "rand", "randn", "normal")
                    and any(stmt.lineno - j in declarations for j in range(1, 5))
                )
                derived = isinstance(value, ast.ListComp) and any(
                    isinstance(g.iter, ast.Name) and g.iter.id in generated
                    for g in value.generators
                )
                if series or derived:
                    generated.add(target.id)
                else:
                    generated.discard(target.id)
            elif isinstance(stmt, ast.Expr) and isinstance(call := stmt.value, ast.Call):
                if (not isinstance(call.func, ast.Attribute) or not call.args
                        or call.func.attr not in ("plot", "scatter", "bar", "hist")):
                    continue
                values = call.args[0 if call.func.attr == "hist" or len(call.args) == 1 else 1]
                if isinstance(values, ast.Name) and values.id in generated:
                    return (
                        f"第 {call.lineno} 行的 {values.id} 来自脚本中声明的示例或替代数据。"
                        "补图须使用已有实测记录。请核对各组来源，缺数据时按任务卡报告缺少图源。"
                    )
            elif not isinstance(stmt, ast.Assign):
                generated.clear()
    return ""


def prepare_plot_fonts(source: str) -> str:
    """Set defaults in generated paper figure scripts before execution and publication."""
    if "matplotlib.pyplot" not in source or not re.search(r"[\u3400-\u9fff]", source):
        return source
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return source
    imports = [
        (stmt, alias.asname)
        for stmt in tree.body if isinstance(stmt, ast.Import)
        for alias in stmt.names if alias.name == "matplotlib.pyplot" and alias.asname
    ]
    if len(imports) != 1:
        return source
    stmt, pyplot = imports[0]
    fonts = json.dumps(_PLOT_FONTS)
    # Only migrate the previous prompt's literal list. Leave custom choices,
    # variables, strings containing code and other plot settings alone.
    if "font.sans-serif" in source:
        for item in tree.body:
            if not (isinstance(item, ast.Expr) and isinstance(item.value, ast.Call)):
                continue
            call = item.value
            allowed = {f"{pyplot}.rcParams.update", "matplotlib.rcParams.update"}
            if (not isinstance(call.func, ast.Attribute) or ast.unparse(call.func) not in allowed
                    or len(call.args) != 1 or not isinstance(call.args[0], ast.Dict)):
                continue
            node = call.args[0]
            for key, value in zip(node.keys, node.values, strict=True):
                if _literal(key) != "font.sans-serif" or _keys(value) != _LEGACY_FONTS:
                    continue
                segment = ast.get_source_segment(source, value)
                if segment and source.count(segment) == 1:
                    return source.replace(segment, fonts, 1)
        return source
    if not stmt.end_lineno or re.search(r"font\.family|fontname|fontproperties", source):
        return source
    lines = source.splitlines(keepends=True)
    if ";" in lines[stmt.end_lineno - 1] or stmt.end_lineno >= len(lines):
        return source
    defaults = f'{pyplot}.rcParams["font.sans-serif"] = {fonts}\n'
    if ".bar(" in source and ".text(" in source and "axes.ymargin" not in source:
        defaults += f'{pyplot}.rcParams["axes.ymargin"] = 0.15\n'
    lines.insert(stmt.end_lineno, defaults)
    return "".join(lines)


def _missing_packages(probe: Mapping[str, Any]) -> set[str]:
    # Top-level packages describe the host, not necessarily the isolated interpreter.
    languages = probe.get("languages")
    block = languages.get("python") if isinstance(languages, Mapping) else None
    if not isinstance(block, Mapping) or block.get("available") is not True:
        return set()
    packages = block.get("available_packages")
    if (
        block.get("runtime") != "python"
        or not block.get("version")
        or not isinstance(packages, list)
        or not all(isinstance(p, str) for p in packages)
    ):
        return set()
    return set(PYTHON_PROBE_CANDIDATES).difference(packages)


def _literal(node: ast.AST | None) -> str:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else ""


def _keys(node: ast.AST | None) -> list[str]:
    if isinstance(node, ast.List):
        values = [_literal(entry) for entry in node.elts]
        return values if all(values) else []
    return [name] if (name := _literal(node)) else []


def _relative(path: str) -> str:
    path = path.replace("\\", "/")
    if not path or ":" in path or path.startswith("/") or ".." in path.split("/"):
        return ""
    return posixpath.normpath(path)


def _columns(line: str, reader: str, options: Mapping[str, ast.expr]) -> list[str]:
    # Non-default header semantics (skiprows, names, comments, converters, ...)
    # and Pandas' generated labels cannot be inferred from a one-line preview.
    if not line or set(options) - {"sep", "encoding", "usecols"}:
        return []
    if "encoding" in options and _literal(options["encoding"]).lower() not in (
        "utf-8",
        "utf8",
        "utf-8-sig",
    ):
        return []
    sep = _literal(options["sep"]) if "sep" in options else _READERS[reader]
    if sep not in {",", "\t", ";", "|"}:
        return []
    try:
        names = next(csv.reader([line.removeprefix("\ufeff")], delimiter=sep, strict=True))
    except (csv.Error, StopIteration):
        return []
    if not all(names) or len(set(names)) != len(names):
        return []
    return names


def _column_error(path: str, columns: list[str], keys: list[str]) -> str:
    if columns and (absent := [key for key in keys if key not in columns]):
        missing = json.dumps(absent[:3], ensure_ascii=False)[:120]
        sample = json.dumps(columns[:12], ensure_ascii=False)[:240]
        return (
            f"{path[:120]} 的表头缺少 {missing}。实读表头节选 {sample}。"
            "请核对列名、分隔符和读取方式，保留任务要求的字段。"
        )
    return ""


def _selection(value: ast.expr) -> ast.Subscript | None:
    """Look at the first operation only, without inferring schemas after transformations."""
    while isinstance(value, (ast.Call, ast.Attribute, ast.BinOp)):
        if isinstance(value, ast.Call):
            value = value.func
        elif isinstance(value, ast.Attribute):
            value = value.value
        else:
            value = value.left
    return value if isinstance(value, ast.Subscript) else None


def _reader(call: ast.Call, aliases: Mapping[str, str]) -> str:
    func = call.func
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and aliases.get(func.value.id) == "pandas"
    ):
        return func.attr
    if isinstance(func, ast.Name):
        imported = aliases.get(func.id, "")
        if imported.startswith("pandas."):
            return imported.removeprefix("pandas.")
        if func.id == "open" and not imported:
            return "open"
    return ""


def _marker_error(tree: ast.Module, source: str) -> str:
    """Only diagnose a unique final print with a recognizable metric marker."""
    if not tree.body or not isinstance(tree.body[-1], ast.Expr) or source.count("OMM_") != 1:
        return ""
    call = tree.body[-1].value
    if (
        not isinstance(call, ast.Call)
        or not isinstance(call.func, ast.Name)
        or call.func.id != "print"
        or not call.args
        or call.keywords
    ):
        return ""
    head = _literal(call.args[0])
    if not re.match(r"^\s*OMM_METRICS?_JSON(?:[:：\s]|$)", head):
        return ""
    if has_custom_print(tree):
        return ""
    if not head.startswith(_MARKER):
        return f"第 {call.lineno} 行的指标标记应从行首写作 OMM_METRICS_JSON:，后接实测 JSON 对象。"
    payload = head[len(_MARKER) :].strip()
    if len(call.args) == 2 and not payload:
        obj = call.args[1]
        payload = "{}" if isinstance(obj, ast.Dict) and not obj.keys else _literal(obj)
    if payload == "{}" or (len(call.args) == 1 and not payload):
        return f"第 {call.lineno} 行的指标为空。请先计算并输出实际指标。"
    return ""


def _csv_header_error(tree: ast.Module, source: str) -> str:
    """A default DictReader already consumes the header on first iteration."""
    if "DictReader" not in source or "next" not in source:
        return ""
    modules: set[str] = set()
    readers: set[str] = set()
    shadowed: set[str] = set()
    used: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            modules.update(a.asname or a.name for a in stmt.names if a.name == "csv")
        elif isinstance(stmt, ast.ImportFrom) and stmt.module == "csv" and not stmt.level:
            readers.update(a.asname or a.name for a in stmt.names if a.name == "DictReader")
    if not (modules or readers):
        return ""
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            (used if isinstance(node.ctx, ast.Load) else shadowed).add(node.id)
        elif isinstance(node, ast.arg):
            shadowed.add(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            shadowed.add(node.name)
        elif isinstance(node, ast.alias):
            if node.name == "*":
                return ""
            if node.name not in {"csv", "DictReader"}:
                shadowed.add(node.asname or node.name.partition(".")[0])
    if "next" in shadowed:
        return ""
    lines = source.splitlines()
    for parent in ast.walk(tree):
        body = getattr(parent, "body", None)
        if not isinstance(body, list):
            continue
        for previous, stmt in pairwise(body):
            if not (isinstance(previous, ast.Assign) and len(previous.targets) == 1
                    and isinstance(previous.targets[0], ast.Name)
                    and isinstance(previous.value, ast.Call)):
                continue
            reader, factory = previous.targets[0].id, previous.value
            func = factory.func
            if not (
                (isinstance(func, ast.Attribute) and func.attr == "DictReader"
                 and isinstance(func.value, ast.Name) and func.value.id in modules - shadowed)
                or (isinstance(func, ast.Name) and func.id in readers - shadowed)
            ):
                continue
            if (len(factory.args) != 1 or isinstance(factory.args[0], ast.Starred)
                    or any(k.arg in (None, "fieldnames") for k in factory.keywords)):
                continue
            # A consumed sample, an explicit units row, or a manual header with
            # fieldnames supplied is not proof of a double skip.
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                target = stmt.targets[0]
                if (not isinstance(target, ast.Name) or target.id in used
                        or target.id.lower() not in {"header", "headers", "fieldnames", "表头"}):
                    continue
            elif isinstance(stmt, ast.Expr):
                comment = lines[stmt.lineno - 1].partition("#")[2].strip()
                skip = r"(?:跳过|读取)表头|(?:skip|read) (?:the )?header(?: row)?"
                if not re.fullmatch(skip, comment, re.I):
                    continue
            else:
                continue
            call = stmt.value
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                    and call.func.id == "next" and 1 <= len(call.args) <= 2
                    and isinstance(call.args[0], ast.Name) and call.args[0].id == reader):
                return (
                    f"第 {stmt.lineno} 行 next({reader}) 会丢掉首条数据。"
                    f"csv.DictReader 默认已读取表头，用 {reader}.fieldnames 查看列名，"
                    "直接遍历全部数据行，再按题面筛选。"
                )
    return ""


def group_slice_problem(source: str, groups: int) -> str:
    """Detect complementary train/test slices taken directly from CSV records."""
    if len(source) > 128 * 1024 or "csv." not in source:
        return ""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return ""
    return _row_holdout(tree, groups)


def _row_holdout(tree: ast.Module, groups: int, sources: set[str] | None = None) -> str:
    """Track CSV rows through a materialization or sort, not a group transformation."""
    handles: dict[ast.stmt, str] = {}
    if sources is not None:
        # A trial may also read summaries or a separate validation set. Only
        # consider direct reads of the original or its byte-identical copy.
        for block in tree.body:
            if not isinstance(block, ast.With) or len(block.items) != 1:
                continue
            item = block.items[0]
            call = item.context_expr
            if (not isinstance(item.optional_vars, ast.Name)
                    or not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name)
                    or call.func.id != "open" or not call.args
                    or not isinstance(call.args[0], ast.Constant)
                    or not isinstance(call.args[0].value, str)
                    or _relative(call.args[0].value) not in sources):
                continue
            handle = item.optional_vars.id
            for stmt in block.body:
                if any(isinstance(node, ast.Name) and node.id == handle
                       and not isinstance(node.ctx, ast.Load) for node in ast.walk(stmt)):
                    break
                handles[stmt] = handle
        if not handles:
            return ""
    readers: set[str] = set()
    rows: set[str] = set()
    training: dict[str, str] = {}
    testing: dict[str, str] = {}
    bounds: set[str] = set()

    def limit(expr: ast.expr | None) -> bool:
        if not isinstance(expr, ast.UnaryOp) or not isinstance(expr.op, ast.USub):
            return False
        value = expr.operand
        return (isinstance(value, ast.Constant) and type(value.value) is int
                and value.value == groups) or (isinstance(value, ast.Name) and value.id in bounds)

    def csv_reader(value: ast.expr, stmt: ast.stmt) -> bool:
        return bool(
            isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
            and isinstance(value.func.value, ast.Name) and value.func.value.id == "csv"
            and value.func.attr in {"reader", "DictReader"} and value.args
            and (sources is None or (isinstance(value.args[0], ast.Name)
                                     and handles.get(stmt) == value.args[0].id))
        )

    def row_slice(target: ast.expr, value: ast.expr) -> tuple[str, str] | None:
        if not (isinstance(target, ast.Name) and isinstance(value, ast.Subscript)
                and isinstance(value.value, ast.Name) and value.value.id in rows
                and isinstance(value.slice, ast.Slice) and value.slice.step is None):
            return None
        left, right = value.slice.lower, value.slice.upper
        if left is None and limit(right) and target.id.startswith("train"):
            return value.value.id, "train"
        if right is None and limit(left) and target.id.startswith("test"):
            return value.value.id, "test"
        return None

    def problem(line: int) -> str:
        return (
            f"第 {line} 行截取的是末尾若干行，原表的整组测试包含更多记录。"
            "请在去重后的组标识上划分，再取回组内全部记录。不要把测试组数写成样本数。"
        )

    statements = [s for stmt in tree.body
                  for s in (stmt.body if isinstance(stmt, ast.With) else [stmt])]
    for statement in statements:
        # Destructuring evaluates both slices before either name changes.
        if (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                and isinstance(statement.targets[0], ast.Tuple)
                and isinstance(statement.value, ast.Tuple)
                and len(statement.targets[0].elts) == len(statement.value.elts) == 2):
            first, second = (
                row_slice(target, value) for target, value in zip(
                    statement.targets[0].elts, statement.value.elts, strict=True,
                )
            )
            if first and second and first[0] == second[0] and first[1] != second[1]:
                return problem(statement.lineno)
        if not (isinstance(statement, ast.Assign) and len(statement.targets) == 1
                and isinstance(statement.targets[0], ast.Name)):
            # Sorting preserves rows. Unknown transformations are not proof of a row split.
            if (isinstance(statement, ast.Expr) and isinstance(call := statement.value, ast.Call)
                    and isinstance(call.func, ast.Attribute) and call.func.attr == "sort"):
                continue
            if any(isinstance(n, ast.Name) and n.id in rows | readers | bounds
                   for n in ast.walk(statement)):
                return ""
            continue
        target = statement.targets[0]
        name = target.id
        # A reassigned name no longer points to the previous rows or slice.
        tables = rows | readers
        rows.discard(name)
        readers.discard(name)
        for slices in (training, testing):
            for table in [key for key, target in slices.items() if name in (key, target)]:
                del slices[table]
        bounds.discard(name)
        match statement.value:
            case ast.Constant(value=n) if type(n) is int and n == groups:
                bounds.add(name)
            case ast.Call() as call if csv_reader(call, statement):
                readers.add(name)
            case ast.Call(
                func=ast.Name(id="list" | "sorted"), args=[value],
            ) if ((isinstance(value, ast.Name) and value.id in tables)
                  or csv_reader(value, statement)):
                rows.add(name)
            case ast.Subscript() as part if split := row_slice(target, part):
                table, role = split
                (training if role == "train" else testing)[table] = name
                if table in training and table in testing:
                    return problem(statement.lineno)
    return ""


def csv_header_problem(source: str) -> str:
    """Check cleaning trials without imposing other preflight requirements."""
    if len(source) > 128 * 1024 or "DictReader" not in source or "next" not in source:
        return ""
    try:
        return _csv_header_error(ast.parse(source), source)
    except (SyntaxError, ValueError, RecursionError):
        return ""


def mixed_reader_headers(tree: ast.Module) -> str:
    """Detect a reused raw reader comparing the summary header to the cleaned input."""
    # Only follow top-level, unconditional with-open bindings. A snapshot of
    # reader.fieldnames taken before reader is reused still belongs to the raw file.
    loads: dict[str, list[tuple[int, str]]] = {}
    snapshots: dict[str, tuple[int, ast.expr]] = {}
    writes: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            writes[node.id] = writes.get(node.id, 0) + 1
        if isinstance(node, ast.Attribute) and node.attr == "fieldnames" and not isinstance(
            node.ctx, ast.Load
        ):
            return ""
    if "csv" in writes or "open" in writes:
        return ""
    for block in tree.body:
        match block:
            case ast.With(items=[ast.withitem(
                context_expr=ast.Call(
                    func=ast.Name(id="open"), args=[ast.Constant(value=path), *_]
                ),
                optional_vars=ast.Name(id=stream),
            )], body=[ast.Assign(targets=[ast.Name(id=reader)], value=ast.Call(
                func=ast.Attribute(value=ast.Name(id="csv"), attr="DictReader"),
                args=[ast.Name(id=arg)], keywords=[],
            )), *_]) if stream == arg and isinstance(path, str):
                loads.setdefault(reader, []).append((block.lineno, _relative(path)))
            case ast.Assign(
                targets=[ast.Name(id=key)], value=ast.Attribute(attr="fieldnames") as v
            ):
                if writes.get(key) == 1:
                    snapshots[key] = (block.lineno, v)

    def origin(expr: ast.expr) -> str:
        if isinstance(expr, ast.Name) and expr.id in snapshots:
            line, saved = snapshots[expr.id]
            if line < expr.lineno:
                expr = saved
        if not (isinstance(expr, ast.Attribute) and expr.attr == "fieldnames"
                and isinstance(expr.value, ast.Name)):
            return ""
        name = expr.value.id
        readers = loads.get(name, [])
        if writes.get(name) != len(readers):
            return ""
        paths = [p for line, p in readers if line < expr.lineno]
        if len(paths) == 2 and paths[0].startswith("data/") and paths[1] == "results.csv":
            return "reused"
        return "cleaned" if len(paths) == 1 and paths[0].startswith("cleaned/") else ""

    for stmt in tree.body:
        if not isinstance(stmt, (ast.Assign, ast.If)):
            continue
        expr = stmt.test if isinstance(stmt, ast.If) else stmt.value
        if isinstance(expr, ast.IfExp):
            expr = expr.test
        if (isinstance(expr, ast.Compare) and len(expr.ops) == 1
                and isinstance(expr.ops[0], (ast.Eq, ast.NotEq))
                and {origin(expr.left), origin(expr.comparators[0])} == {"reused", "cleaned"}):
            return (
                f"第 {expr.lineno} 行使用的原表读取器已被 results.csv 覆盖，"
                "实际比较了汇总表与清洗表的表头。请在读取原表时保存原始 fieldnames，"
                "或分别使用三个读取器。保留检查编号和判定条件。"
            )
    return ""


def verify_repeated_export(source: str, pinned: Sequence[str]) -> str:
    """Compare a pure DictWriter re-export against the adopted CSV, never replace it."""
    if (len(pinned) != 1 or not pinned[0].startswith("cleaned/")
            or not pinned[0].endswith(".csv") or "csv.DictWriter" not in source):
        return source
    try:
        module = ast.parse(source)
    except (SyntaxError, RecursionError, ValueError):
        return source
    for node in module.body:
        if not isinstance(node, ast.With) or len(node.items) != 1:
            continue
        call, handle = node.items[0].context_expr, node.items[0].optional_vars
        if not (isinstance(call, ast.Call) and isinstance(handle, ast.Name) and node.end_lineno
                and _literal(csv_write_target(module, call, allow_reads=True)) == pinned[0]):
            continue
        options = {kw.arg: kw.value.value for kw in call.keywords
                   if kw.arg != "mode" and isinstance(kw.value, ast.Constant)}
        if (set(options) != {"newline", "encoding"}
                or options["encoding"] not in ("utf-8", "utf-8-sig")
                or options["newline"] != ""):
            continue
        # Match the whole suite. Never discard side effects, row transforms,
        # explicit column projections, a conditional export or an append.
        suite = node.body
        guard = None
        if (len(suite) == 1 and isinstance(suite[0], ast.If)
                and isinstance(suite[0].test, ast.Name) and not suite[0].orelse):
            guard, suite = suite[0].test.id, suite[0].body
        if (len(suite) != 3 or not isinstance(suite[0], ast.Assign)
                or not isinstance(suite[0].targets[0], ast.Name)
                or not isinstance(suite[2], ast.Expr) or not isinstance(suite[2].value, ast.Call)
                or not suite[2].value.args or not isinstance(suite[2].value.args[0], ast.Name)):
            continue
        stream = handle.id
        writer = suite[0].targets[0].id
        rows = suite[2].value.args[0].id
        names = {stream, writer, rows}
        if (guard not in (None, rows) or len(names) != 3
                or names.intersection({"csv", "open", "list", "type", "ValueError"})):
            continue
        try:
            expected = ast.parse(
                f"{writer} = csv.DictWriter({stream}, fieldnames={rows}[0].keys())\n"
                f"{writer}.writeheader()\n{writer}.writerows({rows})"
            )
        except SyntaxError:
            continue
        if any(ast.dump(a) != ast.dump(b) for a, b in zip(suite, expected.body, strict=True)):
            continue
        lines = source.split("\n")
        if (node.col_offset or lines[node.end_lineno - 1].encode()[node.end_col_offset:].strip()
                or "\r" in source.replace("\r\n", "")):
            continue
        # A stale "write cleaned data" caption above a read-only check can
        # mislead both the script reader and the independent reviewer.
        start = node.lineno - 1
        if start and re.fullmatch(
            r"#[ \t]*(?:\d+[.、][ \t]*)?(?:写入|保存|导出|输出)清洗(?:后)?(?:的)?"
            r"(?:数据|文件|表|结果)(?:文件)?[。]?\s*", lines[start - 1],
        ):
            start -= 1
        replacement = (
            "# 只读核对数据准备阶段已交付的清洗表，逐列逐行比较原表重算结果。\n"
            f"with open({pinned[0]!r}, 'r', encoding='utf-8-sig', newline='') as {stream}:\n"
            f"    {writer} = csv.DictReader({stream})\n"
            f"    if (type({rows}) is not list or not {rows}\n"
            f"            or {writer}.fieldnames != list({rows}[0]) or list({writer}) != {rows}):\n"
            "        raise ValueError('从原表重新计算的记录与已采用清洗表不一致')"
        )
        return "\n".join([*lines[:start], replacement, *lines[node.end_lineno:]])
    return source


def _pinned_table_write(tree: ast.Module, pinned: set[str]) -> str:
    """Flag direct top-level writes to an adopted input, not dynamic paths or helpers."""
    if not pinned:
        return ""
    bindings: Counter[str] = Counter()
    for node in ast.walk(tree):
        match node:
            case ast.Name(id="open", ctx=ast.Store()) | ast.Attribute(attr="chdir"):
                return ""
            case ast.FunctionDef(name="open") | ast.AsyncFunctionDef(name="open"):
                return ""
            case ast.ClassDef(name="open"):
                return ""
            case ast.alias() if (node.asname or node.name) in {"open", "*", "chdir"}:
                return ""
            case ast.Name(id=name, ctx=ast.Store() | ast.Del()):
                bindings[name] += 1
            case (ast.FunctionDef(name=name) | ast.AsyncFunctionDef(name=name)
                  | ast.ClassDef(name=name)):
                bindings[name] += 1
            case ast.alias():
                bindings[node.asname or node.name.partition(".")[0]] += 1
            case ast.ExceptHandler(name=name) | ast.MatchAs(name=name) | ast.MatchStar(name=name):
                if name:
                    bindings[name] += 1
    constants: dict[str, str] = {}

    def value(expr: ast.expr | None) -> str:
        return constants.get(expr.id, "") if isinstance(expr, ast.Name) else _literal(expr)

    # Resolve only simple relative components from the actual os import.
    # Dynamic joins remain subject to the sandbox's independent write guard.
    plain_os = bindings["os"] == 1 and not any(
        isinstance(n, ast.Attribute) and n.attr in {"path", "join"}
        and isinstance(n.ctx, (ast.Store, ast.Del)) for n in ast.walk(tree)
    )
    imported_os = False

    def file_path(expr: ast.expr | None) -> str:
        if (not imported_os or not isinstance(expr, ast.Call)
                or expr.keywords or len(expr.args) != 2):
            return value(expr)
        match expr.func:
            case ast.Attribute(attr="join", value=ast.Attribute(
                value=ast.Name(id="os"), attr="path",
            )):
                directory, filename = map(value, expr.args)
                if (re.fullmatch(r"[\w-]+", directory)
                        and re.fullmatch(r"[\w-]+(?:\.[\w-]+)+", filename)):
                    return f"{directory}/{filename}"
        return ""

    for stmt in tree.body:
        if (plain_os and isinstance(stmt, ast.Import)
                and any(a.name == "os" and a.asname is None for a in stmt.names)):
            imported_os = True
        # Only names bound once in the unconditional module body.
        if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and bindings[stmt.targets[0].id] == 1 and (resolved := file_path(stmt.value))):
            constants[stmt.targets[0].id] = resolved
            continue
        if isinstance(stmt, ast.With):
            call = stmt.items[0].context_expr
        elif isinstance(stmt, (ast.Assign, ast.Expr)):
            call = stmt.value
        else:
            continue
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                and call.func.id == "open"):
            continue
        options = {kw.arg: kw.value for kw in call.keywords}
        path = file_path(call.args[0] if call.args else options.get("file"))
        mode = value(call.args[1] if len(call.args) > 1 else options.get("mode"))
        if _relative(path) in pinned and any(c in mode for c in "wax+"):
            return (
                f"第 {call.lineno} 行尝试写入已确认的只读清洗表。请直接读取该表，"
                "从原表复算时只在内存中比较，统计结果写入 results.csv。"
            )
    return ""


def _current_window(expr: ast.expr, series: str, index: str) -> str:
    """Recognize an inclusive right endpoint in a direct rolling sample."""
    match expr:
        case ast.ListComp(
            elt=ast.Subscript(
                value=ast.Subscript(value=ast.Name(id=source), slice=ast.Name(id=j)),
                slice=ast.Constant(value=str(column)),
            ),
            generators=[ast.comprehension(
                target=ast.Name(id=key), ifs=[],
                iter=ast.Call(func=ast.Name(id="range"), args=[_, stop], keywords=[]),
            )],
        ) if source == series and j == key and j != index:
            pass
        case ast.ListComp(
            elt=ast.Subscript(value=ast.Name(id=j), slice=ast.Constant(value=str(column))),
            generators=[ast.comprehension(
                target=ast.Name(id=key), ifs=[],
                iter=ast.Subscript(
                    value=ast.Name(id=source), slice=ast.Slice(upper=stop, step=None),
                ),
            )],
        ) if source == series and j == key and j != index:
            pass
        case _:
            return ""
    match stop:
        case ast.BinOp(left=ast.Name(id=end), op=ast.Add(), right=ast.Constant(value=1)):
            if end == index:
                return column
    return ""


def _copied_current_value(loop: ast.For) -> str:
    """Follow a current row's actual field into a prediction on the same output row.

    Keep only straight-line aliases and scalar conversions. Two identical
    histories, or matching numbers on a constant series, are not evidence.
    """
    match loop:
        case ast.For(target=ast.Name(id=row), iter=ast.Name() | ast.Subscript()):
            pass
        case ast.For(
            target=ast.Tuple(elts=[_, ast.Name(id=row)]),
            iter=ast.Call(func=ast.Name(id="enumerate")),
        ):
            pass
        case _:
            return ""
    aliases: dict[str, tuple[str, int]] = {}
    keys: set[str] = set()

    def read(expr: ast.expr) -> tuple[str, int] | None:
        match expr:
            case ast.Call(
                func=ast.Name(id="float" | "int" | "Decimal" | "Fraction"),
                args=[arg], keywords=[],
            ):
                expr = arg
        match expr:
            case ast.Name(id=name):
                return aliases.get(name)
            case ast.Subscript(value=ast.Name(id=base), slice=field) if base == row:
                if isinstance(field, ast.Name):
                    keys.add(field.id)
                elif not (isinstance(field, ast.Constant) and isinstance(field.value, str)):
                    return None
                return ast.dump(field), expr.lineno
        return None

    for stmt in loop.body:
        if any(isinstance(n, ast.NamedExpr) for n in ast.walk(stmt)):
            break
        match stmt:
            case (ast.Assign(targets=[ast.Name(id=name)], value=value)
                  | ast.AnnAssign(target=ast.Name(id=name), value=ast.expr() as value)):
                if name == row or name in keys:
                    break
                match_value = read(value)
                if match_value:
                    aliases[name] = match_value
                else:
                    aliases.pop(name, None)
                    if any(isinstance(n, ast.Name) and n.id == row for n in ast.walk(value)):
                        break
            case ast.Expr(value=ast.Call(
                func=ast.Attribute(attr="append" | "writerow"), args=[ast.Dict() as output],
            )):
                fields: dict[str, tuple[str, int] | None] = {}
                for key, expr in zip(output.keys, output.values, strict=True):
                    if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                        fields.clear()  # A computed key can replace any preceding assignment.
                        continue
                    fields[key.value.lower()] = read(expr)
                for actual in ("actual", "observed", "实际值", "真实值"):
                    observed = fields.get(actual)
                    if not observed:
                        continue
                    for label, source in fields.items():
                        if (source and source[0] == observed[0] and re.match(
                            r"pred(?:icted|iction)?(?:_|$)|预测", label,
                        )):
                            return (
                                f"第 {source[1]} 行直接用当前观测作为预测值。"
                                "请先用此前的历史值预测，记录当日实际值后再更新窗口。"
                            )
                break
            case _:
                break
    return ""


def _forecast_leakage(tree: ast.Module) -> str:
    """Follow the same observed field into both a prediction mean and its actual value."""
    for loop in ast.walk(tree):
        if isinstance(loop, ast.For) and (issue := _copied_current_value(loop)):
            return issue
        match loop:
            case ast.For(
                target=ast.Tuple(elts=[ast.Name(id=i), ast.Name(id=row)]),
                iter=ast.Call(
                    func=ast.Name(id="enumerate"), args=[ast.Name(id=series)], keywords=[],
                ),
            ):
                pass
            case _:
                continue
        windows: dict[str, tuple[str, int]] = {}
        means: dict[str, tuple[str, int]] = {}
        for stmt in loop.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(
                target := stmt.targets[0], ast.Name
            ):
                name = target.id
                if name in (row, i, series):
                    break
                windows.pop(name, None)
                means.pop(name, None)
                if column := _current_window(stmt.value, series, i):
                    windows[name] = (column, stmt.lineno)
                match stmt.value:
                    case ast.BinOp(
                        left=ast.Call(
                            func=ast.Name(id="sum"), args=[ast.Name(id=left)], keywords=[],
                        ),
                        op=ast.Div(),
                        right=ast.Call(
                            func=ast.Name(id="len"), args=[ast.Name(id=right)], keywords=[],
                        ),
                    ) if left == right and left in windows:
                        means[name] = windows[left]
                continue
            match stmt:
                case ast.Expr(value=ast.Call(
                    func=ast.Attribute(attr="writerow" | "append"), args=[ast.Dict() as output],
                )):
                    fields = {k.value: v for k, v in zip(output.keys, output.values, strict=True)
                              if isinstance(k, ast.Constant) and isinstance(k.value, str)}
                    if len(fields) != len(output.keys):
                        continue
                    for label, expr in fields.items():
                        if not (isinstance(expr, ast.Name) and expr.id in means
                                and re.match(r"pred(?:icted|iction)?(?:_|$)|预测", label, re.I)):
                            continue
                        column, line = means[expr.id]
                        for actual in ("actual", "observed", "实际值", "真实值"):
                            match fields.get(actual):
                                case ast.Subscript(value=ast.Name(id=who),
                                                   slice=ast.Constant(value=key)) if (
                                    who == row and column == key
                                ):
                                    return (
                                        f"第 {line} 行的均值窗口包含了要预测的当前观测。"
                                        "窗口右端必须排除当前时点。仅用预测时已知的历史，"
                                        "按题面区分一步和多步预测。误差和导出表须共用逐点预测。"
                                    )
            # Abstain if a branch can change the tracked variables or history.
            if windows or means:
                break
            if any(isinstance(n, ast.Name) and n.id in (row, i, series)
                   and not isinstance(n.ctx, ast.Load) for n in ast.walk(stmt)):
                break
    return ""


def _shared_accuracy_counter(tree: ast.Module, goal: str) -> str:
    """Reject a pair of named classifiers scored solely by one correctness comparison."""
    if "准确率" not in goal or "基线" not in goal:
        return ""
    requested = set(re.findall(r"(?<![A-Za-z0-9_])acc_[a-zA-Z0-9_]+", goal))
    if len(requested) < 2:
        return ""
    writes = Counter(n.id for n in ast.walk(tree)
                     if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load))
    initial: set[str] = set()
    metrics: dict[str, tuple[str, str]] = {}
    conditions: dict[str, int] = {}
    for stmt in tree.body:
        match stmt:
            case ast.Assign(targets=[ast.Name(id=key)], value=ast.Constant(value=0)):
                if writes[key] == 2:
                    initial.add(key)
            case ast.For(body=body):
                for condition in body:
                    if not (isinstance(condition, ast.If)
                            and isinstance(condition.test, ast.Compare)
                            and len(condition.test.ops) == 1
                            and isinstance(condition.test.ops[0], ast.Eq)):
                        continue
                    for update in condition.body:
                        match update:
                            case ast.AugAssign(target=ast.Name(id=counter), op=ast.Add(),
                                               value=ast.Constant(value=1)) if counter in initial:
                                conditions[counter] = condition.lineno
            case ast.Assign(targets=[ast.Name(id=key)], value=value) if key in requested:
                if isinstance(value, ast.IfExp):
                    value = value.body
                match value:
                    case ast.BinOp(left=ast.Name(id=count), op=ast.Div(), right=ast.Name(id=n)):
                        if writes[key] == 1 and writes[n] == 1 and count in conditions:
                            metrics[key] = (count, n)
    seen: dict[tuple[int, str], str] = {}
    for name, (counter, denominator) in metrics.items():
        signature = (conditions[counter], denominator)
        if previous := seen.get(signature):
            return (
                f"第 {conditions[counter]} 行仅用同一个命中条件累计 {previous} 和 {name}。"
                "请在同一测试集上分别应用两种规则，各自比较预测与真实标签，"
                "分别累计命中次数。实测准确率可以相等。"
            )
        seen[signature] = name
    return ""


def _duplicate_rank_slice(tree: ast.Module, goal: str) -> str:
    """Two identical slices can give the expected overlap by coincidence."""
    if not all(word in goal for word in ("排名", "重合", "权重", "交换")):
        return ""

    def selection(expr: ast.expr) -> tuple[str, str, str] | None:
        # Only plain slices of the same named list and the same id projection.
        # Calls to sorting functions or predicates may depend on other state.
        if (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
                and expr.func.id == "set" and len(expr.args) == 1 and not expr.keywords):
            expr = expr.args[0]
        column = ""
        if isinstance(expr, (ast.GeneratorExp, ast.SetComp, ast.ListComp)):
            if len(expr.generators) != 1:
                return None
            loop = expr.generators[0]
            if loop.ifs or loop.is_async or not isinstance(loop.target, ast.Name):
                return None
            match expr.elt:
                case ast.Subscript(value=ast.Name(id=row), slice=ast.Constant(value=str(name))):
                    if row != loop.target.id:
                        return None
                    column = name
                case _:
                    return None
            expr = loop.iter
        match expr:
            case ast.Subscript(value=ast.Name(id=seq), slice=ast.Slice(
                lower=None, upper=ast.Constant(value=int(k)), step=None
            )):
                return seq, column, str(k)
            case ast.Subscript(value=ast.Name(id=seq), slice=ast.Slice(
                lower=None, upper=ast.Name(id=count), step=None
            )):
                return seq, column, count
        return None

    # Do not cross intervening statements. An in-place sort can change the order.
    for block in ast.walk(tree):
        if not isinstance(block, (ast.Module, ast.FunctionDef)):
            continue
        for i, first in enumerate(block.body[:-2]):
            second, comparison = block.body[i + 1:i + 3]
            if not all(isinstance(x, ast.Assign) for x in (first, second, comparison)):
                continue
            match first, second, comparison:
                case (ast.Assign(targets=[ast.Name(id=a)], value=x),
                      ast.Assign(targets=[ast.Name(id=b)], value=y),
                      ast.Assign(value=ast.Call(func=ast.Name(id="len"), args=[argument]))):
                    match argument:
                        case ast.BinOp(left=ast.Name(id=u), op=ast.BitAnd(), right=ast.Name(id=v)):
                            pass
                        case ast.Call(func=ast.Attribute(value=ast.Name(id=u), attr="intersection"),
                                      args=[ast.Name(id=v)]):
                            pass
                        case _:
                            continue
                    if a == b or {a, b} != {u, v}:
                        continue
                    signature = selection(x)
                    if (signature and a not in signature and signature == selection(y)):
                        return (
                            f"第 {first.lineno}、{second.lineno} 行对同一列表截取了相同前缀，"
                            "再求交集只会得到自身。请分别按两组得分和并列规则排名，"
                            "从各自排名取前列编号集合后求交集。两份独立排名可以相同。"
                        )
    return ""


class PythonPreflight:
    """One stage's observed inputs. Drop stale snapshots whenever a tool may have written."""

    def __init__(
        self, files: Sequence[str], headers: Mapping[str, str], probe: Mapping[str, Any],
        *, pinned_tables: Sequence[str] = (), past_only: bool = False, goal: str = "",
        holdout_groups: int = 0, holdout_inputs: Sequence[str] = (),
    ) -> None:
        self.past_only = past_only
        self.goal = goal
        self.holdout_groups = holdout_groups
        self.holdout_inputs = {p for path in holdout_inputs if (p := _relative(path))}
        self.pinned_tables = {p for path in pinned_tables if (p := _relative(path))}
        self.files = {_relative(path).casefold() for path in files}
        self.headers = {_relative(key): value for key, value in headers.items()}
        self.missing = _missing_packages(probe)

    def observe(self, name: str, arguments: Mapping[str, Any], result: ToolResult) -> None:
        output = result.output or {}
        if name == "ws_list":
            files = output.get("files")
            if (
                result.ok
                and not arguments.get("prefix")
                and not output.get("truncated")
                and isinstance(files, list)
                and all(isinstance(p, str) for p in files)
            ):
                self.files = {_relative(path).casefold() for path in files}
                self.headers = {p: h for p, h in self.headers.items() if p.casefold() in self.files}
            return
        if name == "ws_read":
            path = _relative(str(arguments.get("path") or ""))
            text = output.get("text")
            if result.ok and path:
                if self.files:
                    self.files.add(path.casefold())
                if output.get("offset", arguments.get("offset", 0)) == 0:
                    self.headers.pop(path, None)
                    if isinstance(text, str) and "\n" in text[:1200]:
                        self.headers[path] = text.partition("\n")[0].rstrip("\r")
            return
        if name in {"python_run", "code_run"} and workspace_unchanged(result):
            return
        self.files.clear()
        self.headers.clear()
        self.holdout_inputs.clear()

    def problem(self, source: str) -> str:
        if not source or len(source) > 128 * 1024:
            return ""
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            return ""  # Existing mandatory checks handle syntax errors.
        if issue := _pinned_table_write(tree, self.pinned_tables):
            return issue
        if self.past_only and (issue := _forecast_leakage(tree)):
            return issue
        if self.holdout_inputs and self.holdout_groups > 0 and (
            issue := _row_holdout(tree, self.holdout_groups, self.holdout_inputs)
        ):
            return issue
        if self.goal and (issue := _shared_accuracy_counter(tree, self.goal)):
            return issue
        if self.goal and (issue := _duplicate_rank_slice(tree, self.goal)):
            return issue
        aliases: dict[str, str] = {}
        frames: dict[str, tuple[str, list[str]]] = {}
        # Follow only an unconditional prefix. Once arbitrary code may have created
        # a file, changed the working directory or transformed a table, stop guessing.
        for stmt in tree.body:
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                if isinstance(stmt, ast.ImportFrom) and stmt.level:
                    break
                for alias in stmt.names:
                    module = stmt.module if isinstance(stmt, ast.ImportFrom) else alias.name
                    root = (module or "").partition(".")[0]
                    if root in self.missing:
                        return (
                            f"第 {stmt.lineno} 行导入的 {root} 在本次隔离 Python 环境中未探测到。"
                            "请核对依赖并用可用库实现相同的计算。"
                        )
                    name = alias.asname or alias.name.partition(".")[0]
                    frames.pop(name, None)
                    aliases[name] = (
                        f"{module}.{alias.name}" if isinstance(stmt, ast.ImportFrom) else alias.name
                    )
                if any(alias.name == "*" for alias in stmt.names):
                    break
                continue
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
                continue
            target = ""
            if (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
            ):
                target = stmt.targets[0].id
                value = stmt.value
            elif isinstance(stmt, ast.Expr):
                value = stmt.value
            elif isinstance(stmt, ast.With):
                value = stmt.items[0].context_expr
            else:
                break
            if isinstance(value, ast.Constant):
                aliases.pop(target, None)
                frames.pop(target, None)
                continue
            selected = _selection(value)
            if selected and isinstance(selected.value, ast.Name):
                frame = frames.get(selected.value.id)
                if frame and (issue := _column_error(*frame, _keys(selected.slice))):
                    return f"第 {selected.lineno} 行，{issue}"
                break
            if not isinstance(value, ast.Call) or not value.args:
                break
            reader = _reader(value, aliases)
            if reader not in (*_READERS, "open"):
                break
            options = {kw.arg: kw.value for kw in value.keywords if kw.arg}
            if len(options) != len(value.keywords):
                break
            if any(
                isinstance(n, (ast.Call, ast.NamedExpr)) for n in ast.walk(value) if n is not value
            ):
                break
            if reader == "open":
                if "opener" in options:
                    break
                mode = value.args[1] if len(value.args) > 1 else options.get("mode")
                if mode is not None and _literal(mode) not in {"r", "rb", "rt"}:
                    break
            elif len(value.args) != 1:
                break
            path = _relative(_literal(value.args[0]))
            if not path or not path.lower().endswith(_TABLE_SUFFIXES):
                break
            if self.files and path.casefold() not in self.files:
                return (
                    f"第 {value.lineno} 行读取的 {path[:160]} 不在工作区清单。"
                    "请用 ws_list 核实相对路径，确认上游已生成文件。"
                )
            if reader == "open" or not target:
                break
            columns = _columns(self.headers.get(path, ""), reader, options)
            if not columns:
                break
            if issue := _column_error(path, columns, _keys(options.get("usecols"))):
                return f"第 {value.lineno} 行，{issue}"
            frames[target] = path, columns
            aliases.pop(target, None)
        return _marker_error(tree, source) or _csv_header_error(tree, source)
