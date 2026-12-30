"""Bounded reads for artifact verification on all supported Python versions."""

from __future__ import annotations

import hashlib
from typing import BinaryIO, Protocol


class _Digest(Protocol):
    def update(self, data: bytes, /) -> None: ...


def update_digest(stream: BinaryIO, digest: _Digest) -> None:
    """Hash the remaining bytes, preserving any object prefix already hashed."""
    while True:
        block = stream.read(256 * 1024)
        if block is None:
            raise BlockingIOError("Expected a blocking artifact stream")
        if not block:
            break
        digest.update(block)


def sha256_stream(stream: BinaryIO) -> str:
    digest = hashlib.sha256()
    update_digest(stream, digest)
    return digest.hexdigest()
