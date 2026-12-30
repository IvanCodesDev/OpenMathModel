"""Pure checkpoint selection. External evidence is verified once, before STEP_STARTED."""

from __future__ import annotations

from typing import Any

from .models import StepRun, StepStatus, TaskRunSnapshot
from .states import TaskState


def paper_repair_context(snapshot: TaskRunSnapshot) -> dict[str, Any]:
    feedback = snapshot.iteration_feedback or {}
    withdrawn = feedback.get("superseded") or {}
    return dict(withdrawn.get(TaskState.PAPER_WRITING.value)
                or feedback.get("pending_paper_evidence") or {})


def checkpoint_source(snapshot: TaskRunSnapshot, state: TaskState) -> StepRun | None:
    """Bind retries to the failed attempt and paper repairs to the withdrawn version."""
    if state not in (TaskState.EXPERIMENTING, TaskState.VALIDATING):
        return None
    if snapshot.inputs.get("device_baseline"):
        return None
    previous = next((step for step in reversed(snapshot.steps) if step.state is state), None)
    if previous is None or not previous.lanes:
        return None
    if previous.status is StepStatus.FAILED:
        if (
            previous is snapshot.steps[-1]
            and previous.failed_lane_id
            and previous.step_id == snapshot.retry_lane_step_id
        ):
            return previous
        return None

    feedback = snapshot.iteration_feedback or {}
    withdrawn = feedback.get("superseded") or {}
    paper = paper_repair_context(snapshot)
    target = feedback.get("target_state")
    if (
        feedback.get("auto") is not True
        or feedback.get("from_state") != TaskState.PAPER_WRITING.value
        or target not in (TaskState.EXPERIMENTING.value, TaskState.VALIDATING.value)
        or paper.get("source_repair_target") != target
        or previous.status is not StepStatus.SUCCEEDED
        or previous.outputs != withdrawn.get(state.value)
    ):
        return None
    return previous


def reusable_lanes(
    snapshot: TaskRunSnapshot,
    source: StepRun,
    candidates: set[str],
) -> list[str]:
    """Require dependency closure, including the experiment consumed by each validation."""
    questions = snapshot.outputs.get(TaskState.PROBLEM_ANALYSIS.value, {}).get("subquestions", [])
    dependencies = {q["id"]: q["depends_on"] for q in questions}
    if set(source.lane_order) != set(dependencies):
        return []
    withdrawn = (snapshot.iteration_feedback or {}).get("superseded") or {}
    old = withdrawn.get(TaskState.EXPERIMENTING.value)
    current = snapshot.outputs.get(TaskState.EXPERIMENTING.value, {})
    check_experiment = (
        source.state is TaskState.VALIDATING
        and source.status is StepStatus.SUCCEEDED
        and TaskState.EXPERIMENTING.value in withdrawn
    )
    kept: set[str] = set()
    for key in source.lane_order:
        if key not in candidates or key not in source.lanes:
            continue
        if any(dep not in kept for dep in dependencies[key]):
            continue
        if check_experiment and any(
            key not in current.get(field, {})
            or (old or {}).get(field, {}).get(key) != current[field][key]
            for field in ("lane_workspaces", "lane_outputs")
        ):
            continue
        kept.add(key)
    return [key for key in source.lane_order if key in kept]
