from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from omm_contracts import TERMINAL_TASK_RUN_STATUSES

from ..api_models import AgentEventList
from ..db import Database, get_session
from ..deps import AuthContext, get_auth_context
from ..events import list_events
from ..orm import TaskRunRow
from ..serialize import agent_event_to_contract
from .task_runs import get_owned_run

router = APIRouter(prefix="/v1/task-runs", tags=["events"])

_TERMINAL = frozenset(t.value for t in TERMINAL_TASK_RUN_STATUSES)
_BATCH_SIZE = 200
# AgentEventRow.sequence 是 SQL Integer。超大游标等同于已读到可存储的末尾。
_MAX_CURSOR = 2**31 - 1


@router.get("/{run_id}/events/history", response_model=AgentEventList)
def list_run_events(
    run_id: str,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=500, ge=1, le=1000),
) -> AgentEventList:
    get_owned_run(session, ctx, run_id)
    rows = list_events(session, run_id, after=min(after, _MAX_CURSOR), limit=limit)
    return AgentEventList(items=[agent_event_to_contract(r) for r in rows])


def _read_batch(db: Database, run_id: str, after: int) -> tuple[list[tuple[int, str]], bool]:
    # 先看状态再查事件，避免两次读之间恰好完成时漏发最后一批事件。
    # 在会话内完成序列化，等待网络或下一轮轮询时不占用数据库连接。
    with db.session_factory() as session:
        run = session.get(TaskRunRow, run_id)
        if run is None:
            return [], True
        rows = list_events(session, run_id, after=after, limit=_BATCH_SIZE)
        frames = [
            (row.sequence, f"id: {row.sequence}\nevent: {row.type}\n"
             f"data: {agent_event_to_contract(row).model_dump_json()}\n\n")
            for row in rows
        ]
        return frames, run.status in _TERMINAL


async def _sse_stream(
    db: Database,
    run_id: str,
    after: int,
    poll_seconds: float,
    heartbeat_seconds: float,
) -> AsyncIterator[str]:
    """分批补齐历史，空闲时异步等待，让断开连接的订阅能立即取消。"""
    last_sequence = after
    last_emit = time.monotonic()
    while True:
        frames, terminal = await run_in_threadpool(_read_batch, db, run_id, last_sequence)
        for last_sequence, frame in frames:
            yield frame
            last_emit = time.monotonic()
        if terminal and not frames:
            yield "event: stream.end\ndata: {\"reason\": \"run_terminal\"}\n\n"
            return
        if terminal or len(frames) == _BATCH_SIZE:
            continue
        if time.monotonic() - last_emit >= heartbeat_seconds:
            yield ": ping\n\n"
            last_emit = time.monotonic()
        await asyncio.sleep(poll_seconds)


@router.get("/{run_id}/events")
def stream_run_events(
    run_id: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
    after: Optional[int] = Query(default=None, ge=0),
) -> StreamingResponse:
    # EventSource 无法带自定义头，但同源 Cookie 会自动携带，鉴权语义与其他接口一致
    get_owned_run(session, ctx, run_id)
    # 认证和归属检查共享请求会话，流式响应结束前释放本次只读事务。
    session.close()

    # Last-Event-ID 头优先级低于显式 after 参数
    if after is None:
        header = request.headers.get("last-event-id")
        try:
            after = max(0, int(header)) if header else 0
        except ValueError:
            after = 0

    settings = request.app.state.settings
    return StreamingResponse(
        _sse_stream(
            request.app.state.db,
            run_id,
            min(after, _MAX_CURSOR),
            settings.sse_poll_seconds,
            settings.sse_heartbeat_seconds,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
