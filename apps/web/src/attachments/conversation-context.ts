/**
 * 把输入框附件折算成随对话消息发送的上下文块（ADR-0010 批次三）。
 *
 * 文本类附件直接用浏览器解析结果；浏览器解不动的（图片、扫描件、旧格式）
 * 现场调用服务端即席解析（含可选 VL），并把权威结果如实回写附件卡片——
 * 卡片只在请求实际进行时显示正在解析。
 */

import { localFirstEnabled } from "../preferences/privacy-preferences";
import { parseAttachmentOnServer, type AdhocParseResult } from "./adhoc-parse";
import { formatBytes } from "./limits";
import type { ParseOutcome } from "./parse";
import type { Attachment, AttachmentStore } from "./store";

/** 单附件并入对话的正文上限与总预算：对话上下文比草稿摘要（4000）宽裕。 */
const PER_ATTACHMENT_CAP = 8000;
const TOTAL_BUDGET = 20000;

/** 服务端状态映射到卡片状态：unsupported 不是失败，按「未提取到文字」展示原因。 */
function outcomeFromServer(result: AdhocParseResult): ParseOutcome {
  const status = result.status === "unsupported" ? "empty"
    : result.status === "failed" ? "failed"
      : result.status;
  return {
    status,
    text: result.text,
    characters: result.characters,
    metrics: [],
    notice: result.detail ?? (result.status === "ready" ? `服务端已解析（${result.engine}）` : undefined),
    ...(result.images ? { images: result.images } : {}),
  };
}

export interface ConversationAttachmentContext {
  /** 并入用户消息的上下文块；无附件时为空串 */
  block: string;
  names: string[];
}

const activeReads = new WeakMap<Attachment, Promise<string>>();

async function resolveText(store: AttachmentStore, attachment: Attachment): Promise<string> {
  const local = attachment.parse?.text?.trim() ?? "";
  // 「敏感文件优先本地处理」（数据与隐私）开启时，浏览器能解析的内容不再上传；
  // 关闭时改用服务端权威解析（OCR 与内嵌图统计更完整），本地结果仅作兜底。
  if (local && localFirstEnabled()) {
    if (attachment.parse?.status === "server-pending") {
      store.update(attachment.id, { parse: { ...attachment.parse, status: "partial" } });
    }
    return local;
  }
  const existing = activeReads.get(attachment);
  if (existing) return existing;
  const read = readOnServer(store, attachment, local).finally(() => {
    activeReads.delete(attachment);
    store.update(attachment.id, { readingOnServer: false });
  });
  activeReads.set(attachment, read);
  return read;
}

async function readOnServer(store: AttachmentStore, attachment: Attachment, local: string): Promise<string> {
  store.update(attachment.id, { readingOnServer: true });
  const parsed = await parseAttachmentOnServer(attachment.file);
  if (!parsed?.text.trim() && local && attachment.parse) {
    const parse = attachment.parse;
    store.update(attachment.id, { parse: {
      ...parse, status: parse.status === "server-pending" ? "partial" : parse.status,
      notice: "本次使用本地提取的文字",
    } });
    return local;
  }
  const outcome: ParseOutcome = parsed ? outcomeFromServer(parsed) : {
    status: "failed", text: "", characters: 0, metrics: [], images: attachment.parse?.images,
    notice: "服务端解析超时或暂不可用，本次消息未能读取该附件内容，可稍后重试",
  };
  store.update(attachment.id, { parse: outcome });
  return outcome.text.trim();
}

export async function collectConversationAttachments(
  store: AttachmentStore,
  passthroughIds?: ReadonlySet<string>,
  /** 只折算这些附件（首页对话：每个附件只注入一次）；缺省为托盘里的全部附件。 */
  only?: ReadonlySet<string>,
): Promise<ConversationAttachmentContext> {
  await store.settled();
  const items = store.list().filter(item => !only || only.has(item.id));
  if (items.length === 0) return { block: "", names: [] };

  let budget = TOTAL_BUDGET;
  const sections: string[] = [];
  const names: string[] = [];
  for (const item of items) {
    names.push(item.file.name);
    if (passthroughIds?.has(item.id)) {
      // 原图已直通视觉模型（ADR-0010）：跳过分钟级 OCR，上下文只留元信息；
      sections.push(
        `【附件：${item.file.name}】（${item.descriptor.label}，${formatBytes(item.file.size)}）\n`
        + "（原图已随本条消息直接提供给当前视觉模型，请直接读图作答）",
      );
      store.update(item.id, {
        parse: {
          status: "ready", asImage: true, text: "", characters: 0, metrics: [], images: item.parse?.images ?? 1,
        },
      });
      continue;
    }
    const text = await resolveText(store, item);
    const parse = store.list().find(candidate => candidate.id === item.id)?.parse;
    const meta = [item.descriptor.label];
    if (parse?.characters) meta.push(`${parse.characters.toLocaleString("zh-CN")} 字`);
    if (parse?.images) meta.push(`${parse.images} 张图`);
    const capped = text.slice(0, Math.max(0, Math.min(PER_ATTACHMENT_CAP, budget)));
    budget -= capped.length;
    // 一份已读附件占一条 JSON 记录。正文里的换行、文件名或用户追问不会串入另一份证据。
    sections.push(capped
      ? `【附件摘录】${JSON.stringify({ name: item.file.name, text: capped })}`
      : `【附件：${item.file.name}】（${meta.join("，")}）\n（未能提取文本${parse?.notice ? `：${parse.notice}` : ""}）`);
  }
  return {
    block: `用户随本条消息提供了 ${items.length} 个附件，内容如下：\n\n${sections.join("\n\n")}`,
    names,
  };
}
