"""Replay a recorded experiment from verified raw inputs in a fresh workspace.

Developer CLI, like e6-report.py: reads the configured database, never changes runs.
Single-lane replay stages the registered inputs. With --delivery, verify the
current ZIP and regenerate cleaning and dependency files from raw inputs.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from uuid import uuid4

from omm_agent_skills.review import compare_metrics
from omm_agent_tools import CodeRunSandbox, TaskWorkspace, env_fingerprint
from omm_agent_tools.registry import ToolCallContext
from omm_api.blobstore import LocalContentStore
from omm_api.config import Settings
from omm_api.db import Database
from omm_api.experiment_replay import (
    experiment_sources,
    python_preflight,
    stage_replay_inputs,
)
from omm_api.experiment_replay import (
    export_device_task as write_device_task,
)
from omm_api.orm import TaskRunRow
from sqlalchemy import text


def export_device_task(session, run, settings, destination, outputs=None, **options):
    return write_device_task(
        session,
        run,
        LocalContentStore(settings.artifacts_dir),
        destination,
        outputs,
        preserve_output_layout=True,
        **options,
    )


def replay(
    session,
    run,
    settings,
    output_dir,
    *,
    timeout_s=300,
    lane_id=None,
    version=None,
    prepare_inputs=None,
):
    blobs = LocalContentStore(settings.artifacts_dir)
    stage, body, report, code_row, data = experiment_sources(
        session, run, blobs, lane_id=lane_id, version=version
    )
    language = body.get("language", "python")
    code = data.decode("utf-8-sig")
    if language == "python":
        python_preflight(code)
    output_dir = Path(output_dir)
    # Reserve a short, fresh directory. A collision must never reuse an old workspace.
    run_key = "replay_" + uuid4().hex[:12]
    (output_dir / run_key).mkdir(parents=True)
    workspace = TaskWorkspace(output_dir, run_key)
    inputs = (
        prepare_inputs(workspace, stage, body, code_row)
        if prepare_inputs
        else stage_replay_inputs(session, run, blobs, workspace, stage, body)
    )

    # Freeze receipt before executing any generated code. Never reuse the live run directory.
    receipt = {
        "run_id": run.id,
        "stage_output_id": stage.id,
        "stage_version": stage.version,
        "code_artifact_id": code_row.id,
        "lane_id": lane_id,
        "language": language,
        "code_sha256": code_row.sha256,
        "inputs": inputs,
        "workspace": str(workspace.root),
        "input_files": workspace.list_files(),
        "recorded_metrics": body.get("metrics") or {},
        "recorded_environment": report.get("env_fingerprint"),
        "seeds": report.get("seeds") or {},
    }
    receipt_file = output_dir / f"{workspace.run_id}.json"
    receipt["status"] = "running"
    receipt_file.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    sandbox = CodeRunSandbox(workspace, timeout_s=timeout_s, output_limit=None)
    fingerprint = env_fingerprint(sandbox.probes)["languages"].get(language, {})
    receipt["replay_environment"] = {
        key: fingerprint.get(key) for key in ("runtime", "version", "deps_hash")
    }
    result = sandbox.spec().handler(
        {"code": code, "language": language},
        ToolCallContext(workspace.run_id, "cold_replay", "code_run"),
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
    mode.add_argument(
        "--export-task",
        type=Path,
        metavar="NEW.ZIP",
        help="Export this experiment for an offline device",
    )
    parser.add_argument(
        "--expect", action="append", help="Output path produced by the exported script"
    )
    parser.add_argument("--lane", help="Select the experiment branch in a multi-lane run")
    parser.add_argument(
        "--delivery",
        type=Path,
        metavar="DELIVERY.ZIP",
        help="Check a completed run against its ZIP and rebuild all branches from source tables",
    )
    parser.add_argument("--version", type=int, help="Select a recorded experiment stage version")
    parser.add_argument("--timeout", type=float, default=300)
    args = parser.parse_args()
    if args.delivery and (args.lane or args.version is not None or not args.out):
        parser.error("--delivery requires --out and verifies the complete current run")
    if args.version is not None and args.version < 1:
        parser.error("--version must be positive")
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
            if args.delivery:
                from modeling_run_replay import verify_modeling_run

                receipt, path = verify_modeling_run(
                    session,
                    run,
                    settings,
                    args.out,
                    args.delivery,
                    replay,
                    timeout_s=args.timeout,
                )
                result = {"status": receipt["status"], "report": str(path)}
                if "error" in receipt:
                    result["error"] = receipt["error"]
                else:
                    result.update(receipt["totals"])
                    result["validation_verdict"] = receipt["validation_verdict"]
                    result["audit"] = receipt["delivery"]["audit"]
                print(json.dumps(result, ensure_ascii=False))
                return 0 if receipt["status"] == "passed" else 1
            if args.export_task:
                export_device_task(
                    session,
                    run,
                    settings,
                    args.export_task,
                    args.expect,
                    timeout_seconds=int(args.timeout),
                    lane_id=args.lane,
                    version=args.version,
                )
                print(args.export_task)
                return 0
            receipt, path = replay(
                session,
                run,
                settings,
                args.out,
                timeout_s=args.timeout,
                lane_id=args.lane,
                version=args.version,
            )
        print(json.dumps({"status": receipt["status"], "report": str(path)}, ensure_ascii=False))
        return 0 if receipt["status"] == "passed" else 1
    except (ValueError, OSError) as exc:
        print(f"REPLAY_NOT_READY: {exc}", file=sys.stderr)
        return 2
    finally:
        db.dispose()


if __name__ == "__main__":
    sys.exit(main())
