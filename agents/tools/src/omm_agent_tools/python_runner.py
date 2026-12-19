"""Python subprocess sandbox tool.

Executes model/experiment code inside the run workspace with:

- an isolated interpreter (``-I``: no user site, no PYTHON* env influence),
- a scrubbed environment (small Windows-safe allowlist; no user secrets),
- a wall-clock timeout with process-tree kill (``timeout_s=None`` disables it),
- an optional stop probe (``should_stop``) that kills the running script when the
  task is cancelled,
- capped stdout/stderr capture (``output_limit=None`` disables it),
- automatic artifact capture of files the code creates or rewrites in the workspace.

The subprocess runs with cwd at the WORKSPACE ROOT, not the per-step script
directory: every other surface the model sees (ws_list/ws_read/ws_write,
staged ``data/`` files, ``cleaned/`` outputs, sandbox assertions) speaks
workspace-relative paths, so relative paths inside generated code must
resolve against the same root or the model's ``open('data/x.csv')`` would
dangle while ws_list happily shows the file.

Since H7 slice 1 the execution core (script staging, snapshot, subprocess,
timeout kill, output clipping, artifact capture) lives in ``runners.py`` and
is shared by every language; this module keeps the ``python_run`` tool as a
thin shell over the Python :class:`~omm_agent_tools.runners.LanguageSpec` so
its behaviour, messages and event payloads stay byte-identical (budget ledger
and evals count on the ``python_run`` name). ``code_run`` (``code_run.py``) is
the language-dispatching entry that will supersede it once assembly points
migrate.

Windows owns descendants through a Job Object. POSIX cleans up the launched
process group. Scripts retain the account's filesystem and network access.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from omm_agent_core import ToolResult
from omm_agent_core.ports import ArtifactStore

from .registry import ToolCallContext, ToolSpec
from .runners import (
    ENV_ALLOWLIST,
    KIND_BY_SUFFIX,
    MAX_ARTIFACT_BYTES,
    MAX_ARTIFACTS,
    OUTPUT_LIMIT,
    PYTHON_SPEC,
    ProcessLimits,
    SubprocessRunner,
    artifact_kind,
    capped_timeout,
    clip_output,
    runner_env,
)
from .workspace import TaskWorkspace

#: Kept under their historical names: the constants moved to runners.py (single
#: source for every language) but callers / docs still refer to them here.
_ENV_ALLOWLIST = ENV_ALLOWLIST
_OUTPUT_LIMIT = OUTPUT_LIMIT
_MAX_ARTIFACTS = MAX_ARTIFACTS
_MAX_ARTIFACT_BYTES = MAX_ARTIFACT_BYTES
_KIND_BY_SUFFIX = KIND_BY_SUFFIX

#: Cold torch imports and CUDA driver initialization can take tens of seconds on Windows.
_GPU_PROBE_TIMEOUT_S = 60.0

#: Check a kernel and its result on the same interpreter used for native tasks.
_GPU_PROBE_SCRIPT = """\
import json
info = {"cuda": False}
try:
    import torch
    if torch.version.cuda and torch.cuda.is_available():
        values = torch.tensor([17, 25], device="cuda:0", dtype=torch.int64)
        if not values.is_cuda or values.sum().item() != 42:
            raise RuntimeError("CUDA arithmetic check failed")
        props = torch.cuda.get_device_properties(0)
        info = {
            "cuda": True,
            "device_name": props.name,
            "total_memory_mib": props.total_memory // (1024 * 1024),
            "compute_capability": f"{props.major}.{props.minor}",
            "torch_version": str(torch.__version__),
            "cuda_version": torch.version.cuda,
        }
except Exception:
    pass
print(json.dumps(info, ensure_ascii=False))
"""


def _sandbox_env() -> dict[str, str]:
    """The scrubbed environment every Python sandbox subprocess (and probe) gets."""
    return runner_env(PYTHON_SPEC)


def _gpu_info(stdout: str) -> dict:
    """Ignore package banners before the probe's JSON line."""
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            info = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(info, dict):
            continue
        return info if info.get("cuda") is True else {}
    return {}


def _run_gpu_probe(python_executable: str | None, timeout_s: float) -> str:
    try:
        proc = subprocess.run(
            [python_executable or sys.executable, "-I", "-X", "utf8", "-B", "-c", _GPU_PROBE_SCRIPT],
            env=_sandbox_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def probe_native_cuda(
    python_executable: str | None = None, timeout_s: float = _GPU_PROBE_TIMEOUT_S,
) -> dict | None:
    """Return measured facts for the native interpreter's first visible CUDA device."""
    return parse_native_cuda(_run_gpu_probe(python_executable, timeout_s))


def parse_native_cuda(stdout: str) -> dict | None:
    """Validate the five measured facts shared by native and container CUDA probes."""
    info = _gpu_info(stdout)
    text_fields = {"device_name": 128, "torch_version": 64, "cuda_version": 32}
    facts = {}
    for key, limit in text_fields.items():
        value = info.get(key)
        if not isinstance(value, str) or not 1 <= len(value) <= limit or not value.isprintable():
            return None
        facts[key] = value
    capability = info.get("compute_capability")
    memory = info.get("total_memory_mib")
    if not isinstance(capability, str) or not re.fullmatch(r"[0-9]{1,2}\.[0-9]{1,2}", capability):
        return None
    if type(memory) is not int or not 0 < memory <= 16777216:
        return None
    return {**facts, "compute_capability": capability, "total_memory_mib": memory}


def parse_gpu_probe_output(stdout: str) -> str | None:
    """Render both current and legacy probe records for the modeling prompt."""
    info = _gpu_info(stdout)
    if not info:
        return None
    name = str(info.get("device_name") or info.get("name") or "CUDA GPU").strip()
    memory = info.get("total_memory_mib")
    gb = round(memory / 1024, 1) if type(memory) is int else info.get("vram_gb")
    return f"{name}, {gb} GB VRAM" if isinstance(gb, (int, float)) and gb > 0 else name


def probe_sandbox_gpu(
    python_executable: str | None = None, timeout_s: float = _GPU_PROBE_TIMEOUT_S,
) -> str | None:
    """Describe CUDA to the modeling prompt after executing with python_run's environment."""
    return parse_gpu_probe_output(_run_gpu_probe(python_executable, timeout_s))


def _artifact_kind(name: str) -> str:
    return artifact_kind(name)


def _clip(text: str, limit: int = _OUTPUT_LIMIT) -> str:
    return clip_output(text, limit)


class PythonSandbox:
    """``python_run``: the Python-only tool, now a shell over the shared runner core.

    Kept as its own tool (name, spec, output shape, messages unchanged) so the
    budget ledger, evals golden traces and the assembly points that still
    register it keep working; ``code_run`` is the multi-language entry.
    """

    TOOL_NAME = "python_run"

    def __init__(
        self,
        workspace: TaskWorkspace,
        python_executable: str | None = None,
        timeout_s: float | None = 60.0,
        store: ArtifactStore | None = None,
        *,
        output_limit: int | None = OUTPUT_LIMIT,
        should_stop: Callable[[], bool] | None = None,
        process_limits: ProcessLimits = ProcessLimits(),
    ) -> None:
        self._workspace = workspace
        self._python = python_executable or sys.executable
        self.timeout_s = timeout_s
        # Injectable so an embedding runtime (API/worker) can capture created
        # files straight into its durable artifact store; the workspace-local
        # store remains the zero-infrastructure default (runner falls back to it).
        self._runner = SubprocessRunner(
            PYTHON_SPEC,
            workspace,
            executable=self._python,
            timeout_s=timeout_s,
            store=store,
            output_limit=output_limit,
            should_stop=should_stop,
            process_limits=process_limits,
        )

    @property
    def runner(self) -> SubprocessRunner:
        return self._runner

    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.TOOL_NAME,
            description="Run Python code inside the isolated run workspace.",
            handler=self._handle,
            risk="high",
            # The invoker's thread-join guard is a backstop; the real kill
            # happens in-process below, so give it headroom to fire first.
            timeout_s=None if self.timeout_s is None else self.timeout_s + 10.0,
            required_args=("code",),
            tier="execute",
        )

    # -- handler ---------------------------------------------------------

    def _handle(self, arguments: dict[str, Any], ctx: ToolCallContext) -> ToolResult:
        code = arguments["code"]
        if not isinstance(code, str) or not code.strip():
            return ToolResult(status="failed", error="'code' must be a non-empty string")
        timeout_s = capped_timeout(arguments.get("timeout_s"), self.timeout_s)
        return self._runner.run(
            code, ctx, timeout_s, check_figure_layout=arguments.get("check_figure_layout", False),
            memoize=arguments.get("_memoize_trial") is True,
            verification=arguments.get("_verification"),
        )
