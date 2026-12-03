"""CUMCM 2026 electronic paper layout and checks on the actual printed pages."""
from __future__ import annotations

import io
import re

from pypdf import PdfReader

PROFILE = "cumcm-2026"
SOURCE_MEDIA_TYPE = 'text/html; profile="cumcm-2026"'
PREFIX = "CUMCM 2026 · "
MAX_BYTES = 20_000_000

# The editor's offline HTML retains its typography, math fonts, images and tables.
# Page geometry, section breaks and footers belong to the selected contest.
_LAYOUT = r"""
(() => {
  const blocks = Array.from(document.body.children);
  const text = node => (node?.textContent || "").replace(/[\s\u200b\ufeff]+/g, "");
  const chapters = blocks.filter(node => node.tagName === "H2");
  const hasTitle = blocks[0]?.tagName === "H1" && text(blocks[0])
    && document.querySelectorAll("h1").length === 1;
  if (!hasTitle || blocks[1] !== chapters[0] || text(chapters[0]) !== "摘要")
    return {error: "电子版首页应由论文题目和摘要开始，请移除封面、承诺书和编号页。"};
  if (Array.from(document.querySelectorAll("h1,h2,h3,h4,h5,h6")).some(
      h => /^(?:目[录錄]|(?:全国大学生数学建模竞赛)?(?:承诺书|编号专用页))$/.test(text(h))))
    return {error: "电子版不含目录、承诺书和编号专用页。"};
  if (document.querySelector(".missing-figure"))
    return {error: "正文有缺失的插图，请补齐图片后导出。"};
  if (Array.from(document.images).some(img => !/^data:image\//i.test(img.getAttribute("src") || "")))
    return {error: "请将插图随编辑器 HTML 内联后导出。"};
  const front = blocks.slice(2, blocks.indexOf(chapters[1]));
  const keywords = front.findIndex(node => /^关键词[:：]?.+/.test(text(node)) && !/^关键词[:：]?$/.test(text(node)));
  if (keywords < 1 || keywords !== front.length - 1 || !front.slice(0, keywords).some(node => text(node)))
    return {error: "首页须有摘要正文和非空关键词，随后另页开始正文。"};
  const isAppendix = node => /^(?:\d+[.、]*)?(?:附录|appendix\b|appendices\b)/i.test(text(node))
    || node.classList.contains("appendix-heading");
  const appendix = chapters.findIndex(isAppendix);
  if (appendix < 2 || !chapters.slice(appendix).every(isAppendix))
    return {error: "论文须依次包含正文、附录，附录位于正文之后。"};
  const content = (start, end) => blocks.slice(start, end).map(text).join("");
  if (!content(blocks.indexOf(chapters[1]) + 1, blocks.indexOf(chapters[appendix])))
    return {error: "正文缺少内容。"};
  const body = blocks.slice(blocks.indexOf(chapters[1]), blocks.indexOf(chapters[appendix]));
  const references = body.findIndex(node => /^H[2-6]$/.test(node.tagName) && text(node).includes("参考文献"));
  const beforeReferences = references < 0 ? body : body.slice(0, references);
  const declaration = beforeReferences.findIndex(node => /^(?:\d+[.、]*)?(?:AI|人工智能)工具使用声明/i.test(text(node)));
  const statement = declaration < 0 ? "" : beforeReferences.slice(declaration).map(text).join("");
  if (!/(?:未使用(?:任何)?|使用了)(?:AI|人工智能)工具/i.test(statement))
    return {error: "请在参考文献之前据实填写 AI 工具使用声明。"};
  const appendixText = content(blocks.indexOf(chapters[appendix]) + 1);
  if (!/(支撑|支持)材料/.test(appendixText) || !/源程序|程序|代码/.test(appendixText))
    return {error: "请在附录列出支撑材料和所用程序，如确实没有请分别据实说明。"};
  if (/使用了(?:AI|人工智能)工具/i.test(statement) && !/AI工具使用详情\.pdf/i.test(appendixText))
    return {error: "请在支撑材料清单列出实际提供的 AI工具使用详情.pdf。"};
  function clearPageRules(sheet) {
    for (let i = sheet.cssRules.length - 1; i >= 0; --i) {
      const rule = sheet.cssRules[i];
      if (rule.type === CSSRule.PAGE_RULE) sheet.deleteRule(i);
      else if (rule.cssRules && rule.deleteRule) clearPageRules(rule);
    }
  }
  for (const sheet of document.styleSheets) {
    if (sheet.ownerNode?.tagName !== "STYLE") return {error: "请使用编辑器导出的自足 HTML。"};
    clearPageRules(sheet);
    sheet.ownerNode.textContent = Array.from(sheet.cssRules, rule => rule.cssText).join("\n");
  }
  chapters[1].classList.add("cumcm-new-page");
  chapters[appendix].classList.add("cumcm-new-page");
  const style = document.createElement("style");
  style.textContent = `@page { size: A4; margin: 25mm;
    @bottom-center { content: counter(page); font: 10pt "Times New Roman", serif; color: black; } }
    @media print { .cumcm-new-page { break-before: page !important; page-break-before: always !important; } }`;
  document.head.append(style);
  return {html: "<!DOCTYPE html>\n" + document.documentElement.outerHTML};
})()
"""


def prepare_html(call, guarded_html: str) -> str:
    call("Page.enable", None)
    frame = call("Page.getFrameTree", None)["frameTree"]["frame"]["id"]
    call("Page.setDocumentContent", {"frameId": frame, "html": guarded_html})
    response = call("Runtime.evaluate", {"expression": _LAYOUT, "returnByValue": True})
    value = response.get("result", {}).get("value") or {}
    if value.get("error"):
        raise ValueError(value["error"])
    if not value.get("html"):
        raise ValueError("无法读取电子版排版结构。")
    return value["html"]


def check_pdf(pdf: bytes) -> dict[str, int]:
    """Use printed bookmarks and physical pages, counting only body pages toward 30."""
    if len(pdf) > MAX_BYTES:
        raise ValueError("电子论文超过 20 MB，请压缩插图后导出。")
    reader = PdfReader(io.BytesIO(pdf))
    for page in reader.pages:
        if abs(float(page.mediabox.width) - 595.28) > 2 or abs(float(page.mediabox.height) - 841.89) > 2:
            raise ValueError("存在非 A4 纵向页面。")
    outline = reader.outline
    if len(outline) != 2 or not isinstance(outline[1], list):
        raise ValueError("缺少可核对的论文题目与章节书签。")
    chapters = [item for item in outline[1] if not isinstance(item, list)]
    headings = [re.sub(r"[\s\u200b\ufeff]", "", item.title) for item in chapters]
    starts = [reader.get_destination_page_number(item) for item in chapters]
    if len(starts) < 3 or headings[0] != "摘要" or starts[:2] != [0, 1]:
        raise ValueError("题目、摘要与关键词须共占首页，正文须从第 2 页开始。")
    appendix = next((page for heading, page in zip(headings, starts)
                     if re.match(r"^(?:\d+[.、]*)?(?:附录|appendix|appendices)", heading, re.I)), None)
    if appendix is None or appendix < 2:
        raise ValueError("未能核对附录起始页。")
    body_pages = appendix - 1
    if body_pages > 30:
        raise ValueError(f"正文实排 {body_pages} 页，超过 30 页上限。")
    # Chromium supplies page counters in the bottom margin. Verify them in the
    # emitted coordinates as well, including browser builds without margin boxes.
    for number, page in enumerate(reader.pages, 1):
        footer_found = False

        def visit(text, cm, tm, _font, _size):
            nonlocal footer_found
            x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
            y = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]
            if text.strip() == str(number) and abs(x - float(page.mediabox.width) / 2) <= 15 and 12 < y < 57:
                footer_found = True

        page.extract_text(visitor_text=visit)
        if not footer_found:
            raise ValueError(f"第 {number} 页缺少居中的连续阿拉伯数字页码。")
    return {"total_pages": len(reader.pages), "abstract_pages": 1, "body_pages": body_pages,
            "appendix_pages": len(reader.pages) - appendix, "size_bytes": len(pdf)}
