"""Verify a native or isolated CUDA experiment using an unpacked device release."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import uuid
from pathlib import Path
from zipfile import BadZipFile, ZipFile

OUTPUT = "results/total.csv"
EXPECTED = b"total\n42\n"
MODEL = """\
from pathlib import Path
import torch

values = [int(row) for row in Path("data/values.csv").read_text().splitlines()[1:]]
total = torch.tensor(values, device="cuda", dtype=torch.int64).sum()
if not total.is_cuda:
    raise RuntimeError("Expected a CUDA tensor")
torch.cuda.synchronize()
Path("results").mkdir(exist_ok=True)
Path("results/total.csv").write_bytes(f"total\\n{total.item()}\\n".encode("ascii"))
"""


def registered_replay(worker: str) -> None:
    """Run in the release's CUDA interpreter, using the same handler as the polling worker."""
    sys.path.insert(0, worker)
    from omm_device.device_script import execute_registered_replay
    from omm_device.device_types import ReplayAssignment

    assignment = ReplayAssignment.model_validate_json(Path("assignment.json").read_bytes())
    execute_registered_replay(
        Path("sources.zip"), Path("registered.zip"), assignment, Path("programs"), lambda: False
    )


def harness_cuda_check(worker: str, image: str, device: str) -> dict:
    """Exercise two distinct v5 assignments, using the handler shipped in this release."""
    sys.path.insert(0, worker)
    from omm_device.device_script import (
        ScriptTask,
        bundle_task,
        execute_first_run,
        inspect_first_run,
        verify_first_run,
    )
    from omm_device.device_types import FirstRunAssignment, IsolatedCudaTarget

    base = ScriptTask.model_validate_json(Path("task.json").read_bytes())
    target = IsolatedCudaTarget(image=image, device=device)
    receipts = []
    jobs = {}
    for role in ("adopted", "review"):
        manifest, bundle, archive = (
            Path(f"{role}-{name}") for name in ("task.json", "task.zip", "result.zip")
        )
        task = base.model_copy(
            update={
                "version": "openmathmodel/script-task/v2",
                "invocation_id": uuid.uuid4().hex,
                "requires_cuda": True,
            }
        )
        manifest.write_bytes(task.model_dump_json().encode())
        bundle_task(manifest, bundle)
        _, digest = inspect_first_run(bundle)
        assignment = FirstRunAssignment(
            kind="first_run",
            id=f"release_{role}",
            run_id="run_release_cuda",
            lease="local_release_check",
            language="python",
            task_sha256=digest,
            code_sha256=task.script.sha256,
            isolation="linux-podman-cdi-v1",
            cuda_target=target,
        )
        execute_first_run(bundle, archive, assignment, lambda: False)
        receipt = verify_first_run(
            bundle, archive, job_id=assignment.id, run_id=assignment.run_id, cuda_target=target
        )
        with ZipFile(archive) as result:
            if (
                receipt.version != "openmathmodel/script-result/v5"
                or result.read(OUTPUT) != EXPECTED
            ):
                raise ValueError("Packaged Harness GPU execution did not return the expected sum")
        receipts.append(receipt)
        jobs[role] = {
            "job_id": assignment.id,
            "invocation_id": task.invocation_id,
            "task_sha256": digest,
            "result_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        }
    first, review = receipts
    comparison = first.compare_environment(review)
    if (
        first.task.invocation_id == review.task.invocation_id
        or review.task.model_copy(update={"invocation_id": first.task.invocation_id}) != first.task
        or first.outputs != review.outputs
        or not comparison["cuda_matches"]
        or comparison["package_version_changes"] != {}
    ):
        raise ValueError(
            "Cold Harness review did not reproduce the original GPU environment and outputs"
        )
    return {
        "execution": "local_packaged_harness_assignments",
        "receipt_version": first.version,
        "worker_sha256": hashlib.sha256(Path(worker).read_bytes()).hexdigest(),
        "target": target.model_dump(),
        "jobs": jobs,
        "environment": first.environment.model_dump(),
        "outputs": [row.model_dump() for row in first.outputs],
        "total": 42,
        "replay_comparison": comparison,
    }


def check(
    install: Path, work: Path, offline: bool, image: str | None = None, device: str = "0",
    *, harness_first_run: bool = False,
) -> dict:
    launcher = [install / "device.cmd"] if os.name == "nt" else ["sh", install / "device.sh"]
    env = {**os.environ, "OMM_DEVICE_SCIENCE": "0" if image else "cuda", "PYTHONUTF8": "1"}
    if offline:
        env["UV_OFFLINE"] = "1"

    def run(command: list) -> bytes:
        return subprocess.run(
            command,
            cwd=work,
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            timeout=1800,
        ).stdout

    (work / "data").mkdir()
    (work / "data/values.csv").write_bytes(b"value\n17\n25\n")
    model = work / "experiment.py"
    model.write_bytes(MODEL.encode())
    run(
        [
            *launcher,
            "--prepare-task",
            "task.json",
            "--script",
            model.name,
            "--input",
            "data/values.csv",
            "--expect",
            OUTPUT,
            "--timeout-seconds",
            "180",
        ]
    )
    manifest = work / "task.json"
    env["UV_OFFLINE"] = "1"
    if harness_first_run:
        if image is None:
            raise ValueError("The Harness GPU check needs a pinned local image")
        python = install / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        return json.loads(run([
            python, "-I", "-c",
            "import json, runpy, sys\n"
            "check = runpy.run_path(sys.argv[1])['harness_cuda_check']\n"
            "print(json.dumps(check(*sys.argv[2:])))",
            Path(__file__).resolve(), install / "device.pyz", image, device,
        ]))
    if image is not None:
        target = ["--isolated-cuda-image", image, "--isolated-cuda-device", device]
        run([*launcher, "--pack-task", "task.json", "--output", "sources.zip"])
        run([*launcher, "--run-task", "sources.zip", "--output", "result.zip", *target])
        verified = json.loads(
            run(
                [
                    *launcher,
                    "--verify-task",
                    "sources.zip",
                    "--result",
                    "result.zip",
                    "--replay",
                    *target,
                ]
            )
        )
        with ZipFile(work / "result.zip") as result:
            receipt = json.loads(result.read("receipt.json"))
            if (
                set(result.namelist()) != {OUTPUT, "receipt.json"}
                or result.read(OUTPUT) != EXPECTED
            ):
                raise ValueError("Isolated experiment did not produce the expected GPU sum")
        policy = verified["isolated_cuda"]
        if (
            receipt["version"] != "openmathmodel/script-result/v4"
            or receipt["task_sha256"] != hashlib.sha256(manifest.read_bytes()).hexdigest()
            or policy != receipt["process_resources"]
            or policy["image"] != image
            or policy["device"] != device
            or not verified["replayed"]
            or verified["environment_comparison"]["cuda_matches"] is not True
        ):
            raise ValueError("First run and replay did not confirm the chosen isolated CUDA target")
        return {
            "total": 42,
            "receipt": receipt,
            "replay_comparison": verified["environment_comparison"],
        }

    (work / "programs").mkdir()
    shutil.copyfile(model, work / "programs/experiment.py")
    code_digest = hashlib.sha256(model.read_bytes()).hexdigest()
    doctor = json.loads(run([*launcher, "--doctor", "--packages", "--replay-programs", "programs"]))
    cuda = doctor.get("cuda")
    if not cuda:
        raise ValueError(
            doctor.get("cuda_setup_hint") or "Device did not complete the CUDA tensor probe"
        )
    if doctor.get("replay_programs") != [{"language": "python", "code_sha256": code_digest}]:
        raise ValueError("Device did not register the exact CUDA experiment source")
    with (install / "uv.lock").open("rb") as lock:
        pinned = {p["version"] for p in tomllib.load(lock)["package"] if p["name"] == "torch"}
    if cuda.get("torch_version") not in pinned:
        raise ValueError("CUDA probe's PyTorch version does not match the release lock")

    task = json.loads(manifest.read_bytes())
    output_digest = hashlib.sha256(EXPECTED).hexdigest()
    stage = {
        "run_id": "run_cuda_check",
        "stage_output_id": "stage_cuda_check",
        "stage_version": 1,
        "lane_id": None,
    }
    task["origin"] = {
        **stage,
        "code_artifact_id": "code_cuda_check",
        "outputs": {OUTPUT: {"artifact_id": "result_cuda_check", "sha256": output_digest}},
    }
    manifest.write_bytes(json.dumps(task, ensure_ascii=False).encode())
    task_digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    run([*launcher, "--pack-task", "task.json", "--output", "sources.zip"])
    run([*launcher, "--run-task", "sources.zip", "--output", "local.zip"])
    verified = json.loads(
        run([*launcher, "--verify-task", "sources.zip", "--result", "local.zip", "--replay"])
    )
    if (
        verified.get("replayed") is not True
        or verified.get("environment_comparison", {}).get("cuda_matches") is not True
    ):
        raise ValueError("Cold replay did not reproduce the same CUDA environment")

    assignment = {
        **stage,
        "kind": "replay",
        "id": "job_cuda_check",
        "lease": "local-acceptance",
        "language": "python",
        "code_sha256": code_digest,
        "cuda_evidence": True,
        "requires_cuda": True,
    }
    (work / "assignment.json").write_text(json.dumps(assignment), encoding="utf-8")
    python = install / ".venv-cuda" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    run(
        [
            python,
            "-I",
            "-c",
            "import runpy,sys; runpy.run_path(sys.argv[1])['registered_replay'](sys.argv[2])",
            Path(__file__).resolve(),
            install / "device.pyz",
        ]
    )

    receipts = {}
    for name in ("local", "registered"):
        with ZipFile(work / f"{name}.zip") as package:
            if (
                set(package.namelist()) != {"receipt.json", OUTPUT}
                or package.read(OUTPUT) != EXPECTED
            ):
                raise ValueError(f"{name} result does not contain the expected GPU sum")
            receipt = json.loads(package.read("receipt.json"))
        if (
            receipt["task_sha256"] != task_digest
            or receipt["environment"].get("cuda") != cuda
            or receipt["outputs"]
            != [{"name": OUTPUT, "size_bytes": len(EXPECTED), "sha256": output_digest}]
        ):
            raise ValueError(
                f"{name} receipt does not bind the task, output and observed CUDA device"
            )
        receipts[name] = receipt
    return {
        "cuda": cuda,
        "total": 42,
        "replay_comparison": verified["environment_comparison"],
        "receipts": receipts,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installation", type=Path, help="Trusted unpacked native device release")
    parser.add_argument("--offline", action="store_true", help="Use the local uv cache for setup")
    parser.add_argument("--report", type=Path, help="Save the verified JSON report")
    parser.add_argument(
        "--isolated-cuda-image",
        help="Verify container first run and cold replay using this local image ID",
    )
    parser.add_argument("--isolated-cuda-device", help="One CDI device index or GPU UUID")
    parser.add_argument(
        "--harness-first-run", action="store_true",
        help="Exercise two isolated Harness v5 assignments and compare their declared outputs",
    )
    args = parser.parse_args()
    if args.isolated_cuda_device is not None and args.isolated_cuda_image is None:
        parser.error("--isolated-cuda-device requires --isolated-cuda-image")
    if args.harness_first_run and args.isolated_cuda_image is None:
        parser.error("--harness-first-run requires --isolated-cuda-image")
    try:
        with tempfile.TemporaryDirectory(prefix="omm-cuda-check-") as scratch:
            report = check(
                args.installation.resolve(strict=True),
                Path(scratch),
                args.offline,
                args.isolated_cuda_image,
                args.isolated_cuda_device or "0",
                harness_first_run=args.harness_first_run,
            )
        output = json.dumps(report, indent=2, ensure_ascii=False)
        if args.report:
            args.report.write_text(output + "\n", encoding="utf-8")
        print(output)
    except (KeyError, OSError, ValueError, BadZipFile, subprocess.SubprocessError) as error:
        parser.exit(1, f"Device CUDA check failed: {error}\n")


if __name__ == "__main__":
    main()
