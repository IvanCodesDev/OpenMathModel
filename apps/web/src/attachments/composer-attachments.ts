/**
 * 把附件能力挂到现有的 `.composer` 输入框上。
 *
 * 三个入口共用同一个附件集合：拖拽（含整个文件夹）、粘贴、点击工具栏的“+”。
 * 只在 composer 内部追加两个槽位——附件列表和拖拽提示层——不改动输入框既有的
 * 结构、工具栏顺序和发送按钮。
 */

import { modalityNotice, resolveSelectedModality } from "../integration/model-modality";
import { createFileIcon } from "./file-icon";
import { ACCEPT_ATTRIBUTE } from "./formats";
import { MAX_FILE_COUNT, formatBytes } from "./limits";
import type { ParseStatus } from "./parse";
import { createAttachmentStore, type Attachment, type AttachmentStore } from "./store";

const registry = new WeakMap<Element, AttachmentStore>();
let windowGuardBound = false;

/** 拖拽层级计数：子元素间移动会连续触发 enter/leave，靠计数才不会闪。 */
interface DragState {
  depth: number;
}

function hasFiles(event: DragEvent): boolean {
  return Array.from(event.dataTransfer?.types ?? []).includes("Files");
}

function readDirectory(reader: FileSystemDirectoryReader): Promise<FileSystemEntry[]> {
  return new Promise((resolve, reject) => reader.readEntries(resolve, reject));
}

async function walkEntry(entry: FileSystemEntry, collected: File[], depth: number): Promise<void> {
  if (collected.length >= MAX_FILE_COUNT || depth > 4) return;
  if (entry.isFile) {
    const file = await new Promise<File | null>(resolve => {
      (entry as FileSystemFileEntry).file(resolve, () => resolve(null));
    });
    if (file) collected.push(file);
    return;
  }
  const reader = (entry as FileSystemDirectoryEntry).createReader();
  // readEntries 每次最多返回一批，必须反复读到空批次才算读完整个目录。
  for (;;) {
    const batch = await readDirectory(reader).catch(() => []);
    if (batch.length === 0) break;
    for (const child of batch) await walkEntry(child, collected, depth + 1);
  }
}

/**
 * 从一次 drop 里取出全部文件。DataTransfer 在事件回调返回后就失效，
 * 因此 entries 和 files 都必须在第一个 await 之前同步取出来。
 */
async function collectDroppedFiles(transfer: DataTransfer): Promise<File[]> {
  const flat = Array.from(transfer.files);
  const entries = Array.from(transfer.items)
    .filter(item => item.kind === "file")
    .map(item => item.webkitGetAsEntry?.() ?? null)
    .filter((entry): entry is FileSystemEntry => entry !== null);
  if (entries.length === 0) return flat;

  const collected: File[] = [];
  for (const entry of entries) await walkEntry(entry, collected, 0);
  return collected.length > 0 ? collected : flat;
}

const PARSE_STATUS_TEXT: Record<ParseStatus, string> = {
  ready: "已解析",
  partial: "已部分解析",
  "server-pending": "已添加",
  empty: "未提取到文字",
  failed: "解析失败",
};

function updateCard(card: HTMLElement, { file, descriptor, phase, parse, uploadError, readingOnServer }: Attachment): void {
  let state: string = phase;
  let status: string;
  if (phase === "upload-failed") {
    state = "failed";
    status = uploadError || "上传失败";
  } else if (phase === "uploading") {
    status = "正在上传…";
  } else if (readingOnServer || phase === "parsing") {
    state = "parsing";
    status = "正在解析…";
  } else {
    const details = (parse?.metrics ?? []).map(metric => metric.value);
    if (parse) {
      if (parse.asImage) details.push("原图已就绪");
      else if (parse.status !== "server-pending" || phase !== "uploaded") details.push(PARSE_STATUS_TEXT[parse.status]);
      if (parse.characters) details.push(`已提取 ${parse.characters.toLocaleString("zh-CN")} 字`);
    }
    if (phase === "uploaded") details.push("已上传");
    else state = parse?.status === "failed" ? "failed" : "ready";
    status = details.join(" · ");
  }
  card.dataset.state = state;
  const tooltip = card.querySelector<HTMLElement>(".composer-attachment-tooltip")!;
  const info = card.querySelector<HTMLButtonElement>(".composer-attachment-info")!;
  const notice = parse?.status !== "server-pending" && !readingOnServer && parse?.notice && !/OCR/i.test(parse.notice)
    && phase !== "upload-failed" && phase !== "uploading" ? parse.notice : "";
  tooltip.textContent = [file.name, `${descriptor.label} · ${formatBytes(file.size)}`, status, notice].filter(Boolean).join("\n");
  if (typeof tooltip.showPopover !== "function") info.title = tooltip.textContent;
  else if (tooltip.matches(":popover-open")) positionTooltip(info, tooltip);
}

function positionTooltip(anchor: HTMLElement, tip: HTMLElement): void {
  const rect = anchor.getBoundingClientRect();
  const { width, height } = tip.getBoundingClientRect();
  const x = Math.max(6, Math.min(rect.left + (rect.width - width) / 2, document.documentElement.clientWidth - width - 6));
  const y = rect.top >= height + 12 ? rect.top - height - 6 : Math.min(rect.bottom + 6, window.innerHeight - height - 6);
  tip.style.left = `${x}px`;
  tip.style.top = `${Math.max(6, y)}px`;
}

function buildCard(attachment: Attachment): HTMLElement {
  const card = document.createElement("div");
  card.className = "composer-attachment";
  card.dataset.attachmentId = attachment.id;
  const info = document.createElement("button");
  info.type = "button";
  info.className = "composer-attachment-info";
  const icon = createFileIcon(attachment.file.name, attachment.file.type);
  icon.classList.add("composer-attachment-icon");
  const name = document.createElement("strong");
  name.className = "composer-attachment-name";
  name.textContent = attachment.file.name;
  info.append(icon, name);

  const tip = document.createElement("div");
  tip.className = "composer-attachment-tooltip";
  tip.id = `attachment-tooltip-${attachment.id}`;
  tip.setAttribute("role", "tooltip");
  info.setAttribute("aria-describedby", tip.id);
  if (typeof tip.showPopover === "function") {
    tip.popover = "auto";
    info.popoverTargetElement = tip;
    let dismissTimer = 0;
    const show = (): void => {
      window.clearTimeout(dismissTimer);
      if (!tip.matches(":popover-open")) tip.showPopover();
      positionTooltip(info, tip);
    };
    const leave = (): void => {
      window.clearTimeout(dismissTimer);
      dismissTimer = window.setTimeout(() => {
        if (!info.matches(":focus-visible") && tip.matches(":popover-open")) tip.hidePopover();
      }, 120);
    };
    info.addEventListener("pointerenter", event => { if (event.pointerType !== "touch") show(); });
    info.addEventListener("pointerleave", leave);
    info.addEventListener("focus", () => { if (info.matches(":focus-visible")) show(); });
    info.addEventListener("blur", leave);
    tip.addEventListener("pointerenter", () => window.clearTimeout(dismissTimer));
    tip.addEventListener("pointerleave", leave);
    tip.addEventListener("toggle", () => {
      if (tip.matches(":popover-open")) positionTooltip(info, tip);
    });
  } else {
    tip.hidden = true;
  }

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "composer-attachment-remove";
  remove.dataset.attachmentRemove = attachment.id;
  remove.setAttribute("aria-label", `移除附件 ${attachment.file.name}`);
  remove.innerHTML = '<i class="ph ph-x" aria-hidden="true"></i>';

  card.append(info, remove, tip);
  return card;
}

function buildDropzone(): HTMLElement {
  const zone = document.createElement("div");
  zone.className = "composer-dropzone";
  zone.dataset.composerDropzone = "";
  zone.setAttribute("aria-hidden", "true");
  zone.innerHTML = '<i class="ph ph-upload-simple" aria-hidden="true"></i>'
    + "<strong>松开即可添加文件</strong>"
    + "<small>支持 PDF、Word、Excel、PowerPoint、Markdown、CSV、图片与压缩包</small>";
  return zone;
}

function buildTray(): HTMLElement {
  const tray = document.createElement("div");
  tray.className = "composer-attachments";
  tray.dataset.composerAttachments = "";
  tray.hidden = true;
  // 折叠头 + 可收展列表（动效语言参考 aicss.dev To-do List，按产品黑白灰体系重写）；
  // 单模态提醒与错误行留在折叠区外，收起时也不会藏住需要知情的内容。
  tray.innerHTML = '<button type="button" class="composer-attachments-head" data-composer-attachments-toggle aria-expanded="true">'
    + '<span class="composer-attachments-head-icon" aria-hidden="true">'
    + '<i class="ph ph-paperclip composer-attachments-clip"></i>'
    + '<i class="ph ph-caret-down composer-attachments-chevron"></i>'
    + '</span>'
    + '<span class="composer-attachments-title">附件</span>'
    + '<span class="composer-attachments-count" data-composer-attachment-count></span>'
    + '</button>'
    + '<div class="composer-attachments-collapsible" data-composer-attachment-collapsible>'
    + '<div class="composer-attachments-inner">'
    + '<div class="composer-attachment-list" data-composer-attachment-list></div>'
    + '</div></div>'
    + '<p class="composer-attachment-modality" data-composer-attachment-modality role="status" hidden></p>'
    + '<p class="composer-attachment-status" data-composer-attachment-status role="status" hidden></p>';
  return tray;
}

function prefersReducedMotion(): boolean {
  return window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;
}

/**
 * 计数徽标「已解析/总数」：逐字符槽位滚动更新——旧字上移、新字滚入。
 * 内容是纯数字与斜杠，语言中立，无需进翻译词典。
 */
function renderRollingCount(host: HTMLElement, value: string): void {
  const previous = host.dataset.count ?? "";
  if (previous === value) return;
  host.dataset.count = value;
  host.setAttribute("aria-label", value);
  const chars = value.split("");
  if (prefersReducedMotion() || chars.length !== host.childElementCount) {
    host.replaceChildren(...chars.map(char => {
      const slot = document.createElement("span");
      slot.className = "composer-attachments-digit";
      slot.dataset.char = char;
      slot.textContent = char;
      return slot;
    }));
    return;
  }
  chars.forEach((char, index) => {
    const slot = host.children[index];
    if (!(slot instanceof HTMLElement) || slot.dataset.char === char) return;
    const from = slot.dataset.char ?? "";
    slot.dataset.char = char;
    const column = document.createElement("span");
    column.className = "composer-attachments-roll";
    column.append(
      Object.assign(document.createElement("span"), { textContent: from }),
      Object.assign(document.createElement("span"), { textContent: char }),
    );
    slot.replaceChildren(column);
    // 双 rAF：先让初始位置渲染一帧，再加类触发位移过渡
    requestAnimationFrame(() => requestAnimationFrame(() => column.classList.add("is-up")));
    window.setTimeout(() => {
      if (slot.dataset.char === char) slot.textContent = char;
    }, 380);
  });
}

/** 与 task-start-controller / agent-chat 共用的模型选择器存储键。 */
function selectedModelValue(): string {
  try {
    return localStorage.getItem("openmathmodelSelectedModel") || "auto";
  } catch {
    return "auto";
  }
}

/** 拖到窗口任意位置都别让浏览器直接打开文件，否则用户会丢掉正在写的任务描述。 */
function bindWindowGuard(): void {
  if (windowGuardBound) return;
  windowGuardBound = true;
  const block = (event: DragEvent): void => {
    if (!hasFiles(event)) return;
    if (event.target instanceof Element && event.target.closest(".composer")) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "none";
  };
  window.addEventListener("dragover", block);
  window.addEventListener("drop", block);
  if ("showPopover" in HTMLElement.prototype) {
    const dismissTip = (event: Event): void => {
      const tip = document.querySelector<HTMLElement>(".composer-attachment-tooltip:popover-open");
      if (tip && event.target !== tip) tip.hidePopover();
    };
    window.addEventListener("scroll", dismissTip, { capture: true, passive: true });
    window.addEventListener("resize", dismissTip);
  }
}

function mountOne(composer: HTMLElement): void {
  if (composer.dataset.attachmentsBound === "true") return;
  composer.dataset.attachmentsBound = "true";

  const store = createAttachmentStore();
  registry.set(composer, store);

  const tray = buildTray();
  const tools = composer.querySelector(".composer-tools");
  composer.insertBefore(tray, tools);
  composer.append(buildDropzone());

  const list = tray.querySelector<HTMLElement>("[data-composer-attachment-list]");
  const modalityHint = tray.querySelector<HTMLElement>("[data-composer-attachment-modality]");
  const status = tray.querySelector<HTMLElement>("[data-composer-attachment-status]");
  const head = tray.querySelector<HTMLButtonElement>("[data-composer-attachments-toggle]");
  const countHost = tray.querySelector<HTMLElement>("[data-composer-attachment-count]");
  const fileInput = composer.querySelector<HTMLInputElement>("input[type=\"file\"]");
  if (fileInput) fileInput.accept = ACCEPT_ATTRIBUTE;

  let collapsed = false;
  const setCollapsed = (next: boolean): void => {
    collapsed = next;
    tray.classList.toggle("is-collapsed", next);
    if (list) list.inert = next;
    head?.setAttribute("aria-expanded", String(!next));
  };
  head?.addEventListener("click", event => {
    event.preventDefault();
    setCollapsed(!collapsed);
  });

  // 单模态提醒（ADR-0010）：附件含图且生效模型判定为纯文本时，在托盘内提示
  // 「图片不会被模型看到」。解析是异步的，用序号丢弃过期结果。
  let modalityEvaluation = 0;
  const updateModalityHint = (): void => {
    if (!modalityHint) return;
    const images = store.list().reduce((sum, item) => sum + (item.parse?.images ?? 0), 0);
    const evaluation = ++modalityEvaluation;
    if (images <= 0) {
      modalityHint.hidden = true;
      modalityHint.textContent = "";
      return;
    }
    void resolveSelectedModality(selectedModelValue()).then(effective => {
      if (evaluation !== modalityEvaluation) return;
      const message = modalityNotice(images, effective);
      modalityHint.hidden = !message;
      modalityHint.textContent = message;
    });
  };

  // 保留已有卡片，状态变化时悬浮提示和键盘焦点跟随同一个附件。
  const cards = new Map<string, HTMLElement>();
  let knownCount = 0;
  const render = (): void => {
    const attachments = store.list();
    // 聊天页的输入框是定高绝对定位的，挂上附件后要靠这个类切成自适应高度。
    composer.classList.toggle("has-attachments", attachments.length > 0);
    tray.hidden = attachments.length === 0 && (status?.hidden ?? true);
    // 收起状态下新增附件自动展开，否则拖入文件后界面毫无动静像没生效。
    if (attachments.length > knownCount && collapsed) setCollapsed(false);
    knownCount = attachments.length;
    if (!attachments.length && collapsed) setCollapsed(false);
    const currentIds = new Set(attachments.map(item => item.id));
    for (const [id, card] of cards) {
      if (currentIds.has(id)) continue;
      card.remove();
      cards.delete(id);
    }
    let enterIndex = 0;
    for (const attachment of attachments) {
      let card = cards.get(attachment.id);
      if (!card) {
        card = buildCard(attachment);
        card.classList.add("composer-attachment-enter");
        card.style.setProperty("--enter-index", String(enterIndex++));
        cards.set(attachment.id, card);
        list?.append(card);
      }
      updateCard(card, attachment);
    }
    if (countHost) {
      const settled = attachments.filter(item =>
        !item.readingOnServer && item.phase !== "parsing" && item.phase !== "uploading",
      ).length;
      renderRollingCount(countHost, `${settled}/${attachments.length}`);
    }
    updateModalityHint();
  };

  const report = (message: string, kind: "status" | "error"): void => {
    if (!status) return;
    status.hidden = !message;
    status.textContent = message;
    status.dataset.kind = kind;
    if (message) tray.hidden = false;
  };

  const intake = (files: readonly File[]): void => {
    if (files.length === 0) return;
    const rejected = store.add(files);
    if (rejected.length === 0) report("", "status");
    else report(rejected.map(item => `${item.name}：${item.reason}`).join("；"), "error");
    render();
  };

  store.subscribe(render);

  const state: DragState = { depth: 0 };
  const setDragging = (active: boolean): void => {
    composer.classList.toggle("is-dropping", active);
  };

  composer.addEventListener("dragenter", event => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    state.depth += 1;
    setDragging(true);
  });
  composer.addEventListener("dragover", event => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = "copy";
  });
  composer.addEventListener("dragleave", event => {
    if (!hasFiles(event)) return;
    state.depth = Math.max(0, state.depth - 1);
    if (state.depth === 0) setDragging(false);
  });
  composer.addEventListener("drop", event => {
    if (!hasFiles(event) || !event.dataTransfer) return;
    event.preventDefault();
    state.depth = 0;
    setDragging(false);
    void collectDroppedFiles(event.dataTransfer).then(intake);
  });

  composer.addEventListener("paste", event => {
    const files = Array.from(event.clipboardData?.files ?? []);
    if (files.length === 0) return;
    // 剪贴板同时带文字和文件时以文字为准，避免复制一段话就误传截图。
    if (event.clipboardData?.getData("text/plain").trim()) return;
    event.preventDefault();
    intake(files);
  });

  fileInput?.addEventListener("change", () => {
    intake(Array.from(fileInput.files ?? []));
    // 清空原生选择，移除后再选同一个文件才能重新触发 change。
    fileInput.value = "";
  });

  composer.addEventListener("click", event => {
    const target = event.target instanceof Element
      ? event.target.closest<HTMLElement>("[data-attachment-remove]")
      : null;
    if (!target?.dataset.attachmentRemove) return;
    event.preventDefault();
    event.stopPropagation();
    store.remove(target.dataset.attachmentRemove);
    report("", "status");
    render();
  });

  // 模型选择器与附件同在 composer 里：点击后下一拍重估提醒，切换模型立即反映。
  composer.addEventListener("click", () => window.setTimeout(updateModalityHint, 0));
}

/** 每次切屏调用：为当前页面里新渲染出来的输入框补挂附件能力。 */
export function mountComposerAttachments(): void {
  bindWindowGuard();
  document.querySelectorAll<HTMLElement>(".composer").forEach(mountOne);
}

/** 取指定区域内输入框的附件集合，供任务创建流程读取解析结果。 */
export function attachmentsWithin(root: ParentNode): AttachmentStore | undefined {
  const composer = root.querySelector(".composer");
  return composer ? registry.get(composer) : undefined;
}

/** 直接以 composer 元素取附件集合（对话发送处理器手里已有该元素）。 */
export function attachmentsOf(composer: Element): AttachmentStore | undefined {
  return registry.get(composer);
}
