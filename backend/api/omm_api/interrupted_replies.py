"""Recover a streamed draft only inside the interrupted step that produced it."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from omm_agent_core import INTERRUPTED_STEP_ERROR, NodeContext, TaskState
from omm_contracts import AgentEventType, StepRunStatus
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from .orm import AgentEventRow, StepRunRow

_PAPER = ("paper_finalize.default", "paper_finalize.calculation", "paper_chapter_review.default")
_PROPOSER = "model_planning.proposer"
_REDUCE = "model_planning.reduce"
_MAX_TEXT = 64_000
_MAX_EVENTS = 2048
_LOG = AgentEventType.run_log.value
_BOUNDARIES = (
    AgentEventType.step_started.value, AgentEventType.step_failed.value,
    AgentEventType.step_succeeded.value,
)
_CALL_EVENTS = (
    "llm_call", "llm_error", "llm_call_failed", "llm_delta", "llm_call_started",
    "validation_draft", "preparation_draft", "planning_reply",
    "paper_reply", "paper_published", "paper_outline", "paper_section",
)
Reader = Callable[[NodeContext, str, str], dict[str, str] | None]


def _read_text(
    session: Session, run_id: str, at: int, prompt: str, prompt_hash: str,
) -> str | None:
    # Never join across attempts, other calls or chapter checkpoints. Only
    # text chunks belong to the JSON answer, not the reasoning channel.
    query = (
        select(AgentEventRow.type, AgentEventRow.payload)
        .where(
            AgentEventRow.run_id == run_id, AgentEventRow.sequence < at,
            or_(
                AgentEventRow.type.in_(_BOUNDARIES),
                and_(AgentEventRow.type == _LOG,
                     AgentEventRow.payload["kind"].as_string().in_(_CALL_EVENTS)),
            ),
        )
        .order_by(AgentEventRow.sequence.desc()).limit(_MAX_EVENTS)
        .execution_options(yield_per=32)
    )
    chunks: list[str] = []
    size = 0
    attempt = None
    with session.execute(query) as events:
        for kind, event in events:
            if (kind != _LOG or event.get("prompt_id") != prompt
                    or event.get("lane_id") is not None):
                return None
            if prompt == _PROPOSER:
                # Proposers may interleave even between the end of a call
                # and its marker. Never guess which view an old chunk was for.
                sibling = event.get("prompt_hash")
                if not isinstance(sibling, str) or len(sibling) != 64:
                    return None
                if sibling != prompt_hash:
                    continue
            if attempt is None:
                attempt = event.get("transport_attempt")
                if (event.get("kind") != "llm_call" or event.get("prompt_hash") != prompt_hash
                        or event.get("repair") is not False or type(attempt) is not int
                        or event.get("answer_from_reasoning") or attempt <= 0):
                    return None
                continue
            if event.get("kind") == "llm_call_started":
                if (not chunks or event.get("repair") is not False
                        or type(event.get("transport_attempt")) is not int
                        or event["transport_attempt"] != attempt):
                    return None
                return "".join(reversed(chunks))
            if (event.get("kind") != "llm_delta"
                    or event.get("channel") not in ("text", "reasoning")):
                return None
            if event["channel"] == "text":
                text = event.get("text")
                if not isinstance(text, str) or size + len(text) > _MAX_TEXT:
                    return None
                chunks.append(text)
                size += len(text)
    return None


def _read_draft(
    session: Session, ctx: NodeContext, at: int, marker: dict[str, Any], prompt: str,
    prompt_hash: str,
) -> dict[str, str] | None:
    earlier = marker.get("attempt")
    if (marker.get("lane_id") is not None or not isinstance(marker.get("step_id"), str)
            or not isinstance(marker.get("output_hash"), str)
            or type(earlier) is not int or not 1 <= earlier < ctx.attempt):
        return None
    prior = session.get(StepRunRow, marker["step_id"])
    if (not prior or prior.run_id != ctx.run_id or prior.node != ctx.state.value
            or prior.attempt != earlier or prior.status != StepRunStatus.FAILED.value
            or prior.detail != INTERRUPTED_STEP_ERROR):
        return None
    text = _read_text(session, ctx.run_id, at, prompt, prompt_hash)
    return {"text": text, "output_hash": marker["output_hash"]} if text else None


def _latest_draft_reader(
    session: Session, run_id: str, state: TaskState, kind: str, prompt: str,
) -> Reader:
    """Consider only the newest draft, never search backwards past a changed input."""
    def read(ctx: NodeContext, inputs_hash: str, prompt_hash: str) -> dict[str, str] | None:
        if (ctx.run_id != run_id or ctx.state != state
                or not ctx.restarting_after_interruption or ctx.attempt < 2):
            return None
        found = session.execute(
            select(AgentEventRow.sequence, AgentEventRow.payload)
            .where(AgentEventRow.run_id == run_id, AgentEventRow.type == _LOG,
                   AgentEventRow.payload["kind"].as_string() == kind)
            .order_by(AgentEventRow.sequence.desc()).limit(1)
        ).first()
        if found is None or found[1].get("inputs_hash") != inputs_hash:
            return None
        return _read_draft(session, ctx, found[0], found[1], prompt, prompt_hash)

    return read


def preparation_draft_reader(session: Session, run_id: str) -> Reader:
    return _latest_draft_reader(
        session, run_id, TaskState.DATA_PREPARATION, "preparation_draft",
        "data_preparation.default",
    )


def validation_draft_reader(session: Session, run_id: str) -> Reader:
    return _latest_draft_reader(
        session, run_id, TaskState.VALIDATING, "validation_draft", "validating.default",
    )


def planning_reply_reader(
    session: Session, run_id: str, lock: AbstractContextManager[Any],
) -> Callable[[NodeContext, str, str, str], dict[str, str] | None]:
    """Read only the latest checkpoint for a specific planning role."""
    def read(
        ctx: NodeContext, inputs_hash: str, prompt_hash: str, role: str,
    ) -> dict[str, str] | None:
        if (ctx.run_id != run_id or ctx.state != TaskState.MODEL_PLANNING
                or not ctx.restarting_after_interruption or ctx.attempt < 2 or not role):
            return None
        prompt = _REDUCE if role == "reduce" else _PROPOSER
        # The fan-out shares the engine session with its progress writers.
        with lock:
            found = session.execute(
                select(AgentEventRow.sequence, AgentEventRow.payload)
                .where(AgentEventRow.run_id == run_id, AgentEventRow.type == _LOG,
                       AgentEventRow.payload["kind"].as_string() == "planning_reply",
                       AgentEventRow.payload["role"].as_string() == role)
                .order_by(AgentEventRow.sequence.desc()).limit(1)
            ).first()
            if (found is None or found[1].get("inputs_hash") != inputs_hash
                    or found[1].get("prompt_id") != prompt
                    or found[1].get("prompt_hash") != prompt_hash):
                return None
            return _read_draft(session, ctx, found[0], found[1], prompt, prompt_hash)

    return read


def paper_reply_reader(session: Session, run_id: str) -> Reader:
    """Index only digest markers after the latest manuscript boundary.

    Re-read each matching reply independently. A new outline, chapter or
    publication invalidates the earlier batch. Never restore a whole-paper
    decision, model repair, table window or publication from this index.
    """
    current = ""
    index: dict[str, tuple[int, dict[str, Any]]] = {}

    def read(ctx: NodeContext, inputs_hash: str, prompt_hash: str) -> dict[str, str] | None:
        nonlocal current
        if (ctx.run_id != run_id or ctx.state != TaskState.PAPER_WRITING
                or not ctx.restarting_after_interruption or ctx.attempt < 2):
            return None
        if current != ctx.step_id:
            index.clear()
            query = (
                select(AgentEventRow.sequence, AgentEventRow.payload)
                .where(AgentEventRow.run_id == run_id, AgentEventRow.type == _LOG,
                       AgentEventRow.payload["kind"].as_string().in_((
                           "paper_reply", "paper_section", "paper_outline", "paper_published",
                       )))
                .order_by(AgentEventRow.sequence.desc()).limit(256)
                .execution_options(yield_per=16)
            )
            with session.execute(query) as rows:
                for sequence, marker in rows:
                    if marker["kind"] != "paper_reply":
                        break
                    key = marker.get("inputs_hash")
                    if isinstance(key, str):
                        index.setdefault(key, (sequence, marker))
            current = ctx.step_id
        found = index.get(inputs_hash)
        if found is None:
            return None
        at, marker = found
        prompt = marker.get("prompt_id")
        if prompt not in _PAPER:
            return None
        return _read_draft(session, ctx, at, marker, prompt, prompt_hash)

    return read
