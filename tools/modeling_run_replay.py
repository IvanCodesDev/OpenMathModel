"""Verify an adopted run and reproduce its experiment graph using fresh intermediates.

Only scripts registered on the selected server run are executable. The supplied ZIP
is evidence to compare, never a source of executable code or filesystem paths.
"""

from __future__ import annotations

import hashlib
import json
import runpy
from collections.abc import Mapping
from graphlib import TopologicalSorter
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from omm_agent_core.modeling_lanes import LANE_TABLE_SUFFIXES
from omm_agent_core.validation import recorded_script_matches
from omm_agent_skills.calculation_receipts import replay_registered_checks
from omm_agent_skills.nodes import (
    assumptions_to_verify,
    normalize_language,
    plan_assumptions,
    render_paper_markdown,
    script_filename,
)
from omm_agent_skills.static_checks import CLEANING_STATIC_PROFILE, run_static_checks
from omm_agent_tools import CodeRunSandbox, TaskWorkspace
from omm_agent_tools.registry import ToolCallContext
from omm_agent_tools.workspace import WorkspaceViolation
from omm_api.blobstore import LocalContentStore
from omm_api.experiment_replay import (
    ExperimentInputs,
    stage_replay_inputs,
    verified_bytes,
    verified_cleaned_rows,
)
from omm_api.orm import ArtifactRow, StageOutputRow, StepRunRow, TaskRunRow
from omm_api.serialize import artifact_file_name
from omm_api.stage_outputs import build_stage_outputs
from omm_api.stage_versions import verified_stage_content
from sqlalchemy import select
from sqlalchemy.orm import Session

STAGES = (
    "PROBLEM_ANALYSIS",
    "DATA_PREPARATION",
    "MODEL_PLANNING",
    "EXPERIMENTING",
    "VALIDATING",
    "PAPER_WRITING",
)


def experiment_order(lanes):
    """Resolve actual artifact edges; a name like results.csv is not a unique key."""
    owners = {}
    for lane, body in lanes.items():
        paths = body.get("adopted_output_paths") or {}
        report = body.get("sandbox_report") or {}
        adopted = report.get("adopted_artifacts")
        if (
            report.get("status") != "passed"
            or not isinstance(adopted, list)
            or not isinstance(paths, dict)
            or set(paths) != set(adopted)
            or len(paths) != len(adopted)
            or not set(paths) <= set(report["produced_artifacts"])
        ):
            raise ValueError(f"{lane}: missing adopted output paths or unsuccessful experiment")
        if len({name.casefold() for name in paths.values()}) != len(paths):
            raise ValueError(f"{lane}: duplicate adopted output path")
        for artifact in paths:
            if artifact in owners:
                raise ValueError(f"Ambiguous output producer: {artifact}")
            owners[artifact] = lane
    graph = TopologicalSorter()
    for lane, body in lanes.items():
        inputs = ExperimentInputs.model_validate(body["replay_inputs"])
        parents = set()
        for pin in inputs.dependencies:
            if pin.artifact_id not in owners:
                raise ValueError(f"{lane}: no adopted producer for {pin.artifact_id}")
            parents.add(owners[pin.artifact_id])
        graph.add(lane, *sorted(parents))
    return list(graph.static_order())


def _delivery_metrics(lanes, branched):
    # Match join_lanes, including names with spaces, '/' and non-ASCII characters.
    return {
        (f"{quote(lane, safe='')}/{key}" if branched else key): value
        for lane, body in lanes.items()
        for key, value in body["metrics"].items()
    }


def _read_stages(session, run):
    if run.status != "COMPLETED":
        raise ValueError("A completed run is required")
    stages = {}
    for row in session.scalars(
        select(StageOutputRow).where(
            StageOutputRow.run_id == run.id,
            StageOutputRow.status == "current",
        )
    ):
        if row.node not in STAGES:
            continue
        step = session.get(StepRunRow, row.producer_step_id) if row.producer_step_id else None
        if (
            row.node in stages
            or not step
            or step.run_id != run.id
            or step.node != row.node
            or step.status != "SUCCEEDED"
        ):
            raise ValueError(f"Duplicate or unbound stage: {row.node}")
        verified_stage_content(row)
        stages[row.node] = row
    if missing := set(STAGES) - stages.keys():
        raise ValueError(f"Missing stages: {sorted(missing)}")
    return stages


def _read_delivery(session, run, blobs, path):
    verify = runpy.run_path(str(Path(__file__).with_name("verify-delivery-package.py")))["verify"]
    result = verify(path, require_manuscript=True)
    if result["status"] != "passed":
        raise ValueError(f"Delivery verification failed: {result['problems']}")
    outputs = build_stage_outputs(session, run, blobs)
    projected = outputs.delivery_manifest
    with ZipFile(path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        package = json.loads(archive.read("package.json"))
    if projected is None or manifest != projected.model_dump(mode="json"):
        raise ValueError("ZIP manifest differs from this run's adopted delivery")
    delivery = manifest["delivery"]
    if (
        delivery["status"] not in ("confirmed", "unattended")
        or not outputs.document_draft
        or outputs.document_draft.version != delivery["paper_version"]
    ):
        raise ValueError("No adopted manuscript version")
    if not outputs.plan_proposal or not outputs.plan_proposal.decision:
        raise ValueError("Missing recorded plan decision")
    if outputs.plan_proposal.decision.chosen_plan_id not in {
        p.id for p in outputs.plan_proposal.plans
    }:
        raise ValueError("Recorded plan was not offered")
    digest = {item["artifact_id"]: item["sha256"] for item in package["files"]}
    if manifest["paper_citation"]["artifact_id"] not in digest:
        raise ValueError("Adopted manuscript not in ZIP")
    return outputs, result, digest


def _produced(workspace, paths, delivered):
    """Read only regular outputs of this invocation, and compare every adopted byte."""
    states = workspace.file_states()
    files = {}
    for ident, name in paths.items():
        path = workspace.resolve(name)
        if (
            not name
            or path.relative_to(workspace.root).as_posix() != name
            or path not in states
            or workspace.is_source_input(name)
            or PurePosixPath(name).parts[0] == "data"
        ):
            raise ValueError(f"Missing or invalid fresh output: {name}")
        data = workspace.read_snapshot_file(path, states[path])
        if hashlib.sha256(data).hexdigest() != delivered.get(ident):
            raise ValueError(f"Rebuilt output differs from delivered artifact: {name} ({ident})")
        files[ident] = data
    return files


def _raw(session, run, blobs, workspace, stage, inputs, delivered):
    # Deliberately skip recorded intermediates. Downstream workspaces receive
    # only the bytes produced by earlier successful steps of this invocation.
    body = {"replay_inputs": {"attachments": inputs["attachments"], "dependencies": []}}
    records = stage_replay_inputs(session, run, blobs, workspace, stage, body)
    for item in records:
        if delivered.get(item["artifact_id"]) != item["sha256"]:
            raise ValueError("Source table does not match the delivery")
    return records


def _cleaning_inputs(session, run, stages, delivered):
    preparation = stages["DATA_PREPARATION"].content
    ids = preparation["staged_attachment_ids"]
    recorded = preparation.get("staged_attachments")
    if recorded is not None:
        if [item["artifact_id"] for item in recorded] != ids:
            raise ValueError("Original cleaning inputs differ from the preparation record")
        return recorded

    # Earlier preparations only kept IDs. Prefer the actual staged aliases
    # from frozen experiment inputs over display names in the artifact table.
    experiment = stages["EXPERIMENTING"].content
    lanes = experiment.get("lane_outputs", {"main": experiment})
    aliases = {}
    for lane in lanes.values():
        for pin in lane["replay_inputs"]["attachments"]:
            ident = pin["artifact_id"]
            if ident in ids and aliases.setdefault(ident, pin) != pin:
                raise ValueError("Ambiguous historical attachment versions")
    attachments = []
    for ident in ids:
        row = session.get(ArtifactRow, ident)
        if not row or row.project_id != run.project_id or delivered.get(ident) != row.sha256:
            raise ValueError("Original cleaning input not in ZIP")
        attachments.append(
            aliases.get(ident)
            or {
                "artifact_id": ident,
                "name": row.name,
                "sha256": row.sha256,
            }
        )
    return attachments


def _clean(session, run, blobs, stages, outputs, delivered, directory, timeout, summary):
    stage = stages["DATA_PREPARATION"]
    cleaning = stage.content.get("cleaning") or {}
    profile = outputs.dataset_profile
    decision = profile.cleaning.decision if profile and profile.cleaning else None
    if not cleaning.get("executed") or (decision and decision.option_id == "use_raw"):
        reason = "use_raw" if decision and decision.option_id == "use_raw" else "not_executed"
        summary["cleaning"] = {"mode": "raw", "reason": reason}
        return {}
    if cleaning.get("status") != "passed":
        experiment = stages["EXPERIMENTING"].content
        lanes = experiment.get("lane_outputs", {"main": experiment})
        # Older experiments without an explicit empty selection are ambiguous.
        if decision or any(body["replay_inputs"].get("cleaned") != [] for body in lanes.values()):
            raise ValueError("No verified raw-data selection after unsuccessful cleaning")
        summary["cleaning"] = {"mode": "raw", "reason": "cleaning_unsuccessful"}
        return {}
    code = session.get(ArtifactRow, cleaning["final_code_artifact"])
    if (
        cleaning.get("status") != "passed"
        or not code
        or code.run_id != run.id
        or code.project_id != run.project_id
        or code.producer_step != stage.producer_step_id
        or code.kind != "code"
        or delivered.get(code.id) != code.sha256
    ):
        raise ValueError("Missing or mismatched adopted cleaning code")
    # Cleaning precedes plan selection and can use a different runtime.
    language = normalize_language(
        cleaning.get("language") or (run.params or {}).get("cleaning_language") or "python"
    )
    if artifact_file_name(code) != script_filename("cleaning", language):
        raise ValueError("Cleaning script does not match the recorded language")
    source = verified_bytes(blobs, code, 2 << 20)
    if not recorded_script_matches(cleaning, source):
        raise ValueError("Cleaning code differs from the recorded script receipt")
    script = source.decode("utf-8-sig")
    checks = run_static_checks(script, CLEANING_STATIC_PROFILE, language)
    if any(f["severity"] == "major" for f in checks):
        raise ValueError("Cleaning code failed preflight")
    workspace = TaskWorkspace(directory, "cleaning")
    attachments = _cleaning_inputs(session, run, stages, delivered)
    sources = _raw(session, run, blobs, workspace, stage, {"attachments": attachments}, delivered)
    if not sources:
        raise ValueError("No source tables available for cleaning")
    sandbox = CodeRunSandbox(workspace, timeout_s=timeout, output_limit=None)
    outcome = sandbox.spec().handler(
        {"code": script, "language": language},
        ToolCallContext(workspace.run_id, "cold_cleaning", "code_run"),
    )
    output = outcome.output or {}
    if not outcome.ok or output.get("exit_code") != 0:
        raise ValueError(f"Cleaning failed: {outcome.error or str(output.get('stderr'))[-640:]}")
    if output.get("executed_script_sha256") != hashlib.sha256(script.encode("utf-8")).hexdigest():
        raise ValueError("Cleaning replay did not confirm the submitted script bytes")
    pins = cleaning.get("cleaned_files")
    if pins is None:
        # Old records predate path pins. Resolve each registered table by its
        # exact name in the new output tree. Never borrow the old work directory.
        pins = []
        for ident in cleaning["adopted_artifacts"]:
            row = session.get(ArtifactRow, ident)
            if not row or row.producer_step != stage.producer_step_id or row.run_id != run.id:
                raise ValueError(f"Invalid cleaning output: {ident}")
            name = artifact_file_name(row)
            if not name.lower().endswith(LANE_TABLE_SUFFIXES):
                continue
            matches = [
                p
                for p in workspace.list_files()
                if p.startswith("cleaned/") and PurePosixPath(p).name == name
            ]
            if len(matches) != 1:
                raise ValueError(f"Ambiguous or missing historical cleaning output: {name}")
            pins.append({"artifact_id": ident, "sha256": row.sha256, "path": matches[0]})
    checked = ExperimentInputs(attachments=[], dependencies=[], cleaned=pins).cleaned
    if "cleaned_files" in cleaning:
        verified_cleaned_rows(session, run, None, checked)
    if not checked or any(
        pin.artifact_id not in cleaning["adopted_artifacts"]
        or delivered.get(pin.artifact_id) != pin.sha256
        for pin in checked
    ):
        raise ValueError("Cleaning outputs are not bound to delivered tables")
    fresh = _produced(workspace, {p.artifact_id: p.path for p in checked}, delivered)
    summary["cleaning"] = {
        "mode": "rebuilt",
        "code": code.id,
        "code_sha256": code.sha256,
        "executed_script_sha256": output["executed_script_sha256"],
        "language": language,
        "inputs": sources,
        "tables": pins,
    }
    return {pin.artifact_id: (pin, fresh[pin.artifact_id]) for pin in checked}


def _registered_checks(
    session: Session,
    run: TaskRunRow,
    blobs: LocalContentStore,
    stages: Mapping[str, StageOutputRow],
    plan_id: str,
    delivered: Mapping[str, str],
    generated: Mapping[str, bytes],
) -> dict[str, Any]:
    """Recompute the reviewed checks from data only. Never run code from the ZIP."""
    experiment = stages["EXPERIMENTING"].content
    stage = stages["VALIDATING"]
    report = stage.content.get("robustness") or {}
    script_id = report.get("final_code_artifact")
    script = session.get(ArtifactRow, script_id) if isinstance(script_id, str) else None
    if (
        not script
        or script.project_id != run.project_id
        or script.run_id != run.id
        or script.kind != "code"
        or artifact_file_name(script) != "validation_checks.py"
        or not stage.producer_step_id
        or script.producer_step != stage.producer_step_id
        or script.sha256 != delivered.get(script.id)
    ):
        raise ValueError("Missing adopted verifier in this delivery")
    # Bind the published code to the exact verifier selected after any repair.
    # Old deliveries predate the text digest. Their artifact checks still apply.
    source = verified_bytes(blobs, script)
    if not recorded_script_matches(report, source):
        raise ValueError("Adopted verifier differs from the validation script recorded by the run")
    attachments = experiment["replay_inputs"]["attachments"]
    if len(attachments) != 1 or len(generated) != 1:
        raise ValueError("Registered checks require a single source and result table")
    pin = attachments[0]
    raw = session.get(ArtifactRow, pin["artifact_id"])
    if (
        not raw
        or raw.project_id != run.project_id
        or raw.sha256 != pin["sha256"]
        or raw.sha256 != delivered.get(raw.id)
    ):
        raise ValueError("Missing registered source table")
    focus = assumptions_to_verify(plan_assumptions(stages["MODEL_PLANNING"].content, plan_id))
    receipt = replay_registered_checks(
        run.goal, experiment, stage.content, focus, verified_bytes(blobs, raw),
        next(iter(generated.values())),
    )
    return {**receipt, "verifier_sha256": script.sha256}


def _run(
    session, run, settings, directory, path, replay, timeout, summary, require_registered_checks
):
    blobs = LocalContentStore(settings.artifacts_dir)
    stages = _read_stages(session, run)
    outputs, verification, delivered = _read_delivery(session, run, blobs, path)
    summary["delivery"] = verification
    paper = stages["PAPER_WRITING"]
    manuscript = verification["manuscript"]
    rendered = render_paper_markdown(paper.content).encode("utf-8")
    if (
        paper.version != manuscript["version"]
        or hashlib.sha256(rendered).hexdigest() != manuscript["sha256"]
    ):
        raise ValueError("Delivered manuscript differs from the current paper stage")
    summary["stages"] = {
        key: {"version": row.version, "sha256": row.content_hash} for key, row in stages.items()
    }
    summary["plan_id"] = outputs.plan_proposal.decision.chosen_plan_id
    summary["paper_version"] = outputs.document_draft.version
    summary["validation_verdict"] = outputs.delivery_manifest.model_dump(mode="json")[
        "validation_verdict"
    ]
    # The verification command reruns the experiments. Keep the original validation
    # findings visible even when every experiment reproduces successfully.
    validation = stages["VALIDATING"].content
    summary["recorded_robustness"] = {
        lane: {
            "status": (body.get("robustness") or {}).get("status", "unknown"),
            "checks": len((body.get("robustness") or {}).get("checks") or []),
        }
        for lane, body in validation.get("lane_outputs", {"main": validation}).items()
    }
    experiment = stages["EXPERIMENTING"]
    branched = "lane_outputs" in experiment.content
    lanes = experiment.content["lane_outputs"] if branched else {"main": experiment.content}
    if not lanes:
        raise ValueError("No experiment branches")
    if require_registered_checks:
        if branched or experiment.content.get("implementation_method") != "registered_calculation":
            raise ValueError("Registered checks require a single registered calculation")
        if summary["validation_verdict"] != "pass":
            raise ValueError("The adopted validation verdict is not pass")
    order = experiment_order(lanes)
    metrics = _delivery_metrics(lanes, branched)
    if metrics != outputs.delivery_manifest.key_metrics:
        raise ValueError("Delivery metrics differ from the adopted experiments")
    cleaned = _clean(session, run, blobs, stages, outputs, delivered, directory, timeout, summary)
    fresh = {}
    edges = [
        pin["artifact_id"]
        for body in lanes.values()
        for pin in body["replay_inputs"]["dependencies"]
    ]
    dependencies = set(edges)
    summary["experiments"] = []
    for lane in order:
        workspace = None

        def prepare(target, stage, body, code):
            nonlocal workspace
            workspace = target
            if stage.id != experiment.id or delivered.get(code.id) != code.sha256:
                raise ValueError("Experiment code or stage differs from the delivery")
            for ident, name in body.get("adopted_output_paths", {}).items():
                row = session.get(ArtifactRow, ident)
                if (
                    not row
                    or row.run_id != run.id
                    or row.project_id != run.project_id
                    or not code.producer_step
                    or row.producer_step != code.producer_step
                    or artifact_file_name(row) != PurePosixPath(name).name
                    or row.sha256 != delivered.get(ident)
                ):
                    raise ValueError(f"Output does not belong to the experiment: {ident}")
            raw = body["replay_inputs"]
            pins = ExperimentInputs.model_validate(raw)
            records = _raw(session, run, blobs, target, stage, raw, delivered)
            tables = pins.cleaned if "cleaned" in raw else [p for p, _ in cleaned.values()]
            for pin in [*tables, *pins.dependencies]:
                ident = pin.artifact_id
                if pin in tables:
                    if ident not in cleaned or pin != cleaned[ident][0]:
                        raise ValueError(f"Unmatched cleaning input: {ident}")
                    data = cleaned[ident][1]
                else:
                    data = fresh[ident]
                if hashlib.sha256(data).hexdigest() != pin.sha256 or target.exists(pin.path):
                    raise ValueError(f"Upstream input mismatch: {pin.path}")
                target.write_bytes(pin.path, data)
                target.protect_input(pin.path, data)
                records.append(
                    {
                        "artifact_id": ident,
                        "sha256": pin.sha256,
                        "paths": [pin.path],
                        "rebuilt": True,
                    }
                )
            if not records:
                raise ValueError("No source or rebuilt inputs")
            return records

        result, receipt_path = replay(
            session,
            run,
            settings,
            directory,
            timeout_s=timeout,
            lane_id=lane if branched else None,
            prepare_inputs=prepare,
        )
        record = {
            "lane": lane,
            "status": "failed",
            "report": receipt_path.name,
            "executed_script_sha256": result.get("executed_script_sha256"),
            "metric_count": len(result["recorded_metrics"]),
            "files_verified": 0,
            "metrics_consistent": result["metrics_consistent"],
            "ignored_timing_metrics": result["ignored_timing_metrics"],
        }
        summary["experiments"].append(record)
        if result["status"] != "passed":
            raise ValueError(f"{lane}: runtime, script or metric mismatch, see {receipt_path.name}")
        paths = lanes[lane].get("adopted_output_paths", {})
        generated = _produced(workspace, paths, delivered)
        record.update(status="passed", files_verified=len(generated))
        if require_registered_checks:
            summary["registered_checks"] = _registered_checks(
                session, run, blobs, stages, summary["plan_id"], delivered, generated,
            )
        fresh.update((ident, data) for ident, data in generated.items() if ident in dependencies)
    summary["totals"] = {
        "experiments": len(order),
        "dependencies_rebuilt": len(edges),
        "metrics": len(metrics),
        "files_verified": sum(r["files_verified"] for r in summary["experiments"]),
    }


def verify_modeling_run(
    session, run, settings, destination, path, replay, *, timeout_s, require_registered_checks=False
):
    """A separate receipt and fresh workspace for every attempt, including failed attempts."""
    # Keep room for nested artifact and temporary filenames under Windows MAX_PATH.
    directory = Path(destination) / ("verification_" + uuid4().hex[:12])
    directory.mkdir(parents=True)
    receipt = directory / "verification.json"
    summary = {
        "run_id": run.id,
        "status": "running",
        "scope": "Delivery integrity, raw data cleaning and experiment reproducibility.",
    }
    if require_registered_checks:
        summary["scope"] += " Recompute the registered comparisons and plan observations."
    receipt.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    try:
        _run(
            session, run, settings, directory, path, replay, timeout_s, summary,
            require_registered_checks,
        )
        summary["status"] = "passed"
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OSError,
        BadZipFile,
        RuntimeError,
        WorkspaceViolation,
    ) as exc:
        summary.update(status="failed", error=str(exc))
    receipt.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary, receipt
