"""Durable tool-call journal and isolated experiment adapter. The caller owns each transaction."""

import hashlib
import json
import mimetypes
import tempfile
import time
import uuid
import zipfile
from dataclasses import asdict
from pathlib import Path, PurePosixPath

from omm_agent_core import ArtifactRef, ToolResult
from omm_agent_core.modeling_lanes import LANE_TABLE_SUFFIXES
from omm_agent_tools.runners import artifact_kind
from omm_agent_tools.workspace import WorkspaceViolation
from sqlalchemy import delete, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .device_first_jobs import enqueue_first, expire_first, pinned_cuda_target
from .device_script import (
    FILE_BYTES,
    MIB,
    TOTAL_BYTES,
    PinnedFile,
    ScriptTask,
    _first_manifest,
    bundle_task,
    inspect_first_run,
    portable_path,
    verify_first_run,
)
from .errors import ConflictError
from .events import lock_run
from .orm import DeviceFirstRunRow as Job
from .orm import DeviceHarnessInvocationRow as Slot
from .orm import DomainEventRow, ExecutorDeviceRow, ProjectRow, StepRunRow, TaskRunRow


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


ROOT_LANE_KEY = _sha(b"")


def lane_key(lane_id: str | bytes | None) -> str:
    # Internal reviewer journals use a non-UTF-8 prefix that no model lane name can encode.
    return _sha(lane_id if isinstance(lane_id, bytes) else (lane_id or "").encode("utf-8"))


def _scope(run_id, step_id, lane_id):
    return (
        Slot.run_id == run_id,
        Slot.step_id == step_id,
        Slot.lane_key == lane_key(lane_id),
    )


def load_records(db, run_id, step_id, lane_id):
    return list(
        db.scalars(
            select(Slot.record)
            .where(*_scope(run_id, step_id, lane_id), Slot.record.is_not(None))
            .order_by(Slot.position)
        )
    )


def has_records(db, run_id, step_id, lane_id):
    return bool(
        db.scalar(
            select(
                select(Slot.position)
                .where(*_scope(run_id, step_id, lane_id), Slot.record.is_not(None))
                .exists()
            )
        )
    )


def has_checkpoint(db, run_id, step_id):
    return bool(
        db.scalar(
            select(
                select(Slot.position).where(Slot.run_id == run_id, Slot.step_id == step_id).exists()
            )
        )
    )


def _jobs(run_id, step_id, lane_id):
    return select(Slot.job_id).where(*_scope(run_id, step_id, lane_id), Slot.job_id.is_not(None))


def _active_step(run_id, step_id):
    # RUN_CANCELLED is an intent checkpoint. Its terminal run projection can
    # arrive on a later tick; do not resurrect job/record slots in that interval.
    cancelled = select(DomainEventRow.id).where(
        DomainEventRow.run_id == run_id, DomainEventRow.event_type == "RUN_CANCELLED"
    )
    return (
        select(StepRunRow.id)
        .join(TaskRunRow)
        .where(
            StepRunRow.id == step_id,
            StepRunRow.run_id == run_id,
            StepRunRow.node == "EXPERIMENTING",
            StepRunRow.status == "RUNNING",
            TaskRunRow.status.not_in(("CANCELLED", "FAILED", "COMPLETED")),
            ~cancelled.exists(),
        )
    )


def _lock_active(db, run_id, step_id):
    if db.get_bind().dialect.name == "sqlite":
        # Start a real SQLite write transaction before checking status or opening a
        # SAVEPOINT. Otherwise releasing the first SAVEPOINT can commit the entire job.
        db.execute(update(Slot).where(literal(False)).values(position=Slot.position))
    lock_run(db, run_id)
    return db.scalar(_active_step(run_id, step_id)) is not None


def release_step_journal(db, run_id, step_id):
    """Drop replay transcripts on terminal steps, retaining each device job's immutable evidence."""
    db.flush()
    terminal = select(StepRunRow.id).where(
        StepRunRow.id == step_id,
        StepRunRow.run_id == run_id,
        StepRunRow.status.in_(("CANCELLED", "FAILED", "SUCCEEDED")),
    )
    _release_journal(db, (Slot.run_id == run_id, Slot.step_id.in_(terminal)))


def release_run_journal(db, run_id):
    _release_journal(db, (Slot.run_id == run_id,))


def _release_journal(db, scope):
    db.execute(
        update(Job)
        .where(Job.id.in_(select(Slot.job_id).where(*scope)), Job.status.in_(("queued", "leased")))
        .values(status="cancelled", lease_hash=None, lease_until=0)
    )
    db.execute(delete(Slot).where(*scope, Slot.job_id.is_(None)))
    db.execute(
        update(Slot)
        .where(*scope, Slot.job_id.is_not(None))
        .values(record=None, result=None, output_state=None)
    )


def lookup_call(db, run_id, step_id, lane_id, call_key):
    return db.scalar(_jobs(run_id, step_id, lane_id).where(Slot.position == int(call_key)))


def device_wait_job(db, run_id, step_id, lane_id):
    return db.scalar(
        _jobs(run_id, step_id, lane_id)
        .where(Slot.record.is_(None), _active_step(run_id, step_id).exists())
        .order_by(Slot.position.desc())
        .limit(1)
    )


def last_job(db, run_id, step_id, lane_id):
    return db.scalar(_jobs(run_id, step_id, lane_id).order_by(Slot.position.desc()).limit(1))


def _reserve_position(db, run_id, step_id, lane_id, position):
    if position < 0 or position >= 2**31:
        raise ValueError("无效的工具日志位置")
    lane = lane_key(lane_id)
    scope = _scope(run_id, step_id, lane_id)
    active = select(literal(run_id), literal(step_id), literal(lane), literal(position)).where(
        _active_step(run_id, step_id).exists()
    )
    if position:
        active = active.where(
            select(Slot.position)
            .where(*scope, Slot.position == position - 1, Slot.record.is_not(None))
            .exists()
        )
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    db.execute(
        insert(Slot.__table__)
        .from_select(["run_id", "step_id", "lane_key", "position"], active)
        .on_conflict_do_nothing()
    )
    slot = db.scalar(select(Slot).where(*scope, Slot.position == position).with_for_update())
    if slot is None:
        raise ConflictError("实验步骤已关闭或调用日志位置不连续")
    return slot


def append_record(db, run_id, step_id, lane_id, position, record):
    if record.get("position") != position:
        raise ValueError("调用记录与日志位置不一致")
    if not _lock_active(db, run_id, step_id):
        raise ConflictError("实验步骤已经关闭")
    slot = _reserve_position(db, run_id, step_id, lane_id, position)
    if slot.record is not None and slot.record != record:
        raise ConflictError("该调用位置已经记录了不同的结果")
    if slot.job_id and record.get("kind") != "tool":
        raise ConflictError("设备任务只能关联工具结果")
    if slot.job_id and db.scalar(select(Job.status).where(Job.id == slot.job_id)) in (
        "queued",
        "leased",
    ):
        raise ConflictError("等待设备返回后才能登记工具结果")
    slot.record = record


def _regular_state(workspace, path, states):
    target = workspace.root / portable_path(path)
    if workspace.resolve(path) != target or (target in states and states[target][0] < 0):
        raise ValueError("设备文件不能通过链接或特殊文件读写")
    if target.exists() and target not in states:
        raise ValueError("设备文件路径不是普通文件")
    for parent in target.parents:
        if parent == workspace.root:
            break
        if parent.exists() and not parent.is_dir():
            raise ValueError("设备文件的上级路径不是目录")
    return target, states.get(target)


def _output_state(workspace, outputs, states):
    before = {}
    for name in outputs:
        if name.split("/")[0].casefold() in ("data", "cleaned", "refs", "steps", "lane-inputs"):
            raise ValueError(f"输出必须与保留的输入和步骤目录分开 {name}")
        _, state = _regular_state(workspace, name, states)
        before[name] = state is not None
    return before


def _workspace_task(workspace, language, code, inputs, outputs, limits):
    raw = code.encode("utf-8")
    if language not in ("python", "r") or not raw or len(raw) > MIB:
        raise ValueError("设备实验需要 1 MiB 以内的 Python 或 R 源码")
    if len(inputs) > 16 or len(outputs) > 16:
        raise ValueError("设备任务最多接收 16 项输入和 16 项输出")
    script = "experiment.py" if language == "python" else "experiment.R"
    states = workspace.file_states()
    remaining = TOTAL_BYTES
    data, pins = [], []
    for name in inputs:
        if (
            not name.startswith(("data/", "cleaned/", "lane-inputs/"))
            or Path(name).suffix.lower() not in LANE_TABLE_SUFFIXES
        ):
            raise ValueError("只能选择任务数据目录内的 CSV、TSV、JSON 和 XLSX 文件")
        target, state = _regular_state(workspace, name, states)
        if not state or state[0] > min(FILE_BYTES, remaining):
            raise ValueError(f"输入缺失或超过设备作业大小上限 {name}")
        content = workspace.read_snapshot_file(target, state)
        remaining -= len(content)
        data.append(content)
        pins.append(PinnedFile(name=name, sha256=_sha(content)))
    before = _output_state(workspace, outputs, states)
    task = ScriptTask(
        version="openmathmodel/script-task/v2",
        invocation_id=uuid.uuid4().hex,
        language=language,
        script=PinnedFile(name=script, sha256=_sha(raw)),
        inputs=pins,
        outputs=outputs,
        **limits,
    )
    with tempfile.TemporaryDirectory(prefix="omm-harness-task-") as tmp:
        root = Path(tmp)
        source_root = root / "sources"
        source_root.mkdir()
        (source_root / script).write_bytes(raw)
        for pin, content in zip(pins, data, strict=True):
            path = source_root / pin.name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        manifest, archive = source_root / "task.json", root / "task.zip"
        manifest.write_bytes(task.model_dump_json().encode())
        bundle_task(manifest, archive)
        task, task_sha = inspect_first_run(archive)
        return task, task_sha, archive.read_bytes(), before


def _replay_task(db, slot, source_id, language, code):
    source = db.scalar(
        select(Job)
        .join(Slot, Slot.job_id == Job.id)
        .where(
            Slot.run_id == slot.run_id,
            Slot.step_id == slot.step_id,
            Slot.lane_key == slot.lane_key,
            Slot.position < slot.position,
            Slot.result.is_not(None),
            Job.id == source_id,
            Job.status == "completed",
        )
    )
    if source is None:
        raise ValueError("复跑来源必须是本实验步骤及分支已经采用的设备调用")
    with tempfile.TemporaryDirectory(prefix="omm-review-task-") as tmp:
        original = Path(tmp) / "original.zip"
        archive = Path(tmp) / "repeat.zip"
        original.write_bytes(source.package)
        # _first_manifest validates and stages every immutable pin in fresh scratch.
        # Reissue only the invocation ID. The live workspace contributes no input bytes.
        with _first_manifest(original) as (manifest, task, digest):
            if (
                digest != source.task_sha256
                or task.invocation_id is None
                or task.language != language
                or task.script.sha256 != source.code_sha256
                or _sha(code.encode("utf-8")) != task.script.sha256
            ):
                raise ValueError("复跑脚本与原设备调用不一致")
            repeated = task.model_copy(update={"invocation_id": uuid.uuid4().hex})
            manifest.write_bytes(repeated.model_dump_json().encode())
            bundle_task(manifest, archive)
        repeated, repeat_sha = inspect_first_run(archive)
        return repeated, repeat_sha, archive.read_bytes(), {}


def requires_isolated_cuda(run):
    target = (run.params or {}).get("device_first_run")
    return isinstance(target, dict) and target.get("requires_cuda") is True


def queue_tool_call(
    db,
    run,
    device_id,
    *,
    step_id,
    lane_id,
    call_key,
    workspace,
    language,
    code,
    input_paths,
    outputs,
    timeout_seconds=60,
    cpu_seconds=None,
    memory_mib=None,
    replay_of_job_id=None,
):
    """Reserve this journal position and publish the job in the same transaction."""
    if workspace.run_id != run.id:
        raise ValueError("设备实验工作区与任务不一致")
    inputs, outputs = list(input_paths), list(outputs)
    limits = dict(timeout_seconds=timeout_seconds, cpu_seconds=cpu_seconds, memory_mib=memory_mib)
    if requires_isolated_cuda(run):
        if language != "python":
            raise ValueError("此实验要求隔离 GPU，请使用 Python 运行")
        limits["requires_cuda"] = True
    arguments = (
        [device_id, language, code, inputs, outputs, limits]
        if replay_of_job_id is None
        else [device_id, language, code, "review", replay_of_job_id]
    )
    identity = _sha(json.dumps(arguments, sort_keys=True, ensure_ascii=False).encode())
    if not _lock_active(db, run.id, step_id):
        raise ConflictError("实验步骤已经关闭")
    with db.begin_nested():
        device = db.scalar(
            select(ExecutorDeviceRow)
            .join(ProjectRow, ExecutorDeviceRow.owner == ProjectRow.owner)
            .where(ProjectRow.id == run.project_id, ExecutorDeviceRow.id == device_id)
            .with_for_update(of=ExecutorDeviceRow)
        )
        slot = _reserve_position(db, run.id, step_id, lane_id, int(call_key))
        if slot.job_id:
            if slot.request_hash != identity:
                raise ConflictError("恢复时实验工具的参数发生了变化")
            if slot.review_source_job_id is None and replay_of_job_id is not None:
                # An in-flight call created before revision 0036 included this source
                # in its immutable request hash. Recover it before returning its result.
                slot.review_source_job_id = replay_of_job_id
                db.flush()
            return slot.job_id
        if slot.record is not None:
            raise ConflictError("该日志位置已经被其他操作占用")
        if device is None or not device.token_hash:
            raise ConflictError("实验设备未配对或凭据已撤销")
        if replay_of_job_id is None:
            task, task_sha, package, before = _workspace_task(
                workspace, language, code, inputs, outputs, limits
            )
        else:
            task, task_sha, package, before = _replay_task(
                db, slot, replay_of_job_id, language, code
            )
        target = pinned_cuda_target(db.get(Job, replay_of_job_id)) if replay_of_job_id else None
        job = enqueue_first(db, run, device, task, task_sha, package, cuda_target=target)
        slot.job_id, slot.request_hash, slot.output_state = job.id, identity, before
        slot.review_source_job_id = replay_of_job_id
        db.flush()
        return job.id


def _checked_receipt(job, *, read_outputs):
    bundle, result = job.package, job.result
    if result is None or _sha(result) != job.result_sha256:
        raise ValueError("设备结果缺失或摘要不一致")
    with tempfile.TemporaryDirectory(prefix="omm-harness-result-") as tmp:
        task_path, result_path = Path(tmp) / "task.zip", Path(tmp) / "result.zip"
        task_path.write_bytes(bundle)
        result_path.write_bytes(result)
        receipt = verify_first_run(
            task_path,
            result_path,
            run_id=job.run_id,
            job_id=job.id,
            cuda_target=pinned_cuda_target(job),
        )
        if receipt.task_sha256 != job.task_sha256 or receipt.task.invocation_id is None:
            raise ValueError("回执与已排队的 Harness 调用不匹配")
        packages = receipt.environment.package_versions
        if packages is None:
            raise ValueError("设备结果缺少隔离解释器的软件包记录")
        outputs = {}
        if read_outputs:
            with zipfile.ZipFile(result_path) as archive:
                outputs = {row.name: archive.read(row.name) for row in receipt.outputs}
    return receipt, outputs


def _process_output(job, receipt):
    packages = receipt.environment.package_versions
    device = {
        "device_id": job.device_id,
        "job_id": job.id,
        "system": receipt.system,
        "architecture": receipt.environment.architecture,
        "isolation": receipt.first_execution.isolation,
        "package_versions": packages,
        "task_sha256": receipt.task_sha256,
        "result_sha256": job.result_sha256,
    }
    directories = sorted({str(PurePosixPath(name).parent) for name in receipt.task.outputs} - {"."})
    if directories:
        device["output_directories"] = directories
    target = pinned_cuda_target(job)
    if target is not None:
        device["cuda"] = {**target.model_dump(), **receipt.environment.cuda.model_dump()}
    return {
        "device_id": job.device_id,
        "job_id": job.id,
        "env_fingerprint": {
            "runtime": receipt.task.language,
            "version": receipt.runtime_version,
            "deps_hash": _sha(json.dumps(sorted(packages), ensure_ascii=False).encode()),
            "execution_device": device,
        },
        "exit_code": 0,
        "stdout": receipt.stdout,
        "stderr": receipt.stderr,
        "process_resources": receipt.process_resources,
    }


def _compare_receipts(db, job, slot):
    # Never publish review bytes to the modeling workspace, even when the
    # comparison succeeds. Only the original experiment owns the adopted files.
    source = db.scalar(
        select(Job)
        .join(Slot, Slot.job_id == Job.id)
        .where(
            Slot.run_id == slot.run_id,
            Slot.step_id == slot.step_id,
            Slot.lane_key == slot.lane_key,
            Slot.position < slot.position,
            Job.id == slot.review_source_job_id,
            Job.status == "completed",
            Slot.review_source_job_id.is_(None),
        )
    )
    if source is None:
        raise ValueError("审稿复跑缺少同一步骤及分支的原始执行记录")
    original, _ = _checked_receipt(source, read_outputs=False)
    repeated, _ = _checked_receipt(job, read_outputs=False)
    if (
        repeated.task.invocation_id == original.task.invocation_id
        or repeated.task.model_copy(update={"invocation_id": original.task.invocation_id})
        != original.task
    ):
        raise ValueError("审稿复跑使用的脚本、输入快照或输出清单与原始调用不一致")
    expected = {r.name: r for r in original.outputs}
    actual = {r.name: r for r in repeated.outputs}
    differences = [
        {
            "path": name,
            "expected_sha256": expected[name].sha256,
            "actual_sha256": actual[name].sha256,
        }
        for name in original.task.outputs
        if expected[name] != actual[name]
    ]
    return ToolResult(
        status="succeeded",
        output={
            **_process_output(job, repeated),
            "files": [],
            "workspace_unchanged": True,
            "review_source_job_id": source.id,
            "output_comparison": {"consistent": not differences, "differences": differences},
            "environment_comparison": original.compare_environment(repeated),
        },
    )


def _restore_receipt(job, slot, workspace, store, *, selected_paths=None):
    """Verify immutable bytes first. Retries finish any interrupted workspace writes."""
    receipt, outputs = _checked_receipt(job, read_outputs=True)
    if selected_paths is not None:
        wanted = set(selected_paths)
        if not wanted.issubset(outputs):
            raise ValueError("要求恢复的文件未在采用实验的输出清单内")
        outputs = {name: data for name, data in outputs.items() if name in wanted}

    states = workspace.file_states()
    writes = {}
    for name, content in outputs.items():
        path, state = _regular_state(workspace, name, states)
        if (
            state
            and state[0] == len(content)
            and workspace.read_snapshot_file(path, state) == content
        ):
            continue
        writes[name] = content
    # write_bytes checks quota before replacing existing files. Check every write
    # in the same order before publishing the first, including its temporary copy.
    projected = workspace.used_bytes()
    for name, content in writes.items():
        if projected + len(content) > workspace.quota_bytes:
            raise ValueError("设备输出超过工作区容量")
        projected += len(content) - states.get(workspace.root / name, (0, 0))[0]
    cached = None
    if slot.result is not None:
        result_data = dict(slot.result)
        result_data["artifacts"] = tuple(ArtifactRef.from_dict(a) for a in result_data["artifacts"])
        if selected_paths is not None:
            paths = {
                key: name for key, name in result_data["artifact_paths"].items() if name in outputs
            }
            refs = tuple(ref for ref in result_data["artifacts"] if ref.artifact_id in paths)
            pins = {f.name: f for f in receipt.outputs}
            if (
                set(paths.values()) != set(outputs)
                or len(refs) != len(outputs)
                or any(
                    ref.sha256 != pins[paths[ref.artifact_id]].sha256
                    or ref.size != pins[paths[ref.artifact_id]].size_bytes
                    for ref in refs
                )
            ):
                raise ValueError("采用实验的文件缺少已登记产物引用")
            details = {
                **result_data["output"],
                "files": [ref.uri for ref in refs],
                "workspace_unchanged": not bool(writes),
            }
            for key in ("created_files", "modified_files"):
                if key in details:
                    details[key] = [name for name in details[key] if name in outputs]
            result_data.update(artifacts=refs, artifact_paths=paths, output=details)
        cached = ToolResult(**result_data)
    for name, content in writes.items():
        workspace.write_bytes(name, content)
    if cached is not None:
        return cached
    artifacts = {}
    for name, content in outputs.items():
        artifacts[name] = store.put(
            run_id=job.run_id,
            kind=artifact_kind(name),
            name=Path(name).name,
            content=content,
            media_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
            producer_step=slot.step_id,
        )
    output = {
        **_process_output(job, receipt),
        "files": [a.uri for a in artifacts.values()],
        "workspace_unchanged": not bool(outputs),
    }
    for name in outputs:
        key = "modified_files" if slot.output_state[name] else "created_files"
        output.setdefault(key, []).append(name)
    tool = ToolResult(
        status="succeeded",
        output=output,
        artifacts=tuple(artifacts.values()),
        artifact_paths={ref.artifact_id: name for name, ref in artifacts.items()},
    )
    slot.result = asdict(tool)
    return tool


def restore_adopted_outputs(db, run, *, step_id, lane_id, job_id, workspace, store, paths=None):
    """Materialize the accepted ordinary experiment's pinned files after other repair waves."""
    identity = {"job_id": job_id}
    if workspace.run_id != run.id or not _lock_active(db, run.id, step_id):
        return ToolResult(status="failed", error="采用实验的任务或工作区已经关闭", output=identity)
    slot = db.scalar(
        select(Slot).where(
            *_scope(run.id, step_id, lane_id),
            Slot.job_id == job_id,
            Slot.review_source_job_id.is_(None),
            Slot.result.is_not(None),
        )
    )
    job = db.get(Job, job_id) if slot is not None else None
    if job is None or job.status != "completed" or job.run_id != run.id:
        return ToolResult(
            status="failed", error="缺少本步骤及分支已成功采集的普通实验", output=identity
        )
    try:
        return _restore_receipt(job, slot, workspace, store, selected_paths=paths)
    except (OSError, ValueError, WorkspaceViolation) as exc:
        return ToolResult(status="failed", error=str(exc), output=identity)


def resolve_tool_call(db, run, *, step_id, lane_id, call_key, workspace, store):
    """Return None while the same lease is pending. Never execute remote source on the API host."""
    if workspace.run_id != run.id:
        raise ValueError("设备实验工作区与任务不一致")
    scope = (*_scope(run.id, step_id, lane_id), Slot.position == int(call_key))
    job_id = db.scalar(select(Slot.job_id).where(*scope))
    if job_id is None:
        raise ValueError("该工具调用没有设备执行任务")
    expire_first(db, Job.id == job_id, int(time.time()))
    job = db.get(Job, job_id)
    if job.status in ("queued", "leased"):
        return None
    identity = {"device_id": job.device_id, "job_id": job.id}
    if job.status != "completed":
        return ToolResult(
            status="failed",
            output={**identity, "failure_reason": job.failure_reason or job.status},
            error=job.error or "设备实验已取消",
        )
    if not _lock_active(db, run.id, step_id):
        return ToolResult(
            status="failed",
            output={**identity, "failure_reason": "cancelled"},
            error="实验步骤已经关闭",
        )
    # Lock only after completion, which also serializes reference creation on SQLite.
    db.execute(update(Slot).where(*scope).values(position=Slot.position))
    slot = db.scalar(select(Slot).where(*scope).execution_options(populate_existing=True))
    try:
        if slot.review_source_job_id is not None:
            return _compare_receipts(db, job, slot)
        return _restore_receipt(job, slot, workspace, store)
    except (OSError, ValueError, WorkspaceViolation) as exc:
        return ToolResult(
            status="failed", error=str(exc), output={**identity, "failure_reason": "invalid_result"}
        )
