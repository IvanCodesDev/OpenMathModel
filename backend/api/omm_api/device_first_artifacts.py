"""Prepare a paired-device experiment directly from its registered source artifacts."""

import tempfile
from pathlib import Path
from typing import Annotated

from omm_agent_core.modeling_lanes import LANE_TABLE_SUFFIXES
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .blobstore import ArtifactBlobStore
from .device_first_jobs import enqueue_first
from .device_script import (
    FILE_BYTES,
    MIB,
    TOTAL_BYTES,
    PinnedFile,
    ScriptTask,
    TaskPath,
    bundle_task,
    inspect_first_run,
)
from .errors import NotFoundError
from .experiment_replay import verified_bytes
from .orm import ArtifactRow, ExecutorDeviceRow, TaskRunRow
from .serialize import artifact_file_name, contract_artifact_kind

ArtifactId = Annotated[str, Field(min_length=1, max_length=64)]


class FirstRunInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    artifact_id: ArtifactId
    path: TaskPath = Field(pattern=r"^data/")


class FirstRunArtifacts(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    code_artifact_id: ArtifactId
    inputs: list[FirstRunInput] = Field(default_factory=list, max_length=16)
    outputs: list[TaskPath] = Field(min_length=1, max_length=16)
    timeout_seconds: int = Field(default=60, ge=1, le=300)
    cpu_seconds: int | None = Field(default=None, ge=1, le=3600)
    memory_mib: int | None = Field(default=None, ge=1, le=2**31 - 1)


def enqueue_first_artifacts(
    db: Session,
    run: TaskRunRow,
    device: ExecutorDeviceRow,
    blobs: ArtifactBlobStore,
    request: FirstRunArtifacts,
):
    """Snapshot owner-selected bytes; never import or execute the modeling code here."""
    ids = {request.code_artifact_id, *(i.artifact_id for i in request.inputs)}
    rows = {
        r.id: r
        for r in db.scalars(
            select(ArtifactRow).where(
                ArtifactRow.id.in_(ids),
                ArtifactRow.project_id == run.project_id,
                (ArtifactRow.run_id == run.id) | ArtifactRow.run_id.is_(None),
            )
        )
    }
    code = rows.get(request.code_artifact_id)
    if ids != rows.keys() or code is None or code.run_id != run.id:
        raise NotFoundError("所选产物不属于本次任务或其项目输入")
    suffix = Path(artifact_file_name(code)).suffix.lower()
    if code.kind != "code" or suffix not in {".py", ".r"}:
        raise ValueError("请选择已登记的 Python 或 R 代码产物")
    script = "experiment.py" if suffix == ".py" else "experiment.R"
    source = verified_bytes(blobs, code, MIB)
    remaining = TOTAL_BYTES
    files = []
    for item in request.inputs:
        row = rows[item.artifact_id]
        name = artifact_file_name(row)
        suffix_in = Path(name).suffix.lower()
        if (
            suffix_in not in LANE_TABLE_SUFFIXES
            or Path(item.path).suffix.lower() != suffix_in
            or contract_artifact_kind(row.kind, name) not in {"dataset", "table"}
        ):
            raise ValueError("输入须为 CSV、TSV、XLSX 或 JSON 数据产物且保留原始扩展名")
        data = verified_bytes(blobs, row, min(FILE_BYTES, remaining))
        remaining -= len(data)
        files.append((PinnedFile(name=item.path, sha256=row.sha256), data))
    # Validate all file/directory collisions before creating any local source files.
    task = ScriptTask(
        version="openmathmodel/script-task/v1",
        language="python" if suffix == ".py" else "r",
        script=PinnedFile(name=script, sha256=code.sha256),
        inputs=[pin for pin, _ in files],
        outputs=request.outputs,
        timeout_seconds=request.timeout_seconds,
        cpu_seconds=request.cpu_seconds,
        memory_mib=request.memory_mib,
    )
    with tempfile.TemporaryDirectory(prefix="omm-first-artifacts-") as tmp:
        directory = Path(tmp)
        (directory / script).write_bytes(source)
        for pin, data in files:
            path = directory / pin.name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        manifest, archive = directory / "task.json", directory / "task.zip"
        manifest.write_bytes((task.model_dump_json(indent=2) + "\n").encode())
        bundle_task(manifest, archive)
        task, digest = inspect_first_run(archive)
        return enqueue_first(db, run, device, task, digest, archive.read_bytes())
