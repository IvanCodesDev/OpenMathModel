"""Read indexed paper originals locally without redistributing them in desktop builds."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from omm_agent_tools.knowledge import resolve_library_path

_MCM = "github/Jackksonns-MCM-ICM-Outstanding-Papers/papers"
_CUMCM = "github/zhanwen-MathModel/papers"


@dataclass(frozen=True)
class Paper:
    source: str
    size: int
    digest: str

    def matches(self, path: Path) -> bool:
        if not path.is_file() or path.stat().st_size != self.size:
            return False
        if len(self.digest) == 40:
            # The Git object ID includes a type/length header before the file bytes.
            h = hashlib.sha1(f"blob {self.size}\0".encode(), usedforsecurity=False)
        else:
            h = hashlib.sha256()
        with path.open("rb") as stream:
            if b"%PDF-" not in stream.read(1024):
                return False
            stream.seek(0)
            hashlib.file_digest(stream, lambda: h)
        return h.hexdigest() == self.digest


def _paths(row: dict[str, Any]) -> tuple[str, str] | None:
    """Mirror localPaperPdfUrl and Vite's three on-disk cache layouts."""
    local = row.get("local_pdf_path") or ""
    if local:
        if re.fullmatch(r"/paper-files/archive/[a-z-]+/\d{4}/[A-FTX]/[\w.-]+\.pdf", local):
            return local.removeprefix("/paper-files/"), "paper-archives/" + local.split("/", 3)[3]
        return None
    url = urlsplit(row.get("full_text_url") or "")
    if url.hostname != "github.com":
        return None
    path = unquote(url.path)
    mcm = re.fullmatch(
        r"/Jackksonns/MCM-ICM-Outstanding-Papers/blob/[a-f0-9]{40}/(\d{4})/(?:([A-F])/)?(\d{4,8}\.pdf)",
        path,
    )
    if mcm:
        year, group, name = mcm.groups()
        return f"mcm/{year}/{group or 'X'}/{name}", f"{_MCM}/{year}/{group or '_'}/{name}"
    national = re.search(r"/(\d{4})年优秀论文/(?:([^/]+)/)?([^/\\:]+\.pdf)$", path)
    if national and path.startswith("/zhanwen/MathModel/blob/"):
        year, group, name = national.groups()
        group = group if group and re.fullmatch("[A-F]", group) else name[0].upper()
        if group in "ABCDEF":
            route = f"{year}/{group}/{name}"
            return route, f"{_CUMCM}/{route}"
    return None


def paper_index() -> dict[str, Paper]:
    library = resolve_library_path()
    if library is None:
        return {}
    try:
        rows = json.loads(library.read_text(encoding="utf-8"))["papers"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    if not isinstance(rows, list):
        return {}
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        size = row.get("source_file_bytes")
        digest = row.get("source_sha256") or row.get("source_git_blob_sha") or ""
        if not isinstance(size, int) or size < 1 or not isinstance(digest, str):
            continue
        if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", digest):
            continue
        try:
            paths = _paths(row)
        except (TypeError, AttributeError, ValueError):
            continue
        if paths:
            route, source = paths
            result[route] = Paper(source, size, digest)
    return result


def checkout_sources(web: Path) -> Path | None:
    for layout in ("apps/desktop/resources/web", "apps/web/dist"):
        if web.match(layout):
            return web.parents[len(Path(layout).parts) - 1] / "datasets/raw/sources"
    return None


class DesktopPapers:
    def __init__(self, workspace: Path, web: Path) -> None:
        self.files = workspace.resolve() / "paper-files"
        self.sources = checkout_sources(web.resolve())

    @cached_property
    def index(self) -> dict[str, Paper]:
        return paper_index()

    def lookup(self, route: str) -> Path | None:
        paper = self.index.get(route)
        if not paper:
            return None
        for root, key in ((self.files, route), (self.sources, paper.source)):
            if root is None:
                continue
            try:
                path = root / key
                if path.resolve(strict=True) == path and paper.matches(path):
                    return path
            except (OSError, RuntimeError):
                continue
        return None
