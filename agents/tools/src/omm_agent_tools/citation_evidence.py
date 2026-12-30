"""Check a proposed citation against a DOI registration and a publisher's readable text."""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import unicodedata
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlsplit

UTC = timezone.utc  # noqa: UP017 (Python 3.10)

_DOI = re.compile(r"(?<![A-Za-z0-9])10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.I)
_CITATION = re.compile(
    r"(?:核对|核实|验证|查证|核验|查阅|核查|核准|verify|check|look up).{0,48}"
    r"(?:DOI|引用|引文|原文|文献|作者|论文|citation|reference|author|quote)"
    r"|(?:DOI|引用|文献|引文|作者).{0,24}(?:核对|查证|核验|查阅|核查)",
    re.I,
)
_ERRORS = (OSError, EOFError, ValueError, http.client.HTTPException)


def _dois(text: str) -> list[str]:
    result = []
    for match in _DOI.finditer(text):
        doi = match[0].lower().rstrip(".,;:")
        while doi.endswith(")") and doi.count(")") > doi.count("("):
            doi = doi[:-1]
        if len(doi) <= 255 and doi not in result:
            result.append(doi)
    return result


def user_doi_request(question: str) -> bool:
    return bool(_CITATION.search(question) and _dois(question))


def _label(text: str, names: str) -> str:
    match = re.search(rf"(?im)^\s*(?:{names})\s*[:：]\s*([^\r\n]+)", text)  # noqa: RUF001
    return match[1].strip() if match else ""


def citation_requests(
    question: str, materials: list[dict[str, Any]]
) -> tuple[list[dict], list[str]] | None:
    if not _CITATION.search(question):
        return None
    inputs = []
    notes: list[str] = []
    for item in [{"excerpt": question, "name": "用户请求"}, *materials]:
        if not isinstance(item, dict):
            continue
        text = str(item.get("excerpt") or "")[:60000]
        direct = str(item.get("doi") or "")
        dois = _dois(direct or text)
        name = str(item.get("name") or item.get("title") or "项目资料")[:220]
        if not dois:
            if name != "用户请求":
                notes.append(f"《{name}》的可读材料未检出 DOI。")
            continue
        authors = item.get("authors") or _label(text, "authors?|作者")
        if isinstance(authors, str):
            authors = re.split(r"\s*(?:[;；、]|\s+and\s+)\s*", authors, flags=re.I)  # noqa: RUF001
        authors = (
            [str(a).strip() for a in authors if isinstance(a, str) and a.strip()]
            if isinstance(authors, list)
            else []
        )
        proposed = str(
            item.get("quote") or _label(text, "拟引用原文|拟引原文|拟引用|引文|quote|quotation")
        )
        proposed = proposed.strip().strip('“”"').strip()
        if len(dois) > 1 and (authors or proposed):
            notes.append(f"《{name}》含多个 DOI。请分别提供各条的作者或引文。")
            continue
        for doi in dois:
            candidate = {
                "material": name,
                "doi": doi,
                "expected_authors": authors,
                "proposed_quote": proposed,
            }
            if candidate not in inputs:
                inputs.append(candidate)
    return (inputs, notes) if inputs or notes else None


def _norm_name(name: str) -> str:
    name = unicodedata.normalize("NFKC", name).casefold()
    return " ".join(sorted(re.findall(r"[^\W_]+", name)))


def _quote_check(page: dict[str, str], proposed: str, doi: str) -> dict[str, Any]:
    result = {k: page[k] for k in ("url", "document_sha256", "accessed", "media_type")}
    if page.get("citation_doi") and _dois(page["citation_doi"]) != [doi]:
        return {**result, "status": "publisher_doi_mismatch"}
    text = " ".join(page["excerpt"].split())
    quote_text = " ".join(proposed.split())
    start = text.find(quote_text)
    if start < 0:
        return {**result, "status": "not_found_in_read_text"}
    return {
        **result,
        "status": "matched",
        "text": quote_text,
        "locator": f"whitespace-normalized-text[{start}:{start + len(quote_text)}]",
        "excerpt_sha256": hashlib.sha256(quote_text.encode()).hexdigest(),
    }


def verify_citation(item: dict, deadline: float, download: Callable, read_page: Callable) -> dict:
    doi = item["doi"]
    result = {
        **item,
        "status": "unverified",
        "doi_status": "unverified",
        "author_status": "not_checked" if item["expected_authors"] else "not_supplied",
        "quote_status": "not_checked" if item["proposed_quote"] else "not_supplied",
    }
    registry = "https://api.crossref.org/works/" + quote(doi, safe="/")
    try:
        final, _, body = download(registry, deadline)
        if urlsplit(final).hostname != "api.crossref.org":
            return {**result, "reason": "DOI 登记响应未来自 Crossref。"}
        payload = json.loads(body)
        record = payload.get("message") if isinstance(payload, dict) else None
        if not isinstance(record, dict) or str(record.get("DOI") or "").casefold() != doi:
            return {**result, "reason": "登记记录没有返回相同 DOI。"}
        titles = record.get("title") or []
        title = (
            titles[0] if isinstance(titles, list) and titles and isinstance(titles[0], str) else ""
        )
        authors = []
        for person in record.get("author") or []:
            if isinstance(person, dict):
                name = person.get("name") or " ".join(
                    str(person[k]) for k in ("given", "family") if person.get(k)
                )
                if isinstance(name, str) and name.strip():
                    authors.append(name.strip())
        result.update(
            doi_status="matched",
            record={
                "title": title,
                "authors": authors,
                "doi": doi,
                "url": final,
                "document_sha256": hashlib.sha256(body).hexdigest(),
                "accessed": datetime.now(UTC).isoformat(timespec="seconds"),
            },
        )
    except _ERRORS as exc:
        return {
            **result,
            "reason": str(exc)
            if type(exc).__name__ == "WebReadError"
            else "无法读取 DOI 登记记录。",
        }
    expected = item["expected_authors"]
    if expected:
        result["author_status"] = (
            "not_in_registry"
            if not authors
            else "matched"
            if [_norm_name(a) for a in expected] == [_norm_name(a) for a in authors]
            else "mismatch"
        )
    proposed = item["proposed_quote"]
    if proposed:
        resource = record.get("resource")
        primary = resource.get("primary") if isinstance(resource, dict) else None
        url = primary.get("URL") if isinstance(primary, dict) else None
        if not isinstance(url, str) or not url:
            url = "https://doi.org/" + quote(doi, safe="/")
        try:
            page = read_page(url, deadline)
            passage = _quote_check(page, proposed, doi)
            if passage["status"] == "not_found_in_read_text" and page.get("pdf_url"):
                passage = _quote_check(read_page(page["pdf_url"], deadline), proposed, doi)
            result.update(passage=passage, quote_status=passage["status"])
        except _ERRORS:
            result["quote_status"] = "source_unavailable"
    acceptable = {"matched", "not_supplied"}
    if title and result["author_status"] in acceptable and result["quote_status"] in acceptable:
        result["status"] = "verified" if proposed else "metadata_verified"
    return result
