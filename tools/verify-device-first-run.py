"""Exercise isolated first execution in an unpacked release using its worker Python."""

import argparse
import hashlib
import json
import sys
import tempfile
import uuid
from pathlib import Path
from zipfile import ZipFile

DATA = b"value\n17\n25\n"
EXPECTED = b"total\n42\n"
INPUT = "data/values.csv"
OUTPUT = "results/metrics.csv"

PYTHON = """\
import errno
import socket
from pathlib import Path

if Path(MARKER).exists():
    raise RuntimeError("host marker visible")
values = Path(INPUT_PATH)
with values.open("rb") as stream:
    total = sum(int(line) for line in stream.readlines()[1:])
try:
    with values.open("ab"):
        pass
except OSError as error:
    if error.errno not in (errno.EROFS, errno.EACCES, errno.EPERM):
        raise
else:
    raise RuntimeError("input writable")
try:
    with socket.socket():
        pass
except PermissionError:
    pass
else:
    raise RuntimeError("socket creation permitted")
Path("private-note.txt").write_text("scratch only")
PUBLISH_RESULT
"""

R = """\
options(timeout = 1)
stopifnot(!file.exists(MARKER))
values <- as.integer(readLines(INPUT_PATH)[-1])
denied <- function(open_connection) {
    con <- tryCatch(suppressWarnings(open_connection()), error = function(e) NULL)
    if (!is.null(con)) {
        close(con)
        stop("operation should have been denied")
    }
}
denied(function() file(INPUT_PATH, "ab"))
denied(function() serverSocket(0L))
writeLines("scratch only", "private-note.txt")
PUBLISH_RESULT
"""


def check(language: str, version: int, work: Path, marker: Path, expect_unavailable: bool) -> dict:
    from omm_agent_tools.device_isolation import ISOLATION_PROFILE, probe_isolated_language
    from omm_device.device_script import (
        PinnedFile,
        ScriptRuntimeUnavailable,
        ScriptTask,
        bundle_task,
        execute_first_run,
        inspect_first_run,
        prepare_local_task,
        verify_first_run,
    )
    from omm_device.device_types import FirstRunAssignment

    script, source = ("experiment.py", PYTHON) if language == "python" else ("experiment.R", R)
    input_name = INPUT if version == 1 else "cleaned/values.csv"
    target = work / input_name
    target.parent.mkdir(parents=True)
    target.write_bytes(DATA)
    publish = {
        ("python", 1): 'Path("results/metrics.csv").write_bytes(f"total\\n{total}\\n".encode())',
        (
            "r",
            1,
        ): 'writeBin(charToRaw(sprintf("total\\n%d\\n", sum(values))), "results/metrics.csv")',
        ("python", 2): """print('OMM_METRICS_JSON: {"total":%d}' % total)""",
        ("r", 2): """cat(sprintf('OMM_METRICS_JSON: {"total":%d}\\n', sum(values)))""",
    }
    source = (
        source.replace("MARKER", json.dumps(str(marker)))
        .replace("INPUT_PATH", json.dumps(input_name))
        .replace("PUBLISH_RESULT", publish[(language, version)])
    )
    (work / script).write_text(source, encoding="utf8")
    manifest, archive, result = work / "task.json", work / "task.zip", work / "result.zip"
    timeout = 120 if language == "r" else 30
    if version == 1:
        prepare_local_task(manifest, script, [input_name], [OUTPUT], timeout_seconds=timeout)
    else:
        # Harness pins each invocation independently, including metric-only calculations.
        task = ScriptTask(
            version="openmathmodel/script-task/v2",
            invocation_id=uuid.uuid4().hex,
            language=language,
            script=PinnedFile(
                name=script, sha256=hashlib.sha256((work / script).read_bytes()).hexdigest()
            ),
            inputs=[PinnedFile(name=input_name, sha256=hashlib.sha256(DATA).hexdigest())],
            outputs=[],
            timeout_seconds=timeout,
        )
        manifest.write_text(task.model_dump_json(), encoding="utf8")
    bundle_task(manifest, archive)
    task, digest = inspect_first_run(archive)
    if digest != hashlib.sha256(manifest.read_bytes()).hexdigest() or (
        task.script.sha256 != hashlib.sha256((work / script).read_bytes()).hexdigest()
        or task.inputs[0].sha256 != hashlib.sha256(DATA).hexdigest()
    ):
        raise ValueError("Release did not pin the original task, script and inputs")
    assignment = FirstRunAssignment(
        kind="first_run",
        id=f"job_{language}_v{version}",
        run_id="run_release",
        lease="test_lease",
        language=language,
        code_sha256=task.script.sha256,
        task_sha256=digest,
        isolation=ISOLATION_PROFILE,
    )
    probe = probe_isolated_language(language)
    if expect_unavailable:
        if probe.available:
            raise ValueError("Host advertised an unexpected isolated capability")
        try:
            execute_first_run(archive, result, assignment, lambda: False)
        except ScriptRuntimeUnavailable:
            if not result.exists():
                return {
                    "language": language,
                    "task_version": version,
                    "available": False,
                    "reason": probe.detail,
                }
        raise ValueError(
            "Unsupported device must refuse the assignment without publishing a result"
        )
    if not probe.available:
        raise ValueError(f"{language} isolated capability unavailable: {probe.detail}")
    execute_first_run(archive, result, assignment, lambda: False)
    receipt = verify_first_run(archive, result, job_id=assignment.id, run_id=assignment.run_id)
    with ZipFile(result) as package:
        if set(package.namelist()) != {"receipt.json", *task.outputs}:
            raise ValueError("The published ZIP does not match the declared result")
        if version == 1:
            if (
                package.read(OUTPUT) != EXPECTED
                or receipt.outputs[0].sha256 != hashlib.sha256(EXPECTED).hexdigest()
            ):
                raise ValueError("The declared result table does not match its input")
            evidence = {"output_sha256": receipt.outputs[0].sha256}
        else:
            if receipt.outputs or receipt.stdout.strip() != 'OMM_METRICS_JSON: {"total":42}':
                raise ValueError(
                    "Metrics-only invocation did not return the declared stdout result"
                )
            evidence = {"stdout_metrics": {"total": 42}, "output_files": 0}
    if (
        receipt.version != "openmathmodel/script-result/v3"
        or receipt.task_sha256 != digest
        or receipt.task.invocation_id != task.invocation_id
        or receipt.runtime_version != probe.version
        or target.read_bytes() != DATA
        or (work / "private-note.txt").exists()
        or marker.read_bytes() != b"outside the task"
    ):
        raise ValueError("Receipt, output digest or workspace isolation check failed")
    return {
        "language": language,
        "task_version": version,
        "input": input_name,
        "runtime": probe.version,
        "isolation": receipt.first_execution.isolation,
        "task_sha256": digest,
        **evidence,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installation", type=Path, help="Unpacked device distribution")
    parser.add_argument("--language", choices=["python", "r"], action="append")
    parser.add_argument(
        "--expect-unavailable", action="store_true", help="Verify refusal on an unsupported device"
    )
    args = parser.parse_args()
    try:
        install = args.installation.resolve(strict=True)
        # Load the same worker and runtime sources that were shipped, including the guest program.
        paths = [
            install / "device.pyz",
            *(install / "agents" / x / "src" for x in ("tools", "core")),
        ]
        sys.path[:0] = [str(path.resolve(strict=True)) for path in paths]
        with tempfile.TemporaryDirectory(prefix="omm-first-run-") as scratch:
            root = Path(scratch)
            marker = root / "private-marker"
            marker.write_bytes(b"outside the task")
            records = [
                check(lang, version, root / lang / str(version), marker, args.expect_unavailable)
                for lang in dict.fromkeys(args.language or ["python", "r"])
                for version in (1, 2)
            ]
        print(json.dumps(records, indent=2, ensure_ascii=True))
    except (ImportError, OSError, ValueError) as exc:
        parser.exit(1, f"Device first execution check failed: {exc}\n")


if __name__ == "__main__":
    main()
