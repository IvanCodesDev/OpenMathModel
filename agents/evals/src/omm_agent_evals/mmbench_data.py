"""Pinned MM-Bench tasks and input files from the authors' public repository."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen

REPOSITORY = "usail-hkust/LLM-MM-Agent"
REVISION = "74d84f393a0557d41ae45a01625d15e0d61df983"
TREE_PIN = "e065ed821b8599456132ee8d43a9e1c9bd29136bd2387fa245e1c5990e078a45"
PREFIX = "MMBench/"
SECTIONS = ("problem/", "dataset/", "example_solution/", "evaluation/")
CASE_ID = re.compile(r"(?:19|20)\d{2}_[A-Z]\Z")


def canonical(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
    ).encode("utf-8")


def sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
        except BaseException:
            stream.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def write_json(path: Path, value: object) -> None:
    atomic_write(
        path, (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
    )


@contextmanager
def receipt_lock(path: Path):
    """OS-owned lock; a killed process releases its receipt for the next attempt."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError(f"Another process is using {path.name}") from exc
        yield


def _fetch(url: str, limit: int) -> bytes:
    for attempt in range(3):
        try:
            with urlopen(url, timeout=35) as response:
                body = response.read(limit + 1)
            if len(body) > limit:
                raise ValueError(f"Published file exceeds its expected size: {url}")
            return body
        except (OSError, URLError) as exc:
            if attempt == 2 or (isinstance(exc, HTTPError) and exc.code < 500 and exc.code != 429):
                raise
            time.sleep(1 + attempt)
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class SourceFile:
    path: str
    blob: str
    size: int

    def verify(self, body: bytes) -> None:
        if body.startswith(b"version https://git-lfs.github.com/spec/v1\n"):
            raise ValueError(f"Missing LFS file contents: {self.path}")
        header = f"blob {len(body)}\0".encode()
        if (
            len(body) != self.size
            or hashlib.sha1(header + body, usedforsecurity=False).hexdigest() != self.blob
        ):
            raise ValueError(f"Upstream file failed Git blob verification: {self.path}")


class Benchmark:
    def __init__(self, cache: Path, *, offline: bool = False):
        self.root = cache / REVISION
        self.offline = offline
        path = self.root / "tree.json"
        cached = path.is_file()
        if not cached and offline:
            raise ValueError("MM-Bench tree is missing from the offline cache")
        data = (
            path.read_bytes()
            if cached
            else _fetch(
                f"https://api.github.com/repos/{REPOSITORY}/git/trees/{REVISION}?recursive=1",
                16 << 20,
            )
        )
        tree = json.loads(data)
        if tree.get("truncated") is not False or tree.get("sha") != REVISION:
            raise ValueError("Incomplete or unexpected MM-Bench revision")
        entries = sorted(
            (row["path"], row["sha"], row["size"])
            for row in tree["tree"]
            if row["type"] == "blob"
            and row["path"].startswith(tuple(PREFIX + section for section in SECTIONS))
        )
        if sha256(canonical(entries)) != TREE_PIN:
            raise ValueError("MM-Bench file inventory does not match the pinned revision")
        self.files = {p: SourceFile(p, blob, size) for p, blob, size in entries}
        if not cached:
            atomic_write(path, data)

    def read(self, source: SourceFile) -> bytes:
        # All paths come from the pinned tree rather than a problem's free text.
        path = self.root / "blobs" / source.blob
        if path.is_file():
            body = path.read_bytes()
            source.verify(body)
            return body
        if self.offline:
            raise ValueError(f"Missing cached MM-Bench file: {source.path}")
        url = f"https://raw.githubusercontent.com/{REPOSITORY}/{REVISION}/{quote(source.path)}"
        body = _fetch(url, source.size)
        source.verify(body)
        atomic_write(path, body)
        return body

    def case_ids(self) -> list[str]:
        return sorted(
            PurePosixPath(p).stem
            for p in self.files
            if p.startswith(PREFIX + "problem/") and CASE_ID.fullmatch(PurePosixPath(p).stem)
        )

    def case(self, case_id: str) -> Case:
        if (
            not CASE_ID.fullmatch(case_id)
            or (key := PREFIX + f"problem/{case_id}.json") not in self.files
        ):
            raise ValueError(f"Unknown MM-Bench case: {case_id}")
        statement = self.files[key]
        body = self.read(statement)
        fields = json.loads(body)
        if (
            not isinstance(fields.get("background"), str)
            or not isinstance(fields.get("problem_requirement"), str)
            or not fields["problem_requirement"].strip()
        ):
            raise ValueError(f"Invalid problem statement: {case_id}")
        prefix = PREFIX + f"dataset/{case_id}/"
        attachments = tuple(s for p, s in self.files.items() if p.startswith(prefix))
        return Case(case_id, statement, sha256(body), fields, attachments)

    def inventory(self) -> dict:
        with ThreadPoolExecutor(max_workers=6) as pool:
            cases = list(pool.map(self.case, self.case_ids()))
        return {
            "repository": REPOSITORY,
            "revision": REVISION,
            "cases": [
                {
                    **c.identity(),
                    "attachment_count": len(c.attachments),
                    "attachment_bytes": sum(s.size for s in c.attachments),
                    "unresolved_dataset_paths": c.unresolved_paths(),
                }
                for c in cases
            ],
        }


@dataclass(frozen=True)
class Case:
    id: str
    statement: SourceFile
    statement_sha256: str
    fields: dict
    attachments: tuple[SourceFile, ...]

    def identity(self) -> dict:
        inputs = [(s.path, s.blob, s.size) for s in self.attachments]
        return {
            "case_id": self.id,
            "revision": REVISION,
            "statement_sha256": self.statement_sha256,
            "inputs_sha256": sha256(canonical(inputs)),
        }

    def data_name(self, file: SourceFile) -> str:
        return file.path.removeprefix(PREFIX + f"dataset/{self.id}/")

    def unresolved_paths(self) -> list[str]:
        available = [self.data_name(s) for s in self.attachments]
        missing = []
        for path in self.fields.get("dataset_path") or []:
            name = str(path).removeprefix("./").rstrip("/")
            if not any(p == name or p.startswith(name + "/") for p in available):
                missing.append(str(path))
        return missing

    def text(self) -> str:
        headings = {
            "background": "Background",
            "problem_requirement": "Requirements",
            "dataset_description": "Dataset description",
            "variable_description": "Variables",
            "addendum": "Addendum",
        }
        parts = []
        for key, label in headings.items():
            value = self.fields.get(key)
            if value:
                text = (
                    value
                    if isinstance(value, str)
                    else json.dumps(value, ensure_ascii=False, indent=2)
                )
                parts.append(label + "\n" + text)
        return "\n\n".join(parts)
