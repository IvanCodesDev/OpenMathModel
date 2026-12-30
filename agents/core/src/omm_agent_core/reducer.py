"""Single event reducer shared by the engine and by replay/recovery.

The event log is the only source of truth for a run. The engine mutates a
snapshot exclusively by applying events through ``apply_event`` — the same
function replay uses — so "live" state and "recovered" state cannot diverge
by construction.
"""

from __future__ import annotations

from collections.abc import Iterable
from copy import deepcopy
from typing import Any

from .lane_recovery import checkpoint_source, reusable_lanes
from .models import (
    AgentEvent,
    ArtifactRef,
    EventType,
    Failure,
    ReviewRequest,
    StepRun,
    StepStatus,
    TaskRunSnapshot,
)
from .states import WORK_SEQUENCE, WORK_STATES, TaskState, assert_transition


class SequenceError(Exception):
    """Event does not continue the snapshot's sequence (gap, dupe or reorder)."""


class ReduceError(Exception):
    """Event is structurally valid but illegal for the current snapshot."""


def apply_event(snapshot: TaskRunSnapshot, event: AgentEvent) -> TaskRunSnapshot:
    """Apply one event in place. Sequence must be strictly last_event_seq + 1.

    Deduplication of at-least-once deliveries is a SINK concern; by the time
    events reach the reducer they must form a gapless ordered stream.
    """
    if event.run_id != snapshot.run_id:
        raise ReduceError(
            f"event run_id {event.run_id!r} does not match snapshot {snapshot.run_id!r}"
        )
    if event.seq != snapshot.last_event_seq + 1:
        raise SequenceError(
            f"expected seq {snapshot.last_event_seq + 1}, got {event.seq}"
        )

    handler = _HANDLERS.get(event.event_type)
    if handler is None:
        raise ReduceError(f"no reducer for event type {event.event_type}")
    handler(snapshot, event)

    snapshot.last_event_seq = event.seq
    snapshot.updated_at = event.created_at
    return snapshot


def replay_events(
    run_id: str, project_id: str, events: Iterable[AgentEvent]
) -> TaskRunSnapshot:
    """Rebuild a snapshot from scratch by folding the event log."""
    snapshot = TaskRunSnapshot(run_id=run_id, project_id=project_id)
    for event in events:
        apply_event(snapshot, event)
    return snapshot


# --------------------------------------------------------------------------
# Per-event handlers
# --------------------------------------------------------------------------


def _require_step(snapshot: TaskRunSnapshot, step_id: str) -> StepRun:
    step = snapshot.find_step(step_id)
    if step is None:
        raise ReduceError(f"unknown step_id {step_id!r}")
    return step


def _on_run_created(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    if snapshot.last_event_seq != 0:
        raise ReduceError("RUN_CREATED must be the first event of a run")
    snapshot.project_id = event.payload["project_id"]
    snapshot.inputs = dict(event.payload.get("inputs") or {})
    snapshot.state = TaskState.CREATED
    snapshot.created_at = event.created_at


def _on_device_reassigned(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    plan = snapshot.inputs.get("device_baseline")
    payload = event.payload
    if (not plan or plan["device_id"] != payload["from_device_id"]
            or plan.get("assignment_version", 1) + 1 != payload["assignment_version"]):
        raise ReduceError("设备改派记录与当前指派版本不一致")
    snapshot.inputs["device_baseline"] = {
        **plan, "device_id": payload["device_id"], "selection": "reassigned",
        "assignment_version": payload["assignment_version"],
    }


def _on_state_changed(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    target = TaskState(event.payload["to"])
    assert_transition(snapshot.state, target)
    snapshot.state = target
    if event.payload.get("force_rerun"):
        # External device input can keep the run here across ticks before STEP_STARTED.
        snapshot.force_rerun = True


def _on_step_started(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    payload = event.payload
    state = TaskState(payload["state"])
    if state is not snapshot.state:
        raise ReduceError(
            f"step for state {state.value} started while run is in {snapshot.state.value}"
        )
    # 新步骤开始意味着 retry 已被兑现；清掉重跑标志，重放才能收敛（否则每次
    # 重放 RUN_RETRIED 都会重新置位，导致该状态被无限重跑）。
    saved_lanes = {}
    published = []
    if origin := payload.get("resume_lanes_from"):
        previous = checkpoint_source(snapshot, state)
        if (previous is None or origin != previous.step_id
                or previous.lane_order != payload.get("lane_order")
                or previous.attempt + 1 != payload["attempt"]):
            raise ReduceError("lane checkpoints do not belong to the retried step")
        if "resume_lane_ids" not in payload and previous.status is StepStatus.FAILED:
            saved_lanes = deepcopy(previous.lanes)  # Legacy, all-or-nothing retry.
        else:
            keys = payload.get("resume_lane_ids")
            if (not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys)
                    or keys != reusable_lanes(snapshot, previous, set(keys))):
                raise ReduceError("invalid or dependency-incomplete lane checkpoints")
            saved_lanes = {k: deepcopy(previous.lanes[k]) for k in keys}
        # A successful join already published these IDs. Carry their original
        # references through subsequent retries without issuing duplicate events.
        refs = {raw["artifact_id"]: raw for record in saved_lanes.values()
                for raw in record.get("artifacts", ())}
        published = [
            ref for ref in previous.artifacts if refs.get(ref.artifact_id) == ref.to_dict()
        ]
    elif "resume_lane_ids" in payload:
        raise ReduceError("lane checkpoints require an origin")
    snapshot.retry_lane_step_id = None
    snapshot.force_rerun = False
    # 该状态重新执行时，其历史闸门决策随旧产出一并失效（新产出需要新决策）。
    snapshot.review_decisions.pop(state.value, None)
    snapshot.steps.append(
        StepRun(
            step_id=payload["step_id"],
            state=state,
            attempt=int(payload["attempt"]),
            status=StepStatus.RUNNING,
            started_at=event.created_at,
            lane_order=list(payload.get("lane_order", [])),
            lanes=saved_lanes,
            artifacts=published,
        )
    )


def _on_artifact_produced(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    step = _require_step(snapshot, event.payload["step_id"])
    step.artifacts.append(ArtifactRef.from_dict(event.payload["artifact"]))


def _on_device_wait(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    payload = event.payload
    step = _require_step(snapshot, payload["step_id"])
    lane = payload.get("lane_id")
    if (
        step.status is not StepStatus.RUNNING or step.state is not TaskState.EXPERIMENTING
        or (lane not in step.lane_order if step.lane_order else lane is not None)
        or lane in step.lanes or not isinstance(payload.get("job_id"), str) or not payload["job_id"]
    ):
        raise ReduceError("device wait outside an active experiment")
    entry = {"job_id": payload["job_id"]}
    if lane is not None:
        workspace = payload.get("workspace")
        if not workspace or workspace != step.device_lane_workspaces.get(lane, workspace):
            raise ReduceError("device wait must identify the active lane workspace")
        entry["workspace"] = workspace
        step.device_lane_workspaces[lane] = workspace
    step.device_waits[lane or ""] = entry


def _on_lane_event(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    payload = event.payload
    step = _require_step(snapshot, payload["step_id"])
    key = payload["lane_id"]
    if step.status is not StepStatus.RUNNING or key not in step.lane_order or key in step.lanes:
        raise ReduceError("lane event outside the active step or already completed")
    questions = snapshot.outputs.get(TaskState.PROBLEM_ANALYSIS.value, {}).get("subquestions", [])
    question = next((q for q in questions if q["id"] == key), None)
    if question is None or any(dep not in step.lanes for dep in question["depends_on"]):
        raise ReduceError("lane event outside the active step or dependency order")
    if event.event_type is EventType.LANE_STARTED and "workspace" in payload:
        step.device_lane_workspaces[key] = payload["workspace"]
    if event.event_type is EventType.LANE_SUCCEEDED:
        step.lanes[key] = dict(payload["result"])
        step.device_waits.pop(key, None)
        step.device_lane_workspaces.pop(key, None)


def _on_step_succeeded(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    payload = event.payload
    step = _require_step(snapshot, payload["step_id"])
    if step.lane_order and set(step.lanes) != set(step.lane_order):
        raise ReduceError("stage completed before all lanes succeeded")
    step.status = StepStatus.SUCCEEDED
    step.device_waits.clear()
    step.device_lane_workspaces.clear()
    step.ended_at = event.created_at
    step.outputs = dict(payload.get("outputs") or {})
    step.metrics = dict(payload.get("metrics") or {})
    bucket = snapshot.outputs.setdefault(step.state.value, {})
    bucket.update(step.outputs)


def _on_step_failed(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    payload = event.payload
    step = _require_step(snapshot, payload["step_id"])
    step.status = StepStatus.FAILED
    step.device_waits.clear()
    step.device_lane_workspaces.clear()
    step.ended_at = event.created_at
    step.error = payload.get("error")
    if payload.get("lane_id") in step.lane_order:
        step.failed_lane_id = payload["lane_id"]
        if payload.get("repair_source"):
            source = ArtifactRef.from_dict(payload["repair_source"])
            if source.kind == "code" and source.producer_step == step.step_id:
                step.failed_lane_source = source


def _on_review_requested(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    payload = event.payload
    assert_transition(snapshot.state, TaskState.NEEDS_REVIEW)
    snapshot.review = ReviewRequest(
        reason=payload["reason"],
        requested_by_step=payload["requested_by_step"],
        resume_state=TaskState(payload["resume_state"]),
    )
    snapshot.state = TaskState.NEEDS_REVIEW


def _on_revision_requested(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    """修订回合（ADR-0013）：已完成的运行重新打开，挂进评审门等人确认起点。

    不直接落到目标阶段，是因为重做起点必须经人确认——从问题分析重做和从论文
    撰写重做，花费与耗时差一个数量级。``target_state`` 只是服务端算出的建议，
    审批时可以改选，最终以 REVIEW_RESOLVED 的 ``resume_state`` 为准。
    """
    payload = event.payload
    target = TaskState(payload["target_state"])
    if target not in WORK_STATES:
        raise ReduceError(f"{target.value} is not a work state")
    assert_transition(snapshot.state, TaskState.NEEDS_REVIEW)
    snapshot.revision_round = int(payload["round"])
    snapshot.review = ReviewRequest(
        reason=payload["reason"],
        # 修订由用户发起，没有触发步骤；空串把它与节点自提的闸门评审区分开。
        requested_by_step="",
        resume_state=target,
        revision_round=snapshot.revision_round,
    )
    snapshot.state = TaskState.NEEDS_REVIEW


def _discard_from(snapshot: TaskRunSnapshot, start: TaskState) -> None:
    """丢弃 ``start`` 及其下游各阶段的产出与闸门决策。

    这些阶段马上要重做，留着上一轮的产出会串轮：``snapshot.outputs`` 每段是
    ``bucket.update`` 合并写入的，新一轮少写某个键时旧值会残留；而且回退落地
    的瞬间下游各段仍挂着上一轮结果，节点读 ``prior_outputs`` 会读到过期数据。
    上游各段不动——它们本轮不重做，其成果正是这一轮返工的依据。

    历史不会因此丢失：``steps`` 逐趟保留，产出的版本化归档在 stage_outputs。
    """
    snapshot.retry_lane_step_id = None
    for state in WORK_SEQUENCE[WORK_SEQUENCE.index(start) :]:
        snapshot.outputs.pop(state.value, None)
        snapshot.review_decisions.pop(state.value, None)


def _paper_findings(outputs: dict[str, Any]) -> Iterable[tuple[str, str]]:
    findings = outputs.get("audit_findings")
    if isinstance(findings, list):
        for finding in findings:
            if isinstance(finding, dict) and finding.get("kind") == "semantic_inconsistency":
                scope, detail = finding.get("scope"), finding.get("detail")
                if isinstance(scope, str) and isinstance(detail, str) and detail:
                    yield scope, detail


def _earlier_paper_findings(snapshot: TaskRunSnapshot) -> list[dict[str, str]]:
    """同一批上游产出的前几稿。只保留审计意见，最近稿已在 superseded 内。"""
    paper = TaskState.PAPER_WRITING.value
    if paper not in snapshot.outputs:
        # 新稿发布前再次退回，只能延续已经开始的那次论文修订。
        previous = snapshot.iteration_feedback or {}
        if previous.get("target_state") != paper or not (
            paper in (previous.get("superseded") or {}) or previous.get("earlier_paper_findings")
        ):
            return []
    seen = set(_paper_findings(snapshot.outputs.get(paper, {})))
    earlier = []
    for step in reversed(snapshot.steps):
        if step.state is not TaskState.PAPER_WRITING:
            break  # 再往前是另一批题面、方案或实验依据
        if step.status is StepStatus.SUCCEEDED:
            for scope, detail in _paper_findings(step.outputs):
                if (scope, detail) not in seen:
                    seen.add((scope, detail))
                    earlier.append(
                        {"scope": scope, "kind": "semantic_inconsistency", "detail": detail}
                    )
    return earlier


def _pending_paper_evidence(paper: dict[str, Any]) -> dict[str, Any]:
    """Keep questions from an unfinished G4 repair without copying the old manuscript or metrics."""
    pending: dict[str, Any] = {}
    if isinstance(requests := paper.get("evidence_requests"), list) and requests:
        pending["evidence_requests"] = requests
    elif isinstance(sections := paper.get("sections"), list):
        questions = [
            {key: section[key] for key in ("heading", "evidence_requests", "evidence_gap") if key in section}
            for section in sections
            if isinstance(section, dict) and (section.get("evidence_requests") or section.get("evidence_gap"))
        ]
        if questions:
            pending["sections"] = questions
    review = paper.get("page_review")
    if not pending and isinstance(review, dict) and review.get("unresolved"):
        pending["page_review"] = {"unresolved": review["unresolved"]}
    source = paper.get("source_evidence")
    if isinstance(source, dict) and source.get("problems"):
        pending["source_evidence"] = {"status": source.get("status"), "problems": source["problems"]}
    return pending


def _capture_feedback(
    snapshot: TaskRunSnapshot,
    target: TaskState,
    *,
    reason: Any,
    from_state: Any,
    auto: bool,
    via_edge: Any,
    iteration: Any,
) -> None:
    """回退落地前把即将丢弃的那几段产出连同回退原因打成反馈包（``iteration_feedback``）。

    重做的节点读它来针对性改进（上一轮的方法摘要 / 检验未过项 / 审稿阻断意见），而不是
    对着同一张任务卡原样重跑；``prior_outputs`` 仍按丢弃后的口径给，两者不混。只快照
    ``target`` 及其下游有产出的阶段；上游不在丢弃范围、也不是反馈。
    """
    superseded = {
        state.value: dict(snapshot.outputs[state.value])
        for state in WORK_SEQUENCE[WORK_SEQUENCE.index(target) :]
        if state.value in snapshot.outputs
    }
    feedback: dict[str, Any] = {
        "target_state": target.value,
        "from_state": str(from_state) if from_state else None,
        "reason": str(reason) if reason else None,
        "auto": bool(auto),
        "via_edge": str(via_edge) if via_edge else None,
        "iteration": int(iteration) if isinstance(iteration, int) and not isinstance(iteration, bool) else None,
        "superseded": superseded,
    }
    # A nested G3 retry can occur before the replacement paper exists. Carry
    # only the outstanding G4 work, independently of the superseded stage results.
    producers = (TaskState.EXPERIMENTING.value, TaskState.VALIDATING.value)
    previous = snapshot.iteration_feedback or {}
    if (target.value in producers and previous.get("target_state") in producers
            and TaskState.PAPER_WRITING.value not in superseded):
        paper = ((previous.get("superseded") or {}).get(TaskState.PAPER_WRITING.value)
                 or previous.get("pending_paper_evidence") or {})
        if pending := _pending_paper_evidence(paper):
            feedback["pending_paper_evidence"] = pending
    if target is TaskState.PAPER_WRITING and (earlier := _earlier_paper_findings(snapshot)):
        feedback["earlier_paper_findings"] = earlier
    snapshot.iteration_feedback = feedback


def _on_review_resolved(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    # Both branches are folded into ONE event so a crash can never leave the
    # run stuck between "review cleared" and "state moved".
    if snapshot.state is not TaskState.NEEDS_REVIEW or snapshot.review is None:
        raise ReduceError("REVIEW_RESOLVED without a pending review")
    payload = event.payload
    review = snapshot.review
    snapshot.review = None
    if payload["approved"]:
        resume = TaskState(payload["resume_state"])
        assert_transition(TaskState.NEEDS_REVIEW, resume)
        snapshot.state = resume
        if payload.get("rerun"):
            # 回退重做（ADR-0013）：目标阶段最近一次步骤已 SUCCEEDED，
            # _select_target 会把它读成「做完了、往下走」，必须显式要求重跑，
            # 否则「退回建模方案」的实际效果是直接跳到实验，等于什么都没重做。
            snapshot.force_rerun = True
            # 反馈包：闸门拍板的选项 id（如 redo:EXPERIMENTING）或修订轮的用户原话
            _capture_feedback(
                snapshot,
                resume,
                reason=payload.get("reason") or review.reason,
                from_state=(WORK_SEQUENCE[-1] if review.revision_round > 0 else review.resume_state).value,
                auto=str(payload.get("reason") or "").startswith("harness:redo:"),
                via_edge=payload.get("via_edge"),
                iteration=payload.get("iteration"),
            )
            _discard_from(snapshot, resume)
        else:
            # 决策台账的快照面：批准时 reason 携带所选 option_id（控制面
            # resolve_approval 的约定），按请求确认的状态记账，供下游节点读取
            # （如 G2 的「采用清洗结果/改用原始数据」）。缺 reason 的旧事件记
            # 兜底值，重放兼容。重做分支不记：那不是对产出的闸门决策，而是
            # 重做起点的选择，且该阶段一开步就会被 _on_step_started 清掉。
            snapshot.review_decisions[resume.value] = str(
                payload.get("reason") or "approve"
            )
    elif review.revision_round > 0:
        # 撤回修订：这个门是用户在已完成的运行上主动打开的，不批准就把运行
        # 放回它原本的终态。判成 FAILED 是错的——什么都没跑坏，用户只是
        # 改了主意。revision_round 不回退，它记的是发起过几轮。
        assert_transition(TaskState.NEEDS_REVIEW, TaskState.COMPLETED)
        snapshot.state = TaskState.COMPLETED
    else:
        snapshot.state = TaskState.FAILED
        snapshot.failure = Failure(
            state=review.resume_state,
            error=payload.get("reason") or "review rejected",
        )


def _on_run_paused(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    snapshot.paused = True


def _on_run_resumed(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    snapshot.paused = False


def _on_run_cancelled(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    snapshot.cancel_requested = True
    for step in snapshot.steps:
        if (step.lane_order or step.device_waits) and step.status is StepStatus.RUNNING:
            step.status = StepStatus.CANCELLED
            step.ended_at = event.created_at
            step.device_waits.clear()
            step.device_lane_workspaces.clear()


def _on_run_retried(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    target = TaskState(event.payload["target_state"])
    assert_transition(snapshot.state, target)
    snapshot.state = target
    snapshot.failure = None
    snapshot.cancel_requested = False
    _discard_from(snapshot, target)
    snapshot.retry_lane_step_id = event.payload.get("resume_lanes_from")
    # retry 语义是"重新执行该状态"：即使其最近一次步骤已 SUCCEEDED（审批拒绝重做），
    # 下一次 advance 也必须重跑而不是顺延到下一阶段。
    snapshot.force_rerun = True


def _on_run_redo(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    """从选定阶段重做（ADR-0019）：任意非完成状态直接回退到目标工作态。

    不走 ``assert_transition``：前向矩阵故意不放宽（STATE_CHANGED 的校验要继续
    拦住调度器的 bug），回退只允许经这条显式事件发生，源 / 目标在这里自行校验。
    源可以是工作态（执行中或暂停）、FAILED、NEEDS_REVIEW；COMPLETED 走修订门
    （ADR-0013），CREATED 没有可重做的东西。

    在途的 RUNNING 步骤按 CANCELLED 关掉：它的执行器随后写事件会撞 seq 唯一
    约束、结果被丢弃（engine_glue 的推进器把这当作已知契约），留在日志里的这条
    步骤要有一个诚实的终态，而不是等下个 tick 被 heal 判成「executor lost」。
    """
    payload = event.payload
    target = TaskState(payload["target_state"])
    if target not in WORK_STATES:
        raise ReduceError(f"{target.value} is not a work state")
    source = snapshot.state
    if source not in WORK_STATES and source not in (TaskState.FAILED, TaskState.NEEDS_REVIEW):
        raise ReduceError(f"redo is not allowed from {source.value}")
    recorded_from = payload.get("from_state")
    if recorded_from is not None and TaskState(recorded_from) is not source:
        raise ReduceError(
            f"redo recorded from {recorded_from} but the run is in {source.value}"
        )
    repair = payload.get("paper_source_repair")
    if repair is not None:
        problems = repair.get("problems") if isinstance(repair, dict) else None
        if (source is not TaskState.PAPER_WRITING or payload.get("auto") is not True
                or target not in (TaskState.EXPERIMENTING, TaskState.VALIDATING)
                or source.value in snapshot.outputs
                or not isinstance(problems, list) or not problems
                or not all(isinstance(p, dict) and p.get("stage") in ("EXPERIMENTING", "VALIDATING")
                           and p.get("code") and p.get("detail") for p in problems)
                or target.value != ("EXPERIMENTING" if any(p["stage"] == "EXPERIMENTING" for p in problems)
                                    else "VALIDATING")):
            raise ReduceError("invalid paper source repair event")
    for step in snapshot.steps:
        if step.status is StepStatus.RUNNING:
            step.status = StepStatus.CANCELLED
            step.device_waits.clear()
            step.device_lane_workspaces.clear()
            step.ended_at = event.created_at
            step.error = f"superseded: redo from {target.value}"
    snapshot.review = None
    snapshot.failure = None
    snapshot.paused = False
    snapshot.cancel_requested = False
    snapshot.state = target
    snapshot.force_rerun = True
    # 反馈包：人工 redo 带用户原话；图条件边自动回退带 auto / via_edge / iteration（s33）
    _capture_feedback(
        snapshot,
        target,
        reason=payload.get("reason"),
        from_state=recorded_from or source.value,
        auto=bool(payload.get("auto")),
        via_edge=payload.get("via_edge"),
        iteration=payload.get("iteration"),
    )
    # A preflight repair has no manuscript to withdraw. Keep only the registered
    # defects in feedback, never a synthetic PAPER_WRITING output or stage version.
    if repair is not None:
        assert snapshot.iteration_feedback is not None
        pending = snapshot.iteration_feedback.setdefault("pending_paper_evidence", {})
        pending["source_repair_target"] = target.value
        pending["source_evidence"] = {"status": "incomplete", "problems": repair["problems"]}
    _discard_from(snapshot, target)


def _on_run_completed(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    assert_transition(snapshot.state, TaskState.COMPLETED)
    snapshot.state = TaskState.COMPLETED
    # 跑完清空反馈包：它只服务于回退后的那一轮；修订轮回退时会重新打包
    snapshot.iteration_feedback = None


def _on_run_failed(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    payload = event.payload
    assert_transition(snapshot.state, TaskState.FAILED)
    snapshot.state = TaskState.FAILED
    snapshot.failure = Failure(
        state=TaskState(payload["failed_state"]),
        error=payload.get("error") or "unknown failure",
    )


def _on_tool_called(snapshot: TaskRunSnapshot, event: AgentEvent) -> None:
    # Observability only: the tool ledger lives in the event log itself.
    return None


_HANDLERS = {
    EventType.RUN_CREATED: _on_run_created,
    EventType.DEVICE_BASELINE_REASSIGNED: _on_device_reassigned,
    EventType.STATE_CHANGED: _on_state_changed,
    EventType.STEP_STARTED: _on_step_started,
    EventType.LANE_STARTED: _on_lane_event,
    EventType.STEP_WAITING_FOR_DEVICE: _on_device_wait,
    EventType.LANE_SUCCEEDED: _on_lane_event,
    EventType.ARTIFACT_PRODUCED: _on_artifact_produced,
    EventType.STEP_SUCCEEDED: _on_step_succeeded,
    EventType.STEP_FAILED: _on_step_failed,
    EventType.REVIEW_REQUESTED: _on_review_requested,
    EventType.REVIEW_RESOLVED: _on_review_resolved,
    EventType.RUN_PAUSED: _on_run_paused,
    EventType.RUN_RESUMED: _on_run_resumed,
    EventType.RUN_CANCELLED: _on_run_cancelled,
    EventType.RUN_RETRIED: _on_run_retried,
    EventType.REVISION_REQUESTED: _on_revision_requested,
    EventType.RUN_REDO: _on_run_redo,
    EventType.RUN_COMPLETED: _on_run_completed,
    EventType.RUN_FAILED: _on_run_failed,
    EventType.TOOL_CALLED: _on_tool_called,
}
