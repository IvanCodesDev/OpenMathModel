"""Private, bounded recovery snapshots for computed but unacknowledged device outputs."""

import hashlib
import hmac
import json
import logging
import os
import platform
import re
import secrets
import sys
import time
from contextlib import suppress
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

from pydantic import __version__ as pydantic_version

from .device_reproduction import output_size_limit
from .file_sharing import retry_shared_file

RETENTION_SECONDS = 24 * 3600
CACHE_BUDGET = 256 * 1024 * 1024
MANIFEST_LIMIT = 8192
ENTRY = re.compile(r"[0-9a-f]{64}\.cache\Z")
PARTIAL = re.compile(r"[0-9a-f]{64}-[A-Za-z0-9_-]+\.partial\Z")


def cache_root() -> Path | None:
    configured = os.environ.get("OMM_DEVICE_CACHE_DIR")
    if configured == "off":
        return None
    if configured:
        root = Path(configured)
    else:
        base = os.environ.get("LOCALAPPDATA" if os.name == "nt" else "XDG_CACHE_HOME")
        root = (Path(base) if base else Path.home() / ".cache") / "OpenMathModel"
    return root / "device-outputs-v1"


def prune(root: Path | None) -> None:
    if root is None or not root.is_dir():
        return
    cutoff = time.time() - RETENTION_SECONDS
    entries = []
    try:
        for path in root.iterdir():
            if (
                not (ENTRY.fullmatch(path.name) or PARTIAL.fullmatch(path.name))
                or path.is_symlink()
            ):
                continue
            try:
                info = path.stat()
                if info.st_mtime < cutoff:
                    path.unlink(missing_ok=True)
                elif ENTRY.fullmatch(path.name):
                    entries.append((info.st_mtime, path, info.st_size))
            except OSError:
                continue
        size = sum(entry[2] for entry in entries)
        for _, path, length in sorted(entries):
            if size <= CACHE_BUDGET:
                break
            path.unlink(missing_ok=True)
            size -= length
    except OSError:
        logging.debug("Device cache maintenance deferred")


@lru_cache(maxsize=1)
def kernel_version() -> str:
    digest = hashlib.sha256()
    for module in ("device_reproduction.py", "device_experiment.py", "device_regression.py"):
        digest.update(files(__package__).joinpath(module).read_bytes())
    return digest.hexdigest()


class OutputSnapshot:
    def __init__(self, root, key, identity, names):
        self.key = key
        self.identity = identity
        self.names = names
        self.path = root / (identity + ".cache")

    @classmethod
    def for_job(cls, client, job):
        root = cache_root()
        auth = client.headers.get("Authorization")
        if root is None or not auth or not auth.startswith("Bearer "):
            return None
        try:
            context = [
                str(client.base_url),
                job["id"],
                job["spec"],
                job["task"],
                kernel_version(),
                sys.implementation.name,
                sys.version,
                pydantic_version,
                platform.machine(),
            ]
        except OSError:
            return None
        key = hmac.digest(auth.encode(), b"OpenMathModel/device-cache/v1", "sha256")
        identity = hmac.new(
            key, json.dumps(context, sort_keys=True, separators=(",", ":")).encode(), "sha256"
        ).hexdigest()
        return cls(root, key, identity, job["task"]["outputs"])

    def tag(self, metadata):
        return hmac.digest(self.key, self.identity.encode() + metadata, "sha256")

    def read(self):
        try:
            if self.path.is_symlink():
                return None
            with retry_shared_file(lambda: self.path.open("rb")) as stream:
                if os.fstat(stream.fileno()).st_mtime < time.time() - RETENTION_SECONDS:
                    return None
                length = int.from_bytes(stream.read(4), "big")
                if not 0 < length <= MANIFEST_LIMIT:
                    return None
                tag, metadata = stream.read(32), stream.read(length)
                if not hmac.compare_digest(tag, self.tag(metadata)):
                    return None
                entries = json.loads(metadata)
                if [item["name"] for item in entries] != self.names:
                    return None
                contents = {}
                for item in entries:
                    name, size = item["name"], item["size"]
                    if type(size) is not int or not 0 < size <= output_size_limit(name):
                        return None
                    data = stream.read(size)
                    if len(data) != size or hashlib.sha256(data).hexdigest() != item["sha256"]:
                        return None
                    contents[name] = data
                return None if stream.read(1) else contents
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def save(self, contents):
        temporary = None
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            metadata = json.dumps(
                [
                    {
                        "name": name,
                        "size": len(contents[name]),
                        "sha256": hashlib.sha256(contents[name]).hexdigest(),
                    }
                    for name in self.names
                ],
                separators=(",", ":"),
            ).encode()
            # Windows tempfile retries PermissionError as a possible name collision.
            # This cache is optional: try one exclusive, private name and yield to transfer.
            candidate = self.path.with_name(f"{self.identity}-{secrets.token_hex(16)}.partial")
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
            fd = os.open(candidate, flags, 0o600)
            temporary = candidate
            with os.fdopen(fd, "wb") as out:
                out.write(len(metadata).to_bytes(4, "big"))
                out.write(self.tag(metadata))
                out.write(metadata)
                for name in self.names:
                    out.write(contents[name])
                out.flush()
                os.fsync(out.fileno())
            retry_shared_file(lambda: os.replace(temporary, self.path))
            temporary = None
            prune(self.path.parent)
        except OSError:
            logging.warning("Device output cache unavailable; continuing with in-memory outputs")
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)

    def discard(self):
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            logging.debug("Device output cache cleanup deferred")
