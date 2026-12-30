from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from omm_agent_skills.experiment_study import study_plan
from omm_contracts import (
    CreateTaskRunInput,
    TaskRun,
    TaskRunActionInput,
    TaskRunStatus,
    TERMINAL_TASK_RUN_STATUSES,
)

from ..actions import execute_action
from ..api_models import (
    ApprovalList,
    RunNote,
    RunNoteInput,
    RunRevision,
    RunRevisionInput,
    StepRunList,
    TaskRunList,
)
from ..config import DEFAULT_MAX_CONCURRENT_RUNS
from ..db import get_session
from ..deps import AuthContext, get_auth_context
from ..device_defaults import default_experiment_device
from ..engine_glue import accept_revision, create_run_events
from ..errors import ApiError, NotFoundError
from ..idempotency import with_idempotency
from ..ids import new_id
from ..orm import ApprovalRequestRow, ProjectRow, StepRunRow, TaskRunRow
from ..run_control import record_run_note
from ..serialize import (
    approval_to_contract,
    iso_z,
    step_run_to_contract,
    task_run_to_contract,
    utcnow,
)
from ..template_inputs import pin_template
from ..workflow import NODE_CREATED

router = APIRouter(prefix="/v1/task-runs", tags=["task-runs"])


def get_owned_run(session: Session, ctx: AuthContext, run_id: str) -> TaskRunRow:
    """按归属取运行（经项目 owner 校验）；不存在或非本人一律 404。"""
    row = session.execute(
        select(TaskRunRow)
        .join(ProjectRow, ProjectRow.id == TaskRunRow.project_id)
        .where(TaskRunRow.id == run_id, ProjectRow.owner == ctx.user.id)
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(f"任务运行不存在：{run_id}")
    return row


@router.post("", response_model=TaskRun, status_code=201)
def create_task_run(
    payload: CreateTaskRunInput,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_session),
) -> JSONResponse:
    def _create(session: Session) -> dict[str, Any]:
        project = session.get(ProjectRow, payload.project_id)
        if project is None or project.owner != ctx.user.id:
            raise NotFoundError(f"项目不存在：{payload.project_id}")

        # 高级设置「最大并发任务」：默认不限，用户或部署设了上限才校验。只数排队中和
        # 执行中的——等待审批与已暂停的任务停在人身上、不占执行资源，不该挡住用户开新任务。
        limit = ctx.user.max_concurrent_runs or DEFAULT_MAX_CONCURRENT_RUNS
        if limit is not None:
            active = session.execute(
                select(func.count())
                .select_from(TaskRunRow)
                .join(ProjectRow, ProjectRow.id == TaskRunRow.project_id)
                .where(
                    ProjectRow.owner == ctx.user.id,
                    TaskRunRow.status.in_(
                        [TaskRunStatus.QUEUED.value, TaskRunStatus.RUNNING.value]
                    ),
                )
            ).scalar_one()
            if active >= limit:
                raise ApiError(
                    409,
                    "CONCURRENCY_LIMIT",
                    f"已有 {active} 个任务在排队或执行中，达到并发上限（{limit} 个）；"
                    "请等待现有任务完成，或在设置中心「高级设置」把最大并发任务调高或改成不限。",
                )

        params = payload.params
        if params and "method_template" in params:
            snapshot = pin_template(
                session, request.app.state.blobs, ctx.user.id, project.id, params,
            )
            params = {**params, "method_template": snapshot}
        if "device_first_run" not in (params or {}):
            default = default_experiment_device(session, ctx.user.id)
            if default:
                target: dict[str, str | bool] = {"device_id": default.device_id}
                if default.requires_cuda:
                    target["requires_cuda"] = True
                params = {**(params or {}), "device_first_run": target}
        elif params["device_first_run"] is False:
            # Resolve the preference once, so future account changes cannot reroute the run.
            params = {key: value for key, value in params.items() if key != "device_first_run"}
        if params and "experiment_study" in params:
            if "device_first_run" in params:
                raise ApiError(422, "INVALID_EXPERIMENT_STUDY", "自动参数实验需要本地 Python 沙盒，请设置 device_first_run=false")
            try:
                params = {**params, "experiment_study": study_plan(params["experiment_study"])}
            except ValueError as exc:
                raise ApiError(422, "INVALID_EXPERIMENT_STUDY", str(exc)) from exc
        if params and "device_replay" in params:
            replay = params["device_replay"]
            if not isinstance(replay, bool) and replay != "cuda":
                raise ApiError(422, "INVALID_DEVICE_REPLAY", 'device_replay 必须是布尔值或 "cuda"')
        if request.app.state.settings.device_replay_default and "device_replay" not in (params or {}):
            params = {**(params or {}), "device_replay": True}
        now = utcnow()
        row = TaskRunRow(
            id=new_id("run"),
            project_id=payload.project_id,
            goal=payload.goal,
            workflow_version=payload.workflow_version,
            status=TaskRunStatus.QUEUED.value,
            current_node=NODE_CREATED,
            auto_start=payload.auto_start,
            budget=payload.budget.model_dump(exclude_none=True) if payload.budget else None,
            params=params,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        # 播种领域事件日志（RUN_CREATED），v1 run.created 事件由投影产生
        create_run_events(session, row, goal=payload.goal, auto_start=payload.auto_start)
        session.flush()
        return task_run_to_contract(row).model_dump(mode="json")

    status_code, body = with_idempotency(
        db,
        request.headers.get("Idempotency-Key"),
        {"op": "create_task_run", "body": payload.model_dump(mode="json")},
        _create,
        owner=ctx.user.id,
        status_code=201,
    )
    return JSONResponse(status_code=status_code, content=body)


@router.get("", response_model=TaskRunList)
def list_task_runs(
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
    project_id: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> TaskRunList:
    conditions = [ProjectRow.owner == ctx.user.id]
    if project_id:
        conditions.append(TaskRunRow.project_id == project_id)
    if status:
        conditions.append(TaskRunRow.status == status)
    total = session.execute(
        select(func.count())
        .select_from(TaskRunRow)
        .join(ProjectRow, ProjectRow.id == TaskRunRow.project_id)
        .where(*conditions)
    ).scalar_one()
    rows = session.execute(
        select(TaskRunRow)
        .join(ProjectRow, ProjectRow.id == TaskRunRow.project_id)
        .where(*conditions)
        .order_by(TaskRunRow.created_at.desc())
        .limit(limit)
        .offset(offset)
    ).scalars()
    return TaskRunList(items=[task_run_to_contract(r) for r in rows], total=total)


@router.get("/{run_id}", response_model=TaskRun)
def get_task_run(
    run_id: str,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> TaskRun:
    return task_run_to_contract(get_owned_run(session, ctx, run_id))


@router.get("/{run_id}/steps", response_model=StepRunList)
def list_task_run_steps(
    run_id: str,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> StepRunList:
    get_owned_run(session, ctx, run_id)
    rows = session.execute(
        select(StepRunRow)
        .where(StepRunRow.run_id == run_id)
        .order_by(StepRunRow.created_at.asc(), StepRunRow.id.asc())
    ).scalars()
    return StepRunList(items=[step_run_to_contract(r) for r in rows])


@router.get("/{run_id}/approvals", response_model=ApprovalList)
def list_task_run_approvals(
    run_id: str,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> ApprovalList:
    get_owned_run(session, ctx, run_id)
    rows = session.execute(
        select(ApprovalRequestRow)
        .where(ApprovalRequestRow.run_id == run_id)
        .order_by(ApprovalRequestRow.requested_at.asc())
    ).scalars()
    return ApprovalList(items=[approval_to_contract(r) for r in rows])


_TERMINAL_STATUSES = frozenset(status.value for status in TERMINAL_TASK_RUN_STATUSES)


@router.post("/{run_id}/notes", response_model=RunNote, status_code=201)
def post_run_note(
    run_id: str,
    payload: RunNoteInput,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> RunNote:
    """运行中追加补充要求（§11.3 方案 A）：落行 + run.log 回执，不打断当前执行。

    备注在下一次节点执行时注入提示词（EngineLlmPort 构建时读取本表）；scope
    指向已完成阶段时回执附带回退引导。本端点只落备注、不触发动作；对话里
    的「重试 / 重做」由托管轮的控制步骤识别并执行（ADR-0018，run_control）。
    """
    run = get_owned_run(session, ctx, run_id)
    if run.status in _TERMINAL_STATUSES:
        raise ApiError(409, "RUN_FINISHED", "运行已结束，无法追加补充要求；请在新任务中提出")
    text = payload.text.strip()
    if not text:
        raise ApiError(422, "EMPTY_TEXT", "补充要求不能为空")

    note = record_run_note(session, run, text, payload.scope)
    return RunNote(
        id=note.id,
        run_id=run.id,
        text=text,
        scope=payload.scope,
        created_at=iso_z(note.created_at),
    )


@router.post("/{run_id}/revisions", response_model=RunRevision, status_code=201)
def post_run_revision(
    run_id: str,
    payload: RunRevisionInput,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> RunRevision:
    """对已完成的运行提出修改要求（ADR-0013）：重开运行并挂审批门等确认起点。

    要求正文同时落成一条 global 备注——重做阶段的节点靠它读到「要改什么」，
    不落的话重跑一遍只会原样再产出一次。真正的重做要等用户在审批门里选定起点
    （本接口只受理，不推进）。
    """
    run = get_owned_run(session, ctx, run_id)
    return RunRevision(**accept_revision(session, run, payload.text))


@router.post("/{run_id}/actions", response_model=TaskRun)
def post_task_run_action(
    run_id: str,
    payload: TaskRunActionInput,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_session),
) -> JSONResponse:
    def _act(session: Session) -> dict[str, Any]:
        get_owned_run(session, ctx, run_id)
        run = execute_action(session, run_id, payload, actor=ctx.user.email)
        session.flush()
        return task_run_to_contract(run).model_dump(mode="json")

    status_code, body = with_idempotency(
        db,
        request.headers.get("Idempotency-Key"),
        {
            "op": "task_run_action",
            "run_id": run_id,
            "body": payload.model_dump(mode="json"),
        },
        _act,
        owner=ctx.user.id,
        status_code=200,
    )
    return JSONResponse(status_code=status_code, content=body)
