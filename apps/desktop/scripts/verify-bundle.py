"""Exercise an installed desktop host in a new workspace, without a running GUI.

Pass --resources pointing at the installed Windows directory or the macOS app's
Contents/Resources. Use the matching source checkout for the wheel lock and probes.
"""

from __future__ import annotations

import argparse
import asyncio
import filecmp
import hashlib
import http.client
import json
import os
import runpy
import secrets
import sys
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zipfile import is_zipfile


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"Bundle verification failed: {message}")


class Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths: set[str] = set()

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name not in {"src", "href"}:
                continue
            url = urlsplit(value or "")
            require(not (url.scheme or url.netloc), "external Web dependency")
            self.paths.add("/" + unquote(url.path).lstrip("/"))


def web_assets(resources: Path) -> dict[str, bytes]:
    web = resources / "web"
    require(not (web / "paper-files").exists(), "local paper cache must stay outside the bundle")
    for root in (web, resources / "runtime/omm"):
        require(
            all(path.match("problem-files/*/problem.pdf") for path in root.rglob("*.pdf")),
            "unexpected paper PDF in application resources",
        )
        require(not any(root.rglob("paper-cache")), "unexpected paper cache in application resources")
    html = (web / "index.html").read_bytes()
    require(b"data-omm-desktop" in html, "missing desktop layout marker")
    # A Git LFS pointer can survive byte-for-byte package comparison.
    archives = list((web / "problem-files").rglob("*.zip"))
    manifest = web / "problem-archives.json"
    if os.environ.get("OMM_EXTERNAL_PROBLEM_ARCHIVES") == "1":
        require(not archives and manifest.is_file(), "invalid external archive layout")
        hashes = json.loads(manifest.read_text("utf-8"))
        originals = Path(__file__).resolve().parents[2] / "web/public/problem-files"
        expected = {}
        for source in originals.glob("*/attachments.zip"):
            if is_zipfile(source):
                expected[source.parent.name] = hashlib.sha256(source.read_bytes()).hexdigest()
            else:
                lines = source.read_text("ascii").splitlines()
                require(lines[1].startswith("oid sha256:"), "invalid LFS reference")
                expected[source.parent.name] = lines[1].split(":")[1]
        require(bool(expected) and hashes == expected, "archive hashes do not match sources")
    else:
        require(bool(archives) and not manifest.exists(), "missing offline problem archives")
    for archive in archives:
        require(is_zipfile(archive), f"invalid offline archive: {archive.relative_to(web)}")
    assets = Assets()
    assets.feed(html.decode("utf-8"))
    assets.close()
    for suffix in (".js", ".css"):
        require(any(path.endswith(suffix) for path in assets.paths), f"missing {suffix} entry")
    pages = {"/": html}
    for url in assets.paths | {"/paper-print.js"}:
        file = (web / url[1:]).resolve(strict=True)
        require(file.is_relative_to(web) and file.is_file(), "invalid Web dependency")
        pages[url] = file.read_bytes()
        require(bool(pages[url]), f"empty Web dependency {url}")
    renderer = resources / "runtime/omm/apps/web/dist/paper-print.js"
    require(renderer.read_bytes() == pages["/paper-print.js"], "print renderer mismatch")
    return pages


def compare_prepared(installed: Path) -> int:
    """Compare installed resources with the build input, allowing native code signing."""
    prepared = Path(__file__).resolve().parents[1] / "resources" / installed.name
    if not prepared.is_dir() or prepared.samefile(installed):
        return 0
    count = 0
    for source in prepared.rglob("*"):
        if not source.is_file() or source.name == ".DS_Store":
            continue
        relative = source.relative_to(prepared)
        target = (installed / relative).resolve()
        if (
            sys.platform == "darwin"
            and installed.name == "runtime"
            and (relative.as_posix() == "bin/python3" or source.suffix in {".dylib", ".so"})
        ):
            require(target.is_relative_to(installed) and target.is_file(), "missing signed library")
            continue
        require(
            target.is_relative_to(installed)
            and target.is_file()
            and filecmp.cmp(source, target, shallow=False),
            f"missing or changed {installed.name} file {relative}",
        )
        count += 1
    return count


async def command(process, payload: dict) -> dict:
    process.stdin.write(json.dumps(payload).encode() + b"\n")
    await process.stdin.drain()
    data = await asyncio.wait_for(process.stdout.readline(), timeout=90)
    require(bool(data), "desktop host closed its control pipe")
    return json.loads(data)


def request(port: int, path: str, expected: int, *, cookie="", origin="", payload=None):
    # Direct loopback only. Never forward a cookie or launch ticket to an HTTP proxy.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"Accept": "text/html", "Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    if origin:
        headers["Origin"] = origin
    try:
        body = json.dumps(payload).encode() if payload is not None else None
        conn.request("PUT" if payload else "GET", path, body, headers)
        reply = conn.getresponse()
        require(reply.status == expected, f"expected HTTP {expected}, got {reply.status}")
        return reply.headers, reply.read()
    finally:
        conn.close()


async def launch(python, web, pages, workspace, key, credential, previous_cookie=""):
    env = {
        k: os.environ[k]
        for k in (
            "SYSTEMROOT",
            "WINDIR",
            "SYSTEMDRIVE",
            "TEMP",
            "TMP",
            "TMPDIR",
            "PATH",
            "USERPROFILE",
            "HOME",
            "LOCALAPPDATA",
            "LANG",
            "LC_ALL",
        )
        if k in os.environ
    }
    env.update(OMM_DESKTOP_SIDECAR="1", MPLCONFIGDIR=str(workspace.parent))
    proc = await asyncio.create_subprocess_exec(
        str(python),
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "omm_api.desktop_host",
        cwd=workspace.parent,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        ticket = secrets.token_hex(32)
        hello = await command(
            proc,
            {
                "workspace": str(workspace),
                "web": str(web),
                "secret": key,
                "ticket": ticket,
            },
        )
        require(hello.get("status") == "ready", "host did not initialize")
        port = hello["port"]
        for path in ("/", "/api/account/me", "/_desktop/diagnostics"):
            request(port, path, 401)
        if previous_cookie:
            request(port, "/api/account/me", 401, cookie=previous_cookie)
        url = "/_desktop/launch/" + ticket
        request(port, url, 403, origin="https://untrusted.invalid")
        headers, _ = request(port, url, 303)
        session = headers.get("Set-Cookie", "")
        require(headers.get("Location") == "/" and "HttpOnly" in session, "missing private session")
        require("samesite=strict" in session.lower(), "unsafe session cookie")
        cookie = session.split(";", 1)[0]
        request(port, url, 403)
        request(port, "/api/account/me", 403, cookie=cookie, origin="https://untrusted.invalid")
        request(port, "/api/account/me", 200, cookie=cookie)
        config = "/api/account/llm-config"
        if previous_cookie:
            _, data = request(port, config, 200, cookie=cookie)
            restored = json.loads(data)["config"]["endpoints"][0]["api_key"]
            require(restored == credential, "workspace settings failed to survive restart")
        else:
            for path, expected in pages.items():
                headers, data = request(port, path, 200, cookie=cookie)
                require(data == expected, f"served Web dependency mismatch {path}")
                if path.endswith(".js"):
                    require("javascript" in headers.get("Content-Type", ""), "JavaScript MIME type")
            _, spa = request(port, "/workspace/data", 200, cookie=cookie)
            require(spa == pages["/"], "SPA navigation")
            doctor = await command(proc, {"command": "doctor"})
            require(doctor.get("status") == "ok", "sandbox diagnostics")
            packages = {"numpy", "pandas", "scipy", "matplotlib"}
            require(packages.issubset(doctor.get("packages", [])), "sandbox scientific packages")
            endpoint = {
                "api_key": credential,
                "name": "probe",
                "protocol": "openai",
                "base_url": "http://127.0.0.1:65534",
                "model": "test",
            }
            request(port, config, 200, cookie=cookie, payload={"endpoints": [endpoint]})
        proc.stdin.write(b"shutdown\n")
        await proc.stdin.drain()
        proc.stdin.close()
        require(await asyncio.wait_for(proc.wait(), timeout=20) == 0, "unclean shutdown")
        return cookie
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


async def restart(python: Path, web: Path, pages: dict[str, bytes]) -> None:
    with tempfile.TemporaryDirectory(prefix="omm bundle ") as tmp:
        workspace = Path(tmp).resolve() / ".openmathmodel"
        key, credential = secrets.token_hex(32), secrets.token_hex(16)
        cookie = await launch(python, web, pages, workspace, key, credential)
        require((workspace / "desktop.sqlite3").is_file(), "missing local database")
        for db in workspace.glob("desktop.sqlite3*"):
            data = db.read_bytes()
            require(
                key.encode() not in data and credential.encode() not in data, "plaintext secret"
            )
        await launch(python, web, pages, workspace, key, credential, cookie)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resources", type=Path, required=True)
    resources = parser.parse_args().resources.resolve(strict=True)
    runtime = resources / "runtime"
    build = runpy.run_path(str(Path(__file__).with_name("prepare-runtime.py")))
    python = runtime / build["PYTHON"]
    require(python.is_file() and os.access(python, os.X_OK), "missing executable")
    require(python.resolve().is_relative_to(runtime), "external Python executable")
    pages = web_assets(resources)
    compared = compare_prepared(resources / "web")
    compared_runtime = compare_prepared(runtime)
    caches = set(runtime.rglob("*.pyc"))
    # Reuse the lock/platform check and isolated scientific computation. A code
    # signature may change native binary bytes without changing their contents.
    build["verify"](runtime)
    asyncio.run(restart(python, resources / "web", pages))
    require(caches == set(runtime.rglob("*.pyc")), "runtime wrote bytecode inside the app")
    print(
        json.dumps(
            {
                "status": "passed",
                "platform": sys.platform,
                "assets": len(pages),
                "compared_web_files": compared,
                "compared_runtime_files": compared_runtime,
                "session_isolation": True,
                "encrypted_restart": True,
                "sandbox": True,
            }
        )
    )


if __name__ == "__main__":
    main()
