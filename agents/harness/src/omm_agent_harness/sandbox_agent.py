"""沙盒 Agent 执行体（设计 §7.1，H2）：任务卡 → 写码/跑码 → 断言验收 → 报告。

角色定位（§8.2）：编码执行子代理。领一张实现任务卡（目标、任务说明、显式
种子、**验收断言列表**），在隔离工作区里驱动「写码 → 运行 → 读产物 → 修复」
直到断言全部通过或 R2 运行预算耗尽（§5.4：6 次运行/任务），产出与
sandbox-run-report.v1 同构的报告 dict。

三条硬纪律：

1. **验收以断言为准，不接受模型自述成功**——模型的终答只是"我认为做完了"
   的信号，触发一轮确定性断言评估；未过的断言差异作为反馈进入下一波修复。
2. **修复梯子不跨级（§5.4）**：单波内环里的 R1（终答结构修复）仍归
   run_inner_loop；本执行体管理的是 R2（执行修复）——按"波次"推进，每波
   是一次独立装配的内环（结构化反馈接续，不转录全对话，上下文纪律 §10.1）。
   内环结构违约 / 无进展 / 工具连败 / 取消就收束；回合用完只是这一波的配额尽了，断言没过、
   R2 还有余额就照常开下一波，反馈开头写明上一波为什么结束（一次没运行时要它先去运行）。
   每波的回合数写进波次提示词，本波还没运行过、只剩两个回合时观察里再提醒一次。
3. **运行预算按次预付**：沙箱运行（python_run / code_run）超过 max_runs 的那一次
   不会执行（§4.7 "a started run is spent money" 的镜像），预算尽即收束报告。
   每次运行的观察都附「已用 k / N」，失败的运行另附 stderr / stdout 尾部（内环对失败
   结果只渲染 error，回溯不并进来模型就得再花一次运行把它打出来）。
   后续成功诊断由执行器明确确认未改动工作区时，保留已验收运行的代码与证据，无需重跑。
   **收尾运行**：除此之外，波末最后一次运行没过验收、而更早某次运行的结果能全过时，执行体把那次
   的代码原样再跑一遍——不占 R2 预算、不计 usage.runs（与节点复跑核对同口径），经同一个
   执行器，所以工作区、产物采集、发布代码与指标都回到那一版，下游「最后一次运行」口径不变。
   调用方给了 ``discard_files`` 时，晚于来源运行、失败版新建且复跑没有重新写出的文件在验收
   时当作不存在，复跑通过后交给它删掉——工作区与节点采集里都不再留失败版的文件。
   收尾通过时终答还是波末那份（写在没过的运行之后），执行体再开一个不带工具的内环，把采用的
   代码、复跑输出与验收结果交给模型重写终答；没写成就沿用原终答。
4. **实现语言由任务卡定，模型无权换（§7.4，H7）**：``SandboxTask.language`` 是 G1
   确认下来的语言；执行体把 ``code_run`` 的 ``language`` 固定成它——模型漏传就补上，
   传了别的语言就退回一条观察（不执行、不计预算）；语言不是 python 时 ``python_run``
   同样被退回。语言路由的对面（执行器没有该语言 → 显式失败）在 tools 层。

运行次数、波次、每波回合与观察长度四项配额都可以是 ``UNLIMITED``（API 装配缺省如此，
见 :class:`SandboxLimits`）：对应的硬停不再发生，给模型的预算 / 回合文案随之改写，观察不限
长时失败运行的 stderr / stdout 与下一波反馈里的上一版代码也给全文。这时一个阶段只在验收通过、
内环结构违约 / 无进展 / 工具连败或任务取消（``cancelled``）时结束。

依赖形状与 loops 一致：chat / 工具执行器 / 代码产物发布回调全部注入；
harness 不 import skills（prompt 文本由调用方给）、不 import tools（语言别名归一
由调用方注入 ``normalize_language``，缺省只做小写去空白）、不 import contracts
（报告是形状对齐的 dict，校验与序列化归调用方）。
"""

from __future__ import annotations

import ast
import hashlib
import json
import posixpath
import re
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from omm_agent_core.models import ArtifactRef, ToolResult

from .budget import LoopBudget, is_unlimited
from .context import ContextAssembler, Section
from .gateway import Message, ToolCall
from .loops import ChatFn, LoopOutcome, LoopTask, ToolExecutor, run_inner_loop
from .progress import (
    INSPECTION_TOOLS,
    RepetitionGuard,
    fingerprint,
    handler_failed,
    python_progress_key,
    python_progress_result,
    tool_observation,
)
from .sandbox_feedback import (
    METRICS_LINE,
    extract_metrics,
    failure_focus,
    missing_metrics_reason,
    nonfinite_metrics_problem,
    run_failure_detail,
)

__all__ = [
    "CODE_RUN_TOOL_NAME",
    "DEFAULT_LANGUAGE",
    "PYTHON_TOOL_NAME",
    "RUN_TOOL_NAMES",
    "SandboxAssertion",
    "SandboxEvidence",
    "SandboxLimits",
    "SandboxTask",
    "has_custom_print",
    "run_sandbox_task",
    "workspace_unchanged",
]

#: 沙箱执行工具名（装配期契约，与 omm_agent_tools.PythonSandbox.TOOL_NAME 一致）。
#: H7 切片 1 起它是 ``code_run`` 的过渡别名，只跑 Python；事件与预算账本按名字连续。
PYTHON_TOOL_NAME = "python_run"

#: 多语言统一执行入口（与 omm_agent_tools.CodeRunSandbox.TOOL_NAME 一致）：
#: arguments = {code, language}，按任务卡语言分发到对应 Runner。
CODE_RUN_TOOL_NAME = "code_run"

#: 两个名字都算「一次沙箱运行」：R2 预算、证据采集、最终代码回收一视同仁。
RUN_TOOL_NAMES = frozenset({PYTHON_TOOL_NAME, CODE_RUN_TOOL_NAME})

#: 工作区写文件工具名（与 omm_agent_tools 的 ws_write 一致）：收尾清理要知道模型在哪次运行
#: 之后新建过哪些文件。
_WS_WRITE_TOOL = "ws_write"

#: 任务卡缺省实现语言（python_run 时代的唯一语言；方案卡 language 缺省也是它）。
DEFAULT_LANGUAGE = "python"

#: 断言反馈里上一波代码的截断长度。
_FEEDBACK_CODE_CHARS = 3000

#: 失败运行回给模型的 stderr / stdout 尾部长度（内环观察整段上限 4000 字符，两段加
#: 报错与预算行要装得下）。
_OBSERVED_STDERR_CHARS = 1500
_OBSERVED_STDOUT_CHARS = 800

#: 收尾后重写叙事时交给模型的采用版代码（保头）与复跑 stdout（保尾）长度，以及列出的工作区
#: 文件数上限（图件说明只能写现有的图）。
_NARRATIVE_CODE_CHARS = 6000
_NARRATIVE_STDOUT_CHARS = 2000
_NARRATIVE_LISTED_FILES = 80

#: 重写叙事的内环轮数：一轮交终答，多一轮兜住误调工具被退回（结构修复另有一次 R1）。
_NARRATIVE_MAX_TURNS = 2

#: 内环回合用完的退出原因（LoopOutcome.exit_reason）：这种出口断言没过、R2 还有余额就再开一波。
_TURNS_EXHAUSTED = "max_turns"

#: 本波还没运行过代码、只剩这么多回合时，在观察里提醒模型直接去运行。
_TURN_HINT_REMAINING = 2

PYTHON_SOURCE_REQUEST = (
    "上轮已提交总结，但沙盒尚未执行任何脚本。请用 python_run 提交可独立运行的完整源码，"
    "从任务卡指定的数据读取输入。执行器会返回实际输出。"
)

_FENCE = re.compile(r"^```[a-zA-Z0-9]*\s*|\s*```$", re.MULTILINE)


@dataclass(frozen=True)
class SandboxEvidence:
    """断言可见的执行证据：确定性校验的唯一输入面。"""

    files: tuple[str, ...]  # 工作区文件清单（相对路径）
    read_text: Callable[[str], str]  # 读工作区文本文件（不存在则抛异常）
    last_run: ToolResult | None  # 最后一次沙箱运行（python_run / code_run）的结果
    stdout: str  # 最后一次运行的标准输出
    metrics: Mapping[str, Any]  # 标记行解析出的指标（无则空 dict）


@dataclass(frozen=True)
class SandboxAssertion:
    """一条验收断言：description 给模型看，check 是父节点给定的确定性校验。"""

    id: str
    description: str
    check: Callable[[SandboxEvidence], tuple[bool, str]]  # (passed, detail)


@dataclass(frozen=True)
class SandboxTask:
    """实现任务卡（§7.1）：沙盒 Agent 的全部输入。"""

    task_id: str
    goal: str
    system_prompt: str  # 角色卡与纪律（调用方通常取自 prompts 模板）
    task_brief: str  # 数据接口/输出约定等任务说明
    assertions: tuple[SandboxAssertion, ...]
    seeds: Mapping[str, Any] = field(default_factory=dict)
    max_runs: int | float = 6  # R2 预算（§5.4 单一出处的拍板值）
    max_turns_per_wave: int | float = 8  # 单波内环轮数（§4.7 沙盒档位）
    max_waves: int | float = 3  # 断言修复波次上限（回合用完后开的下一波也算一波）
    #: 每条工具结果回给模型的长度上限（内环观察同口径）
    max_observation_chars: int | float = 4000
    #: 终答除 summary 外要求的叙事键：(键名, 给模型看的一句话说明)。父节点
    #: 需要沙盒 Agent 的叙事产出（如实验节点的 approach_summary/progress_note）
    #: 时在此声明；校验与提示词由执行体统一生成，经 on_final_answer 回传。
    extra_final_keys: tuple[tuple[str, str], ...] = ()
    #: 终答里**可选**的叙事键：同样写进终答示例让模型照着填，但缺席 / 留空不算
    #: 结构问题（不触发 R1 修复）。用于只在特定情形才有内容的键——如实验节点的
    #: figure_notes（没画图就没得说），做成必填会逼模型编一句凑数。
    optional_final_keys: tuple[tuple[str, str], ...] = ()
    #: 实现语言（§7.4：随 G1 确认、决定执行器路由），契约小写标识（python / r / …）。
    #: 执行体据此固定 code_run 的 language、退回模型自行换语言的调用。
    language: str = DEFAULT_LANGUAGE
    #: 模型应调用的执行工具：``python_run``（过渡别名，缺省，只跑 Python）或
    #: ``code_run``（多语言统一入口）。非 Python 语言必须走 code_run。
    run_tool: str = PYTHON_TOOL_NAME

    repair_gaps: Callable[[SandboxEvidence], frozenset[str]] | None = None
    #: A complete experiment or validation program must emit its own publishable results.
    adopt_only_final_outputs: bool = False
    #: Tell the model immediately when a successful diagnostic has produced no stage metrics.
    expects_metrics: bool = False
    # A verified previous attempt can be edited, but is never evidence of a current run.
    retry_source: str = ""
    retry_source_reviewed: bool = False

    def __post_init__(self) -> None:
        if self.run_tool not in RUN_TOOL_NAMES:
            raise ValueError(
                f"run_tool must be one of {sorted(RUN_TOOL_NAMES)}, got {self.run_tool!r}"
            )
        if not self.language.strip():
            raise ValueError("language must be a non-empty contract id (e.g. 'python')")
        if self.language != DEFAULT_LANGUAGE and self.run_tool == PYTHON_TOOL_NAME:
            raise ValueError(
                f"language {self.language!r} cannot run through {PYTHON_TOOL_NAME}; "
                f"use run_tool={CODE_RUN_TOOL_NAME!r}"
            )


@dataclass(frozen=True)
class SandboxLimits:
    """装配方对沙盒执行体配额的覆盖。

    四个字段各自独立：``None`` 表示不覆盖，任务卡 / 节点沿用 §4.7 设计数；
    给了数（含 ``UNLIMITED``）就覆盖对应维度。API 装配缺省四项都传 ``UNLIMITED``；
    worker 与评测不注入，四个节点仍按 6 / 6 / 4 / 3 次运行、3 波、每波 8 回合。

    运行次数由节点按阶段余额写入任务卡，:meth:`apply` 不覆盖它——修复波要把剩下的
    次数传下去，不能每次都被装配总额盖回去。
    """

    max_runs: int | float | None = None
    max_waves: int | float | None = None
    max_turns_per_wave: int | float | None = None
    max_observation_chars: int | float | None = None

    def runs(self, default: int | float) -> int | float:
        """一个阶段的运行总额：有覆盖用覆盖，否则用节点的设计数。"""
        return default if self.max_runs is None else self.max_runs

    def apply(self, task: SandboxTask) -> SandboxTask:
        """把波次、每波回合、观察长度套到任务卡上；运行次数由调用方按余额写入。"""
        changes: dict[str, Any] = {}
        if self.max_waves is not None:
            changes["max_waves"] = self.max_waves
        if self.max_turns_per_wave is not None:
            changes["max_turns_per_wave"] = self.max_turns_per_wave
        if self.max_observation_chars is not None:
            changes["max_observation_chars"] = self.max_observation_chars
        return replace(task, **changes) if changes else task


def _lenient_parse(raw: str) -> Any:
    """终答解析：容忍 markdown 围栏与前后杂文（与技能层 extract_json 同纪律）。"""
    candidate = raw.strip()
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass
    candidate = _FENCE.sub("", candidate).strip()
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass
    start, end = candidate.find("{"), candidate.rfind("}")
    if start != -1 and end > start:
        return json.loads(candidate[start : end + 1])
    raise json.JSONDecodeError("no JSON object found", raw, 0)


def _final_answer_validator(task: SandboxTask) -> Callable[[Any], list[str]]:
    def validate(value: Any) -> list[str]:
        if not isinstance(value, dict):
            return ["终答必须是 JSON 对象"]
        problems: list[str] = []
        if not str(value.get("summary") or "").strip():
            problems.append("missing required key: summary（一句话说明做了什么与结果）")
        for key, hint in task.extra_final_keys:
            if not str(value.get(key) or "").strip():
                problems.append(f"missing required key: {key}（{hint}）")
        return problems

    return validate


def _default_normalize_language(value: Any) -> str:
    return str(value or "").strip().lower()


def _budget_note(used: int, total: int | float) -> str:
    if is_unlimited(total):
        return f"已用 {used} 次运行，运行次数不设上限（读文件用 ws_read，运行留给完整脚本）"
    left = max(total - used, 0)
    if left == 0:
        return f"已用 {used} / {total} 次运行，预算已用尽：之后的运行不会执行，请直接输出终答"
    return f"已用 {used} / {total} 次运行，剩 {left} 次（读文件用 ws_read，不占运行次数）"


def _failure_observation(
    result: ToolResult, observation_chars: int | float = _OBSERVED_STDERR_CHARS,
    *, repair_note: str = "",
) -> str:
    """失败运行的观察正文：报错 + stderr / stdout。观察不限长时给全文，否则给尾部。"""
    output = result.output or {}
    parts = [str(result.error or result.status)]
    if repair_note:
        parts.append(repair_note)
    unlimited = is_unlimited(observation_chars)
    stderr = str(output.get("stderr") or "").strip()
    if stderr:
        label = "stderr" if unlimited else "stderr（尾部）"
        body = stderr if unlimited else stderr[-_OBSERVED_STDERR_CHARS:]
        parts.append(f"{label}：\n{body}")
    stdout = str(output.get("stdout") or "").strip()
    if stdout:
        label = "stdout" if unlimited else "stdout（尾部）"
        body = stdout if unlimited else stdout[-_OBSERVED_STDOUT_CHARS:]
        parts.append(f"{label}：\n{body}")
    return "\n".join(parts)


@dataclass(frozen=True)
class _RunRecord:
    """一次真执行的模型运行：钉好语言的调用 + 原始结果（收尾运行据此重评、重跑）。"""

    call: ToolCall
    result: ToolResult


@dataclass(frozen=True)
class _Writes:
    """一次真执行（模型运行 / 收尾复跑）或一次 ws_write 在工作区里留下的痕迹：新建、写过（含新建）、
    删掉的工作区相对路径，以及运行报上来的产物。"""

    created: frozenset[str] = frozenset()
    written: frozenset[str] = frozenset()
    deleted: frozenset[str] = frozenset()
    artifacts: tuple[ArtifactRef, ...] = ()
    unchanged: bool = False


def _workspace_path(value: Any) -> str:
    """工作区相对路径归一：反斜杠换成 /、去掉 ./ 与重复分隔（ws_write 的 path 是模型原样给的）。"""
    text = str(value or "").strip().replace("\\", "/")
    normalized = posixpath.normpath(text) if text else ""
    return "" if normalized in {"", "."} else normalized


def _path_set(value: Any) -> frozenset[str]:
    if not isinstance(value, (list, tuple)):
        return frozenset()
    return frozenset(path for path in map(_workspace_path, value) if path)


def workspace_unchanged(result: ToolResult) -> bool:
    """Only explicit, consistent runner receipts establish absence of side effects."""
    output = result.output or {}
    return (
        output.get("workspace_unchanged") is True
        and not any(output.get(key) for key in ("created_files", "modified_files", "deleted_files"))
        and not result.artifacts and not result.artifact_paths
        and not output.get("files") and not output.get("skipped_files")
        and output.get("artifact_capture_complete") is not False
    )


def _captured_output_rewrite(result: ToolResult) -> bool:
    """Compare table and plot writes only for stall detection, never for reuse.

    Rewriting identical bytes still changes mtimes. Require a content digest
    and an exact path for every changed file before comparing full receipts.
    """
    output = result.output or {}
    if not result.ok or output.get("workspace_unchanged") is not False:
        return False
    if (output.get("exit_code") != 0 or output.get("artifact_capture_complete") is False
            or any(output.get(k) for k in ("created_files", "deleted_files", "skipped_files"))):
        return False
    paths = output.get("modified_files")
    if not isinstance(paths, (list, tuple)) or not paths or len(paths) != len(result.artifacts):
        return False
    if not all(isinstance(path, str) and path for path in paths):
        return False
    extensions = {"table": (".csv", ".tsv"), "figure": (".png", ".jpg", ".jpeg", ".svg")}
    captured = set()
    for ref in result.artifacts:
        path = result.artifact_paths.get(ref.artifact_id)
        if (not isinstance(path, str) or not path.lower().endswith(extensions.get(ref.kind, ()))
                or not re.fullmatch(r"[0-9a-f]{64}", ref.sha256)):
            return False
        captured.add(path)
    return len(captured) == len(paths) and captured == set(paths)


def _rewrite_observation(result: ToolResult) -> ToolResult:
    """Compare captured rewrites by content, never by ephemeral publication IDs."""
    output = dict(result.output)
    # tool_observation already includes every artifact's path, kind and digest.
    if output.get("files") == [ref.uri for ref in result.artifacts]:
        output.pop("files")
    tables = output.get("cleaned_tables")
    if isinstance(tables, list) and tables:
        captured = {
            ref.artifact_id: (result.artifact_paths[ref.artifact_id], ref.sha256)
            for ref in result.artifacts
        }
        output["cleaned_tables"] = [
            {k: v for k, v in row.items() if k != "artifact_id"}
            if isinstance(row, dict) and isinstance(row.get("artifact_id"), str)
            and captured.get(row["artifact_id"]) == (row.get("path"), row.get("sha256"))
            else row
            for row in tables
        ]
    return replace(result, output=output)


def _run_writes(result: ToolResult) -> _Writes:
    """执行器报上来的本次新建 / 改写 / 删掉的路径（tools 的 created_files 等，缺席当作没有）。"""
    output = result.output or {}
    created = _path_set(output.get("created_files"))
    return _Writes(
        created=created,
        written=created | _path_set(output.get("modified_files")),
        deleted=_path_set(output.get("deleted_files")),
        artifacts=tuple(result.artifacts),
        unchanged=result.ok and workspace_unchanged(result),
    )


def _basename(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _hiding(read_text: Callable[[str], str], gone: frozenset[str]) -> Callable[[str], str]:
    """读文件时把 ``gone`` 里的路径当作不存在（收尾验收不许靠失败版留下的文件）。"""

    def read(path: str) -> str:
        if _workspace_path(path) in gone:
            raise FileNotFoundError(path)
        return read_text(path)

    return read


_METRICS_PRINT = re.compile(
    r"""[ \t]*print\(\s*(["'])OMM_METRICS_JSON:\1\s*,\s*json\.dumps\(\s*metrics\s*,\s*"""
    r"""ensure_ascii\s*=\s*False\s*,\s*allow_nan\s*=\s*False"""
    r"""(?:\s*,\s*default\s*=\s*np\.generic\.item)?\s*\)\s*\)[ \t]*[\r\n]*"""
)
_DICT_PRINT = re.compile(r"""([ \t]*)print\(\s*(["'])OMM_METRICS_JSON:\2\s*,\s*metrics\s*\)[ \t]*(\r?\n)?""")


def _repair_missing_import(source: str, result: ToolResult) -> str | None:
    """Only repair known library calls on the actual failing line."""
    missing = (result.output or {}).get("missing_import")
    if result.ok or not isinstance(missing, dict):
        return None
    line, name = missing.get("line"), missing.get("name")
    lines = source.splitlines(keepends=True)
    if type(line) is not int or not 1 <= line <= len(lines):
        return None
    if name == "np" and re.fullmatch(r"np\.random\.seed\(\w+\)", lines[line - 1].strip()):
        statement = "import numpy as np"
    elif name == "plt" and re.search(r"\bplt\.(?:subplots|figure|plot|savefig)\(", lines[line - 1]):
        statement = "import matplotlib.pyplot as plt"
    elif name == "json" and re.search(r"\bjson\.(?:dumps|loads)\(", lines[line - 1]):
        statement = "import json"
    else:
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    if any((isinstance(n, ast.alias) and (n.asname or n.name) == name)
           or (isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Store))
           for n in ast.walk(tree)):
        return None
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__":
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        first = min([stmt.lineno, *(d.lineno for d in getattr(stmt, "decorator_list", []))])
        lines.insert(first - 1, statement + "\n")
        return "".join(lines)
    return None


def _prepare_output_dir(source: str, result: ToolResult) -> str | None:
    """Only repair writes to standard output folders. Never create an input path."""
    missing = (result.output or {}).get("missing_output_dir")
    if result.ok or not isinstance(missing, dict):
        return None
    line, directory = missing.get("line"), missing.get("directory")
    if type(line) is not int or directory not in ("cleaned", "figures"):
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    for stmt in ast.walk(tree):
        if not isinstance(stmt, ast.stmt) or stmt.lineno != line:
            continue
        if isinstance(stmt, ast.Expr):
            call = stmt.value
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr in ("to_csv", "savefig")):
                continue
        elif isinstance(stmt, ast.With) and len(stmt.items) == 1:
            call = stmt.items[0].context_expr
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "open"):
                continue
            mode = call.args[1] if len(call.args) > 1 else next(
                (kw.value for kw in call.keywords if kw.arg == "mode"), None)
            if not isinstance(mode, ast.Constant) or mode.value not in ("w", "wb", "x", "xb"):
                continue
        else:
            continue
        if not call.args:
            continue
        path = call.args[0]
        if not (isinstance(path, ast.Name) or (
                isinstance(path, ast.Constant) and re.fullmatch(rf"{directory}/[^/\\]+", str(path.value)))):
            continue
        lines = source.splitlines(keepends=True)
        indent = lines[line - 1][:stmt.col_offset]
        if indent.strip() or "_omm_output_path" in source:
            continue
        lines.insert(line - 1, f'{indent}from pathlib import Path as _omm_output_path\n'
                     f'{indent}_omm_output_path("{directory}").mkdir(exist_ok=True)\n')
        return "".join(lines)
    return None


def _plain_dict_emitter(tree: ast.Module, lines: list[str]) -> bool:
    """Only the final top-level assignment and print pair, with the builtin print."""
    if len(tree.body) < 2:
        return False
    assignment, emitter = tree.body[-2:]
    if not (
        isinstance(assignment, ast.Assign) and isinstance(assignment.value, ast.Dict)
        and len(assignment.targets) == 1 and isinstance(assignment.targets[0], ast.Name)
        and assignment.targets[0].id == "metrics"
        and isinstance(emitter, ast.Expr) and emitter.lineno == emitter.end_lineno
        and _DICT_PRINT.fullmatch(lines[emitter.lineno - 1])
    ):
        return False
    return not has_custom_print(tree)


def has_custom_print(tree: ast.Module) -> bool:
    """Do not infer output format when the program may bind its own print."""
    return any(
        (isinstance(node, ast.Name) and node.id == "print" and isinstance(node.ctx, ast.Store))
        or (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.name == "print")
        or (isinstance(node, ast.alias) and (node.asname or node.name) in {"print", "*"})
        for node in ast.walk(tree)
    )


def _native_json_source(source: str, outcome: ToolResult) -> str | None:
    """Repair supported metric emitters, never interpret stdout as Python code."""
    output = outcome.output or {}
    lines = source.splitlines(keepends=True)
    if "_omm_metrics_dumps" in source:
        return None
    pattern = _DICT_PRINT if outcome.ok else _METRICS_PRINT
    line = output.get("metrics_json_error_line", output.get("metrics_json_missing_import_line"))
    if outcome.ok:
        stdout = str(output.get("stdout") or "")
        if not any(m[1].startswith("{'") for m in METRICS_LINE.finditer(stdout)):
            return None
        if extract_metrics(stdout):
            return None
    elif type(line) is not int or not 1 <= line <= len(lines) or not pattern.fullmatch(lines[line - 1]):
        return None
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError):
        return None
    imports = (alias for node in tree.body if isinstance(node, ast.Import) for alias in node.names)
    numpy = any(alias.name == "numpy" and alias.asname == "np" for alias in imports)
    if not numpy:
        # Only expand the plain-dict case for an unambiguous final print from a
        # completed, non-mutating run. Do not evaluate the repr to obtain values.
        if (not outcome.ok or not workspace_unchanged(outcome)
                or source.count("OMM_METRICS_JSON:") != 1
                or str(output.get("stdout") or "").count("OMM_METRICS_JSON:") != 1
                or not _plain_dict_emitter(tree, lines)):
            return None
    default = ", default=np.generic.item" if numpy else ""
    emitters = {node.lineno for node in ast.walk(tree)
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                and node.lineno == node.end_lineno}
    if not outcome.ok and line not in emitters:
        return None
    for number in emitters:
        emitter = lines[number - 1]
        if not pattern.fullmatch(emitter):
            continue
        indent = emitter[:len(emitter) - len(emitter.lstrip())]
        ending = emitter[len(emitter.rstrip("\r\n")):]
        newline = ending or "\n"
        lines[number - 1] = (
            f"{indent}from json import dumps as _omm_metrics_dumps{newline}"
            f'{indent}print("OMM_METRICS_JSON:", _omm_metrics_dumps(metrics, ensure_ascii=False, '
            f'allow_nan=False{default})){ending}'
        )
    repaired = "".join(lines)
    return repaired if repaired != source else None


def _apply_fillna_edit(source: str, result: ToolResult) -> str | None:
    edit = (result.output or {}).get("fillna_line_edit")
    if result.ok or not isinstance(edit, dict):
        return None
    lines = source.splitlines(keepends=True)
    number, before, after = edit.get("line"), edit.get("before"), edit.get("after")
    if (type(number) is not int or not 1 <= number <= len(lines) or not isinstance(before, str)
            or not isinstance(after, str) or not after or len(after.splitlines()) != 1):
        return None
    line = lines[number - 1]
    if not before or line.strip() != before or before == after:
        return None
    lines[number - 1] = line.replace(before, after, 1)
    return "".join(lines)


class _RunTracker:
    """沙箱运行（python_run / code_run）的预算、语言路由与证据跟踪：包装注入的工具执行器。

    - 预算按次预付：超过 max_runs 的调用不执行，返回失败观察并置 exhausted；
    - 语言固定：code_run 缺 language 就补任务卡的语言；传了别的语言、或语言不是
      python 却调 python_run → 退回观察（不执行、不计预算）；
    - 证据采集：记录最后一次运行的代码/结果、每次模型运行的记录与全部产物 id；
    - 观察加注：回给模型的那份附运行预算，失败的另附 stderr / stdout 尾部（原始结果照存）；
    - 收尾运行（:meth:`finalize`）：原样重跑某次模型运行，不计 ``runs``；
    - 收尾清理：按执行顺序记下每次真执行与 ws_write 新建 / 写过 / 删掉的路径，
      :meth:`leftovers` 据此找出晚于来源运行、失败版留下的文件；
    - 按波计数（:meth:`begin_wave` 清零）：内环每个工具回合调一次执行器，调用次数就是本波已用的
      回合数；本波还没运行过、只剩不多的回合时，这一回合的观察里加一句回合提醒。
    """

    def __init__(
        self,
        inner: ToolExecutor,
        max_runs: int | float,
        *,
        language: str = DEFAULT_LANGUAGE,
        normalize_language: Callable[[Any], str] | None = None,
        run_tool: str = PYTHON_TOOL_NAME,
        observation_chars: int | float = 4000,
        expects_metrics: bool = False,
        retry_source: str = "",
        retry_source_reviewed: bool = False,
        prepare_source: Callable[[str], str] | None = None,
        check_source: Callable[[str], str] | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self._inner = inner
        self._max = max_runs
        self._observation_chars = observation_chars
        self._expects_metrics = expects_metrics
        self._retry_source = retry_source
        self._retry_source_reviewed = retry_source_reviewed
        self._prepare_source = prepare_source
        self._check_source = check_source
        self.preflight_error = ""
        self._rejected: dict[int, ToolCall] = {}
        self._cancelled = cancelled
        self._repaired_sources: set[str] = set()
        self._normalize = normalize_language or _default_normalize_language
        self.language = self._normalize(language) or DEFAULT_LANGUAGE
        self.run_tool = run_tool
        self.runs = 0
        self._wave_max_turns: int | float = 0
        self.wave_turns = 0
        self.wave_runs = 0
        #: 本波各工具的调用次数（按首次调用的先后）
        self.wave_tools: dict[str, int] = {}
        self.exhausted = False
        self.rejected_language_calls = 0
        self.last_code: str = ""
        self.last_progress_code: str = ""
        self._turn_start = 0
        self.last_result: ToolResult | None = None
        self.artifact_ids: list[str] = []
        self.artifact_names: dict[str, str] = {}
        self.history: list[_RunRecord] = []
        #: 已被拿来收尾过的模型运行（history 下标）：每次运行最多收尾一次
        self.finalized_from: set[int] = set()
        #: 执行时间线（模型运行、收尾复跑、ws_write 按发生顺序）与模型运行在其中的位置
        self._timeline: list[_Writes] = []
        self._positions: list[int] = []

    def _route(self, call: ToolCall) -> ToolCall | ToolResult:
        """把一次运行调用钉在任务卡语言上；违约返回失败观察而不是改写模型的意图。"""
        if call.name == PYTHON_TOOL_NAME:
            if self.language == DEFAULT_LANGUAGE:
                return call
            return ToolResult(
                status="failed",
                error=(
                    f"本任务的实现语言是 {self.language}（方案阶段已确认），{PYTHON_TOOL_NAME} "
                    f"只运行 Python；请用 {CODE_RUN_TOOL_NAME} 工具并传 "
                    f'language="{self.language}"。本次未执行。'
                ),
            )
        wanted = self._normalize(call.arguments.get("language"))
        if not wanted:
            return replace(call, arguments={**call.arguments, "language": self.language})
        if wanted != self.language:
            return ToolResult(
                status="failed",
                error=(
                    f"本任务的实现语言固定为 {self.language}（方案阶段已确认），"
                    f"不接受 language={call.arguments.get('language')!r}；"
                    f"请用 {self.language} 实现并以 {CODE_RUN_TOOL_NAME}"
                    f'(language="{self.language}") 运行。本次未执行。'
                ),
            )
        if wanted != call.arguments.get("language"):
            return replace(call, arguments={**call.arguments, "language": self.language})
        return call

    def begin_wave(self, max_turns: int | float) -> None:
        """新一波开始：本波的回合、运行与各工具调用次数清零。"""
        self._wave_max_turns = max_turns
        self.wave_turns = 0
        self.wave_runs = 0
        self.wave_tools = {}
        self.preflight_error = ""

    def _expand_replacement(self, call: ToolCall) -> ToolCall | ToolResult:
        """Resolve before dispatch so checks, history and replay see the same source."""
        patch = call.arguments["replace"]
        source = self._retry_source if self.last_result is None else self.last_code
        if self.language != "python" or not source or (self.last_result is not None and self.last_result.ok):
            return ToolResult(status="failed", error="当前没有失败的 Python 源码可供替换。")
        if ("code" in call.arguments or not isinstance(patch, Mapping)
                or set(patch) != {"base_sha256", "old", "new"}):
            return ToolResult(
                status="failed", error="请在 replace 对象里提供 base_sha256、old、new 并省略 code。"
            )
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
        if patch["base_sha256"] != digest:
            return ToolResult(
                status="failed", error=f"源码版本不匹配。当前 base_sha256 为 {digest}。"
            )
        old, new = patch["old"], patch["new"]
        if isinstance(old, str) and old and old == new and self.last_result is not None:
            detail = failure_focus(self.last_result, self.language, source)
            return ToolResult(
                status="failed",
                error=("old 和 new 完全相同，未执行。请针对上次失败处修改源码，"
                       "多处关联时直接提交修正后的完整代码。\n" + detail).rstrip(),
            )
        if not isinstance(old, str) or not old or not isinstance(new, str) or old == new:
            return ToolResult(
                status="failed", error="old 必须是非空源码片段。new 必须是与原文不同的字符串。"
            )
        start = source.find(old)
        if start < 0 or source.find(old, start + 1) >= 0:
            return ToolResult(
                status="failed", error="old 必须逐字匹配失败源码中唯一的一处。请附上相邻代码。"
            )
        args = dict(call.arguments)
        del args["replace"]
        args["code"] = source.replace(old, new, 1)
        return replace(call, arguments=args)

    def __call__(self, calls: Sequence[ToolCall]) -> Sequence[ToolResult]:
        self.wave_turns += 1
        self._turn_start = len(self.history)
        self._rejected.clear()
        results: list[ToolResult] = []
        for call in calls:
            self.wave_tools[call.name] = self.wave_tools.get(call.name, 0) + 1
            if call.name not in RUN_TOOL_NAMES:
                passed_through = list(self._inner([call]))
                if call.name == _WS_WRITE_TOOL:
                    for result in passed_through:
                        self._note_ws_write(call, result)
                elif call.name not in {"ws_read", "ws_list", "env_probe"}:
                    # Unknown tools may mutate the workspace even on failure.
                    self._timeline.append(_Writes())
                results.extend(passed_through)
                continue
            routed = self._route(call)
            if isinstance(routed, ToolResult):
                self.rejected_language_calls += 1
                results.append(routed)
                continue
            if not is_unlimited(self._max) and self.runs + 1 > self._max:
                self.exhausted = True
                results.append(
                    ToolResult(
                        status="failed",
                        error=f"[E330] R2 运行预算已尽（max_runs={self._max}），本次运行未执行",
                    )
                )
                continue
            if "rerun_sha256" in routed.arguments:
                allowed = {"rerun_sha256", "language"}
                if (not self._retry_source_reviewed or not self._retry_source or self.last_result is not None
                        or set(routed.arguments) - allowed or self.language != "python"
                        or routed.arguments["rerun_sha256"] != hashlib.sha256(self._retry_source.encode()).hexdigest()):
                    results.append(ToolResult(status="failed", error="只能凭任务卡上的摘要首次复跑已复核的脚本。"))
                    continue
                args = dict(routed.arguments)
                del args["rerun_sha256"]
                routed = replace(routed, arguments={**args, "code": self._retry_source})
            elif "replace" in routed.arguments:
                routed = self._expand_replacement(routed)
                if isinstance(routed, ToolResult):
                    results.append(routed)
                    continue
            # Prepare after edits, before preflight, history and publication. A
            # digest-authorized rerun may never execute a changed implementation.
            if self._prepare_source is not None:
                code = routed.arguments.get("code")
                try:
                    if not isinstance(code, str) or not code.strip():
                        raise ValueError("请提交完整的实验脚本")
                    prepared = self._prepare_source(code)
                    if "rerun_sha256" in call.arguments and prepared != code:
                        raise ValueError("实验计划或运行逻辑已更新，请重新提交完整脚本")
                except ValueError as exc:
                    results.append(ToolResult(status="failed", error=str(exc)))
                    continue
                routed = replace(routed, arguments={**routed.arguments, "code": prepared})
            # A rejected candidate is feedback for this turn, never a run receipt,
            # a replacement base, or a new source to publish.
            if self._check_source is not None:
                problem = self._check_source(str(routed.arguments.get("code") or ""))
                if problem:
                    self.preflight_error = f"执行前检查未通过，脚本未执行。{problem}"
                    self._rejected[len(results)] = routed
                    results.append(ToolResult(
                        status="failed", error=self.preflight_error + "请修正后重新提交完整脚本。"
                    ))
                    continue
            self.preflight_error = ""
            outcome = self._record_run(routed)
            notes: list[str] = []
            # Allow independent, bounded repairs in a single turn. Every repaired script
            # re-enters preflight, billing and publication through the normal executor.
            repairs = (
                (_apply_fillna_edit, ":fillna", "已按原方向和参数更新 pandas 填充调用"),
                (_native_json_source, ":metrics-json", "已将指标输出改为严格 JSON 序列化"),
                (_prepare_output_dir, ":output-dir", "已在写入前创建缺失的输出目录"),
                (_repair_missing_import, ":module-import", "已补充报错行缺少的模块导入"),
            )
            while (self.language == "python" and self._expects_metrics
                   and self.runs < self._max and not (self._cancelled and self._cancelled())):
                source_digest = hashlib.sha256(self.last_code.encode()).hexdigest()
                if source_digest in self._repaired_sources:
                    break
                for repair, suffix, note in repairs:
                    repaired = repair(self.last_code, outcome)
                    if repaired is not None and note not in notes:
                        break
                else:
                    break
                self._repaired_sources.add(source_digest)
                notes.append(note)
                routed = replace(routed, id=routed.id + suffix, arguments={**routed.arguments, "code": repaired})
                outcome = self._record_run(routed)
            observed = self._observed(outcome)
            if notes:
                message = "，".join(notes) + "，并重新执行完整脚本。"
                observed = replace(observed, output={"source_repair": message, **(observed.output or {})})
            results.append(observed)
        return self._turn_hinted(results)

    def execution_key(
        self, calls: Sequence[ToolCall], results: Sequence[ToolResult]
    ) -> bytes | None:
        """Compare an observed run (including expanded patches) and its read-only context."""
        runs = self.history[self._turn_start:]
        if self._rejected and not runs:
            # A rejected submission is read-only. Keep every intervening read and
            # the precise diagnosis, including when the model only edits comments.
            submitted = []
            for i, (call, result) in enumerate(zip(calls, results, strict=True)):
                if i in self._rejected:
                    routed = self._rejected[i]
                    args = dict(routed.arguments)
                    if self.language == "python":
                        args["code"] = python_progress_key(str(args.get("code") or ""))
                    submitted.append((routed.name, args))
                elif call.name in INSPECTION_TOOLS and result.ok:
                    submitted.append((call.name, call.arguments))
                else:
                    return None
            return fingerprint(submitted) + tool_observation(calls, results)
        if not runs or len(runs) != sum(c.name in RUN_TOOL_NAMES for c in calls):
            return None
        actual = iter(runs)
        inputs, outputs = [], []
        key = self.last_code
        for call, result in zip(calls, results, strict=True):
            if call.name in RUN_TOOL_NAMES:
                if "source_repair" in (result.output or {}):
                    return None  # Multiple executions behind a single observation.
                record = next(actual)
                raw = record.result
                rewrite = self._expects_metrics and _captured_output_rewrite(raw)
                if not rewrite and not workspace_unchanged(raw):
                    return None
                if not raw.ok and not (
                    raw.status == "failed" and type(raw.output.get("exit_code")) is int
                    and raw.output["exit_code"] != 0
                ):
                    return None
                arguments = record.call.arguments
                code = arguments.get("code")
                if not isinstance(code, str) or not code:
                    return None
                key = code
                if self.language == "python" and not rewrite:
                    key = python_progress_key(code)
                    if not raw.ok:
                        raw = python_progress_result(code, raw)
                inputs.append((record.call.name, {**arguments, "code": key}))
                outputs.append(_rewrite_observation(raw) if rewrite else raw)
            elif call.name in INSPECTION_TOOLS and result.ok:
                inputs.append((call.name, call.arguments))
                outputs.append(result)
            else:
                return None
        self.last_progress_code = key
        return fingerprint(inputs) + tool_observation(calls, outputs)

    def _record_run(self, call: ToolCall) -> ToolResult:
        self.runs += 1
        self.wave_runs += 1
        result = self._execute(call)
        self._positions.append(len(self._timeline) - 1)
        self.history.append(_RunRecord(call=call, result=result))
        return result

    def _turn_hinted(self, results: list[ToolResult]) -> list[ToolResult]:
        """本波还没运行过、只剩不多的回合：这一回合最后一条观察前面加回合提醒（原始结果照存）。

        回合不设限时不出这句——没有「还剩几个回合」可提醒。
        """
        if is_unlimited(self._wave_max_turns):
            return results
        left = self._wave_max_turns - self.wave_turns
        if (self.wave_runs or not results or len(results) - 1 in self._rejected
                or not 0 < left <= _TURN_HINT_REMAINING):
            return results
        hint = (
            f"[回合提醒] 本轮 {self._wave_max_turns} 个回合已用 {self.wave_turns} 个，"
            "还没有运行过代码；回合用完还没交终答这一轮就到此结束——下一回合请直接用 "
            f"{self.run_tool} 运行完整脚本（源码作为 code 传入，不必先用 ws_write 落盘）"
        )
        last = results[-1]
        results[-1] = (
            replace(last, output={"turn_budget": hint, **(last.output or {})})
            if last.ok
            else replace(last, error=f"{last.error or last.status}\n{hint}")
        )
        return results

    def finalize(self, index: int, cold_executor: ToolExecutor | None = None) -> ToolResult:
        """收尾运行：``history[index]`` 那次模型运行的调用原样再跑一遍（不计 R2 预算）。"""
        self.finalized_from.add(index)
        return self._execute(self.history[index].call, cold_executor)

    def can_reuse(self, index: int) -> bool:
        """Only explicit, successful, non-mutating diagnostics may follow a run."""
        later = self._timeline[self._positions[index] + 1 :]
        return bool(later) and all(entry.unchanged for entry in later)

    def reuse(self, index: int) -> None:
        record = self.history[index]
        self.last_code = str(record.call.arguments.get("code") or "")
        self.last_result = record.result

    def leftovers(self, source: int, *, rerun_done: bool = True) -> dict[str, list[str]]:
        """晚于 ``history[source]`` 的执行新建、收尾复跑没有重新写出的路径 → 它们报上来的产物 id。

        ``rerun_done`` 为 False 是挑来源时的预估：复跑还没跑，按那次运行自己写过的路径算。
        来源运行（含）之前写过的路径不算——那时它就在工作区里；来源运行之后被删过的路径也不算——
        可能是原本就在、被失败运行删掉又重建的文件，宁可留着。
        """
        position = self._positions[source]
        if rerun_done:
            later, rerun = self._timeline[position + 1 : -1], self._timeline[-1].written
        else:
            later, rerun = self._timeline[position + 1 :], self._timeline[position].written
        keep = set(rerun)
        for entry in self._timeline[: position + 1]:
            keep |= entry.written
        for entry in later:
            keep |= entry.deleted
        paths = sorted({path for entry in later for path in entry.created} - keep)
        return {
            path: [
                ref.artifact_id
                for entry in later
                if path in entry.written
                for ref in entry.artifacts
                if _basename(ref.uri) == _basename(path)
            ]
            for path in paths
        }

    def forget(self, artifact_ids: Iterable[str]) -> None:
        """删掉的文件报过的产物不再参与「最后一次运行的那份」（指标来源）；报告里的全量产物照列。"""
        for artifact_id in artifact_ids:
            self.artifact_names.pop(artifact_id, None)

    def _note_ws_write(self, call: ToolCall, result: ToolResult) -> None:
        output = result.output or {}
        path = _workspace_path(output.get("path") or call.arguments.get("path"))
        if not result.ok or not path:
            self._timeline.append(_Writes())
            return
        created = frozenset({path}) if output.get("created") else frozenset()
        self._timeline.append(_Writes(created=created, written=frozenset({path})))

    def _execute(self, call: ToolCall, executor: ToolExecutor | None = None) -> ToolResult:
        self.last_code = str(call.arguments.get("code") or "")
        self.last_progress_code = self.last_code
        outcome = next(iter((executor or self._inner)([call])))
        self.last_result = outcome
        self._timeline.append(_run_writes(outcome))
        for ref in outcome.artifacts:
            self.artifact_ids.append(ref.artifact_id)
            # 先删后插：同一 id 再报一次也排到最后（「最后一次运行的那份」按插入序取）
            self.artifact_names.pop(ref.artifact_id, None)
            self.artifact_names[ref.artifact_id] = ref.uri.rstrip("/").rsplit("/", 1)[-1]
        return outcome

    def _observed(self, outcome: ToolResult) -> ToolResult:
        note = _budget_note(self.runs, self._max)
        if outcome.ok:
            output = outcome.output or {}
            observation = {"run_budget": note}
            stdout = str(output.get("stdout") or "")
            metrics = extract_metrics(stdout) if self._expects_metrics else {}
            if metrics and (problem := nonfinite_metrics_problem(metrics)):
                observation["metrics_feedback"] = problem
            elif self._expects_metrics and not metrics:
                observation["metrics_feedback"] = missing_metrics_reason(stdout) + (
                    "完成任务时请按任务卡的数据来源，在同一脚本中计算指标并打印一行 "
                    "OMM_METRICS_JSON: {...}，用实际计算结果组成 JSON 对象。"
                )
                if self.language == "python":
                    observation["metrics_feedback"] += (
                        '将实测结果存入 metrics 字典，用 import json 和 '
                        'print("OMM_METRICS_JSON:", json.dumps(metrics, '
                        'ensure_ascii=False, allow_nan=False)) '
                        '输出。若已 import numpy as np，给 json.dumps 加上 default=np.generic.item，'
                        '以保留 NumPy 整数和布尔标量的 JSON 类型。'
                    )
            return replace(outcome, output={**observation, **output})
        if handler_failed(outcome):
            return replace(
                outcome,
                error=f"执行器内部异常，未取得可信运行结果。{outcome.error}\n[运行预算] {note}",
            )
        repair_note = ""
        if self.language == "python" and self.last_code and self.runs < self._max:
            digest = hashlib.sha256(self.last_code.encode("utf-8")).hexdigest()
            repair_note = (
                f'只改一处时可调用 {self.run_tool} 并传入 arguments '
                f'{{"replace":{{"base_sha256":"{digest}","old":"要替换的唯一原文","new":"修正后的源码"}}}}。'
                "系统会检查并运行完整脚本。"
            )
        detail = _failure_observation(outcome, self._observation_chars, repair_note=repair_note)
        focus = failure_focus(outcome, self.language, self.last_code)
        if focus:
            detail = f"{focus}\n{detail}"
        return replace(outcome, error=f"{detail}\n[运行预算] {note}")


def _assemble_wave_prompt(
    task: SandboxTask, feedback: str | None, runs_left: int | float | None = None
) -> tuple[Message, ...]:
    """一波内环的任务卡 prompt：分节装配（§4.2），反馈段只在修复波出现。

    ``runs_left`` 是本波开始时还剩的 R2 运行次数（缺省 = 整张任务卡的 max_runs）。
    """
    sections = [
        Section(name="system", content=task.system_prompt),
        Section(name="task_frame", heading="任务目标", content=task.goal),
        Section(name="task_frame_brief", heading="任务说明", content=task.task_brief + (
            "\n最终采用的完整脚本须在同一次运行中写出要交付的全部结果表与图件，并打印对应指标。"
            "修复后请从原始输入重新生成这些文件。保留工作区里的历史文件，系统按本次运行的产物回执识别当前版本。"
            if task.adopt_only_final_outputs else ""
        )),
        Section(
            name="seeds",
            heading="随机种子（必须显式使用）",
            content=json.dumps(dict(task.seeds), ensure_ascii=False) if task.seeds else "",
        ),
        Section(
            name="acceptance",
            heading="验收标准（以确定性校验为准，自述完成无效）",
            content="\n".join(
                f"- [{item.id}] {item.description}" for item in task.assertions
            ),
        ),
        Section(
            name="repair_feedback",
            heading="上一轮未通过验收（修复后重新运行）",
            content=feedback or "",
        ),
        Section(
            name="output_spec",
            heading="工作方式与终答要求",
            content=(
                _run_tool_instruction(task)
                + _run_budget_instruction(task, task.max_runs if runs_left is None else runs_left)
                + _turn_budget_instruction(task)
                + "运行成功并自查达标后，只输出一个 JSON 对象作为终答："
                + _final_answer_example(task)
                + "。终答会触发验收断言评估，未通过会把差异反馈给你继续修复。"
            ),
        ),
    ]
    return ContextAssembler.build(sections).messages


def _run_tool_instruction(task: SandboxTask) -> str:
    """任务卡声明只采用最终脚本的产物时，不引导模型另行手写文件。"""
    if task.run_tool == PYTHON_TOOL_NAME:
        if task.adopt_only_final_outputs:
            return "用 python_run 工具执行代码，交付文件须在最终脚本中生成。"
        return "用 python_run 工具执行代码（需要留档的辅助文件用 ws_write）；"
    return (
        f"用 {task.run_tool} 工具执行代码，参数 language 固定为 \"{task.language}\""
        f"（实现语言已在方案阶段确认，不要换用其它语言；需要留档的辅助文件用 ws_write）；"
    )


def _run_budget_instruction(task: SandboxTask, runs_left: int | float) -> str:
    if is_unlimited(runs_left):
        return (
            f"运行次数不设上限（每调一次 {task.run_tool} 计 1 次运行），"
            "读文件用 ws_read、不占运行次数，运行留给完整脚本；"
        )
    return (
        f"本任务还剩 {runs_left} 次运行（每调一次 {task.run_tool} 计 1 次，用尽后不再执行），"
        "读文件用 ws_read、不占运行次数，运行留给完整脚本；"
    )


def _turn_budget_instruction(task: SandboxTask) -> str:
    if is_unlimited(task.max_turns_per_wave):
        return "每一轮的回合数不设上限，但脚本写好就直接运行，跑通、自查达标就交终答；"
    return (
        f"每一轮最多 {task.max_turns_per_wave} 个回合（调一次工具或交一次终答各算 1 个），"
        "回合用完还没交终答这一轮就到此结束，脚本写好就直接运行；"
    )


def _turns_exhausted_note(task: SandboxTask, runs: int, tools: Mapping[str, int]) -> str:
    """回合用完、断言没过的那一波之后，下一波反馈的开头：上一波为什么结束、这一波先做什么。"""
    head = f"上一轮 {task.max_turns_per_wave} 个回合用完也没有交出终答"
    if runs:
        return (
            f"{head}（期间运行了 {runs} 次）。本轮跑通、自查达标后就交终答，"
            "不要把回合耗在重复的读写上。"
        )
    called = "、".join(f"{name} ×{count}" for name, count in tools.items())
    if task.adopt_only_final_outputs:
        return (
            f"{head}，期间一次都没有运行代码{f'（调用了 {called}）' if called else ''}。"
            f"本轮请先把完整脚本直接交给 {task.run_tool} 运行，由脚本生成交付文件，核验后再交终答。"
        )
    return (
        f"{head}，期间一次都没有运行代码{f'（调用了 {called}）' if called else ''}。"
        f"本轮请先把完整脚本直接交给 {task.run_tool} 运行——源码作为 code 传入，不必先用 ws_write "
        "落盘（ws_write 整文件覆盖、不是追加），也不要把回合花在分段重读整份旧文件上；"
        "跑通、自查达标后再交终答。"
    )


def _final_answer_example(task: SandboxTask) -> str:
    pairs = ['"summary": "一句话说明做了什么与关键结果"']
    pairs += [f'"{key}": "{hint}"' for key, hint in task.extra_final_keys]
    pairs += [f'"{key}": "（可选）{hint}"' for key, hint in task.optional_final_keys]
    return "{" + ", ".join(pairs) + "}"


def _assemble_narrative_prompt(
    task: SandboxTask,
    *,
    source_run: int,
    code: str,
    result: ToolResult | None,
    assertion_results: Sequence[Mapping[str, Any]],
    files: Sequence[str],
    previous: Mapping[str, Any] | None,
) -> tuple[Message, ...]:
    """收尾通过后重写叙事的 prompt：只给采用的那一版（代码、复跑输出、验收结果、现有文件）与旧终答。

    不带任务说明（工具协议、审稿意见）与运行预算：这一轮不许再跑任何东西。
    """
    stdout = str((result.output or {}).get("stdout") or "").strip() if result is not None else ""
    listed = [f"- {path}" for path in files[:_NARRATIVE_LISTED_FILES]]
    if len(files) > _NARRATIVE_LISTED_FILES:
        listed.append(f"- ……另有 {len(files) - _NARRATIVE_LISTED_FILES} 个文件")
    sections = [
        Section(name="system", content=task.system_prompt),
        Section(name="task_frame", heading="任务目标", content=task.goal),
        Section(
            name="finalize_frame",
            heading="收尾说明",
            content=(
                f"本任务已通过验收，采用的是第 {source_run} 次运行：最后一次运行没有通过验收，"
                f"执行体收尾时把第 {source_run} 次运行的代码原样复跑了一遍，复跑通过，代码、产物与"
                "指标都以这一版为准，之后的改动没有被采用。你之前的终答写在那些没通过的运行之后，"
                "叙事可能描述的是没被采用的版本，现在按采用的这一版重写终答。"
            ),
        ),
        Section(
            name="adopted_code",
            heading=f"采用的代码（第 {source_run} 次运行）",
            content=code,
            max_chars=_NARRATIVE_CODE_CHARS,
        ),
        Section(
            name="adopted_stdout",
            heading="复跑输出（尾部）",
            content=stdout,
            max_chars=_NARRATIVE_STDOUT_CHARS,
            overflow="truncate_head",
        ),
        Section(
            name="acceptance",
            heading="复跑的验收结果",
            content="\n".join(f"- [{item['id']}] {item['detail']}" for item in assertion_results),
        ),
        Section(name="workspace_files", heading="工作区现有文件", content="\n".join(listed)),
        Section(
            name="previous_answer",
            heading="你之前的终答（写在没通过的运行之后）",
            content=(
                json.dumps(dict(previous), ensure_ascii=False)
                if previous
                else "（没有交出合法终答）"
            ),
        ),
        Section(
            name="output_spec",
            heading="重写要求",
            content=(
                "不要调用任何工具，也不要再运行代码，只依据上面的材料重写。叙事只写采用的这一版：方法、"
                "参数与指标以上面的代码、复跑输出与验收结果为准；之后没被采用的尝试不要写成结果，需要"
                "交代时一句带过（如「后续调参没有通过验收，已回退到这一版」）；图件说明只写工作区里"
                "现有的图。只输出一个 JSON 对象作为终答："
                + _final_answer_example(task)
                + "。"
            ),
        ),
    ]
    return ContextAssembler.build(sections).messages


def _evaluate(
    task: SandboxTask, evidence: SandboxEvidence
) -> tuple[list[dict[str, Any]], bool]:
    results: list[dict[str, Any]] = []
    all_passed = True
    for assertion in task.assertions:
        try:
            passed, detail = assertion.check(evidence)
        except Exception as exc:  # noqa: BLE001 - 断言代码缺陷按未通过处理并留痕
            passed, detail = False, f"断言执行异常：{type(exc).__name__}: {exc}"
        results.append({"id": assertion.id, "passed": bool(passed), "detail": str(detail)})
        all_passed = all_passed and bool(passed)
    return results, all_passed


def _feedback_from(
    assertion_results: Sequence[Mapping[str, Any]],
    last_code: str,
    note: str = "",
    *,
    observation_chars: int | float = _FEEDBACK_CODE_CHARS,
) -> str:
    failed = [item for item in assertion_results if not item["passed"]]
    lines = [f"- [{item['id']}] {item['detail']}" for item in failed]
    if last_code and is_unlimited(observation_chars):
        code_part = f"\n\n上一轮最后执行的代码：\n{last_code}"
    elif last_code:
        code_part = f"\n\n上一轮最后执行的代码（节选）：\n{last_code[:_FEEDBACK_CODE_CHARS]}"
    else:
        code_part = ""
    head = f"{note}\n" if note else ""
    return head + "以下验收断言未通过：\n" + "\n".join(lines) + code_part


def run_sandbox_task(
    task: SandboxTask,
    *,
    chat: ChatFn,
    execute_tools: ToolExecutor,
    cold_executor: ToolExecutor | None = None,
    workspace_files: Callable[[], Sequence[str]],
    read_text: Callable[[str], str],
    env_fingerprint: Mapping[str, Any],
    publish_code: Callable[[str], str] | None = None,
    cancelled: Callable[[], bool] | None = None,
    on_final_answer: Callable[[dict[str, Any]], None] | None = None,
    normalize_language: Callable[[Any], str] | None = None,
    on_loop_exit: Callable[[LoopOutcome], None] | None = None,
    on_finalize: Callable[[int], None] | None = None,
    discard_files: Callable[[Mapping[str, Sequence[str]]], Sequence[str]] | None = None,
    on_narrative_rewrite: Callable[[int, str | None], None] | None = None,
    on_result_selected: Callable[[ToolResult], None] | None = None,
    on_reuse: Callable[[int], None] | None = None,
    on_repair_stalled: Callable[[int, int], None] | None = None,
    missing_input: Callable[[Mapping[str, Any]], str] | None = None,
    prepare_source: Callable[[str], str] | None = None,
    check_source: Callable[[str], str] | None = None,
    initial_source: str = "",
    initial_answer: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """驱动一张任务卡到 sandbox-run-report.v1 形状的报告 dict。

    波次语义：一波 = 一次独立装配的内环（模型写码/跑码/终答）+ 一次断言
    评估；未过则携带断言差异进入下一波。内环以回合用完收束的那一波同样进下一波（反馈开头补
    「上一轮 N 个回合用完也没交终答」与那一波运行 / 调用了什么）；结构违约 / 无进展 / 工具连败 /
    取消则不再开新波。attempts 上报波次数（每波至少一次
    评估）；usage.runs 上报模型发起的沙箱运行次数（python_run 与 code_run 同计，
    即 R2 预算账本；收尾运行不计）。

    收尾运行：波末断言没过时，从新到旧找一次没收尾过、拿它的结果重评能全过的
    模型运行（当前工作区清单 + 那次的 stdout / 指标；断言都是证据的纯函数，事后重评
    是准的），把它的代码原样再跑一遍，再用真实证据重评一次。过了即按通过收束；没过
    就带着「曾通过、复跑未复现」的说明进下一波。取消后不收尾。

    若之后只有执行器确认 workspace_unchanged 的成功诊断及只读工具调用，直接沿用
    那次通过重评的运行，不复跑、不改写终答。缺少回执、失败、写文件或未知工具都不走此捷径。
    ``on_reuse`` 回传沿用的运行序号；``on_result_selected`` 在收束时同步最终采用的
    ToolResult，让父节点的指标与报告、发布代码一致。

    ``on_final_answer`` 在收束前回传最后一个通过结构校验的终答对象（含
    extra_final_keys 声明的叙事键）——报告本身保持 sandbox-run-report.v1
    形状，叙事产出经此旁路交给父节点。收尾通过时回传的是按采用的那次运行重写过的终答。

    叙事重写：收尾通过后（取消了不做）再开一个不带工具的内环，交给模型的只有采用的代码、复跑
    输出、验收结果、现有文件与旧终答，按同一套终答键与校验重写；模型误调工具会被退回、不执行。
    没写成（结构不合格、轮数用尽、调用出错）就沿用原终答——任务已过验收，不会因此失败。
    ``on_narrative_rewrite`` 回传采用的是第几次运行（从 1 数）与没写成的原因（None = 已重写），
    父节点据此补一句执行轨迹旁白。

    ``on_loop_exit`` 每波内环收束后回传其 LoopOutcome：报告契约里没有退出原因，
    父节点据最后一波判定失败码（内环自己的 E120 / E330 / E331 / E332，或 R2 用尽）。
    ``on_repair_stalled`` 记录修复阶段停滞时的波次与重复周期，验收报告保留原始失败项。

    ``missing_input`` 仅在任务卡声明可报告缺少输入时使用。终答明确报告材料缺口时，
    保留失败证据并停止代码修复，不能将已有产物作为成功结果交付。

    ``on_finalize`` 在收尾运行开跑前回传被复跑的是第几次模型运行（从 1 数），
    父节点据此给执行轨迹补一句说明（那次运行没有模型旁白）。

    ``discard_files`` 给了就开收尾清理：晚于来源运行、失败版新建（运行写出或模型 ws_write）且
    复跑没有重新写出的文件，在挑来源与复跑后的重评里都当作不存在（通过不能靠它们）；复跑通过后
    以「路径 → 它们报过的产物 id」交给它删，它回传真删掉的路径，这些产物不再当指标来源。复跑
    没过就进下一波，模型还要接着改，文件不动。

    ``normalize_language`` 是语言别名归一（python3 → python、Rscript → r …），由
    调用方注入以与方案卡 / 执行器同一张表；缺省只做小写去空白。
    """
    tracker = _RunTracker(
        execute_tools,
        task.max_runs,
        language=task.language,
        normalize_language=normalize_language,
        run_tool=task.run_tool,
        observation_chars=task.max_observation_chars,
        expects_metrics=task.expects_metrics,
        retry_source=task.retry_source,
        retry_source_reviewed=task.retry_source_reviewed,
        prepare_source=prepare_source,
        check_source=check_source,
        cancelled=cancelled,
    )
    total_usage = {"tokens": 0, "duration_ms": 0}
    assertion_results: list[dict[str, Any]] = []
    feedback: str | None = None
    if task.retry_source:
        digest = hashlib.sha256(task.retry_source.encode("utf-8")).hexdigest()
        excerpt = task.retry_source
        if len(excerpt) > 5000:
            excerpt = excerpt[:800] + "\n…中段省略…\n" + excerpt[-4000:]
        status = "上一尝试的源码可供修订，不能作为本轮执行结果。"
        if task.retry_source_reviewed:
            status = (f"该子问题上次已通过独立审查和复跑。本轮可先调用 {task.run_tool}，"
                      f'参数 {{"rerun_sha256":"{digest}"}}，用本轮数据重新执行该脚本。')
        feedback = (
            status + f"调用 {task.run_tool} 时也可用 replace 提交局部修复，"
            f'参数为 {{"replace":{{"base_sha256":"{digest}","old":"唯一原文","new":"修正后的源码"}}}}。'
            "修订后将从本轮输入执行完整脚本。上次源码摘录：\n" + json.dumps(excerpt, ensure_ascii=False)
        )
    waves = 0
    final_answer: dict[str, Any] | None = None

    def evidence_of(
        result: ToolResult | None, files: Sequence[str], hidden: Collection[str] = ()
    ) -> SandboxEvidence:
        stdout = str((result.output or {}).get("stdout") or "") if result is not None else ""
        gone = frozenset(hidden)
        return SandboxEvidence(
            files=tuple(path for path in files if _workspace_path(path) not in gone),
            read_text=_hiding(read_text, gone) if gone else read_text,
            last_run=result,
            stdout=stdout,
            metrics=extract_metrics(stdout),
        )

    def evidence() -> SandboxEvidence:
        return evidence_of(tracker.last_result, workspace_files())

    def reuse_accepted() -> list[dict[str, Any]] | None:
        files = tuple(workspace_files())
        for index in reversed(range(len(tracker.history))):
            if not tracker.can_reuse(index):
                continue
            results, ok = _evaluate(task, evidence_of(tracker.history[index].result, files))
            if ok:
                tracker.reuse(index)
                if on_reuse is not None:
                    on_reuse(index + 1)
                return results
        return None

    def finalize() -> tuple[list[dict[str, Any]], bool, int] | None:
        """收尾运行；找不到能全过的更早运行返回 None，否则 (重评结果, 是否通过, 来源下标)。"""
        files = tuple(workspace_files())
        for index in reversed(range(len(tracker.history))):
            record = tracker.history[index]
            if index in tracker.finalized_from or record.result is tracker.last_result:
                continue
            predicted = (
                tracker.leftovers(index, rerun_done=False) if discard_files is not None else {}
            )
            if _evaluate(task, evidence_of(record.result, files, predicted))[1]:
                break
        else:
            return None
        if on_finalize is not None:
            on_finalize(index + 1)
        tracker.finalize(index, cold_executor)
        stale = tracker.leftovers(index) if discard_files is not None else {}
        results, ok = _evaluate(task, evidence_of(tracker.last_result, workspace_files(), stale))
        if ok and stale and discard_files is not None:
            removed = discard_files(stale)
            tracker.forget(artifact_id for path in removed for artifact_id in stale.get(path, ()))
        return results, ok, index

    def rewrite_narrative(source: int) -> tuple[dict[str, Any] | None, str | None]:
        """按收尾采用的那次运行重写终答：(重写好的终答, None) 或 (None, 没写成的原因)。"""
        messages = _assemble_narrative_prompt(
            task,
            source_run=source + 1,
            code=tracker.last_code,
            result=tracker.last_result,
            assertion_results=assertion_results,
            files=tuple(workspace_files()),
            previous=final_answer,
        )
        try:
            outcome = run_inner_loop(
                LoopTask(
                    task_id=f"{task.task_id}:narrative",
                    messages=messages,
                    validator=_final_answer_validator(task),
                    parser=_lenient_parse,
                    budget=LoopBudget(max_turns=_NARRATIVE_MAX_TURNS),
                ),
                chat=chat,
                cancelled=cancelled,
            )
        except Exception as exc:  # 任务已过验收：重写出错只沿用原终答，不能把它拖成失败
            return None, f"{type(exc).__name__}: {exc}"
        total_usage["tokens"] += outcome.usage.total_tokens
        total_usage["duration_ms"] += outcome.usage.duration_ms
        if outcome.ok and outcome.value is not None:
            return outcome.value, None
        return None, outcome.last_error or outcome.exit_reason

    def is_cancelled() -> bool:
        return cancelled is not None and cancelled()

    passed = False
    adopted: int | None = None  # 收尾通过时采用的模型运行（history 下标）
    prior_gaps: list[frozenset[str]] = []
    # Allow one full retry of a measured failure, including cycles of different scripts.
    failed_waves = RepetitionGuard(2)
    missing_metrics = RepetitionGuard(LoopBudget().no_progress_k)
    handler_failures = RepetitionGuard(LoopBudget().tool_fail_m)
    requested_missing_run = False
    input_gap = ""
    # A trusted, task-specific program still runs in the sandbox and must
    # satisfy every assertion. Its run and wave count against the same budget.
    if (initial_source and task.run_tool == PYTHON_TOOL_NAME and task.assertions
            and task.max_waves >= 1 and task.max_runs >= 1 and not is_cancelled()):
        waves += 1
        tracker.begin_wave(task.max_turns_per_wave)
        started = time.monotonic()
        tracker([ToolCall(
            id="initial_check", name=task.run_tool, arguments={"code": initial_source},
        )])
        total_usage["duration_ms"] += int((time.monotonic() - started) * 1000)
        assertion_results, passed = _evaluate(task, evidence())
        result = tracker.last_result
        passed = bool(passed and result and result.ok and not is_cancelled())
        if passed:
            final_answer = dict(initial_answer or {"summary": "已执行登记的脚本，结果见各检查项。"})
        else:
            feedback = _feedback_from(
                assertion_results, tracker.last_code,
                tracker.preflight_error or "请修复脚本，保留实测失败项和已登记的检查定义。",
                observation_chars=task.max_observation_chars,
            )
    while not passed and waves < task.max_waves and not (
        initial_source and (is_cancelled() or tracker.runs >= task.max_runs)
    ):
        waves += 1
        tracker.begin_wave(task.max_turns_per_wave)
        wave_trace = hashlib.sha256()
        messages = _assemble_wave_prompt(task, feedback, task.max_runs - tracker.runs)
        if requested_missing_run and tracker.runs == 0:
            request = (PYTHON_SOURCE_REQUEST if task.run_tool == PYTHON_TOOL_NAME else
                       f"上轮提交了总结，但沙盒尚未执行脚本。请通过 {task.run_tool} 提交完整源码。")
            messages = (*messages, Message(role="user", content=request))
        outcome: LoopOutcome = run_inner_loop(
            LoopTask(
                task_id=f"{task.task_id}:wave{waves}",
                messages=messages,
                validator=_final_answer_validator(task),
                parser=_lenient_parse,
                budget=LoopBudget(
                    max_turns=task.max_turns_per_wave,
                    max_observation_chars=task.max_observation_chars,
                ),
            ),
            chat=chat,
            execute_tools=tracker,
            cancelled=cancelled,
            on_tool_turn=wave_trace.update,
            execution_key=tracker.execution_key,
            handler_failures=handler_failures,
        )
        total_usage["tokens"] += outcome.usage.total_tokens
        total_usage["duration_ms"] += outcome.usage.duration_ms
        if on_loop_exit is not None:
            on_loop_exit(outcome)
        if outcome.ok and outcome.value is not None:
            final_answer = outcome.value

        assertion_results, passed = _evaluate(task, evidence())
        finalize_note = ""
        if outcome.stall_kind == "handler_error":
            assertion_results.append({
                "id": "handler_error", "passed": False, "detail": outcome.last_error,
            })
            passed = False
            break
        if missing_input and outcome.ok and outcome.value is not None:
            input_gap = missing_input(outcome.value)
            if input_gap:
                assertion_results.append({
                    "id": "required_input", "passed": False, "detail": input_gap,
                })
                passed = False
                break
        if not passed and not is_cancelled():
            reused = reuse_accepted()
            if reused is not None:
                assertion_results, passed = reused, True
        if not passed and not is_cancelled():
            finalized = finalize()
            if finalized is not None:
                assertion_results, passed, source = finalized
                if passed:
                    adopted = source
                else:
                    finalize_note = (
                        f"（第 {source + 1} 次运行的结果曾全部通过验收，执行体收尾时把那份代码原样"
                        "复跑了一遍，复跑没能通过——下面是复跑的结果与代码）"
                    )
        if passed:
            break
        # A repeated preflight rejection already received concrete feedback.
        # Reopening that cycle with a generic "please run" prompt loses its cause.
        missing_execution = task.expects_metrics and tracker.runs == 0 and (
            outcome.ok or outcome.exit_reason == "schema_violation"
            or (outcome.exit_reason == "no_progress" and not tracker.preflight_error)
        )
        if is_cancelled() or (
            not outcome.ok and outcome.exit_reason != _TURNS_EXHAUSTED and not missing_execution
        ):
            break
        if tracker.exhausted or tracker.runs >= task.max_runs:
            break  # R2 运行预算已尽（§5.4）：收束为 failed 报告
        if missing_execution:
            if requested_missing_run:
                break  # A second narrative with no execution cannot yield measured results.
            requested_missing_run = True
        # Compare the entire wave, including intermediate reads and the failed
        # assertions. A different file, page or measurement must allow another try.
        measured = tracker.last_result
        measured_wave = bool(
            task.expects_metrics and tracker.wave_runs and measured is not None and measured.ok
            and extract_metrics(str(measured.output.get("stdout") or ""))
        )
        inspections_only = bool(tracker.wave_tools) and tracker.wave_tools.keys() <= INSPECTION_TOOLS
        if (tracker.preflight_error and not tracker.wave_runs
                and tracker.wave_tools.keys() <= INSPECTION_TOOLS | RUN_TOOL_NAMES):
            guard = missing_metrics
            mode = "preflight"
            failed_waves.reset()
        elif measured_wave or inspections_only:
            guard = failed_waves
            mode = "measurement" if measured_wave else "inspection"
            missing_metrics.reset()
        elif (task.expects_metrics and tracker.wave_runs and measured is not None
              and tracker.wave_tools.keys() <= INSPECTION_TOOLS | RUN_TOOL_NAMES
              and workspace_unchanged(measured)
              and all(workspace_unchanged(r.result) for r in tracker.history[-tracker.wave_runs:])):
            # Give failed scripts and missing metric lines the full inner-loop
            # tolerance. A changed workspace may be an intentional intermediate step.
            guard = missing_metrics
            mode = "missing_metrics"
            failed_waves.reset()
        else:
            guard = None
            failed_waves.reset()
            missing_metrics.reset()
        failure_detail = (
            run_failure_detail(measured) if measured is not None and not measured.ok else None
        )
        if guard is not None:
            # run_ok repeats the raw traceback. Its verified source echo was already
            # normalized in wave_trace, so do not hash that identical copy a second time.
            failed = []
            for item in assertion_results:
                if item["passed"]:
                    continue
                echoed = (
                    item["id"] == "run_ok" and item["detail"] == failure_detail
                    and tracker.last_progress_code != tracker.last_code
                )
                failed.append((item["id"], None if echoed else item["detail"]))
            wave_key = wave_trace.digest() + fingerprint(
                (tracker.last_progress_code, failed, finalize_note)
            )
            period = guard.observe(wave_key, mode)
            if period:
                if on_repair_stalled is not None:
                    on_repair_stalled(waves, period)
                break
        if task.repair_gaps is not None and tracker.wave_runs and (
            outcome.ok or (outcome.exit_reason == _TURNS_EXHAUSTED and measured_wave)
        ):
            gaps = task.repair_gaps(evidence())
            if gaps:
                unresolved = gaps | {f"assert:{a['id']}" for a in assertion_results if not a["passed"]}
                if any(old <= unresolved for old in prior_gaps):
                    break  # A repair repeated or worsened a known failure; keep its failing assertions.
                prior_gaps = [old for old in prior_gaps if not unresolved < old]
                prior_gaps.append(unresolved)
        notes = [finalize_note]
        if measured is not None and (tracker.wave_runs or finalize_note):
            if failure_detail:
                focus = failure_focus(measured, tracker.language, tracker.last_code)
                if not focus and not any(
                    not item["passed"] and item["detail"] == failure_detail
                    for item in assertion_results
                ):
                    focus = failure_detail[:320]
                notes.append(focus)
            elif task.expects_metrics and not measured_wave:
                notes.append(missing_metrics_reason(str(measured.output.get("stdout") or "")))
        if tracker.preflight_error:
            notes.insert(0, tracker.preflight_error)
        elif guard is missing_metrics and guard.nearing_limit():
            notes.append(
                "连续修复没有得到新指标。请先定位报错或缺失的字段，再用修正后的脚本"
                "计算并打印 OMM_METRICS_JSON。再次重复相同操作和结果将结束修复。"
            )
        if not outcome.ok and not tracker.preflight_error:
            notes.insert(0, _turns_exhausted_note(task, tracker.wave_runs, tracker.wave_tools))
        feedback = _feedback_from(
            assertion_results,
            tracker.last_code,
            "\n".join(note for note in notes if note),
            observation_chars=task.max_observation_chars,
        )

    if passed and adopted is not None and not is_cancelled():
        rewritten, problem = rewrite_narrative(adopted)
        if rewritten is not None:
            final_answer = rewritten
        if on_narrative_rewrite is not None:
            on_narrative_rewrite(adopted + 1, problem)

    if on_final_answer is not None and final_answer is not None:
        on_final_answer(dict(final_answer))

    if on_result_selected is not None and tracker.last_result is not None:
        on_result_selected(tracker.last_result)

    final_code_artifact = ""
    if publish_code is not None and tracker.last_code:
        final_code_artifact = publish_code(tracker.last_code)

    # Keep history for audit, and separately name the current versions. Deleted
    # leftovers remain historical artifacts but cannot become adopted evidence.
    entries = tracker._timeline
    if task.adopt_only_final_outputs:
        entries = [_run_writes(tracker.last_result)] if passed and tracker.last_result is not None else []
    if input_gap:
        entries = []
    adopted_refs = {}
    for entry in entries:
        seen = set()
        for ref in entry.artifacts:
            key = (ref.kind, _basename(ref.uri))
            if ref.artifact_id in tracker.artifact_names and key not in seen:
                adopted_refs[key] = ref
                seen.add(key)
    adopted_ids = [ref.artifact_id for ref in adopted_refs.values()]
    metrics_source = next(
        (
            ref.artifact_id
            for ref in reversed(list(adopted_refs.values()))
            if _basename(ref.uri) == "metrics.json"
        ),
        None,
    )

    if tracker.preflight_error and not tracker.runs:
        for item in assertion_results:
            if item["id"] == "run_ok" and not item["passed"]:
                item["detail"] += "。" + tracker.preflight_error
    report: dict[str, Any] = {
        "status": "passed" if passed else "failed",
        "attempts": waves,
        "final_code_artifact": final_code_artifact,
        "produced_artifacts": list(dict.fromkeys(tracker.artifact_ids)),
        "adopted_artifacts": adopted_ids,
        "metrics_source_artifact": metrics_source,
        "assertions": assertion_results,
        "seeds": dict(task.seeds),
        "env_fingerprint": {
            "runtime": str(env_fingerprint.get("runtime") or ""),
            "version": str(env_fingerprint.get("version") or ""),
            "deps_hash": str(env_fingerprint.get("deps_hash") or ""),
        },
        "usage": {
            "runs": tracker.runs,
            "tokens": total_usage["tokens"],
            "duration_ms": total_usage["duration_ms"],
        },
    }
    return report
