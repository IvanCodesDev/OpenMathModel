"""Rebuild the December 2026 CUMCM supplement from pinned public sources.

Original papers are linked to the organiser's image galleries, never mirrored.
Run this recipe, then build_knowledge_library.py. Raw downloads remain local.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import zipfile
from pathlib import Path

from pypdf import PdfReader
from ingest_full_problem_archives import CUMCM_TITLE_PATTERNS, problem_record

ROOT = Path(__file__).resolve().parents[2]
RAW = ROOT / "datasets/raw/sources/refresh-2026-12-01"
OUTPUT = ROOT / "datasets/interim/cumcm_2026/supplement.json"
CATALOG = ROOT / "datasets/catalog/cumcm-2026-refresh.json"
UA = "OpenMathModelDatasetBot/0.1 (+https://github.com/IvanCodesDev/OpenMathModel)"


def digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def fetch(url: str, path: Path, expected: str | None = None) -> bytes:
    if path.exists():
        payload = path.read_bytes()
    else:
        request = urllib.request.Request(url, headers={"User-Agent": UA})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(request, timeout=90) as response:
                    payload = response.read()
                break
            except urllib.error.HTTPError as error:
                if error.code < 500 and error.code != 429:
                    raise
                if attempt == 2:
                    raise
                time.sleep(10 * (attempt + 1))
            except (urllib.error.URLError, TimeoutError):
                if attempt == 2:
                    raise
                time.sleep(10 * (attempt + 1))
        if expected and digest(payload) != expected:
            raise ValueError(f"Upstream content changed: {url}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        time.sleep(10)
    if expected and digest(payload) != expected:
        raise ValueError(f"Checksum mismatch: {path}")
    return payload


def check_robots(url: str) -> dict:
    parts = urllib.parse.urlsplit(url)
    robots = f"{parts.scheme}://{parts.netloc}/robots.txt"
    try:
        payload = fetch(robots, RAW / f"robots-{parts.netloc}.txt")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return {"url": robots, "status": "missing"}
        raise
    parser = urllib.robotparser.RobotFileParser()
    parser.parse(payload.decode("utf-8", errors="replace").splitlines())
    if not parser.can_fetch(UA, url):
        raise RuntimeError(f"robots.txt disallows {url}")
    return {"url": robots, "status": "allowed", "sha256": digest(payload)}


def main() -> None:
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    robots = [check_robots(catalog["archive_url"])]
    fetch(catalog["archive_url"], RAW / "cumcm-2026.zip", catalog["archive_sha256"])
    # Decode the one legacy CP437 filename before extraction so A's statement
    # and its attachments share a directory. Reject paths outside the raw root.
    extracted = RAW / "extracted"
    with zipfile.ZipFile(RAW / "cumcm-2026.zip") as archive:
        for entry in archive.infolist():
            name = entry.filename
            if not entry.flag_bits & 0x800:
                try:
                    name = name.encode("cp437").decode("gbk")
                except (UnicodeError, LookupError):
                    pass
            target = (extracted / name).resolve()
            if not target.is_relative_to(extracted.resolve()):
                raise ValueError(f"Unsafe archive member: {name}")
            if not entry.is_dir():
                payload = archive.read(entry)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() and target.read_bytes() != payload:
                    raise ValueError(f"Existing raw file differs: {name}")
                if not target.exists():
                    target.write_bytes(payload)
                # publish_downloads preserves these timestamps in its ZIP;
                # restore archive time so repeated builds have identical hashes.
                stamp = time.mktime((*entry.date_time, 0, 0, -1))
                os.utime(target, (stamp, stamp))
    problems = []
    for letter in "ABCDE":
        pdf = extracted / f"{letter}题" / f"{letter}题.pdf"
        text = PdfReader(pdf).pages[0].extract_text()
        match = next((m for p in CUMCM_TITLE_PATTERNS if (m := p.search(text))), None)
        if not match or match[1] != letter:
            raise ValueError(f"Cannot identify statement {letter}")
        record = problem_record(
            problem_id=f"cumcm-2026-{letter.lower()}", code=f"2026 CUMCM {letter}",
            title=" ".join(match[2].split()), competition="全国大学生数学建模竞赛",
            category="国赛", year=2026, source_id="cumcm_official",
            source_url=catalog["notice_url"], pdf=pdf,
            related_files=sorted(p for p in (pdf.parent / "附件").rglob("*") if p.is_file()),
        )
        if record["content_character_count"] < 500:
            raise ValueError(f"Incomplete statement {letter}")
        problems.append(record)
    # Gallery links are discovery evidence, not PDF records. No gallery images
    # are downloaded or repackaged into a derivative PDF.
    result = {"generated_at": catalog["generated_at"], "robots": robots, "problems": problems}
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"CUMCM_2026_VERIFIED problems={len(problems)}")


if __name__ == "__main__":
    main()
