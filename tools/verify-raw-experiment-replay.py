"""Replay a recorded Python experiment from verified raw inputs in a fresh workspace.

Developer CLI, like e6-report.py: reads the configured database, never changes runs.
No old outputs, cleaned data, or undeclared helper scripts are copied. A missing
dependency is a reproducibility failure, not a reason to borrow live workspace files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from omm_agent_skills.review import compare_metrics
from omm_agent_skills.static_checks import EXPERIMENT_STATIC_PROFILE, run_static_checks
from omm_agent_tools import PythonSandbox, TaskWorkspace, env_fingerprint
from omm_agent_tools.registry import ToolCallContext
from omm_api.blobstore import LocalContentStore, local_content_digest
from omm_api.config import Settings
from omm_api.db import Database
from omm_api.device_script import (
    FILE_BYTES, TOTAL_BYTES, StageOrigin, StageOutputPin, bundle_task, prepare_local_task,
)
from omm_api.orm import ArtifactRow, StageOutputRow, TaskRunRow
from omm_api.workbook_input import stage_workbook
from sqlalchemy import select, text

MAX_INPUT_BYTES = 10 * 1024 * 1024


def verified_bytes(blobs, row, limit=MAX_INPUT_BYTES):
    if row is None or row.status != "READY":
        raise ValueError("Artifact is missing or not ready")
    digest = local_content_digest(row.uri, row.sha256)
    handle = blobs.open(digest) if digest else None
    if handle is None:
        raise ValueError(f"Artifact content unavailable: {row.id}")
    with handle:
        content = handle.read(limit + 1)
    if (
        len(content) > limit
        or hashlib.sha256(content).hexdigest() != digest
        or (row.size_bytes is not None and len(content) != row.size_bytes)
    ):
        raise ValueError(f"Artifact size/hash verification failed: {row.id}")
    return content


def _experiment_sources(session, run, blobs, *, lane_id=None):
    stage = session.scalars(
        select(StageOutputRow).where(
            StageOutputRow.run_id == run.id,
            StageOutputRow.node == "EXPERIMENTING",
            StageOutputRow.status == "current",
        )
    ).one_or_none()
    if stage is None:
        raise ValueError("No current experiment output; wait for the experiment to finish")
    body = stage.content
    branches = body.get("lane_outputs")
    if branches is not None:
        if lane_id is None or lane_id not in branches:
            raise ValueError("Select an experiment lane with --lane: " + ", ".join(sorted(branches)))
        body = branches[lane_id]
    elif lane_id is not None:
        raise ValueError("This experiment does not have the selected lane")
    report = body.get("sandbox_report") or {}
    code_id = report.get("final_code_artifact")
    code_row = session.get(ArtifactRow, code_id) if code_id else None
    if (
        code_row is None
        or code_row.run_id != run.id
        or code_row.project_id != run.project_id
        or code_row.kind != "code"
    ):
        raise ValueError("Final code is not a registered code artifact belonging to this run")
    return stage, body, report, code_row, verified_bytes(blobs, code_row, 2 * 1024 * 1024)


def _python_preflight(code):
    findings = run_static_checks(code, EXPERIMENT_STATIC_PROFILE)
    blocked = [item for item in findings if item["severity"] == "major"]
    if blocked:
        raise ValueError("Final code failed preflight: " + json.dumps(blocked, ensure_ascii=False))


def _stage_raw_inputs(session, run, blobs, workspace):
    inputs = []
    seen_ids, csv_names = set(), set()
    for item in (run.params or {}).get("attachment_metadata") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").replace("\\", "/").rsplit("/", 1)[-1]
        if not name.lower().endswith((".csv", ".xlsx")):
            continue
        ident = item.get("artifact_id")
        if ident in seen_ids:
            continue
        seen_ids.add(ident)
        row = session.get(ArtifactRow, ident) if ident else None
        if row is None or row.project_id != run.project_id:
            raise ValueError("Input is not a registered artifact belonging to this project")
        content = verified_bytes(blobs, row)
        if name.lower().endswith(".xlsx"):
            paths = stage_workbook(workspace, row.id, name, content, row.sha256)
        else:
            path = f"data/{row.id}/{name}" if name.casefold() in csv_names else f"data/{name}"
            workspace.write_bytes(path, content)
            csv_names.add(name.casefold())
            paths = [path]
        inputs.append({"artifact_id": row.id, "sha256": row.sha256, "paths": paths})
    if not inputs:
        raise ValueError("No verified raw table inputs; cannot claim raw-input reproducibility")
    return inputs


def _expected_outputs(session, run, blobs, body, report, requested):
    paths = body.get("adopted_output_paths") or {}
    if not paths:
        if requested:
            return list(requested), {}
        raise ValueError("No recorded output paths for this experiment; supply --expect for file replay")
    adopted = report.get("adopted_artifacts")
    produced = report.get("produced_artifacts")
    if (
        not isinstance(paths, dict)
        or not isinstance(adopted, list)
        or not isinstance(produced, list)
        or any(not isinstance(ident, str) for ident in [*adopted, *produced])
        or any(not isinstance(name, str) for name in paths.values())
        or not set(paths) <= set(adopted) <= set(produced)
    ):
        raise ValueError("Recorded output paths do not match this stage's adopted artifacts")
    if not requested and set(paths) != set(adopted):
        raise ValueError("Incomplete output paths; select registered outputs with --expect")
    ids = {name: ident for ident, name in paths.items()}
    outputs = list(requested or [paths[ident] for ident in adopted])
    if len(outputs) > 16:
        raise ValueError("Select up to 16 outputs with --expect")
    if len(ids) != len(paths) or not set(outputs) <= set(ids):
        raise ValueError("Expected outputs must match the registered workspace paths")
    pins = {}
    remaining = TOTAL_BYTES
    for name in outputs:
        row = session.get(ArtifactRow, ids[name])
        if (row is None or row.run_id != run.id or row.project_id != run.project_id
                or row.name != Path(name).name):
            raise ValueError("Output is not a registered artifact belonging to this experiment")
        if row.size_bytes is not None and row.size_bytes > min(FILE_BYTES, remaining):
            raise ValueError(f"Selected output exceeds the device file budget: {name}")
        remaining -= len(verified_bytes(blobs, row, min(FILE_BYTES, remaining)))
        pins[name] = StageOutputPin(artifact_id=row.id, sha256=row.sha256)
    return outputs, pins


def export_device_task(session, run, settings, destination, outputs=None, *, timeout_seconds=300, lane_id=None):
    """Pin the current stage's registered code and raw tables without running that code."""
    blobs = LocalContentStore(settings.artifacts_dir)
    stage, body, report, code_row, data = _experiment_sources(session, run, blobs, lane_id=lane_id)
    if report.get("status") not in (None, "passed"):
        raise ValueError("Experiment script did not pass the recorded sandbox checks")
    outputs, pins = _expected_outputs(session, run, blobs, body, report, outputs)
    language = body.get("language", "python")
    if language not in ("python", "r"):
        raise ValueError("Device task export supports Python and R")
    if language == "python":
        _python_preflight(data.decode("utf-8-sig"))
    script = "experiment.py" if language == "python" else "experiment.R"
    with tempfile.TemporaryDirectory(prefix="omm-stage-export-") as scratch:
        workspace = TaskWorkspace(scratch, "sources")
        _stage_raw_inputs(session, run, blobs, workspace)
        # Workbook staging also writes a private cache index. Scripts consume the original
        # workbook and its CSV views. Only those user inputs belong in the exported task.
        inputs = [p for p in workspace.list_files() if Path(p).name != ".worksheet-views.json"]
        workspace.write_bytes(script, data)
        manifest = workspace.root / "task.json"
        prepare_local_task(manifest, script, inputs, outputs, timeout_seconds=timeout_seconds,
                           origin=StageOrigin(run_id=run.id, stage_output_id=stage.id,
                                              stage_version=stage.version, code_artifact_id=code_row.id,
                                              lane_id=lane_id, outputs=pins))
        bundle_task(manifest, destination)


def replay(session, run, settings, output_dir, *, timeout_s=300, lane_id=None):
    blobs = LocalContentStore(settings.artifacts_dir)
    stage, body, report, code_row, data = _experiment_sources(session, run, blobs, lane_id=lane_id)
    if body.get("language", "python") != "python":
        raise ValueError("This replay verifier supports Python experiments only")
    code = data.decode("utf-8-sig")
    _python_preflight(code)
    workspace = TaskWorkspace(output_dir, "replay_" + uuid4().hex)
    inputs = _stage_raw_inputs(session, run, blobs, workspace)

    # Freeze receipt before executing any generated code. Never reuse the live run directory.
    receipt = {
        "run_id": run.id,
        "stage_output_id": stage.id,
        "stage_version": stage.version,
        "code_artifact_id": code_row.id,
        "lane_id": lane_id,
        "code_sha256": code_row.sha256,
        "inputs": inputs,
        "workspace": str(workspace.root),
        "input_files": workspace.list_files(),
        "recorded_metrics": body.get("metrics") or {},
        "recorded_environment": report.get("env_fingerprint"),
        "seeds": report.get("seeds") or {},
    }
    output_dir = Path(output_dir)
    receipt_file = output_dir / f"{workspace.run_id}.json"
    receipt["status"] = "running"
    receipt_file.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    fingerprint = env_fingerprint()
    receipt["replay_environment"] = {
        key: fingerprint[key] for key in ("runtime", "version", "deps_hash")
    }
    result = (
        PythonSandbox(workspace, timeout_s=timeout_s, output_limit=None)
        .spec()
        .handler(
            {"code": code},
            ToolCallContext(workspace.run_id, "cold_replay", "python_run"),
        )
    )
    output = result.output or {}
    stdout = str(output.get("stdout") or "")
    metrics = {}
    for line in stdout.splitlines():
        if line.startswith("OMM_METRICS_JSON:"):
            try:
                value = json.loads(line.split(":", 1)[1])
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                metrics = value
    ignored = []
    consistent, differences = compare_metrics(receipt["recorded_metrics"], metrics, ignored=ignored)
    succeeded = result.ok and output.get("exit_code") == 0
    receipt.update(
        {
            "status": "passed" if succeeded and consistent else "failed",
            "replay_metrics": metrics,
            "metrics_consistent": consistent,
            "differences": differences,
            "ignored_timing_metrics": ignored,
            "exit_code": output.get("exit_code"),
            "error": result.error,
            "stdout": stdout,
            "stderr": output.get("stderr"),
        }
    )
    receipt_file.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    return receipt, receipt_file


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path, help="Directory for local metric replay")
    mode.add_argument("--export-task", type=Path, metavar="NEW.ZIP", help="Export this experiment for an offline device")
    parser.add_argument("--expect", action="append", help="Output path produced by the exported script")
    parser.add_argument("--lane", help="Select the experiment branch in a multi-lane run")
    parser.add_argument("--timeout", type=float, default=300)
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be finite and positive")
    if args.expect and not args.export_task:
        parser.error("--expect requires --export-task")
    if args.export_task and (not float(args.timeout).is_integer() or args.timeout > 3600):
        parser.error("device task timeout must be an integer from 1 to 3600")
    settings = Settings()
    db = Database(settings.database_url)
    try:
        with db.session_factory() as session:
            if db.engine.dialect.name == "postgresql":
                session.execute(text("SET TRANSACTION READ ONLY"))
            run = session.get(TaskRunRow, args.run)
            if run is None:
                raise ValueError("Run does not exist")
            if args.export_task:
                export_device_task(session, run, settings, args.export_task, args.expect,
                                   timeout_seconds=int(args.timeout), lane_id=args.lane)
                print(args.export_task)
                return 0
            receipt, path = replay(session, run, settings, args.out, timeout_s=args.timeout,
                                   lane_id=args.lane)
        print(json.dumps({"status": receipt["status"], "report": str(path)}, ensure_ascii=False))
        return 0 if receipt["status"] == "passed" else 1
    except (ValueError, OSError) as exc:
        print(f"REPLAY_NOT_READY: {exc}", file=sys.stderr)
        return 2
    finally:
        db.dispose()


if __name__ == "__main__":
    sys.exit(main())
