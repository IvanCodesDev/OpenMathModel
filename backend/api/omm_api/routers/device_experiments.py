"""Run-scoped paired-device experiments with pinned inputs and idempotent artifacts."""

import asyncio
import hashlib
import time
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..db import get_session
from ..deps import AuthContext, get_auth_context
from ..device_chunks import (
    Checkpoint,
    NamedFile,
    Position,
    RowChunk,
    RowFile,
    UploadPosition,
    assemble,
    receive,
)
from ..device_events import EventBatch, ReceivedEvent, append_events
from ..device_experiment import (
    REPORT,
    DeviceTaskManifest,
    ExperimentReport,
    ExperimentRequest,
    ExperimentSpec,
    OutputName,
    output_names,
)
from ..device_experiment_store import (
    enqueue_spec,
    paired_device,
    pin_spec,
    pinned_input,
    verified_experiment,
    verified_report,
)
from ..device_leases import (
    LEASE_SECONDS,
    Lease,
    claim_next,
    current_lease,
    digest,
    finish_attempt,
    reconcile_leases,
)
from ..device_package import build_package
from ..device_profiles import (
    ExecutionReceipt,
    ExecutorProfile,
    FirstRunCapabilities,
    IsolatedCudaCheck,
    record_first_run_probe,
)
from ..device_reproduction import MAX_VIEWS, metrics_csv
from ..device_routing import reassign_baseline
from ..device_types import (
    CudaCapability,
    FirstRunAssignment,
    IsolationProfile,
    ProfileRuntime,
    ReplayAssignment,
    ReplayProgram,
    ScriptLanguage,
)
from ..device_workflow_status import DeviceBaselineStatus, VerificationCheck, baseline_status
from ..errors import ApiError, ConflictError, NotFoundError
from ..events import lock_run
from ..ids import new_id
from ..orm import ArtifactRow, DeviceProbeRow, TaskRunRow
from ..orm import DeviceExperimentAttemptRow as Attempt
from ..orm import DeviceExperimentRow as Job
from ..orm import ExecutorDeviceRow as Device
from ..serialize import utcnow
from .device_probes import bearer, device_auth
from .task_runs import get_owned_run

router = APIRouter(prefix="/v1", tags=["device-execution"])
DIGEST_HEADER = {"X-Content-Sha256": {"schema": {"type": "string", "pattern": "^[0-9a-f]{64}$"}}}


class ExperimentView(BaseModel):
    id: str
    device_id: str
    status: str
    attempts: int
    spec: ExperimentSpec
    artifact_id: str | None
    output_sha256: str | None
    error: str | None
    execution_receipt: ExecutionReceipt | None = None


class OutputUpload(BaseModel):
    name: Literal["metrics.csv"]
    text: str = Field(max_length=4096)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


class Upload(Lease):
    report_json: str = Field(max_length=16384)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    files: list[OutputUpload] = Field(default_factory=list, max_length=1)
    rows: RowFile | None = None


class ManifestReceipt(Lease):
    outputs: list[NamedFile] = Field(min_length=2, max_length=2 + MAX_VIEWS)


class Failure(Lease):
    message: str = Field(min_length=1, max_length=500)


@router.post("/task-runs/{run_id}/device-experiments/{device_id}", response_model=ExperimentView)
def enqueue(
    run_id: str,
    device_id: str,
    body: ExperimentRequest,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_session),
):
    run = get_owned_run(db, ctx, run_id)
    lock_run(db, run.id)
    db.refresh(run)
    device = paired_device(db, run, device_id)
    spec = pin_spec(db, run, body)
    job, _ = enqueue_spec(db, run, device.id, spec)
    return job


@router.get("/task-runs/{run_id}/device-experiments", response_model=list[ExperimentView])
def experiments(
    run_id: str, ctx: AuthContext = Depends(get_auth_context), db: Session = Depends(get_session)
):
    get_owned_run(db, ctx, run_id)
    devices = db.scalars(
        select(Job.device_id).where(Job.run_id == run_id, Job.status == "leased").distinct()
    )
    for device_id in list(devices):
        reconcile_leases(db, device_id, int(time.time()), Job)
    return db.scalars(
        select(Job).where(Job.run_id == run_id).order_by(Job.created_at, Job.id)
    ).all()


class ClaimedExperiment(Lease):
    id: str
    spec: ExperimentSpec


class Claimed(BaseModel):
    job: ClaimedExperiment | None


@router.post("/device-experiments/claim", response_model=Claimed)
def claim(
    profile: ExecutorProfile | None = None,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    record_first_run_probe(device, None, int(time.time()))
    return {"job": claim_next(db, device, (Job,), profile)}


class FirstRunProbeFlag(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


class PollRequest(BaseModel):
    profile: ExecutorProfile
    # Top-level extensions are ignored by servers predating CUDA observation.
    native_cuda: CudaCapability | None = None
    replay_programs: list[ReplayProgram] = Field(default_factory=list, max_length=64)
    first_run_probe: FirstRunProbeFlag | None = None
    isolated_cuda_preflight: IsolatedCudaCheck | None = None
    isolated_cuda_first_runs: bool = False
    first_run_isolation: IsolationProfile | None = None
    harness_first_runs: bool = False
    isolated_runtimes: dict[ScriptLanguage, ProfileRuntime] = Field(default_factory=dict)
    multi_output: bool = False
    chunked_rows: bool = False
    chunked_outputs: bool = False
    execution_events: bool = False
    wait_seconds: int = Field(default=20, ge=0, le=25)

    @model_validator(mode="after")
    def consistent_cuda(self):
        if self.isolated_cuda_first_runs and not (
            self.profile.os.lower() == "linux" and self.first_run_probe and self.first_run_probe.enabled
            and self.harness_first_runs and self.isolated_cuda_preflight
        ):
            raise ValueError("GPU 首跑需由 Linux 设备显式开启并上报容器自检")
        if self.isolated_cuda_preflight is not None and self.first_run_probe is None:
            raise ValueError("隔离 GPU 自检须同时上报首次执行开关")
        if self.native_cuda and self.profile.cuda and self.native_cuda != self.profile.cuda:
            raise ValueError("设备报告的两个 CUDA 环境不一致")
        if self.first_run_probe and not self.first_run_probe.enabled and (
            self.first_run_isolation or self.isolated_runtimes or self.harness_first_runs
        ):
            raise ValueError("已关闭首次执行的设备不能同时声明隔离执行能力")
        return self

    def first_capabilities(self) -> FirstRunCapabilities | None:
        if self.first_run_probe is None and self.first_run_isolation is None:
            return None
        return FirstRunCapabilities(
            enabled=self.first_run_probe.enabled if self.first_run_probe else True,
            isolation=self.first_run_isolation,
            isolated_runtimes=self.isolated_runtimes,
            harness_first_runs=self.harness_first_runs,
            isolated_cuda_preflight=self.isolated_cuda_preflight,
            isolated_cuda_first_runs=self.isolated_cuda_first_runs,
        )


class ProbeAssignment(Lease):
    kind: Literal["probe"]
    id: str


class ExperimentAssignment(ClaimedExperiment):
    execution_events: bool = False
    kind: Literal["experiment"]
    task: DeviceTaskManifest | None = None


class Assigned(BaseModel):
    job: ProbeAssignment | ExperimentAssignment | ReplayAssignment | FirstRunAssignment | None


@router.post("/executor-devices/self/claim", response_model=Assigned)
async def poll(
    body: PollRequest,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
):
    profile = (
        body.profile.model_copy(update={"cuda": body.native_cuda})
        if body.native_cuda else body.profile
    )
    capabilities = body.first_capabilities()
    report = capabilities.model_dump() if capabilities else None

    def attempt(record_probe):
        with request.app.state.db.session_factory.begin() as db:
            device = device_auth(credentials, db)
            if record_probe:
                record_first_run_probe(device, capabilities, int(time.time()))
            languages = (
                capabilities.available_languages()
                if capabilities and device.first_run_probe == report else ()
            )
            return claim_next(
                db,
                device,
                (DeviceProbeRow, Job),
                profile,
                multi_output=body.multi_output,
                chunked_rows=body.chunked_rows,
                chunked_outputs=body.chunked_outputs,
                execution_events=body.execution_events,
                replay_programs=tuple(body.replay_programs),
                native_cuda_evidence=body.native_cuda is not None,
                first_languages=languages,
                first_cuda_target=(
                    capabilities.cuda_target(int(time.time()))
                    if capabilities and device.first_run_probe == report else None
                ),
                harness_first_runs=body.harness_first_runs,
                return_first_runtime=body.first_run_probe is not None,
            )

    deadline = time.monotonic() + body.wait_seconds
    record_probe = True
    while True:
        job = await run_in_threadpool(attempt, record_probe)
        record_probe = False
        remaining = deadline - time.monotonic()
        if job is not None or remaining <= 0 or await request.is_disconnected():
            return {"job": job}
        # Each poll releases the database connection and device lock while waiting.
        await asyncio.sleep(min(1.0, remaining))


@router.post(
    "/device-experiments/{job_id}/input",
    response_class=Response,
    responses={
        200: {
            "description": "入队时固定的原始 CSV",
            "content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}},
            "headers": DIGEST_HEADER,
        }
    },
)
def fetch_input(
    job_id: str,
    body: Lease,
    request: Request,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    job = db.scalar(select(Job).where(*current_lease(device, job_id, body.lease, Job)))
    if not job:
        raise ConflictError("领取凭据已失效")
    content = pinned_input(request.app.state.blobs, db, job)
    return Response(
        content, media_type="text/csv", headers={"X-Content-Sha256": job.spec["input_sha256"]}
    )


@router.post("/device-experiments/{job_id}/rows/position", response_model=Checkpoint)
def row_position(
    job_id: str,
    body: UploadPosition,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    return receive(db, device, job_id, body)


@router.post("/device-experiments/{job_id}/rows/chunks", response_model=Position)
def row_chunk(
    job_id: str,
    body: RowChunk,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    return receive(db, device, job_id, body)


@router.post("/device-experiments/{job_id}/outputs/{name}/position", response_model=Checkpoint)
def output_position(
    job_id: str,
    name: OutputName,
    body: UploadPosition,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    return receive(db, device, job_id, body, name)


@router.post("/device-experiments/{job_id}/outputs/{name}/chunks", response_model=Position)
def output_chunk(
    job_id: str,
    name: OutputName,
    body: RowChunk,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    return receive(db, device, job_id, body, name)


@router.post("/device-experiments/{job_id}/events", status_code=204)
def report_events(
    job_id: str,
    body: EventBatch,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    append_events(db, device, job_id, body)


def run_job(run_id: str, job_id: str, db: Session) -> Job:
    job = db.scalar(select(Job).where(Job.id == job_id, Job.run_id == run_id))
    if job is None:
        raise NotFoundError("实验不存在")
    return job


@router.get("/task-runs/{run_id}/device-baseline", response_model=DeviceBaselineStatus | None)
def read_baseline(
    run_id: str, ctx: AuthContext = Depends(get_auth_context), db: Session = Depends(get_session)
):
    return baseline_status(db, get_owned_run(db, ctx, run_id))


class Reassignment(BaseModel):
    device_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=1)


@router.post("/task-runs/{run_id}/device-baseline/reassign", response_model=DeviceBaselineStatus)
def change_baseline_device(
    run_id: str,
    body: Reassignment,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_session),
):
    return reassign_baseline(
        db,
        get_owned_run(db, ctx, run_id),
        body.device_id,
        body.expected_version,
        request.app.state.blobs,
    )


class OutputFile(BaseModel):
    name: OutputName
    artifact_id: str
    sha256: str
    size_bytes: int


class AttemptView(BaseModel):
    id: int
    delivery: int
    claimed_at: int
    ended_at: int | None
    status: Literal["leased", "completed", "expired", "failed", "cancelled"]
    execution_receipt: ExecutionReceipt | None
    artifact_id: str | None
    output_sha256: str | None
    error: str | None
    last_verification: VerificationCheck | None
    output_files: list[OutputFile] | None = None
    execution_events: list[ReceivedEvent] | None = None


@router.get(
    "/task-runs/{run_id}/device-experiments/{job_id}/attempts", response_model=list[AttemptView]
)
def attempts(
    run_id: str,
    job_id: str,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_session),
):
    run = get_owned_run(db, ctx, run_id)
    job = run_job(run.id, job_id, db)
    reconcile_leases(db, job.device_id, int(time.time()), Job)
    return db.scalars(select(Attempt).where(Attempt.job_id == job.id).order_by(Attempt.id)).all()


@router.get(
    "/task-runs/{run_id}/device-experiments/{job_id}/reproduction-package",
    response_class=Response,
    responses={
        200: {
            "description": "已复核的设备实验复现包",
            "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
            "headers": DIGEST_HEADER,
        }
    },
)
def download_reproduction_package(
    run_id: str,
    job_id: str,
    request: Request,
    attempt_id: int | None = None,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_session),
):
    run = get_owned_run(db, ctx, run_id)
    job = run_job(run.id, job_id, db)
    attempt = None
    if attempt_id is not None:
        attempt = db.scalar(
            select(Attempt).where(Attempt.job_id == job.id, Attempt.id == attempt_id)
        )
        if attempt is None:
            raise NotFoundError("领取记录不存在")
    evidence = verified_experiment(request.app.state.blobs, db, job, attempt)
    content = build_package(run, job, evidence)
    return Response(
        content,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{job.id}-reproduction.zip"',
            "Cache-Control": "private, no-store",
            "X-Content-Sha256": hashlib.sha256(content).hexdigest(),
        },
    )


@router.post(
    "/task-runs/{run_id}/device-experiments/{job_id}/verify", response_model=ExperimentReport
)
def reproduce(
    run_id: str,
    job_id: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_session),
):
    run = get_owned_run(db, ctx, run_id)
    job = run_job(run.id, job_id, db)
    try:
        return verified_report(request.app.state.blobs, db, job)
    except ConflictError:
        # Persist the independent check even if the verification endpoint returns 409.
        db.commit()
        raise


@router.post("/device-experiments/{job_id}/heartbeat", status_code=204)
def heartbeat(
    job_id: str,
    body: Lease,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    if not db.execute(
        update(Job)
        .where(*current_lease(device, job_id, body.lease, Job))
        .values(lease_until=int(time.time()) + LEASE_SECONDS)
    ).rowcount:
        raise ConflictError("领取凭据已失效")


@router.post("/device-experiments/{job_id}/failure", status_code=204)
def fail(
    job_id: str,
    body: Failure,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    if not db.execute(
        update(Job)
        .where(*current_lease(device, job_id, body.lease, Job))
        .values(status="failed", error=body.message)
    ).rowcount:
        prior = db.scalar(
            select(Job).where(
                Job.id == job_id,
                Job.device_id == device.id,
                Job.lease_hash == digest(body.lease),
                Job.status == "failed",
                Job.error == body.message,
            )
        )
        if prior is None:
            raise ConflictError("领取凭据已失效")
        return
    finish_attempt(db, job_id, "failed", int(time.time()), error=body.message)


@router.post("/device-experiments/{job_id}/result", status_code=204)
def finish(
    job_id: str,
    body: Upload | ManifestReceipt,
    request: Request,
    device: Device = Depends(device_auth),
    db: Session = Depends(get_session),
):
    files = {}
    staged = {}
    if isinstance(body, ManifestReceipt):
        staged = {ref.name: ref for ref in body.outputs}
        if len(staged) != len(body.outputs):
            raise ConflictError("产物清单含有重复文件")
    else:
        try:
            files["report.json"] = (body.report_json.encode(), body.sha256)
            for attachment in body.files:
                files[attachment.name] = (attachment.text.encode(), attachment.sha256)
        except UnicodeEncodeError:
            raise ApiError(422, "INVALID_REPORT", "文本须为有效 UTF-8") from None
        if body.rows:
            staged["rows.csv"] = body.rows
    descriptors = {name: (ref.sha256, ref.size_bytes) for name, ref in staged.items()}
    for name, (data, sha) in files.items():
        if hashlib.sha256(data).hexdigest() != sha:
            raise ConflictError("结果文件完整性核验失败")
        descriptors[name] = (sha, len(data))
    if "report.json" not in descriptors:
        raise ConflictError("产物清单缺少报告")
    report_sha = descriptors["report.json"][0]
    artifact_id = new_id("art")
    # Serialize publication with incoming chunks, expiry, and identical result retries.
    updated = db.execute(
        update(Job)
        .where(*current_lease(device, job_id, body.lease, Job))
        .values(status="completed", artifact_id=artifact_id, output_sha256=report_sha)
    )
    job = db.scalar(select(Job).where(Job.id == job_id, Job.device_id == device.id))
    if not job or job.lease_hash != digest(body.lease):
        raise ConflictError("领取凭据已失效")
    attempt = db.scalar(
        select(Attempt).where(Attempt.job_id == job_id).order_by(Attempt.id.desc()).limit(1)
    )
    multi = attempt is not None and attempt.output_files is not None
    names = output_names(job.spec, multi=multi, rows=bool(attempt and attempt.chunked_rows))
    if set(names) != descriptors.keys() or bool(attempt and attempt.chunked_outputs) != isinstance(
        body, ManifestReceipt
    ):
        raise ConflictError("回传文件与本次领取清单不一致")
    if not updated.rowcount:
        if (
            job.status == "completed"
            and job.output_sha256 == report_sha
            and (
                not multi
                or descriptors
                == {ref["name"]: (ref["sha256"], ref["size_bytes"]) for ref in attempt.output_files}
            )
        ):
            return
        raise ConflictError("领取凭据已失效或回执不一致")

    for name, ref in staged.items():
        files[name] = (assemble(db, job_id, ref, name), ref.sha256)
    try:
        report = REPORT.validate_json(files["report.json"][0])
    except ValueError:
        raise ApiError(422, "INVALID_REPORT", "结果结构或指标无效") from None
    if job.spec != report.spec.model_dump():
        raise ConflictError("实验输入或参数不匹配")
    if multi and files["metrics.csv"][0] != metrics_csv(report.model_dump()).encode():
        raise ConflictError("指标表与报告不一致")

    run = db.get(TaskRunRow, job.run_id)
    suffix = {
        "csv-completeness-v1": "completeness",
        "linear-regression-v1": "regression",
        "csv-views-v1": "views",
    }[report.spec.method]
    registered = []
    for logical_name in names:
        data, expected = files[logical_name]
        if logical_name == "report.json":
            name, ident, kind, media_type = (
                f"{job.id}-{suffix}.json",
                artifact_id,
                "report",
                "application/json",
            )
        else:
            name, ident, kind, media_type = (
                f"{job.id}-{logical_name}",
                new_id("art"),
                "data",
                "text/csv",
            )
        sha, size = request.app.state.blobs.put(data)
        if sha != expected or size != len(data):
            raise ApiError(500, "ARTIFACT_STORE_MISMATCH", "结果存储回执与上传内容不符")
        db.add(
            ArtifactRow(
                id=ident,
                project_id=run.project_id,
                run_id=job.run_id,
                kind=kind,
                name=name,
                uri=f"local://{sha}/{name}",
                sha256=sha,
                size_bytes=size,
                media_type=media_type,
                inputs=[report.spec.input_id],
                status="READY",
                created_at=utcnow(),
            )
        )
        registered.append(
            {"name": logical_name, "artifact_id": ident, "sha256": sha, "size_bytes": size}
        )
    finish_attempt(
        db,
        job_id,
        "completed",
        int(time.time()),
        artifact_id=artifact_id,
        output_sha256=report_sha,
        output_files=registered if multi else None,
    )
