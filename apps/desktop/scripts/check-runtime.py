"""Probe the packaged interpreter, production data and a real isolated child computation."""

import json
import platform
import sqlite3
import subprocess
import sys
from pathlib import Path


def check(condition: bool, detail: str) -> None:
    if not condition:
        raise SystemExit(f"Runtime check failed: {detail}")


def main() -> None:
    target = Path(sys.argv[1]).resolve()
    check(sys.flags.isolated and sys.flags.no_user_site, "Python isolation is disabled")
    check(platform.python_version() == sys.argv[2], "unexpected Python version")
    check(Path(sys.prefix).resolve() == target == Path(sys.base_prefix).resolve(), "prefix")
    for entry in sys.path:
        check(Path(entry).resolve().is_relative_to(target), f"external site directory: {entry}")

    import certifi
    import openpyxl
    import pypdfium2
    import uvicorn
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from omm_agent_skills.prompt_registry import load_default_registry
    from omm_agent_tools.runners import PYTHON_SPEC
    from omm_api.desktop_host import main as desktop_main
    from omm_api.desktop_sync import execute
    from omm_api.desktop_workspace import open_workspace
    from omm_api.main import create_app

    check(all(map(callable, (desktop_main, execute, open_workspace))), "desktop entry points")
    check(callable(create_app) and callable(uvicorn.run), "API")
    check(Path(certifi.where()).resolve().is_relative_to(target), "SSL roots")
    check(len(AESGCM.generate_key(bit_length=256)) == 32, "AES-GCM")
    check(openpyxl.Workbook().active is not None and bool(pypdfium2.PdfDocument), "documents")
    with sqlite3.connect(":memory:") as db:
        check(db.execute("select 1").fetchone() == (1,), "SQLite")
    code = target / "omm"
    check((code / "apps/web/dist/paper-print.js").stat().st_size > 0, "print renderer")
    check((code / "packages/contracts/schemas/v1/plan-proposal.schema.json").is_file(), "schemas")
    prompts = load_default_registry().ids()
    check(bool(prompts), "prompt registry")
    check(PYTHON_SPEC.executables == (sys.executable,), "sandbox interpreter")
    child = """
import io
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import pandas as pd
from sklearn.linear_model import LinearRegression
table = pd.read_csv(io.StringIO('x,y\\n1,2\\n2,4\\n3,6\\n'))
model = LinearRegression().fit(table[['x']], table.y)
if abs(model.coef_[0] - 2) > 1e-9:
    raise SystemExit('Regression failed')
buf = io.BytesIO()
plt.plot(table.x, table.y)
plt.savefig(buf, format='png')
if not buf.getvalue().startswith(b'\\x89PNG'):
    raise SystemExit('Plot failed')
"""
    subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", child], timeout=90, check=True)
    print(
        json.dumps(
            {
                "status": "passed",
                "python": platform.python_version(),
                "prompts": len(prompts),
                "science": "csv,regression,png",
            }
        )
    )


if __name__ == "__main__":
    main()
