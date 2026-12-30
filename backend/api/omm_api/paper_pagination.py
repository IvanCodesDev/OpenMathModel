"""用编辑器的离线排版包生成终审 PDF，测量正文与各章所在的物理页。"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.orm import Session

from omm_agent_skills.nodes import render_paper_markdown
from omm_agent_skills.paper_audit import figure_links, figure_link_name
from .blobstore import local_content_digest
from .orm import ArtifactRow
from .paper_balance import LAYOUT_CHECK, inspect_print_layout
from .paper_export import DevtoolsCall, find_chromium, guard_print_html, run_chromium


def _key(text: str) -> str:
    return re.sub(r"[\s\u200b\ufeff]", "", text)


_INLINE_TEX = re.compile(r"(?<![\\$])\$(?!\$)([^$\r\n]{1,2048})(?<!\\)\$(?!\$)")
_MATH_COMMAND = re.compile(r"\\(?:[dt]?frac|sqrt|sum|prod|int|times|cdot|approx|leq|geq)\b")


def _print_math(text: str, *, editor_fences: bool = False) -> str:
    """The print bundle requires tight delimiters. Keep the stored source intact."""
    def tighten(match: re.Match[str]) -> str:
        body = match[1].strip(" \t")
        return "$" + body + "$" if _MATH_COMMAND.search(body) else match[0]

    lines: list[str] = []
    fence = ""
    opening = 0
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if fence:
            if stripped.startswith(fence) and not stripped.rstrip().strip(fence[0]):
                # The editor bundle only recognizes backtick fences. Keep
                # literal TeX examples out of the equation audit on paper.
                if (editor_fences and fence.startswith("~")
                        and re.fullmatch(r"~+[\w+#.-]*", lines[opening].strip())
                        and not any("```" in part for part in lines[opening + 1:])):
                    lines[opening] = lines[opening].replace(fence, "```", 1)
                    line = line.replace(stripped.rstrip(), "```", 1)
                fence = ""
        elif marker := re.match(r"(`{3,}|~{3,})", stripped):
            fence = marker[1]
            opening = len(lines)
        elif "$" in line and not line.startswith(("    ", "\t")):
            parts = re.split(r"(`+)", line)
            delimiter = ""
            for i, part in enumerate(parts):
                if i % 2:
                    if not delimiter or part == delimiter:
                        delimiter = "" if delimiter else part
                elif not delimiter:
                    parts[i] = _INLINE_TEX.sub(tighten, part)
            line = "".join(parts)
        lines.append(line)
    return "".join(lines)


def _print_draft(draft: dict[str, Any]) -> dict[str, Any]:
    return {
        **draft,
        "abstract": _print_math(draft["abstract"], editor_fences=True),
        "sections": [
            {**section, "content": _print_math(section["content"], editor_fences=True)}
            for section in draft["sections"]
        ],
    }


class _PrintImages(HTMLParser):
    """Read the actual output of the editor bundle, including repeated uses of a figure."""

    def __init__(self) -> None:
        super().__init__()
        self.sources: list[str | None] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img":
            self.sources.append(dict(attrs).get("src"))


def _verify_print_images(html: str, expected: list[str], images: dict[str, str]) -> None:
    printed = _PrintImages()
    printed.feed(html)
    printed.close()
    for index, name in enumerate(expected):
        if index >= len(printed.sources) or printed.sources[index] != images[name]:
            raise ValueError(f"打印稿第 {index + 1} 处插图「{name}」缺失或与本次图件不一致"
                             f"（正文 {len(expected)} 处，打印稿 {len(printed.sources)} 处）")
    if len(printed.sources) > len(expected):
        raise ValueError(f"打印稿包含正文图件清单之外的插图（正文 {len(expected)} 处，打印稿 {len(printed.sources)} 处）")


def measure_pdf(pdf: bytes, headings: list[str]) -> dict:
    reader = PdfReader(io.BytesIO(pdf))
    if not reader.pages:
        raise ValueError("PDF 没有页面")
    # 顶层书签是论文题目，第二层是摘要与各章；章内小节不参加边界识别。
    top = reader.outline
    if len(top) < 2 or not isinstance(top[1], list):
        raise ValueError("PDF 缺少章节书签，无法可靠区分正文与附录")
    chapters = [item for item in top[1] if not isinstance(item, list)]
    if chapters and _key(chapters[0].title) == "摘要":
        chapters.pop(0)
    if [_key(c.title) for c in chapters] != [_key(h) for h in headings]:
        raise ValueError("PDF 章节书签与当前论文不一致")
    starts = []
    for chapter in chapters:
        page_number = reader.get_destination_page_number(chapter)
        if page_number is None or not 0 <= page_number < len(reader.pages):
            raise ValueError("PDF 章节页码无法核对")
        starts.append(page_number)
    if not starts or starts != sorted(starts):
        raise ValueError("PDF 章节页码无法核对")
    appendix = next((i for i, h in enumerate(headings)
                     if re.match(r"^(?:\d+[.、\s]*)?(?:附录|appendix\b|appendices\b)", h.strip(), re.I)), len(headings))
    total = len(reader.pages)
    body = starts[appendix] if appendix < len(headings) else total
    rows = []
    for i, (heading, first) in enumerate(zip(headings, starts, strict=True)):
        # 一张物理页可同时含两个正文章节，因此各章覆盖页数不可相加。
        last = starts[i + 1] + 1 if i + 1 < len(starts) else total
        if i + 1 < len(starts):
            following = starts[i + 1]
            # A4 starts 25 mm below the top. On a fresh page Chromium's
            # chapter bookmark may include the heading's 16 pt top margin.
            chapter_top = chapters[i + 1].top
            height = float(reader.pages[following].mediabox.height)
            starts_page = (following > first and chapter_top is not None and 840 < height < 844
                           and 0 <= height - float(chapter_top) <= 25 * 72 / 25.4 + 20)
            if i + 1 >= appendix or starts_page:
                last = following
        rows.append({"index": i + 1, "heading": heading, "first_page": first + 1,
                     "last_page": last, "pages": last - first, "appendix": i >= appendix})
    return {"status": "measured", "total_pages": total, "body_pages": body,
            "appendix_pages": total - body, "sections": rows,
            "pdf_sha256": hashlib.sha256(pdf).hexdigest(), "template": "editor-a4-v1"}


class PaperPaginator:
    def __init__(self, settings, blobs, bind, run_id: str, project_id: str):
        self.settings, self.blobs, self.bind = settings, blobs, bind
        self.run_id, self.project_id = run_id, project_id

    def __call__(self, draft, figures, transient=()):
        draft = {key: draft[key] for key in ("title", "abstract", "keywords", "sections")}
        bundle = Path(__file__).resolve().parents[3] / "apps/web/dist/paper-print.js"
        chromium = find_chromium(self.settings)
        if not chromium or not bundle.is_file():
            return {"status": "unavailable", "detail": "PDF 篇幅未核验：需安装 Chrome/Edge 并运行 Web 生产构建生成排版包。"}, b""
        images = {}
        by_name = {}
        for figure in figures:
            if figure.get("artifact_id"):
                by_name.setdefault(figure["name"], figure["artifact_id"])
        available = set(by_name)
        by_id = {ref.artifact_id: ref for ref in transient}
        try:
            expected = []
            for section in draft["sections"]:
                for _, url, _ in figure_links(section["content"]):
                    name = figure_link_name(url, available)
                    if name is None:
                        raise ValueError(f"《{section['heading']}》中的插图不在本次运行的图件清单中：{url[:120]}")
                    expected.append(name)
            with Session(self.bind) as session:
                for name in dict.fromkeys(expected):
                    ident = by_name[name]
                    ref = by_id.get(ident)
                    if ref is None:
                        ref = session.scalar(select(ArtifactRow).where(
                            ArtifactRow.id == ident, ArtifactRow.project_id == self.project_id,
                            ArtifactRow.run_id == self.run_id, ArtifactRow.status == "READY"))
                    if ref is None or ref.kind != "figure" or not (ref.media_type or "").startswith("image/"):
                        raise ValueError(f"正文图件不可读：{name}")
                    digest = local_content_digest(ref.uri, ref.sha256)
                    if digest is None:
                        raise ValueError(f"正文图件的内容地址与登记哈希不一致：{name}")
                    handle = self.blobs.open(digest)
                    if handle is None:
                        raise ValueError(f"正文图件内容缺失：{name}")
                    with handle:
                        content = handle.read()
                    if hashlib.sha256(content).hexdigest() != digest:
                        raise ValueError(f"正文图件内容与登记哈希不一致：{name}")
                    images[name] = f"data:{ref.media_type};base64," + base64.b64encode(content).decode()
            source = bundle.read_text(encoding="utf-8")
            payload = json.dumps([_print_draft(draft), images], ensure_ascii=True)

            def prepare(call):
                call("Page.enable", None)
                frame = call("Page.getFrameTree", None)["frameTree"]["frame"]["id"]
                call("Page.setDocumentContent", {"frameId": frame, "html": guard_print_html("<html><body></body></html>")})
                evaluated = call("Runtime.evaluate", {"expression": source + ";OmmPaperPrint.render(..." + payload + ")", "returnByValue": True})
                if evaluated.get("exceptionDetails"):
                    raise ValueError("论文排版包执行失败")
                html = evaluated.get("result", {}).get("value")
                if not isinstance(html, str):
                    raise ValueError("论文排版包未返回 HTML")
                _verify_print_images(html, expected, images)
                return html

            layout: dict[str, Any] = {}

            def inspect_layout(call: DevtoolsCall) -> None:
                layout.update(inspect_print_layout(call))

            balance: dict[str, Any] = {}
            result = run_chromium(
                chromium, "", self.settings.paper_export_timeout_seconds,
                prepare_html=prepare, before_print=inspect_layout, balance=balance,
            )
            if not result.ok:
                raise ValueError(result.log_tail)
            report = measure_pdf(result.pdf, [s["heading"] for s in draft["sections"]])
            report["layout"] = layout
            if balance:
                report["balance"] = balance
            report["layout_check_sha256"] = hashlib.sha256(LAYOUT_CHECK.encode()).hexdigest()
            report["renderer_sha256"] = hashlib.sha256(source.encode()).hexdigest()
            report["draft_sha256"] = hashlib.sha256(json.dumps(draft, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            # 章节补证请求可能在分页之后增加。另记实际正文的摘要，供离线交付核验。
            manuscript = render_paper_markdown(draft).encode()
            report["manuscript_sha256"] = hashlib.sha256(manuscript).hexdigest()
            return report, result.pdf
        except Exception as exc:
            return {"status": "unavailable", "detail": f"PDF 篇幅未核验：{str(exc)[:240]}"}, b""
