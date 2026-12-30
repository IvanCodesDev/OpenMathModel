"""Append-only, user-visible copies of cloud artifacts in the chosen workspace."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
import unicodedata
from pathlib import Path

from omm_agent_core.stream_digest import sha256_stream

_DOS_NAME = re.compile(r"^(con|prn|aux|nul|com[¹²³1-9]|lpt[¹²³1-9])$", re.IGNORECASE)
_PRIVATE_NAME = re.compile(
    r"(^|[._ -])(credential[s]?|secrets?|password[s]?|api[_-]?key|auth[_-]?token|"
    r"access[_-]?token|refresh[_-]?token|token[s]?|session[s]?|id_rsa|id_dsa|id_ecdsa|"
    r"id_ed25519|private[_-]?key|cookies|env|密钥|密码|凭据)([._ -]|$)",
    re.IGNORECASE,
)
_PRIVATE_SUFFIXES = {".p12", ".pfx", ".pem", ".key", ".kdbx", ".jks", ".sqlite", ".sqlite3", ".db"}
_VIEWABLE = {
    ".csv",
    ".tsv",
    ".xlsx",
    ".docx",
    ".pptx",
    ".ods",
    ".odt",
    ".txt",
    ".json",
    ".md",
    ".tex",
    ".pdf",
    ".png",
    ".jpeg",
    ".jpg",
    ".gif",
    ".bmp",
    ".webp",
    ".zip",
}


def allowed_filename(name: str) -> bool:
    return (
        0 < len(name) <= 300
        and name == name.strip()
        and not name.startswith(".")
        and not name.endswith(".")
        and not any(c in '/\\:*?"<>|' or unicodedata.category(c).startswith("C") for c in name)
        and not _DOS_NAME.fullmatch(name.split(".", 1)[0].rstrip())
        and not _PRIVATE_NAME.search(name)
        and Path(name).suffix.lower() not in _PRIVATE_SUFFIXES
    )


def name_key(name: str, digest: str) -> str:
    """Recognize a conflict copy on subsequent transfers in either direction."""
    path = Path(name)
    version = re.search(rf"(?:~n([a-f0-9]{{20}}))?~{digest[:12]}(?:-\d+)?$", path.stem)
    if version:
        if version[1]:  # The original name was too long to keep in full.
            return version[1]
        name = path.stem[: version.start()] + path.suffix
    return hashlib.sha256(name.casefold().encode()).hexdigest()[:20]


def unique_name(name: str, digest: str, names: set[str]) -> str:
    """Keep original names when possible and retain both versions on conflicts."""
    if name.casefold() not in names:
        return name
    path = Path(name)
    suffix, stem = path.suffix, path.stem
    if len(name) > 276:
        suffix = suffix[:24]
        stem = f"{stem[:230]}~n{name_key(name, digest)}"
    index = 1
    while True:
        version = digest[:12] if index == 1 else f"{digest[:12]}-{index}"
        candidate = f"{stem}~{version}{suffix}"
        if candidate.casefold() not in names:
            return candidate
        index += 1


def _regular(path: Path, *, directory: bool) -> os.stat_result:
    info = path.lstat()
    test = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not test(info.st_mode)
        or (os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        or (not directory and info.st_nlink != 1)
    ):
        raise OSError("Unexpected link or special file in mirror")
    return info


def _same_file(path: Path, digest: str) -> bool:
    original = _regular(path, directory=False)
    if original.st_size > 50 * 1024 * 1024:
        return False
    with path.open("rb") as handle:
        if not os.path.samestat(original, os.fstat(handle.fileno())):
            raise OSError("Mirror changed during verification")
        return sha256_stream(handle) == digest


class Mirror:
    def __init__(self, workspace: Path, project: str):
        if not re.fullmatch(r"proj_[0-9a-f]{32}", project):
            raise ValueError("Invalid project ID")
        _regular(workspace, directory=True)
        self.root = workspace.resolve(strict=True)
        self.project = project

    def _directory(self) -> Path:
        # Check every component before creating a child, including Windows junctions.
        path = self.root
        for part in (".openmathmodel", "synced", self.project):
            path /= part
            path.mkdir(exist_ok=True)
            _regular(path, directory=True)
            if path.resolve(strict=True) != path:
                raise OSError("Mirror directory changed")
        return path

    def _target(self, name: str, digest: str) -> Path | None:
        if not allowed_filename(name) or not re.fullmatch("[a-f0-9]{64}", digest):
            raise ValueError("Invalid mirror file")
        parent = self._directory()
        # Unknown and executable types remain inert in the visible folder.
        # The project attachment always retains its original name and bytes.
        if Path(name).suffix.lower() not in _VIEWABLE:
            name += ".txt"
        if len(name.encode()) > 195 or (os.name == "nt" and len(str(parent / name)) > 245):
            name = f"artifact-{name_key(name, digest)}{Path(name).suffix}"
        occupied: set[str] = set()
        while True:
            candidate = unique_name(name, digest, occupied)
            path = parent / candidate
            try:
                if _same_file(path, digest):
                    return None
            except FileNotFoundError:
                return path
            occupied.add(candidate.casefold())

    def needs_copy(self, name: str, digest: str) -> bool:
        return self._target(name, digest) is not None

    def save(self, name: str, digest: str, data: bytes) -> None:
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("Mirror content mismatch")
        path = self._target(name, digest)
        if path is None:
            return
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temp = Path(handle.name)
            try:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            except OSError:
                handle.close()
                temp.unlink(missing_ok=True)
                raise
        try:
            if self._directory() != path.parent:
                raise OSError("Mirror path changed")
            _regular(temp, directory=False)
            # Neither operation can replace a pre-existing filename.
            if os.name == "nt":
                temp.rename(path)
            else:
                os.link(temp, path, follow_symlinks=False)
        finally:
            temp.unlink(missing_ok=True)
