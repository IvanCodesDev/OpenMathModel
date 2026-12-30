"""Read-only public web research. Search candidates and actually read pages stay distinct."""

from __future__ import annotations

import http.client
import gzip
import hashlib
import io
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import Message
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit

from .citation_evidence import citation_requests, user_doi_request, verify_citation


class WebReadError(ValueError):
    """A user-facing limitation; never include credentials or provider response bodies."""


class UnusableAddress(WebReadError):
    """This address must also be excluded from displayed search results."""


PAGE_LIMIT = 2
BYTE_LIMIT = 4 * 1024 * 1024
_URL = re.compile(r"""https?://[^\s<>"'【】《》，。；！？、（）]+""", re.I)
_OFF = re.compile(r"(?:不要|别|不必|无需|禁止|不开启|关闭|不允许|不)\s*(?:联网|上网|搜索网页)|(?:仅|只)(?:根据|使用|用)(?:附件|本地)|do not (?:browse|search the web)|offline only", re.I)
_SEARCH = re.compile(r"(?:联网|上网|网上)(?:查找|查询|核实|核对|查证|搜索|检索|获取|搜|查)(?:一下)?|(?:搜索|检索)(?:网页|互联网|全网)|(?:search (?:the )?web(?: for)?|look up online)", re.I)
_GENERAL_SEARCH = re.compile(r"^(?:请|麻烦)?(?:你)?(?:帮我)?\s*(?:搜索(?:一下)?|搜一下|搜一搜|检索一下|search for)\s*", re.I)
_CURRENT = re.compile(r"(?:今年|最新|现行|current|latest).{0,32}(?:官方|公告|通知|标准|赛程|截止|版本|政策|guideline|deadline|release|version)|(?:官方|官网).{0,12}(?:通知|公告|截止)|(?:查一下|查找|核实|核对).{0,32}(?:公开来源|官网|出处|报名时间|截止日期)", re.I)
_LOCAL = re.compile(r"(?:这份?|上传的|我的|本地|上述)(?:附件|文件|文档|报价|记录)|对话记录|聊天记录|项目文件|知识库|(?:翻译|润色|改写|排版|translate|rewrite)", re.I)


@dataclass(frozen=True)
class ResearchRequest:
    urls: tuple[str, ...] = ()
    query: str = ""
    notice: str = ""


def _web_allowed(selected: bool | None) -> bool:
    # The desktop checkbox is per turn. Only legacy server clients infer intent from text.
    return selected is True or (selected is None and os.getenv("OMM_DESKTOP_SIDECAR") != "1")


def research_request(question: str, selected: bool | None = None) -> ResearchRequest | None:
    """Only user-authored text enters this decision. Never derive a query from attachments."""
    if not _web_allowed(selected) or not question.strip() or _OFF.search(question):
        return None
    urls = tuple(dict.fromkeys(u.rstrip(".,;:!?)]}") for u in _URL.findall(question)))
    if urls:
        return ResearchRequest(urls=urls[:PAGE_LIMIT])
    if user_doi_request(question):
        return ResearchRequest()
    explicit = _SEARCH.search(question)
    if not explicit:
        if not selected and _LOCAL.search(question):
            return None
        explicit = _GENERAL_SEARCH.search(question)
        if not selected and not explicit and not _CURRENT.search(question):
            return None
    # Send a short topic, not the whole chat or a pasted multi-paragraph problem.
    topic = question[explicit.end():].strip(" ：:，,") if explicit else question.strip()
    if not topic and explicit:
        topic = question[:explicit.start()].strip(" ，,。")
    topic = re.split(r"[。！？!?\r\n；;]|[，,]\s*(?:然后|再帮|并据|并为|建立|据此)", topic, maxsplit=1)[0]
    topic = re.sub(r"^(?:请帮我|请|帮我|查一下|找到)\s*", "", topic).strip()
    if not topic or len(topic) > 160 or re.search(r"@|\b\d{11,}\b|密钥|密码|api[_ -]?key|Bearer\s", topic, re.I):
        return ResearchRequest(notice="请提供简短的公开检索关键词或来源链接。")
    return ResearchRequest(query=topic)


def _public_target(url: str) -> tuple[str, str, int, str]:
    if len(url) > 2048 or any(ord(c) < 33 or c in '\\{}<>"' for c in url):
        raise WebReadError("链接格式无效。")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
        raise WebReadError("仅支持公开 HTTP 或 HTTPS 链接。")
    if any(k.lower() in {"token", "access_token", "api_key", "apikey", "password", "sig", "signature",
                         "x-amz-credential", "x-amz-signature", "x-goog-credential", "x-goog-signature"}
           for k, _ in parse_qsl(parts.query)):
        raise WebReadError("请提供不含凭据的公开链接。")
    host = parts.hostname.encode("idna").decode("ascii").rstrip(".")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    if port not in {80, 443} or "%" in host or host == "localhost" or host.endswith((".local", ".localhost")):
        raise WebReadError("仅可读取公网网页。")
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(parts.query, safe="&=;%:@!$'()*+,/?-._~")
    return parts.scheme, host, port, path + ("?" + query if query else "")


def _addresses(host: str, port: int) -> list[str]:
    addrs = list(dict.fromkeys(i[4][0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
    for address in addrs:
        ip = ipaddress.ip_address(address)
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or
                isinstance(ip, ipaddress.IPv6Address) and (
                    ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip in ipaddress.ip_network("64:ff9b::/96")
                )):
            raise UnusableAddress("链接未指向可访问的公网地址。")
    if not addrs:
        raise WebReadError("未找到可访问的公网地址。")
    return addrs


def _download(url: str, deadline: float, *, search_key: str = "", exa_request: bytes | None = None) -> tuple[str, Message, bytes]:
    # Connect to the checked address. HTTP Host and TLS SNI still use the original hostname.
    for _ in range(4):
        scheme, host, port, path = _public_target(url)
        headers = {"User-Agent": "OpenMathModel/1.0 (public research)", "Accept-Encoding": "identity"}
        if exa_request is not None:
            if (scheme, host, port, path) != ("https", "mcp.exa.ai", 443, "/mcp"):
                raise WebReadError("搜索服务地址无效。")
            headers.update({"Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
        if search_key:
            if (scheme, host, port) != ("https", "api.search.brave.com", 443):
                raise WebReadError("搜索服务地址无效。")
            headers["X-Subscription-Token"] = search_key
            headers["Accept"] = "application/json"
        addresses = _addresses(host, port)
        conn = http.client.HTTPConnection(host, port)
        try:
            for addr in addresses:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise WebReadError("读取网页超时。")
                try:
                    conn.sock = socket.create_connection((addr, port), timeout=min(5, left))
                    break
                except OSError:
                    continue
            if conn.sock is None:
                raise WebReadError("未能连接到来源网站。")
            if scheme == "https":
                conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=host)
            # http.client's default port for this connection class is 80, even for TLS.
            authority = f"[{host}]" if ":" in host else host
            headers["Host"] = authority if port == (443 if scheme == "https" else 80) else f"{authority}:{port}"
            conn.request("POST" if exa_request is not None else "GET", path, body=exa_request, headers=headers)
            with conn.getresponse() as res:
                if res.status in {301, 302, 303, 307, 308}:
                    location = res.getheader("Location")
                    if not location or search_key or exa_request is not None:
                        raise WebReadError("来源返回了无法使用的跳转。")
                    url = urljoin(url, location)
                    continue
                if res.status == 429 and (exa_request is not None or search_key):
                    raise WebReadError("搜索服务已达调用限额，请稍后再试。")
                if res.status != 200:
                    raise WebReadError(f"来源返回 HTTP {res.status}。")
                encoding = res.getheader("Content-Encoding", "identity").lower()
                if encoding not in {"identity", "gzip"}:
                    raise WebReadError("来源使用了暂不支持的压缩格式。")
                data = bytearray()
                while len(data) <= BYTE_LIMIT:
                    if time.monotonic() >= deadline:
                        raise WebReadError("读取网页超时。")
                    chunk = res.read1(min(65536, BYTE_LIMIT + 1 - len(data)))
                    if not chunk:
                        if encoding == "gzip":
                            with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
                                decoded = compressed.read(BYTE_LIMIT + 1)
                            if len(decoded) > BYTE_LIMIT:
                                raise WebReadError("来源文件超过可读取的大小。")
                        else:
                            decoded = bytes(data)
                        return f"{scheme}://{headers['Host']}{path}", res.headers, decoded
                    data.extend(chunk)
                raise WebReadError("来源文件超过可读取的大小。")
        finally:
            conn.close()
    raise WebReadError("来源跳转次数过多。")


class _Article(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title: list[str] = []
        self.body: list[str] = []
        self.main_text: list[str] = []
        self.main_depth = 0
        self.in_title = False
        self.hidden = 0
        self.date = ""
        self.citation_doi = ""
        self.pdf_url = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript", "svg", "template", "nav", "aside", "footer"}:
            self.hidden += 1
        elif tag in {"main", "article"}:
            self.main_depth += 1
        elif tag == "title":
            self.in_title = True
        elif tag == "meta":
            meta = dict(attrs)
            name = (meta.get("property") or meta.get("name") or "").lower()
            if name in {"article:published_time", "datepublished", "citation_publication_date"}:
                self.date = (meta.get("content") or "")[:64]
            elif name == "citation_doi":
                self.citation_doi = (meta.get("content") or "").strip()
            elif name == "citation_pdf_url":
                self.pdf_url = (meta.get("content") or "").strip()
        if not self.hidden and tag in {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "article", "main", "section"}:
            self.body.append("\n")
            if self.main_depth:
                self.main_text.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript", "svg", "template", "nav", "aside", "footer"}:
            self.hidden = max(0, self.hidden - 1)
        if tag in {"article", "main"}:
            self.main_depth = max(0, self.main_depth - 1)
        if tag == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.hidden:
            return
        if self.in_title:
            self.title.append(data)
            return
        normalized = re.sub(r"\s+", " ", data)
        self.body.append(normalized)
        if self.main_depth:
            self.main_text.append(normalized)


def _page(url: str, deadline: float) -> dict[str, str]:
    final, headers, body = _download(url, deadline)
    mime = headers.get_content_type()
    title, published = "", ""
    metadata: dict[str, str] = {}
    if mime == "application/pdf" or body.startswith(b"%PDF-"):
        try:
            proc = subprocess.run(
                [sys.executable, "-I", str(Path(__file__).with_name("web_pdf.py"))],
                input=body, capture_output=True, timeout=max(0.1, min(8, deadline - time.monotonic())),
                env={k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ},
                check=True,
            )
            title, content = json.loads(proc.stdout)
        except (subprocess.SubprocessError, ValueError) as exc:
            raise WebReadError("PDF 正文未能提取。") from exc
    elif mime in {"text/html", "application/xhtml+xml", "text/plain", "text/csv", "text/tab-separated-values", "application/json"} or mime.endswith("+json"):
        charset = headers.get_content_charset()
        if not charset:
            match = re.search(rb"""charset\s*=\s*["']?([a-zA-Z0-9_-]+)""", body[:2048], re.I)
            charset = match[1].decode("ascii") if match else "utf-8-sig"
        try:
            content = body.decode(charset, errors="replace")
        except (LookupError, ValueError):
            content = body.decode("utf-8", errors="replace")
        if mime in {"text/html", "application/xhtml+xml"}:
            article = _Article()
            article.feed(content)
            article.close()
            title = " ".join("".join(article.title).split())
            content = "".join(article.main_text).strip() or "".join(article.body)
            published = article.date
            if article.citation_doi:
                metadata["citation_doi"] = article.citation_doi
            if article.pdf_url:
                metadata["pdf_url"] = urljoin(final, article.pdf_url)
    else:
        raise WebReadError("来源内容类型暂不支持。")
    excerpt = "\n".join(line for line in (" ".join(t.split()) for t in content.splitlines()) if line)[:60000]
    if not excerpt:
        raise WebReadError("来源没有可读取的正文。")
    return {"url": final, "title": (title or urlsplit(final).hostname or final)[:200],
            "excerpt": excerpt, "published": published, "accessed": _now(), "kind": "page",
            "media_type": mime, "document_sha256": hashlib.sha256(body).hexdigest(), **metadata}


def _excerpt(text: str, question: str) -> str:
    topic = _URL.sub("", question).lower()
    words = set(re.findall(r"[a-z0-9]{3,}", topic))
    words.update(re.findall(r"(?=([\u3400-\u9fff]{2}))", topic))
    if not words or len(text) <= 400:
        return text[:6000]
    lines = text.splitlines()
    best = max(range(len(lines)), key=lambda n: sum(word in lines[n].lower() for word in words))
    if not any(word in lines[best].lower() for word in words):
        return text[:6000]
    return "\n".join(lines[max(0, best - 1):best + 26])[:6000]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _exa_results(query: str, deadline: float) -> list[dict[str, str]]:
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "web_search_exa", "arguments": {"query": query, "numResults": PAGE_LIMIT}}}
    _, headers, body = _download("https://mcp.exa.ai/mcp", deadline, exa_request=json.dumps(request).encode())
    if headers.get_content_type() == "text/event-stream":
        frames = (json.loads(line[5:]) for line in body.splitlines() if line.startswith(b"data:"))
        message = next((f for f in frames if f.get("id") == 1), {})
    else:
        message = json.loads(body)
    result = message.get("result")
    if not isinstance(result, dict) or result.get("isError"):
        raise WebReadError("公开搜索服务暂不可用，请稍后再试。")
    results = []
    for block in result.get("content", []):
        if block.get("type") != "text":
            continue
        for record in re.split(r"(?m)^Title: ", block["text"])[1:]:
            title, _, fields = record.partition("\n")
            url = re.search(r"(?m)^URL: (https?://\S+)", fields)
            if url:
                excerpt = re.split(r"(?m)^(?:Highlights|Text|Snippet):\s*", fields, maxsplit=1)
                results.append({"title": title.strip() if title.strip() != "N/A" else "", "url": url[1],
                                "description": excerpt[1][:500] if len(excerpt) > 1 else ""})
    return results


def _search(query: str, key: str, deadline: float) -> list[dict[str, str]]:
    if key:
        url = "https://api.search.brave.com/res/v1/web/search?" + urlencode({"q": query, "count": 5})
        _, _, body = _download(url, deadline, search_key=key)
        results = json.loads(body).get("web", {}).get("results", [])
    else:
        results = _exa_results(query, deadline)
    candidates = []
    for item in results:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            continue
        try:
            _public_target(item["url"])
        except ValueError:
            continue
        if item["url"] in {c["url"] for c in candidates}:
            continue
        snippet = _Article()
        snippet.feed(str(item.get("description") or ""))
        candidates.append({"url": item["url"], "title": str(item.get("title") or item["url"])[:200],
                           "excerpt": "".join(snippet.body)[:500], "published": "",
                           "accessed": _now(), "kind": "snippet"})
        if len(candidates) == PAGE_LIMIT:
            break
    return candidates


@dataclass(frozen=True)
class PublicWeb:
    enabled: bool = True
    search_key: str = field(default="", repr=False)

    @classmethod
    def from_environment(cls) -> PublicWeb:
        enabled = os.environ.get("OMM_WEB_RESEARCH_ENABLED", "true").strip().lower() in {"true", "1", "on", "yes"}
        return cls(enabled, os.environ.get("OMM_BRAVE_SEARCH_API_KEY", "").strip())

    def research(self, question: str, *, selected: bool | None = None,
                 materials: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        citation_input = citation_requests(question, materials or []) if (
            self.enabled and _web_allowed(selected) and not _OFF.search(question)
            and (selected or user_doi_request(question) or _SEARCH.search(question) or _URL.search(question))
        ) else None
        if citation_input is not None:
            requests, notes = citation_input
            deadline = time.monotonic() + 22
            checks = [verify_citation(item, deadline, _download, _page) for item in requests[:PAGE_LIMIT]]
            if len(requests) > PAGE_LIMIT:
                notes.append(f"本次核对前 {PAGE_LIMIT} 条，其余 {len(requests)-PAGE_LIMIT} 条尚未核对。")
            return {"sources": [], "notes": notes, "citation_checks": checks}
        plan = research_request(question, selected)
        if plan is None:
            return None
        evidence: dict[str, Any] = {"sources": [], "notes": []}
        notes = evidence["notes"]
        if not self.enabled or plan.notice or (plan.query and not self.search_key and selected is not True):
            notes.append("当前服务已关闭联网查证。" if not self.enabled else plan.notice or
                         "当前服务尚未配置搜索 Key。提供公开链接后可以直接查阅原文。")
            return evidence
        deadline = time.monotonic() + 22
        candidates = [{"url": u} for u in plan.urls]
        try:
            if plan.query:
                candidates = _search(plan.query, self.search_key, deadline)
                if not candidates:
                    notes.append("未找到匹配的公开来源。")
            for candidate in candidates:
                try:
                    page = _page(candidate["url"], deadline)
                    text = page["excerpt"]
                    page["excerpt"] = _excerpt(text, question)
                    start = text.index(page["excerpt"])
                    page["locator"] = f"extracted-text[{start}:{start + len(page['excerpt'])}]"
                    page["excerpt_sha256"] = hashlib.sha256(page["excerpt"].encode()).hexdigest()
                    evidence["sources"].append(page)
                except (OSError, EOFError, ValueError, http.client.HTTPException) as exc:
                    notes.append(str(exc) if isinstance(exc, WebReadError) else "未能读取网页原文。")
                    if candidate.get("kind") == "snippet" and not isinstance(exc, UnusableAddress):
                        evidence["sources"].append(candidate)
        except (OSError, EOFError, ValueError, http.client.HTTPException, AttributeError, TypeError) as exc:
            notes.append(str(exc) if isinstance(exc, WebReadError) else "搜索服务暂不可用。")
        return evidence
