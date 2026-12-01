"""Pinned device experiments shared by explicit API requests and modeling runs."""

import csv
import hashlib
import json
import time
from dataclasses import dataclass, field

from pydantic import Field, TypeAdapter, ValidationError
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from .blobstore import ArtifactBlobStore, local_content_digest
from .device_experiment import (
    SPEC,
    CompletenessRequest,
    ExperimentReport,
    ExperimentRequest,
    ExperimentSpec,
    ViewsRequest,
    verify_experiment_report,
)
from .device_leases import reconcile_leases
from .device_profiles import ExecutionReceipt, reject_unsupported_jobs, supports
from .device_regression import MAX_INPUT_BYTES, RegressionRequest
from .device_reproduction import OUTPUT_NAMES, metrics_csv, row_details, view_outputs
from .errors import ApiError, ConflictError, NotFoundError
from .events import append_event
from .ids import new_id
from .orm import AgentEventRow, ArtifactRow, DomainEventRow, ExecutorDeviceRow, ProjectRow, TaskRunRow
from .orm import DeviceExperimentAttemptRow as Attempt
from .orm import DeviceExperimentRow as Job
from .serialize import artifact_file_name


class DeviceBaselineRequest(RegressionRequest):
    device_id: str | None = Field(default=None, min_length=1, max_length=64)


class DeviceCompletenessRequest(CompletenessRequest):
    device_id: str | None = Field(default=None, min_length=1, max_length=64)


class DeviceViewsRequest(ViewsRequest):
    device_id: str | None = Field(default=None, min_length=1, max_length=64)


BASELINE_REQUEST = TypeAdapter(
    DeviceBaselineRequest | DeviceCompletenessRequest | DeviceViewsRequest
)


def paired_device(db, run, device_id):
    owner = db.get(ProjectRow, run.project_id).owner
    device = db.scalar(
        select(ExecutorDeviceRow)
        .where(ExecutorDeviceRow.id == device_id, ExecutorDeviceRow.owner == owner)
        .with_for_update()
    )
    if device is None:
        raise NotFoundError("设备不存在")
    if not device.token_hash or run.status == "CANCELLED":
        raise ConflictError("请使用有效任务和已配对的设备")
    return device


def pin_spec(db, run, body: ExperimentRequest) -> ExperimentSpec:
    source = db.get(ArtifactRow, body.input_id)
    if not source or source.project_id != run.project_id or source.run_id not in (None, run.id):
        raise NotFoundError("当前任务没有该输入文件")
    sha = local_content_digest(source.uri, source.sha256)
    if (
        source.status != "READY"
        or not sha
        or not artifact_file_name(source).lower().endswith(".csv")
        or not 0 < (source.size_bytes or 0) <= MAX_INPUT_BYTES
    ):
        raise ConflictError("实验需要不超过 4 MiB 的已登记 CSV 文件")
    return SPEC.validate_python(
        {
            **body.model_dump(exclude={"device_id"}),
            "input_sha256": sha,
            "input_size": source.size_bytes,
        }
    )


def pin_baseline(db, run, raw):
    try:
        body = BASELINE_REQUEST.validate_python(raw)
    except ValidationError as exc:
        raise ApiError(
            422, "INVALID_DEVICE_BASELINE", "请核对 CSV 产物和所选设备作业的参数"
        ) from exc
    if body.device_id is None:
        owner = db.get(ProjectRow, run.project_id).owner
        devices = db.scalars(
            select(ExecutorDeviceRow)
            .where(
                ExecutorDeviceRow.owner == owner,
                ExecutorDeviceRow.token_hash.is_not(None),
                ExecutorDeviceRow.last_seen_at.is_not(None),
            )
            .order_by(ExecutorDeviceRow.last_seen_at.desc(), ExecutorDeviceRow.id)
        )
        device_id = next(
            (d.id for d in devices if d.profile and supports(d.profile, body.method)), None
        )
        if device_id is None:
            raise ConflictError("当前账号没有已上报且支持该实验方法的设备，请在配对设备启动执行器")
    else:
        device_id = body.device_id
    device = paired_device(db, run, device_id)
    if device.profile and not supports(device.profile, body.method):
        raise ConflictError("所选设备当前环境不支持该实验方法")
    spec = pin_spec(db, run, body)
    return {
        "device_id": device.id,
        "spec": spec.model_dump(),
        "selection": "specified" if body.device_id else "compatible",
    }


def baseline_plan(db: Session, run: TaskRunRow) -> dict | None:
    if "device_baseline" not in (run.params or {}):
        return None
    created = db.scalar(
        select(DomainEventRow.payload).where(
            DomainEventRow.run_id == run.id,
            DomainEventRow.seq == 1,
        )
    )
    plan = (created or {}).get("inputs", {}).get("device_baseline")
    if plan is None:
        return None
    last = db.scalar(
        select(DomainEventRow.payload)
        .where(
            DomainEventRow.run_id == run.id,
            DomainEventRow.event_type == "DEVICE_BASELINE_REASSIGNED",
        )
        .order_by(DomainEventRow.seq.desc())
        .limit(1)
    )
    if last is None:
        return plan
    return {
        **plan,
        "selection": "reassigned",
        "device_id": last["device_id"],
        "assignment_version": last["assignment_version"],
    }


def spec_digest(spec: ExperimentSpec) -> str:
    return hashlib.sha256(spec.model_dump_json().encode()).hexdigest()


def find_job(db, run, device_id, spec):
    return db.scalar(
        select(Job).where(
            Job.run_id == run.id, Job.device_id == device_id, Job.spec_hash == spec_digest(spec)
        )
    )


def enqueue_spec(db, run, device_id, spec):
    reconcile_leases(db, device_id, int(time.time()), Job)
    job = find_job(db, run, device_id, spec)
    created = job is None
    device = db.get(ExecutorDeviceRow, device_id)
    if device.profile and not supports(device.profile, spec.method):
        if job is None:
            raise ConflictError("所选设备当前环境不支持该实验方法")
        if job.status == "queued":
            reject_unsupported_jobs(db, device)
            db.refresh(job)
    if created:
        job = Job(
            id=new_id("exp"),
            run_id=run.id,
            device_id=device_id,
            spec_hash=spec_digest(spec),
            spec=spec.model_dump(),
            created_at=int(time.time()),
            status="queued",
            attempts=0,
            lease_until=0,
        )
        db.add(job)
        db.flush()
    return job, created


def pinned_input(blobs: ArtifactBlobStore, db: Session, job: Job) -> bytes:
    spec = SPEC.validate_python(job.spec)
    source = db.get(ArtifactRow, spec.input_id)
    run = db.get(TaskRunRow, job.run_id)
    if (
        not source
        or source.project_id != run.project_id
        or source.run_id not in (None, run.id)
        or source.status != "READY"
        or local_content_digest(source.uri, source.sha256) != spec.input_sha256
    ):
        raise ConflictError("已登记的输入发生变化")
    stream = blobs.open(spec.input_sha256)
    if stream is None:
        raise ConflictError("找不到已登记的输入")
    with stream:
        content = stream.read(spec.input_size + 1)
    if len(content) != spec.input_size or hashlib.sha256(content).hexdigest() != spec.input_sha256:
        raise ConflictError("输入文件完整性核验失败")
    return content


@dataclass(frozen=True)
class VerifiedExperiment:
    source: bytes
    specimen: bytes
    report: ExperimentReport
    attempt: Attempt | None
    metrics: bytes | None = None
    rows: bytes | None = None
    views: dict[str, bytes] = field(default_factory=dict)


def verified_experiment(
    blobs: ArtifactBlobStore, db: Session, job: Job, attempt: Attempt | None = None
) -> VerifiedExperiment:
    if attempt is not None and attempt.job_id != job.id:
        raise NotFoundError("领取记录不存在")
    if attempt is None and job.status == "completed":
        attempt = db.scalar(
            select(Attempt).where(Attempt.job_id == job.id).order_by(Attempt.id.desc()).limit(1)
        )
        if attempt is not None and (
            attempt.status != "completed"
            or attempt.artifact_id != job.artifact_id
            or attempt.output_sha256 != job.output_sha256
            or attempt.execution_receipt != job.execution_receipt
        ):
            raise ConflictError("当前报告登记与最后一次领取记录不一致")
    record = attempt or job
    receipt = record.execution_receipt
    if receipt is not None:
        try:
            parsed = ExecutionReceipt.model_validate(receipt)
        except ValueError as exc:
            raise ConflictError("设备领取记录无法核验") from exc
        if (
            parsed.device_id != job.device_id
            or parsed.profile.digest() != parsed.profile_sha256
            or (attempt is not None and parsed.claimed_at != attempt.claimed_at)
        ):
            raise ConflictError("设备领取记录与环境摘要不一致")
    if record.status != "completed" or not record.artifact_id or not record.output_sha256:
        raise ConflictError("实验尚无可复核的报告")
    artifact = db.get(ArtifactRow, record.artifact_id)
    if (
        not artifact
        or artifact.run_id != job.run_id
        or artifact.project_id != db.get(TaskRunRow, job.run_id).project_id
        or artifact.status != "READY"
        or local_content_digest(artifact.uri, artifact.sha256) != record.output_sha256
    ):
        raise ConflictError("报告登记信息不一致")
    stream = blobs.open(record.output_sha256)
    if stream is None:
        raise ConflictError("缺少报告文件")
    with stream:
        specimen = stream.read(65537)
    if len(specimen) > 65536 or len(specimen) != artifact.size_bytes:
        raise ConflictError("报告文件大小不一致")
    source = pinned_input(blobs, db, job)
    try:
        report = verify_experiment_report(specimen, source, record.output_sha256)
    except (ValueError, ArithmeticError, csv.Error) as exc:
        raise ConflictError("未通过原始数据复算核验") from exc
    if report.spec.model_dump() != job.spec or spec_digest(report.spec) != job.spec_hash:
        raise ConflictError("报告参数与实验登记不一致")
    verified = {}
    if job.spec.get("method") == "csv-views-v1" and (
        attempt is None or not attempt.chunked_outputs or not attempt.output_files
    ):
        raise ConflictError("自定义结果表缺少已登记的产物清单")
    if attempt and attempt.chunked_rows and attempt.output_files is None:
        raise ConflictError("领取记录中的产物清单不完整")
    if attempt is not None and attempt.output_files is not None:
        refs = attempt.output_files
        primary = {
            "name": OUTPUT_NAMES[0],
            "artifact_id": artifact.id,
            "sha256": record.output_sha256,
            "size_bytes": len(specimen),
        }
        expected_files = {"metrics.csv": metrics_csv(json.loads(specimen)).encode()}
        try:
            if job.spec.get("method") == "csv-views-v1":
                expected_files.update(view_outputs(job.spec, source))
            if attempt.chunked_rows:
                expected_files["rows.csv"] = row_details(job.spec, source)
        except (ValueError, csv.Error) as exc:
            raise ConflictError("无法按声明从原始 CSV 复算结果表") from exc
        if not isinstance(refs, list) or len(refs) != 1 + len(expected_files) or refs[0] != primary:
            raise ConflictError("领取记录中的产物清单不完整")
        for (name, expected), ref in zip(expected_files.items(), refs[1:], strict=True):
            if not isinstance(ref, dict) or not ref.get("artifact_id"):
                raise ConflictError("领取记录中的产物信息不完整")
            table = db.get(ArtifactRow, ref["artifact_id"])
            sha = hashlib.sha256(expected).hexdigest()
            if (
                table is None
                or table.run_id != job.run_id
                or table.project_id != artifact.project_id
                or table.status != "READY"
                or table.media_type != "text/csv"
                or table.name != f"{job.id}-{name}"
                or table.inputs != [report.spec.input_id]
                or local_content_digest(table.uri, table.sha256) != sha
                or table.size_bytes != len(expected)
                or ref
                != {
                    "name": name,
                    "artifact_id": table.id,
                    "sha256": sha,
                    "size_bytes": len(expected),
                }
            ):
                raise ConflictError("结果表登记与已核验报告不一致")
            stream = blobs.open(sha)
            if stream is None:
                raise ConflictError("缺少设备结果表")
            with stream:
                data = stream.read(len(expected) + 1)
            if data != expected:
                raise ConflictError("设备结果表内容与报告不一致")
            verified[name] = data
    return VerifiedExperiment(
        source=source,
        specimen=specimen,
        report=report,
        attempt=attempt,
        metrics=verified.pop("metrics.csv", None),
        rows=verified.pop("rows.csv", None),
        views=verified,
    )


def checked_experiment(blobs: ArtifactBlobStore, db: Session, job: Job) -> VerifiedExperiment:
    check = {"checked_at": int(time.time()), "status": "passed"}
    attempt = update(Attempt).where(
        Attempt.job_id == job.id,
        Attempt.status == "completed",
        Attempt.artifact_id == job.artifact_id,
        Attempt.output_sha256 == job.output_sha256,
    )
    try:
        evidence = verified_experiment(blobs, db, job)
    except ConflictError as exc:
        db.execute(
            attempt.values(last_verification={**check, "status": "failed", "detail": exc.message})
        )
        raise
    db.execute(attempt.values(last_verification=check))
    return evidence


def verified_report(blobs: ArtifactBlobStore, db: Session, job: Job) -> ExperimentReport:
    return checked_experiment(blobs, db, job).report


def _legacy_withdrawals(run_id: str):
    return select(AgentEventRow.payload["artifact_id"].as_string()).where(
        AgentEventRow.run_id == run_id,
        AgentEventRow.type == "run.log",
        AgentEventRow.payload["kind"].as_string() == "legacy_device_report_withdrawn",
    )


def keep_verified_result(blobs, db: Session, job: Job) -> bool:
    """Record why an existing delivery is being kept or replaced, including pre-0026 reports."""
    try:
        checked_experiment(blobs, db, job)
        return True
    except ConflictError as exc:
        # Legacy report-only jobs have no attempt row to identify a superseded report.
        if job.artifact_id and not db.scalar(
            select(Attempt.id).where(Attempt.job_id == job.id, Attempt.artifact_id == job.artifact_id)
        ):
            archived = _legacy_withdrawals(job.run_id).where(
                AgentEventRow.payload["artifact_id"].as_string() == job.artifact_id
            )
            if db.scalar(archived.limit(1)) is None:
                append_event(db, job.run_id, "run.log", {
                    "kind": "legacy_device_report_withdrawn", "job_id": job.id,
                    "artifact_id": job.artifact_id, "message": f"已撤下旧设备报告：{exc.message}",
                })
        return False


def withdrawn_output_ids(db: Session, run_id: str) -> set[str]:
    """Archived device receipts remain addressable without appearing in the current delivery."""
    if db.scalar(select(Job.id).where(Job.run_id == run_id).limit(1)) is None:
        return set()
    receipts = db.execute(
        select(Attempt.artifact_id, Attempt.output_files)
        .join(Job, Attempt.job_id == Job.id)
        .where(
            Job.run_id == run_id,
            Attempt.status == "completed",
            or_(
                Job.status != "completed",
                Attempt.artifact_id.is_distinct_from(Job.artifact_id),
                Attempt.last_verification["status"].as_string() == "failed",
            ),
        )
    )
    withdrawn = set(db.scalars(_legacy_withdrawals(run_id)))
    for report_id, files in receipts:
        withdrawn.add(report_id)
        withdrawn.update(
            ref["artifact_id"] for ref in files or ()
            if isinstance(ref, dict) and isinstance(ref.get("artifact_id"), str)
        )
    return withdrawn


def retry_baseline(db, run, plan, blobs):
    """Reopen only the pinned job, preserving previous artifact rows for audit."""
    device = paired_device(db, run, plan["device_id"])
    job = find_job(db, run, device.id, SPEC.validate_python(plan["spec"]))
    if job is None or job.status in ("queued", "leased"):
        return
    if job.status == "completed" and keep_verified_result(blobs, db, job):
        return
    if device.profile and not supports(device.profile, job.spec["method"]):
        raise ConflictError("请在设备恢复该实验方法后重试")
    pinned_input(blobs, db, job)
    job.status, job.attempts, job.lease_until = "queued", 0, 0
    job.error = job.lease_hash = job.artifact_id = job.output_sha256 = None
    job.execution_receipt = None
