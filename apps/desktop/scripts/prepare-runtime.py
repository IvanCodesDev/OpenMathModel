"""Build a relocatable CPython sidecar from a managed interpreter and hashed wheels.

Run after the Web build. The desktop host intentionally keeps the source tree layout:
the registry, print renderer and sandbox helpers resolve data relative to __file__.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

DESKTOP = Path(__file__).resolve().parents[1]
ROOT = DESKTOP.parents[1]
LOCK = DESKTOP / "scripts/runtime.lock"
DESTINATION = DESKTOP / "resources" / "runtime"
VERSION = "3.12.13"
WINDOWS = sys.platform == "win32"
PYTHON = "python.exe" if WINDOWS else "bin/python3"
LIBRARY = "Lib" if WINDOWS else "lib/python3.12"
SITE = Path(LIBRARY) / "site-packages"
KNOWLEDGE = (
    "apps/web/src/data/knowledge-library.json",
    "apps/web/src/data/method-cards.json",
    "apps/web/src/data/method-cases.json",
)
MODULES = {
    "backend/api": "omm_api",
    "agents/core/src": "omm_agent_core",
    "agents/harness/src": "omm_agent_harness",
    "agents/tools/src": "omm_agent_tools",
    "agents/skills/src": "omm_agent_skills",
    "packages/contracts/src": "omm_contracts",
}
EXTRAS = [
    # Keep binary wheels available for Intel Macs and macOS 12 on both architectures.
    "cryptography==48.0.1 ; sys_platform == 'darwin' and platform_machine == 'x86_64'",
    "cryptography>=43 ; sys_platform != 'darwin' or platform_machine != 'x86_64'",
    "matplotlib",
    "numpy",
    "pandas",
    "scikit-learn",
    "scipy",
    "pillow",
    "pypdfium2==5.11.0 ; sys_platform == 'darwin'",
    "pypdfium2 ; sys_platform != 'darwin'",
]


def requirements() -> str:
    deps = set(EXTRAS)
    for folder in MODULES:
        project = ROOT / folder.removesuffix("/src") / "pyproject.toml"
        with project.open("rb") as stream:
            deps.update(
                dep
                for dep in tomllib.load(stream)["project"]["dependencies"]
                if not dep.startswith("omm-")
            )
    return "\n".join(sorted(deps)) + "\n"


def lock_header() -> str:
    digest = hashlib.sha256(requirements().encode()).hexdigest()
    return f"# prepare-runtime.py --lock (CPython {VERSION})\n# inputs-sha256: {digest}\n"


def resolve_lock() -> None:
    """Refresh explicitly. A regular build never chooses new dependency versions."""
    result = subprocess.run(
        [
            "uv",
            "pip",
            "compile",
            "--no-config",
            "--universal",
            "--python-version",
            "3.12",
            "--only-binary",
            ":all:",
            "--generate-hashes",
            "--no-header",
            "--no-annotate",
            "--upgrade",
            "-",
        ],
        input=requirements(),
        encoding="utf-8",
        stdout=subprocess.PIPE,
        check=True,
    )
    LOCK.write_text(lock_header() + result.stdout, encoding="utf-8", newline="\n")


def managed_python() -> Path:
    command = [
        "uv",
        "python",
        "find",
        "--no-config",
        "--no-project",
        "--managed-python",
        "--system",
        VERSION,
    ]
    result = subprocess.run(command, stdout=subprocess.PIPE, encoding="utf-8")
    if result.returncode:
        subprocess.run(["uv", "python", "install", VERSION, "--no-config", "--no-bin"], check=True)
        result = subprocess.run(command, stdout=subprocess.PIPE, encoding="utf-8", check=True)
    executable = Path(result.stdout.strip()).resolve(strict=True)
    return executable.parent if WINDOWS else executable.parents[1]


def copy_python(source: Path, target: Path) -> None:
    target.mkdir()
    if WINDOWS:
        for name in (
            "python.exe",
            "python3.dll",
            "python312.dll",
            "vcruntime140.dll",
            "vcruntime140_1.dll",
        ):
            shutil.copy2(source / name, target / name)
        shutil.copytree(
            source / "DLLs",
            target / "DLLs",
            ignore=shutil.ignore_patterns("_test*", "_ctypes_test*", "*tk*", "tcl*"),
        )
    else:
        # Copy the executable itself. A symlink to uv's install cannot ship in the app.
        (target / "bin").mkdir()
        (target / "lib").mkdir()
        shutil.copy2(source / PYTHON, target / PYTHON)
        (target / PYTHON).chmod(0o755)
        for binary in (source / "lib").glob("*.dylib"):
            shutil.copy2(binary, target / "lib" / binary.name)
    # python-build-standalone places the license in the stdlib on macOS.
    license_file = source / "LICENSE.txt" if WINDOWS else source / LIBRARY / "LICENSE.txt"
    shutil.copy2(license_file, target / "LICENSE.txt")
    shutil.copytree(
        source / LIBRARY,
        target / LIBRARY,
        ignore=shutil.ignore_patterns(
            "__pycache__",
            "*.pyc",
            "site-packages",
            "test",
            "tests",
            "ensurepip",
            "idlelib",
            "tkinter",
            "turtledemo",
            "venv",
        ),
    )


def install_wheels(target: Path, scratch: Path, source: Path) -> None:
    # No build backends, editable installs, wheel scripts or hard links into the uv cache.
    wheels = scratch / "wheels"
    env = os.environ.copy()
    platform_args = []
    if sys.platform == "darwin":
        # uv applies MACOSX_DEPLOYMENT_TARGET to an explicit --python-platform.
        # Otherwise a newer build host can select macOS 14-only NumPy/SciPy wheels.
        config = json.loads((DESKTOP / "src-tauri/tauri.conf.json").read_text("utf-8"))
        env["MACOSX_DEPLOYMENT_TARGET"] = config["bundle"]["macOS"]["minimumSystemVersion"]
        machine = {"arm64": "aarch64", "x86_64": "x86_64"}[platform.machine()]
        platform_args = ["--python-platform", f"{machine}-apple-darwin"]
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--no-config",
            "--only-binary",
            ":all:",
            "--require-hashes",
            "--strict",
            "--link-mode",
            "copy",
            "--target",
            str(wheels),
            "--quiet",
            "--python",
            str(source / PYTHON),
            *platform_args,
            "-r",
            str(LOCK),
        ],
        check=True,
        env=env,
    )
    ignore = shutil.ignore_patterns(
        "tests", ".agents", "__pycache__", "*.pyc", "*.lib", "*.whl", ".lock", "direct_url.json"
    )

    def omit(path: str, names: list[str]) -> set[str]:
        ignored = ignore(path, names)
        if Path(path) == wheels:
            ignored.update({"bin", "Scripts", "include", "share"})
        return ignored

    shutil.copytree(wheels, target / SITE, ignore=omit)
    # -I disables PYTHONPATH. Relative site entries work after relocation and in child scripts.
    imports = ["import sys; sys.dont_write_bytecode = True"]
    for folder in MODULES:
        imports.append(Path(os.path.relpath(target / "omm" / folder, target / SITE)).as_posix())
    (target / SITE / "omm.pth").write_text("\n".join(imports) + "\n", encoding="ascii")


def copy_project(target: Path) -> None:
    project = target / "omm"
    for folder, package in MODULES.items():
        source = Path(folder) / package
        for path in (ROOT / source).rglob("*"):
            if (
                path.suffix in {".py", ".typed", ".R"}
                and path.is_file()
                and "tests" not in path.relative_to(ROOT / source).parts
                and not path.is_symlink()
            ):
                dest = project / path.relative_to(ROOT)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, dest)
    for pattern in (
        "agents/prompts/*.prompt.md",
        "packages/contracts/schemas/v1/*.json",
        "apps/web/dist/paper-print.js",
        # The SPA bundles these into JavaScript. The isolated Python process
        # must also be able to search the same snapshot without a checkout.
        *KNOWLEDGE,
    ):
        files = list(ROOT.glob(pattern))
        if not files:
            raise FileNotFoundError(f"Missing desktop build input: {pattern}")
        for path in files:
            dest = project / path.relative_to(ROOT)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)


def metadata() -> dict[str, str]:
    return {
        "python": VERSION,
        "platform": sys.platform,
        "machine": platform.machine(),
        "dependencies_sha256": hashlib.sha256(LOCK.read_bytes()).hexdigest(),
    }


def verify(target: Path) -> None:
    for relative in KNOWLEDGE:
        if (target / "omm" / relative).read_bytes() != (ROOT / relative).read_bytes():
            raise SystemExit(f"Stale desktop knowledge snapshot: {relative}")
    if json.loads((target / "runtime.json").read_text("utf-8")) != metadata():
        raise SystemExit("Stale or incompatible runtime. Rebuild without --refresh-project.")
    # The probe runs outside both the checkout and the target, with no ambient Python path.
    with tempfile.TemporaryDirectory() as cwd:
        env = {
            key: os.environ[key]
            for key in (
                "SYSTEMROOT",
                "WINDIR",
                "LANG",
                "TMP",
                "TEMP",
                "TMPDIR",
                "HOME",
                "USERPROFILE",
            )
            if key in os.environ
        }
        env.update(MPLCONFIGDIR=cwd, OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
        subprocess.run(
            [
                str(target / PYTHON),
                "-I",
                "-B",
                "-X",
                "utf8",
                str(DESKTOP / "scripts/check-runtime.py"),
                str(target),
                VERSION,
            ],
            cwd=cwd,
            env=env,
            check=True,
            timeout=120,
        )


def build(*, refresh: bool) -> None:
    if sys.platform not in {"win32", "darwin"}:
        raise SystemExit("Build the runtime natively on Windows or macOS.")
    if not LOCK.read_text("utf-8").startswith(lock_header()):
        raise SystemExit("Desktop runtime dependency inputs changed. Regenerate with --lock.")
    destination = DESTINATION
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and (
        destination.resolve() != destination or not (destination / "runtime.json").is_file()
    ):
        raise SystemExit("Refusing to replace a directory that is not a generated runtime")
    scratch = DESKTOP / ".artifacts"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        staging = Path(tmp) / "runtime"
        if not refresh:
            source = managed_python()
            copy_python(source, staging)
            install_wheels(staging, Path(tmp), source)
            (staging / "runtime.json").write_text(
                json.dumps(metadata(), indent=2), encoding="utf-8"
            )
        copy_project(staging)
        if refresh:
            if not (destination / "runtime.json").is_file():
                raise SystemExit("No runtime found. Build once without --refresh-project.")
            staging = staging / "omm"
            destination = destination / "omm"
        else:
            verify(staging)
        previous = Path(tmp) / "previous"
        if destination.exists():
            destination.rename(previous)
        try:
            staging.rename(destination)
            if refresh:
                verify(DESTINATION)
        except BaseException:
            if destination.exists() and not staging.exists():
                destination.rename(staging)
            if previous.exists():
                previous.rename(destination)
            raise
    print(f"Prepared native desktop Python {VERSION}: {DESTINATION}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--lock", action="store_true", help="Refresh the wheel lock explicitly")
    modes.add_argument("--check", action="store_true", help="Only probe the existing runtime")
    modes.add_argument(
        "--refresh-project", action="store_true", help="Refresh application code only"
    )
    args = parser.parse_args()
    if args.lock:
        resolve_lock()
    elif args.check:
        verify(DESTINATION)
    else:
        build(refresh=args.refresh_project)
