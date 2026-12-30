"""Resolve indexed originals locally first, then from their public sources."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextlib import suppress
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from omm_agent_core.stream_digest import update_digest
from omm_agent_tools.knowledge import resolve_library_path

_MCM = "github/Jackksonns-MCM-ICM-Outstanding-Papers/papers"
_CUMCM = "github/zhanwen-MathModel/papers"


@dataclass(frozen=True)
class Paper:
    source: str
    size: int
    digest: str
    url: str = ""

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
            update_digest(stream, h)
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
        if group in "ABCDEF" and re.fullmatch(r"[\w. ()+_-]+\.pdf", name):
            route = f"{year}/{group}/{name}"
            return route, f"{_CUMCM}/{route}"
    return None


def bundled_library() -> dict:
    library = resolve_library_path()
    if library is None:
        return {}
    try:
        data = json.loads(library.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def paper_index(rows=None) -> dict[str, Paper]:
    if rows is None:
        rows = bundled_library().get("papers")
    if not isinstance(rows, list):
        return {}
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        size = row.get("source_file_bytes")
        digest = row.get("source_sha256") or row.get("source_git_blob_sha") or ""
        url = row.get("full_text_url") or ""
        if (type(size) is not int or not 1 <= size <= 128 * 1024**2
                or not isinstance(digest, str) or not isinstance(url, str)):
            continue
        if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", digest):
            continue
        try:
            paths = _paths(row)
        except (TypeError, AttributeError, ValueError):
            continue
        if paths:
            route, source = paths
            result[route] = Paper(source, size, digest, url)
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
        self.cache = workspace.resolve() / "paper-cache"
        self._locks: dict[str, asyncio.Lock] = {}
        self._slots = asyncio.Semaphore(3)

    @cached_property
    def catalog(self):
        from .desktop_paper_catalog import Catalog

        return Catalog(self.cache)

    @property
    def index(self) -> dict[str, Paper]:
        return self.catalog.index

    def lookup(self, route: str) -> Path | None:
        paper = self.index.get(route)
        if not paper:
            return None
        for root, key in (
            (self.files, route),
            (self.sources, paper.source),
            (self.cache, paper.digest + ".pdf"),
        ):
            if root is None:
                continue
            try:
                path = root / key
                if path.resolve(strict=True) == path and paper.matches(path):
                    if root == self.cache:
                        with suppress(OSError):
                            path.touch(exist_ok=True)
                    return path
            except (OSError, RuntimeError):
                continue
        return None

    async def resolve(self, route: str) -> Path | None:
        from .desktop_paper_download import BUNDLES, fetch

        paper = self.index.get(route)
        if not paper:
            return None
        key = paper.url if paper.url in BUNDLES else paper.digest
        async with self._locks.setdefault(key, asyncio.Lock()):
            local = await asyncio.to_thread(self.lookup, route)
            if local or not paper.url:
                return local
            async with self._slots:
                await asyncio.to_thread(fetch, self.cache, paper, self.index)
            return await asyncio.to_thread(self.lookup, route)
