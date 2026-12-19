"""User-initiated desktop transfers between two authenticated project APIs.

Only the sidecar's private command channel calls execute(). Neither endpoint is
allowed to supply a filesystem path, a download URL or credentials for its peer.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from omm_contracts import Artifact

from .desktop_sync_files import Mirror, allowed_filename, name_key, unique_name

_API = "/api/v1"
_PAGE_SIZE = 200
_MAX_FILE = 50 * 1024 * 1024  # default project upload limit
_MAX_METADATA = 16 * 1024 * 1024
_COOKIE = "omm_session"
_TOKEN = re.compile(r"^[a-zA-Z0-9_-]{43}$")
_ID = re.compile(r"^proj_[0-9a-f]{32}$")


class SyncError(Exception):
    """Only fixed messages are suitable for the native status dialog."""


def _origin(value: str) -> str:
    if not value or any(c.isspace() or c in "\\?#@" or ord(c) < 32 for c in value):
        raise SyncError("请填写云端服务根地址")
    parsed = urlsplit(value)
    if parsed.path not in ("", "/") or not parsed.hostname or parsed.username:
        raise SyncError("云端地址不能包含凭据或路径")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "::1", "localhost")
    ):
        raise SyncError("云端服务须使用 HTTPS。只有本机回环地址可以使用 HTTP")
    url = httpx.URL(value)
    if url.raw_host != parsed.hostname.lower().encode("idna") or url.scheme != parsed.scheme:
        raise SyncError("云端地址不明确")
    return str(url).rstrip("/")


def _connect(origin: str) -> httpx.Client:
    # A cloud login must not inherit the local session, proxy environment, or
    # automatically forward a credential to a redirect target.
    return httpx.Client(
        base_url=origin,
        headers={"Accept-Encoding": "identity"},
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(45, connect=8),
    )


def _read(response: httpx.Response, limit: int) -> bytes:
    if response.status_code in (401, 403):
        raise SyncError("登录信息无效或会话已过期。请重新登录")
    if response.status_code == 404:
        raise SyncError("项目或文件不存在。请确认项目 ID 和当前账户")
    if response.status_code == 409:
        raise SyncError("服务端校验未通过。请检查文件后再试")
    if response.status_code == 413:
        raise SyncError("文件超出目标服务的上传上限")
    if response.status_code == 429:
        raise SyncError("请求过于频繁。请稍后再试")
    if response.status_code not in (200, 201):
        raise SyncError("服务未能完成请求。请确认服务地址和项目状态")
    content = bytearray()
    for part in response.iter_bytes():
        if len(part) > limit - len(content):
            raise SyncError("返回的数据超出允许范围")
        content.extend(part)
    return bytes(content)


def _json(client: httpx.Client, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
    with client.stream(method, path, follow_redirects=False, **kwargs) as response:
        result = json.loads(_read(response, _MAX_METADATA))
    if not isinstance(result, dict):
        raise SyncError("服务返回的数据格式错误")
    return result


def _login(client: httpx.Client, command: dict[str, Any]) -> dict[str, str]:
    login = _json(
        client,
        "POST",
        "/api/auth/login",
        json={
            "email": command["email"],
            "password": command["password"],
        },
    )
    if login.get("two_factor_required"):
        if not command.get("code"):
            raise SyncError("该账户已启用两步验证。请填写验证码后重新登录")
        login = _json(
            client,
            "POST",
            "/api/auth/login/2fa",
            json={
                "challenge_token": login["challenge_token"],
                "code": command["code"],
            },
        )
    token = client.cookies.get(_COOKIE) or ""
    user_id = login["user"]["id"]
    if not _TOKEN.fullmatch(token) or not re.fullmatch("[0-9a-f]{32}", user_id):
        raise SyncError("登录未取得有效的云端会话")
    return {"status": "ok", "session": token, "user_id": user_id}


def _project_id(value: str) -> str:
    if not _ID.fullmatch(value):
        raise SyncError("请选择本地项目并填写有效的云端项目 ID")
    return value


def _artifacts(client: httpx.Client, project: str) -> list[Artifact]:
    """The existing list endpoint checks ownership, including for empty projects."""
    items: dict[str, Artifact] = {}
    expected = None
    while True:
        page = _json(
            client,
            "GET",
            f"{_API}/projects/{project}/artifacts",
            params={"limit": _PAGE_SIZE, "offset": len(items)},
        )
        if expected is None:
            expected = page["total"]
        if (
            type(expected) is not int
            or expected < 0
            or expected != page["total"]
            or not isinstance(page["items"], list)
            or len(page["items"]) > _PAGE_SIZE
        ):
            raise SyncError("同步期间项目清单发生变化。请重试")
        for entry in page["items"]:
            row = Artifact.model_validate(entry)
            if row.project_id != project or row.id in items:
                raise SyncError("项目清单重叠或归属不一致。请重试")
            items[row.id] = row
        if len(items) == expected:
            return list(items.values())
        if not page["items"] or len(items) > expected:
            raise SyncError("未取得完整项目清单。请重试")


def _adopted(client: httpx.Client, project: str, run_id: str) -> dict[str, str]:
    """Never copy the entire internal history of a completed or interrupted run."""
    root = f"{_API}/task-runs/{run_id}"
    run = _json(client, "GET", root)
    if run["project_id"] != project or run["id"] != run_id:
        raise SyncError("任务不属于所选项目")
    if run["status"] != "COMPLETED":
        return {}
    manifest = _json(client, "GET", root + "/stage-outputs").get("delivery_manifest")
    if not manifest:
        return {}
    if manifest["run_id"] != run_id:
        raise SyncError("交付清单与任务不一致")
    if (manifest.get("delivery") or {}).get("status") not in ("confirmed", "unattended"):
        return {}
    declared_inputs = {
        entry.get("artifact_id")
        for entry in (run.get("params") or {}).get("attachment_metadata") or []
        if isinstance(entry, dict)
    }
    selected = {}
    for file in manifest["artifacts"]:
        # A manual extra file on a finished run is not the generated result.
        if not file.get("producer_node") and file["id"] not in declared_inputs:
            continue
        if not file.get("download_url"):
            raise SyncError("交付清单包含不可用文件。请先检查源项目")
        selected[file["id"]] = file["sha256"]
    return selected


@dataclass(frozen=True)
class _File:
    artifact: Artifact
    name: str

    @property
    def digest(self) -> str:
        return str(self.artifact.sha256.root)

    @property
    def key(self) -> tuple[str, str, str]:
        # Keep distinct filenames with identical bytes (e.g. training and test
        # fixtures). A conflict suffix added by us must not bounce back forever.
        return self.digest, self.artifact.kind.value, name_key(self.name, self.digest)


def _inventory(client: httpx.Client, project: str) -> tuple[list[_File], int]:
    rows = _artifacts(client, project)
    runs = {row.run_id for row in rows if row.run_id and row.status.value == "READY"}
    adopted = {key: _adopted(client, project, key) for key in sorted(runs)}
    visible = []
    excluded = 0
    for row in rows:
        if row.status.value != "READY":
            continue
        if row.run_id is not None:
            digest = adopted[row.run_id].get(row.id)
            if not digest:
                continue
            if digest != row.sha256.root:
                raise SyncError("交付文件摘要与项目登记不一致")
        elif row.producer_step_id:
            continue
        # A URI is display metadata only. Downloads always use the validated ID.
        name = row.uri.rsplit("/", 1)[-1]
        if name == row.sha256.root:
            name = row.id
        if row.kind.value == "log" or not allowed_filename(name):
            excluded += 1
            continue
        visible.append(_File(row, unicodedata.normalize("NFC", name)))
    return visible, excluded


def _download(client: httpx.Client, file: _File) -> bytes:
    size = file.artifact.size_bytes
    if size < 1 or size > _MAX_FILE:
        raise SyncError("同步支持单文件 1 字节至 50 MiB")
    path = f"{_API}/artifacts/{file.artifact.id}/download"
    with client.stream("GET", path, follow_redirects=False) as response:
        data = _read(response, size)
        if (
            len(data) != size
            or response.headers.get("X-Content-Sha256") != file.digest
            or hashlib.sha256(data).hexdigest() != file.digest
        ):
            raise SyncError("文件内容与登记摘要或长度不一致。已停止同步")
    return data


def _publish(client: httpx.Client, project: str, file: _File, name: str, data: bytes) -> _File:
    media = file.artifact.media_type
    if not re.fullmatch(r"[\w.+-]+/[\w.+-]+", media, re.ASCII):
        media = "application/octet-stream"
    response = _json(
        client,
        "POST",
        f"{_API}/projects/{project}/artifacts",
        headers={"X-OMM-Sync-SHA256": file.digest},
        files={"file": (name, data, media)},
        data={"kind": file.artifact.kind.value},
    )
    row = Artifact.model_validate(response)
    if (
        row.project_id != project
        or row.run_id
        or row.producer_step_id
        or row.status.value != "READY"
        or row.kind != file.artifact.kind
        or row.size_bytes != len(data)
        or row.sha256.root != file.digest
        or row.uri.rsplit("/", 1)[-1] != name
    ):
        raise SyncError("写入回执与传输内容不一致。请重试")
    return _File(row, name)


def _sync(local: httpx.Client, cloud: httpx.Client, command: dict[str, Any], root: Path) -> str:
    project = _project_id(command["project_id"])
    remote = _project_id(command["cloud_project_id"])
    if not _TOKEN.fullmatch(command["session"]):
        raise SyncError("请先登录云端账户")
    cloud.cookies.set(_COOKIE, command["session"])
    if command["direction"] == "push":
        source, target, source_id, target_id = local, cloud, project, remote
        mirror = None
    elif command["direction"] == "pull":
        source, target, source_id, target_id = cloud, local, remote, project
        mirror = Mirror(root, project)
    else:
        raise SyncError("请选择同步方向")

    destination, _ = _inventory(target, target_id)
    source_files, excluded = _inventory(source, source_id)
    existing = {file.key: file for file in destination}
    names = {file.name.casefold() for file in destination}
    added = unchanged = renamed = saved = 0
    for file in source_files:
        previous = existing.get(file.key)
        if previous:
            unchanged += 1
            if mirror and mirror.needs_copy(previous.name, previous.digest):
                mirror.save(previous.name, previous.digest, _download(local, previous))
                saved += 1
            continue
        name = unique_name(file.name, file.digest, names)
        data = _download(source, file)
        receipt = _publish(target, target_id, file, name, data)
        existing[file.key] = receipt
        existing[receipt.key] = receipt
        names.add(name.casefold())
        added += 1
        renamed += int(name != file.name)
        if mirror and mirror.needs_copy(name, file.digest):
            mirror.save(name, file.digest, data)
            saved += 1
    message = f"新增 {added} 个文件。已有 {unchanged} 个。重名另存 {renamed} 个。"
    if excluded:
        message += f"跳过 {excluded} 个日志、受限文件或不安全文件名。"
    if mirror:
        message += f"在本地同步目录写入 {saved} 份副本。"
    return message


def execute(command: dict[str, Any], *, local: httpx.Client, workspace: Path) -> dict[str, str]:
    """Return only redacted errors over stdin/stdout. Persist no cloud credentials here."""
    try:
        with _connect(_origin(command["cloud_url"])) as cloud:
            if command.get("command") == "login":
                return _login(cloud, command)
            if command.get("command") == "sync":
                return {"status": "ok", "message": _sync(local, cloud, command, workspace)}
            raise SyncError("未知同步操作")
    except SyncError as exc:
        message = str(exc)
    except httpx.HTTPError:
        message = "网络请求未完成。已传输的文件会保留。请重试"
    except OSError:
        message = "无法安全访问本地同步目录。请检查工作区"
    except (
        TypeError,
        ValueError,
        AttributeError,
        KeyError,
        httpx.InvalidURL,
        httpx.CookieConflict,
    ):
        message = "同步参数或服务响应无效。请检查服务地址和项目"
    return {"status": "error", "message": message}
