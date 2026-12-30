"""Download only pinned public originals. Never send the desktop session upstream."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import httpx
from omm_agent_core.stream_digest import sha256_stream

from .desktop_papers import Paper

# The four organisers' archives are pinned independently of online metadata.
# Keep in sync with datasets/recipes/stage_award_paper_bundles.py.
_HOST = "https://publicqn.saikr.com"
BUNDLES = {
    f"{_HOST}/2026/06/22/contest/4fdef20d540b9bb0b3e4df15ebae95d41782122066118.zip": (
        39964756,
        "7fd094e46ad169262a6c93fbf60dc871664ce942c4e284119b6339ea0e6f2585",
    ),
    f"{_HOST}/2025/09/17/contest/af023705c9871be91f23cd3d694f02f41758072718312.zip": (
        53701632,
        "1b45488b7f9c82c0b39478668d40d76db864b73db9199b44fd14ebc8cadcf6a9",
    ),
    f"{_HOST}/2025/06/06/contest/1e468486597a382974e7f1e7503a6c341749202787507.zip": (
        10759092,
        "01f8b2f764ce584badf480bb6deb695380b3a4f24ebb7a38b5ebff26f10bbe7c",
    ),
    f"{_HOST}/2026/02/09/contest/a2314c164af9390e586c10b7b2e074051770637499572.rar": (
        124521368,
        "37a1b57cb9e8319143d51345cb8ea12f5115c769ca23744d21907edadd6fb776",
    ),
}
CACHE_LIMIT = 512 * 1024**2


def sources(url: str) -> tuple[str, ...]:
    if url in BUNDLES or re.fullmatch(r"https://www\.tipdm\.org/u/cms/www/\d+/[\w.-]+\.pdf", url):
        return (url,)
    if not url.startswith("https://github.com/"):
        return ()
    match = re.fullmatch(
        r"/([\w.-]+/[\w.-]+)/blob/([a-f0-9]{40})/(.+\.pdf)", unquote(urlsplit(url).path), re.I
    )
    if not match or any(part in ("", ".", "..") for part in match[0][1:].split("/")):
        return ()
    repo, revision, name = match.groups()
    name = quote(name)
    return (
        f"https://raw.githubusercontent.com/{repo}/{revision}/{name}",
        f"https://cdn.jsdelivr.net/gh/{repo}@{revision}/{name}",
        f"https://gcore.jsdelivr.net/gh/{repo}@{revision}/{name}",
    )


def _download(url: str, dest: Path, size: int) -> None:
    deadline = time.monotonic() + 180
    with httpx.stream(
        "GET", url, timeout=httpx.Timeout(60, connect=10), headers={"Accept-Encoding": "identity"}
    ) as response:
        response.raise_for_status()
        with dest.open("wb") as output:
            for chunk in response.iter_bytes(128 * 1024):
                if output.tell() + len(chunk) > size or time.monotonic() > deadline:
                    raise ValueError("Exceeded paper download limit")
                output.write(chunk)
            if output.tell() != size:
                raise ValueError("Incomplete paper download")


def _unpack(archive: Path, cache: Path, url: str, index: dict[str, Paper]) -> None:
    with archive.open("rb") as stream:
        if sha256_stream(stream) != BUNDLES[url][1]:
            raise ValueError("Unexpected archive")
    wanted = {item.digest: item for item in index.values() if item.url == url}
    output = archive.parent / "papers"
    output.mkdir()
    if url.endswith(".zip"):
        with zipfile.ZipFile(archive) as bundle:
            for n, member in enumerate(bundle.infolist()):
                if member.filename.lower().endswith(".pdf"):
                    with bundle.open(member) as src, (output / f"{n}.pdf").open("wb") as dst:
                        shutil.copyfileobj(src, dst)
    else:
        # Only the byte-for-byte known MathorCup archive reaches the system bsdtar.
        tar = (
            Path(os.environ["SYSTEMROOT"]) / "System32/tar.exe"
            if os.name == "nt"
            else Path("/usr/bin/tar")
        )
        subprocess.run(
            [str(tar), "-xf", str(archive), "-C", str(output)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=True,
            timeout=60,
        )
    for pdf in output.rglob("*.pdf"):
        if pdf.resolve() != pdf or not pdf.is_file():
            continue
        with pdf.open("rb") as stream:
            digest = sha256_stream(stream)
        item = wanted.get(digest)
        if item and item.matches(pdf):
            pdf.replace(cache / (digest + ".pdf"))


def _trim(cache: Path, keep: Path) -> None:
    total = keep.stat().st_size
    entries = []
    for pdf in cache.glob("*.pdf"):
        if (
            pdf != keep
            and re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\.pdf", pdf.name)
            and pdf.resolve() == pdf
            and pdf.is_file()
        ):
            stat = pdf.stat()
            entries.append((stat.st_mtime_ns, stat.st_size, pdf))
    for _, size, path in sorted(entries, reverse=True):
        if total + size > CACHE_LIMIT:
            path.unlink(missing_ok=True)
        else:
            total += size


def fetch(cache: Path, paper: Paper, index: dict[str, Paper]) -> None:
    if cache.resolve() != cache:
        return
    cache.mkdir(exist_ok=True)
    target = cache / (paper.digest + ".pdf")
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        payload = Path(tmp) / "download"
        urls = sources(paper.url)
        if len(urls) > 1 and paper.size > 20 * 1024**2:
            # The CDN refuses large files. Retry the pinned original instead.
            urls = (urls[0], urls[0])
        for url in urls:
            try:
                bundle = BUNDLES.get(url)
                _download(url, payload, bundle[0] if bundle else paper.size)
                if bundle:
                    _unpack(payload, cache, url, index)
                elif paper.matches(payload):
                    payload.replace(target)
                else:
                    continue
                _trim(cache, target)
                return
            except (
                OSError,
                ValueError,
                httpx.HTTPError,
                subprocess.SubprocessError,
                zipfile.BadZipFile,
            ):
                continue
