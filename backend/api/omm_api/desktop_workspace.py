"""Desktop-only workspace ownership, local credentials and single-user identity."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

from sqlalchemy import JSON, TypeDecorator, delete, select, update

from .config import Settings
from .models import AuthSession, User, utcnow
from .security import hash_password, sha256_hex

# Each process exclusively opens one desktop database. The key is provided
# through an anonymous pipe, never passed to code runners or saved in the DB.
_LOCAL_ID = "00000000000000000000000000000001"
SESS_SECONDS = 12 * 3600
# The gate enforces the exact idle window in memory. One extra period in
# SQLite lets an active tab sleep between coalesced writes without expiring.
RENEW_SECONDS = 30 * 60
_MASTER_CHECK = b"OpenMathModel/Desktop/workspace-check/v1"
_CONFIG_CONTEXT = b"OpenMathModel/Desktop/user-config/v1"


class WorkspaceError(Exception):
    """Messages are safe to present in the native shell."""


def _check_entry(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise WorkspaceError("工作区不能包含链接或重定向目录。")
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise WorkspaceError("工作区只支持普通文件和目录。")
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise WorkspaceError("工作区文件不能存在其他硬链接。")


def _lock(handle) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        raise WorkspaceError("工作区已被占用。请先关闭其他窗口。") from exc


@contextmanager
def open_workspace(root: Path, key: bytes):
    """Keep a non-blocking OS lock until the process finishes serving this workspace."""
    if not root.is_absolute() or root.name != ".openmathmodel" or not root.parent.is_dir():
        raise WorkspaceError("请选择有效的本地工作区。")
    if root.resolve() != root:
        raise WorkspaceError("请直接选择实际目录。")
    _check_entry(root)
    root.mkdir(mode=0o700, exist_ok=True)
    lock = root / "desktop.lock"
    marker = root / "desktop.v1"
    identity = root / "desktop-workspace.id"
    _check_entry(lock)
    _check_entry(identity)
    if identity.exists() and (
        identity.stat().st_size != 64 or not re.fullmatch(rb"[a-f0-9]{64}", identity.read_bytes())
    ):
        raise WorkspaceError("本地工作区标识无效。")
    with lock.open("a+b") as handle:
        _lock(handle)
        # Do not adopt arbitrary DBs in a user-selected folder. There is no
        # recovery-by-reset path that could overwrite a user's existing data.
        tag = hmac.digest(key, _MASTER_CHECK, hashlib.sha256)
        _check_entry(marker)
        if marker.exists():
            if marker.stat().st_size != len(tag) or not hmac.compare_digest(
                marker.read_bytes(), tag
            ):
                raise WorkspaceError("工作区与系统密钥不匹配。已停止打开以保护原数据。")
        else:
            if any(child not in (lock, identity) for child in root.iterdir()):
                raise WorkspaceError("所选目录已有未识别的数据。请选择另一个工作区。")
            with marker.open("xb") as stream:
                stream.write(tag)
        # Reject redirection of persistent roots, DB journals and nested artifacts.
        for folder, dirs, files in os.walk(root, followlinks=False):
            for name in dirs + files:
                _check_entry(Path(folder) / name)
        yield


class EncryptedConfig(TypeDecorator):
    """Seal the JSON settings, including custom headers, as a single authenticated object."""

    impl = JSON
    cache_ok = False

    def __init__(self, key: bytes) -> None:
        super().__init__()
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        self._cipher = AESGCM(hmac.digest(key, _CONFIG_CONTEXT, hashlib.sha256))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        nonce = secrets.token_bytes(12)
        data = json.dumps(value, ensure_ascii=False).encode("utf-8")
        sealed = self._cipher.encrypt(nonce, data, _CONFIG_CONTEXT)
        return {"desktop_v1": base64.b64encode(nonce + sealed).decode("ascii")}

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        data = base64.b64decode(value["desktop_v1"], validate=True)
        return json.loads(self._cipher.decrypt(data[:12], data[12:], _CONFIG_CONTEXT))


def workspace_settings(root: Path, key: bytes) -> Settings:
    # Desktop is an isolated process. Install this adapter before the first ORM statement.
    # The regular API and cloud worker continue using their existing JSON representation.
    User.__table__.c.llm_config.type = EncryptedConfig(key)
    if "?" in str(root):
        raise WorkspaceError("工作区路径不能包含问号。")
    return Settings(
        _env_file=None,
        database_url=f"sqlite:///{(root / 'desktop.sqlite3').as_posix()}",
        local_pg_autostart=False,
        workspaces_dir=root / "runs",
        artifacts_dir=root / "artifacts",
        avatars_dir=root / "avatars",
        model_catalog_cache_path=root / "model-catalog.json",
        execution_mode="inline",
        runner_enabled=True,
        runner_tick_seconds=0.5,
        experiment_timeout_seconds=300.0,
        sandbox_cpu_seconds=240 if sys.platform == "win32" else None,
        sandbox_memory_mib=4096 if sys.platform == "win32" else None,
        default_max_concurrent_runs=1,
        max_concurrent_runs_ceiling=2,
        lane_parallelism=2,
        model_catalog_enabled=False,
        web_research_enabled=False,
        email_dev_mode=False,
        cors_origins=[],
    )


def create_local_session(db, token: str) -> None:
    """Issue one in-memory boot credential. Past WebViews cannot reopen the workspace."""
    db.create_all()
    with db.session_factory.begin() as session:
        user = session.get(User, _LOCAL_ID)
        if session.scalar(select(User.id).where(User.id != _LOCAL_ID)):
            raise WorkspaceError("该数据库不是桌面工作区。")
        if user is None:
            user = User(
                id=_LOCAL_ID,
                email="desktop@openmathmodel.local",
                name="本地用户",
                password_hash=hash_password(secrets.token_hex(32)),
            )
            session.add(user)
        session.execute(delete(AuthSession).where(AuthSession.user_id == _LOCAL_ID))
        session.add(
            AuthSession(
                user_id=_LOCAL_ID,
                token_hash=sha256_hex(token),
                browser="OpenMathModel",
                os_name=sys.platform,
                device_label="当前桌面",
                ip="127.0.0.1",
                expires_at=utcnow() + timedelta(seconds=SESS_SECONDS + RENEW_SECONDS),
            )
        )


def renew_local_session(db, token: str) -> bool:
    now = utcnow()
    with db.session_factory.begin() as session:
        result = session.execute(
            update(AuthSession)
            .where(
                AuthSession.user_id == _LOCAL_ID,
                AuthSession.token_hash == sha256_hex(token),
                AuthSession.revoked_at.is_(None),
                AuthSession.expires_at > now,
            )
            .values(expires_at=now + timedelta(seconds=SESS_SECONDS + RENEW_SECONDS))
        )
        return result.rowcount == 1


def close_local_session(db, token: str) -> None:
    with db.session_factory.begin() as session:
        session.execute(
            delete(AuthSession).where(
                AuthSession.user_id == _LOCAL_ID,
                AuthSession.token_hash == sha256_hex(token),
            )
        )
