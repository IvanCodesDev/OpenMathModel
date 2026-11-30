import katex from "katex";
import katexCss from "katex/dist/katex.min.css?inline";
import { renderMarkdown } from "../text/markdown";
import { readPaperDocument } from "./paper-document";
import { type EmbeddedImage } from "./paper-export-images";
import { paperDocumentToHtml } from "./paper-html";
import { resolveFigureSources } from "./paper-figures";

interface Draft {
  title: string;
  abstract: string;
  keywords: string[];
  sections: { heading: string; content: string }[];
}

/** 输入只含本次运行已登记的图件字节。文本经过现有 Markdown 和文档模型解析。 */
export function render(draft: Draft, images: Record<string, string>): string {
  const page = document.createElement("div");
  function append(tag: string, text: string, className = "") {
    const element = document.createElement(tag);
    element.textContent = text;
    element.className = className;
    page.append(element);
    return element;
  }
  append("h1", draft.title);
  if (draft.abstract) {
    append("h2", "摘要", "paper-abstract-heading");
    append("p", draft.abstract, "paper-abstract");
  }
  if (draft.keywords.length) append("p", `关键词：${draft.keywords.join("；")}`, "paper-keywords");
  const resolveImage = resolveFigureSources(new Map(Object.entries(images)));
  for (const section of draft.sections) {
    append("h2", section.heading);
    const body = document.createElement("div");
    body.innerHTML = renderMarkdown(section.content, { resolveImage });
    page.append(...body.children);
  }
  const embedded: EmbeddedImage[] = [];
  for (const image of page.querySelectorAll("img")) {
    const match = /^data:(image\/[\w.+-]+);base64,(.+)$/.exec(image.getAttribute("src") ?? "");
    if (!match) throw new Error("论文插图缺少已登记的图像字节");
    image.dataset.exportIndex = String(embedded.length);
    embedded.push({ name: image.alt, mediaType: match[1], bytes: Uint8Array.from(atob(match[2]), c => c.charCodeAt(0)) });
  }
  const doc = readPaperDocument(page, embedded, draft.title);
  return paperDocumentToHtml(doc, {
    katexCss,
    renderMath: (tex, display) => katex.renderToString(tex, { displayMode: display, throwOnError: false, output: "htmlAndMathml" }),
  });
}
