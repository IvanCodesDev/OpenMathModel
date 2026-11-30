"""五类页面正文投影读取端点：数据准备/建模方案/实验与验证/论文编辑/最终成果。

正文来自 ``run_domain_events`` 的 STEP_SUCCEEDED 输出（六阶段真实节点的最新
成功产出），只读、不改变运行状态；鉴权与 GET /v1/task-runs/{run_id} 一致
（按运行归属校验，非本人或不存在一律 404）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..api_models import StageOutputs, StageOutputVersion
from ..db import get_session
from ..deps import AuthContext, get_auth_context
from ..evidence_recovery import output_hash
from ..errors import NotFoundError
from ..orm import StageOutputRow
from ..stage_outputs import StageState, build_stage_outputs, problem_frame
from .task_runs import get_owned_run

router = APIRouter(prefix="/v1/task-runs", tags=["stage-outputs"])


@router.get("/{run_id}/stage-outputs", response_model=StageOutputs)
def get_stage_outputs(
    run_id: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> StageOutputs:
    run = get_owned_run(session, ctx, run_id)
    return build_stage_outputs(session, run, request.app.state.blobs)


@router.get("/{run_id}/stage-outputs/{node}", response_model=StageOutputVersion, response_model_exclude_unset=True)
def get_stage_output_version(
    run_id: str, node: str, version: int = Query(ge=1),
    lane_id: str | None = Query(default=None, min_length=1),
    ctx: AuthContext = Depends(get_auth_context), session: Session = Depends(get_session),
) -> StageOutputVersion:
    get_owned_run(session, ctx, run_id)
    row = session.scalar(select(StageOutputRow).where(
        StageOutputRow.run_id == run_id, StageOutputRow.node == node, StageOutputRow.version == version,
    ))
    if row is None:
        raise NotFoundError("该阶段输出版本不存在")
    if lane_id is not None:
        branches = row.content.get("lane_outputs") or {}
        if lane_id not in branches:
            raise NotFoundError("该阶段版本没有此子问题")
        content = branches[lane_id]
        return StageOutputVersion(run_id=run_id, node=node, version=row.version, schema_id=row.schema_id,
                                  lane_id=lane_id, content=content, content_hash=output_hash(content))
    frame = None
    if node == "PROBLEM_ANALYSIS":
        state = StageState()
        state.outputs, state.at = row.content, row.created_at
        frame = problem_frame(run_id, state)
    return StageOutputVersion(run_id=run_id, node=node, version=row.version, schema_id=row.schema_id,
                              content_hash=row.content_hash, content=row.content, problem_frame=frame)
