"""Turn-local provenance checks. Only native knowledge tool receipts are authoritative."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from omm_agent_skills.citation_evidence import REASONS, check_claim, sentences

SCOPE_LABELS = {
    "problem_summary": "赛题概要",
    "problem_text": "题目原文",
    "paper_metadata": "论文目录信息",
    "paper_summary": "论文摘要记录",
    "method_guide": "方法指南",
}

# Match the actual ASCII card namespace, including bare IDs and Markdown links.
# Do not rewrite IDs inside an unrelated URL or turn a partial slug into a hit.
_KEY = r"(?<![A-Za-z0-9_/])(?:problem|paper|method|pitfall):[A-Za-z0-9_-]+"
_REFERENCE = re.compile(
    rf"\[(?P<link>{_KEY})\]\((?P<url>[^)\n]*)\)"
    rf"|(?:\[(?P<bracket>{_KEY})\]|(?P<bare>{_KEY}))"
    r"(?:(?:[ \t,，。·]*(?:来源(?:网址|链接)?|原文链接|[Ss]ource)[：: \t]+\[?)"
    r"(?P<address>https?://[^\s\]）)，。；]+))?"
)
_PAPER_CLAIM = re.compile(
    r"(?:已(?:经)?|我(?:们)?|经|通过|根据|依据|据)(?:仔细|完整|读|通读|阅读|读过|读完|查看|查阅|浏览|核对|读了|看过|已|了|\s){0,6}"
    r"(?:该|这篇|此|的|论文|文章|报告|\s){0,6}全文"
    r"|(?:论文|文章)?全文(?:中)?(?:明确)?(?:表明|显示|指出|写道|提到|证明|可知)"
    r"|\b(?:i|we)\s+(?:have\s+)?(?:read|reviewed)\s+(?:the\s+)?full[- ]text\b",
    re.I,
)
_NEGATION = re.compile(
    r"未|没|不能|无法|不应|不可|并非|不代表|不表示|不足以|尚无|不等于|是否|假如|如果|并不|并无"
)
# Keep any one unterminated line bounded without releasing an unchecked prefix.
_MAX_LINE = 64 * 1024


def _source_url(card: dict[str, Any]) -> str:
    url = card.get("source_url", "")
    if not url.startswith(("https://", "http://")):
        return ""
    return quote(url, safe=":/#?&=%+@,;!$*~-_.")


def _overclaims(text: str) -> bool:
    for match in _PAPER_CLAIM.finditer(text):
        prefix = re.split(r"[。！？\n，,]", text[max(0, match.start() - 24) : match.start()])[-1]
        if not _NEGATION.search(prefix) and not text[match.end() :].lstrip().startswith(
            ("吗", "？", "?")
        ):
            return True
    return False


@dataclass
class KnowledgeCitations:
    """A fresh instance per reply, never populated from user text or client tools."""

    active: bool = False
    cards: dict[str, dict[str, Any]] = field(default_factory=dict)
    cited: set[str] = field(default_factory=set)
    corrections: dict[str, int] = field(default_factory=dict)
    mixed_sources: bool = False
    _fence: str = ""
    _excerpts: dict[str, str] = field(default_factory=dict, repr=False)

    def record(self, card: dict[str, Any], *, read: bool) -> None:
        self.active = True
        key = card["id"]
        if not read and key in self.cards:
            return
        self.cards[key] = {
            name: card[name]
            for name in (
                "id",
                "source_id",
                "source_url",
                "source_loc",
                "evidence_scope",
                "record_sha256",
                "source_sha256",
                "dataset_version",
                "title_is_fallback",
                "truncated",
            )
            if name in card
        }
        self.cards[key]["read"] = read
        # Never include article text in the persisted citation metadata.
        excerpt = card.get("excerpt")
        self._excerpts[key] = (
            excerpt[:3600] if read and card.get("evidence_scope") != "paper_metadata"
            and isinstance(excerpt, str) else ""
        )

    def _flag(self, issue: str) -> None:
        self.corrections[issue] = self.corrections.get(issue, 0) + 1

    def _reference(self, match: re.Match[str]) -> str:
        key = match["link"] or match["bracket"] or match["bare"]
        card = self.cards.get(key)
        if not card:
            self._flag("unobserved")
            return "（未找到对应的本地依据）"
        self.cited.add(key)
        target = match["url"] if match["link"] else match["address"]
        if target is not None:
            url = _source_url(card)
            if not url or url != target:
                self._flag("source_mismatch")
                if match["address"] and url:
                    return match[0][: -len(target)] + url
                return f"[{key}]({url})" if url else f"[{key}]"
        return match[0]

    def _line(self, text: str) -> str:
        if not text:
            return ""
        # A code example can contain literal sample IDs. Do not edit it.
        fence = re.match(r"^ {0,3}(\x60{3,}|~{3,})", text)
        if self._fence:
            if text.strip().startswith(self._fence) and not text.strip().strip(self._fence[0]):
                self._fence = ""
            return text
        if fence:
            self._fence = fence[1]
            return text
        local_paper = any(k.startswith("paper:") for k in self.cards)
        if "paper:" in text or (local_paper and not self.mixed_sources):
            # Check only explicit full-text claims, not the truth of every sentence.
            pieces = re.split(r"(?<=[。！？])|(?<=[.!?])(?=[\s\u4e00-\u9fff])", text)
            for i, piece in enumerate(pieces):
                if _overclaims(piece):
                    self._flag("paper_scope")
                    pieces[i] = "本轮本地资料仅含论文目录或摘要，无法据此核实全文内容。"
            text = "".join(pieces)
        checked = _REFERENCE.sub(self._reference, text)
        if not _REFERENCE.search(checked):
            return checked
        return "".join(self._claim(part) for part in sentences(checked, _REFERENCE))

    def _claim(self, sentence: str) -> str:
        plain = re.sub(r"`[^`\n]*`", "", sentence)
        keys = list(dict.fromkeys(
            match["link"] or match["bracket"] or match["bare"]
            for match in _REFERENCE.finditer(plain)
        ))
        if not keys or any(k not in self.cards for k in keys):
            return sentence
        issue = check_claim(_REFERENCE.sub("", plain), [self._excerpts.get(k, "") for k in keys])
        if not issue:
            return sentence
        self._flag(issue)
        # Preserve the source trail even when withholding an unsupported assertion.
        refs = []
        for key in keys:
            url = _source_url(self.cards[key])
            refs.append(f"[{key}]({url})" if url else f"[{key}]")
        return f"（{REASONS[issue]}）{' '.join(refs)}。"

    def _finish(self, *, complete: bool) -> tuple[str, dict[str, Any]]:
        sources = []
        notes = []
        search_only = not self.cited and not any(c["read"] for c in self.cards.values())
        for key, card in self.cards.items():
            cited = key in self.cited
            if not card["read"] and not cited and not search_only:
                continue
            sources.append({**card, "cited": cited})
            if (
                not cited
                or not card["read"]
                or key.startswith("paper:")
                or card.get("truncated")
                or card.get("title_is_fallback")
            ):
                scope = SCOPE_LABELS.get(card.get("evidence_scope", ""), "知识卡片")
                if not card["read"]:
                    scope = "仅检索 · " + scope
                if card.get("title_is_fallback"):
                    scope += " · 题名缺失"
                if card.get("truncated"):
                    scope += " · 节选"
                url = _source_url(card)
                ref = f"[{key}]({url})" if url else f"[{key}]"
                notes.append(f"{ref}（{scope}）")
        tail = (
            "\n\n本轮本地资料　" + "、".join(notes[:6])
            if complete and notes and not self._fence
            else ""
        )
        return tail, {
            "sources": sources,
            "corrections": dict(self.corrections),
            "complete": complete,
        }

    def check(self, text: str) -> tuple[str, dict[str, Any]]:
        """Use identical handling for synchronous and streamed answers."""
        if not self.active:
            return text, {}
        events = self.stream(iter([{"type": "delta", "text": text}, {"type": "done"}]))
        chunks = []
        meta = {}
        for event in events:
            if event["type"] == "delta":
                chunks.append(event["text"])
            elif event["type"] == "meta":
                meta["knowledge_citations"] = event["knowledge_citations"]
        return "".join(chunks), meta

    def stream(self, events: Iterator[dict[str, Any]]) -> Iterator[dict[str, Any]]:
        if not self.active:
            yield from events
            return
        pending: list[str] = []
        length = 0
        has_text = False
        try:
            for event in events:
                kind = event["type"]
                if kind == "delta":
                    # Join split IDs and Markdown destinations before publishing.
                    # Yield even while waiting for a newline so stop still works.
                    output = []
                    parts = event["text"].split("\n")
                    for i, part in enumerate(parts):
                        if i:
                            if length <= _MAX_LINE:
                                output.append(self._line("".join(pending)))
                            output.append("\n")
                            pending.clear()
                            length = 0
                        if length <= _MAX_LINE:
                            length += len(part)
                            if length > _MAX_LINE:
                                self._flag("line_too_long")
                                output.append("（单行内容过长，已省略）")
                                pending.clear()
                            elif part:
                                pending.append(part)
                        has_text |= bool(part.strip())
                    yield {"type": "delta", "text": "".join(output)}
                elif kind in ("done", "error"):
                    last = self._line("".join(pending))
                    tail, report = self._finish(complete=has_text and kind == "done")
                    if last or tail:
                        yield {"type": "delta", "text": last + tail}
                    yield {"type": "meta", "knowledge_citations": report}
                    yield event
                    return
                else:
                    yield event
        finally:
            if hasattr(events, "close"):
                events.close()
