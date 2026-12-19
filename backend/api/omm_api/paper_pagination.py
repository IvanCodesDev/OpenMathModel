"""用编辑器的离线排版包生成终审 PDF，测量正文与各章所在的物理页。"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import re
from html.parser import HTMLParser
from pathlib import Path

from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.orm import Session

from omm_agent_skills.nodes import render_paper_markdown
from omm_agent_skills.paper_audit import figure_links, figure_link_name
from .blobstore import local_content_digest
from .orm import ArtifactRow
from .paper_export import find_chromium, guard_print_html, run_chromium


def _key(text: str) -> str:
    return re.sub(r"[\s\u200b\ufeff]", "", text)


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
    starts = [reader.get_destination_page_number(c) for c in chapters]
    if not starts or any(p is None or p < 0 for p in starts) or starts != sorted(starts):
        raise ValueError("PDF 章节页码无法核对")
    appendix = next((i for i, h in enumerate(headings)
                     if re.match(r"^(?:\d+[.、\s]*)?(?:附录|appendix\b|appendices\b)", h.strip(), re.I)), len(headings))
    total = len(reader.pages)
    body = starts[appendix] if appendix < len(headings) else total
    rows = []
    for i, (heading, first) in enumerate(zip(headings, starts, strict=True)):
        # 一张物理页可同时含两个正文章节，因此各章覆盖页数不可相加。
        last = starts[i + 1] + 1 if i + 1 < len(starts) else total
        if i + 1 >= appendix and i + 1 < len(starts):
            last = starts[i + 1]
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
            payload = json.dumps([draft, images], ensure_ascii=True)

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

            result = run_chromium(chromium, "", self.settings.paper_export_timeout_seconds, prepare_html=prepare)
            if not result.ok:
                raise ValueError(result.log_tail)
            report = measure_pdf(result.pdf, [s["heading"] for s in draft["sections"]])
            report["renderer_sha256"] = hashlib.sha256(source.encode()).hexdigest()
            report["draft_sha256"] = hashlib.sha256(json.dumps(draft, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            # 章节补证请求可能在分页之后增加。另记实际正文的摘要，供离线交付核验。
            manuscript = render_paper_markdown(draft).encode()
            report["manuscript_sha256"] = hashlib.sha256(manuscript).hexdigest()
            return report, result.pdf
        except Exception as exc:
            return {"status": "unavailable", "detail": f"PDF 篇幅未核验：{str(exc)[:240]}"}, b""
