"""Stage a pinned case and submit through the same project and task APIs as the web client."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from .mmbench_data import Benchmark, Case, receipt_lock, sha256, write_json


def prepare(bench: Benchmark, case: Case, destination: Path) -> dict:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        return verify_prepared(case, destination)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".mmbench-") as tmp:
        stage = Path(tmp) / "case"
        stage.mkdir()
        raw = bench.read(case.statement)
        (stage / "problem.json").write_bytes(raw)
        (stage / "statement.txt").write_bytes(case.text().encode())
        files = []
        for source in case.attachments:
            name = case.data_name(source)
            body = bench.read(source)
            path = stage / "data" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            files.append(
                {"path": name, "bytes": len(body), "sha256": sha256(body), "git_blob": source.blob}
            )
        receipt = {
            **case.identity(),
            "statement_git_blob": case.statement.blob,
            "statement_text_sha256": sha256(case.text().encode()),
            "attachments": files,
            "unresolved_dataset_paths": case.unresolved_paths(),
        }
        write_json(stage / "case.json", receipt)
        try:
            stage.rename(destination)
        except OSError:
            if not destination.is_dir():
                raise
            return verify_prepared(case, destination)
    return receipt


def verify_prepared(case: Case, folder: Path) -> dict:
    receipt = json.loads((folder / "case.json").read_bytes())
    case.statement.verify((folder / "problem.json").read_bytes())
    text = (folder / "statement.txt").read_bytes()
    if text != case.text().encode():
        raise ValueError("Prepared problem text changed")
    files = []
    for source in case.attachments:
        name = case.data_name(source)
        body = (folder / "data" / name).read_bytes()
        source.verify(body)
        files.append(
            {"path": name, "bytes": source.size, "sha256": sha256(body), "git_blob": source.blob}
        )
    expected = {
        **case.identity(),
        "statement_git_blob": case.statement.blob,
        "statement_text_sha256": sha256(text),
        "attachments": files,
        "unresolved_dataset_paths": case.unresolved_paths(),
    }
    if expected != receipt:
        raise ValueError("Prepared case manifest differs from the pinned revision")
    return receipt


def submission_issues(case: Case) -> list[str]:
    issues = [f"Unresolved input: {p}" for p in case.unresolved_paths()]
    # The API currently stages five CSV/XLSX tables up to 10 MiB each; neither
    # the solver nor the comparison should silently work on an incomplete input.
    if len(case.attachments) > 5:
        issues.append("The project sandbox stages up to five input tables")
    for source in case.attachments:
        name = case.data_name(source)
        if (
            "/" in name
            or Path(name).suffix.lower() not in (".xlsx", ".csv")
            or source.size > 10 << 20
        ):
            issues.append(f"Input is outside the sandbox table format or size limits: {name}")
            break
    if len(case.text()) > 22_000:
        issues.append("Complete statement exceeds the task attachment context budget")
    return issues


def submit(
    client,
    project: str,
    case: Case,
    folder: Path,
    state_path: Path,
    *,
    max_model_calls: int | None = None,
) -> str:
    with receipt_lock(state_path.with_name(state_path.name + ".lock")):
        return _submit(client, project, case, folder, state_path, max_model_calls)


def _recover_upload(client, project: str, name: str, digest: str) -> dict | None:
    """Recover a project attachment if the POST succeeded before the connection was lost."""
    offset = 0
    while True:
        response = client.get(
            f"/api/v1/projects/{project}/artifacts", params={"limit": 200, "offset": offset}
        )
        response.raise_for_status()
        page = response.json()
        for row in page["items"]:
            if (
                row["uri"] == f"local://{digest}/{name}"
                and row["sha256"] == digest
                and row["kind"] == "dataset"
                and row["status"] == "READY"
                and row["project_id"] == project
                and row.get("run_id") is None
            ):
                return row
        offset += len(page["items"])
        if not page["items"] or offset >= page["total"]:
            return None


def _submit(client, project, case, folder, state_path, max_model_calls):
    from uuid import uuid4

    if max_model_calls is not None and max_model_calls < 1:
        raise ValueError("max_model_calls must be positive")
    issues = submission_issues(case)
    if issues:
        raise ValueError("; ".join(issues))
    manifest = verify_prepared(case, folder)
    scope = {
        "case": case.identity(),
        "project": project,
        "server": str(client.base_url),
        "max_model_calls": max_model_calls,
    }
    if state_path.exists():
        state = json.loads(state_path.read_bytes())
        if state["scope"] != scope:
            raise ValueError(
                "This submission receipt belongs to a different case, project, server or budget"
            )
    else:
        state = {"scope": scope, "key": "mmbench-" + uuid4().hex, "uploads": {}}
        write_json(state_path, state)
    if "run_id" in state:
        prior = client.get(f"/api/v1/task-runs/{state['run_id']}")
        prior.raise_for_status()
        if (
            prior.json()["project_id"] != project
            or prior.json()["params"]["mmbench"] != case.identity()
        ):
            raise ValueError("Stored run does not match the submitted case")
        return state["run_id"]

    text = case.text()
    inputs = [
        (
            f"MM-Bench-{case.id}-part{i // 11000 + 1}.txt",
            text[i : i + 11000].encode(),
            text[i : i + 11000],
        )
        for i in range(0, len(text), 11000)
    ]
    for entry in manifest["attachments"]:
        name = entry["path"]
        data = (folder / "data" / name).read_bytes()
        if sha256(data) != entry["sha256"]:
            raise ValueError(f"Input changed before upload: {name}")
        inputs.append((name, data, ""))
    metadata = []
    for name, data, excerpt in inputs:
        digest = sha256(data)
        if name not in state["uploads"]:
            artifact = None
            if state.get("pending") == name:
                artifact = _recover_upload(client, project, name, digest)
            if artifact is None:
                state["pending"] = name
                write_json(state_path, state)
                response = client.post(
                    f"/api/v1/projects/{project}/artifacts",
                    data={"kind": "dataset"},
                    files={"file": (name, data)},
                )
                response.raise_for_status()
                artifact = response.json()
            if artifact["sha256"] != digest or artifact["project_id"] != project:
                raise ValueError("Uploaded artifact did not match the selected project and content")
            state["uploads"][name] = {"artifact_id": artifact["id"], "sha256": digest}
            state.pop("pending", None)
            write_json(state_path, state)
        uploaded = state["uploads"][name]
        if uploaded["sha256"] != digest:
            raise ValueError(f"Submission receipt contains a different input: {name}")
        metadata.append({"name": name, **uploaded, "excerpt": excerpt})

    payload = {
        "project_id": project,
        "goal": f"Solve MM-Bench {case.id} using the attached complete statement and inputs.",
        "params": {
            "mmbench": case.identity(),
            "attachment_metadata": metadata,
            "knowledge_retrieval": False,
        },
    }
    if max_model_calls:
        payload["budget"] = {"max_model_calls": max_model_calls}
    response = client.post(
        "/api/v1/task-runs", json=payload, headers={"Idempotency-Key": state["key"]}
    )
    response.raise_for_status()
    result = response.json()
    state["run_id"] = result["id"]
    write_json(state_path, state)
    return result["id"]
