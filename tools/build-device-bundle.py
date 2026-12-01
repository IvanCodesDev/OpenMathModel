"""Build a portable distribution of the paired device CLI from the checkout."""

import argparse
import hashlib
import io
import os
import tempfile
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "backend/device"
API = ROOT / "backend/api/omm_api"
UV_VERSION = "0.12.4"
# Pin the upstream wheel, including the executable and redistribution notices.
UV_RELEASES = {
    "windows-x64": (
        "43/0e/eba3b430e236a062ecb6a3fc953071ef62fd02fd978edfd69be8c498c25d",
        "win_amd64",
        "a49cf2bde46a181f3d22927221a8e9f1254c38b7d810a3d3a697c42f5053537f",
    ),
    "linux-x64": (
        "ea/e6/b8f4c5f3b01ec504207edf733ffa51e896bd4b87479fc83261f3b5ba3cb2",
        "manylinux_2_17_x86_64.manylinux2014_x86_64",
        "3bb292d959fa73000d524159cd5f3c1aa1cf2db9cc3005ccdec06911a9998e84",
    ),
}


def add(archive: ZipFile, name: str, data: bytes, mode: int = 0o644) -> None:
    entry = ZipInfo(name)
    entry.create_system = 3
    entry.external_attr = (0o100000 | mode) << 16
    archive.writestr(entry, data, compress_type=ZIP_DEFLATED)


def source(archive: ZipFile, name: str, path: Path) -> None:
    add(archive, name, path.read_text(encoding="utf-8").encode())


def add_bootstrap(archive: ZipFile, target: str, local_wheel: Path | None) -> None:
    upstream_path, tag, digest = UV_RELEASES[target]
    filename = f"uv-{UV_VERSION}-py3-none-{tag}.whl"
    url = f"https://files.pythonhosted.org/packages/{upstream_path}/{filename}"
    with local_wheel.open("rb") if local_wheel else urlopen(url, timeout=90) as stream:
        payload = stream.read(32 * 1024 * 1024)
    if hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError(f"Expected SHA-256 {digest} for {filename}")
    windows = target == "windows-x64"
    executable = "uv.exe" if windows else "uv"
    with ZipFile(io.BytesIO(payload)) as wheel:
        add(
            archive,
            f"bin/{executable}",
            wheel.read(f"uv-{UV_VERSION}.data/scripts/{executable}"),
            0o755,
        )
        for name in ("LICENSE-APACHE", "LICENSE-MIT"):
            add(
                archive,
                f"licenses/uv/{name}",
                wheel.read(f"uv-{UV_VERSION}.dist-info/licenses/{name}"),
            )
    launcher = "device.cmd" if windows else "device.sh"
    script = (RUNTIME / launcher).read_text(encoding="utf-8")
    add(archive, launcher, (script.replace("\n", "\r\n") if windows else script).encode(), 0o755)


def build(destination: Path, target: str | None = None, uv_wheel: Path | None = None) -> None:
    worker = io.BytesIO()
    with ZipFile(worker, "w") as cli:
        add(cli, "__main__.py", b"from omm_device.device_worker import main\nmain()\n")
        add(cli, "omm_device/__init__.py", b"")
        for module in (
            "device_worker",
            "device_script",
            "device_output_cache",
            "file_sharing",
            "device_types",
            "device_experiment",
            "device_regression",
            "device_reproduction",
        ):
            source(cli, f"omm_device/{module}.py", API / f"{module}.py")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as output:
        temporary = Path(output.name)
    try:
        with ZipFile(temporary, "w") as archive:
            if target:
                add_bootstrap(archive, target, uv_wheel)
            add(archive, "device.pyz", worker.getvalue())
            source(archive, "README.md", RUNTIME / "README.md")
            source(archive, "pyproject.toml", RUNTIME / "pyproject.toml.in")
            source(archive, "uv.lock", RUNTIME / "uv.lock")
            # Preserve the local project paths in uv.lock, including package data
            # used by the shared environment probes. Never walk the whole checkout.
            for component in ("core", "tools"):
                project = ROOT / "agents" / component
                metadata = project / "pyproject.toml"
                source(archive, metadata.relative_to(ROOT).as_posix(), metadata)
                package = project / "src" / f"omm_agent_{component}"
                for path in sorted(package.rglob("*")):
                    if path.is_file() and (path.suffix in {".py", ".R"} or path.name == "py.typed"):
                        source(archive, path.relative_to(ROOT).as_posix(), path)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Destination .zip file")
    parser.add_argument("--target", choices=UV_RELEASES, help="Include uv and a platform launcher")
    parser.add_argument("--uv-wheel", type=Path, help="Use a local copy of the pinned target wheel")
    args = parser.parse_args()
    output = args.output
    if args.uv_wheel and not args.target:
        parser.error("--uv-wheel requires --target")
    if output.suffix.lower() != ".zip":
        parser.error("output must be a .zip file")
    try:
        build(output, args.target, args.uv_wheel)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"Build failed: {exc}\n")
    print(f"{hashlib.sha256(output.read_bytes()).hexdigest()}  {output}")
