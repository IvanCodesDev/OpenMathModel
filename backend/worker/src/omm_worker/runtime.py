"""Worker runtime: recover → heal → advance, under a run lease.

Execution-plane rules implemented here (PROJECT_STRUCTURE / system-overview):

- every advance happens under the run's lease (cross-process exclusion);
- state is recovered by replaying the durable event log, never trusted from
  memory;
- dangling RUNNING steps from a dead executor are failed ("healed") before
  new work starts, so retries are explicit attempts, not silent overwrites;
- events/artifacts are persisted before state moves (engine + JSONL sink);
- every STEP_STARTED written to the log carries the executing process's code
  identity (``code_identity``: fingerprint, git, pid, and ``stale`` once the
  sources on disk changed after start), the same stamp the API puts on its
  domain events; eval sessions opt out so their logs stay reproducible;
- the job loop is budgeted — a runaway registry cannot spin forever;
- tools are minimally granted: the per-run invoker allowlists the two sandbox
  run tools (``python_run`` and the multi-language ``code_run``), the workspace
  tools and the knowledge tools, and caps the caller tier at "execute"
  (isomorphic to the API-side glue);
- scheduling follows the ``OMM_GRAPH`` profile (§4.9): ``modeling-v2`` (default)
  lets the Graph v2 scheduler drive (bounded redo via iteration edges,
  automatic redo via condition edges, redo budget on gates) with the linear
  engine as a shadow; ``linear-v1`` is the Graph v1 form without those edges,
  ``shadow`` keeps the linear engine driving with the graph as a shadow,
  ``off`` disables the shadow. Divergences are logged and kept on
  ``shadow_divergences``; they never alter a run.
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO

from omm_agent_core import (
    GRAPH_MODE_ENV,
    AdvanceOutcome,
    ArtifactRef,
    Clock,
    EventType,
    IdGenerator,
    LlmPort,
    NodeRegistry,
    NodeServices,
    SchedulingDivergence,
    SystemClock,
    TaskRunEngine,
    TaskRunSnapshot,
    UuidIdGenerator,
    replay_events,
    resolve_graph_mode,
    schedulers_for_mode,
)
from omm_agent_core.nodes import knowledge_retrieval_enabled
from omm_agent_core.review_patch import APPROVAL_ENV
from omm_agent_harness import SandboxLimits, SubagentSupervisor, is_unlimited
from omm_agent_tools.web_research import PublicWeb
from omm_agent_tools import (
    KNOWLEDGE_READ_TOOL,
    KNOWLEDGE_SEARCH_TOOL,
    CodeRunSandbox,
    PythonSandbox,
    RecordingInvoker,
    TaskWorkspace,
    ToolRegistry,
    WorkspaceArtifactStore,
    knowledge_tool_specs,
    load_knowledge_library,
    sandbox_workspace_specs,
    table_profile_spec,
)
from omm_agent_tools.run_memo import ExperimentReportMemo
from omm_agent_tools.runners import OUTPUT_LIMIT, ProcessLimits, local_lane_limit

from .code_identity import StampingSink, process_code
from .event_store import JsonlEventStore
from .lease import Lease, RunLeaseStore
from .queue import FileJobQueue, JobEnvelope

logger = logging.getLogger(__name__)


@dataclass
class WorkerConfig:
    """Filesystem layout + budgets. ``root`` defaults under the gitignored
    ``runs/`` tree so no run product can ever reach git."""

    root: Path
    lease_ttl_s: float = 120.0
    claim_ttl_s: float = 300.0
    max_deliveries: int = 3
    step_budget_per_job: int = 32
    #: 单次沙盒运行时限（python_run 与 code_run 共用），None 不限时。worker 还没有取消探针：
    #: 不限时或配额给 UNLIMITED 时，卡住的脚本、不收敛的沙盒阶段只能靠停掉 worker 进程结束。
    python_timeout_s: float | None = 60.0
    #: stdout / stderr 采集长度，None 不截断（API 缺省不截断）。
    sandbox_output_limit: int | None = OUTPUT_LIMIT
    #: 沙盒执行体配额覆盖（运行次数 / 波次 / 每波回合 / 观察长度），经 extras["sandbox_limits"]
    #: 交给节点；None 时节点按 §4.7 设计数。
    sandbox_limits: SandboxLimits | None = None
    lane_parallelism: int = 2
    process_limits: ProcessLimits = ProcessLimits()

    @property
    def events_dir(self) -> Path:
        return self.root / "events"

    @property
    def queue_dir(self) -> Path:
        return self.root / "queue"

    @property
    def leases_dir(self) -> Path:
        return self.root / "leases"

    @property
    def workspaces_dir(self) -> Path:
        return self.root / "workspaces"


class _JobHeartbeat:
    """Keeps a running job's run lease and queue claim fresh until stopped.

    Both are taken once per job, so a job that outlives ``lease_ttl_s`` or
    ``claim_ttl_s`` would otherwise have its lease stolen or its claim requeued
    while it is still advancing the run. Three beats per shortest TTL leave two
    more chances after a failed renewal (e.g. a transient file lock on Windows).
    """

    def __init__(
        self, leases: RunLeaseStore, lease: Lease, queue: FileJobQueue, job: JobEnvelope
    ) -> None:
        self._leases = leases
        self._lease = lease
        self._queue = queue
        self._job = job
        self._interval_s = max(min(leases.ttl_s, queue.claim_ttl_s) / 3, 0.1)
        self._stopped = threading.Event()
        self._thread = threading.Thread(
            target=self._beat, name=f"omm-heartbeat-{job.run_id}", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Returns only once no renewal is in flight, so a release cannot be undone."""
        self._stopped.set()
        if self._thread.is_alive():
            self._thread.join()

    def _beat(self) -> None:
        while not self._stopped.wait(self._interval_s):
            try:
                renewed = self._leases.renew(self._lease)
            except OSError:
                logger.warning("run %s 续租失败，下一拍重试", self._job.run_id, exc_info=True)
                continue
            if renewed is None:
                logger.warning(
                    "run %s 的租约在 job %s 运行期间丢失，可能已有别的执行者在推进它",
                    self._job.run_id,
                    self._job.job_id,
                )
                return
            self._lease = renewed
            self._queue.touch(self._job)


class WorkerRuntime:
    #: process_job outcomes that are not engine outcomes
    LEASE_BUSY = "lease_busy"
    UNKNOWN_RUN = "unknown_run"

    def __init__(
        self,
        config: WorkerConfig,
        nodes: NodeRegistry,
        llm: LlmPort | None = None,
        worker_id: str | None = None,
        clock: Clock | None = None,
        ids: IdGenerator | None = None,
        knowledge: Any = None,
        graph_mode: str | None = None,
        stamp_executor: bool = True,
    ) -> None:
        self.config = config
        self.events = JsonlEventStore(config.events_dir)
        self.queue = FileJobQueue(
            config.queue_dir,
            claim_ttl_s=config.claim_ttl_s,
            max_deliveries=config.max_deliveries,
        )
        self.leases = RunLeaseStore(config.leases_dir, ttl_s=config.lease_ttl_s)
        self.worker_id = worker_id or f"worker_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        self._nodes = nodes
        self._llm = llm
        self._clock = clock or SystemClock()
        self._ids = ids or UuidIdGenerator()
        # 卡片知识库端口：方案阶段提议人经 ToolBus 自主检索（knowledge_search /
        # knowledge_read）。缺省与 assembly.build_real_nodes 同一份进程缓存实例，
        # 节点预检索与工具检索读的是同一个库。
        self._knowledge = knowledge if knowledge is not None else load_knowledge_library()
        # 调度档位（§4.9 OMM_GRAPH）：显式参数优先，否则读环境变量；非法值按缺省
        # 处理并留警告（与 API 侧 _nodes_mode 同口径，拼写错误不得静默换档）。
        raw_mode = graph_mode if graph_mode is not None else os.environ.get(GRAPH_MODE_ENV)
        self.graph_mode, warning = resolve_graph_mode(raw_mode)
        if warning:
            logger.warning("%s", warning)
        #: 主 / 影子调度器的分歧记录（进程内累计；每条也进 warning 日志）。
        self.shadow_divergences: list[SchedulingDivergence] = []
        # STEP_STARTED 落盘时盖执行代码身份（code_identity）；评测会话关掉——固定时钟与顺序 id
        # 的事件日志要逐字节可复现。快照记的是进程启动时的代码，所以在推进任何步骤之前先拍。
        self._stamp_executor = stamp_executor
        if stamp_executor:
            process_code().snapshot()

    @property
    def knowledge(self) -> Any:
        return self._knowledge

    # -- run lifecycle --------------------------------------------------------

    def create_run(
        self,
        project_id: str,
        inputs: dict[str, Any] | None = None,
        run_id: str | None = None,
        enqueue: bool = True,
    ) -> str:
        engine, _services = self._build_engine()
        snapshot, _events = engine.create_run(
            project_id=project_id, inputs=inputs, run_id=run_id,
            review_patch_sha256=os.environ.get(APPROVAL_ENV, "").strip(),
        )
        if enqueue:
            self.queue.enqueue(snapshot.run_id, kind="advance")
        return snapshot.run_id

    def get_snapshot(self, run_id: str) -> TaskRunSnapshot | None:
        """Read-only recovery from the event log (no lease required)."""
        events = self.events.load(run_id)
        if not events:
            return None
        project_id = events[0].payload.get("project_id", "")
        return replay_events(run_id, project_id, events)

    # -- job processing ---------------------------------------------------------

    def process_job(self, job: JobEnvelope) -> str:
        if job.kind != "advance":
            return f"unsupported_kind:{job.kind}"
        lease = self.leases.acquire(job.run_id, self.worker_id)
        if lease is None:
            return self.LEASE_BUSY
        heartbeat = _JobHeartbeat(self.leases, lease, self.queue, job)
        try:
            heartbeat.start()
            bundle = self._open_run(job.run_id)
            if bundle is None:
                return self.UNKNOWN_RUN
            engine, snapshot = bundle
            engine.heal_interrupted(snapshot)
            outcome = engine.run_until_blocked(
                snapshot, max_steps=self.config.step_budget_per_job
            )
            return outcome.status
        finally:
            heartbeat.stop()
            self.leases.release(lease)

    # -- control actions --------------------------------------------------------

    def apply_action(self, run_id: str, action: str, reason: str | None = None) -> str:
        """Apply a user/API action to a run; returns the resulting task state.

        Actions that unblock scheduling (resume / retry / approve) also
        enqueue a fresh advance job. This is the seam the control plane will
        call through once backend/api integration lands.
        """
        lease = self.leases.acquire(run_id, self.worker_id)
        if lease is None:
            raise RuntimeError(f"run {run_id} is busy; action {action!r} not applied")
        try:
            bundle = self._open_run(run_id)
            if bundle is None:
                raise KeyError(f"unknown run {run_id}")
            engine, snapshot = bundle
            if action == "pause":
                engine.request_pause(snapshot)
            elif action == "resume":
                engine.resume(snapshot)
                self.queue.enqueue(run_id, kind="advance")
            elif action == "cancel":
                engine.request_cancel(snapshot)
                self.queue.enqueue(run_id, kind="advance")  # finalize promptly
            elif action == "retry":
                engine.retry(snapshot)
                self.queue.enqueue(run_id, kind="advance")
            elif action == "approve":
                engine.resolve_review(snapshot, approved=True, reason=reason)
                self.queue.enqueue(run_id, kind="advance")
            elif action == "reject":
                # 拒绝 = 退回重做（产品审批卡的「退回重做方案」）：解决审批后运行
                # 落 FAILED 且 failure 指向请求确认的阶段，立即 retry 重新进入该
                # 阶段（attempt+1）并排队推进，下一轮产出后会再次请求确认——与
                # API 侧 resolve_approval 的 reject 分支同构。
                engine.resolve_review(snapshot, approved=False, reason=reason)
                engine.retry(snapshot)
                self.queue.enqueue(run_id, kind="advance")
            else:
                raise ValueError(f"unknown action {action!r}")
            return snapshot.state.value
        finally:
            self.leases.release(lease)

    # -- wiring -----------------------------------------------------------------

    def _build_engine(self, run_id: str | None = None) -> tuple[TaskRunEngine, NodeServices]:
        services = NodeServices(
            clock=self._clock,
            ids=self._ids,
            artifacts=None,  # bound per run in _open_run
            llm=self._llm,
            extras={"web_research": PublicWeb.from_environment().research},
        )
        scheduler, shadow = schedulers_for_mode(self.graph_mode)

        def on_divergence(divergence: SchedulingDivergence) -> None:
            self.shadow_divergences.append(divergence)
            logger.warning(
                "graph shadow divergence run=%s seq=%s state=%s kind=%s primary=%s shadow=%s %s",
                run_id,
                divergence.seq,
                divergence.state,
                divergence.kind,
                divergence.primary,
                divergence.shadow,
                divergence.detail,
            )

        engine = TaskRunEngine(
            sink=StampingSink(self.events) if self._stamp_executor else self.events,
            clock=self._clock,
            ids=self._ids,
            nodes=self._nodes,
            services=services,
            scheduler=scheduler,
            shadow=shadow,
            on_divergence=on_divergence,
            lane_parallelism=local_lane_limit(self.config.lane_parallelism),
        )
        return engine, services

    def _open_run(self, run_id: str) -> tuple[TaskRunEngine, TaskRunSnapshot] | None:
        snapshot = self.get_snapshot(run_id)
        if snapshot is None:
            return None
        engine, services = self._build_engine(run_id)

        workspace = TaskWorkspace(self.config.workspaces_dir, run_id)
        services.artifacts = WorkspaceArtifactStore(workspace)
        self._bind_workspace(engine, snapshot, services, workspace)

        def lane_services(
            key: str, experiment: str | None, deps: dict[str, list[ArtifactRef]], *,
            paper: bool = False, lane_id: str | None = None,
        ) -> NodeServices:
            scoped = replace(services, extras=dict(services.extras))

            def read_artifact(ref: ArtifactRef) -> BinaryIO | None:
                filename = Path(ref.uri).name
                path = workspace.resolve(f"artifacts/{ref.artifact_id}/{filename}")
                return path.open("rb") if path.is_file() else None

            branch = workspace.for_lane(key, experiment, deps, read_artifact, paper=paper)
            self._bind_workspace(engine, snapshot, scoped, branch, lane_id=lane_id)
            return scoped

        services.extras["lane_services"] = lane_services
        return engine, snapshot

    def _bind_workspace(self, engine: TaskRunEngine, snapshot: TaskRunSnapshot,
                        services: NodeServices, workspace: TaskWorkspace, *, lane_id: str | None = None) -> None:
        # 收尾运行通过后删掉失败运行留下的文件（节点经 extras 调用，只删本运行工作区内的文件；
        # 与 API 侧 open_engine 同构）
        services.extras["discard_workspace_files"] = workspace.discard
        run_root = TaskWorkspace(self.config.workspaces_dir, snapshot.run_id)
        def open_memo_artifact(ref):
            path = run_root.resolve(f"artifacts/{ref.artifact_id}/{Path(ref.uri).name}")
            return path.open("rb") if path.is_file() else None

        services.extras["experiment_report_memo"] = ExperimentReportMemo(
            workspace, open_memo_artifact
        )
        limits = self.config.sandbox_limits
        if limits is not None:
            services.extras["sandbox_limits"] = limits

        # 沙箱共用 run 的产物存储实例：实验代码创建的文件与节点发布的产物走同
        # 一条存储路径（与 API 侧把沙箱 store 指向其 ApiArtifactStore 同构）。
        sandbox = PythonSandbox(
            workspace,
            timeout_s=self.config.python_timeout_s,
            store=services.artifacts,
            output_limit=self.config.sandbox_output_limit,
            process_limits=self.config.process_limits,
        )
        # 多语言统一入口（ADR-0021，与 API 侧同构）：同一执行核、同一产物存储；
        # env_probe 报它真正启用的语言，节点按任务卡语言取指纹。
        code_run = CodeRunSandbox(
            workspace,
            timeout_s=self.config.python_timeout_s,
            store=services.artifacts,
            output_limit=self.config.sandbox_output_limit,
            process_limits=self.config.process_limits,
        )
        registry = ToolRegistry()
        registry.register(sandbox.spec())
        registry.register(code_run.spec())
        # 数据阶段工具（与 API 侧 _build_tool_invoker 保持同构）：table_profile
        # 确定性画像 + 工作区四件套（ws_list 是数据节点画像前置的入口）。
        registry.register(table_profile_spec(workspace))
        # 观察不限长时 ws_read 一次读到文件末尾（与 API 侧 _build_tool_invoker 同口径）
        observation = limits.max_observation_chars if limits is not None else None
        read_window: dict[str, Any] = (
            {"read_chars": None, "max_read_chars": None}
            if observation is not None and is_unlimited(observation)
            else {}
        )
        for spec in sandbox_workspace_specs(workspace, code_run.probes, **read_window):
            registry.register(spec)
        # 方案阶段工具（§10.3 切片二，与 API 侧 _build_tool_invoker 同构）：卡片知识库
        # 两个只读工具，三路提议人子代理在会话里自主检索、顺链读卡。
        if knowledge_retrieval_enabled(snapshot.inputs):
            for spec in knowledge_tool_specs(self._knowledge):
                registry.register(spec)
        # 最小授权：允许列表与调用方层级封顶 execute；工具事件
        # 经引擎 record_external 落日志（序列分配必须留在引擎单路径上）。
        def record(event_type: EventType, payload: dict[str, Any]) -> None:
            if lane_id is not None:
                payload = {**payload, "lane_id": lane_id}
            engine.record_external(snapshot, event_type, payload)

        services.tools = RecordingInvoker(
            registry.with_allowlist(
                {
                    PythonSandbox.TOOL_NAME,
                    CodeRunSandbox.TOOL_NAME,
                    "table_profile",
                    "ws_list",
                    "ws_read",
                    "ws_write",
                    "env_probe",
                    KNOWLEDGE_SEARCH_TOOL,
                    KNOWLEDGE_READ_TOOL,
                }
            ),
            recorder=record,
            caller_max_tier="execute",
        )
        # 沙盒执行体（H3）：清洗/实验节点经监督者派发子代理；spawn 与结果
        # 审计走 record_external 落 TOOL_CALLED（payload.tool="subagent:<kind>"，
        # §8.3），与工具调用同一条事件序列（与 API 侧落 run.log 的定位同构）。
        def audit(payload: dict[str, Any]) -> None:
            record(EventType.TOOL_CALLED, payload)

        supervisor = services.extras.get("subagents")
        services.extras["subagents"] = supervisor.with_audit(audit) if supervisor else SubagentSupervisor(audit=audit)


class WorkerLoop:
    """Poll → claim → process. ``tick`` is the unit tests drive directly;
    ``run_forever`` is the real process entrypoint."""

    def __init__(self, runtime: WorkerRuntime) -> None:
        self.runtime = runtime

    def tick(self) -> str | None:
        self.runtime.queue.requeue_stale()
        job = self.runtime.queue.claim()
        if job is None:
            return None
        try:
            outcome = self.runtime.process_job(job)
        except Exception:
            self.runtime.queue.fail(job)
            return "job_error"
        if outcome == WorkerRuntime.LEASE_BUSY:
            self.runtime.queue.fail(job)  # someone is on it; try again later
        elif outcome == AdvanceOutcome.ADVANCED:
            self.runtime.queue.continue_job(job)
        else:
            self.runtime.queue.complete(job)
        return outcome

    def run_forever(self, idle_sleep_s: float = 1.0) -> None:  # pragma: no cover
        while True:
            if self.tick() is None:
                time.sleep(idle_sleep_s)


def default_config(repo_root: str | os.PathLike[str]) -> WorkerConfig:
    """Standard layout under the gitignored runs/ directory."""
    return WorkerConfig(root=Path(repo_root) / "runs" / "agent-runtime")
