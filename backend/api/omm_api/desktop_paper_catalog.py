"""Refresh the desktop paper directory from the project's published data snapshot."""

from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .desktop_paper_download import sources
from .desktop_papers import _paths, bundled_library, paper_index

FEED = "https://raw.githubusercontent.com/IvanCodesDev/OpenMathModel/main/apps/web/src/data/knowledge-library.json"
LIMIT = 16 * 1024**2
# The organiser's 2014 C2 upload ends before page 11. A corrected file gets a new hash.
TRUNCATED = "7c9f07f703679cc942afd1e84c694dc210ed1cc8d277d00a370ef9718678465f"


def _revision(data: dict) -> datetime:
    stamp = datetime.fromisoformat(data["generated_at"])
    if not stamp.tzinfo or data["schema_version"] != "1.0.0":
        raise ValueError("Incompatible knowledge snapshot")
    return stamp


def _paper_ids(rows: object) -> list[str]:
    if not isinstance(rows, list) or not rows:
        raise ValueError("Missing papers")
    ids = []
    for row in rows:
        key = row.get("id") if isinstance(row, dict) else None
        if not isinstance(key, str) or not key.strip():
            raise ValueError("Invalid paper identifiers")
        ids.append(key)
    if len(set(ids)) != len(rows):
        raise ValueError("Invalid paper identifiers")
    return ids


def validate_snapshot(data: dict) -> None:
    _revision(data)
    content = {name: data[name] for name in ("papers", "problems")}
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True).encode()
    if data["dataset_version"] != "wave-a-" + hashlib.sha256(encoded).hexdigest()[:12]:
        raise ValueError("Incomplete knowledge snapshot")
    rows = data["papers"]
    _paper_ids(rows)
    for row in rows:
        for field in (
            "id",
            "title",
            "team_id",
            "competition",
            "problem_code",
            "award",
            "institution",
            "full_text_url",
            "local_pdf_path",
            "category",
            "problem_id",
        ):
            if row.get(field) is not None and not isinstance(row[field], str):
                raise ValueError("Invalid paper metadata")
        if not isinstance(row["year"], int) or not isinstance(row.get("page_count") or 0, int):
            raise ValueError("Invalid year or page count")
        for field in ("models", "distinctions"):
            if not isinstance(row[field], list) or not all(isinstance(s, str) for s in row[field]):
                raise ValueError("Invalid paper tags")
    index = paper_index(rows)
    if not index or len(index) != sum(bool(row.get("source_file_bytes")) for row in rows):
        raise ValueError("Invalid paper routes")
    if any(not sources(paper.url) for paper in index.values()):
        raise ValueError("Unsupported paper source")


class Catalog:
    def __init__(self, cache: Path):
        self.file = cache / "catalog.json"
        self.next_check = 0.0
        self.etag = ""
        self.pending: asyncio.Task | None = None
        data = bundled_library()
        try:
            self.base_ids = _paper_ids(data.get("papers"))
            self._install(data)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            # Older bundles can still resolve pinned PDFs. Do not publish
            # incomplete metadata over the web client's built-in directory.
            self.base_ids = []
            self.index = paper_index(data.get("papers", []))
            self.rows: list[dict[str, Any]] = []
            self.version = ""
            self.stamp = datetime.min.replace(tzinfo=timezone.utc)  # noqa: UP017 (Python 3.10)
        try:
            if self.file.resolve() == self.file and self.file.stat().st_size <= LIMIT:
                saved = json.loads(self.file.read_bytes())
                if _revision(saved) > self.stamp:
                    validate_snapshot(saved)
                    self._install(saved)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            pass

    def _install(self, data: dict) -> None:
        # Keep bundled indices for method links. New entries have their own stable IDs.
        stamp = _revision(data)
        version = data["dataset_version"]
        if (not isinstance(version, str) or not version or not version.isascii()
                or not version.isprintable() or '"' in version):
            raise ValueError("Invalid snapshot version")
        rows = {row["id"]: row for row in data["papers"]}
        index = paper_index(data["papers"])
        ordered = [rows.pop(key, None) for key in self.base_ids]
        ordered.extend(rows.values())
        directory = []
        for row in ordered:
            paths = _paths(row) if row and row.get("source_file_bytes") else None
            if not paths or paths[0] not in index or row.get("source_sha256") == TRUNCATED:
                directory.append({"record_type": "unavailable"})
            else:
                directory.append({**row, "local_pdf_path": "/paper-files/" + paths[0]})
        self.index, self.rows = index, directory
        self.stamp, self.version = stamp, version

    def _read_update(self) -> dict | None:
        headers = {"If-None-Match": self.etag} if self.etag else {}
        with httpx.stream("GET", FEED, headers=headers, timeout=10) as response:
            if response.status_code == 304:
                return None
            response.raise_for_status()
            raw = bytearray()
            for block in response.iter_bytes(65536):
                if len(raw) + len(block) > LIMIT:
                    raise ValueError("Catalog too large")
                raw.extend(block)
        data = json.loads(raw)
        if _revision(data) <= self.stamp:
            self.etag = response.headers.get("etag", "")
            return None
        validate_snapshot(data)
        if self.file.resolve() != self.file:
            return None
        self.file.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=self.file.parent) as tmp:
            path = Path(tmp) / "catalog"
            path.write_bytes(raw)
            path.replace(self.file)
        self.etag = response.headers.get("etag", "")
        return data

    async def _refresh(self) -> None:
        try:
            data = await asyncio.to_thread(self._read_update)
            if data:
                self._install(data)
        except (
            OSError,
            httpx.HTTPError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            RecursionError,
        ):
            # Offline and incompatible releases must leave the working directory intact.
            self.next_check = time.monotonic() + 60

    def check(self) -> None:
        if time.monotonic() >= self.next_check and (not self.pending or self.pending.done()):
            self.next_check = time.monotonic() + 300
            self.pending = asyncio.create_task(self._refresh())
