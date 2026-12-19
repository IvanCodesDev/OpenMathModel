"""Inner loop engine (L-I, design §5.2): the generic tool-use turn loop.

One loop shape for every skill that needs multi-turn reasoning: chat → (tool
calls → observations → next turn | final answer → parse → validate → done or
single-repair retry). Every exit maps to exactly one row of the §5.3 table —
"stuck" is not a state this engine can produce.

Layering discipline (§4.1/§5.4): network retries live in the gateway below,
stage retries in the graph above; THIS layer owns structural repair (R1) and
the four loop budgets (max_turns / repairs / no-progress K / tool-fail M,
numbers from §4.7 via ``LoopBudget``). Run/node token ledgers are the budget
governor's job at the chat call site, not re-checked here.

Dependency shape: ``chat`` and ``execute_tools`` are injected callables, and
``LoopTask.parser``/``validator`` come from the caller (skills own their JSON
extraction and schema validation; harness must not import skills). This keeps
the engine testable with scripted replies — the E2 tests feed canned outputs
and assert the §5.3 mapping row by row.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from omm_agent_core.errors import ContextWindowExceeded, ErrorCode
from omm_agent_core.models import ToolResult

from .budget import LoopBudget
from .gateway import Message, Reply, ToolCall, Usage

__all__ = [
    "ChatFn",
    "LoopOutcome",
    "LoopTask",
    "ToolExecutor",
    "run_inner_loop",
]

#: One model turn: bound by the caller to a gateway + call budget so the loop
#: never touches provider config. ``tools`` is the only per-call variation.
ChatFn = Callable[[Sequence[Message]], Reply]

#: Executes one turn's tool calls (order-preserving, results align by index).
#: Recording/audit/tier enforcement live inside the executor (ToolBus).
ToolExecutor = Callable[[Sequence[ToolCall]], Sequence[ToolResult]]

#: Parses the final-answer text into a candidate value. Raise ``ValueError``
#: (or json.JSONDecodeError, a subclass) to signal "not parseable" — treated
#: exactly like a schema violation and fed to the repair ladder.
Parser = Callable[[str], Any]

#: Returns validation problems (empty list = valid). The single defense line:
#: response_format hints upstream are never trusted (§4.1).
Validator = Callable[[Any], list[str]]

#: Repair feedback caps, mirroring the fixed format discipline of D4
#: (``__repair_error`` + truncated ``__previous_output``).
_REPAIR_PREVIOUS_LIMIT = 2000
# A short diagnostic script does not replace the last full failure in context.
_LONG_SOURCE_CHARS = 2000


def _default_parser(raw: str) -> Any:
    return json.loads(raw)


@dataclass(frozen=True)
class LoopTask:
    """What one inner loop is asked to produce (D1.2 shape)."""

    task_id: str
    messages: tuple[Message, ...]  # assembled prompt (ContextAssembler output)
    validator: Validator
    parser: Parser = _default_parser
    budget: LoopBudget = field(default_factory=LoopBudget)


@dataclass(frozen=True)
class LoopOutcome:
    """Terminal report of one inner loop (D1.2 shape, §5.3 row encoded).

    ``status`` is the coarse disposition family; ``exit_reason`` names the
    §5.3 row; ``error_code`` is the stable code evals aggregate on.
    """

    status: str  # "done" | "invalid" | "exhausted" | "cancelled"
    exit_reason: str  # done|schema_violation|max_turns|no_progress|tool_fail_streak|cancelled
    value: dict[str, Any] | None
    error_code: str | None
    turns: int
    llm_calls: int
    repairs_used: int
    usage: Usage
    last_error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "done"


class _UsageTally:
    def __init__(self) -> None:
        self.prompt = 0
        self.completion = 0
        self.duration = 0

    def add(self, usage: Usage) -> None:
        self.prompt += usage.prompt_tokens
        self.completion += usage.completion_tokens
        self.duration += usage.duration_ms

    def total(self) -> Usage:
        return Usage(
            prompt_tokens=self.prompt,
            completion_tokens=self.completion,
            duration_ms=self.duration,
        )


def _tool_signature(calls: Sequence[ToolCall]) -> str:
    """Signature of one tool turn: (name, args_hash) tuples, order-sensitive."""
    canonical = json.dumps(
        [
            [call.name, hashlib.sha256(
                json.dumps(call.arguments, ensure_ascii=False, sort_keys=True, default=repr).encode("utf-8")
            ).hexdigest()]
            for call in calls
        ],
        ensure_ascii=False,
    )
    return "tools:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _answer_signature(content: str) -> str:
    return "answer:" + hashlib.sha256(content.encode("utf-8")).hexdigest()


def _truncate(text: str, limit: int | float) -> str:
    if len(text) <= limit:
        return text
    cut = int(limit)
    return text[:cut] + f"…（已截断 {len(text) - cut} 字符）"


def _observation_content(result: ToolResult, limit: int | float) -> str:
    """ToolResult → what the model sees next turn. Honest; oversized output is
    truncated with a marker unless the budget lifts the cap (``UNLIMITED``)."""
    if result.ok:
        body = json.dumps(result.output, ensure_ascii=False, default=repr)
        return _truncate(body, limit)
    detail = result.error or result.status
    return _truncate(f"工具执行失败（{result.status}）：{detail}", limit)


def _repair_message(problems: str, previous: str) -> Message:
    """Fixed repair-feedback format (D4): error list + truncated prior output."""
    return Message(
        role="user",
        content=(
            "你上一次的输出未通过结构校验，必须修复后重新输出完整结果。\n"
            f"__repair_error: {problems}\n"
            f"__previous_output: {_truncate(previous, _REPAIR_PREVIOUS_LIMIT)}\n"
            "只输出符合要求结构的 JSON，不要输出多余文本。"
        ),
    )


@dataclass(frozen=True)
class _TablePage:
    index: int
    locator: Message
    preview: Message
    size: int


def _remember_table_page(
    messages: list[Message], prior: dict[tuple[str, bool], _TablePage],
    call: ToolCall, result: ToolResult,
) -> None:
    """Keep recent samples in context, with a header and reread location for older sheets."""
    page = result.output or {}
    if call.name != "ws_read" or not result.ok or not page.get("table_preview"):
        return
    path, offset = page.get("path"), page.get("offset")
    if not isinstance(path, str) or not isinstance(offset, int):
        return
    key = (path, offset == 0)
    previous = prior.pop(key, None)
    if previous:
        messages[previous.index] = previous.locator
    sample = str(page.get("text") or "")
    # Numeric workbook sheets can tokenize nearly one cell separator or digit per token.
    # Even fully read, short sheets should not accumulate as full prompt history.
    while prior and (
        len(prior) >= 4 or sum(item.size for item in prior.values()) + len(sample) > 8000
    ):
        oldest = prior.pop(next(iter(prior)))
        messages[oldest.index] = oldest.locator
    locator = {
        "path": path, "offset": offset, "next_offset": page.get("next_offset"),
        "note": "此前已读取此片段，可按路径与位置复查。整表计算请使用脚本。",
    }
    if offset == 0:
        locator["first_line"] = sample.partition("\n")[0][:400]
    location = Message(role="tool", tool_call_id=call.id, content=json.dumps(locator, ensure_ascii=False))
    preview = dict(page)
    if len(sample) > 384:
        preview.update(text=sample[:384], next_offset=offset + 384, truncated=True)
    prior[key] = _TablePage(len(messages), location, Message(
        role="tool", tool_call_id=call.id, content=json.dumps(preview, ensure_ascii=False)), len(sample))


def _reduce_table_history(messages: list[Message], pages: dict[tuple[str, bool], _TablePage]) -> bool:
    last_assistant = next((i for i in range(len(messages) - 1, -1, -1)
                           if messages[i].role == "assistant"), -1)
    shortened = False
    for key, page in list(pages.items()):
        recent = page.index > last_assistant
        if recent and page.size <= 1024:
            continue
        replacement = page.preview if recent else page.locator
        if len(replacement.content) < len(messages[page.index].content):
            messages[page.index] = replacement
            del pages[key]
            shortened = True
    return shortened


def _superseded_source(content: str, source: str) -> Message | None:
    """Shorten a prior script without removing the surrounding model explanation."""
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    marker = f"[旧版源码已由后续完整脚本替代，SHA-256 {digest}]"
    for body in (source, json.dumps(source, ensure_ascii=False)[1:-1], json.dumps(source)[1:-1]):
        if body in content:
            return Message(role="assistant", content=content.replace(body, marker, 1))
    return None


def _unfinished_python_source(content: str) -> bool:
    source = content.lstrip()
    if source.startswith("```python"):
        return (source.partition("\n")[0].rstrip() == "```python"
                and not any(line.strip() == "```" for line in source.splitlines()))
    if source.startswith("{"):
        try:
            json.loads(source)
        except json.JSONDecodeError as exc:
            if exc.msg.startswith("Unterminated string"):
                try:
                    stub = json.loads(source[:exc.pos] + 'null}}')
                except ValueError:
                    return False
                args = stub.get("arguments")
                return stub.get("tool") == "python_run" and isinstance(args, dict) and "code" in args and args["code"] is None
    return False


class _NoProgressTracker:
    """E331: repeated calls/answers or identical workspace inspection cycles."""

    def __init__(self, k: int) -> None:
        self._k = max(int(k), 1)
        self._last: str | None = None
        self._streak = 0
        self._recent: list[tuple[str, str, bytes]] = []

    def workspace_cycle(self, signature: str, calls: Sequence[ToolCall], results: Sequence[ToolResult]) -> bool:
        # A run interleaved with reads never trips the consecutive-call guard.
        # Require identical observations too. A changed page, metric, artifact
        # or script is progress. Never infer a cycle across a write or failure.
        if (len(calls) != 1 or len(results) != 1 or not results[0].ok
                or calls[0].name not in {"ws_read", "ws_list", "python_run", "code_run"}):
            self._recent.clear()
            return False
        name = calls[0].name
        result = results[0]
        output = dict(result.output or {})
        if name in {"python_run", "code_run"}:
            output.pop("run_budget", None)
            output.pop("process_resources", None)
        artifacts = [(ref.uri, ref.sha256) for ref in result.artifacts]
        data = json.dumps([output, artifacts], sort_keys=True, ensure_ascii=False, default=repr)
        self._recent.append((name, signature, hashlib.sha256(data.encode()).digest()))
        # Keep only digests, bounded even for unlimited sandbox waves.
        del self._recent[:-8 * self._k]
        for width in range(2, len(self._recent) // self._k + 1):
            block = self._recent[-width:]
            if (any(tool in {"ws_read", "ws_list"} for tool, _, _ in block)
                    and self._recent[-width * self._k:] == block * self._k):
                return True
        return False

    def observe(self, signature: str) -> bool:
        if signature.startswith("answer:"):
            self._recent.clear()
        if signature == self._last:
            self._streak += 1
        else:
            self._last = signature
            self._streak = 1
        return self._streak >= self._k


class _ToolFailStreakTracker:
    """E332: the SAME tool failing M times in a row (across turns)."""

    def __init__(self, m: int) -> None:
        self._m = max(int(m), 1)
        self._tool: str | None = None
        self._streak = 0
        self.last_error: str | None = None

    def observe(self, results: Sequence[ToolCall], outcomes: Sequence[ToolResult]) -> bool:
        for call, outcome in zip(results, outcomes):
            if outcome.ok:
                self._tool = None
                self._streak = 0
                continue
            if call.name == self._tool:
                self._streak += 1
            else:
                self._tool = call.name
                self._streak = 1
            self.last_error = f"{call.name}: {outcome.error or outcome.status}"
            if self._streak >= self._m:
                return True
        return False


def run_inner_loop(
    task: LoopTask,
    *,
    chat: ChatFn,
    execute_tools: ToolExecutor | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> LoopOutcome:
    """Drive one inner loop to a §5.3 exit. Never raises for model behavior.

    Turn semantics (§4.7 loop row): a TURN is one forward attempt — a tool
    round or a fresh final answer. The single R1 repair retries WITHIN the
    same turn (budget.repairs is its own allowance), so the "single-shot"
    profile ``max_turns=1, repairs=1`` reproduces today's LlmSkillNode
    behavior exactly: one normal try plus one repair try.
    """
    budget = task.budget
    messages: list[Message] = list(task.messages)
    table_pages: dict[tuple[str, bool], _TablePage] = {}
    # Keep distinct successful implementations available for comparison. A failed
    # submission or an exact duplicate can be shortened once its successor is visible.
    prior_sources: dict[str, tuple[int, Message, str | None]] = {}
    tally = _UsageTally()
    no_progress = _NoProgressTracker(budget.no_progress_k)
    fail_streak = _ToolFailStreakTracker(budget.tool_fail_m)

    llm_calls = 0
    repairs_used = 0
    turns = 0

    def outcome(
        status: str,
        exit_reason: str,
        *,
        value: dict[str, Any] | None = None,
        error_code: ErrorCode | None = None,
        last_error: str | None = None,
    ) -> LoopOutcome:
        return LoopOutcome(
            status=status,
            exit_reason=exit_reason,
            value=value,
            error_code=error_code.value if error_code else None,
            turns=turns,
            llm_calls=llm_calls,
            repairs_used=repairs_used,
            usage=tally.total(),
            last_error=last_error,
        )

    turn_limit = max(budget.max_turns, 1)  # UNLIMITED (inf) keeps going until an exit row
    while turns < turn_limit:
        turns += 1
        # Repair retries stay inside this while: same turn, extra chat calls.
        while True:
            if cancelled is not None and cancelled():
                return outcome("cancelled", "cancelled")

            try:
                reply = chat(messages)
            except ContextWindowExceeded:
                # Retry only after a concrete reduction in rereadable table text.
                if not _reduce_table_history(messages, table_pages):
                    raise
                llm_calls += 1
                continue
            llm_calls += 1
            tally.add(reply.usage)

            if reply.tool_calls:
                signature = _tool_signature(reply.tool_calls)
                messages.append(
                    Message(role="assistant", content=reply.content or "")
                )
                if execute_tools is None:
                    # Model requested tools in a tool-less task: feed the
                    # refusal back as observations; budgets bound the damage.
                    results: Sequence[ToolResult] = tuple(
                        ToolResult(status="failed", error="本任务没有可用工具，请直接给出最终 JSON 输出")
                        for _ in reply.tool_calls
                    )
                else:
                    results = execute_tools(reply.tool_calls)
                if len(reply.tool_calls) == len(results) == 1:
                    submitted = reply.tool_calls[0]
                    source = submitted.arguments.get("code")
                    if (submitted.name in {"python_run", "code_run"}
                            and isinstance(source, str) and len(source) >= _LONG_SOURCE_CHARS):
                        language = str(submitted.arguments.get("language") or "python")
                        summary = _superseded_source(reply.content or "", source)
                        if summary is not None:
                            previous = prior_sources.get(language)
                            if previous is not None:
                                index, old_summary, successful_source = previous
                                if successful_source is None or (results[0].ok and successful_source == source):
                                    messages[index] = old_summary
                            prior_sources[language] = len(messages) - 1, summary, source if results[0].ok else None
                for call, result in zip(reply.tool_calls, results):
                    _remember_table_page(messages, table_pages, call, result)
                    messages.append(
                        Message(
                            role="tool",
                            content=_observation_content(result, budget.max_observation_chars),
                            tool_call_id=call.id,
                        )
                    )
                if execute_tools is not None and fail_streak.observe(reply.tool_calls, results):
                    return outcome(
                        "exhausted",
                        "tool_fail_streak",
                        error_code=ErrorCode.LOOP_TOOL_FAIL_STREAK,
                        last_error=fail_streak.last_error,
                    )
                if no_progress.observe(signature) or no_progress.workspace_cycle(signature, reply.tool_calls, results):
                    return outcome(
                        "exhausted",
                        "no_progress",
                        error_code=ErrorCode.LOOP_NO_PROGRESS,
                        last_error="连续多轮重复相同的工具调用，判定无进展",
                    )
                break  # tool round complete → next turn

            content = reply.content or ""
            problems: str | None = None
            value: Any = None
            try:
                value = task.parser(content)
            except ValueError as exc:  # includes json.JSONDecodeError
                problems = f"not valid JSON: {exc}"
            if problems is None:
                issues = task.validator(value)
                if not issues:
                    if not isinstance(value, dict):
                        problems = "top-level output must be a JSON object"
                    else:
                        return outcome("done", "done", value=value)
                else:
                    problems = "; ".join(issues)

            if no_progress.observe(_answer_signature(content)):
                return outcome(
                    "exhausted",
                    "no_progress",
                    error_code=ErrorCode.LOOP_NO_PROGRESS,
                    last_error="连续多轮输出完全相同且未通过校验，判定无进展",
                )
            if repairs_used < budget.repairs:
                repairs_used += 1
                if len(content) > 2 * _REPAIR_PREVIOUS_LIMIT and _unfinished_python_source(content):
                    # An unfinished fenced file was never submitted to a runner.
                    # Retain both ends for diagnosis without filling the next request.
                    edge = _REPAIR_PREVIOUS_LIMIT // 2
                    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
                    content = (f"[未执行的未闭合 Python 源码，{len(content)} 字符，SHA-256 {digest}]\n"
                               + content[:edge] + "\n[…]\n" + content[-edge:])
                messages.append(Message(role="assistant", content=content))
                messages.append(_repair_message(problems, content))
                continue  # same turn, repair retry
            return outcome(
                "invalid",
                "schema_violation",
                error_code=ErrorCode.LLM_SCHEMA_VIOLATION,
                last_error=problems,
            )

    return outcome(
        "exhausted",
        "max_turns",
        error_code=ErrorCode.BUDGET_LOOP,
        last_error=f"内环达到 max_turns={budget.max_turns} 仍未产出合法终答",
    )
