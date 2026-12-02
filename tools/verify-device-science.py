"""Exercise both profiles of an unpacked native device release with a real CPU model."""

import argparse
import json
import os
import subprocess
import tempfile
import tomllib
from pathlib import Path
from zipfile import ZipFile

MODEL = """\
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy import stats
from sklearn.linear_model import LinearRegression

data = pd.read_csv("values.csv")
fit = LinearRegression().fit(data[["x"]], data.y)
slope = stats.linregress(data.x, data.y).slope
if not np.isclose(fit.coef_[0], slope):
    raise ValueError("The two regression estimates disagree")
Path("slope.csv").write_bytes(f"slope\\n{slope:.3f}\\n".encode())
plt.plot(data.x, fit.predict(data[["x"]]))
plt.savefig("fit.png")
"""


def check(install: Path, work: Path, offline: bool) -> dict:
    launcher = [install / "device.cmd"] if os.name == "nt" else ["sh", install / "device.sh"]
    with (install / "uv.lock").open("rb") as lock:
        packages = tomllib.load(lock)["package"]
    names = {"numpy", "pandas", "scipy", "scikit-learn", "matplotlib"}
    expected = {
        ("sklearn" if p["name"] == "scikit-learn" else p["name"]): p["version"]
        for p in packages
        if p["name"] in names
    }
    if len(expected) != len(names):
        raise ValueError("The distribution lock does not pin all five scientific packages")

    def invoke(profile: str, *args: str, prepare: bool = False) -> str:
        env = {**os.environ, "OMM_DEVICE_SCIENCE": profile, "PYTHONUTF8": "1"}
        if offline or not prepare:
            env["UV_OFFLINE"] = "1"
        result = subprocess.run(
            [*launcher, *args],
            cwd=work,
            env=env,
            stdout=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            timeout=480,
            check=True,
        )
        return result.stdout

    for profile, inventory in (("0", {}), ("1", expected)):
        doctor = json.loads(invoke(profile, "--doctor", "--packages", prepare=True))
        if doctor["languages"]["python"]["package_versions"] != inventory:
            raise ValueError(f"Profile {profile} does not match its lock")
    (work / "values.csv").write_bytes(b"x,y\n1,3\n2,5\n3,7\n")
    (work / "model.py").write_text(MODEL, encoding="utf-8")
    invoke(
        "0",
        "--prepare-task",
        "task.json",
        "--script",
        "model.py",
        "--input",
        "values.csv",
        "--expect",
        "slope.csv",
        "--expect",
        "fit.png",
    )
    invoke("0", "--pack-task", "task.json", "--output", "sources.zip")
    invoke("1", "--run-task", "sources.zip", "--output", "result.zip")
    verify = ("--verify-task", "sources.zip", "--result", "result.zip")
    checked = json.loads(invoke("0", *verify))
    replay = json.loads(invoke("1", *verify, "--replay"))
    if not replay["replayed"] or replay["outputs"] != checked["outputs"]:
        raise ValueError("Cold replay returned different files")
    if checked["device_reported_environment"]["package_versions"] != expected:
        raise ValueError("The receipt does not identify the scientific packages used")
    if replay["environment_comparison"]["package_version_changes"] != {}:
        raise ValueError("The locked package versions changed during replay")
    with ZipFile(work / "result.zip") as result:
        if result.read("slope.csv") != b"slope\n2.000\n" or not result.read("fit.png").startswith(
            b"\x89PNG\r\n\x1a\n"
        ):
            raise ValueError("The expected regression estimate or figure is missing")
    return replay


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "installation", type=Path, help="Trusted unpacked native device distribution"
    )
    parser.add_argument(
        "--offline", action="store_true", help="Use the local cache even for initial setup"
    )
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="omm-science-") as scratch:
            result = check(args.installation.resolve(strict=True), Path(scratch), args.offline)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Device science check failed: {exc}\n")
