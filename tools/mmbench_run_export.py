"""Export the adopted OpenMathModel stage versions into the MM-Bench solution format."""

from __future__ import annotations

import json

from omm_agent_evals.mmbench_data import Case
from omm_api.evidence_recovery import output_hash
from omm_api.experiment_replay import experiment_sources, verified_bytes
from omm_api.orm import ArtifactRow, StageOutputRow, TaskRunRow
from omm_api.run_metrics import run_metrics_report
from omm_api.stage_outputs import build_stage_outputs
from sqlalchemy import select


def _paragraphs(*items) -> str:
    lines = []
    for item in items:
        if isinstance(item, str) and item.strip():
            lines.append(item.strip())
        elif item:
            lines.append(json.dumps(item, ensure_ascii=False, sort_keys=True))
    return "\n\n".join(lines)


def check_run_inputs(session, run, blobs, case: Case) -> None:
    params = run.params or {}
    if params.get("mmbench") != case.identity() or params.get("knowledge_retrieval") is not False:
        raise ValueError(
            "The run does not carry the pinned benchmark identity and retrieval setting"
        )
    text = case.text()
    expected = {
        f"MM-Bench-{case.id}-part{i // 11000 + 1}.txt": text[i : i + 11000].encode()
        for i in range(0, len(text), 11000)
    }
    tables = {case.data_name(source): source for source in case.attachments}
    metadata = params.get("attachment_metadata") or []
    if (
        len(metadata) != len(expected) + len(tables)
        or {m["name"] for m in metadata} != expected.keys() | tables.keys()
    ):
        raise ValueError("Run was not submitted with this case's exact attachment set")
    for item in metadata:
        row = session.get(ArtifactRow, item["artifact_id"])
        if row is None or row.project_id != run.project_id or row.sha256 != item["sha256"]:
            raise ValueError("Run input was not found in the bound project")
        data = verified_bytes(blobs, row, 10 << 20)
        name = item["name"]
        if name in tables:
            tables[name].verify(data)
        elif data != expected[name] or item.get("excerpt") != expected[name].decode():
            raise ValueError("Run used a different problem statement")


def _adopted_stages(session, run_id: str) -> dict[str, StageOutputRow]:
    stages = {}
    for row in session.scalars(
        select(StageOutputRow).where(
            StageOutputRow.run_id == run_id, StageOutputRow.status == "current"
        )
    ):
        if row.node in stages or row.content_hash != output_hash(row.content):
            raise ValueError(f"Duplicate or changed stage output: {row.node}")
        stages[row.node] = row
    return stages


_REQUIRED_STAGES = (
    "PROBLEM_ANALYSIS", "DATA_PREPARATION", "MODEL_PLANNING",
    "EXPERIMENTING", "VALIDATING", "PAPER_WRITING",
)


def run_progress(session, blobs, run_id: str, case: Case) -> dict:
    run = session.get(TaskRunRow, run_id)
    if run is None:
        raise ValueError("Benchmark run was not found")
    check_run_inputs(session, run, blobs, case)
    stages = _adopted_stages(session, run_id)
    metrics = run_metrics_report(session, run)
    return {
        "case": case.identity(), "run_id": run.id, "workflow_version": run.workflow_version,
        "status": run.status,
        "current_node": run.current_node, "failure_class": run.failure_class,
        "failure_message": run.failure_message,
        "max_model_calls": (run.budget or {}).get("max_model_calls"),
        "stages": {
            node: {"version": stages[node].version, "sha256": stages[node].content_hash}
            for node in _REQUIRED_STAGES if node in stages
        },
        "missing_stages": [node for node in _REQUIRED_STAGES if node not in stages],
        "lane_execution": {
            stage: row["lane_execution"] for stage, row in metrics["stages"].items()
            if row.get("lane_execution")
        },
        "sandbox": metrics["tools"]["sandbox"],
        "llm": {
            key: metrics["llm"][key]
            for key in (
                "by_model", "calls", "failed_calls", "total_tokens", "estimated_token_calls"
            )
        },
    }


def export_solution(session, blobs, run_id: str, case: Case) -> tuple[dict, dict]:
    run = session.get(TaskRunRow, run_id)
    if run is None or run.status != "COMPLETED":
        raise ValueError("A completed run is required")
    check_run_inputs(session, run, blobs, case)
    stages = _adopted_stages(session, run_id)
    if missing := set(_REQUIRED_STAGES) - stages.keys():
        raise ValueError("Missing adopted stages: " + ", ".join(sorted(missing)))
    view = build_stage_outputs(session, run, blobs)
    proposal = view.plan_proposal
    if not proposal or not proposal.decision or not proposal.decision.chosen_plan_id:
        raise ValueError("Missing adopted plan decision")
    plan = next((p for p in proposal.plans if p.id == proposal.decision.chosen_plan_id), None)
    if plan is None or not view.delivery_manifest or not view.delivery_manifest.paper_citation:
        raise ValueError("The adopted plan or delivered paper is missing")
    paper = session.get(ArtifactRow, view.delivery_manifest.paper_citation.artifact_id)
    if (
        paper is None
        or paper.run_id != run.id
        or paper.project_id != run.project_id
        or paper.kind != "paper"
    ):
        raise ValueError("The declared paper does not belong to the completed run")
    verified_bytes(blobs, paper, 16 << 20)
    analysis = stages["PROBLEM_ANALYSIS"].content
    exp = stages["EXPERIMENTING"]
    validation = stages["VALIDATING"].content
    questions = analysis.get("subquestions") or []
    branches = exp.content.get("lane_outputs")
    if branches is None:
        if "lane_outputs" in validation:
            raise ValueError("Experiment and validation use different task boundaries")
        lanes = [
            (None, _paragraphs(analysis.get("objectives") or case.fields["problem_requirement"]))
        ]
    else:
        lanes = [(q["id"], q["text"]) for q in questions]
        if (
            not lanes
            or len(lanes) != len(branches)
            or {k for k, _ in lanes} != branches.keys()
            or set(validation.get("lane_outputs", {})) != branches.keys()
        ):
            raise ValueError("Task decomposition, experiment lanes and validation lanes differ")
    tasks = []
    codes = []
    for lane, description in lanes:
        _, body, _, source, code = experiment_sources(
            session, run, blobs, version=exp.version, lane_id=lane
        )
        checks = validation if lane is None else validation["lane_outputs"][lane]
        tasks.append(
            {
                "task_description": description,
                "task_analysis": _paragraphs(
                    plan.name,
                    plan.approach,
                    plan.steps,
                    [a.model_dump(mode="json") for a in proposal.assumptions],
                ),
                "mathematical_modeling_process": _paragraphs(
                    body.get("approach_summary"), body.get("experiment_summary")
                ),
                "task_code": code.decode("utf-8-sig"),
                "execution_result": _paragraphs(body.get("metrics"), body.get("stdout_tail")),
                "subtask_outcome_analysis": _paragraphs(
                    body.get("experiment_summary"),
                    body.get("metrics"),
                    checks.get("validation_summary"),
                    checks.get("checks"),
                    checks.get("risks"),
                ),
            }
        )
        codes.append({"lane": lane, "artifact": source.id, "sha256": source.sha256})
    solution = {
        "problem_background": case.fields["background"],
        "problem_requirement": case.fields["problem_requirement"],
        "problem_analysis": _paragraphs(analysis.get("title"), analysis.get("objectives")),
        "tasks": tasks,
    }
    metrics = run_metrics_report(session, run)
    evidence = {
        "origin": "openmathmodel",
        "run_id": run.id,
        "project_id": run.project_id,
        "knowledge_retrieval": False,
        "workflow_version": run.workflow_version,
        "max_model_calls": (run.budget or {}).get("max_model_calls"),
        "llm": {key: metrics["llm"][key] for key in ("by_model", "calls", "total_tokens")},
        "code_versions": metrics["code"],
        "chosen_plan": plan.id,
        "paper_sha256": paper.sha256,
        "code": codes,
        "stages": {
            key: {"version": row.version, "sha256": row.content_hash}
            for key, row in sorted(stages.items())
        },
    }
    return solution, evidence
