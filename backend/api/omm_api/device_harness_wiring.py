"""Bind a single experimenting step (or lane) to its paired device and journal."""

import hashlib
import json
import math
import threading
import time
from dataclasses import replace
from pathlib import PurePosixPath

from omm_agent_core import ArtifactRef, DeviceExecutionPending, ToolResult
from omm_agent_core.modeling_lanes import LANE_TABLE_SUFFIXES
from omm_agent_harness.checkpoints import InvocationJournal
from sqlalchemy.orm import Session

from . import device_harness as storage
from .device_first_jobs import expire_first
from .orm import DeviceFirstRunRow, TaskRunRow


class DeviceExperiment:
    def __init__(
        self,
        bind,
        run_id,
        device_id,
        *,
        timeout_limit,
        cpu_limit,
        memory_limit,
        requires_cuda=False,
    ):
        self.bind = bind
        self.run_id = run_id
        self._tool_recorder = None
        self._recorded_calls: set[str] = set()
        self._audit_lock = threading.Lock()
        self.device_id = device_id
        self.timeout_limit = min(300, timeout_limit or 300)
        self.cpu_limit = min(cpu_limit, 300) if cpu_limit is not None else None
        self.requires_cuda = requires_cuda
        self.memory_limit = (
            min(memory_limit, 2048 if requires_cuda else 1024) if memory_limit is not None else None
        )

    def read(self, fn, *args):
        with Session(self.bind) as db:
            return fn(db, self.run_id, *args)

    def ready(self, job_id):
        with Session(self.bind) as db, db.begin():
            expire_first(db, DeviceFirstRunRow.id == job_id, int(time.time()))
            job = db.get(DeviceFirstRunRow, job_id)
            # A removed job is actionable: let the continuation diagnose its binding.
            return job is None or job.status not in {"queued", "leased"}

    def bind_tool_recorder(self, recorded_calls, recorder):
        self._recorded_calls = set(recorded_calls)
        self._tool_recorder = recorder

    def record_tool(self, scope, position, name, result, *, replay_of=None):
        if self._tool_recorder is None:
            return
        _, step, lane = scope
        key = f"{step}:{storage.lane_key(lane)}:{position}"
        with self._audit_lock:
            if key in self._recorded_calls:
                return
            output = result.output or {}
            payload = {
                "step_id": step, "tool": name, "status": result.status,
                "device_id": self.device_id, "device_call_key": key,
                "artifact_ids": [ref.artifact_id for ref in result.artifacts],
            }
            if isinstance(lane, str):
                payload["lane_id"] = lane
            if output.get("job_id"):
                payload["job_id"] = output["job_id"]
            if replay_of:
                payload["review_source_job_id"] = replay_of
            if output.get("failure_reason"):
                payload["failure_reason"] = output["failure_reason"]
            self._tool_recorder(payload)
            self._recorded_calls.add(key)

    def _journal(self, step_id, lane):
        def append(record):
            with Session(self.bind) as db, db.begin():
                storage.append_record(db, self.run_id, step_id, lane, record["position"], record)

        return InvocationJournal(self.read(storage.load_records, step_id, lane), append)

    def prepare(self, workspace, ctx, services):
        lane = services.extras.get("lane_id")
        scope = (self.run_id, ctx.step_id, lane)
        journal = self._journal(ctx.step_id, lane)
        extras = dict(services.extras)
        tools = _ExperimentTools(self, scope, workspace, journal, services)
        if progress := extras.get("progress"):

            def record_progress(payload):
                journal.value(
                    "progress",
                    [payload.get("kind"), payload.get("round")],
                    lambda: progress(payload),
                )

            extras["progress"] = record_progress
        if discard := extras.get("discard_workspace_files"):
            extras["discard_workspace_files"] = lambda paths: journal.value(
                "discard", paths, lambda: discard(paths)
            )
        extras["device_experiment_journal"] = journal

        def review(round_no, execute):
            # Persist inner replies as well as the finished verdict. A restart
            # during a multi-turn review can then reuse each completed model call.
            def run_review():
                scope_key = b"\xffreview" + json.dumps([lane, round_no]).encode("utf-8")
                child = self._journal(ctx.step_id, scope_key)
                scoped = replace(
                    services,
                    llm=_ExperimentChat(services.llm, child),
                    tools=_ReviewerTools(services.tools, child),
                    extras={**services.extras, "device_reviewer_journal": child},
                )
                verdict = execute(scoped)
                child.assert_consumed()
                return list(verdict)

            return journal.value("review", round_no, run_review)

        extras["device_experiment_requires_cuda"] = self.requires_cuda
        extras["device_experiment_review"] = review
        extras["device_experiment_files"] = tools.set_files
        extras["device_review_tool"] = tools.review
        extras["restore_device_outputs"] = tools.restore
        return replace(
            services,
            extras=extras,
            tools=tools,
            llm=_ExperimentChat(services.llm, journal),
            artifacts=_ExperimentArtifacts(services.artifacts, journal),
        )


class _ExperimentChat:
    def __init__(self, llm, journal):
        self.llm, self.journal = llm, journal

    def chat_text(self, messages, *, label):
        return self.journal.value(
            "chat", [label, messages], lambda: self.llm.chat_text(messages, label=label)
        )


class _ReviewerTools:
    def __init__(self, tools, journal):
        self.tools, self.journal = tools, journal

    def invoke(self, run_id, step_id, name, arguments):
        return self.journal.tool(
            name, arguments, lambda: self.tools.invoke(run_id, step_id, name, arguments)
        )


class _ExperimentArtifacts:
    def __init__(self, store, journal):
        self.store, self.journal = store, journal

    def put(self, run_id, kind, name, content, media_type, producer_step):
        identity = [kind, name, media_type, hashlib.sha256(content).hexdigest()]
        ref = self.journal.value(
            "artifact",
            identity,
            lambda: self.store.put(
                run_id, kind, name, content, media_type, producer_step
            ).to_dict(),
        )
        return ArtifactRef.from_dict(ref)


class _ExperimentTools:
    def __init__(self, runtime, scope, workspace, journal, services):
        self.runtime, self.scope, self.workspace = runtime, scope, workspace
        self.journal, self.services = journal, services
        self.files = []
        self.declarations = {}

    def set_files(self, paths):
        self.files = [p for p in paths if PurePosixPath(p).suffix.lower() in LANE_TABLE_SUFFIXES]

    def invoke(self, run_id, step_id, name, arguments):
        if (run_id, step_id) != self.scope[:2]:
            raise ValueError("设备实验调用不属于当前步骤")
        if name not in {"python_run", "code_run"}:
            position = self.journal.position

            def local():
                if name == "env_probe":
                    return ToolResult(
                        status="succeeded",
                        output={
                            "runtime": "paired-device",
                            "version": "",
                            "deps_hash": "",
                            "device_id": self.runtime.device_id,
                        },
                    )
                return self.services.tools.invoke(run_id, step_id, name, arguments)

            result = self.journal.tool(name, arguments, local)
            if name == "env_probe":
                self.runtime.record_tool(self.scope, position, name, result)
            return result

        return self._invoke_run(name, arguments)

    def review(self, job_id, name, arguments):
        # This entry point is available only to the reviewer orchestration.
        return self._invoke_run(name, arguments, replay_of_job_id=job_id)

    def restore(self, job_id, paths):
        # Reconcile the actual workspace even if a previous attempt crashed after
        # publishing files. This operation uses the adopted job's existing refs.
        run_id, step_id, lane = self.scope
        with Session(self.runtime.bind) as db, db.begin():
            return storage.restore_adopted_outputs(
                db,
                db.get(TaskRunRow, run_id),
                step_id=step_id,
                lane_id=lane,
                job_id=job_id,
                paths=paths,
                workspace=self.workspace,
                store=self.services.artifacts,
            )

    def _invoke_run(self, name, arguments, *, replay_of_job_id=None):
        language = "python" if name == "python_run" else arguments.get("language")
        code = arguments.get("code")
        # The loop can issue a finalization call containing only a previous script.
        # Review uses the adopted job archive so it also retains the original bytes.
        key = (language, code) if isinstance(code, str) and isinstance(language, str) else None
        previous = self.declarations.get(key, (self.files, None))
        inputs, outputs = (
            arguments.get("inputs", previous[0]),
            arguments.get("outputs", previous[1]),
        )

        def execute():
            if outputs is None and replay_of_job_id is None:
                return ToolResult(
                    status="failed",
                    error=("请在 arguments.outputs 列出回传路径。只打印指标时请提供空列表 []"),
                )
            if (
                key is None
                or not isinstance(inputs, list)
                or (outputs is not None and not isinstance(outputs, list))
                or any(not isinstance(p, str) or p not in self.files for p in inputs)
                or any(not isinstance(p, str) for p in outputs or [])
            ):
                return ToolResult(
                    status="failed", error="请使用任务卡内的数据路径和要回传的文件路径列表"
                )
            timeout = arguments.get("timeout_s", 60)
            if (
                type(timeout) not in (int, float)
                or timeout <= 0
                or (isinstance(timeout, float) and not math.isfinite(timeout))
            ):
                return ToolResult(status="failed", error="设备执行时限必须为正数")
            seconds = int(min(timeout, self.runtime.timeout_limit))
            if seconds < 1:
                return ToolResult(status="failed", error="该设备清单支持的最短时限为 1 秒")
            result = self._run(language, code, inputs, outputs or [], seconds, replay_of_job_id)
            if result.ok and arguments.get("check_figure_layout"):
                figures = [
                    result.artifact_paths[ref.artifact_id]
                    for ref in result.artifacts
                    if ref.kind == "figure"
                ]
                if figures:
                    result.output["figure_layout"] = [
                        {"path": path, "status": "unverified"} for path in figures
                    ]
                    result.output["figure_layout_warning"] = (
                        "以下设备图件尚无文字布局测量记录 " + "、".join(figures)
                    )
            return result

        signature = (
            {"call": arguments, "rerun_of": replay_of_job_id} if replay_of_job_id else arguments
        )
        position = self.journal.position
        result = self.journal.tool(name, signature, execute)
        # The journal can commit before the process exits. Replay repairs a missing
        # audit event at the same position and skips one already in the event log.
        self.runtime.record_tool(self.scope, position, name, result, replay_of=replay_of_job_id)
        if result.ok and key is not None and replay_of_job_id is None:
            self.declarations[key] = inputs, outputs
        return result

    def _run(self, language, code, inputs, outputs, timeout, replay_of_job_id):
        run_id, step_id, lane = self.scope
        call_key = str(self.journal.position)
        invocation = dict(step_id=step_id, lane_id=lane, call_key=call_key)
        with Session(self.runtime.bind) as db, db.begin():
            run = db.get(TaskRunRow, run_id)
            existing = storage.lookup_call(db, *self.scope, call_key)
            try:
                # The adapter compares the invocation's original argument hash
                # on resume, even when a completed job already occupies this slot.
                job_id = storage.queue_tool_call(
                    db,
                    run,
                    self.runtime.device_id,
                    **invocation,
                    workspace=self.workspace,
                    language=language,
                    code=code,
                    input_paths=inputs,
                    outputs=outputs,
                    timeout_seconds=timeout,
                    cpu_seconds=self.runtime.cpu_limit,
                    memory_mib=self.runtime.memory_limit,
                    replay_of_job_id=replay_of_job_id,
                )
            except ValueError as exc:
                return ToolResult(status="failed", error=str(exc))
            if existing is None:
                if governor := self.services.extras.get("budget_governor"):
                    governor.charge_sandbox_run()
                result = None
            else:
                result = storage.resolve_tool_call(
                    db, run, **invocation, workspace=self.workspace, store=self.services.artifacts
                )
        if result is None:
            raise DeviceExecutionPending(job_id)
        return result
