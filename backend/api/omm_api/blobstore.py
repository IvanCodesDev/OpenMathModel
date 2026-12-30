"""Artifact 二进制内容存储：本地内容寻址实现 + 可替换协议。

- 内容按 sha256 寻址：``data/artifacts/<aa>/<bb>/<sha256>``，天然去重、不可变；
- 原子写：先写临时文件再 rename，崩溃不会留下半个对象；
- MinIO/S3 后续以同一协议接入（B3 底座就绪后），API 层不感知实现。
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO, Protocol, runtime_checkable

from omm_agent_core.stream_digest import sha256_stream

from .file_sharing import retry_shared_file

_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def _open_blob(path: Path) -> BinaryIO | None:
    try:
        return retry_shared_file(lambda: path.open("rb"))
    except FileNotFoundError:
        return None


def _matches_digest(path: Path, digest: str) -> bool:
    handle = _open_blob(path)
    if handle is None:
        return False
    with handle:
        return sha256_stream(handle) == digest


def _publish_blob(temporary: str, target: Path, digest: str) -> None:
    if os.name == "nt":
        # Windows rename creates the name only if absent. Concurrent publishers
        # reuse the winner without replacing a file currently being read.
        try:
            os.rename(temporary, target)
            return
        except (FileExistsError, PermissionError):
            if _matches_digest(target, digest):
                return
    try:
        os.replace(temporary, target)
    except PermissionError:
        if not _matches_digest(target, digest):
            raise


@runtime_checkable
class ArtifactBlobStore(Protocol):
    def put(self, content: bytes) -> tuple[str, int]:
        """存入内容，返回 (sha256, size)。同内容重复写入是幂等的。"""

    def open(self, sha256: str) -> BinaryIO | None:
        """按哈希打开内容；不存在返回 None。"""

    def exists(self, sha256: str) -> bool: ...

    def delete(self, sha256: str) -> bool:
        """删除内容对象；对象不存在时返回 False（幂等）。"""


class LocalContentStore:
    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def _path(self, sha256: str) -> Path:
        return self._root / sha256[:2] / sha256[2:4] / sha256

    def put(self, content: bytes) -> tuple[str, int]:
        digest = hashlib.sha256(content).hexdigest()
        target = self._path(digest)
        if _matches_digest(target, digest):
            return digest, len(content)
        # 文件存在不等于内容仍正确；重跑产出相同的正确字节时也要修复损坏对象。
        # 新字节已按目标摘要计算，仍通过原子替换发布，读者不会看到半份内容。
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
            retry_shared_file(lambda: _publish_blob(tmp_name, target, digest))
        finally:
            with suppress(OSError):
                os.unlink(tmp_name)
        return digest, len(content)

    def open(self, sha256: str) -> BinaryIO | None:
        return _open_blob(self._path(sha256))

    def exists(self, sha256: str) -> bool:
        return self._path(sha256).exists()

    def delete(self, sha256: str) -> bool:
        """删除内容对象（保留清扫在库内无引用时调用）；目录结构原样保留。"""
        try:
            self._path(sha256).unlink()
        except FileNotFoundError:
            return False
        return True


def local_content_digest(uri: str | None, registered_sha256: str | None) -> str | None:
    """校验 ``local://`` 引用并返回内容摘要。

    URI 中的摘要必须是 64 位小写十六进制，且与 Artifact 登记摘要完全一致；
    这样工作区投影和下载端点不会把外部 URI、伪造路径或错配对象视为本地内容。
    """

    if not uri or not registered_sha256 or not uri.startswith("local://"):
        return None
    digest = uri.removeprefix("local://").split("/", 1)[0]
    if digest != registered_sha256 or _SHA256_PATTERN.fullmatch(digest) is None:
        return None
    return digest


def has_readable_local_content(
    store: ArtifactBlobStore,
    uri: str | None,
    registered_sha256: str | None,
    *,
    verify_sha256: bool = False,
    expected_size: int | None = None,
) -> bool:
    """默认检查可读性。完整校验时在计算摘要的同一遍读取中核对已登记的长度。"""

    digest = local_content_digest(uri, registered_sha256)
    if digest is None:
        return False
    try:
        handle = store.open(digest)
        if handle is None:
            return False
        with handle:
            if verify_sha256:
                actual = hashlib.sha256()
                size = 0
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    actual.update(chunk)
                    size += len(chunk)
                return actual.hexdigest() == digest and (expected_size is None or size == expected_size)
            handle.read(1)
    except OSError:
        return False
    return True
