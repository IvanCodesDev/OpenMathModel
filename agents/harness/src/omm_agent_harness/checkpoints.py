"""Replay completed calls while rebuilding one deterministic step/lane attempt.

The caller scopes the records and fences concurrent writers. A durable append happens
before the result is returned to the loop. A suspended or interrupted call leaves its
position available on resume; effects performed before append need a host idempotency key.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import asdict
from typing import Any

from omm_agent_core.models import ArtifactRef, ToolResult

from .gateway import Message, Reply, ToolCall, Usage
from .loops import ChatFn


class JournalMismatch(ValueError):  # noqa: N818
    """Persisted calls cannot describe this execution attempt."""


def _encode(value: Any) -> str:
    # JSON permits only string object keys. Python's encoder silently coerces other
    # key types, which could otherwise make distinct invocations share a signature.
    def check(item: Any) -> None:
        if isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str):
                    raise ValueError("Journal object keys must be strings")
                check(child)
        elif isinstance(item, list):
            for child in item:
                check(child)
        elif not isinstance(item, (str, int, float, bool, type(None))):
            raise ValueError("Journal values must be JSON data")

    check(value)
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


class InvocationJournal:
    """Ordered calls for a single sequential node invocation. Create anew on resume."""

    def __init__(self, records: Sequence[dict], append: Callable[[dict], None]) -> None:
        self._records = []
        self._append = append
        self._position = 0
        self._active = False
        fields = {"version", "position", "kind", "key_sha256", "value"}
        for index, row in enumerate(records):
            if (
                not isinstance(row, dict)
                or set(row) != fields
                or type(row["version"]) is not int
                or row["version"] != 1
                or type(row["position"]) is not int
                or row["position"] != index
                or not isinstance(row["kind"], str)
                or not row["kind"]
                or not isinstance(row["key_sha256"], str)
                or not re.fullmatch("[0-9a-f]{64}", row["key_sha256"])
            ):
                raise JournalMismatch(f"Invalid invocation journal record at position {index}")
            self._records.append(json.loads(_encode(row)))

    @property
    def position(self) -> int:
        return self._position

    def assert_consumed(self) -> None:
        if self.position != len(self._records):
            raise JournalMismatch(f"Unconsumed invocation journal at position {self.position}")

    def value(self, kind: str, key: Any, execute: Callable[[], Any]) -> Any:
        """Record or recover a JSON result. The thunk may raise a host suspension signal."""
        if self._active:
            raise JournalMismatch(
                "A journaled operation cannot contain another journaled operation"
            )
        if not isinstance(kind, str) or not kind:
            raise ValueError("A journal operation requires a kind")
        digest = hashlib.sha256(_encode(key).encode("ascii")).hexdigest()
        if self.position < len(self._records):
            row = self._records[self.position]
            if row["kind"] != kind or row["key_sha256"] != digest:
                raise JournalMismatch(f"Invocation changed at position {self.position}")
        else:
            self._active = True
            try:
                row = {
                    "version": 1,
                    "position": self.position,
                    "kind": kind,
                    "key_sha256": digest,
                    "value": json.loads(_encode(execute())),
                }
                self._append(json.loads(_encode(row)))
                self._records.append(row)
            finally:
                self._active = False
        self._position += 1
        return json.loads(_encode(row["value"]))

    def wrap_chat(self, chat: ChatFn, *, key: Any = None) -> ChatFn:
        """Recover the reply with its tool-call IDs, token counts and model intact.

        An explicit key can bind a stable prompt template/phase when runtime display
        text varies. The host is responsible for pinning the stage inputs in that case.
        """

        def call(messages: Sequence[Message]) -> Reply:
            def invoke() -> dict:
                reply = chat(messages)
                return {
                    "content": reply.content,
                    "tool_calls": [asdict(tool) for tool in reply.tool_calls],
                    "usage": asdict(reply.usage),
                    "model": reply.model,
                }

            identity = [message.to_wire() for message in messages] if key is None else key
            value = self.value("chat", identity, invoke)
            return Reply(
                content=value["content"],
                tool_calls=tuple(ToolCall(**tool) for tool in value["tool_calls"]),
                usage=Usage(**value["usage"]),
                model=value["model"],
            )

        return call

    def tool(self, name: str, arguments: dict, execute: Callable[[], ToolResult]) -> ToolResult:
        """Recover observations, immutable references and the captured workspace paths."""

        def invoke() -> dict:
            result = execute()
            return {
                "status": result.status,
                "output": result.output,
                "error": result.error,
                "duration_ms": result.duration_ms,
                "artifacts": [ref.to_dict() for ref in result.artifacts],
                "artifact_paths": result.artifact_paths,
            }

        value = self.value("tool", [name, arguments], invoke)
        value["artifacts"] = tuple(ArtifactRef.from_dict(ref) for ref in value["artifacts"])
        return ToolResult(**value)
