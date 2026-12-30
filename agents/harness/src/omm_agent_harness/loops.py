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
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from omm_agent_core.errors import ContextWindowExceeded, ErrorCode
from omm_agent_core.models import ToolResult

from .budget import LoopBudget
from .gateway import Message, Reply, ToolCall, Usage
from .progress import (
    RepetitionGuard,
    fingerprint,
    repeated_handler_error,
    tool_mode,
    tool_observation,
)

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
    # Read-only reviewers may spend a remaining turn on a verdict, never another tool.
    repeated_read_prompt: str = ""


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
    stall_kind: str | None = None
    stall_period: int = 0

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


TABLE_PAGE_NOTE = "此前已读取此片段，可按路径与位置复查。整表计算请使用脚本。"
_TABLE_HISTORY_CHARS = 8000


def _prefix_of_visible_table(page: Mapping[str, Any], message: Message) -> bool:
    """A smaller header probe should not evict a complete, unchanged review sample."""
    size, text = page.get("total_chars"), page.get("text")
    if (type(size) is not int or not isinstance(text, str)
            or size + len(text) > _TABLE_HISTORY_CHARS
            or not 0 < len(text) < size or page.get("truncated") is not True
            or type(page.get("next_offset")) is not int or page.get("next_offset") != len(text)):
        return False
    try:
        prior = json.loads(message.content)
    except ValueError:
        return False  # The model's original observation was itself truncated.
    return (
        isinstance(prior, dict) and prior.get("path") == page["path"]
        and prior.get("truncated") is False and prior.get("next_offset") is None
        and prior.get("total_chars") == size and prior.get("offset") == 0
        and isinstance(prior.get("text"), str) and len(prior["text"]) == size
        and prior["text"].startswith(text)
    )


def _remember_table_page(
    messages: list[Message], prior: dict[tuple[str, bool], _TablePage],
    call: ToolCall, result: ToolResult, *, review: bool,
) -> None:
    """Keep recent samples in context, with a header and reread location for older sheets."""
    page = result.output or {}
    if call.name != "ws_read" or not result.ok or not page.get("table_preview"):
        return
    path, offset = page.get("path"), page.get("offset")
    if not isinstance(path, str) or type(offset) is not int:
        return
    key = (path, offset == 0)
    if (review and offset == 0 and key in prior
            and _prefix_of_visible_table(page, messages[prior[key].index])):
        # Charge both observations against the existing four-page/8k budget.
        # The complete table keeps the header slot, the probe uses the other.
        complete = prior.pop(key)
        prior[key] = complete
        key = (path, False)
    previous = prior.pop(key, None)
    if previous:
        messages[previous.index] = previous.locator
    sample = str(page.get("text") or "")
    # Numeric workbook sheets can tokenize nearly one cell separator or digit per token.
    # Even fully read, short sheets should not accumulate as full prompt history.
    while prior and (
        len(prior) >= 4
        or sum(item.size for item in prior.values()) + len(sample) > _TABLE_HISTORY_CHARS
    ):
        oldest = prior.pop(next(iter(prior)))
        messages[oldest.index] = oldest.locator
    locator = {
        "path": path, "offset": offset, "next_offset": page.get("next_offset"),
        "note": TABLE_PAGE_NOTE,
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


class _ToolFailStreakTracker:
    """E332: the SAME tool failing M times in a row (across turns)."""

    def __init__(self, m: int) -> None:
        self._m = max(int(m), 1)
        self._tool: str | None = None
        self._streak = 0
        self.last_error: str | None = None

    def observe(self, results: Sequence[ToolCall], outcomes: Sequence[ToolResult]) -> bool:
        for call, outcome in zip(results, outcomes, strict=True):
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
    on_tool_turn: Callable[[bytes], None] | None = None,
    execution_key: Callable[[Sequence[ToolCall], Sequence[ToolResult]], bytes | None] | None = None,
    handler_failures: RepetitionGuard | None = None,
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
    no_progress = RepetitionGuard(budget.no_progress_k)
    fail_streak = _ToolFailStreakTracker(budget.tool_fail_m)

    llm_calls = 0
    repairs_used = 0
    turns = 0
    final_read_period = 0
    failed_read = False

    def outcome(
        status: str,
        exit_reason: str,
        *,
        value: dict[str, Any] | None = None,
        error_code: ErrorCode | None = None,
        last_error: str | None = None,
        stall_kind: str | None = None,
        stall_period: int = 0,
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
            stall_kind=stall_kind,
            stall_period=stall_period,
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
                if failed_read:
                    return outcome(
                        "exhausted", "tool_fail_streak",
                        error_code=ErrorCode.LOOP_TOOL_FAIL_STREAK,
                        last_error=fail_streak.last_error,
                    )
                if final_read_period:
                    return outcome(
                        "exhausted", "no_progress", error_code=ErrorCode.LOOP_NO_PROGRESS,
                        last_error="只读核查重复后仍请求工具，未提交终答",
                        stall_kind="tool", stall_period=final_read_period,
                    )
                # Snapshot inputs before an executor can normalize them in place.
                signature = fingerprint([(call.name, call.arguments) for call in reply.tool_calls])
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
                for call, result in zip(reply.tool_calls, results, strict=True):
                    _remember_table_page(
                        messages, table_pages, call, result, review=bool(task.repeated_read_prompt),
                    )
                    messages.append(
                        Message(
                            role="tool",
                            content=_observation_content(result, budget.max_observation_chars),
                            tool_call_id=call.id,
                        )
                    )
                if handler_failures is not None and (
                    problem := repeated_handler_error(handler_failures, reply.tool_calls, results)
                ):
                    return outcome(
                        "exhausted", "tool_fail_streak", error_code=ErrorCode.LOOP_TOOL_FAIL_STREAK,
                        last_error=problem, stall_kind="handler_error", stall_period=1,
                    )
                if execute_tools is not None and fail_streak.observe(reply.tool_calls, results):
                    if (task.repeated_read_prompt and turns < turn_limit
                            and all(call.name == "ws_read" for call in reply.tool_calls)):
                        failed_read = True
                        messages.append(Message(
                            role="user",
                            content="连续读取失败，无法读取的内容不能作为证据。"
                            "工具核查已结束，请仅根据已读记录提交终答 JSON，"
                            "缺少必要证据时必须指出，不得默认通过。",
                        ))
                        break
                    return outcome(
                        "exhausted",
                        "tool_fail_streak",
                        error_code=ErrorCode.LOOP_TOOL_FAIL_STREAK,
                        last_error=fail_streak.last_error,
                    )
                # The sandbox can attest to the actual executed inputs and raw results.
                # In particular, generated repair instructions contain a changing source hash.
                observed = execution_key(reply.tool_calls, results) if execution_key else None
                turn = observed or signature + tool_observation(reply.tool_calls, results)
                if on_tool_turn is not None:
                    on_tool_turn(turn)
                mode = "inspection" if observed else tool_mode(
                    reply.tool_calls, results, allow_runners=execution_key is None
                )
                period = no_progress.observe(turn, mode)
                if (
                    period and task.repeated_read_prompt and turns < turn_limit
                    and len(results) == len(reply.tool_calls)
                    and tool_mode(reply.tool_calls, results, allow_runners=False) == "inspection"
                ):
                    final_read_period = period
                    messages.append(Message(role="user", content=task.repeated_read_prompt))
                    break
                if period:
                    return outcome(
                        "exhausted",
                        "no_progress",
                        error_code=ErrorCode.LOOP_NO_PROGRESS,
                        last_error=f"每 {period} 轮重复相同的工具调用和结果，未获得新证据",
                        stall_kind="tool",
                        stall_period=period,
                    )
                if observed and turns < turn_limit and no_progress.nearing_limit():
                    messages.append(Message(
                        role="user",
                        content=(
                            "提交内容和反馈已重复，未获得新证据。已完成请直接给出终答。"
                            "否则请核对报错、数据字段和指标，修正后再运行。只改注释或排版没有帮助。"
                        ),
                    ))
                break  # tool round complete → next turn

            content = reply.content or ""
            problems: str | None = None
            value: Any = None
            answer = None
            # A one-shot task with just one repair cannot reach the default K=3.
            track_answer = budget.repairs + 1 >= budget.no_progress_k
            try:
                value = task.parser(content)
            except ValueError as exc:  # includes json.JSONDecodeError
                problems = f"not valid JSON: {exc}"
                if track_answer:
                    answer = fingerprint(("unparsed", content.strip()))
            if problems is None:
                # Validators can mutate the candidate. Compare the actual parsed submission.
                if track_answer:
                    answer = fingerprint(("parsed", value))
                issues = task.validator(value)
                if not issues:
                    if not isinstance(value, dict):
                        problems = "top-level output must be a JSON object"
                    else:
                        return outcome("done", "done", value=value)
                else:
                    problems = "; ".join(issues)

            if answer is None:
                no_progress.reset()
                period = 0
            else:
                period = no_progress.observe(answer, "invalid_answer")
            if period:
                return outcome(
                    "exhausted",
                    "no_progress",
                    error_code=ErrorCode.LOOP_NO_PROGRESS,
                    last_error="连续多轮输出重复的无效答案，判定无进展",
                    stall_kind="invalid_answer",
                    stall_period=period,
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
