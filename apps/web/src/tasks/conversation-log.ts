/**
 * 按对话归属隔离的本机对话记录（只读兜底）。
 *
 * 对话记录自 ADR-0016 起存服务端（chat_turns，经 /api/chat/turns 系列接口读写）：
 * 生成是服务端的后台作业，页面断连不再丢轮。本模块保留的是托管轮上线前落在
 * localStorage 里的旧记录——重进任务时照常渲染在服务端记录之前，不再写入新条目；
 * 删除任务 / 关闭「保存任务历史」时随服务端记录一起清掉。零依赖，可直接在
 * Node 测试里加载。
 *
 * 归属 id 有两种，键空间不重叠：任务页对话用运行 `run_…`；首页普通对话
 * 不建项目、没有运行，用 tasks/chat-sessions 发的 `chat_…`。
 */

const LOG_KEY_PREFIX = "openmathmodel.chatLog.v1.";
/** 上一代「在途轮」记录的键前缀：已废弃，清理时一并删除。 */
const LEGACY_PENDING_KEY_PREFIX = "openmathmodel.chatPending.v1.";
const SCOPE_ID_PATTERN = /^(?:run|chat)_[0-9a-f]{32}$/;
const MAX_NOTE_CHARS = 300;

/** 回复执行轨迹的一行（已落定状态）：恢复对话时按原样重建过程区。 */
export interface ConversationTraceRow {
  icon: string;
  title: string;
  suffix?: string;
  detail?: string;
  /** 已落定的耗时文本（如 "12.3s"）；恢复时直接展示，不再走秒。 */
  elapsed?: string;
  elapsed_ms?: number;
  narration?: string;
  web_sources?: WebSource[];
}

export interface WebSource {
  title: string;
  url: string;
  kind: "page" | "snippet";
  accessed: string;
  published?: string;
  excerpt: string;
}

// 兼容旧版写入服务端和本机的内部事件。路由、评分、上下文装配仍在后台执行。
const INTERNAL_TRACE_TITLES = new Set([
  "接待判定", "已判定问题难度", "分析请求", "选择对话工具", "选择回答方式",
  "工具调度未通过校验", "结束工具调用", "已读取任务与对话上下文", "已同步给执行中的智能体",
  "已生成回复", "已暂停（保留部分回复）", "已解析并注入附件", "已添加上下文引用", "原图已直通视觉模型",
]);

const KNOWLEDGE_ACTIVITY = new Set(["检索知识库", "阅读知识卡片", "读取知识卡片"]);

/** 首页直播、续接、历史与工作台旧回复统一在这里归并，服务端的完整工具观测仍可供答复引用。 */
export function visibleReplyTrace(rows: ConversationTraceRow[]): ConversationTraceRow[] {
  const visible: ConversationTraceRow[] = [];
  for (const row of rows) {
    if (typeof row?.title !== "string") continue;
    const title = row.title.split("·", 1)[0].trim();
    if (INTERNAL_TRACE_TITLES.has(title) || title === "查询当前时间" || title === "计算失败") continue;
    // 单步四则运算与时钟查询直接体现在回答；作为核对资料的一步，计算也归入最终答案。
    if (title === "计算" && (visible.length || !row.suffix || /^\s*[+-]?[\d.]+\s*[+*/-]\s*[+-]?[\d.]+\s*$/.test(row.suffix))) continue;
    if (row.narration === "匹配内容仅见于本轮输入。") continue;
    const previous = visible.at(-1);
    const sourceLookup = title === "查找对话记录" && row.detail?.includes(" · 摘录第 ") && !row.detail.startsWith("用户 · ");
    // 附件已在本轮取得时，等查找结果能定位来源才补明细，避免在途的通用检索行闪现。
    if (previous?.title === "核对附件" && title === "查找对话记录" && row.elapsed_ms === undefined && !row.detail) continue;
    const displayTitle = KNOWLEDGE_ACTIVITY.has(title) ? "查阅知识库"
      : sourceLookup ? "核对附件" : row.title;
    const grouped = displayTitle === "核对附件" || displayTitle === "查阅知识库" || displayTitle === "查找对话记录";
    if (grouped && previous?.title === displayTitle) {
      if (sourceLookup && row.detail) {
        const hits = row.detail.split("\n");
        const names = new Set(hits.map(line => line.split(" · 摘录第 ")[0]));
        const kept = (previous.detail || "").split("\n").filter(line =>
          line && !(line.includes(" · 摘录开头 · ") && names.has(line.split(" · 摘录开头 · ")[0])));
        previous.detail = [...new Set([...kept, ...hits])].join("\n");
      } else {
        previous.detail = [...new Set([previous.detail, row.detail].filter(Boolean))].join("\n\n");
      }
      if (row.elapsed_ms !== undefined) previous.elapsed_ms = (previous.elapsed_ms ?? 0) + row.elapsed_ms;
      if (displayTitle !== "核对附件" && row.suffix && row.suffix !== previous.suffix) delete previous.suffix;
      delete previous.narration;
    } else {
      const result = { ...row, title: displayTitle, ...(sourceLookup ? { suffix: "", narration: "" } : {}) };
      if (result.elapsed && /^(?:<\s*)?0(?:\.\d+)?s$/.test(result.elapsed)) delete result.elapsed;
      visible.push(result);
    }
  }
  return visible;
}

export interface ConversationLogEntry {
  role: "user" | "assistant";
  text: string;
  /** 系统自动发起的开场分析（没有对应的用户气泡）。 */
  opening?: boolean;
  /** 随消息发送的附件名，恢复时重建气泡下的纸夹徽标。 */
  attachments?: string[];
  /** 回复的执行轨迹（附件解析/难度路由/运行控制回执等真实过程）。 */
  trace?: ConversationTraceRow[];
  /**
   * 回复的思考过程（推理型模型）：只用于恢复「已思考」回看盒，不回传模型
   * （agent-chat 的请求历史仍然只有正文）。
   */
  reasoning?: string;
  /**
   * 回复在生成中被打断（接口报错 / 用户暂停 / 服务重启）：text 是打断前已收到的
   * 半截正文（可能为空），reasoning 同理；note 说明原因。这是唯一允许空 text 的
   * 条目形态——用户的提问必须留下来，不能因为回复没收完就连问题一起消失。
   * 服务端的托管轮按同一形态映射到页面（见页面层 entryFromTurn）。
   */
  interrupted?: boolean;
  note?: string;
  /**
   * 服务端托管轮的 id 与用户评价（赞 / 踩）：只有由 entryFromTurn 映射来的条目才有，
   * 回复右下角的评价按钮据此回显并回写；本机旧记录没有服务端实体，不带这两项。
   */
  turnId?: string;
  feedback?: "up" | "down" | null;
}

/** 轨迹上限：行数与字段长度都收口（服务端 PATCH 与本机旧记录同一口径）。 */
const MAX_TRACE_ROWS = 8;
const MAX_TRACE_FIELD_CHARS = 600;

export function sanitizeTrace(value: unknown): ConversationTraceRow[] {
  if (!Array.isArray(value)) return [];
  const rows: ConversationTraceRow[] = [];
  for (const item of value.slice(0, MAX_TRACE_ROWS)) {
    const row = item as Partial<ConversationTraceRow>;
    if (typeof row?.icon !== "string" || typeof row?.title !== "string" || !row.title) continue;
    const sources = Array.isArray(row.web_sources) ? row.web_sources.slice(0, 2).flatMap(source => {
      if (!source || (source.kind !== "page" && source.kind !== "snippet")
        || typeof source.url !== "string" || !/^https?:\/\//i.test(source.url)
        || typeof source.title !== "string" || typeof source.excerpt !== "string") return [];
      return [{ kind: source.kind, url: source.url.slice(0, 2048), title: source.title.slice(0, 200),
        excerpt: source.excerpt.slice(0, 400), accessed: typeof source.accessed === "string" ? source.accessed.slice(0, 64) : "",
        published: typeof source.published === "string" ? source.published.slice(0, 64) : "" }];
    }) : [];
    rows.push({
      ...(sources.length ? { web_sources: sources } : {}),
      icon: row.icon.slice(0, 40),
      title: row.title.slice(0, 120),
      ...(typeof row.suffix === "string" && row.suffix ? { suffix: row.suffix.slice(0, 40) } : {}),
      ...(typeof row.detail === "string" && row.detail ? { detail: row.detail.slice(0, MAX_TRACE_FIELD_CHARS) } : {}),
      ...(typeof row.elapsed === "string" && row.elapsed ? { elapsed: row.elapsed.slice(0, 20) } : {}),
      ...(typeof row.elapsed_ms === "number" && Number.isFinite(row.elapsed_ms) && row.elapsed_ms >= 0
        ? { elapsed_ms: row.elapsed_ms } : {}),
      ...(typeof row.narration === "string" && row.narration ? { narration: row.narration.slice(0, MAX_TRACE_FIELD_CHARS) } : {}),
    });
  }
  return rows;
}

function keyFor(scopeId: string): string {
  return LOG_KEY_PREFIX + scopeId;
}

export function parseConversationLog(raw: string | null): ConversationLogEntry[] {
  if (!raw) return [];
  let payload: unknown;
  try {
    payload = JSON.parse(raw);
  } catch {
    return [];
  }
  const entries = (payload as { entries?: unknown })?.entries;
  if (!Array.isArray(entries)) return [];
  const result: ConversationLogEntry[] = [];
  for (const item of entries) {
    const entry = item as {
      role?: unknown; text?: unknown; opening?: unknown; attachments?: unknown; trace?: unknown; reasoning?: unknown;
      interrupted?: unknown; note?: unknown;
    };
    if (entry?.role !== "user" && entry?.role !== "assistant") continue;
    if (typeof entry.text !== "string") continue;
    // 被打断的回复允许空正文（问题要留下，回复可能一字未收）；其余条目空文本视为坏数据
    const interrupted = entry.role === "assistant" && entry.interrupted === true;
    if (!entry.text && !interrupted) continue;
    const attachments = Array.isArray(entry.attachments)
      ? entry.attachments.filter((name): name is string => typeof name === "string")
      : [];
    const trace = sanitizeTrace(entry.trace);
    result.push({
      role: entry.role,
      text: entry.text,
      ...(entry.opening === true ? { opening: true } : {}),
      ...(attachments.length > 0 ? { attachments } : {}),
      ...(trace.length > 0 ? { trace } : {}),
      ...(typeof entry.reasoning === "string" && entry.reasoning ? { reasoning: entry.reasoning } : {}),
      ...(interrupted ? { interrupted: true } : {}),
      ...(interrupted && typeof entry.note === "string" && entry.note ? { note: entry.note.slice(0, MAX_NOTE_CHARS) } : {}),
    });
  }
  return result;
}

export function loadConversationLog(scopeId: string): ConversationLogEntry[] {
  if (!SCOPE_ID_PATTERN.test(scopeId)) return [];
  try {
    return parseConversationLog(localStorage.getItem(keyFor(scopeId)));
  } catch {
    return [];
  }
}

/** 删除任务或对话时调用：清掉该归属的本机旧记录（服务端记录由调用方另行删除）。 */
export function clearConversationLog(scopeId: string): void {
  try {
    localStorage.removeItem(keyFor(scopeId));
    localStorage.removeItem(LEGACY_PENDING_KEY_PREFIX + scopeId);
  } catch {
    // 没有存储就没有记录可清。
  }
}

/** 关闭「保存任务历史」时调用：清空本机全部旧对话记录（服务端记录由服务端同步清空）。 */
export function clearAllConversationLogs(): void {
  try {
    const doomed: string[] = [];
    for (let index = 0; index < localStorage.length; index += 1) {
      const key = localStorage.key(index);
      if (key?.startsWith(LOG_KEY_PREFIX) || key?.startsWith(LEGACY_PENDING_KEY_PREFIX)) doomed.push(key);
    }
    doomed.forEach(key => localStorage.removeItem(key));
  } catch {
    // 同上。
  }
}
