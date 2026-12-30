"""读取运行的阶段产出和版本，导出实验复算包，登记按采用产物核对的结果。"""

from __future__ import annotations

import hashlib
import tempfile
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from omm_agent_tools.workspace import WorkspaceViolation
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..api_models import StageOutputs, StageOutputVersion
from ..db import get_session
from ..deps import AuthContext, get_auth_context
from ..device_script import ARCHIVE_BYTES, ScriptTask
from ..errors import ApiError, ConflictError, NotFoundError
from ..evidence_recovery import output_hash
from ..experiment_replay import (
    ExperimentSourceMismatchError,
    ExperimentVersionNotFoundError,
    InvalidReplayResult,
    ReplayVerification,
    export_device_task,
    verify_stage_result,
)
from ..orm import DeviceReplayJobRow, ReplayVerificationRow, StageOutputRow
from ..stage_comparison import Comparison, VersionHistory, compare, history
from ..stage_outputs import StageState, build_stage_outputs, problem_frame
from ..stage_versions import MAX_STAGE_VERSION, verified_stage_content
from .task_runs import get_owned_run

router = APIRouter(prefix="/v1/task-runs", tags=["stage-outputs"])
VERIFICATIONS = "/{run_id}/stage-outputs/EXPERIMENTING/replay-verifications"
_SOURCE_MISMATCH = "最终脚本无法与该实验版本登记的源码摘要匹配，已停止复算。"


@router.get(
    "/{run_id}/stage-outputs/EXPERIMENTING/replay-package",
    response_class=Response,
    responses={
        200: {
            "description": "选定实验版本的离线复算任务包",
            "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
            "headers": {
                "X-Content-Sha256": {"schema": {"type": "string", "pattern": "^[0-9a-f]{64}$"}}
            },
        },
        404: {"description": "任务或实验版本不存在"},
        409: {"description": "实验资料不具备导出条件"},
    },
)
def download_experiment_replay_package(
    run_id: str,
    request: Request,
    version: int | None = Query(None, ge=1, le=2**31 - 1),
    lane_id: str | None = Query(None, min_length=1, max_length=200),
    preserve_output_layout: bool = Query(False, description="在复算清单中保留首跑时预建的输出目录"),
    expect: list[Annotated[str, Field(min_length=1, max_length=240)]] | None = Query(
        None, max_length=16
    ),
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> Response:
    run = get_owned_run(session, ctx, run_id)
    return replay_package(
        session, run, request.app.state.blobs, version, lane_id, expect,
        preserve_output_layout=preserve_output_layout,
    )


def replay_package(
    session, run, blobs, version, lane_id, expect=None, *, job: DeviceReplayJobRow | None = None,
    preserve_output_layout: bool = False,
) -> Response:
    with tempfile.TemporaryDirectory(prefix="omm-replay-download-") as scratch:
        archive = Path(scratch) / "experiment.zip"
        try:
            origin = export_device_task(
                session,
                run,
                blobs,
                archive,
                expect,
                version=version,
                lane_id=lane_id,
                preserve_output_layout=preserve_output_layout,
            )
        except ExperimentVersionNotFoundError as exc:
            raise NotFoundError(str(exc)) from exc
        except ExperimentSourceMismatchError as exc:
            raise ConflictError(_SOURCE_MISMATCH) from exc
        except (ValueError, WorkspaceViolation, zipfile.BadZipFile) as exc:
            raise ConflictError(str(exc)) from exc
        content = archive.read_bytes()
        with zipfile.ZipFile(archive) as package:
            manifest_bytes = package.read("task.json")
        if job is not None:
            task = ScriptTask.model_validate_json(manifest_bytes)
            if (
                origin.stage_output_id != job.stage_output_id
                or task.language != job.language
                or task.script.sha256 != job.code_sha256
                or set(task.outputs) != origin.outputs.keys()
            ):
                raise ConflictError("重建的复算包与排队时登记的实验版本、源码摘要或采用产物不符")
    return Response(
        content,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="experiment-v{origin.stage_version}.zip"',
            "X-Content-Sha256": hashlib.sha256(content).hexdigest(),
            "X-Task-Sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "Cache-Control": "private, no-store",
        },
    )


@router.post(
    VERIFICATIONS,
    response_model=ReplayVerification,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
        }
    },
    responses={
        404: {"description": "任务或实验版本不存在"},
        409: {"description": "阶段缺少可核对的材料"},
        413: {"description": "结果包超过 34 MiB"},
        415: {"description": "需要 application/zip"},
        422: {"description": "结果文件或任务清单不匹配"},
    },
)
async def verify_experiment_replay(
    run_id: str,
    request: Request,
    response: Response,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> ReplayVerification:
    """核对结果包与该版本采用的产物，保存逐文件摘要。重复提交同一包返回首次记录。"""

    def check_owner() -> None:
        get_owned_run(session, ctx, run_id)
        # Release the connection while the device is still uploading.
        session.commit()

    await run_in_threadpool(check_owner)
    async with uploaded_archive(request) as (result, digest):

        def verify() -> ReplayVerification:
            run = get_owned_run(session, ctx, run_id)
            return checked_result(session, run, request.app.state.blobs, result, digest)

        response.headers["Cache-Control"] = "private, no-store"
        return await run_in_threadpool(verify)


def checked_result(
    session, run, blobs, result, digest, *, expected_task_sha256=None
) -> ReplayVerification:
    try:
        return verify_stage_result(
            session, run, blobs, result, digest, expected_task_sha256=expected_task_sha256
        )
    except ExperimentVersionNotFoundError as exc:
        raise NotFoundError(str(exc)) from exc
    except ExperimentSourceMismatchError as exc:
        raise ConflictError(_SOURCE_MISMATCH) from exc
    except InvalidReplayResult as exc:
        raise ApiError(422, "INVALID_REPLAY_RESULT", str(exc)) from exc
    except (ValueError, WorkspaceViolation, zipfile.BadZipFile) as exc:
        raise ConflictError(str(exc)) from exc


@asynccontextmanager
async def uploaded_archive(request: Request):
    if (
        request.headers.get("content-type", "").partition(";")[0].strip().lower()
        != "application/zip"
    ):
        raise ApiError(415, "UNSUPPORTED_MEDIA_TYPE", "请发送 application/zip 结果包")
    declared = request.headers.get("content-length")
    if declared is not None and (
        not declared.isascii() or not declared.isdecimal() or len(declared) > 20
    ):
        raise ApiError(400, "INVALID_CONTENT_LENGTH", "Content-Length 无效")
    if declared is not None and int(declared) > ARCHIVE_BYTES:
        raise ApiError(413, "RESULT_TOO_LARGE", "结果包超过 34 MiB")
    with tempfile.TemporaryDirectory(prefix="omm-replay-upload-") as scratch:
        result = Path(scratch) / "result.zip"
        digest = hashlib.sha256()
        size = 0
        async with await anyio.open_file(result, "wb") as output:
            async for chunk in request.stream():
                size += len(chunk)
                if size > ARCHIVE_BYTES:
                    raise ApiError(413, "RESULT_TOO_LARGE", "结果包超过 34 MiB")
                digest.update(chunk)
                await output.write(chunk)
        if declared is not None and int(declared) != size:
            raise ApiError(400, "INVALID_CONTENT_LENGTH", "上传字节数与 Content-Length 不一致")

        yield result, digest.hexdigest()


@router.get(VERIFICATIONS, response_model=list[ReplayVerification])
def list_replay_verifications(
    run_id: str,
    response: Response,
    version: int | None = Query(default=None, ge=1, le=2**31 - 1),
    lane_id: str | None = Query(default=None, min_length=1, max_length=200),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0, le=2**31 - 1),
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> list[ReplayVerification]:
    """按核对时间从新到旧读取历史记录，可限定实验版本和子问题。"""
    get_owned_run(session, ctx, run_id)
    records = (
        select(ReplayVerificationRow.report)
        .join(StageOutputRow)
        .where(
            StageOutputRow.run_id == run_id,
            StageOutputRow.node == "EXPERIMENTING",
        )
    )
    if version is not None:
        records = records.where(StageOutputRow.version == version)
    if lane_id is not None:
        records = records.where(ReplayVerificationRow.lane_id == lane_id)
    records = (
        records.order_by(
            ReplayVerificationRow.verified_at.desc(),
            ReplayVerificationRow.result_sha256,
        )
        .offset(offset)
        .limit(limit)
    )
    response.headers["Cache-Control"] = "private, no-store"
    return [ReplayVerification.model_validate(item) for item in session.scalars(records)]


@router.get("/{run_id}/stage-outputs", response_model=StageOutputs)
def get_stage_outputs(
    run_id: str,
    request: Request,
    ctx: AuthContext = Depends(get_auth_context),
    session: Session = Depends(get_session),
) -> StageOutputs:
    run = get_owned_run(session, ctx, run_id)
    return build_stage_outputs(session, run, request.app.state.blobs)


@router.get("/{run_id}/stage-outputs/{node}/versions")
def list_stage_versions(
    run_id: str, node: str, response: Response,
    before: int | None = Query(default=None, ge=1, le=MAX_STAGE_VERSION),
    limit: int = Query(default=20, ge=1, le=100),
    ctx: AuthContext = Depends(get_auth_context), session: Session = Depends(get_session),
) -> VersionHistory:
    get_owned_run(session, ctx, run_id)
    response.headers["Cache-Control"] = "private, no-store"
    return history(session, run_id, node, before=before, limit=limit)


@router.get("/{run_id}/stage-outputs/{node}/compare")
def compare_stage_versions(
    run_id: str, node: str, response: Response,
    base: int = Query(ge=1, le=MAX_STAGE_VERSION),
    target: int = Query(ge=1, le=MAX_STAGE_VERSION),
    lane_id: str | None = Query(default=None, min_length=1, max_length=64),
    offset: int = Query(default=0, ge=0, le=MAX_STAGE_VERSION),
    limit: int = Query(default=25, ge=1, le=100),
    ctx: AuthContext = Depends(get_auth_context), session: Session = Depends(get_session),
) -> Comparison:
    get_owned_run(session, ctx, run_id)
    response.headers["Cache-Control"] = "private, no-store"
    return compare(session, run_id, node, base, target, lane_id=lane_id, offset=offset, limit=limit)


@router.get("/{run_id}/stage-outputs/{node}", response_model=StageOutputVersion, response_model_exclude_unset=True)
def get_stage_output_version(
    run_id: str, node: str, version: int = Query(ge=1),
    lane_id: str | None = Query(default=None, min_length=1),
    ctx: AuthContext = Depends(get_auth_context), session: Session = Depends(get_session),
) -> StageOutputVersion:
    get_owned_run(session, ctx, run_id)
    if version > MAX_STAGE_VERSION:
        raise NotFoundError("该阶段输出版本不存在")
    row = session.scalar(select(StageOutputRow).where(
        StageOutputRow.run_id == run_id, StageOutputRow.node == node, StageOutputRow.version == version,
    ))
    if row is None:
        raise NotFoundError("该阶段输出版本不存在")
    try:
        body = verified_stage_content(row)
    except ValueError as exc:
        raise ConflictError(str(exc)) from exc
    if lane_id is not None:
        branches = body.get("lane_outputs") or {}
        if lane_id not in branches:
            raise NotFoundError("该阶段版本没有此子问题")
        content = branches[lane_id]
        return StageOutputVersion(run_id=run_id, node=node, version=row.version, schema_id=row.schema_id,
                                  lane_id=lane_id, content=content, content_hash=output_hash(content))
    frame = None
    if node == "PROBLEM_ANALYSIS":
        state = StageState()
        state.outputs, state.at = body, row.created_at
        frame = problem_frame(run_id, state)
    return StageOutputVersion(run_id=run_id, node=node, version=row.version, schema_id=row.schema_id,
                              content_hash=row.content_hash, content=body, problem_frame=frame)
