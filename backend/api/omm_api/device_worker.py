"""Outbound client for paired-device experiments and environment probes."""

import argparse
import base64
import csv
import getpass
import hashlib
import json
import logging
import os
import platform
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from omm_agent_tools.device_cuda_preflight import probe_isolated_cuda, validate_cuda_target
from omm_agent_tools.device_cuda_task import CudaTaskSetupError
from omm_agent_tools.device_isolation import ISOLATION_PROFILE, probe_isolated_language
from omm_agent_tools.python_runner import probe_native_cuda
from omm_agent_tools.runners import LANGUAGE_SPECS, clear_probe_cache, probe_language
from omm_agent_tools.sandbox_tools import env_fingerprint, language_fingerprint

from .device_experiment import SPEC, DeviceTaskManifest, run_experiment
from .device_output_cache import OutputSnapshot, cache_root, prune
from .device_reproduction import CHUNK_BYTES, metrics_csv, row_details, view_outputs
from .device_script import (
    ARCHIVE_BYTES,
    FirstRuntimeWithdrawn,
    ReplayCapabilityWithdrawn,
    ScriptRuntimeUnavailable,
    execute_first_run,
    execute_registered_replay,
    registered_programs,
)
from .device_types import ExecutorProfile, FirstRunAssignment, ReplayAssignment


def _physical_memory_mib() -> int | None:
    if os.name == "nt":
        import ctypes

        kib = ctypes.c_ulonglong()
        if ctypes.windll.kernel32.GetPhysicallyInstalledSystemMemory(ctypes.byref(kib)):
            return kib.value // 1024 or None
        return None
    try:
        pages, size = os.sysconf("SC_PHYS_PAGES"), os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return None
    return pages * size // (1024 * 1024) if pages > 0 and size > 0 else None


def _language_summary(fingerprint):
    return {
        name: {field: info[field] for field in ("available", "version", "deps_hash")}
        for name, info in fingerprint["languages"].items()
    }


def collect_profile() -> ExecutorProfile:
    languages = _language_summary(env_fingerprint())
    python = probe_language(LANGUAGE_SPECS["python"])
    cuda = (
        probe_native_cuda(python.executable)
        if python.available and python.executable and "torch" in python.packages
        else None
    )
    return ExecutorProfile(
        methods=["csv-completeness-v1", "linear-regression-v1", "csv-views-v1"],
        languages=languages,
        os=platform.system(),
        architecture=platform.machine(),
        worker_python=platform.python_version(),
        logical_cpus=os.cpu_count(),
        physical_memory_mib=_physical_memory_mib(),
        cuda=cuda,
    )


def _cuda_setup_hint(profile: ExecutorProfile) -> str | None:
    """Offer installation help only on explicit diagnostics, outside the claim protocol."""
    if profile.cuda:
        return None
    if os.environ.get("CUDA_VISIBLE_DEVICES") in ("", "-1"):
        return "CUDA_VISIBLE_DEVICES 隐藏了显卡。请在允许使用显卡的终端运行自检。"
    if os.environ.get("OMM_DEVICE_SCIENCE") == "cuda":
        return "CUDA 张量自检未通过。请核对 NVIDIA 驱动、设备可见性和 PyTorch 版本。"
    smi = shutil.which("nvidia-smi")
    if not smi:
        return None
    try:
        result = subprocess.run(
            [smi, "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0 and result.stdout.strip():
        return (
            "检测到 NVIDIA 显卡。需要 GPU 复算时可设置 OMM_DEVICE_SCIENCE=cuda。"
            "随后运行 --doctor --packages。"
        )
    return None


def experiment_once(client: httpx.Client, profile: ExecutorProfile | None = None) -> bool:
    response = client.post(
        "device-experiments/claim", json=(profile or collect_profile()).model_dump(exclude={"cuda"})
    )
    if response.status_code == 404:
        return False  # Probe-only servers predate the experiment queue.
    response.raise_for_status()
    job = response.json()["job"]
    if job is None:
        return False
    execute_experiment(client, job)
    return True


def post_receipt(client: httpx.Client, path: str, body: dict) -> None:
    # The server recognizes the lease and the exact same body after a lost response.
    for attempt in range(3):
        try:
            client.post(path, json=body).raise_for_status()
            return
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if attempt == 2 or not transient(exc):
                raise
            time.sleep(0.25 * 2**attempt)


def transient(exc: Exception) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    return isinstance(exc, httpx.HTTPStatusError) and (
        exc.response.status_code >= 500 or exc.response.status_code in (408, 429)
    )


class ExecutionEvents:
    """Keep unacknowledged events in order until the next reporting opportunity."""

    def __init__(self, client, path, lease, enabled):
        self.client, self.path, self.lease = client, path, lease
        self.enabled = enabled
        self.next_seq = 1
        self.pending = []

    def send(self, *events):
        if not self.enabled:
            return
        self.pending.extend(events)
        if not self.pending:
            return
        try:
            post_receipt(
                self.client,
                self.path,
                {**self.lease, "first_seq": self.next_seq, "events": self.pending},
            )
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (
                400,
                404,
                405,
                409,
                413,
                422,
            ):
                # Output routes fence the lease independently of this diagnostic channel.
                logging.warning(
                    "Execution event protocol rejected (%s); continuing delivery",
                    exc.response.status_code,
                )
                self.enabled = False
                self.pending.clear()
                return
            if not transient(exc):
                raise
            logging.warning("Device event acknowledgement pending (%s)", type(exc).__name__)
            return
        self.next_seq += len(self.pending)
        self.pending.clear()


def transfer_file(client: httpx.Client, path: str, lease: dict, content: bytes) -> tuple[dict, int]:
    descriptor = {"sha256": hashlib.sha256(content).hexdigest(), "size_bytes": len(content)}
    metadata = {**lease, **descriptor}
    offset = None
    reused = None
    failures = 0
    while offset != len(content):
        try:
            if offset is None:
                response = client.post(f"{path}/position", json=metadata)
                response.raise_for_status()
                position = response.json()
                offset = position["next_offset"]
                if (
                    type(offset) is not int
                    or not 0 <= offset <= len(content)
                    or (offset != len(content) and offset % CHUNK_BYTES)
                ):
                    raise ValueError("服务端返回了无效的续传位置")
                if (
                    position["prefix_sha256"]
                    != hashlib.sha256(memoryview(content)[:offset]).hexdigest()
                ):
                    reset = client.post(
                        f"{path}/position",
                        json={
                            **metadata,
                            "discard_prefix_sha256": position["prefix_sha256"],
                        },
                    )
                    reset.raise_for_status()
                    if reset.json()["next_offset"] != 0:
                        raise ValueError("服务端未清除不一致的分块")
                    offset = 0
                if reused is None:
                    reused = offset
                continue
            chunk = content[offset : offset + CHUNK_BYTES]
            response = client.post(
                f"{path}/chunks",
                json={
                    **metadata,
                    "offset": offset,
                    "data": base64.b64encode(chunk).decode("ascii"),
                    "chunk_sha256": hashlib.sha256(chunk).hexdigest(),
                },
            )
            response.raise_for_status()
            if response.json()["next_offset"] != offset + len(chunk):
                raise ValueError("服务端分块回执的位置不一致")
            offset += len(chunk)
            failures = 0
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if not transient(exc) or failures >= 12:
                raise
            failures += 1
            time.sleep(min(3, 0.5 * failures))
            offset = None  # A lost acknowledgement may follow a committed chunk.
    return descriptor, reused or 0


def upload_file(client: httpx.Client, path: str, lease: dict, content: bytes) -> dict:
    descriptor, _ = transfer_file(client, path, lease, content)
    return descriptor


def prepare_outputs(spec, source, task, cache):
    if cache is not None:
        saved = cache.read()
        if saved is not None:
            return saved, True
    result = run_experiment(spec, source)
    contents = {"report.json": result.model_dump_json().encode()}
    if task:
        contents["metrics.csv"] = metrics_csv(result.model_dump()).encode()
        if "rows.csv" in task["outputs"]:
            contents["rows.csv"] = row_details(spec.model_dump(), source)
        elif task["version"] == 4:
            contents.update(view_outputs(spec.model_dump(), source))
    if cache is not None:
        cache.save(contents)
    return contents, False


def execute_experiment(client: httpx.Client, job: dict) -> None:
    path = f"device-experiments/{job['id']}"
    lease = {"lease": job["lease"]}
    events = ExecutionEvents(client, f"{path}/events", lease, job.get("execution_events", False))
    source = client.post(f"{path}/input", json=lease)
    if source.status_code == 409:
        post_receipt(client, f"{path}/failure", {**lease, "message": "输入已失效或完整性核验失败"})
        return
    source.raise_for_status()
    try:
        spec = SPEC.validate_python(job["spec"])
        task = job.get("task")
        version = task.get("version") if task else None
        if (
            task is not None
            and task
            != DeviceTaskManifest.from_spec(
                spec, chunked_rows=version == 2, chunked_outputs=version in (3, 4)
            ).model_dump()
        ):
            raise ValueError("作业清单与已固定的参数或已支持的输出不一致")
        if (
            len(source.content) != spec.input_size
            or hashlib.sha256(source.content).hexdigest() != spec.input_sha256
        ):
            raise ValueError("输入文件大小或 SHA-256 与入队记录不符")
        events.send(
            {"kind": "input_verified", "sha256": spec.input_sha256, "size_bytes": spec.input_size}
        )
        cache = OutputSnapshot.for_job(client, job) if version in (3, 4) else None
        with ThreadPoolExecutor(max_workers=1) as pool:
            work = pool.submit(prepare_outputs, spec, source.content, task, cache)
            while not wait([work], timeout=30).done:
                client.post(f"{path}/heartbeat", json=lease).raise_for_status()
            contents, cached = work.result()
    except (ValueError, ArithmeticError, csv.Error) as exc:
        message = (
            "CSV 编码或结构无效" if isinstance(exc, (UnicodeError, csv.Error)) else str(exc)[:500]
        )
        post_receipt(client, f"{path}/failure", {**lease, "message": message or "计算失败"})
        return
    if version in (3, 4):
        computation = {"kind": "computation_finished"}
        if cached:
            computation["source"] = "local_cache"
        events.send(computation)
        outputs = []
        for name in task["outputs"]:
            ref, reused = transfer_file(client, f"{path}/outputs/{name}", lease, contents[name])
            outputs.append({"name": name, **ref})
            events.send({"kind": "output_transferred", "name": name, **ref, "reused_bytes": reused})
        events.send()
        post_receipt(client, f"{path}/result", {**lease, "outputs": outputs})
        if cache is not None:
            cache.discard()
        return
    report = contents["report.json"]
    receipt = {
        **lease,
        "report_json": report.decode(),
        "sha256": hashlib.sha256(report).hexdigest(),
    }
    if table := contents.get("metrics.csv"):
        receipt["files"] = [
            {
                "name": "metrics.csv",
                "text": table.decode(),
                "sha256": hashlib.sha256(table).hexdigest(),
            }
        ]
    if rows := contents.get("rows.csv"):
        receipt["rows"] = upload_file(client, f"{path}/rows", lease, rows)
    post_receipt(client, f"{path}/result", receipt)


REPLAY_HEARTBEAT_SECONDS = 30


def _check_script_response(response: httpx.Response) -> None:
    if response.status_code in (413, 415, 422):
        # Read the API error envelope before the streaming response closes.
        raw = next(response.iter_bytes(4096), b"")
        try:
            error = json.loads(raw)
        except (ValueError, UnicodeError):
            error = {}
        message = error.get("message") if isinstance(error, dict) else None
        raise ValueError(
            message[:500]
            if isinstance(message, str) and message
            else f"服务器拒绝了脚本任务请求（HTTP {response.status_code}）"
        )
    response.raise_for_status()


def _transfer_script(client, assignment, path, lease_header, execute, scratch, stop):
    package, result = scratch / "experiment.zip", scratch / "result.zip"
    with client.stream(
        "POST",
        f"{path}/package",
        params={"preserve_output_layout": "true"} if assignment.kind == "replay" else None,
        json={"lease": assignment.lease},
        headers={"Accept-Encoding": "identity"},
    ) as response:
        _check_script_response(response)
        if response.headers.get("content-encoding", "identity") != "identity":
            raise ValueError("脚本包传输编码无效")
        digest = hashlib.sha256()
        with package.open("wb") as out:
            for chunk in response.iter_bytes(64 * 1024):
                if stop.is_set():
                    return
                if out.tell() + len(chunk) > ARCHIVE_BYTES:
                    raise ValueError("脚本包超出大小上限")
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != response.headers.get("X-Content-Sha256"):
            raise ValueError("下载的脚本包未通过 SHA-256 校验")
    if stop.is_set():
        return
    execute(package, result, stop.is_set)
    headers = {
        lease_header: assignment.lease,
        "Content-Type": "application/zip",
        "Content-Length": str(result.stat().st_size),
    }
    for attempt in range(3):
        if stop.is_set():
            return
        try:
            with result.open("rb") as src:

                def chunks():
                    while block := src.read(64 * 1024):
                        if stop.is_set():
                            raise ValueError("设备脚本任务已停止")
                        yield block

                with client.stream(
                    "POST", f"{path}/result", content=chunks(), headers=headers, timeout=90
                ) as response:
                    _check_script_response(response)
            return
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if attempt == 2 or not transient(exc):
                raise
            stop.wait(0.25 * 2**attempt)


def execute_replay(client: httpx.Client, assignment: ReplayAssignment, directory: Path) -> bool:
    def execute(package, result, stopped):
        return execute_registered_replay(package, result, assignment, directory, stopped)

    return _execute_script_job(client, assignment, "device-replays", "X-Replay-Lease", execute)


def _execute_first_job(client: httpx.Client, assignment: FirstRunAssignment) -> bool:
    def execute(package, result, stopped):
        try:
            return execute_first_run(package, result, assignment, stopped)
        except CudaTaskSetupError as exc:
            target = assignment.cuda_target
            if target and assignment.return_runtime and not stopped():
                measured = probe_isolated_cuda(target.image, target.device, should_stop=stopped)
                if not measured["available"] and not stopped():
                    raise FirstRuntimeWithdrawn(str(exc)) from exc
            raise

    return _execute_script_job(
        client, assignment, "device-first-runs", "X-First-Run-Lease", execute
    )


def _execute_script_job(
    client: httpx.Client,
    assignment: ReplayAssignment | FirstRunAssignment,
    queue: str,
    lease_header: str,
    execute: Callable[[Path, Path, Callable[[], bool]], object],
) -> bool:
    """Refresh capabilities after an interpreter or registered program is withdrawn."""
    path = f"{queue}/{assignment.id}"
    lease = {"lease": assignment.lease}
    stop = threading.Event()
    with tempfile.TemporaryDirectory(prefix="omm-device-script-") as scratch:
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                work = pool.submit(
                    _transfer_script, client, assignment, path, lease_header, execute,
                    Path(scratch), stop,
                )
                try:
                    while not wait([work], timeout=REPLAY_HEARTBEAT_SECONDS).done:
                        post_receipt(client, f"{path}/heartbeat", lease)
                    work.result()
                finally:
                    stop.set()
        except (OSError, ValueError) as exc:
            reason = "failed"
            if isinstance(exc, ReplayCapabilityWithdrawn):
                reason = "withdrawn"
            elif (
                isinstance(exc, FirstRuntimeWithdrawn)
                and isinstance(assignment, FirstRunAssignment)
                and assignment.return_runtime
            ):
                reason = "runtime_lost"
            elif isinstance(exc, ScriptRuntimeUnavailable):
                reason = "unsupported"
            post_receipt(
                client,
                f"{path}/fail",
                {**lease, "reason": reason, "message": str(exc)[:500] or "设备脚本执行失败"},
            )
            return reason != "failed"
    return False


def _first_run_runtimes(*, include_packages: bool = False) -> dict:
    runtimes = {}
    for name in ("python", "r"):
        probe = probe_isolated_language(name)
        info = language_fingerprint(probe)
        if include_packages:
            versions = probe.package_versions
            info["package_versions"] = None if versions is None else dict(versions)
        runtimes[name] = info
    return runtimes


def probe_once(client: httpx.Client) -> bool:
    response = client.post("device-probes/claim")
    response.raise_for_status()
    job = response.json()["job"]
    if job is None:
        return False
    execute_probe(client, job)
    return True


def execute_probe(client: httpx.Client, job: dict) -> None:
    path = f"device-probes/{job['id']}"
    receipt = {"lease": job["lease"]}
    clear_probe_cache()
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(env_fingerprint)
        while not wait([work], timeout=30).done:
            client.post(f"{path}/heartbeat", json=receipt).raise_for_status()
        languages = _language_summary(work.result())
    post_receipt(client, f"{path}/result", {**receipt, "languages": languages})


def read_secret(prompt: str) -> str:
    if sys.stdin.isatty():
        return getpass.getpass(prompt)
    return sys.stdin.readline().rstrip("\r\n")


def _print_json(value: dict, *, indent: int | None = None) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=indent)
    stream = sys.stdout
    if not stream.isatty() and (buffer := getattr(stream, "buffer", None)) is not None:
        # JSON consumers read bytes; Windows redirected text can default to a local code page.
        buffer.write((text + "\n").encode("utf-8"))
    else:
        print(text, file=stream)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", help="API origin, e.g. https://model.example.org")
    parser.add_argument(
        "--ca-file", help="Additional trusted CA certificate(s) for the HTTPS API, in PEM format"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--pair", action="store_true", help="Exchange a one-time pairing code for a device token"
    )
    mode.add_argument("--once", action="store_true", help="Poll once and exit")
    mode.add_argument(
        "--prepare-task",
        type=Path,
        metavar="TASK.JSON",
        help="Pin a local Python/R/MATLAB script and its inputs",
    )
    mode.add_argument("--run-task", type=Path, metavar="TASK.JSON|ZIP", help="Run a local manifest or downloaded task ZIP")
    mode.add_argument("--pack-task", type=Path, metavar="TASK.JSON", help="Bundle a manifest and its pinned source files")
    mode.add_argument("--verify-task", type=Path, metavar="TASK.JSON|ZIP", help="Verify a result against its manifest or task ZIP")
    prepare = parser.add_argument_group("prepare a task (files are relative to the manifest directory)")
    prepare.add_argument("--script", metavar="NAME")
    prepare.add_argument("--input", action="append", metavar="NAME")
    prepare.add_argument("--expect", action="append", metavar="OUTPUT_NAME")
    prepare.add_argument("--timeout-seconds", type=int)
    prepare.add_argument("--cpu-seconds", type=int)
    prepare.add_argument("--memory-mib", type=int)
    parser.add_argument("--output", type=Path, metavar="NEW.ZIP", help="Write the local task result here")
    parser.add_argument("--result", type=Path, metavar="RESULT.ZIP", help="Local task result to verify")
    parser.add_argument(
        "--first-run-record", type=Path, metavar="JOB.JSON",
        help="Verify a first-run ZIP and result against the owner's downloaded job status",
    )
    parser.add_argument("--replay", action="store_true", help="Also rerun the original script and compare all declared outputs")
    mode.add_argument(
        "--doctor", action="store_true", help="Print this device's execution profile and exit"
    )
    parser.add_argument("--packages", action="store_true", help="Include measured package versions with --doctor")
    parser.add_argument(
        "--replay-programs",
        type=Path,
        metavar="DIR",
        help="Claim reproductions matching installed local sources installed in DIR",
    )
    parser.add_argument(
        "--isolated-first-runs", action="store_true",
        help="Claim first executions using measured, network-isolated Linux runtimes",
    )
    parser.add_argument(
        "--isolated-cuda-image", metavar="sha256:ID",
        help="Use a pinned local CUDA image for diagnostics, polling, local Python tasks or replay",
    )
    parser.add_argument("--isolated-cuda-device", metavar="INDEX|GPU-UUID")
    parser.add_argument(
        "--isolated",
        action="store_true",
        help="Run a local CPU task with filesystem and network isolation on Windows or Linux",
    )
    parser.add_argument(
        "--allow-network",
        action="store_true",
        help="Grant client network access for this local isolated CPU run or its replay",
    )
    args = parser.parse_args()
    if args.allow_network and not (
        (args.isolated and args.run_task) or (args.verify_task and args.replay)
    ):
        parser.error("--allow-network requires --run-task --isolated or --verify-task --replay")
    if args.isolated and (not args.run_task or args.isolated_cuda_image):
        parser.error("--isolated requires --run-task without a CUDA image")
    if args.isolated_cuda_image is not None and not (
        args.doctor or args.run_task or (args.verify_task and args.replay)
        or (args.api and not any((args.pair, args.prepare_task, args.pack_task, args.verify_task)))
    ):
        parser.error("--isolated-cuda-image requires polling, --doctor, --run-task or --verify-task --replay")
    if args.isolated_cuda_device is not None and args.isolated_cuda_image is None:
        parser.error("--isolated-cuda-device requires --isolated-cuda-image")
    cuda_device = "0" if args.isolated_cuda_device is None else args.isolated_cuda_device
    if args.replay_programs and (args.pair or args.prepare_task or args.pack_task or args.run_task or args.verify_task):
        parser.error("--replay-programs requires worker polling or --doctor")
    if args.isolated_first_runs and (
        args.pair or args.prepare_task or args.pack_task or args.run_task or args.verify_task
    ):
        parser.error("--isolated-first-runs requires worker polling or --doctor")
    if args.packages and not args.doctor:
        parser.error("--packages requires --doctor")
    if not args.prepare_task and any(value is not None for value in (
        args.script, args.input, args.expect, args.timeout_seconds, args.cpu_seconds, args.memory_mib,
    )):
        parser.error("task definition options require --prepare-task")
    if args.output and not (args.run_task or args.pack_task):
        parser.error("--output requires --run-task or --pack-task")
    if (args.result or args.replay) and not args.verify_task:
        parser.error("--result and --replay require --verify-task")
    if args.first_run_record and (not args.verify_task or args.replay):
        parser.error("--first-run-record requires --verify-task without --replay")
    if args.prepare_task or args.run_task or args.pack_task or args.verify_task:
        from .device_script import (
            bundle_task,
            execute_local_task,
            prepare_local_task,
            replay_local_result,
            verify_local_result,
            verify_recorded_first_run,
        )

        if args.api or args.ca_file:
            parser.error("local script task commands operate offline")
        try:
            if args.prepare_task:
                if not args.script or not args.expect:
                    parser.error("--prepare-task requires --script and at least one --expect")
                prepare_local_task(
                    args.prepare_task, args.script, args.input or [], args.expect,
                    timeout_seconds=60 if args.timeout_seconds is None else args.timeout_seconds,
                    cpu_seconds=args.cpu_seconds, memory_mib=args.memory_mib,
                )
                print(args.prepare_task)
            elif args.run_task or args.pack_task:
                if not args.output:
                    parser.error("--run-task and --pack-task require --output")
                if args.run_task:
                    execute_local_task(
                        args.run_task,
                        args.output,
                        cuda_image=args.isolated_cuda_image,
                        cuda_device=cuda_device,
                        isolated=args.isolated,
                        allow_network=args.allow_network,
                    )
                else:
                    bundle_task(args.pack_task, args.output)
                print(args.output)
            else:
                if not args.result:
                    parser.error("--verify-task requires --result")
                repeated = None
                record = None
                if args.first_run_record:
                    record, receipt = verify_recorded_first_run(
                        args.verify_task, args.result, args.first_run_record
                    )
                elif args.replay:
                    receipt, repeated = replay_local_result(
                        args.verify_task,
                        args.result,
                        cuda_image=args.isolated_cuda_image,
                        cuda_device=args.isolated_cuda_device,
                        allow_network=args.allow_network,
                    )
                else:
                    receipt = verify_local_result(args.verify_task, args.result)
                summary = {
                    "task_sha256": receipt.task_sha256,
                    "replayed": args.replay,
                    "device_reported_runtime": receipt.runtime_version,
                    "device_reported_system": receipt.system,
                    "device_reported_environment": (
                        receipt.environment.model_dump() if receipt.environment else None
                    ),
                    "outputs": [row.model_dump() for row in receipt.outputs],
                }
                if receipt.version in ("openmathmodel/script-result/v4", "openmathmodel/script-result/v5"):
                    summary["isolated_cuda"] = receipt.process_resources
                if receipt.version == "openmathmodel/script-result/v6":
                    summary["isolated_cpu"] = receipt.process_resources
                if record is not None:
                    summary["first_execution"] = {
                        **receipt.first_execution.model_dump(),
                        "registered_device_id": record.device_id,
                        "result_sha256": record.result_sha256,
                    }
                if repeated is not None:
                    summary["environment_comparison"] = receipt.compare_environment(repeated)
                _print_json(summary)
        except (OSError, ValueError) as exc:
            parser.exit(1, f"本地脚本任务失败：{exc}\n")
        return
    if args.doctor:
        profile = collect_profile()
        report = profile.model_dump()
        if args.isolated_cuda_image is not None:
            report["isolated_cuda_preflight"] = probe_isolated_cuda(args.isolated_cuda_image, cuda_device)
        if args.isolated_first_runs:
            report["first_run_isolation"] = ISOLATION_PROFILE
            report["isolated_runtimes"] = _first_run_runtimes(include_packages=args.packages)
        if args.replay_programs:
            try:
                report["replay_programs"] = [p.model_dump() for p in registered_programs(args.replay_programs)]
            except (OSError, ValueError) as exc:
                parser.exit(1, f"无法读取复算程序目录：{exc}\n")
        if args.packages:
            if hint := _cuda_setup_hint(profile):
                report["cuda_setup_hint"] = hint
            for name, info in report["languages"].items():
                versions = probe_language(LANGUAGE_SPECS[name]).package_versions
                info["package_versions"] = None if versions is None else dict(versions)
        _print_json(report, indent=2)
        return
    if not args.api:
        parser.error("--api is required to pair or claim jobs")
    url = urlsplit(args.api)
    if (
        not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
        or url.path not in ("", "/")
        or not (
            url.scheme == "https"
            or (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
        )
    ):
        parser.error("Supply an HTTPS API origin or a loopback HTTP origin")
    loopback = url.hostname in {"localhost", "127.0.0.1", "::1"}
    verify = True
    if args.ca_file:
        if url.scheme != "https":
            parser.error("--ca-file requires an HTTPS API origin")
        try:
            verify = ssl.create_default_context()
            verify.load_verify_locations(cafile=args.ca_file)
        except OSError as exc:
            parser.error(f"Cannot load the CA file: {exc}")
    with httpx.Client(
        base_url=args.api.rstrip("/") + "/api/v1/",
        timeout=15,
        trust_env=not loopback,
        verify=verify,
    ) as client:
        if args.pair:
            code = read_secret("Pairing code: ")
            if not code:
                parser.error("A pairing code is required")
            resp = client.post("executor-devices/activate", json={"code": code})
            resp.raise_for_status()
            print(resp.json()["token"])
            return
        token = os.getenv("OMM_DEVICE_TOKEN") or read_secret("Device token: ")
        if not token:
            parser.error("A device token is required")
        client.headers["Authorization"] = "Bearer " + token
        try:
            run_worker(
                client, once=args.once, replay_directory=args.replay_programs,
                isolated_first_runs=args.isolated_first_runs,
                isolated_cuda_image=args.isolated_cuda_image,
                isolated_cuda_device=cuda_device,
            )
        except (OSError, ValueError) as exc:
            parser.exit(1, f"设备执行器失败：{exc}\n")


def run_worker(
    client: httpx.Client, *, once: bool, replay_directory: Path | None = None,
    isolated_first_runs: bool = False,
    isolated_cuda_image: str | None = None, isolated_cuda_device: str = "0",
) -> None:
    if isolated_cuda_image is not None:
        validate_cuda_target(isolated_cuda_image, isolated_cuda_device)
    unified, experiment_first = True, True
    refresh_at = 0.0
    cuda_check = None
    cuda_refresh_at = 0.0
    while True:
        try:
            if time.monotonic() >= refresh_at:
                clear_probe_cache()
                prune(cache_root())
                profile = collect_profile()
                isolated = {}
                if isolated_first_runs:
                    for name, info in _first_run_runtimes().items():
                        if info["available"]:
                            isolated[name] = {
                                field: info[field] for field in ("available", "version", "deps_hash")
                            }
                programs = []
                if replay_directory:
                    try:
                        programs = registered_programs(replay_directory)
                    except (OSError, ValueError) as exc:
                        if once:
                            raise
                        logging.warning("暂停领取复算任务，无法读取本机程序目录：%s", exc)
                refresh_at = time.monotonic() + 300
            if unified:
                if isolated_cuda_image is not None and time.monotonic() >= cuda_refresh_at:
                    measured = probe_isolated_cuda(isolated_cuda_image, isolated_cuda_device)
                    cuda_check = {
                        "image": isolated_cuda_image, "device": isolated_cuda_device,
                        "checked_at": int(time.time()),
                        "cuda": measured["cuda"] if measured["available"] else None,
                    }
                    if not measured["available"]:
                        logging.warning("隔离 GPU 自检未通过：%s", measured["reason"])
                    cuda_refresh_at = time.monotonic() + 300
                wait_seconds = 0 if once else 20
                response = client.post(
                    "executor-devices/self/claim",
                    json={
                        # Older servers strictly validate the nested profile and ignore new
                        # top-level claim capabilities. Only new ones opt in on assignment.
                        "profile": profile.model_dump(exclude={"cuda"}),
                        **({"native_cuda": profile.cuda.model_dump()} if profile.cuda else {}),
                        "multi_output": True,
                        "chunked_rows": True,
                        "chunked_outputs": True,
                        "execution_events": True,
                        "first_run_probe": {"enabled": isolated_first_runs},
                        **(
                            {"isolated_cuda_first_runs": True}
                            if isolated_first_runs and cuda_check and profile.os.lower() == "linux"
                            else {}
                        ),
                        **(
                            {"isolated_cuda_preflight": cuda_check}
                            if cuda_check is not None
                            else {}
                        ),
                        **(
                            {
                                "first_run_isolation": ISOLATION_PROFILE,
                                "isolated_runtimes": isolated,
                                "harness_first_runs": True,
                            }
                            if isolated_first_runs
                            else {}
                        ),
                        **(
                            {"replay_programs": [p.model_dump() for p in programs]}
                            if programs
                            else {}
                        ),
                        "wait_seconds": wait_seconds,
                    },
                    timeout=wait_seconds + 15,
                )
                if response.status_code in (404, 405):
                    unified = False
                else:
                    response.raise_for_status()
                    job = response.json()["job"]
                    if job and job["kind"] == "probe":
                        execute_probe(client, job)
                        refresh_at = 0.0
                    elif job and job["kind"] == "experiment":
                        execute_experiment(client, job)
                    elif job and job["kind"] == "replay" and replay_directory:
                        if execute_replay(
                            client, ReplayAssignment.model_validate(job), replay_directory
                        ):
                            refresh_at = 0.0
                    elif job and job["kind"] == "first_run":
                        assignment = FirstRunAssignment.model_validate(job)
                        if target := assignment.cuda_target:
                            if not (
                                isolated_first_runs
                                and cuda_check
                                and cuda_check["cuda"]
                                and (target.image, target.device)
                                == (isolated_cuda_image, isolated_cuda_device)
                            ):
                                raise ValueError("服务器派发了设备未授权的 GPU 镜像或显卡")
                        elif assignment.language not in isolated:
                            raise ValueError("服务器派发了设备未声明隔离能力的脚本任务")
                        if _execute_first_job(client, assignment):
                            refresh_at = cuda_refresh_at = 0.0
                    elif job:
                        raise ValueError("未知设备作业类型")
                    if once:
                        return
                    continue
            if experiment_first:
                worked = experiment_once(client, profile) or probe_once(client)
            else:
                worked = probe_once(client) or experiment_once(client, profile)
            if worked:
                experiment_first = not experiment_first
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            lost_lease = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 409
            if once or not (lost_lease or transient(exc)):
                raise
            logging.warning("Device poll interrupted (%s), retrying", type(exc).__name__)
            worked = False
        if once:
            return
        if not worked:
            time.sleep(3)


if __name__ == "__main__":
    main()
