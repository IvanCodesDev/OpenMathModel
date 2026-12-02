"""Turn-scoped calls to tools on the originating device. SSE viewers cannot execute them."""

from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Generator
from typing import Any

from pydantic import BaseModel, Field, model_validator

from .errors import ApiError


class ClientTool(BaseModel):
    name: str = Field(pattern=r"^client_[a-zA-Z0-9_]{1,64}$")
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(max_length=2000)
    input_schema: dict[str, Any]


class ClientCapabilitySet(BaseModel):
    token: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)
    tools: list[ClientTool] = Field(min_length=1, max_length=96)

    @model_validator(mode="after")
    def validate_catalog(self) -> ClientCapabilitySet:
        if len({tool.name for tool in self.tools}) != len(self.tools):
            raise ValueError("工具名称重复")
        if any(tool.input_schema.get("type") != "object" for tool in self.tools):
            raise ValueError("工具参数必须使用对象 schema")
        if len(self.model_dump_json()) > 100_000:
            raise ValueError("工具目录过大")
        return self


class ClientActionResult(BaseModel):
    ok: bool
    output: str = Field(max_length=24_000)
    halt: bool = False


class ClientActionSession:
    """One outstanding call per turn. Only its originating tab holds the execution token."""

    def __init__(self, catalog: ClientCapabilitySet, *, timeout: float = 90.0) -> None:
        # Cached browser tabs can still advertise the retired connector alongside local files.
        self.tools = {tool.name: tool for tool in catalog.tools if not tool.name.startswith("client_mcp_")}
        if not self.tools:
            raise ApiError(409, "DEVICE_TOOLS_CHANGED", "设备工具已更新，请刷新页面后连接本地文件夹")
        self._token = catalog.token
        self._cond = threading.Condition()
        self._timeout = timeout
        self._closed = False
        self._pending: dict[str, Any] | None = None
        self._claimed = False
        self._claim_key: str | None = None
        self._deadline = 0.0
        self._results: dict[str, ClientActionResult] = {}

    def authorize(self, token: str) -> None:
        if not secrets.compare_digest(self._token.encode(), token.encode()):
            raise ApiError(403, "ACTION_DEVICE_MISMATCH", "只有发起本轮的设备可以执行工具")

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._pending = None
            self._cond.notify_all()

    def call(self, name: str, arguments: dict[str, Any]) -> Generator[dict[str, Any], None, ClientActionResult]:
        if name not in self.tools or len(json.dumps(arguments, ensure_ascii=False)) > 32_000:
            return ClientActionResult(ok=False, output="工具不可用或参数过长")
        call_id = secrets.token_hex(16)
        with self._cond:
            if self._closed:
                raise ApiError(409, "ACTION_SESSION_CLOSED", "本轮已结束")
            self._pending = {"call_id": call_id, "tool": name, "arguments": arguments}
            self._claimed = False
            self._claim_key = None
            self._deadline = time.monotonic() + self._timeout
        # Only a nonce enters the replay buffer. Private arguments go to the authenticated claimant.
        yield {"type": "client_tool", "call_id": call_id}
        with self._cond:
            self._cond.wait_for(lambda: self._closed or call_id in self._results, max(0, self._deadline - time.monotonic()))
            self._pending = None
            if call_id not in self._results:
                if self._closed:
                    raise ApiError(409, "GENERATION_STOPPED", "本轮已停止")
                return ClientActionResult(ok=False, halt=True, output="设备未返回工具结果，操作结果未知。请检查设备上的实际状态。")
            return self._results[call_id]

    def claim(self, call_id: str, key: str | None = None) -> dict[str, Any]:
        with self._cond:
            remaining = int((self._deadline - time.monotonic()) * 1000)
            same_claim = key is not None and self._claim_key == key
            if (self._closed or not self._pending or self._pending["call_id"] != call_id or remaining <= 0
                    or call_id in self._results or (self._claimed and not same_claim)):
                raise ApiError(409, "ACTION_NOT_PENDING", "工具调用已领取或过期")
            self._claimed = True
            self._claim_key = key
            return {**self._pending, "remaining_ms": remaining}

    def complete(self, call_id: str, result: ClientActionResult) -> None:
        with self._cond:
            if self._results.get(call_id) == result:
                return
            if (self._closed or time.monotonic() >= self._deadline or not self._pending or self._pending["call_id"] != call_id
                    or not self._claimed or call_id in self._results):
                raise ApiError(409, "ACTION_NOT_PENDING", "工具调用已结束或尚未领取")
            self._results[call_id] = result
            self._cond.notify_all()
