from __future__ import annotations

import hashlib
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.orm import Session

from omm_agent_core import TaskState
from omm_contracts import (
    AgentEventType,
    Artifact,
    ArtifactKind,
    ArtifactStatus,
    CreateProjectInput,
    Project,
    ProjectMode,
)

from ..api_models import ArtifactList, ProjectList, ProjectUpdateInput
from ..db import get_session
from ..deps import AuthContext, get_auth_context
from ..errors import ApiError, NotFoundError
from ..events import append_event, lock_run
from ..idempotency import with_idempotency
from ..ids import new_id
from ..orm import ArtifactRow, ProjectRow, StageOutputRow, TaskRunRow
from ..privacy import purge_project
from ..serialize import artifact_to_contract, iso_z, project_to_contract, utcnow

router = APIRouter(prefix="/v1/projects", tags=["projects"])

# 与契约 task-run.status 的终态子集一致：active 桶 = 存在运行且不在此集合。
TERMINAL_RUN_STATUSES = ("COMPLETED", "FAILED", "CANCELLED")


def stage_output_counts_subquery():
    """「项目 → 现行实验结果 / 论文草稿份数」（契约 stats.experiment_count / paper_count）。

    stage_outputs 只挂在运行上，经 task_runs 归到项目；只数 status=current 的行：
    重做/重试把旧版置 superseded，卡片上的数字因此是「现在有几份」而不是历次累计，
    与成果页只列最近一趟产出的口径一致。模拟链路不落行，自然计 0。
    """
    experimenting = TaskState.EXPERIMENTING.value
    paper_writing = TaskState.PAPER_WRITING.value
    return (
        select(
            TaskRunRow.project_id.label("project_id"),
            func.sum(case((StageOutputRow.node == experimenting, 1), else_=0)).label(
                "experiments"
            ),
            func.sum(case((StageOutputRow.node == paper_writing, 1), else_=0)).label(
                "papers"
            ),
        )
        .join(TaskRunRow, TaskRunRow.id == StageOutputRow.run_id)
        .where(StageOutputRow.status == "current")
        .group_by(TaskRunRow.project_id)
        .subquery()
    )


def latest_run_subquery():
    """「项目 → 最新一次运行」轻量投影（按创建时间取最近，同刻按 id 收敛）。

    行号窗口函数一次算出每个项目的最新运行，列表聚合与 q/state 过滤共用，
    避免按项目逐个查询（切片②的服务端聚合承诺）。
    """
    rank = (
        func.row_number()
        .over(
            partition_by=TaskRunRow.project_id,
            order_by=(TaskRunRow.created_at.desc(), TaskRunRow.id.desc()),
        )
        .label("rank")
    )
    ranked = select(
        TaskRunRow.project_id.label("project_id"),
        TaskRunRow.id.label("run_id"),
        TaskRunRow.status.label("run_status"),
        TaskRunRow.current_node.label("run_node"),
        TaskRunRow.goal.label("run_goal"),
        TaskRunRow.updated_at.label("run_updated_at"),
        rank,
    ).subquery()
    return select(ranked).where(ranked.c.rank == 1).subquery()


def contains_pattern(term: str) -> str:
    """LIKE 模糊包含模式；转义用户输入里的通配符。"""
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def get_owned_project(
    session: Session, ctx: AuthContext, project_id: str
) -> ProjectRow:
    """按归属取项目；不存在或非本人一律 404（不泄露资源存在性）。"""
    row = session.get(ProjectRow, project_id)
    if row is None or row.owner != ctx.user.id:
        raise NotFoundError(f"项目不存在：{project_id}")
    return row


@router.post("", response_model=Project, status_code=201)
def create_project(
    payload: CreateProjectInput,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_session),
) -> Project:
    def _create(session: Session) -> dict[str, Any]:
        now = utcnow()
        row = ProjectRow(
            id=new_id("proj"),
            name=payload.name,
            owner=ctx.user.id,
            description=payload.description,
            mode=payload.mode.value if payload.mode else ProjectMode.collaboration.value,
            competition_policy=payload.competition_policy,
            workspace_uri=payload.workspace_uri,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        session.flush()
        return project_to_contract(row).model_dump(mode="json")

    _, body = with_idempotency(
        db,
        request.headers.get("Idempotency-Key"),
        {"op": "create_project", "body": payload.model_dump(mode="json")},
        _create,
        owner=ctx.user.id,
        status_code=201,
    )
    return Project.model_validate(body)


@router.get("", response_model=ProjectList)
def list_projects(
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
    archived: bool = Query(default=False, description="true 时只返回已归档项目"),
    include: Optional[Literal["stats"]] = Query(
        default=None,
        description=(
            "stats = 每项附带最新运行投影、产物计数与现行实验结果 / 论文草稿份数"
            "（服务端一次聚合，客户端不再 N+1）"
        ),
    ),
    q: Optional[str] = Query(
        default=None,
        max_length=200,
        description="按项目名或最新运行目标模糊搜索（大小写不敏感）",
    ),
    state: Optional[Literal["active", "done"]] = Query(
        default=None,
        description="按最新运行归桶：active = 有运行且未到终态；done = 最新运行已完成",
    ),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> ProjectList:
    # 归档状态不进 Project 载荷：默认列表 = 未归档，archived=true = 只看归档。
    conditions = [
        ProjectRow.owner == ctx.user.id,
        ProjectRow.archived_at.is_not(None) if archived else ProjectRow.archived_at.is_(None),
    ]
    with_stats = include == "stats"
    search = (q or "").strip()
    # stats、搜索与状态桶都依赖「项目 → 最新运行」联结；纯列表保持原有单表查询。
    latest_run = (
        latest_run_subquery() if with_stats or search or state is not None else None
    )

    query = select(ProjectRow)
    if latest_run is not None:
        query = query.outerjoin(latest_run, latest_run.c.project_id == ProjectRow.id)
    if with_stats:
        artifact_counts = (
            select(ArtifactRow.project_id.label("project_id"), func.count().label("n"))
            .group_by(ArtifactRow.project_id)
            .subquery()
        )
        stage_counts = stage_output_counts_subquery()
        query = (
            query.outerjoin(artifact_counts, artifact_counts.c.project_id == ProjectRow.id)
            .outerjoin(stage_counts, stage_counts.c.project_id == ProjectRow.id)
            .add_columns(
                latest_run.c.run_id,
                latest_run.c.run_status,
                latest_run.c.run_node,
                latest_run.c.run_goal,
                latest_run.c.run_updated_at,
                func.coalesce(artifact_counts.c.n, 0).label("artifact_count"),
                func.coalesce(stage_counts.c.experiments, 0).label("experiment_count"),
                func.coalesce(stage_counts.c.papers, 0).label("paper_count"),
            )
        )
    query = query.where(*conditions)
    if search:
        pattern = contains_pattern(search)
        query = query.where(
            or_(
                ProjectRow.name.ilike(pattern, escape="\\"),
                latest_run.c.run_goal.ilike(pattern, escape="\\"),
            )
        )
    if state == "active":
        query = query.where(
            latest_run.c.run_id.is_not(None),
            latest_run.c.run_status.not_in(TERMINAL_RUN_STATUSES),
        )
    elif state == "done":
        query = query.where(latest_run.c.run_status == "COMPLETED")

    total = session.execute(
        select(func.count()).select_from(query.subquery())
    ).scalar_one()
    rows = session.execute(
        query.order_by(ProjectRow.created_at.desc(), ProjectRow.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()

    items: list[Project] = []
    for row in rows:
        stats: Optional[dict[str, Any]] = None
        if with_stats:
            latest: Optional[dict[str, Any]] = None
            if row.run_id is not None:
                latest = {
                    "id": row.run_id,
                    "status": row.run_status,
                    # 契约要求非空节点名；历史行可能为空，按初始节点兜底。
                    "current_node": row.run_node or "CREATED",
                    "goal": row.run_goal,
                    "updated_at": iso_z(row.run_updated_at),
                }
            stats = {
                "latest_run": latest,
                "artifact_count": row.artifact_count,
                "experiment_count": int(row.experiment_count),
                "paper_count": int(row.paper_count),
            }
        items.append(project_to_contract(row[0], stats=stats))
    return ProjectList(items=items, total=total)


@router.get("/{project_id}", response_model=Project)
def get_project(
    project_id: str,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> Project:
    return project_to_contract(get_owned_project(session, ctx, project_id))


@router.patch("/{project_id}", response_model=Project)
def update_project(
    project_id: str,
    payload: ProjectUpdateInput,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> Project:
    """项目维护（侧栏「最近任务」）：重命名与归档/取消归档，可同时提交。"""
    row = get_owned_project(session, ctx, project_id)
    changed = False
    if payload.name is not None and payload.name != row.name:
        row.name = payload.name
        changed = True
    if payload.archived is not None:
        target = utcnow() if payload.archived else None
        if bool(row.archived_at) != payload.archived:
            row.archived_at = target
            changed = True
    if changed:
        row.updated_at = utcnow()
        session.flush()
    return project_to_contract(row)


@router.delete("/{project_id}", status_code=204)
def delete_project(
    project_id: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> None:
    """删除项目及其全部运行、事件、审批与产物；内容对象无引用后回收。

    用量记录是审计历史，保留不动。删除不可恢复——仅隐藏请用归档。
    """
    row = get_owned_project(session, ctx, project_id)
    purge_project(session, row, request.app.state.blobs)


@router.post("/{project_id}/artifacts", response_model=Artifact, status_code=201)
async def upload_project_artifact(
    project_id: str,
    request: Request,
    file: UploadFile = File(...),
    kind: str = Form("other"),
    run_id: Optional[str] = Form(None),
    supplement: bool = Form(False),
    excerpt: str = Form("", max_length=4000),
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> Artifact:
    """上传产物：服务端计算 sha256 并内容寻址存储（主规划 §19 对象存储/哈希校验）。"""
    get_owned_project(session, ctx, project_id)

    allowed_kinds = {k.value for k in ArtifactKind}
    if kind not in allowed_kinds:
        raise ApiError(422, "VALIDATION_ERROR", f"kind 不合法，允许：{sorted(allowed_kinds)}")
    if supplement and not run_id:
        raise ApiError(422, "VALIDATION_ERROR", "补充材料需要指定任务")
    run = None
    if run_id is not None:
        if supplement and session.get_bind().dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Reserve the writer before reading the attachment list.
            session.execute(update(TaskRunRow).where(
                TaskRunRow.id == run_id, TaskRunRow.project_id == project_id,
            ).values(params=TaskRunRow.params))
        run = lock_run(session, run_id) if supplement else session.get(TaskRunRow, run_id)
        if run is None or run.project_id != project_id:
            raise NotFoundError(f"任务运行不存在：{run_id}")
        if supplement and run.status in ("COMPLETED", "CANCELLED"):
            raise ApiError(409, "RUN_CLOSED", "这次运行已经结束。")

    settings = request.app.state.settings
    content = await file.read()
    if len(content) == 0:
        raise ApiError(422, "VALIDATION_ERROR", "空文件不允许上传")
    if len(content) > settings.artifact_max_bytes:
        raise ApiError(413, "PAYLOAD_TOO_LARGE", f"文件超过上限 {settings.artifact_max_bytes} 字节")

    # 浏览器可能携带完整本地路径；仅保留显示文件名，并与 ORM/工作台契约上限一致。
    name = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if len(name) > 300:
        raise ApiError(422, "VALIDATION_ERROR", "文件名不能超过 300 个字符")
    sync_digest = request.headers.get("X-OMM-Sync-SHA256")
    if sync_digest is not None:
        if run_id is not None or not name:
            raise ApiError(422, "VALIDATION_ERROR", "同步只接受带文件名的项目级附件")
        if sync_digest != hashlib.sha256(content).hexdigest():
            raise ApiError(409, "SYNC_DIGEST_MISMATCH", "传输内容与源文件摘要不一致")
    sha256, size = request.app.state.blobs.put(content)
    name = name or f"artifact-{sha256[:8]}"
    if supplement and run is not None:
        for entry in (run.params or {}).get("attachment_metadata") or []:
            if isinstance(entry, dict) and entry.get("name") == name:
                existing_id = entry.get("artifact_id")
                existing = session.get(ArtifactRow, existing_id) if existing_id else None
                if existing and existing.project_id == project_id and existing.sha256 == sha256:
                    return artifact_to_contract(existing)
    row = ArtifactRow(
        id=new_id("art"),
        project_id=project_id,
        run_id=run_id,
        kind=kind,
        name=name,
        uri=f"local://{sha256}/{name}",
        sha256=sha256,
        size_bytes=size,
        media_type=file.content_type or "application/octet-stream",
        producer_step=None,
        status=ArtifactStatus.READY.value,
        created_at=utcnow(),
    )
    if sync_digest is not None:
        # The project and verified content determine the claim. A lost response or a
        # simultaneous transfer from another device must not append a second file.
        signature = {
            "op": "sync_attachment",
            "project_id": project_id,
            "name": name,
            "sha256": sha256,
            "kind": kind,
        }
        identity = "\0".join((ctx.user.id, project_id, name, sha256, kind))
        key = "sync:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()

        def publish(db: Session) -> dict[str, Any]:
            db.add(row)
            db.flush()
            return artifact_to_contract(row).model_dump(mode="json")

        _, body = with_idempotency(
            session, key, signature, publish, owner=ctx.user.id, status_code=201
        )
        return Artifact.model_validate(body)
    session.add(row)
    if supplement and run is not None:
        from ..run_control import record_run_note

        params = dict(run.params or {})
        source = {"artifact_id": row.id, "name": name, "excerpt": excerpt, "size": size}
        params["attachment_metadata"] = [*(params.get("attachment_metadata") or []), source]
        run.params = params
        record_run_note(session, run, f"用户补充附件《{name}》。\n{excerpt}".strip(), limit=4400)
    if run_id is not None:
        append_event(
            session,
            run_id,
            AgentEventType.artifact_published.value,
            {"artifact_id": row.id, "kind": kind, "name": name, "uri": row.uri,
             **({"supplement": True} if supplement else {})},
        )
    session.flush()
    return artifact_to_contract(row)


@router.get("/{project_id}/artifacts", response_model=ArtifactList)
def list_project_artifacts(
    project_id: str,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> ArtifactList:
    get_owned_project(session, ctx, project_id)
    total = session.execute(
        select(func.count())
        .select_from(ArtifactRow)
        .where(ArtifactRow.project_id == project_id)
    ).scalar_one()
    rows = session.execute(
        select(ArtifactRow)
        .where(ArtifactRow.project_id == project_id)
        # A single run can emit several artifacts with identical timestamps.
        # Use a stable tie breaker so paged clients see each row exactly once.
        .order_by(ArtifactRow.created_at.desc(), ArtifactRow.id.desc())
        .limit(limit)
        .offset(offset)
    ).scalars()
    return ArtifactList(items=[artifact_to_contract(r) for r in rows], total=total)
