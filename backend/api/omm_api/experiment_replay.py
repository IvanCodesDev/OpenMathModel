"""Reconstruct offline modeling tasks from registered experiment artifacts."""

import hashlib
import json
import tempfile
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from xml.etree.ElementTree import ParseError

from omm_agent_core.modeling_lanes import LANE_TABLE_SUFFIXES
from omm_agent_core.validation import recorded_script_matches
from omm_agent_skills.static_checks import EXPERIMENT_STATIC_PROFILE, run_static_checks
from omm_agent_tools import TaskWorkspace
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import literal, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from .blobstore import ArtifactBlobStore, local_content_digest
from .device_script import (
    FILE_BYTES,
    MIB,
    TOTAL_BYTES,
    OutputFile,
    ScriptEnvironment,
    ScriptReceipt,
    StageOrigin,
    StageOutputPin,
    TaskPath,
    bundle_task,
    prepare_local_task,
    read_result_receipt,
    verify_local_result,
)
from .orm import (
    ArtifactRow,
    DomainEventRow,
    ReplayVerificationRow,
    StageOutputRow,
    StepRunRow,
    TaskRunRow,
)
from .serialize import artifact_file_name, as_utc, utcnow
from .stage_evidence import adopted_device_fingerprint
from .stage_outputs import invalidated_stages, replay_stage_outputs
from .stage_versions import MAX_STAGE_VERSION, verified_stage_content
from .workbook_input import stage_workbook

MAX_INPUT_BYTES = 10 * 1024 * 1024


class AttachmentPin(StageOutputPin):
    name: str = Field(min_length=1)


class DependencyPin(StageOutputPin):
    path: TaskPath = Field(pattern=r"^data/lane-inputs/[1-9][0-9]*/[^/]+$")


class CleanedPin(StageOutputPin):
    path: TaskPath = Field(pattern=r"^cleaned/.+$")

    @field_validator("path")
    @classmethod
    def supported_table(cls, path: str) -> str:
        if not path.lower().endswith(LANE_TABLE_SUFFIXES):
            raise ValueError("清洗快照只接受 CSV、TSV、XLSX 和 JSON 数据")
        return path


class ExperimentInputs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    attachments: list[AttachmentPin]
    dependencies: list[DependencyPin]
    # Never backfill an older snapshot with the current run's cleaned files.
    cleaned: list[CleanedPin] = Field(default_factory=list)

    @field_validator("cleaned")
    @classmethod
    def unique_cleaned_inputs(cls, pins: list[CleanedPin]) -> list[CleanedPin]:
        paths = {pin.path.casefold() for pin in pins}
        if len(paths) != len(pins) or len({pin.artifact_id for pin in pins}) != len(pins):
            raise ValueError("清洗快照存在重复路径或产物")
        if any(
            parent.as_posix().casefold() in paths
            for pin in pins
            for parent in Path(pin.path).parents
        ):
            raise ValueError("清洗快照的文件和目录重名")
        return pins


class ExperimentVersionNotFoundError(ValueError):
    pass


class ExperimentSourceMismatchError(ValueError):
    """The artifact exists, but it is not the program bound to this experiment."""


class InvalidReplayResult(ValueError):
    pass


class MatchedReplayFile(OutputFile):
    artifact_id: str


class ReplayPackageChange(BaseModel):
    recorded: str | None
    replayed: str | None


class AdoptedEnvironmentComparison(BaseModel):
    source_job_id: str
    source_result_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    system_matches: bool
    runtime_version_matches: bool
    architecture_matches: bool | None
    package_version_changes: dict[str, ReplayPackageChange] | None
    cuda_matches: bool | None


class ReplayVerification(BaseModel):
    run_id: str
    stage_output_id: str
    stage_version: int = Field(ge=1)
    lane_id: str | None
    code_artifact_id: str
    task_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    result_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    verified_at: datetime
    coverage: Literal["all_adopted_outputs", "selected_adopted_outputs"]
    adopted_output_count: int = Field(ge=1)
    matched_outputs: list[MatchedReplayFile] = Field(min_length=1, max_length=16)
    language: Literal["python", "r", "matlab"]
    device_reported_runtime: str
    device_reported_system: str
    device_reported_environment: ScriptEnvironment | None
    environment_comparison: AdoptedEnvironmentComparison | None = None


def _compare_adopted_environment(
    body: dict, receipt: ScriptReceipt
) -> AdoptedEnvironmentComparison | None:
    fingerprint = adopted_device_fingerprint(body, receipt.task.language)
    if fingerprint is None or fingerprint.execution_device is None:
        return None
    device = fingerprint.execution_device
    try:
        previous = ScriptEnvironment(
            architecture=device.architecture,
            package_versions=device.package_versions,
            cuda=device.cuda.model_dump(exclude={"device", "image"}) if device.cuda else None,
        )
    except ValidationError:
        return None
    return AdoptedEnvironmentComparison(
        source_job_id=device.job_id,
        source_result_sha256=device.result_sha256,
        **receipt.compare_with_recorded(device.system, fingerprint.version, previous),
    )


def verified_bytes(
    blobs: ArtifactBlobStore, row: ArtifactRow | None, limit: int = MAX_INPUT_BYTES
) -> bytes:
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


def _withdrawn(session: Session, stage: StageOutputRow) -> bool:
    """Older stores can still mark a withdrawn attempt current during a retry."""
    if stage.status != "current":
        return True
    # Avoid loading the full event stream and the large outputs of other steps.
    events = session.execute(
        select(DomainEventRow.event_type, DomainEventRow.payload)
        .where(
            DomainEventRow.run_id == stage.run_id,
            DomainEventRow.event_type.in_(
                ("STEP_STARTED", "RUN_REDO", "RUN_RETRIED", "REVIEW_RESOLVED")
            ),
        )
        .order_by(DomainEventRow.seq.desc())
    )
    for kind, payload in events:
        if kind == "STEP_STARTED" and payload.get("state") == stage.node:
            return bool(stage.producer_step_id and payload.get("step_id") != stage.producer_step_id)
        if stage.node in invalidated_stages(kind, payload):
            return True
    return False


def _code_belongs_to_version(
    session: Session, stage: StageOutputRow, lane_id: str | None, code: ArtifactRow,
) -> bool:
    if lane_id is None:
        return not stage.producer_step_id or code.producer_step == stage.producer_step_id
    if not stage.producer_step_id or not code.producer_step:
        return False
    if code.producer_step == stage.producer_step_id:
        # Modern workspaces begin with the step that actually ran the lane.
        # A copied checkpoint cannot be relabelled as a fresh execution.
        workspaces = stage.content.get("lane_workspaces")
        workspace = workspaces.get(lane_id) if isinstance(workspaces, dict) else None
        if isinstance(workspace, str) and workspace.startswith("step_") and "/" in workspace:
            return workspace.partition("/")[0] == code.producer_step
        return True

    # A retry or source repair may retain a lane. Verify its checkpoint against
    # the requested join, even if a newer version has since replaced that join.
    states, _ = replay_stage_outputs(session, stage.run_id, through_step=stage.producer_step_id)
    state = states.get(stage.node)
    if not state or state.step_id != stage.producer_step_id or state.outputs != stage.content:
        return False
    restored = state.restored.get(code.id)
    if not restored or restored.lane_id != lane_id:
        return False
    return restored.matches(
        code, session.get(StepRunRow, code.producer_step), session.get(StepRunRow, state.step_id),
    )


def experiment_sources(
    session: Session,
    run: TaskRunRow,
    blobs: ArtifactBlobStore,
    *,
    lane_id: str | None = None,
    version: int | None = None,
) -> tuple[StageOutputRow, dict[str, Any], dict[str, Any], ArtifactRow, bytes]:
    query = select(StageOutputRow).where(
        StageOutputRow.run_id == run.id, StageOutputRow.node == "EXPERIMENTING"
    )
    if version is not None:
        if not 1 <= version <= MAX_STAGE_VERSION:
            raise ExperimentVersionNotFoundError("没有可导出的实验阶段版本")
        query = query.where(StageOutputRow.version == version)
    stage = session.scalar(query.order_by(StageOutputRow.version.desc()).limit(1))
    if stage is None:
        raise ExperimentVersionNotFoundError("没有可导出的实验阶段版本")
    withdrawn = _withdrawn(session, stage)
    if version is None and withdrawn:
        raise ExperimentVersionNotFoundError("当前实验已撤回。请指定要复算的历史版本")
    body = verified_stage_content(stage)
    branches = body.get("lane_outputs")
    if branches is not None:
        if lane_id is None:
            raise ValueError(
                "Select an experiment lane (--lane / lane_id): " + ", ".join(sorted(branches))
            )
        if lane_id not in branches:
            raise ExperimentVersionNotFoundError("该实验版本没有指定的子问题")
        body = branches[lane_id]
    elif lane_id is not None:
        raise ExperimentVersionNotFoundError("该实验版本没有指定的子问题")
    if withdrawn and "replay_inputs" not in body:
        raise ValueError("缺少输入快照。无法还原该历史版本")
    report = body.get("sandbox_report") or {}
    code_id = report.get("final_code_artifact") if isinstance(report, dict) else None
    code_row = session.get(ArtifactRow, code_id) if isinstance(code_id, str) else None
    if (
        code_row is None
        or code_row.run_id != run.id
        or code_row.project_id != run.project_id
        or code_row.kind != "code"
        or not _code_belongs_to_version(session, stage, lane_id, code_row)
    ):
        raise ValueError("Final code is not a registered code artifact belonging to this run")
    source = verified_bytes(blobs, code_row, 2 * 1024 * 1024)
    if not recorded_script_matches(body, source):
        raise ExperimentSourceMismatchError(
            "Final code differs from the script recorded by the experiment"
        )
    return stage, body, report, code_row, source


def python_preflight(code: str) -> None:
    findings = run_static_checks(code, EXPERIMENT_STATIC_PROFILE)
    blocked = [item for item in findings if item["severity"] == "major"]
    if blocked:
        raise ValueError("Final code failed preflight: " + json.dumps(blocked, ensure_ascii=False))


def verified_cleaned_rows(
    session: Session, run: TaskRunRow, stage: StageOutputRow | None, pins: list[CleanedPin]
) -> dict[str, ArtifactRow]:
    """Use current preparation for a live run and the pinned producer for past experiments."""
    if not pins:
        return {}
    rows = {
        row.id: row
        for row in session.scalars(
            select(ArtifactRow).where(
                ArtifactRow.id.in_([pin.artifact_id for pin in pins]),
                ArtifactRow.run_id == run.id,
                ArtifactRow.project_id == run.project_id,
            )
        )
    }
    producers = {row.producer_step for row in rows.values()}
    if len(rows) != len(pins) or len(producers) != 1 or None in producers:
        raise ValueError("清洗产物不属于同一次数据准备")
    source = session.scalar(
        select(StageOutputRow)
        .join(StepRunRow, StageOutputRow.producer_step_id == StepRunRow.id)
        .where(
            StepRunRow.id == producers.pop(),
            StepRunRow.run_id == run.id,
            StepRunRow.node == "DATA_PREPARATION",
            StepRunRow.status == "SUCCEEDED",
            StageOutputRow.run_id == run.id,
            StageOutputRow.node == "DATA_PREPARATION",
            StageOutputRow.created_at <= stage.created_at
            if stage
            else StageOutputRow.status == "current",
        )
    )
    if source is None:
        raise ValueError("该实验版本缺少已完成的数据准备记录")
    cleaning = verified_stage_content(source).get("cleaning")
    if (
        not isinstance(cleaning, dict)
        or cleaning.get("status") != "passed"
        or not isinstance(cleaning.get("adopted_artifacts"), list)
        or not isinstance(cleaning.get("cleaned_files"), list)
    ):
        raise ValueError("该实验版本缺少已采用的清洗记录")
    for pin in pins:
        row = rows[pin.artifact_id]
        if (
            row.sha256 != pin.sha256
            or artifact_file_name(row) != Path(pin.path).name
            or pin.artifact_id not in cleaning["adopted_artifacts"]
            or pin.model_dump() not in cleaning["cleaned_files"]
        ):
            raise ValueError(f"清洗产物与实验版本记录不符 ({pin.artifact_id})")
    return rows


def _write_input(workspace: TaskWorkspace, path: str, content: bytes) -> None:
    if workspace.resolve(path) != workspace.root / path:
        raise ValueError(f"复算输入路径已改变 {path}")
    if workspace.exists(path):
        raise ValueError(f"复算输入文件重名 {path}")
    workspace.write_bytes(path, content)
    workspace.protect_input(path, content)


def stage_replay_inputs(
    session: Session,
    run: TaskRunRow,
    blobs: ArtifactBlobStore,
    workspace: TaskWorkspace,
    stage: StageOutputRow,
    body: dict[str, Any],
    *,
    max_files: int | None = None,
) -> list[dict[str, Any]]:
    inputs = []
    seen_ids: set[str] = set()
    csv_names: set[str] = set()
    frozen = (
        ExperimentInputs.model_validate(body["replay_inputs"]) if "replay_inputs" in body else None
    )
    attachments = (
        [pin.model_dump() for pin in frozen.attachments]
        if frozen is not None
        else (run.params or {}).get("attachment_metadata") or []
    )
    dependencies = frozen.dependencies if frozen is not None else []
    cleaned = frozen.cleaned if frozen is not None else []
    file_count = len(dependencies) + len(cleaned)
    if max_files is not None and file_count > max_files:
        raise ValueError(f"该版本的输入超过设备任务的 {max_files} 个文件上限")
    cleaned_rows = verified_cleaned_rows(session, run, stage, cleaned)
    for item in attachments:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").replace("\\", "/").rsplit("/", 1)[-1]
        if not name.lower().endswith((".csv", ".xlsx")):
            continue
        ident = item.get("artifact_id")
        if not isinstance(ident, str) or not ident:
            raise ValueError("原始输入缺少产物标识")
        if ident in seen_ids:
            continue
        seen_ids.add(ident)
        row = session.get(ArtifactRow, ident)
        if row is None or row.project_id != run.project_id:
            raise ValueError("Input is not a registered artifact belonging to this project")
        if row.sha256 is None:
            raise ValueError(f"输入产物缺少 SHA-256 ({row.id})")
        if frozen is not None and row.sha256 != item["sha256"]:
            raise ValueError(f"原始输入与实验版本记录的 SHA-256 不符 ({row.id})")
        if frozen is None:
            attached, completed = as_utc(row.created_at), as_utc(stage.created_at)
            if not attached or not completed or attached > completed:
                raise ValueError("无法确认该附件在旧实验完成时已经存在")
        content = verified_bytes(blobs, row)
        if name.lower().endswith(".xlsx"):
            try:
                paths = stage_workbook(workspace, row.id, name, content, row.sha256)
            except (zipfile.BadZipFile, KeyError, ParseError) as exc:
                raise ValueError(f"无法读取原始工作簿 {row.id}") from exc
            file_count += 1  # Include the original workbook as well as the CSV views.
        else:
            path = f"data/{row.id}/{name}" if name.casefold() in csv_names else f"data/{name}"
            _write_input(workspace, path, content)
            csv_names.add(name.casefold())
            paths = [path]
        file_count += len(paths)
        if max_files is not None and file_count > max_files:
            raise ValueError(f"该版本的输入超过设备任务的 {max_files} 个文件上限")
        inputs.append({"artifact_id": row.id, "sha256": row.sha256, "paths": paths})
    if frozen is None and not inputs:
        raise ValueError("No verified raw table inputs; cannot claim raw-input reproducibility")
    for pin in cleaned:
        row = cleaned_rows[pin.artifact_id]
        _write_input(workspace, pin.path, verified_bytes(blobs, row, FILE_BYTES))
        inputs.append({"artifact_id": row.id, "sha256": pin.sha256, "paths": [pin.path]})
    for dep in dependencies:
        row = session.get(ArtifactRow, dep.artifact_id)
        if (
            row is None
            or row.project_id != run.project_id
            or row.run_id != run.id
            or row.sha256 != dep.sha256
            or artifact_file_name(row) != Path(dep.path).name
        ):
            raise ValueError(f"上游分支产物与实验版本记录不符 ({dep.artifact_id})")
        _write_input(workspace, dep.path, verified_bytes(blobs, row, FILE_BYTES))
        inputs.append({"artifact_id": row.id, "sha256": dep.sha256, "paths": [dep.path]})
    return inputs


def _expected_outputs(
    session: Session,
    run: TaskRunRow,
    blobs: ArtifactBlobStore,
    body: dict[str, Any],
    report: dict[str, Any],
    requested: Sequence[str] | None,
    *,
    producer_step: str | None,
) -> tuple[list[str], dict[str, StageOutputPin]]:
    paths = body.get("adopted_output_paths") or {}
    if not paths:
        if requested:
            return list(requested), {}
        raise ValueError("No recorded output paths; supply --expect (API: expect) for file replay")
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
        if (
            row is None
            or row.sha256 is None
            or row.run_id != run.id
            or row.project_id != run.project_id
            or artifact_file_name(row) != Path(name).name
            or (producer_step is not None and row.producer_step != producer_step)
        ):
            raise ValueError("Output is not a registered artifact belonging to this experiment")
        if row.size_bytes is not None and row.size_bytes > min(FILE_BYTES, remaining):
            raise ValueError(f"Selected output exceeds the device file budget: {name}")
        remaining -= len(verified_bytes(blobs, row, min(FILE_BYTES, remaining)))
        pins[name] = StageOutputPin(artifact_id=row.id, sha256=row.sha256)
    return outputs, pins


@contextmanager
def _stage_manifest(
    session: Session,
    run: TaskRunRow,
    blobs: ArtifactBlobStore,
    outputs: Sequence[str] | None = None,
    *,
    timeout_seconds: int = 300,
    lane_id: str | None = None,
    version: int | None = None,
    preserve_output_layout: bool = False,
) -> Iterator[tuple[Path, StageOrigin, int, dict[str, Any]]]:
    """Reconstruct the same manifest for download and for server-side comparison."""
    stage, body, report, code_row, data = experiment_sources(
        session, run, blobs, lane_id=lane_id, version=version
    )
    if report.get("status") not in (None, "passed"):
        raise ValueError("Experiment script did not pass the recorded sandbox checks")
    output_paths, pins = _expected_outputs(
        session, run, blobs, body, report, outputs, producer_step=code_row.producer_step
    )
    language = body.get("language", "python")
    if language not in ("python", "r", "matlab"):
        raise ValueError("Device task export supports Python, R and MATLAB")
    if language == "python":
        python_preflight(data.decode("utf-8-sig"))
    script = {"python": "experiment.py", "r": "experiment.R", "matlab": "experiment.m"}[language]
    with tempfile.TemporaryDirectory(prefix="omm-stage-export-") as scratch:
        workspace = TaskWorkspace(scratch, "sources", quota_bytes=TOTAL_BYTES + 2 * MIB)
        stage_replay_inputs(session, run, blobs, workspace, stage, body, max_files=16)
        # Workbook staging also writes a private cache index. Scripts consume the original
        # workbook and its CSV views. Only those user inputs belong in the exported task.
        inputs = [p for p in workspace.list_files() if Path(p).name != ".worksheet-views.json"]
        workspace.write_bytes(script, data)
        manifest = workspace.root / "task.json"
        fingerprint = adopted_device_fingerprint(body, language) if preserve_output_layout else None
        device = fingerprint.execution_device if fingerprint else None
        origin = StageOrigin(
            run_id=run.id,
            stage_output_id=stage.id,
            stage_version=stage.version,
            code_artifact_id=code_row.id,
            lane_id=lane_id,
            outputs=pins,
            output_directories=(
                sorted(path.root for path in device.output_directories)
                if device and device.output_directories
                else []
            ),
        )
        prepare_local_task(
            manifest, script, inputs, output_paths, timeout_seconds=timeout_seconds, origin=origin
        )
        adopted_count = len(set(report["adopted_artifacts"])) if pins else 0
        yield manifest, origin, adopted_count, body


def export_device_task(
    session: Session,
    run: TaskRunRow,
    blobs: ArtifactBlobStore,
    destination: Path,
    outputs: Sequence[str] | None = None,
    *,
    timeout_seconds: int = 300,
    lane_id: str | None = None,
    version: int | None = None,
    preserve_output_layout: bool = False,
) -> StageOrigin:
    with _stage_manifest(
        session,
        run,
        blobs,
        outputs,
        timeout_seconds=timeout_seconds,
        lane_id=lane_id,
        version=version,
        preserve_output_layout=preserve_output_layout,
    ) as (manifest, origin, _, _body):
        bundle_task(manifest, destination)
        return origin


def verify_stage_result(
    session: Session,
    run: TaskRunRow,
    blobs: ArtifactBlobStore,
    result: Path,
    result_sha256: str,
    *,
    expected_task_sha256: str | None = None,
) -> ReplayVerification:
    try:
        claimed = read_result_receipt(result)
    except ValueError as exc:
        raise InvalidReplayResult("无法读取结果包中的执行回执") from exc
    if expected_task_sha256 is not None and claimed.task_sha256 != expected_task_sha256:
        raise InvalidReplayResult("结果包对应的任务清单与该租约下载的清单不同")
    declaration = claimed.task
    hint = declaration.origin
    if hint is None or hint.run_id != run.id:
        raise InvalidReplayResult("结果包未关联到当前实验任务")
    # A retry may arrive after the original blob has expired. The server calculated
    # this archive digest from the upload, so its existing observation still applies.
    previous = session.scalar(
        select(ReplayVerificationRow.report)
        .join(StageOutputRow)
        .where(
            StageOutputRow.run_id == run.id,
            StageOutputRow.id == hint.stage_output_id,
            ReplayVerificationRow.result_sha256 == result_sha256,
        )
    )
    if previous is not None:
        return ReplayVerification.model_validate(previous)
    with _stage_manifest(
        session,
        run,
        blobs,
        declaration.outputs,
        version=hint.stage_version,
        lane_id=hint.lane_id,
        timeout_seconds=declaration.timeout_seconds,
        preserve_output_layout=bool(hint.output_directories),
    ) as (manifest, origin, adopted_count, body):
        if len(origin.outputs) != len(declaration.outputs):
            raise ValueError("该实验版本没有为每项所选输出登记产物摘要，无法回验")
        try:
            receipt = verify_local_result(manifest, result)
        except ValidationError as exc:
            raise InvalidReplayResult("结果包中的回执字段无效") from exc
        except ValueError as exc:
            raise InvalidReplayResult(str(exc)) from exc
    matched = [
        MatchedReplayFile(**entry.model_dump(), artifact_id=origin.outputs[entry.name].artifact_id)
        for entry in receipt.outputs
    ]
    report = ReplayVerification(
        run_id=run.id,
        stage_output_id=origin.stage_output_id,
        stage_version=origin.stage_version,
        lane_id=origin.lane_id,
        code_artifact_id=origin.code_artifact_id,
        task_sha256=receipt.task_sha256,
        result_sha256=result_sha256,
        verified_at=utcnow(),
        coverage="all_adopted_outputs"
        if len(matched) == adopted_count
        else "selected_adopted_outputs",
        adopted_output_count=adopted_count,
        matched_outputs=matched,
        language=receipt.task.language,
        device_reported_runtime=receipt.runtime_version,
        device_reported_system=receipt.system,
        device_reported_environment=receipt.environment,
        environment_comparison=_compare_adopted_environment(body, receipt),
    )
    table = ReplayVerificationRow.__table__
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    # The project can be purged while files are being compared. Only insert while
    # the parent still exists, including on SQLite installations without FK checks.
    source = (
        select(
            StageOutputRow.id,
            literal(result_sha256),
            literal(origin.lane_id),
            literal(report.verified_at, type_=table.c.verified_at.type),
            literal(report.model_dump(mode="json"), type_=table.c.report.type),
        )
        .where(StageOutputRow.id == origin.stage_output_id, StageOutputRow.run_id == run.id)
        .with_for_update(read=True, key_share=True)
    )
    session.execute(
        insert(table)
        .from_select(
            ["stage_output_id", "result_sha256", "lane_id", "verified_at", "report"], source
        )
        .on_conflict_do_nothing(index_elements=[table.c.stage_output_id, table.c.result_sha256])
    )
    stored = session.get(ReplayVerificationRow, (origin.stage_output_id, result_sha256))
    if stored is None:
        raise ExperimentVersionNotFoundError("核对期间该实验版本已被删除")
    return ReplayVerification.model_validate(stored.report)
