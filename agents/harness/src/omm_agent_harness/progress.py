"""Bounded evidence fingerprints for the inner loop and sandbox repair waves."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tokenize
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from omm_agent_core.models import ToolResult

from .gateway import ToolCall

INSPECTION_TOOLS = frozenset({
    "ws_read", "ws_list", "env_probe", "knowledge_search", "knowledge_read",
})
_RUNNERS = frozenset({"python_run", "code_run"})
_MAX_PERIOD = 8
_DIRECTIVE = re.compile(r"^#(?:!|\s*type\s*:|.*?coding[:=])")
_MAX_SOURCE_CHARS = 128 * 1024
_SCRIPT_LINE = re.compile(
    r"^python exited with code -?\d+\n提交脚本第 ([1-9]\d{0,8}) 行：([^\r\n]*)"
)


def fingerprint(value: Any) -> bytes:
    """Ignore JSON presentation, but retain order in arrays and whitespace inside strings."""
    try:
        data = json.dumps(
            value, sort_keys=True, ensure_ascii=False, default=repr, separators=(",", ":")
        )
    except (TypeError, ValueError, RecursionError):
        # Custom parsers and executors may return non-JSON objects.
        data = repr(value)
    return hashlib.sha256(data.encode("utf-8", errors="surrogatepass")).digest()


def python_progress_key(source: str) -> str:
    """For stall detection only. Never use this digest to execute, cache or approve code."""
    if not source or len(source) > _MAX_SOURCE_CHARS:
        return source
    tokens: list[tuple[int, str]] = []
    fstring_start = getattr(tokenize, "FSTRING_START", None)
    fstring_end = getattr(tokenize, "FSTRING_END", None)
    fstring_depth = 0
    try:
        for item in tokenize.generate_tokens(io.StringIO(source, newline=None).readline):
            if item.type == tokenize.ERRORTOKEN or len(tokens) >= 32_768:
                return source
            if item.type == fstring_start:
                fstring_depth += 1
            elif item.type == fstring_end:
                fstring_depth -= 1
            elif fstring_depth and item.string == "=":
                return source  # Whitespace in a debug f-string can change its value.
            if item.type == tokenize.COMMENT and not _DIRECTIVE.match(item.string):
                continue
            if item.type == tokenize.NL:
                continue
            # Keep literal spelling, indentation, operators and statement boundaries.
            tokens.append((item.type, "" if item.type == tokenize.NEWLINE else item.string))
    except (SyntaxError, tokenize.TokenError, UnicodeError, ValueError, RecursionError):
        return source
    return "python-tokens:" + fingerprint(tokens).hex()


def python_progress_result(source: str, result: ToolResult) -> ToolResult:
    """Mask only the runner's verified echoes of a line already covered by the source key."""
    error = result.error or ""
    stderr = result.output.get("stderr")
    match = _SCRIPT_LINE.match(error)
    if not match or not isinstance(stderr, str) or len(source) > _MAX_SOURCE_CHARS:
        return result
    lines = source.splitlines()
    number = int(match[1])
    if number > len(lines):
        return result
    line = lines[number - 1].strip()
    if not line or line[:240] != match[2]:
        return result
    frame = re.search(
        r'(?m)^  File "[^"\r\n]*[\\/]steps[\\/][^"\\/\r\n]+[\\/]main\.py", '
        rf"line {number}, in [^\r\n]+\r?\n",
        stderr,
    )
    if not frame or stderr[frame.end():].partition("\n")[0].rstrip("\r") != "    " + line:
        return result
    # Keep the filename, line number, traceback markers, exception text and all other output.
    offset = frame.end() + 4
    masked = stderr[:offset] + "<source>" + stderr[offset + len(line):]
    return replace(
        result,
        error=error[:match.start(2)] + "<source>" + error[match.end(2):],
        output={**result.output, "stderr": masked},
    )


def tool_observation(calls: Sequence[ToolCall], results: Sequence[ToolResult]) -> bytes:
    """Include real output, even beyond the prompt truncation boundary, without retaining it."""
    observations = []
    for call, result in zip(calls, results, strict=True):
        output = dict(result.output or {})
        error = result.error
        if str(output.get("turn_budget", "")).startswith("[回合提醒]"):
            output.pop("turn_budget")
        if call.name in _RUNNERS:
            output.pop("run_budget", None)
            output.pop("process_resources", None)
            if error:
                # _TrackingExecutor appends the remaining budget to failed runs.
                before, marker, tail = error.rpartition("\n[运行预算] 已用 ")
                if marker and "\n" not in tail:
                    error = before
        artifacts = [
            (ref.kind, result.artifact_paths.get(ref.artifact_id, ref.uri), ref.sha256)
            for ref in result.artifacts
        ]
        observations.append((result.status, output, error, artifacts))
    return fingerprint(observations)


class RepetitionGuard:
    """Detect K adjacent identical blocks using at most 8*K fixed-size digests."""

    def __init__(self, k: int) -> None:
        self._k = max(int(k), 1)
        self._recent: list[bytes] = []
        self._mode = ""

    def reset(self) -> None:
        self._recent.clear()

    def observe(self, digest: bytes, mode: str) -> int:
        """Return the period that stalled, or zero. Never bridge unrelated modes."""
        if mode != self._mode:
            self.reset()
            self._mode = mode
        max_width = 1 if mode == "single" else _MAX_PERIOD
        self._recent.append(digest)
        del self._recent[:-max_width * self._k]
        return self._period(self._k)

    def nearing_limit(self) -> bool:
        """A complete repeated block is one more repetition away from stopping."""
        return self._k >= 3 and bool(self._period(self._k - 1))

    def _period(self, repeats: int) -> int:
        for width in range(1, min(_MAX_PERIOD, len(self._recent) // repeats) + 1):
            if self._recent[-width * repeats:] == self._recent[-width:] * repeats:
                return width
        return 0


def handler_failed(result: ToolResult) -> bool:
    """Explicit invoker receipt only. Never infer a host failure from a traceback."""
    return bool(
        result.status == "failed" and result.error and not result.artifacts
        and not result.artifact_paths and isinstance(result.output.get("handler_exception"), str)
        and result.output["handler_exception"]
    )


def repeated_handler_error(
    guard: RepetitionGuard, calls: Sequence[ToolCall], results: Sequence[ToolResult],
) -> str | None:
    """Count identical host errors across read-only detours and repair waves."""
    for call, result in zip(calls, results, strict=True):
        if call.name in INSPECTION_TOOLS:
            continue
        if call.name not in _RUNNERS or not handler_failed(result):
            guard.reset()
            continue
        # Tool input cannot fix an unavailable host API. Keep the exact exception
        # and its message, stripping only the changing sandbox budget annotation.
        key = fingerprint(call.name) + tool_observation([call], [result])
        if guard.observe(key, "single"):
            return f"{call.name}: {result.error}"
    return None


def _image_receipt(call: ToolCall, result: ToolResult) -> bool:
    """A refused text read can still attest to the unchanged image bytes."""
    output = result.output or {}
    return (
        call.name == "ws_read" and result.status == "failed"
        and not result.artifacts and not result.artifact_paths
        and set(output) == {"binary_image", "path", "size_bytes", "sha256"}
        and output["binary_image"] is True
        and isinstance(output["path"], str) and output["path"] == call.arguments.get("path")
        and type(output["size_bytes"]) is int and output["size_bytes"] > 0
        and isinstance(output["sha256"], str)
        and bool(re.fullmatch(r"[a-f0-9]{64}", output["sha256"]))
    )


def tool_mode(
    calls: Sequence[ToolCall], results: Sequence[ToolResult], *, allow_runners: bool = True
) -> str:
    # Do not infer a multi-turn cycle across a write, failure or unknown side effect.
    if all(result.ok or _image_receipt(call, result)
           for call, result in zip(calls, results, strict=True)) and all(
        call.name in INSPECTION_TOOLS or (allow_runners and call.name in _RUNNERS) for call in calls
    ):
        return "inspection"
    return "single"
