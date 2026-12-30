"""Task run engine: executes one state-machine step at a time.

Durability contract: every event is emitted to the sink (which must persist
it) BEFORE it is applied to the snapshot. Consumers therefore never observe a
state the log cannot reproduce, and a crash between emit and apply is healed
by replaying the log.

Concurrency contract: one run is advanced by at most one caller at a time.
That mutual exclusion is owned by the worker's lease (backend/worker), not
by this engine.

Scheduling contract (design doc §6): "which state runs next" is asked of a
``Scheduler`` port. The default ``LinearScheduler`` is the historical
hard-coded WORK_SEQUENCE walk; ``GraphScheduler`` answers from a GraphSpec.
An optional shadow scheduler is asked the same question on the same snapshot
and any disagreement is recorded as a ``SchedulingDivergence`` — never acted
upon, never emitted as an event (§6.5: shadow equivalence is proven on the
control-flow event sequence, so the shadow must not touch it).
"""

from __future__ import annotations

import threading
import traceback
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from typing import Any

from .errors import AgentError, DeviceExecutionPending, ErrorCode
from .graph import (
    DivergenceHook,
    GraphScheduler,
    IterationRefused,
    LinearScheduler,
    Scheduler,
    SchedulingDivergence,
    ShadowComparator,
    modeling_v2,
)
from .lane_recovery import checkpoint_source, paper_repair_context, reusable_lanes
from .modeling_lanes import join_lanes, lane_context, lane_tables
from .models import INTERRUPTED_STEP_ERROR as INTERRUPTED_STEP_ERROR
from .models import AgentEvent, EventType, StepRun, StepStatus, TaskRunSnapshot
from .nodes import NodeContext, NodeRegistry, NodeResult
from .ports import Clock, EventSink, IdGenerator, NodeServices
from .reducer import apply_event
from .states import TaskState, WORK_SEQUENCE, WORK_STATES


@dataclass
class AdvanceOutcome:
    """Result of one ``advance`` call."""

    status: str
    snapshot: TaskRunSnapshot
    events: list[AgentEvent] = field(default_factory=list)

    ADVANCED = "advanced"
    COMPLETED = "completed"
    FAILED = "failed"
    REVIEW_REQUESTED = "review_requested"
    CANCELLED = "cancelled"
    IDLE = "idle"


class TaskRunEngine:
    def __init__(
        self,
        sink: EventSink,
        clock: Clock,
        ids: IdGenerator,
        nodes: NodeRegistry,
        services: NodeServices,
        scheduler: Scheduler | None = None,
        shadow: Scheduler | None = None,
        on_divergence: DivergenceHook | None = None,
        lane_parallelism: int = 1,
    ) -> None:
        if lane_parallelism < 1:
            raise ValueError("lane_parallelism must be positive")
        self._lane_parallelism = lane_parallelism
        # The API also uses this lock for usage and progress writes on its session.
        self._event_lock = services.extras.get("control_lock") or threading.RLock()
        self._sink = sink
        self._clock = clock
        self._ids = ids
        self._nodes = nodes
        self._services = services
        # 缺省 = 历史线性推进，行为逐字节不变；影子只观测（§6.5）。
        self._scheduler: Scheduler = scheduler or LinearScheduler()
        self._shadow = ShadowComparator(self._scheduler, shadow, on_divergence)

    @property
    def scheduler(self) -> Scheduler:
        return self._scheduler

    @property
    def shadow_divergences(self) -> list[SchedulingDivergence]:
        """主 / 影子调度器的分歧记录（无影子或从未分歧时为空）。"""
        return self._shadow.divergences

    # -- event plumbing ----------------------------------------------------

    def _record(
        self,
        snapshot: TaskRunSnapshot,
        event_type: EventType,
        payload: dict[str, Any],
        collected: list[AgentEvent],
    ) -> AgentEvent:
        with self._event_lock:
            event = AgentEvent(
                run_id=snapshot.run_id,
                seq=snapshot.last_event_seq + 1,
                event_type=event_type,
                payload=payload,
                created_at=self._clock.now_iso(),
            )
            self._sink.emit(event)  # persist first ...
            apply_event(snapshot, event)  # ... then advance the materialized state
            collected.append(event)
            return event

    def record_external(
        self,
        snapshot: TaskRunSnapshot,
        event_type: EventType,
        payload: dict[str, Any],
    ) -> AgentEvent:
        """Record an event produced OUTSIDE the engine loop (tool calls).

        Tool invokers must not write to the sink directly: seq allocation and
        snapshot application have to stay on the single emit→apply path or the
        engine would hand out duplicate sequence numbers afterwards. Only
        observability events are accepted; lifecycle events remain engine-only.
        """
        if event_type is not EventType.TOOL_CALLED:
            raise ValueError(f"external recording not allowed for {event_type}")
        return self._record(snapshot, event_type, payload, [])

    # -- lifecycle ---------------------------------------------------------

    def create_run(
        self,
        project_id: str,
        inputs: dict[str, Any] | None = None,
        run_id: str | None = None,
        *,
        review_patch_sha256: str = "",
    ) -> tuple[TaskRunSnapshot, list[AgentEvent]]:
        from .review_patch import pin_inputs

        inputs = pin_inputs(inputs or {}, self._scheduler, review_patch_sha256)
        snapshot = TaskRunSnapshot(
            run_id=run_id or self._ids.new_id("run"), project_id=project_id
        )
        events: list[AgentEvent] = []
        self._record(
            snapshot,
            EventType.RUN_CREATED,
            {"project_id": project_id, "inputs": inputs or {}},
            events,
        )
        return snapshot, events

    def advance(self, snapshot: TaskRunSnapshot) -> AdvanceOutcome:
        """Execute at most one step. Callers loop until a non-ADVANCED status."""
        events: list[AgentEvent] = []

        if snapshot.is_terminal:
            return AdvanceOutcome(AdvanceOutcome.IDLE, snapshot, events)
        if snapshot.cancel_requested:
            self._record(
                snapshot,
                EventType.RUN_FAILED,
                {"failed_state": snapshot.state.value, "error": "cancelled by user"},
                events,
            )
            return AdvanceOutcome(AdvanceOutcome.CANCELLED, snapshot, events)
        if snapshot.state is TaskState.NEEDS_REVIEW or snapshot.paused:
            return AdvanceOutcome(AdvanceOutcome.IDLE, snapshot, events)

        # A crash between publishing the join and dispatching its review/redo leaves
        # the completed lane records as the durable description of the pending gate.
        last = snapshot.steps[-1] if snapshot.steps else None
        if (last and last.lane_order and last.status is StepStatus.FAILED
                and last.state is snapshot.state and not snapshot.force_rerun):
            # STEP_FAILED and RUN_FAILED have separate durable checkpoints.
            self._record(snapshot, EventType.RUN_FAILED,
                         {"failed_state": last.state.value, "error": last.error or "step failed"}, events)
            return AdvanceOutcome(AdvanceOutcome.FAILED, snapshot, events)
        if (last and last.lane_order and last.status is StepStatus.SUCCEEDED
                and last.state is snapshot.state and not snapshot.force_rerun
                and last.state.value not in snapshot.review_decisions
                and any(r.get("review_reason") for r in last.lanes.values())):
            return self._after_success(snapshot, last, join_lanes(last), events)

        if (last and last.state is snapshot.state is TaskState.VALIDATING
                and last.status is StepStatus.SUCCEEDED and not snapshot.force_rerun
                and not last.lane_order and "validation_repair" in last.outputs):
            # A single-lane crash can also occur between STEP_SUCCEEDED and RUN_REDO/FAILED.
            repair = last.outputs["validation_repair"]
            pending = NodeResult.needs_review(
                reason=repair["reason"], outputs=last.outputs,
                review_meta={"gate": "G3", "automatic_resolution": True,
                             "impact": {"recommended": repair["recommended"]}},
            )
            return self._after_success(snapshot, last, pending, events)

        target = self._scheduler.select_target(snapshot)
        # 影子在同一份快照上作答，所以在改动快照之前问它。
        self._shadow.compare_target(snapshot, target)
        plan = snapshot.inputs.get("device_baseline")
        if target is TaskState.COMPLETED:
            self._record(snapshot, EventType.RUN_COMPLETED, {}, events)
            return AdvanceOutcome(AdvanceOutcome.COMPLETED, snapshot, events)

        if target is not snapshot.state:
            self._record(
                snapshot,
                EventType.STATE_CHANGED,
                {"from": snapshot.state.value, "to": target.value,
                 **({"force_rerun": True} if plan and target is TaskState.EXPERIMENTING else {})},
                events,
            )

        baseline = None
        if plan and target is TaskState.EXPERIMENTING:
            prepare = self._services.extras.get("prepare_device_baseline")
            baseline = prepare(plan) if prepare else NodeResult.failed("执行器未配置设备实验队列")
            if baseline is None:
                # Waiting for an external lease does not start an interruptible local step.
                return AdvanceOutcome(AdvanceOutcome.IDLE, snapshot, events)

        snapshot.force_rerun = False
        active = snapshot.steps[-1] if snapshot.steps else None
        continuing = False
        device_job = None
        if active and active.state is target and active.status is StepStatus.RUNNING:
            if not active.lane_order:
                device_job = self._device_job(active, None)
            continuing = bool(active.lane_order or device_job or self._has_checkpoint(active, None))
        if active and device_job and not self._device_ready(device_job):
            self._device_wait(snapshot, active, None, device_job, events)
            return AdvanceOutcome(AdvanceOutcome.IDLE, snapshot, events)
        questions: list[dict[str, Any]] = []
        failure = baseline if baseline and baseline.status == NodeResult.FAILED else None
        try:
            scheduler = self._scheduler
            # An open map keeps its semantics if the deployment's default later changes.
            if (continuing and active and active.lane_order) or (target in (TaskState.VALIDATING, TaskState.PAPER_WRITING) and
                              "lane_outputs" in snapshot.outputs.get("EXPERIMENTING", {})):
                if not getattr(getattr(scheduler, "spec", None), "maps", ()):
                    scheduler = GraphScheduler(modeling_v2())
            if isinstance(scheduler, GraphScheduler):
                questions = scheduler.runtime_inputs(snapshot, target)
        except AgentError as exc:
            failure = NodeResult.failed(str(exc), error_code=exc.code.value)
        initial_evidence = None
        if (target is TaskState.PAPER_WRITING and not plan and not continuing
                and failure is None and target.value not in snapshot.outputs):
            initial_evidence, redo = self._paper_preflight(snapshot)
            if redo is not None:
                self._record(snapshot, EventType.RUN_REDO, redo, events)
                return AdvanceOutcome(AdvanceOutcome.ADVANCED, snapshot, events)
        order = [q["id"] for q in questions]
        if continuing and active is not None:
            step = active
            if order != step.lane_order and failure is None:
                failure = NodeResult.failed("子问题输入与当前步骤记录不一致", error_code="E420")
        else:
            self._record(snapshot, EventType.STEP_STARTED, {
                "step_id": self._ids.new_id("step"), "state": target.value,
                "attempt": snapshot.attempts_for(target) + 1,
                **({"node_id": target.value.lower(), "lane_order": order} if order else {}),
                **(self._lane_checkpoints(snapshot, target, order) if order else {}),
            }, events)
            step = snapshot.steps[-1]
        step_id, attempt = step.step_id, step.attempt
        if failure is not None:
            result = failure
        elif questions:
            joined = self._advance_lanes(snapshot, step, questions, events)
            if isinstance(joined, str):
                return AdvanceOutcome(joined, snapshot, events)
            result = joined
        else:
            result = self._run_node(snapshot, target, step_id, attempt, initial_evidence)
            if isinstance(result, DeviceExecutionPending):
                self._device_wait(snapshot, step, None, result.job_id, events)
                return AdvanceOutcome(AdvanceOutcome.IDLE, snapshot, events)

        if result.status == NodeResult.SUCCEEDED or result.status == NodeResult.NEEDS_REVIEW:
            if plan and target is TaskState.MODEL_PLANNING:
                spec = plan["spec"]
                if spec.get("method") == "csv-views-v1":
                    names = "、".join(v["name"] for v in spec["views"])
                    note = f"设备将从原始 CSV 生成结果表：{names}。"
                elif spec.get("method") == "csv-completeness-v1":
                    note = f"本次方案将由设备统计 CSV 空白单元格，核对列为{'、'.join(spec['columns'])}。"
                else:
                    note = f"本次方案附带设备回归基线：{spec['x']} 预测 {spec['y']}，末尾留出 {spec['holdout_rows']} 行。"
                result = replace(result, outputs={**result.outputs, "device_baseline": plan},
                                 review_meta=({**result.review_meta, "device_baseline_note": note}
                                              if result.review_meta else None),
                                 review_reason=" ".join(filter(None, [result.review_reason, note])))
            if baseline is not None:
                summary = result.outputs.get("experiment_summary") or result.outputs.get("stdout_tail")
                result = replace(result, outputs={
                    **result.outputs, "device_baseline": baseline.outputs,
                    "experiment_summary": "\n".join(filter(None, [summary, baseline.outputs["summary"]])),
                })
            published = {ref.artifact_id for ref in step.artifacts}
            for artifact in result.artifacts:
                if artifact.artifact_id in published:
                    continue
                self._record(
                    snapshot,
                    EventType.ARTIFACT_PRODUCED,
                    {"step_id": step_id, "artifact": artifact.to_dict()},
                    events,
                )
                published.add(artifact.artifact_id)
            self._record(
                snapshot,
                EventType.STEP_SUCCEEDED,
                {
                    "step_id": step_id,
                    "outputs": result.outputs,
                    "metrics": result.metrics,
                    "artifact_ids": [a.artifact_id for a in result.artifacts],
                },
                events,
            )
            return self._after_success(snapshot, step, result, events)

        # failure path
        if step.status is not StepStatus.FAILED:
            self._record(snapshot, EventType.STEP_FAILED, {
                "step_id": step_id, "error": result.error or "step failed",
                **({"error_code": result.error_code} if result.error_code else {}),
            }, events)
        self._record(
            snapshot,
            EventType.RUN_FAILED,
            {"failed_state": target.value, "error": result.error or "step failed"},
            events,
        )
        return AdvanceOutcome(AdvanceOutcome.FAILED, snapshot, events)

    def _after_success(self, snapshot: TaskRunSnapshot, step: StepRun, result: NodeResult,
                       events: list[AgentEvent]) -> AdvanceOutcome:
        target, step_id, attempt = step.state, step.step_id, step.attempt
        # Graph v2 条件边：本步结果满足某条回退条件 → 图替人自动回退（RUN_REDO 带许可），
        # 先于闸门与前进。内部检验无法再修复时保留步骤证据，结束运行。
        # 没有条件边的图（linear-v1）什么都不发生，payload 逐字不变。
        auto_license, auto_refused = self._auto_iteration(snapshot, target, result, attempt)
        if auto_license is not None:
            redo_payload: dict[str, Any] = {
                "target_state": auto_license.target_state.value,
                "from_state": target.value,
                "reason": (
                    f"图 {auto_license.graph} 条件边自动回退："
                    + (result.review_reason or f"条件 {auto_license.edge.when} 成立")
                ),
                "auto": True,
            }
            redo_payload.update(auto_license.event_fields())
            self._record(snapshot, EventType.RUN_REDO, redo_payload, events)
            return AdvanceOutcome(AdvanceOutcome.ADVANCED, snapshot, events)
        if result.status == NodeResult.NEEDS_REVIEW:
            meta = result.review_meta or {}
            if target is TaskState.VALIDATING and meta.get("gate") == "G3" and meta.get("automatic_resolution"):
                # The step recorded the measurements successfully, but the run cannot publish them.
                detail = result.review_reason or "未解决的检验问题"
                if auto_refused is not None:
                    detail = f"已达到自动修复上限。{detail}"
                self._record(snapshot, EventType.RUN_FAILED, {
                    "failed_state": target.value,
                    "error": f"检验未通过，自动修复已停止。{detail}",
                }, events)
                return AdvanceOutcome(AdvanceOutcome.FAILED, snapshot, events)
            review_payload: dict[str, Any] = {
                "reason": result.review_reason or "review requested",
                "requested_by_step": step_id,
                "resume_state": target.value,
            }
            if result.review_meta:
                # 闸门元数据（闸门号/选项/证据）只在节点声明时携带；
                # 缺省时载荷与历史版本逐字节一致（金轨迹稳定）。
                review_payload["gate"] = dict(result.review_meta)
            if auto_refused is not None:
                # 自动回退的轮次已用尽：闸门卡片上要看得到「图已替你重做过几轮」
                review_payload["iteration"] = {"code": auto_refused.code.value, **auto_refused.context}
            budget = self._iteration_budget(snapshot, target)
            if budget:
                # 有迭代边的图：闸门上每个「回退到某阶段」此刻还剩几轮随卡片下发，
                # 用尽的项人在点之前就看得到；v1 图没有迭代边，键不出现、payload 不变
                review_payload["iteration_budget"] = budget
            gate_id = (result.review_meta or {}).get("gate")
            self._shadow.check_gate(
                snapshot, target, str(gate_id) if gate_id is not None else None
            )
            self._record(
                snapshot,
                EventType.REVIEW_REQUESTED,
                review_payload,
                events,
            )
            return AdvanceOutcome(AdvanceOutcome.REVIEW_REQUESTED, snapshot, events)
        return AdvanceOutcome(AdvanceOutcome.ADVANCED, snapshot, events)

    def run_until_blocked(
        self, snapshot: TaskRunSnapshot, max_steps: int = 32
    ) -> AdvanceOutcome:
        """Drive a run until it completes, fails, pauses or asks for review.

        ``max_steps`` bounds the loop so a misbehaving node registry cannot
        spin forever (loop-budget rule for agent runtimes).
        """
        outcome = AdvanceOutcome(AdvanceOutcome.IDLE, snapshot)
        for _ in range(max_steps):
            outcome = self.advance(snapshot)
            if outcome.status != AdvanceOutcome.ADVANCED:
                return outcome
        return outcome

    def heal_interrupted(self, snapshot: TaskRunSnapshot) -> list[AgentEvent]:
        """Fail dangling RUNNING steps left behind by a crashed executor.

        Callers must hold the run's mutual exclusion (worker lease) so a
        RUNNING step provably has no live executor. The run itself stays in
        its work state; the next ``advance`` re-runs the step as attempt+1.
        """
        events: list[AgentEvent] = []
        for step in snapshot.steps:
            if (step.status is StepStatus.RUNNING and not step.lane_order
                    and not self._device_job(step, None) and not self._has_checkpoint(step, None)):
                self._record(
                    snapshot,
                    EventType.STEP_FAILED,
                    {
                        "step_id": step.step_id,
                        "error": INTERRUPTED_STEP_ERROR,
                    },
                    events,
                )
        return events

    def fail_run(self, snapshot: TaskRunSnapshot, error: str) -> list[AgentEvent]:
        """Fail the run from its current work state without running another step.

        For supervisors that see a hopeless situation *between* steps — e.g. the
        executor keeps dying mid-step and every automatic re-run burns another
        model call. Any dangling step must already be settled (``heal_interrupted``).
        Terminal and review-gated snapshots are left untouched; ``retry`` re-enters
        the failed state as usual.
        """
        events: list[AgentEvent] = []
        if snapshot.is_terminal or snapshot.state is TaskState.NEEDS_REVIEW:
            return events
        self._record(
            snapshot,
            EventType.RUN_FAILED,
            {"failed_state": snapshot.state.value, "error": error},
            events,
        )
        return events

    # -- control actions ---------------------------------------------------

    def request_pause(self, snapshot: TaskRunSnapshot) -> list[AgentEvent]:
        events: list[AgentEvent] = []
        if not snapshot.is_terminal and not snapshot.paused:
            self._record(snapshot, EventType.RUN_PAUSED, {}, events)
        return events

    def resume(self, snapshot: TaskRunSnapshot) -> list[AgentEvent]:
        events: list[AgentEvent] = []
        if snapshot.paused:
            self._record(snapshot, EventType.RUN_RESUMED, {}, events)
        return events

    def request_cancel(self, snapshot: TaskRunSnapshot) -> list[AgentEvent]:
        events: list[AgentEvent] = []
        if not snapshot.is_terminal and not snapshot.cancel_requested:
            self._record(snapshot, EventType.RUN_CANCELLED, {}, events)
        return events

    def resolve_review(
        self,
        snapshot: TaskRunSnapshot,
        approved: bool,
        reason: str | None = None,
        resume_state: TaskState | None = None,
        rerun: bool | None = None,
    ) -> list[AgentEvent]:
        """Resolve a pending human review.

        Default is forward-only, unchanged: approval resumes the requesting
        state (whose step already succeeded), so the next ``advance`` moves on
        to the following stage; rejection fails the run (retry can re-enter).

        Sending the run BACKWARDS is now supported in two cases (ADR-0013):
        resolving a revision review, or passing ``resume_state`` to override
        the restart point. Both mean the target's previous attempt already
        SUCCEEDED, which ``_select_target`` would otherwise read as "done,
        move on" — so the event carries ``rerun`` to force a fresh pass. The
        key is omitted when it is not needed, keeping forward-only payloads
        byte-identical to earlier versions (golden traces stay stable).

        ``rerun`` makes the intent explicit when inference cannot: a gate may
        offer "redo THIS stage" (G4's 退回修改 restarts PAPER_WRITING, the very
        state that raised the gate), which looks exactly like a forward
        approval to the inference above. Callers resolving a ``redo:<STATE>``
        option pass ``rerun=True``; ``None`` keeps the inferred behaviour.
        """
        if snapshot.state is not TaskState.NEEDS_REVIEW or snapshot.review is None:
            raise ValueError("no pending review to resolve")
        review = snapshot.review
        resume = resume_state or review.resume_state
        if approved and resume not in WORK_STATES:
            raise ValueError(f"{resume.value} is not a work state")
        payload: dict[str, Any] = {
            "approved": approved,
            "resume_state": resume.value,
            "reason": reason,
        }
        if rerun is None:
            rerun = review.revision_round > 0 or resume is not review.resume_state
        if approved and rerun:
            # 回退 / 原地重做是图的迭代边（Graph v2）：有迭代边的图放行或拒绝，v1 图不裁；
            # 放行的许可（哪条边 / 第几轮 / 上限）记进事件，v1 图没有许可、payload 不变
            source = WORK_SEQUENCE[-1] if review.revision_round > 0 else review.resume_state
            license = self._license_iteration(snapshot, source, resume)
            payload["rerun"] = True
            if license is not None:
                payload.update(license.event_fields())
        if review.revision_round > 0:
            # Which gate this was cannot be recovered from the pair of states
            # alone, and the projection layer needs to know: declining a
            # revision restores COMPLETED, declining a node-raised gate fails
            # the run. Omitted for node-raised gates, so their payloads stay
            # byte-identical to earlier versions.
            payload["revision_round"] = review.revision_round
        events: list[AgentEvent] = []
        self._record(snapshot, EventType.REVIEW_RESOLVED, payload, events)
        return events

    def request_revision(
        self,
        snapshot: TaskRunSnapshot,
        target_state: TaskState,
        reason: str,
        note_id: str | None = None,
    ) -> list[AgentEvent]:
        """Open a revision round on a finished run (ADR-0013).

        A completed run is not a dead end: the user can ask for changes and
        have the work actually redone. This suspends the run into the review
        gate carrying the stage they want to restart from, so the restart
        point is confirmed by a human before anything is re-run — redoing from
        problem analysis and redoing from paper writing differ by an order of
        magnitude in cost. Approving lands the run on ``target_state`` and
        re-runs it and every stage after it.

        ``note_id`` links the round to the run note holding the user's actual
        wording, which the projection layer shows as the gate's evidence.
        """
        if snapshot.state is not TaskState.COMPLETED:
            raise ValueError("revision rounds are only valid for a completed run")
        if target_state not in WORK_STATES:
            raise ValueError(f"{target_state.value} is not a work state")
        # 修订 = 从末节点回到目标阶段的迭代边：提出时就裁，不让人先答应再被拒
        license = self._license_iteration(snapshot, WORK_SEQUENCE[-1], target_state)
        payload: dict[str, Any] = {
            "target_state": target_state.value,
            "reason": reason,
            "round": snapshot.revision_round + 1,
        }
        if note_id is not None:
            payload["note_id"] = note_id
        if license is not None:
            payload.update(license.event_fields())
            # 修订门列六个起点：每个此刻还剩几轮一并下发，用尽的起点在门里就说清
            budget = self._iteration_budget(snapshot, WORK_SEQUENCE[-1])
            if budget:
                payload["iteration_budget"] = budget
        events: list[AgentEvent] = []
        self._record(snapshot, EventType.REVISION_REQUESTED, payload, events)
        return events

    def reassign_device_baseline(self, snapshot: TaskRunSnapshot, device_id: str) -> AgentEvent:
        plan = snapshot.inputs.get("device_baseline")
        if not plan or not device_id or device_id == plan["device_id"]:
            raise ValueError("设备改派需要现有基线和不同的目标设备")
        return self._record(snapshot, EventType.DEVICE_BASELINE_REASSIGNED, {
            "from_device_id": plan["device_id"], "device_id": device_id,
            "assignment_version": plan.get("assignment_version", 1) + 1,
        }, [])

    def retry(self, snapshot: TaskRunSnapshot, *, resume_completed_lanes: bool = False) -> list[AgentEvent]:
        if snapshot.state is not TaskState.FAILED or snapshot.failure is None:
            raise ValueError("retry is only valid for a failed run")
        events: list[AgentEvent] = []
        last = snapshot.steps[-1] if snapshot.steps else None
        payload = {"target_state": snapshot.failure.state.value}
        if (resume_completed_lanes and last and last.state is snapshot.failure.state
                and last.status is StepStatus.FAILED and last.failed_lane_id and last.lanes
                and not snapshot.inputs.get("device_baseline")):
            payload["resume_lanes_from"] = last.step_id
        self._record(
            snapshot,
            EventType.RUN_RETRIED,
            payload,
            events,
        )
        return events

    def redo(
        self,
        snapshot: TaskRunSnapshot,
        target_state: TaskState,
        reason: str,
        note_id: str | None = None,
    ) -> list[AgentEvent]:
        """Send an unfinished run back to ``target_state`` and redo from there (ADR-0019).

        Unlike ``request_revision`` this lands directly on the target: the
        caller (the conversational control plane) has already obtained the
        user's confirmation, so there is no gate to open. Valid from any work
        state — running or paused — as well as FAILED and NEEDS_REVIEW; a
        pending review is dropped and steps still RUNNING are closed as
        CANCELLED (their executor's late writes are discarded downstream).
        COMPLETED keeps going through the revision gate.
        """
        if snapshot.state is TaskState.COMPLETED or snapshot.state is TaskState.CREATED:
            raise ValueError(f"redo is not valid for a run in {snapshot.state.value}")
        if target_state not in WORK_STATES:
            raise ValueError(f"{target_state.value} is not a work state")
        # 从当前所在阶段（失败 / 待审时取最近一步的阶段）回到目标阶段：按迭代边裁定
        source = snapshot.steps[-1].state if snapshot.steps else target_state
        license = self._license_iteration(snapshot, source, target_state)
        payload: dict[str, Any] = {
            "target_state": target_state.value,
            "from_state": snapshot.state.value,
            "reason": reason,
        }
        if note_id is not None:
            payload["note_id"] = note_id
        if license is not None:
            payload.update(license.event_fields())
        events: list[AgentEvent] = []
        self._record(snapshot, EventType.RUN_REDO, payload, events)
        return events

    # -- internals ----------------------------------------------------------

    def _auto_iteration(
        self, snapshot: TaskRunSnapshot, state: TaskState, result: NodeResult, attempt: int
    ) -> tuple[Any, Any]:
        """一步成功后问调度器要不要按条件边自动回退：(许可 | None, E430 拒绝 | None)。

        只有会裁的调度器（``auto_iteration``）参与；影子不问（裁定可能抛异常改主路径）。
        E430 不是错误而是「自动轮次用尽、交人」——原样带回给闸门 payload。
        """
        judge = getattr(self._scheduler, "auto_iteration", None)
        if not callable(judge):
            return None, None
        try:
            return judge(snapshot, state, result.outputs, result.review_meta, attempt), None
        except IterationRefused as exc:
            return None, exc

    def _license_iteration(
        self, snapshot: TaskRunSnapshot, source: TaskState, target: TaskState
    ) -> Any:
        """回退 / 原地重做前问调度器：有迭代边的图放行或拒绝（E410 / E430），其它调度器不裁。

        放行时返回调度器给的许可（``IterationLicense``：边 / 第几轮 / 上限），不裁给 None。
        影子调度器不参与裁定：裁定会抛异常改主路径，而影子的纪律是永不改主路径。
        """
        license = getattr(self._scheduler, "license_iteration", None)
        if callable(license):
            return license(snapshot, source, target)
        check = getattr(self._scheduler, "check_iteration", None)
        if callable(check):
            check(snapshot, source, target)
        return None

    def _iteration_budget(self, snapshot: TaskRunSnapshot, source: TaskState) -> dict[str, Any]:
        """闸门开出前问调度器：从 ``source`` 回退到各阶段此刻各剩几轮（不裁的调度器给空）。"""
        budget = getattr(self._scheduler, "iteration_budget", None)
        if not callable(budget):
            return {}
        return dict(budget(snapshot, source) or {})

    def _device_job(self, step: StepRun, lane: str | None) -> str | None:
        if step.state is not TaskState.EXPERIMENTING:
            return None
        # The queue can commit just before the waiting event, or a node may have
        # consumed one result and durably queued another before the executor exits.
        checkpoint = self._services.extras.get("device_checkpoint_job")
        if checkpoint:
            with self._event_lock:
                job: str | None = checkpoint(step.step_id, lane)
            if job:
                return job
        return step.device_waits.get(lane or "", {}).get("job_id")

    def _device_ready(self, job_id: str) -> bool:
        ready = self._services.extras.get("device_execution_ready")
        with self._event_lock:
            return bool(ready and ready(job_id))

    def _has_checkpoint(self, step: StepRun, lane: str | None) -> bool:
        check = self._services.extras.get("device_has_checkpoint")
        if step.state is TaskState.EXPERIMENTING and check:
            with self._event_lock:
                return bool(check(step.step_id, lane))
        return False

    def _device_wait(
        self, snapshot: TaskRunSnapshot, step: StepRun, lane: str | None,
        job_id: str, events: list[AgentEvent], workspace: str | None = None,
    ) -> None:
        if step.device_waits.get(lane or "", {}).get("job_id") != job_id:
            self._record(snapshot, EventType.STEP_WAITING_FOR_DEVICE, {
                "step_id": step.step_id, "job_id": job_id,
                **({"lane_id": lane, "workspace": workspace} if lane is not None else {}),
            }, events)

    def _paper_preflight(
        self, snapshot: TaskRunSnapshot,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Check registered inputs before creating a paper workspace or starting a draft."""
        inspect = self._services.extras.get("paper_source_preflight")
        if (not callable(inspect) or not isinstance(self._scheduler, GraphScheduler)
                or self._scheduler.spec.workflow_version != "modeling-v2"):
            return None, None
        try:
            evidence, repair = inspect(snapshot.outputs, self._services)
        except Exception:
            # A read outage is not evidence of damage. Use the regular node error path.
            return None, None
        if not repair:
            return evidence, None
        state = TaskState.PAPER_WRITING
        target = repair["target_state"]
        result = NodeResult.succeeded(outputs={"source_repair_target": target})
        permit, _ = self._auto_iteration(snapshot, state, result, snapshot.attempts_for(state) + 1)
        if permit is None or permit.target_state is None or permit.target_state.value != target:
            return evidence, None
        return None, {
            "target_state": target, "from_state": state.value, "auto": True,
            "reason": "写作前核验发现已采用的原始证据缺失或损坏，先修复来源再撰写论文",
            "paper_source_repair": {"problems": repair["problems"]},
            **permit.event_fields(),
        }

    def _lane_checkpoints(
        self, snapshot: TaskRunSnapshot, state: TaskState, order: list[str],
    ) -> dict[str, Any]:
        source = checkpoint_source(snapshot, state)
        if source is None or source.lane_order != order:
            return {}
        verify = self._services.extras.get("verify_lane_checkpoints")
        if not callable(verify):
            # Preserve legacy in-memory retry semantics. Automatic source repair
            # always requires a verifier, even when the step succeeded previously.
            if source.status is StepStatus.FAILED:
                return {"resume_lanes_from": source.step_id}
            return {}
        paper = paper_repair_context(snapshot) if source.status is StepStatus.SUCCEEDED else None
        candidates = verify(source, paper)
        keep = reusable_lanes(snapshot, source, candidates)
        if not keep:
            return {}
        return {"resume_lanes_from": source.step_id, "resume_lane_ids": keep}

    def _advance_lanes(
        self, snapshot: TaskRunSnapshot, step: StepRun, questions: list[dict[str, Any]],
        events: list[AgentEvent],
    ) -> NodeResult | str:
        """Checkpoint ready questions as they finish and publish only a complete join."""
        remaining = {q["id"]: q for q in questions if q["id"] not in step.lanes}
        identity = {"node_id": step.state.value.lower(), "step_id": step.step_id}
        resumed: dict[str, str] = {}
        checked: set[str] = set()
        waiting: set[str] = set()

        def can_dispatch() -> bool:
            return step.status is StepStatus.RUNNING and not snapshot.paused

        def ready(slots: int) -> list[dict[str, Any]]:
            available: list[dict[str, Any]] = []
            if not can_dispatch():
                return available
            for key, question in remaining.items():
                if len(available) >= slots:
                    break
                if key in waiting or not all(dep in step.lanes for dep in question["depends_on"]):
                    continue
                if key not in checked:
                    checked.add(key)
                    job = self._device_job(step, key)
                    if job or self._has_checkpoint(step, key):
                        workspace = step.device_lane_workspaces[key]
                        if job and not self._device_ready(job):
                            self._device_wait(snapshot, step, key, job, events, workspace)
                            waiting.add(key)
                            continue
                        resumed[key] = workspace
                available.append(question)
            return available

        def start(key: str) -> str | None:
            with self._event_lock:
                if not can_dispatch():
                    return None
                del remaining[key]
                if key in resumed:
                    return resumed[key]
                workspace = f"{step.step_id}/{snapshot.last_event_seq + 1}/{self._ids.new_id('lane')}"
                payload = {**identity, "lane_id": key}
                if step.state is TaskState.EXPERIMENTING and (
                    self._services.extras.get("device_checkpoint_job")
                    or self._services.extras.get("device_has_checkpoint")
                ):
                    payload["workspace"] = workspace
                self._record(snapshot, EventType.LANE_STARTED, payload, events)
                return workspace

        def checkpoint(key: str, workspace: str, result: NodeResult | DeviceExecutionPending) -> NodeResult | None:
            fingerprint = self._services.extras.get("lane_workspace_digest")
            digest = None
            if (callable(fingerprint) and step.state is TaskState.EXPERIMENTING
                    and not isinstance(result, DeviceExecutionPending)
                    and result.status in (NodeResult.SUCCEEDED, NodeResult.NEEDS_REVIEW)):
                digest = fingerprint(workspace)
            with self._event_lock:
                # A concurrent cancel or redo has already closed this attempt.
                if step.status is not StepStatus.RUNNING:
                    return None
                if isinstance(result, DeviceExecutionPending):
                    self._device_wait(snapshot, step, key, result.job_id, events, workspace)
                    return None
                if result.status not in (NodeResult.SUCCEEDED, NodeResult.NEEDS_REVIEW):
                    failure = NodeResult.failed(
                        f"[E440] 子问题 {key} 的{step.state.value}失败：{result.error}",
                        error_code=ErrorCode.GRAPH_JOIN_FAILED.value,
                    )
                    # Persist the failed join before waiting for in-flight siblings.
                    self._record(snapshot, EventType.STEP_FAILED, {
                        "step_id": step.step_id, "lane_id": key, "error": failure.error,
                        "error_code": failure.error_code,
                        **({"repair_source": result.repair_source.to_dict()} if result.repair_source else {}),
                    }, events)
                    return failure
                record = {
                    "outputs": result.outputs, "workspace": workspace, "review_meta": result.review_meta,
                    "review_reason": result.review_reason, "artifacts": [a.to_dict() for a in result.artifacts],
                }
                if digest:
                    record["workspace_sha256"] = digest
                self._record(snapshot, EventType.LANE_SUCCEEDED, {**identity, "lane_id": key, "result": record}, events)
                return None

        available = ready(self._lane_parallelism)
        if len(available) == 1:
            question = available[0]
            key = question["id"]
            workspace = start(key)
            if workspace is None:
                return AdvanceOutcome.IDLE
            failure = checkpoint(key, workspace, self._run_lane(snapshot, step, question, workspace, key in resumed))
            if failure is not None:
                return failure
        elif available:
            pending: dict[Future[NodeResult | DeviceExecutionPending], tuple[str, str]] = {}
            with ThreadPoolExecutor(max_workers=self._lane_parallelism, thread_name_prefix="omm-lane") as pool:
                while available or pending:
                    for question in available:
                        key = question["id"]
                        workspace = start(key)
                        if workspace is None:
                            break
                        future = pool.submit(self._run_lane, snapshot, step, question, workspace, key in resumed)
                        pending[future] = (key, workspace)
                    if not pending:
                        break
                    completed, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in completed:
                        key, workspace = pending.pop(future)
                        failure = checkpoint(key, workspace, future.result())
                        if failure is not None:
                            return failure
                    available = ready(self._lane_parallelism - len(pending))
        if can_dispatch() and len(step.lanes) == len(questions):
            return join_lanes(step)
        if step.device_waits and not ready(1):
            return AdvanceOutcome.IDLE
        return AdvanceOutcome.ADVANCED

    def _run_lane(
        self, snapshot: TaskRunSnapshot, step: StepRun, question: dict[str, Any], workspace: str,
        resume: bool = False,
    ) -> NodeResult | DeviceExecutionPending:
        key = question["id"]
        services = self._services
        try:
            ctx = lane_context(snapshot, step, question)
            factory = services.extras.get("lane_services")
            if factory is not None:
                source = snapshot.outputs.get("EXPERIMENTING", {}).get("lane_workspaces", {}).get(key)
                deps = {dep: lane_tables(step.lanes[dep], step.state) for dep in question["depends_on"]}
                services = factory(workspace, source if step.state is TaskState.VALIDATING else None, deps,
                                   lane_id=key, **({"resume": True} if resume else {}))
            elif services.tools is not None:
                raise ValueError("分支未绑定独立工作区")
            return self._invoke(ctx, services)
        except Exception as exc:
            return NodeResult.failed(str(exc))

    def _run_node(
        self, snapshot: TaskRunSnapshot, state: TaskState, step_id: str, attempt: int,
        initial_evidence: dict[str, Any] | None = None,
    ) -> NodeResult | DeviceExecutionPending:
        ctx = NodeContext.for_step(snapshot, state, step_id, attempt)
        services = self._services
        factory = services.extras.get("lane_services")
        if state is TaskState.PAPER_WRITING and factory and "lane_outputs" in snapshot.outputs.get("VALIDATING", {}):
            deps = {}
            for upstream in (TaskState.EXPERIMENTING, TaskState.VALIDATING):
                step = next(s for s in reversed(snapshot.steps) if s.state is upstream and s.status is StepStatus.SUCCEEDED)
                for key in step.lane_order:
                    deps[f"{upstream.value}/{key}"] = lane_tables(step.lanes[key], upstream)
            try:
                services = factory(f"{step_id}/paper/{snapshot.last_event_seq}", None, deps, paper=True)
            except Exception as error:
                return NodeResult.failed(f"准备论文分支数据失败：{error}")
            ctx = replace(ctx, prior_outputs={**ctx.prior_outputs, "EXPERIMENTING": {
                **ctx.prior_outputs["EXPERIMENTING"], "experiment_summary":
                str(ctx.prior_outputs["EXPERIMENTING"].get("experiment_summary", "")) + "\n" +
                "\n".join(f"{label} 数据：data/lane-inputs/{i}/" for i, label in enumerate(deps, 1))
            }})
        if initial_evidence is not None:
            services = replace(
                services, extras={**services.extras, "paper_initial_evidence": initial_evidence}
            )
        return self._invoke(ctx, services)

    def _invoke(self, ctx: NodeContext, services: NodeServices) -> NodeResult | DeviceExecutionPending:
        node = self._nodes.get(ctx.state)
        if node is None:
            return NodeResult.failed(f"no node registered for state {ctx.state.value}")
        try:
            return node.run(ctx, services)
        except DeviceExecutionPending as pending:
            if ctx.state is TaskState.EXPERIMENTING:
                return pending
            return NodeResult.failed("设备执行等待仅适用于实验阶段")
        except AgentError as error:
            # 目录内的失败（D2.1）：人话 + 码进 STEP_FAILED，不是一段 traceback
            return NodeResult.failed(str(error), error_code=error.code.value)
        except Exception:  # noqa: BLE001 - a node crash must fail the step, not the loop
            return NodeResult.failed(
                "node raised:\n" + traceback.format_exc(limit=8)
            )
