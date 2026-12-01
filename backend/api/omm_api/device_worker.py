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
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from omm_agent_tools.runners import clear_probe_cache
from omm_agent_tools.sandbox_tools import env_fingerprint

from .device_experiment import SPEC, DeviceTaskManifest, run_experiment
from .device_output_cache import OutputSnapshot, cache_root, prune
from .device_reproduction import CHUNK_BYTES, metrics_csv, row_details, view_outputs
from .device_types import ExecutorProfile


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
    return ExecutorProfile(
        methods=["csv-completeness-v1", "linear-regression-v1", "csv-views-v1"],
        languages=_language_summary(env_fingerprint()),
        os=platform.system(),
        architecture=platform.machine(),
        worker_python=platform.python_version(),
        logical_cpus=os.cpu_count(),
        physical_memory_mib=_physical_memory_mib(),
    )


def experiment_once(client: httpx.Client, profile: ExecutorProfile | None = None) -> bool:
    response = client.post(
        "device-experiments/claim", json=(profile or collect_profile()).model_dump()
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
    mode.add_argument("--prepare-task", type=Path, metavar="TASK.JSON", help="Pin a local Python/R script and its inputs")
    mode.add_argument("--run-task", type=Path, metavar="TASK.JSON", help="Run a local pinned Python/R task")
    mode.add_argument("--pack-task", type=Path, metavar="TASK.JSON", help="Bundle a manifest and its pinned source files")
    mode.add_argument("--verify-task", type=Path, metavar="TASK.JSON", help="Verify an existing local result against this task")
    prepare = parser.add_argument_group("prepare a task (files are relative to the manifest directory)")
    prepare.add_argument("--script", metavar="NAME")
    prepare.add_argument("--input", action="append", metavar="NAME")
    prepare.add_argument("--expect", action="append", metavar="OUTPUT_NAME")
    prepare.add_argument("--timeout-seconds", type=int)
    prepare.add_argument("--cpu-seconds", type=int)
    prepare.add_argument("--memory-mib", type=int)
    parser.add_argument("--output", type=Path, metavar="NEW.ZIP", help="Write the local task result here")
    parser.add_argument("--result", type=Path, metavar="RESULT.ZIP", help="Local task result to verify")
    parser.add_argument("--replay", action="store_true", help="Also rerun the original script and compare all declared outputs")
    mode.add_argument(
        "--doctor", action="store_true", help="Print this device's execution profile and exit"
    )
    args = parser.parse_args()
    if not args.prepare_task and any(value is not None for value in (
        args.script, args.input, args.expect, args.timeout_seconds, args.cpu_seconds, args.memory_mib,
    )):
        parser.error("task definition options require --prepare-task")
    if args.output and not (args.run_task or args.pack_task):
        parser.error("--output requires --run-task or --pack-task")
    if (args.result or args.replay) and not args.verify_task:
        parser.error("--result and --replay require --verify-task")
    if args.prepare_task or args.run_task or args.pack_task or args.verify_task:
        from .device_script import bundle_task, execute_local_task, prepare_local_task, verify_local_result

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
                    execute_local_task(args.run_task, args.output)
                else:
                    bundle_task(args.pack_task, args.output)
                print(args.output)
            else:
                if not args.result:
                    parser.error("--verify-task requires --result")
                receipt = verify_local_result(args.verify_task, args.result, replay=args.replay)
                print(json.dumps({"task_sha256": receipt.task_sha256, "replayed": args.replay,
                                  "outputs": [row.model_dump() for row in receipt.outputs]},
                                 ensure_ascii=False))
        except (OSError, ValueError) as exc:
            parser.exit(1, f"本地脚本任务失败：{exc}\n")
        return
    if args.doctor:
        print(json.dumps(collect_profile().model_dump(), ensure_ascii=False, indent=2))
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
        run_worker(client, once=args.once)


def run_worker(client: httpx.Client, *, once: bool) -> None:
    unified, experiment_first = True, True
    refresh_at = 0.0
    while True:
        try:
            if time.monotonic() >= refresh_at:
                clear_probe_cache()
                prune(cache_root())
                profile = collect_profile()
                refresh_at = time.monotonic() + 300
            if unified:
                wait_seconds = 0 if once else 20
                response = client.post(
                    "executor-devices/self/claim",
                    json={
                        "profile": profile.model_dump(),
                        "multi_output": True,
                        "chunked_rows": True,
                        "chunked_outputs": True,
                        "execution_events": True,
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
