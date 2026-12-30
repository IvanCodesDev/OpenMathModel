"""Node contract: one node executes one work state.

Nodes receive structured context and return structured results (architecture
constraint 5.1). They never mutate the snapshot and never emit events — the
engine owns ordering and durability.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

from .models import INTERRUPTED_STEP_ERROR, ArtifactRef, StepStatus, TaskRunSnapshot
from .ports import NodeServices
from .states import TaskState


def knowledge_retrieval_enabled(inputs: Mapping[str, Any]) -> bool:
    """Closed-book runs share the solver but omit prior competition material."""
    params = inputs.get("params")
    return not isinstance(params, Mapping) or params.get("knowledge_retrieval") is not False


def _initial_check_criteria(snapshot: TaskRunSnapshot, state: TaskState, lane_id: str | None = None) -> dict[str, dict[str, Any]]:
    """First published definitions since the current plan; later attempts may only fill missing fields."""
    experiments = (TaskState.EXPERIMENTING, TaskState.VALIDATING)
    if state not in experiments:
        return {}
    history = []
    for step in reversed(snapshot.steps):
        if step.state in (TaskState.PROBLEM_ANALYSIS, TaskState.DATA_PREPARATION, TaskState.MODEL_PLANNING):
            break
        if step.state in experiments and step.status is StepStatus.SUCCEEDED:
            history.append(step)
    initial: dict[str, dict[str, Any]] = {}
    for step in reversed(history):
        stage = step.outputs if lane_id is None else step.outputs.get("lane_outputs", {}).get(lane_id, {})
        outputs = stage if step.state is TaskState.EXPERIMENTING else stage.get("robustness") or {}
        baseline = outputs.get("criterion_baseline") or {}
        if not baseline:  # Earlier event versions stored just the check rows.
            rows = (outputs.get("metrics") or outputs).get("checks") or []
            baseline = {
                f"check:{row['id']}": {
                    k: row[k] for k in (
                        ("value_metric", "threshold_metric", "operator", "direction")
                        if "value_metric" in row or "threshold_metric" in row
                        else ("threshold", "operator", "direction")
                    ) if k in row
                }
                for row in rows if isinstance(row, Mapping) and row.get("id") and "threshold" in row
            }
        for key, record in baseline.items():
            if not key.startswith("check:") or not isinstance(record, Mapping):
                continue
            first = initial.setdefault(key, dict(record))
            if all(record.get(k) == v for k, v in first.items()):
                first.update(record)
    return initial


def _criterion_sources(snapshot: TaskRunSnapshot, state: TaskState, lane_id: str | None = None) -> dict[str, dict[str, Any]]:
    """Keep the original script identities even after several same-plan retries."""
    if state not in (TaskState.EXPERIMENTING, TaskState.VALIDATING):
        return {}
    result = {}
    for step in reversed(snapshot.steps):
        if step.state in (TaskState.PROBLEM_ANALYSIS, TaskState.DATA_PREPARATION, TaskState.MODEL_PLANNING):
            break
        if step.status is not StepStatus.SUCCEEDED:
            continue
        report_key = {TaskState.EXPERIMENTING: "sandbox_report", TaskState.VALIDATING: "robustness"}.get(step.state)
        if report_key is None:
            continue
        stage = step.outputs if lane_id is None else step.outputs.get("lane_outputs", {}).get(lane_id, {})
        report = stage.get(report_key) or {}
        ident = report.get("final_code_artifact") if isinstance(report, Mapping) else None
        # Overwrite while walking backwards: the first published version wins.
        # Missing original evidence must not silently become a newer version.
        result[step.state.value] = {"artifact_id": ident if isinstance(ident, str) else "",
                                    "step_id": step.step_id, "attempt": step.attempt}
    return result


def _interrupted_start(
    snapshot: TaskRunSnapshot, state: TaskState, step_id: str, attempt: int,
) -> bool:
    """True only for a fresh start whose predecessors were all lost executors.

    A genuine failure, a selected result or a user revision before a crash
    must not turn into a first attempt just because the last worker died.
    """
    if (attempt < 2 or snapshot.iteration_feedback or snapshot.revision_round
            or state.value in snapshot.outputs or len(snapshot.steps) < attempt):
        return False
    *previous, current = snapshot.steps[-attempt:]
    return (
        current.step_id == step_id and current.status is StepStatus.RUNNING
        and current.state is state and current.attempt == attempt
        and not current.lane_order and not current.device_waits
        and all(
            step.state is state and step.attempt == index
            and step.status is StepStatus.FAILED and step.error == INTERRUPTED_STEP_ERROR
            and not step.lane_order and not step.device_waits and not step.outputs
            for index, step in enumerate(previous, 1)
        )
    )


@dataclass(frozen=True)
class NodeContext:
    run_id: str
    project_id: str
    state: TaskState
    step_id: str
    attempt: int
    #: Run-level inputs (problem statement, dataset refs, user options...).
    inputs: Mapping[str, Any]
    #: Outputs of previously completed states, keyed by state value.
    prior_outputs: Mapping[str, Mapping[str, Any]]
    #: Approved gate decisions (option ids) keyed by the requesting state
    #: value — e.g. the G2 data-gate choice ("adopt_cleaned"/"use_raw") made
    #: after DATA_PREPARATION succeeded. Empty for runs without resolved gates.
    review_decisions: Mapping[str, str] = field(default_factory=dict)
    #: 最近一次回退留下的反馈包（``TaskRunSnapshot.iteration_feedback``）：目标阶段 / 原因 /
    #: 是否图自动回退 / 被丢弃的上一轮产出。只有 ``target_state`` 等于本节点状态时才是给
    #: 本节点的重做反馈；没有回退过为 None。
    iteration_feedback: Mapping[str, Any] | None = None
    initial_check_criteria: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    criterion_sources: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    previous_lane_error: str | None = None
    previous_lane_source: ArtifactRef | None = None
    #: Derived only from the event log. Never reuse a prior script or output
    #: on this basis. Rebind the inputs and run the initial checks from zero.
    restarting_after_interruption: bool = False

    @staticmethod
    def for_step(
        snapshot: TaskRunSnapshot, state: TaskState, step_id: str, attempt: int, lane_id: str | None = None
    ) -> "NodeContext":
        return NodeContext(
            run_id=snapshot.run_id,
            project_id=snapshot.project_id,
            state=state,
            step_id=step_id,
            attempt=attempt,
            inputs=dict(snapshot.inputs),
            prior_outputs={key: dict(value) for key, value in snapshot.outputs.items()},
            review_decisions=dict(snapshot.review_decisions),
            restarting_after_interruption=lane_id is None and _interrupted_start(
                snapshot, state, step_id, attempt,
            ),
            initial_check_criteria=_initial_check_criteria(snapshot, state, lane_id),
            criterion_sources=_criterion_sources(snapshot, state, lane_id),
            iteration_feedback=(
                dict(snapshot.iteration_feedback) if snapshot.iteration_feedback else None
            ),
        )


@dataclass(frozen=True)
class NodeResult:
    status: str  # "succeeded" | "failed" | "needs_review"
    outputs: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    artifacts: tuple[ArtifactRef, ...] = ()
    error: str | None = None
    review_reason: str | None = None
    #: Optional gate metadata for NEEDS_REVIEW results (gate id, options,
    #: evidence...). The engine copies it into the REVIEW_REQUESTED payload
    #: under "gate" — absent when None, so legacy flows keep their payload
    #: shape byte-identical (golden traces unaffected).
    review_meta: dict[str, Any] | None = None
    #: D2.1 code of a FAILED result; the engine copies it into
    #: ``STEP_FAILED.payload.error_code`` only when set (same byte-identical rule).
    error_code: str | None = None
    repair_source: ArtifactRef | None = None

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    NEEDS_REVIEW = "needs_review"

    @staticmethod
    def succeeded(
        outputs: dict[str, Any] | None = None,
        metrics: dict[str, Any] | None = None,
        artifacts: tuple[ArtifactRef, ...] = (),
    ) -> "NodeResult":
        return NodeResult(
            status=NodeResult.SUCCEEDED,
            outputs=outputs or {},
            metrics=metrics or {},
            artifacts=artifacts,
        )

    @staticmethod
    def failed(
        error: str,
        metrics: dict[str, Any] | None = None,
        *,
        error_code: str | None = None,
        repair_source: ArtifactRef | None = None,
    ) -> "NodeResult":
        return NodeResult(
            status=NodeResult.FAILED, error=error, metrics=metrics or {}, error_code=error_code, repair_source=repair_source
        )

    @staticmethod
    def needs_review(
        reason: str,
        outputs: dict[str, Any] | None = None,
        review_meta: dict[str, Any] | None = None,
        metrics: dict[str, Any] | None = None,
        artifacts: tuple[ArtifactRef, ...] = (),
    ) -> "NodeResult":
        return NodeResult(
            status=NodeResult.NEEDS_REVIEW,
            review_reason=reason,
            outputs=outputs or {},
            metrics=metrics or {},
            artifacts=artifacts,
            review_meta=review_meta,
        )


@runtime_checkable
class StepNode(Protocol):
    def run(self, ctx: NodeContext, services: NodeServices) -> NodeResult: ...


NodeRegistry = Mapping[TaskState, StepNode]
