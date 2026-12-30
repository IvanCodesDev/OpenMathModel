"""ORM 模型。列结构与 packages/contracts/schemas 对齐；写法保持 PostgreSQL 兼容。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


class ProjectRow(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    # v1 契约必填；MVP 单用户阶段固定 local-dev，接入认证后写用户 ID
    owner: Mapped[str] = mapped_column(String(200), nullable=False, default="local-dev")
    description: Mapped[Optional[str]] = mapped_column(String(2000))
    mode: Mapped[Optional[str]] = mapped_column(String(50))
    competition_policy: Mapped[Optional[str]] = mapped_column(String(100))
    workspace_uri: Mapped[Optional[str]] = mapped_column(String(500))
    # 归档时间：非空 = 已归档，默认列表不再返回（侧栏「最近任务」的归档语义）。
    # 状态不进 v1 Project 载荷：归档与否由列表查询的 archived 过滤参数表达。
    archived_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PaperEditorDraftRow(Base):
    __tablename__ = "paper_editor_drafts"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    html: Mapped[Optional[str]] = mapped_column(Text)


class TaskRunRow(Base):
    __tablename__ = "task_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id"), nullable=False, index=True
    )
    goal: Mapped[str] = mapped_column(Text, nullable=False)
    workflow_version: Mapped[str] = mapped_column(String(50), nullable=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    auto_start: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    current_node: Mapped[Optional[str]] = mapped_column(String(100))
    paused_from_status: Mapped[Optional[str]] = mapped_column(String(50))
    failure_class: Mapped[Optional[str]] = mapped_column(String(50))
    failure_message: Mapped[Optional[str]] = mapped_column(String(4000))
    budget: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    params: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class ExecutorDeviceRow(Base):
    __tablename__ = "executor_devices"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    pairing_hash: Mapped[Optional[str]] = mapped_column(String(64), unique=True)
    pairing_until: Mapped[int] = mapped_column(BigInteger)
    token_hash: Mapped[Optional[str]] = mapped_column(String(64), unique=True)
    profile: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    last_seen_at: Mapped[Optional[int]] = mapped_column(BigInteger)
    first_run_probe: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON(none_as_null=True))
    first_run_probe_at: Mapped[Optional[int]] = mapped_column(BigInteger)


class MethodTemplateRow(Base):
    """Immutable private input rules. A task keeps its own checked snapshot."""

    __tablename__ = "method_templates"
    owner: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    definition: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    guide_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ExperimentDeviceDefaultRow(Base):
    __tablename__ = "experiment_device_defaults"

    owner: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("executor_devices.id", ondelete="CASCADE"))
    requires_cuda: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())


class DeviceLeaseFields:
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("task_runs.id", ondelete="CASCADE"))
    device_id: Mapped[str] = mapped_column(ForeignKey("executor_devices.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[int] = mapped_column(BigInteger)
    attempts: Mapped[int] = mapped_column(Integer)
    lease_hash: Mapped[Optional[str]] = mapped_column(String(64))
    lease_until: Mapped[int] = mapped_column(BigInteger)


class DeviceProbeRow(DeviceLeaseFields, Base):
    """One durable environment snapshot per run and explicitly selected device."""

    __tablename__ = "device_probes"
    __table_args__ = (
        UniqueConstraint("run_id", "device_id", name="uq_probe_run_device"),
        Index("ix_probe_claim", "device_id", "status", "created_at"),
    )

    result: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)


class DeviceExperimentRow(DeviceLeaseFields, Base):
    __tablename__ = "device_experiments"
    __table_args__ = (
        UniqueConstraint("run_id", "device_id", "spec_hash", name="uq_device_experiment_spec"),
        Index("ix_experiment_claim", "device_id", "status", "created_at"),
    )

    execution_receipt: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    # Set only when the modeling workflow is waiting for this exact job.
    workflow_wait: Mapped[Optional[bool]] = mapped_column(Boolean)
    spec_hash: Mapped[str] = mapped_column(String(64))
    spec: Mapped[dict[str, Any]] = mapped_column(JSON)
    artifact_id: Mapped[Optional[str]] = mapped_column(String(64))
    output_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    error: Mapped[Optional[str]] = mapped_column(String(500))


class DeviceFirstRunRow(DeviceLeaseFields, Base):
    """Pinned input bundle and its first result, scoped to a run and paired device."""

    __tablename__ = "device_first_runs"
    __table_args__ = (
        UniqueConstraint("run_id", "device_id", "task_sha256", name="uq_first_run_target_task"),
        Index("ix_first_run_claim", "device_id", "status", "language", "created_at"),
    )
    language: Mapped[str] = mapped_column(String(16))
    task_sha256: Mapped[str] = mapped_column(String(64))
    code_sha256: Mapped[str] = mapped_column(String(64))
    package: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    result: Mapped[Optional[bytes]] = mapped_column(LargeBinary, deferred=True)
    failure_reason: Mapped[Optional[str]] = mapped_column(String(16))
    result_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    retry_from: Mapped[int] = mapped_column(Integer)
    requires_cuda: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    cuda_image: Mapped[Optional[str]] = mapped_column(String(71))
    cuda_device: Mapped[Optional[str]] = mapped_column(String(48))
    runtime_returns: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error: Mapped[Optional[str]] = mapped_column(String(500))


class DeviceHarnessInvocationRow(Base):
    """Ordered Harness journal; an interrupted tool call may already have an assigned job."""
    __tablename__ = "device_harness_invocations"
    run_id: Mapped[str] = mapped_column(ForeignKey("task_runs.id", ondelete="CASCADE"), primary_key=True)
    step_id: Mapped[str] = mapped_column(ForeignKey("step_runs.id", ondelete="CASCADE"), primary_key=True)
    lane_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_id: Mapped[Optional[str]] = mapped_column(ForeignKey("device_first_runs.id", ondelete="CASCADE"), unique=True)
    request_hash: Mapped[Optional[str]] = mapped_column(String(64))
    # Retain the source ID even if evidence is unavailable. A reviewer must never
    # fall through to ordinary workspace publication when its source is missing.
    review_source_job_id: Mapped[Optional[str]] = mapped_column(String(64))
    record: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON(none_as_null=True), deferred=True)
    output_state: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON(none_as_null=True), deferred=True)
    result: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON(none_as_null=True), deferred=True)


class DeviceReplayJobRow(DeviceLeaseFields, Base):
    """A background reproduction of one immutable experiment version and lane."""

    __tablename__ = "device_replay_jobs"
    __table_args__ = (
        UniqueConstraint("stage_output_id", "lane_key", name="uq_device_replay_stage_lane"),
        Index("ix_device_replay_claim", "status", "language", "code_sha256", "created_at"),
        Index("ix_device_replay_run", "run_id", "stage_version"),
    )

    device_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("executor_devices.id", ondelete="SET NULL")
    )
    stage_output_id: Mapped[str] = mapped_column(ForeignKey("stage_outputs.id", ondelete="CASCADE"))
    stage_version: Mapped[int] = mapped_column(Integer)
    lane_id: Mapped[Optional[str]] = mapped_column(Text)
    lane_key: Mapped[str] = mapped_column(String(64))
    retry_from: Mapped[int] = mapped_column(Integer)
    language: Mapped[Optional[str]] = mapped_column(String(16))
    code_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    task_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    result_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    error: Mapped[Optional[str]] = mapped_column(String(500))


class DeviceReplayAttemptRow(Base):
    __tablename__ = "device_replay_attempts"

    job_id: Mapped[str] = mapped_column(
        ForeignKey("device_replay_jobs.id", ondelete="CASCADE"), primary_key=True
    )
    delivery: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[str] = mapped_column(String(64))
    profile_sha256: Mapped[str] = mapped_column(String(64))
    lease_hash: Mapped[str] = mapped_column(String(64))
    claimed_at: Mapped[int] = mapped_column(BigInteger)
    ended_at: Mapped[Optional[int]] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(20))
    error: Mapped[Optional[str]] = mapped_column(String(500))


class DeviceExperimentAttemptRow(Base):
    """One delivery of a pinned job. Retained after a retry replaces the current result."""
    __tablename__ = "device_experiment_attempts"
    __table_args__ = (Index("ix_device_attempt_job_id", "job_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("device_experiments.id", ondelete="CASCADE"))
    delivery: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    claimed_at: Mapped[int] = mapped_column(BigInteger)
    ended_at: Mapped[Optional[int]] = mapped_column(BigInteger)
    execution_receipt: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    artifact_id: Mapped[Optional[str]] = mapped_column(String(64))
    output_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    error: Mapped[Optional[str]] = mapped_column(String(500))
    last_verification: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    # NULL for legacy receipts, [] while waiting, populated atomically on completion.
    output_files: Mapped[Optional[list[dict[str, Any]]]] = mapped_column(JSON(none_as_null=True))
    chunked_rows: Mapped[Optional[bool]] = mapped_column(Boolean)
    chunked_outputs: Mapped[Optional[bool]] = mapped_column(Boolean)
    execution_events: Mapped[Optional[list[dict[str, Any]]]] = mapped_column(JSON(none_as_null=True))


class DeviceOutputChunkRow(Base):
    __tablename__ = "device_output_chunks"

    job_id: Mapped[str] = mapped_column(ForeignKey("device_experiments.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    offset: Mapped[int] = mapped_column(Integer, primary_key=True)
    file_sha256: Mapped[str] = mapped_column(String(64))
    total_size: Mapped[int] = mapped_column(Integer)
    lease_hash: Mapped[str] = mapped_column(String(64))
    content: Mapped[bytes] = mapped_column(LargeBinary)


class StepRunRow(Base):
    __tablename__ = "step_runs"
    __table_args__ = (
        UniqueConstraint("run_id", "node", "attempt", name="uq_step_runs_run_node_attempt"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("task_runs.id"), nullable=False, index=True
    )
    node: Mapped[str] = mapped_column(String(100), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(50), nullable=False)
    input_hash: Mapped[Optional[str]] = mapped_column(String(64))
    failure_class: Mapped[Optional[str]] = mapped_column(String(50))
    detail: Mapped[Optional[str]] = mapped_column(String(2000))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class AgentEventRow(Base):
    __tablename__ = "agent_events"
    __table_args__ = (
        UniqueConstraint("run_id", "sequence", name="uq_agent_events_run_sequence"),
        Index("ix_agent_events_run_sequence", "run_id", "sequence"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("task_runs.id"), nullable=False, index=True
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ArtifactRow(Base):
    __tablename__ = "artifacts"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id"), nullable=False, index=True
    )
    run_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("task_runs.id"), index=True
    )
    kind: Mapped[str] = mapped_column(String(50), nullable=False)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    uri: Mapped[Optional[str]] = mapped_column(String(1000))
    sha256: Mapped[Optional[str]] = mapped_column(String(64))
    size_bytes: Mapped[Optional[int]] = mapped_column(BigInteger)
    media_type: Mapped[Optional[str]] = mapped_column(String(200))
    producer_step: Mapped[Optional[str]] = mapped_column(String(100))
    # 上游 Artifact 血缘（art_id 列表）：契约 inputs 字段。论文导出的 PDF 以此指向
    # tex 源（ADR-0012）；历史行无该列，读取按空列表处理。
    inputs: Mapped[Optional[list[str]]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(50), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class StageOutputRow(Base):
    """阶段输出的版本化落库（设计文档 §10.2 / D1.6，H1 批次）。

    STEP_SUCCEEDED 投影时按节点写入：新版本置 current、旧版本置 superseded，
    重试/退回重做的历史版本因此可审计、可回溯。content 是节点 outputs 原文
    （六类页面正文契约由读侧投影组装，schema_id 标注 outputs 形状的版本）；
    模拟节点没有契约实质字段，不落行（与读侧投影的空判定同一门槛）。
    lane_id 为 Graph v2 的子问题并行预留，线性图恒为空。
    """

    __tablename__ = "stage_outputs"
    __table_args__ = (
        UniqueConstraint("run_id", "node", "version", name="uq_stage_outputs_run_node_version"),
        Index("ix_stage_outputs_run_node_status", "run_id", "node", "status"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("task_runs.id"), nullable=False, index=True
    )
    node: Mapped[str] = mapped_column(String(50), nullable=False)
    lane_id: Mapped[Optional[str]] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    schema_id: Mapped[str] = mapped_column(String(100), nullable=False)
    content: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    producer_step_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("step_runs.id")
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class StageAnnotationRow(Base):
    """A private note pinned to a saved stage version."""

    __tablename__ = "stage_annotations"
    __table_args__ = (
        Index("ix_annotation_stage", "stage_output_id", "created_at", "id"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    stage_output_id: Mapped[str] = mapped_column(ForeignKey("stage_outputs.id", ondelete="CASCADE"))
    request_hash: Mapped[str] = mapped_column(String(64))
    content_hash: Mapped[str] = mapped_column(String(64))
    path: Mapped[str] = mapped_column(String(512))
    text: Mapped[str] = mapped_column(Text)
    revision: Mapped[int] = mapped_column(Integer)
    resolved: Mapped[bool] = mapped_column(Boolean)
    # Older SQLite workspaces require a non-null replies column. Preserve the
    # original value without fetching it for new personal-note operations.
    legacy_replies: Mapped[list[dict[str, Any]]] = mapped_column(
        "replies", JSON, default=list, deferred=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ReplayVerificationRow(Base):
    __tablename__ = "experiment_replay_verifications"

    stage_output_id: Mapped[str] = mapped_column(
        ForeignKey("stage_outputs.id", ondelete="CASCADE"), primary_key=True
    )
    result_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    lane_id: Mapped[Optional[str]] = mapped_column(String(200))
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    report: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)


class RunNoteRow(Base):
    """运行中用户备注（设计 §11.3 方案 A，H1 批次）。

    append-only：备注一经记录不改不删，在**下一次节点执行**时注入提示词
    （scope=global 注入全部后续调用，scope=某阶段只注入该阶段的调用）。
    时间线回执经 run.log 事件下发，本表是注入的数据源而非展示源。
    """

    __tablename__ = "run_notes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("task_runs.id"), nullable=False, index=True
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    #: "global" 或六个工作阶段之一（TaskState 值）。
    scope: Mapped[str] = mapped_column(String(50), nullable=False, default="global")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ArtifactTextRow(Base):
    """附件正文抽取结果缓存。

    抽取按需触发：产物是内容寻址的，同一个 artifact 的字节永远不会变，成功
    正文因此可以永久复用。失败与不支持也要落库（否则每次 Agent 读取都重跑
    注定失败的解析），但只短期复用——解析后端修复或补装依赖后要能自动重跑，
    TTL 见 routers/artifacts.NEGATIVE_TEXT_CACHE_TTL。
    """

    __tablename__ = "artifact_texts"

    artifact_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("artifacts.id"), primary_key=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    engine: Mapped[str] = mapped_column(String(40), nullable=False)
    characters: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    segments: Mapped[Optional[int]] = mapped_column(Integer)
    # 文档内嵌图片数（近似值，ADR-0010）；None = 该格式不统计或计数失败。
    images: Mapped[Optional[int]] = mapped_column(Integer)
    detail: Mapped[Optional[str]] = mapped_column(String(500))
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PaperExportRow(Base):
    """论文导出任务（ADR-0012 阶段 A）：客户端直传 .tex，服务端编译 PDF。

    .tex 本体不进关系库：受理时按内容寻址落 blobstore 并登记为 kind=paper 的
    Artifact（source_artifact_id）；PDF 完成后同样落产物并以 inputs 记血缘，
    编译失败时源产物仍可下载排查。
    """

    __tablename__ = "paper_exports"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id"), nullable=False, index=True
    )
    run_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("task_runs.id"), index=True
    )
    format: Mapped[str] = mapped_column(String(10), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    artifact_id: Mapped[Optional[str]] = mapped_column(String(64), ForeignKey("artifacts.id"))
    source_artifact_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("artifacts.id")
    )
    source_sha256: Mapped[Optional[str]] = mapped_column(String(64))
    detail: Mapped[Optional[str]] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class EmailVerificationCodeRow(Base):
    """注册邮箱验证码：一次性、限时（哈希存储，不落明文）。

    时间列与 users/auth_sessions 一致使用 naive-UTC（models.utcnow），
    避免与认证流的时间比较出现 tz-aware/naive 混用。
    """

    __tablename__ = "email_verification_codes"
    __table_args__ = (Index("ix_email_codes_email_time", "email", "created_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class LoginAttemptRow(Base):
    """登录失败记录：数据库限速器的窗口计数依据（多实例一致）。"""

    __tablename__ = "login_attempts"
    __table_args__ = (Index("ix_login_attempts_key_time", "key", "attempted_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(200), nullable=False)
    attempted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DomainEventRow(Base):
    """领域事件日志（执行事实来源）：agents/core 引擎的 append-only 历史。

    v1 行（task_runs/step_runs/agent_events…）是它的投影；重放本表即可重建快照。
    created_at 保存引擎时钟的 ISO 字符串原文，保证重放逐字节一致。
    """

    __tablename__ = "run_domain_events"
    __table_args__ = (
        UniqueConstraint("run_id", "seq", name="uq_run_domain_events_run_seq"),
        Index("ix_run_domain_events_run_seq", "run_id", "seq"),
        Index("ix_run_domain_events_run_type_seq", "run_id", "event_type", "seq"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("task_runs.id"), nullable=False, index=True
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(50), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[str] = mapped_column(String(40), nullable=False)


class IdempotencyRecord(Base):
    """写操作幂等记录：同 key 同签名重放首次响应，同 key 不同签名 409。"""

    __tablename__ = "idempotency_records"

    key: Mapped[str] = mapped_column(String(200), primary_key=True)
    signature: Mapped[str] = mapped_column(String(64), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ApprovalRequestRow(Base):
    __tablename__ = "approval_requests"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("task_runs.id"), nullable=False, index=True
    )
    decision_type: Mapped[str] = mapped_column(String(100), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    options: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    evidence: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(50), nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    resolution: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    # 幂等：同 client_token 重复 approve 返回同一结果
    client_token: Mapped[Optional[str]] = mapped_column(String(64))


class ChatTurnRow(Base):
    """服务端托管的一轮对话（ADR-0016）。

    对话生成不再随页面生死：POST /api/chat/turns 建行后由后台线程出网调用模型，
    reply/reasoning 随流式增量回写（约每秒一次），终态时定格。页面只是观众——
    刷新、切任务、关标签页都不影响生成；重进按 scope 拉全部轮，running 的轮拿
    半截内容与 last_seq 续接直播。scope_id 是 run_…（任务页）或 chat_…（首页对话），
    不设外键：首页对话没有服务端实体，任务删除时由 privacy._delete_runs 顺带清理。
    user_id 同理不设外键，与 llm_usage_records 一致。「保存任务历史」关闭时不建行，
    只在内存托管。
    """

    __tablename__ = "chat_turns"
    __table_args__ = (Index("ix_chat_turns_scope_created", "scope_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    scope_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: running / completed / failed / stopped / interrupted
    status: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    #: 系统自动发起的开场分析（没有用户气泡，text 为空）
    opening: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    attachments: Mapped[Optional[list[str]]] = mapped_column(JSON)
    reply: Mapped[str] = mapped_column(Text, nullable=False, default="")
    reasoning: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: endpoint / host / model / third_party / fallback_used / route / usage / elapsed_ms / stopped
    meta: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON)
    error_code: Mapped[Optional[str]] = mapped_column(String(64))
    error_message: Mapped[Optional[str]] = mapped_column(String(2000))
    #: 页面侧回复轨迹行（附件解析、难度判定、生成计时……），回复完成后 PATCH 补写
    trace: Mapped[Optional[list[dict[str, Any]]]] = mapped_column(JSON)
    #: 用户对这一轮回复的评价：up / down；None = 未评价或已撤回（PUT …/feedback）
    feedback: Mapped[Optional[str]] = mapped_column(String(8))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class LlmUsageRow(Base):
    """一次成功的模型调用 = 一行（设置中心「用量监控」的数据源）。

    user_id 不设外键：用量是历史事实，须在用户删除后仍可审计；
    Agent 任务经项目归属找不到用户时按项目 owner 原值记录（如 local-dev）。
    费用不落库：按 usage.PRICING 在读取时估算，调价无需回填数据。
    """

    __tablename__ = "llm_usage_records"
    __table_args__ = (Index("ix_llm_usage_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: chat = 对话页；agent = 任务引擎节点；test = 测试连接；route = Auto 难度判定。
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    run_id: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    endpoint_name: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    host: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    model: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    third_party: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    fallback_used: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    elapsed_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    #: Auto 路由回答调用的判定难度（1-5）；非 Auto 调用为 NULL。路由校准数据源。
    route_difficulty: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
