import { t } from "../i18n/locale";
import { visibleReplyTrace, type ConversationTraceRow, type WebSource } from "../tasks/conversation-log";

export type ActivityKind = "思考" | "查证" | "执行" | "产出" | "待处理";

export function markActivity(item: HTMLElement, kind: ActivityKind): void {
  item.dataset.activityKind = kind;
  const glyph = item.querySelector<HTMLElement>(".stream-row > i");
  if (glyph) glyph.title = t(kind);
}

export function createStreamItem(icon: string, title: string, kind: ActivityKind = "执行"): HTMLElement {
  const item = document.createElement("div");
  item.className = "stream-item";
  item.innerHTML = `
    <div class="stream-row">
      <i class="ph" aria-hidden="true"></i>
      <span class="stream-title"></span>
      <time class="stream-elapsed"></time>
    </div>`;
  const glyph = item.querySelector("i")!;
  glyph.classList.add(/^[-a-z0-9]+$/.test(icon) ? `ph-${icon}` : "ph-list-checks");
  item.querySelector(".stream-title")!.textContent = title;
  markActivity(item, kind);
  return item;
}

const renderedSources = new WeakMap<HTMLElement, string>();

/** Render service observations as text and HTTP links, including when replaying older turns. */
export function renderWebSources(item: HTMLElement, sources: WebSource[] | undefined): void {
  if (!Array.isArray(sources) || !sources.length) return;
  const pre = item.querySelector("pre") ?? attachRowDetail(item);
  const signature = JSON.stringify(sources);
  if (renderedSources.get(item) === signature) return;
  renderedSources.set(item, signature);
  pre.replaceChildren();
  for (const source of sources) {
    if (!source || !/^https?:\/\//i.test(source.url)) continue;
    const link = document.createElement("a");
    link.href = source.url;
    link.className = "stream-source-link";
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = source.title || source.url;
    const label = source.kind === "page" ? t("已读原文") : t("仅搜索摘要");
    const date = source.published ? ` · ${t("发布")} ${source.published}` : "";
    const when = new Date(source.accessed);
    const accessed = Number.isNaN(when.getTime()) ? "" : ` · ${t("查阅")} ${when.toLocaleDateString("sv-SE")}`;
    if (pre.childNodes.length) pre.append("\n\n");
    pre.append(link, ` · ${label}${date}${accessed}\n${source.excerpt.slice(0, 400).replace(/\s+/g, " ").trim()}`);
  }
}

/** 同一执行行从开始到落定就地更新；刷新时从服务端的同一份快照还原。 */
export function showConversationTrace(block: HTMLElement, rows: ConversationTraceRow[] | undefined): void {
  if (!rows) return;
  const visible = visibleReplyTrace(rows);
  let trace = block.querySelector<HTMLElement>(".reply-trace");
  if (!visible.length) {
    trace?.remove();
    return;
  }
  if (!trace) {
    trace = document.createElement("div");
    trace.className = "agent-stream reply-trace";
    block.querySelector(".assistant-id")?.after(trace);
  }
  while (trace.children.length > visible.length) trace.lastElementChild!.remove();
  visible.forEach((row, index) => {
    const title = [t(row.title), row.suffix].filter(Boolean).join(" · ");
    let item = trace.querySelector<HTMLElement>(`:scope > :nth-child(${index + 1})`);
    if (!item || item.dataset.sourceTitle !== row.title) {
      const next = createStreamItem(row.icon, title, row.title.endsWith("失败") ? "待处理" : ["calculator", "wrench"].includes(row.icon) ? "执行" : "查证");
      next.dataset.sourceTitle = row.title;
      if (item) item.replaceWith(next);
      else trace.append(next);
      item = next;
    }
    const label = item.querySelector<HTMLElement>(".stream-title")!;
    if (label.textContent !== title) label.textContent = title;
    const elapsed = item.querySelector("time")!;
    elapsed.textContent = typeof row.elapsed_ms === "number" ? formatElapsed(row.elapsed_ms) : (row.elapsed ?? "");
    if (row.detail) {
      const pre = item.querySelector("pre") ?? attachRowDetail(item);
      if (pre.textContent !== row.detail) pre.textContent = row.detail;
    }
    renderWebSources(item, row.web_sources);
    const existingNote = item.querySelector<HTMLElement>(".stream-narration");
    if (row.narration && row.narration !== row.detail) {
      const paragraph = existingNote ?? document.createElement("p");
      paragraph.className = "stream-narration";
      paragraph.textContent = t(row.narration);
      if (!existingNote) item.append(paragraph);
    } else existingNote?.remove();
  });
}

export function showWebTrace(host: HTMLElement, row: ConversationTraceRow): void {
  let item = host.querySelector<HTMLElement>(":scope > [data-web-research]");
  if (!item) {
    item = createStreamItem("globe", t("查阅公开来源"), "查证");
    item.dataset.webResearch = "true";
    host.append(item);
  }
  renderWebSources(item, row.web_sources);
  const elapsed = item.querySelector("time")!;
  elapsed.textContent = formatElapsed(row.elapsed_ms ?? 0);
  if (row.narration) {
    const note = item.querySelector("p") ?? document.createElement("p");
    note.className = "stream-narration";
    note.textContent = t(row.narration);
    if (!note.parentNode) item.append(note);
  }
}

/** 耗时展示：10 秒内一位小数，一分钟内整秒，更长用分+秒。 */
export function formatElapsed(ms: number): string {
  const clamped = Math.max(0, ms);
  if (clamped < 1000) return "";
  if (clamped < 10_000) return `${(clamped / 1000).toFixed(1)}s`;
  if (clamped < 60_000) return `${Math.round(clamped / 1000)}s`;
  const minutes = Math.floor(clamped / 60_000);
  const seconds = Math.round((clamped % 60_000) / 1000);
  return `${minutes}m ${seconds}s`;
}

/** 可展开行的开合交互：组行、带详情的过程行共用。 */
export function wireExpandable(row: HTMLElement, panel: HTMLElement, onOpen?: () => void): void {
  const toggle = (): void => {
    panel.hidden = !panel.hidden;
    row.setAttribute("aria-expanded", String(!panel.hidden));
    if (!panel.hidden) onOpen?.();
  };
  row.addEventListener("click", toggle);
  row.addEventListener("keydown", event => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      toggle();
    }
  });
}

/** 给已有过程行补挂可展开详情区（创建时或实时增量首次到达时调用）。 */
export function attachRowDetail(
  item: HTMLElement,
  options: { mono?: boolean; live?: boolean; open?: boolean } = {},
): HTMLElement {
  const row = item.querySelector<HTMLElement>(".stream-row")!;
  const detail = document.createElement("div");
  detail.className = `stream-detail${options.mono ? " is-mono" : ""}${options.live ? " is-live" : ""}`;
  detail.hidden = !options.open;
  const pre = document.createElement("pre");
  detail.append(pre);
  item.append(detail);
  row.classList.add("is-expandable");
  row.setAttribute("role", "button");
  row.tabIndex = 0;
  row.setAttribute("aria-expanded", String(Boolean(options.open)));
  row.insertAdjacentHTML("beforeend", '<i class="ph ph-caret-down stream-chevron" aria-hidden="true"></i>');
  // 生成中途展开实时区：直接跳到最新内容处继续跟随
  wireExpandable(row, detail, options.live ? () => { pre.scrollTop = pre.scrollHeight; } : undefined);
  return pre;
}
