"""Read sandbox evidence consistently and derive bounded repair hints for the model."""

from __future__ import annotations

import ast
import json
import math
import re
from collections.abc import Iterator, Mapping
from typing import Any

from omm_agent_core.models import ToolResult

METRICS_LINE = re.compile(r"^OMM_METRICS_JSON:\s*(\{.*\})\s*$", re.MULTILINE)
_MARKER = "OMM_METRICS_JSON:"
_SOURCE_LINE = re.compile(r"^提交脚本第 ([1-9]\d{0,8}) 行：", re.MULTILINE)
_EXCEPTION = re.compile(r"^(?:\w+\.)*(\w+(?:Error|Exception))(?::|$)")


def extract_metrics(stdout: str) -> dict[str, Any]:
    """The last parseable object wins. Never evaluate Python repr or repair measured values."""
    metrics: dict[str, Any] = {}
    for match in METRICS_LINE.finditer(stdout):
        try:
            candidate = json.loads(match[1])
        except (ValueError, RecursionError):
            # Includes Python's integer digit limit and excessive JSON nesting.
            continue
        if isinstance(candidate, dict):
            metrics = candidate
    return metrics


def _children(value: Any, path: str) -> Iterator[tuple[Any, str]]:
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield item, f"{path}.{key}"[:160]
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield item, f"{path}[{index}]"[:160]


def nonfinite_metrics_problem(metrics: Mapping[str, Any]) -> str:
    """Share the experiment check with immediate feedback, without changing captured values."""
    invalid: list[str] = []
    pending = [_children(metrics, "metrics")]
    while pending and len(invalid) < 8:
        entry = next(pending[-1], None)
        if entry is None:
            pending.pop()
            continue
        value, path = entry
        if isinstance(value, float) and not math.isfinite(value):
            invalid.append(path)
        elif isinstance(value, (Mapping, list, tuple)):
            pending.append(_children(value, path))
    if not invalid:
        return ""
    return (
        "实验指标含非有限数值（NaN / Infinity）：" + "、".join(invalid)
        + "。请核查输入、分母和有效样本量。确实未定义的诊断可用 null 并说明原因，不得填造数值。"
    )


def missing_metrics_reason(stdout: str) -> str:
    """Called only after extraction failed. Do not repeat arbitrary output in the hint."""
    position = stdout.rfind(_MARKER)
    if position < 0:
        return "标准输出中找不到指标标记。"
    if position and stdout[position - 1] != "\n":
        return "指标标记前有其他字符。请让标记从行首开始。"
    start = position + len(_MARKER)
    end = stdout.find("\n", start)
    payload = stdout[start:end if end >= 0 else len(stdout)].strip()
    if not payload or payload == "{":
        return "标记所在行缺少完整对象。请关闭缩进并将对象与标记打印在同一行。"
    if payload.startswith("{'"):
        return "指标使用了 Python 字典的单引号写法。请用 JSON 序列化器输出。"
    if not payload.startswith("{"):
        return "指标顶层须为 JSON 对象，每个键对应一个实测结果。"
    if len(payload) > 65536:
        return "未能解析较长的指标行。请检查输出是否截断，明细数据另存为表。"
    try:
        value = json.loads(payload)
    except json.JSONDecodeError as exc:
        return f"指标 JSON 在对象第 {exc.colno} 列解析失败，请检查引号、逗号和括号。"
    except RecursionError:
        return "指标对象嵌套过深。请减少嵌套层级。"
    except ValueError:
        return "指标中有无法解析的数值。请核查数字长度和计算过程。"
    if not value:
        return "指标对象为空。请检查计算分支是否实际填入了指标。"
    return "未取得有效指标，请检查输出格式。"


def run_failure_detail(result: ToolResult) -> str:
    """Full run_ok assertion detail, also used to recognize its exact copy in a wave."""
    detail = str(result.error or result.status)
    stderr = str((result.output or {}).get("stderr") or "").strip()
    if stderr:
        detail += "\nstderr（尾部）：" + stderr[-1500:]
    return detail


def _action(kind: str, terminal: str) -> str:
    if kind == "KeyError":
        return "先检查报错对象的实际键或列名，核对读取、重命名和合并步骤。"
    if kind == "ModuleNotFoundError":
        return "核对模块名和 env_probe 返回的可用依赖，保留原方法的计算要求。"
    if kind == "FileNotFoundError":
        return "用 ws_list 核对实际相对路径，确认上游文件已生成。"
    if kind == "ZeroDivisionError":
        return "核查分母和筛选后的样本量，按题意处理未定义值。"
    if kind == "IndexError":
        return "核对索引范围、数组形状和筛选后剩余的行数。"
    if kind == "ValueError":
        if "Out of range float values are not JSON compliant" in terminal:
            return "逐项核对指标的 NaN 和无穷大来源，检查分母和样本量，保留严格 JSON 校验。"
        if "could not convert string to float" in terminal:
            return "核对原列的单位、分隔符和缺失标记，统计无法转换的记录。"
        if "inconsistent numbers of samples" in terminal:
            return "核对特征和目标的样本键，统一筛选条件与训练集划分。"
        if "Input" in terminal and "contains NaN" in terminal:
            return "定位输入中的缺失值，核对缺失处理和训练集划分。"
    return ""


def _declared_header(tree: ast.Module, extra: list[str]) -> str:
    """Quote only literal headers of a single writer. Similarity is not a rename rule."""
    writers = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
               and isinstance(n.func, ast.Attribute) and n.func.attr == "DictWriter"]
    if len(writers) != 1:
        return ""
    writer = writers[0]
    fields = [a.value for a in writer.keywords if a.arg == "fieldnames"]
    if len(writer.args) >= 2:
        fields.append(writer.args[1])
    if len(fields) != 1:
        return ""
    expr = fields[0]
    if isinstance(expr, ast.Name):
        name = expr.id
        assignments = [n.value for n in tree.body if isinstance(n, ast.Assign)
                       and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                       and n.targets[0].id == name and n.lineno < writer.lineno]
        if len(assignments) != 1:
            return ""
        expr = assignments[0]
    if not isinstance(expr, ast.List | ast.Tuple):
        return ""
    prefixes = {k.split("_", 1)[0] for k in extra if "_" in k}
    near = [s.value for s in expr.elts if isinstance(s, ast.Constant)
            and isinstance(s.value, str) and re.fullmatch(r"[\w.-]{1,40}", s.value)
            and s.value.split("_", 1)[0] in prefixes and s.value not in extra]
    if not near or len(near) > 4:
        return ""
    return f"第 {expr.lineno} 行表头中的同前缀列为 {', '.join(near)}。"


def _column_hint(source: str, terminal: str) -> str:
    """Locate possible key producers without executing or rewriting the user's code."""
    prefix = "ValueError: dict contains fields not in fieldnames: "
    if not terminal.startswith(prefix):
        return ""
    advice = "请核对生成行键的赋值和输出表头，保留所有要求的列，不要忽略多余键。"
    keys = terminal[len(prefix):]
    if (not source or len(source) > 100_000 or len(keys) > 300
            or not re.fullmatch(r"'[\w.-]{1,60}'(?:, '[\w.-]{1,60}'){0,7}", keys)):
        return advice
    extra = keys[1:-1].split("', '")
    try:
        tree = ast.parse(source)
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return advice
    origins = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Subscript) or not isinstance(node.ctx, ast.Store):
            continue
        key = node.slice
        if isinstance(key, ast.Constant) and key.value in extra:
            origins.append(f"第 {node.lineno} 行写入 {key.value}")
        elif isinstance(key, ast.JoinedStr) and len(key.values) == 2:
            literal, parameter = key.values
            if not (isinstance(literal, ast.Constant) and isinstance(literal.value, str)
                    and re.fullmatch(r"[\w.-]{1,32}", literal.value)
                    and isinstance(parameter, ast.FormattedValue)
                    and isinstance(parameter.value, ast.Name)
                    and parameter.format_spec is None and parameter.conversion == -1
                    and any(k.startswith(literal.value) for k in extra)):
                continue
            origins.append(f"第 {node.lineno} 行拼接 {literal.value}{{{parameter.value.id[:32]}}}")
        if len(origins) == 2:
            break
    clue = "可能的列名来源为" + "、".join(origins) + "。" if origins else ""
    return clue + _declared_header(tree, extra) + advice


def failure_focus(result: ToolResult, language: str, source: str = "") -> str:
    """Put the last exception ahead of any verbose traceback or replacement instructions."""
    if result.status == "timeout":
        return "运行超时。先定位耗时步骤，检查循环终止条件和重复计算。"
    if language != "python" or result.ok:
        return ""
    stderr = str((result.output or {}).get("stderr") or "").rstrip()
    terminal = stderr.rsplit("\n", 1)[-1].strip()
    match = _EXCEPTION.match(terminal)
    if not match:
        return ""
    line = _SOURCE_LINE.search(result.error or "")
    location = f"脚本第 {line[1]} 行" if line else "脚本异常"
    snippet = terminal if len(terminal) <= 160 else terminal[:157] + "..."
    action = _column_hint(source, terminal) or _action(match[1], terminal)
    return f"{location}，{snippet}\n{action}".rstrip()
