"""Create a fixed-fixture handoff, receive it, and verify the returned evidence."""

import argparse
import hashlib
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile

INPUT = "data/values.csv"
OUTPUT = "results/total.csv"
ROWS = b"value\n17\n25\n"
EXPECTED = b"total\n42\n"
# Handoff and return files each contain two small members.
LIMIT = 256 * 1024
SOURCE_FILES = {"task.json", "experiment.py", INPUT}
SCRIPTS = {
    "python": "from pathlib import Path\n"
    "values = Path('data/values.csv').read_text('ascii').splitlines()[1:]\n"
    "total = sum(int(value) for value in values)\n",
    "cuda": "from pathlib import Path\n"
    "import torch\n"
    "values = Path('data/values.csv').read_text('ascii').splitlines()[1:]\n"
    "total_tensor = torch.tensor(list(map(int, values)), device='cuda', dtype=torch.int64).sum()\n"
    "assert total_tensor.is_cuda\n"
    "total = total_tensor.item()\n",
}
WRITE_RESULT = (
    "Path('results').mkdir(exist_ok=True)\n"
    "Path('results/total.csv').write_bytes(f'total\\n{total}\\n'.encode('ascii'))\n"
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_small(path: Path) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("Acceptance archive exceeds its size limit")
    return data


def members(raw: bytes, names: set[str]) -> dict[str, bytes]:
    with ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries) != len(names) or set(archive.namelist()) != names:
            raise ValueError("Unexpected or duplicate acceptance archive members")
        if sum(row.file_size for row in entries) > LIMIT or any(
            row.compress_type not in {ZIP_STORED, ZIP_DEFLATED} or row.flag_bits & 1
            for row in entries
        ):
            raise ValueError("Unsupported acceptance archive encoding or size")
        return {name: archive.read(name) for name in names}


def publish(target: Path, files: dict[str, bytes]) -> None:
    if target.suffix.lower() != ".zip":
        raise ValueError("Choose a .zip destination")
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        pending = Path(tmp.name)
    try:
        with ZipFile(pending, "w", compression=ZIP_DEFLATED) as archive:
            for name, data in files.items():
                archive.writestr(name, data)
        if os.name == "nt":
            pending.rename(target)
        else:
            os.link(pending, target)
    finally:
        pending.unlink(missing_ok=True)


def validate_native_result(raw: bytes) -> None:
    files = members(raw, {"receipt.json", OUTPUT})
    receipt = json.loads(files["receipt.json"])
    if (
        files[OUTPUT] != EXPECTED
        or not isinstance(receipt, dict)
        or receipt.get("first_execution") is not None
        or receipt.get("version")
        not in {"openmathmodel/script-result/v1", "openmathmodel/script-result/v2"}
    ):
        raise ValueError("Expected the native fixture's output and receipt")


def check_summary(recorded, verified: dict, replayed: bool) -> None:
    if not isinstance(recorded, dict) or recorded.get("replayed") is not replayed:
        raise ValueError("Missing or inconsistent execution summary")
    for key in ("task_sha256", "outputs", "device_reported_runtime", "device_reported_system"):
        if recorded.get(key) != verified[key]:
            raise ValueError(f"Execution summary differs from its receipt: {key}")

    # Older releases omitted optional environment observations that are now serialized as null.
    def observations(summary):
        values = summary.get("device_reported_environment")
        if values is None:
            return None
        if not isinstance(values, dict):
            raise ValueError("Invalid execution environment summary")
        return {key: value for key, value in values.items() if value is not None}

    if observations(recorded) != observations(verified):
        raise ValueError("Execution environment differs from its receipt")


def run_check(args, work: Path) -> dict:
    install = args.installation.resolve(strict=True)
    launcher = [install / "device.cmd"] if os.name == "nt" else ["sh", install / "device.sh"]
    if args.python:
        launcher = [args.python.absolute(), "-I", install / "device.pyz"]
    env = dict(os.environ)
    if args.offline:
        env["UV_OFFLINE"] = "1"
    if args.fixture == "cuda" and args.command != "verify-return":
        env["OMM_DEVICE_SCIENCE"] = "cuda"
    destination = args.handoff if args.command == "create" else getattr(args, "output", None)
    if destination is not None and destination.exists():
        raise FileExistsError(f"Choose a new destination; {destination} already exists")

    def invoke(*flags):
        return subprocess.run(
            [*launcher, *flags], cwd=work, env=env, stdout=subprocess.PIPE, check=True, timeout=1800
        ).stdout

    def verified(result_name: str) -> dict:
        result = json.loads(invoke("--verify-task", "sources.zip", "--result", result_name))
        if result.get("outputs") != [
            {"name": OUTPUT, "size_bytes": len(EXPECTED), "sha256": sha(EXPECTED)}
        ]:
            raise ValueError("The result does not contain the fixed fixture's expected total")
        if args.fixture == "cuda" and not (result.get("device_reported_environment") or {}).get(
            "cuda"
        ):
            raise ValueError("The CUDA fixture requires measured CUDA evidence in its receipt")
        return result

    (work / "data").mkdir()
    (work / INPUT).write_bytes(ROWS)
    (work / "experiment.py").write_bytes((SCRIPTS[args.fixture] + WRITE_RESULT).encode())
    invoke(
        "--prepare-task",
        "task.json",
        "--script",
        "experiment.py",
        "--input",
        INPUT,
        "--expect",
        OUTPUT,
        "--timeout-seconds",
        "180",
    )
    env["UV_OFFLINE"] = "1"
    invoke("--pack-task", "task.json", "--output", "sources.zip")
    source = read_small(work / "sources.zip")
    if args.command == "create":
        invoke("--run-task", "sources.zip", "--output", "original.zip")
        sender = verified("original.zip")
        publish(
            args.handoff, {"sources.zip": source, "original.zip": read_small(work / "original.zip")}
        )
        return {
            "fixture": args.fixture,
            "task_sha256": sender["task_sha256"],
            "outputs": sender["outputs"],
        }

    transfer = read_small(args.handoff)
    contents = members(transfer, {"sources.zip", "original.zip"})
    # Compare uncompressed files, including every manifest field, across ZIP encoders.
    # Only the independently generated, local source bundle is passed to --run-task.
    if members(contents["sources.zip"], SOURCE_FILES) != members(source, SOURCE_FILES):
        raise ValueError("Transferred source, input or manifest differs from the trusted fixture")
    validate_native_result(contents["original.zip"])
    (work / "original.zip").write_bytes(contents["original.zip"])
    sender = verified("original.zip")
    if args.command == "verify-return":
        evidence = members(read_small(args.returned), {"comparison.json", "receiver.zip"})
        validate_native_result(evidence["receiver.zip"])
        (work / "receiver.zip").write_bytes(evidence["receiver.zip"])
        receiver = verified("receiver.zip")
        report = json.loads(evidence["comparison.json"])
        binding = {
            "fixture": args.fixture,
            "task_sha256": sender["task_sha256"],
            "handoff_sha256": sha(transfer),
            "original_result_sha256": sha(contents["original.zip"]),
            "receiver_result_sha256": sha(evidence["receiver.zip"]),
        }
        if (
            receiver["task_sha256"] != sender["task_sha256"]
            or not isinstance(report, dict)
            or report.get("outputs_match") is not True
            or any(report.get(key) != value for key, value in binding.items())
        ):
            raise ValueError("Returned evidence does not match the original handoff and results")
        check_summary(report.get("sender"), sender, False)
        check_summary(report.get("receiver"), receiver, False)
        # The bundled replay summary describes the original receipt. Only the two
        # archived executions can be independently verified by the sender.
        check_summary(report.get("cold_replay"), sender, True)
        return {
            **binding,
            "outputs_match": True,
            "sender": sender,
            "receiver": receiver,
            "receiver_reported_cold_replay": True,
        }
    invoke("--run-task", "sources.zip", "--output", "receiver.zip")
    receiver = verified("receiver.zip")
    if receiver["task_sha256"] != sender["task_sha256"] or receiver["outputs"] != sender["outputs"]:
        raise ValueError("Receiver did not reproduce the sender's task and outputs")
    # The CLI's independent cold replay yields its own measured environment comparison.
    # The separately verified receiver.zip preserves the receiver's actual returned bytes.
    cold = json.loads(
        invoke("--verify-task", "sources.zip", "--result", "original.zip", "--replay")
    )
    if cold.get("replayed") is not True or cold.get("outputs") != sender["outputs"]:
        raise ValueError("Cold replay did not confirm the sender's outputs")
    repeated = read_small(work / "receiver.zip")
    report = {
        "fixture": args.fixture,
        "task_sha256": receiver["task_sha256"],
        "outputs_match": True,
        "handoff_sha256": sha(transfer),
        "original_result_sha256": sha(contents["original.zip"]),
        "receiver_result_sha256": sha(repeated),
        "sender": sender,
        "receiver": receiver,
        "cold_replay": cold,
    }
    publish(
        args.output,
        {
            "comparison.json": (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode(),
            "receiver.zip": repeated,
        },
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("create", "receive", "verify-return"):
        sub = commands.add_parser(command)
        sub.add_argument("installation", type=Path, help="Trusted local native device release")
        sub.add_argument(
            "handoff", type=Path, help="Transfer ZIP containing source and original result"
        )
        sub.add_argument("--fixture", choices=SCRIPTS, default="python", help="Expected fixture")
        sub.add_argument(
            "--python",
            type=Path,
            help="Use this provisioned local Python and the release's device.pyz without uv setup",
        )
        sub.add_argument("--offline", action="store_true", help="Use local caches during setup")
        if command == "receive":
            sub.add_argument("--output", type=Path, required=True, help="New receiver evidence ZIP")
        elif command == "verify-return":
            sub.add_argument("returned", type=Path, help="Evidence ZIP returned by the receiver")
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="omm-transfer-") as temporary:
            report = run_check(args, Path(temporary))
        # ASCII escapes keep command output machine-readable under legacy console encodings.
        print(json.dumps(report, indent=2))
    except (OSError, ValueError, BadZipFile, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Device acceptance failed: {exc}\n")


if __name__ == "__main__":
    main()
