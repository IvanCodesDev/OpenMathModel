"""Private local API and static Web host for the Tauri desktop process.

Run via python -I -m omm_api.desktop_host. Only the owning process receives
the pipe protocol. No CLI option, log or environment variable contains the
workspace key, a cloud session or the single-use WebView launch ticket.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import platform
import queue
import re
import secrets
import socket
import sys
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI
from sqlalchemy.exc import OperationalError
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, RedirectResponse, Response
from starlette.staticfiles import StaticFiles

MAX_MESSAGE = 65536
HOST = "127.0.0.1"
CSP = (
    "default-src 'self'; script-src 'self'; object-src 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; frame-src 'self' blob:; worker-src 'self' blob:; "
    "style-src 'self' 'unsafe-inline'; font-src 'self' data:; img-src 'self' data: blob:; "
    "connect-src 'self' blob: http://ipc.localhost; form-action 'self'"
)


def _environment() -> None:
    # Called once in the dedicated executable, before importing any API module.
    for key in tuple(os.environ):
        # Only a deployment approval digest may cross the sidecar boundary.
        # Run creation validates it against the installed, immutable proposal.
        if key.upper().startswith("OMM_") and key != "OMM_REVIEW_PATCH_SHA256":
            del os.environ[key]
    os.environ.update(
        OMM_DESKTOP_SIDECAR="1",
        OMM_AGENT_NODES="real",
        OMM_WEB_RESEARCH_ENABLED="true",
        OMM_MODEL_CATALOG_ENABLED="false",
        OMM_IMPLEMENTATION_LANGUAGES="python",
        # Bound each captured pipe and the model's preview, not file data or
        # experiment attempts. Job limits alone do not cap parent-side output.
        OMM_SANDBOX_OUTPUT_CHARS="262144",
        OMM_SANDBOX_OBSERVATION_CHARS="65536",
        OMM_SESSION_COOKIE_NAME="omm_desktop_" + secrets.token_hex(12),
        OMM_SECRET_KEY=secrets.token_hex(32),
        OMM_DEFAULT_MAX_CONCURRENT_RUNS="1",
        OMM_MAX_CONCURRENT_RUNS_CEILING="2",
    )


class LocalGate:
    """One exact origin and one session per WebView. Wrap both the SPA and the API."""

    def __init__(self, app: FastAPI, port: int, ticket: str, token: str):
        from .config import SESSION_COOKIE_NAME
        from .desktop_workspace import RENEW_SECONDS, SESS_SECONDS

        self.app = app
        self.host = f"{HOST}:{port}"
        self.origin = f"http://{self.host}"
        self.ticket = ticket
        self.deadline = time.monotonic() + 90
        self.expires = time.monotonic() + SESS_SECONDS
        self.next_renewal = time.monotonic() + RENEW_SECONDS
        self.renewing = asyncio.Lock()
        self.token = token
        self.cookie = SESSION_COOKIE_NAME

    def _allowed(self, headers: Headers) -> bool:
        return (
            headers.getlist("host") == [self.host]
            and headers.getlist("origin") in ([], [self.origin])
            and headers.get("sec-fetch-site") in (None, "same-origin", "none")
        )

    async def _active(self, cookie: str) -> bool:
        from .desktop_workspace import RENEW_SECONDS, SESS_SECONDS, renew_local_session

        now = time.monotonic()
        if (
            now >= self.expires
            or not cookie.isascii()
            or not secrets.compare_digest(cookie, self.token)
        ):
            return False
        if now >= self.next_renewal:
            async with self.renewing:
                if now >= self.next_renewal:
                    try:
                        valid = await asyncio.to_thread(
                            renew_local_session, self.app.state.db, self.token
                        )
                    except OperationalError:
                        # A busy SQLite writer cannot invalidate the existing lease.
                        # Retry on a subsequent request without extending it here.
                        return now < self.expires
                    if not valid:
                        self.expires = 0
                        return False
                    self.next_renewal = now + RENEW_SECONDS
        self.expires = max(self.expires, now + SESS_SECONDS)
        return True

    def _launch(self, request: Request):
        presented = request.url.path.removeprefix("/_desktop/launch/")
        if (
            request.method != "GET"
            or not self.ticket
            or time.monotonic() >= self.deadline
            or not presented.isascii()
            or not secrets.compare_digest(self.ticket, presented)
        ):
            return JSONResponse({"code": "LAUNCH_DENIED"}, status_code=403)
        # No await between comparison and invalidation on the single event loop.
        self.ticket = ""
        response = RedirectResponse("/", status_code=303)
        # A session cookie dies with the incognito WebView. Enforce idle
        # expiry at the gate, so an active long run never hits a hard cutoff.
        response.set_cookie(self.cookie, self.token, httponly=True, samesite="strict")
        return response

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return await send({"type": "websocket.close", "code": 1008})

        authorized = False

        async def send_private(message):
            if message["type"] == "http.response.start":
                headers = [
                    (name, value)
                    for name, value in message["headers"]
                    if name.lower() != b"cache-control"
                ]
                headers.extend(
                    [
                        (b"cache-control", b"private, no-store"),
                        (b"referrer-policy", b"no-referrer"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"cross-origin-resource-policy", b"same-origin"),
                        (b"content-security-policy", CSP.encode("ascii")),
                    ]
                )
                message = {**message, "headers": headers}
            elif authorized and message.get("more_body") and time.monotonic() >= self.next_renewal:
                # A single SSE connection receives a heartbeat during long
                # experiments, even if the UI sends no other requests.
                if not await self._active(cookie):
                    raise OSError("Desktop session ended")
            await send(message)

        request = Request(scope)
        path = scope["path"]
        cookie = request.cookies.get(self.cookie, "")
        if not self._allowed(request.headers):
            response = JSONResponse({"code": "DESKTOP_ORIGIN_FORBIDDEN"}, status_code=403)
        elif path.startswith("/_desktop/launch/"):
            response = self._launch(request)
        elif not await self._active(cookie):
            response = JSONResponse(
                {"code": "DESKTOP_AUTH_REQUIRED", "message": "请重新打开工作区。"},
                status_code=401,
            )
        elif path.startswith(("/api/auth/", "/api/account/2fa/", "/api/account/password")):
            # Cloud authentication takes place on the native channel only.
            response = JSONResponse(
                {"code": "LOCAL_ACCOUNT", "message": "本地工作区由系统账户管理。"},
                status_code=403,
            )
        else:
            authorized = True
            return await self.app(scope, receive, send_private)
        return await response(scope, receive, send_private)


class WebAssets(StaticFiles):
    """Resolve static files inside dist; let the existing SPA own extensionless routes."""

    def __init__(self, *, directory, workspace: Path, html=True):
        from .desktop_papers import DesktopPapers

        super().__init__(directory=directory, html=html)
        self.papers = DesktopPapers(workspace, Path(directory))
        manifest = Path(directory) / "problem-archives.json"
        self.archives = json.loads(manifest.read_text("utf-8")) if manifest.is_file() else {}

    def _archive(self, problem: str) -> Response:
        root = Path.home() / "Library/Application Support/OpenMathModel/problem-files"
        source = root / problem / "attachments.zip"
        try:
            if (
                source.resolve(strict=True).is_relative_to(root.resolve(strict=True))
                and source.is_file()
            ):
                data = source.read_bytes()
                if hashlib.sha256(data).hexdigest() == self.archives[problem]:
                    return Response(data, media_type="application/zip")
        except (OSError, RuntimeError):
            pass
        return Response(
            "请安装与当前桌面版配套的 OpenMathModel 离线赛题附件包后重试。",
            headers={"Content-Disposition": 'attachment; filename="OpenMathModel-archives.txt"'},
            media_type="text/plain",
            status_code=404,
        )

    async def get_response(self, path, scope):
        resource = Path(path).as_posix()
        if resource == "_desktop/papers":
            if scope["method"] != "GET":
                return Response(status_code=405, headers={"Allow": "GET"})
            catalog = self.papers.catalog
            catalog.check()
            if not catalog.version:
                return Response(status_code=503)
            tag = f'"{catalog.version}"'
            if Headers(scope=scope).get("if-none-match") == tag:
                return Response(status_code=304)
            return JSONResponse(catalog.rows, headers={"ETag": tag})
        if resource.startswith("paper-files/"):
            if scope["method"] not in ("GET", "HEAD"):
                return Response(status_code=405, headers={"Allow": "GET, HEAD"})
            route = resource.removeprefix("paper-files/")
            entry = self.papers.index.get(route)
            if entry is None:
                return Response(status_code=404)
            try:
                paper = await self.papers.resolve(route)
            except (OSError, RuntimeError):
                paper = None
            if paper is None:
                if not entry.url:
                    return Response(status_code=404)
                return Response(
                    "暂时无法取得通过校验的论文。请联网后重试。",
                    status_code=503,
                    media_type="text/plain",
                )
            return FileResponse(paper, media_type="application/pdf")
        if self.archives and scope["method"] in ("GET", "HEAD"):
            match = re.fullmatch(
                r"problem-files/([A-Za-z0-9_-]+)/attachments\.zip", Path(path).as_posix()
            )
            if match and match[1] in self.archives:
                return await asyncio.to_thread(self._archive, match[1])
        if (
            scope["method"] in ("GET", "HEAD")
            and path.split(os.sep)[0] not in ("api", "_desktop")
            and not Path(path).suffix
            and (path in (".", "") or "text/html" in Headers(scope=scope).get("accept", ""))
        ):
            path = "index.html"
        response = await super().get_response(path, scope)
        # Windows MIME associations are machine-specific. ES modules require JS.
        if isinstance(response, FileResponse) and path.lower().endswith((".js", ".mjs")):
            response.headers["content-type"] = "text/javascript; charset=utf-8"
        return response


def diagnostics(settings) -> dict:
    """Test the actual sandbox executable, not just the parent interpreter."""
    from omm_agent_tools import CodeRunSandbox, TaskWorkspace
    from omm_agent_tools.registry import ToolCallContext
    from omm_agent_tools.runners import ProcessLimits

    workspace = TaskWorkspace(settings.workspaces_dir, "doctor_" + secrets.token_hex(6))
    try:
        sandbox = CodeRunSandbox(
            workspace,
            timeout_s=20,
            languages=["python"],
            process_limits=ProcessLimits(settings.sandbox_cpu_seconds, settings.sandbox_memory_mib),
        )
        result = sandbox.spec().handler(
            {
                "language": "python",
                "code": (
                    "import csv, io, json\n"
                    "from importlib import import_module\n"
                    "from importlib.util import find_spec\n"
                    "rows=list(csv.DictReader(io.StringIO('v\\n2\\n3\\n')))\n"
                    "assert sum(int(i['v']) for i in rows)==5\n"
                    "packages = ['numpy','pandas','scipy','matplotlib']\n"
                    "print(json.dumps([import_module(n).__name__ for n in packages "
                    "if find_spec(n) is not None]))"
                ),
            },
            ToolCallContext(workspace.run_id, "probe", "code_run"),
        )
        output = result.output or {}
        if not result.ok or output.get("exit_code") != 0:
            return {"status": "error", "message": "本地 Python 计算检查未通过。"}
        resources = output.get("process_resources") or {}
        if sys.platform == "win32" and (
            resources.get("backend") != "windows_job"
            or resources.get("cpu_limit_seconds") != settings.sandbox_cpu_seconds
            or resources.get("memory_limit_mib") != settings.sandbox_memory_mib
        ):
            return {"status": "error", "message": "本地进程资源限制未生效。"}
        packages = json.loads(output["stdout"].strip().splitlines()[-1])
    finally:
        workspace.delete()
    limits = f"单次最长 {int(settings.experiment_timeout_seconds)} 秒"
    if settings.sandbox_memory_mib:
        limits += f"、CPU {settings.sandbox_cpu_seconds} 秒、内存 {settings.sandbox_memory_mib} MiB"
    return {
        "status": "ok",
        "message": (
            f"Python {platform.python_version()} 沙箱读表与计算通过。\n"
            + ("已检测到 " + "、".join(packages) if packages else "当前仅检测到标准库")
            + f"。\n{limits}。工作区上限 {workspace.quota_bytes // 1024**2} MiB。"
        ),
        "python": platform.python_version(),
        "packages": packages,
        "process_resources": resources,
        "execution_mode": settings.execution_mode,
        "timeout_seconds": settings.experiment_timeout_seconds,
        "cpu_seconds": settings.sandbox_cpu_seconds,
        "memory_mib": settings.sandbox_memory_mib,
        "workspace_bytes": workspace.quota_bytes,
    }


def _make_app(port: int, workspace: Path, web: Path, key: bytes, ticket: str) -> LocalGate:
    from .desktop_actions import DesktopActionSession
    from .desktop_workspace import create_local_session, workspace_settings
    from .main import create_app

    settings = workspace_settings(workspace, key)
    app = create_app(settings)
    app.state.desktop_actions = DesktopActionSession
    token = secrets.token_hex(32)
    create_local_session(app.state.db, token)

    @app.get("/_desktop/diagnostics", include_in_schema=False)
    def desktop_diagnostics():
        return diagnostics(settings)

    app.mount("/", WebAssets(directory=web, workspace=workspace), name="desktop-assets")
    return LocalGate(app, port, ticket, token)


def _lines(descriptor: int):
    """Bound each frame and keep the pipe interruptible during shutdown."""
    pending = bytearray()
    while chunk := os.read(descriptor, 8192):
        pending.extend(chunk)
        while b"\n" in pending:
            line, _, pending = pending.partition(b"\n")
            if len(line) > MAX_MESSAGE:
                raise ValueError("frame too large")
            yield bytes(line).strip()
        if len(pending) > MAX_MESSAGE:
            raise ValueError("frame too large")


def _handle(command: dict, gate: LocalGate, workspace: Path) -> dict:
    operation = command.get("command")
    if operation == "doctor":
        return diagnostics(gate.app.state.settings)
    if operation in {"sync", "login"}:
        from .desktop_sync import execute

        with httpx.Client(
            base_url=gate.origin,
            cookies={gate.cookie: gate.token},
            headers={"Origin": gate.origin},
            trust_env=False,
            timeout=httpx.Timeout(90, connect=10),
        ) as client:
            return execute(command, local=client, workspace=workspace.parent)
    return {"status": "error", "message": "无法识别的桌面操作。"}


def _respond(message: dict) -> None:
    # Use a single private stream for all replies, independent of OS console encoding.
    payload = json.dumps(message, ensure_ascii=False, allow_nan=False)
    sys.__stdout__.buffer.write(payload.encode("utf-8") + b"\n")
    sys.__stdout__.buffer.flush()


def _control(server: uvicorn.Server, gate: LocalGate, workspace: Path, lines) -> None:
    # Keep listening for EOF even while a sync operation waits on a remote API.
    requests: queue.Queue[dict] = queue.Queue(maxsize=4)

    def process_commands():
        while True:
            command = requests.get()
            try:
                _respond(_handle(command, gate, workspace))
            except Exception:
                _respond({"status": "error", "message": "桌面操作失败。请检查本机环境和连接。"})
            finally:
                del command

    threading.Thread(target=process_commands, daemon=True, name="desktop-commands").start()
    try:
        for line in lines:
            if line == b"shutdown":
                break
            try:
                command = json.loads(line)
            except (ValueError, RecursionError):
                command = {}
            if not isinstance(command, dict):
                command = {}
            if command.get("command") == "shutdown":
                break
            requests.put_nowait(command)
            del command, line
    except (OSError, ValueError, queue.Full):
        pass
    finally:
        server.should_exit = True
        # A blocked browser connection, model stream or library finalizer must
        # not leave this private server alive after the native owner disappears.
        threading.Timer(9, os._exit, args=(1,)).start()


def _serve(hello: dict, lines) -> int:
    from .desktop_workspace import WorkspaceError, close_local_session, open_workspace

    workspace = Path(hello["workspace"])
    web = Path(hello["web"])
    if not web.is_absolute() or not (web / "index.html").is_file():
        raise WorkspaceError("桌面界面资源缺失。请检查安装包。")
    if not all(re.fullmatch("[a-fA-F0-9]{64}", hello[name]) for name in ("ticket", "secret")):
        raise WorkspaceError("系统密钥或一次性凭证无效。")
    if hello["secret"] == hello["ticket"]:
        raise WorkspaceError("系统密钥与一次性凭证必须独立。")
    key = bytes.fromhex(hello.pop("secret"))
    ticket = hello.pop("ticket")
    with open_workspace(workspace, key), socket.socket() as listener:
        listener.bind((HOST, 0))
        port = listener.getsockname()[1]
        gate = _make_app(port, workspace, web, key, ticket)
        os.environ.pop("OMM_SECRET_KEY", None)

        class DesktopServer(uvicorn.Server):
            async def startup(self, sockets=None):
                await super().startup(sockets=sockets)
                if not self.started:
                    return
                _respond({"status": "ready", "port": port})
                threading.Thread(
                    target=_control,
                    args=(self, gate, workspace, lines),
                    name="desktop-native-control",
                    daemon=True,
                ).start()

        config = uvicorn.Config(
            gate,
            host=HOST,
            port=port,
            proxy_headers=False,
            server_header=False,
            access_log=False,
            log_config=None,
            ws="none",
            timeout_graceful_shutdown=2,
        )
        server = DesktopServer(config)
        try:
            server.run(sockets=[listener])
        finally:
            # A killed process also loses its in-memory token; the next boot
            # invalidates every previous hash before accepting requests.
            db = gate.app.state.db
            try:
                close_local_session(db, gate.token)
            finally:
                db.dispose()
        if not server.started:
            raise WorkspaceError("本地服务启动失败。")
    return 0


def main() -> int:
    _environment()
    sys.stdout = sys.stderr
    # A child process must never leak request bodies, launch URLs, model
    # credentials or data filenames through uvicorn/SQLAlchemy logging.
    logging.disable(logging.CRITICAL)
    from .desktop_workspace import WorkspaceError

    try:
        # A child inheriting stdin could read control frames and would also
        # block on Windows while our control thread has a pending pipe read.
        with os.fdopen(os.dup(sys.stdin.fileno()), "rb", buffering=0) as control:
            with open(os.devnull, "rb") as empty:
                os.dup2(empty.fileno(), sys.stdin.fileno())
            lines = _lines(control.fileno())
            return _serve(json.loads(next(lines)), lines)
    except WorkspaceError as exc:
        _respond({"status": "error", "message": str(exc)})
    except Exception as exc:
        # Native diagnostics record the exception type, never its arguments.
        print(f"Desktop host error ({type(exc).__name__})", file=sys.stderr)
        _respond({"status": "error", "message": "无法打开本地工作区。请检查权限和运行环境。"})
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
