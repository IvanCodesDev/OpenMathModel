/**
 * 五个流程页面的正文绑定：stage-outputs（五类页面正文契约）→ 现有 DOM 槽位。
 *
 * 原则（界面基线 ADR-0006 / AGENTS 第 5 节）：
 * - 只做内容填充与「无真实数据源的演示区」隐藏，不改页面骨架、路由与交互；
 * - 契约为 null（阶段未完成 / 模拟链路）时保留演示模板内容原样；
 * - 五个阶段面板同存于合并工作台的 DOM 中（隐藏切换），一次调用全部填充；
 * - 每个面板按 updated_at 做幂等签名，SSE 高频刷新不重复渲染；
 * - 论文编辑器让位于用户主权：用户编辑过的本机草稿（task-autosave 带
 *   user_edited 标记）绝不覆盖；新到的论文正文按打字机节奏流式呈现。
 */

import type {
  DatasetProfile,
  DeliveryManifest,
  DocumentDraft,
  ExperimentSummary,
  PlanProposal,
} from "@openmathmodel/contracts";
import { currentLocale, t } from "../i18n/locale";
import { demoteLeakedPaperDraft, readUserPaperDraft } from "../tasks/paper-draft";
import { renderMarkdown } from "../text/markdown";
import { typesetMath } from "../text/math-typeset";
import { approvalEvidenceStamp, describeApprovalEvidence } from "./approval-evidence";
import { describeCleanData } from "./clean-data";
import { deliveryPackageUrl, describeDelivery } from "./delivery-record";
import type { DeliveryView } from "./delivery-record";
import { describeCleaning, describeReview, describeRobustness, formatMetricValue } from "./experiment-notes";
import type { ReviewSection, RoundComparisonView } from "./experiment-notes";
import { openFigureLightbox } from "./figure-lightbox";
import { modelingWorkspaceApi } from "./modeling-workspace-api";
import type { StageOutputsPayload } from "./modeling-workspace-api";
import {
  FINDING_KIND_REASONS,
  FROZEN_STAGE_LABELS,
  describePaperAudit,
  paperAuditStamp,
  summarizeFindingKinds,
} from "./paper-audit";
import { figureImageResolver, summarizeFigures } from "./paper-figures";
import type { FigureSource } from "./paper-figures";
import { describePaperPackage, describeResultFigures } from "./result-figures";
import type { FigureCard } from "./result-figures";
import { delimiterLabel, describeRawData, isPreviewableName, previewTable } from "./table-preview";
import { referenceRows, summarizeReferences } from "./paper-references";
import type { PlanDecisionView } from "./plan-decision";
import {
  describePlanDecision,
  fallbackCondition,
  languageLabel,
  planProposalStamp,
  planRoleLabel,
  recommendedPlan as pickRecommendedPlan,
} from "./plan-decision";
import {
  IMPACT_LABELS,
  KIND_LABELS,
  STATUS_LABELS,
  describeAssumptions,
  describeSymbols,
} from "./plan-tables";

function el<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  className?: string,
  text?: string,
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function icon(name: string): HTMLElement {
  const node = el("i", `ph ph-${name}`);
  node.setAttribute("aria-hidden", "true");
  return node;
}

/**
 * LLM 富文本 → 块级内容：模型产出的思路/理由/总结常带 markdown 标记与公式，
 * 直接 textContent 会把 **加粗**、`代码`、$公式$ 原样示人。渲染为受限 markdown，
 * 公式排版由各面板渲染完后统一 typesetMath 触发。
 */
function richBlock(text: string): HTMLElement {
  const host = el("div", "stage-rich-text");
  host.innerHTML = renderMarkdown(text);
  return host;
}

/** 行内富文本（列表项、结论条这类单句槽位）：解包 renderMarkdown 的外层 <p>。 */
function richInline(text: string): HTMLElement {
  const host = el("span", "stage-rich-inline");
  const block = el("div");
  block.innerHTML = renderMarkdown(text);
  if (block.childElementCount === 1 && block.firstElementChild instanceof HTMLParagraphElement) {
    host.append(...block.firstElementChild.childNodes);
  } else {
    // 罕见：单句槽位里出现多块结构（多段/列表），退回块级呈现避免内容丢失
    host.classList.add("stage-rich-multi");
    host.append(...block.childNodes);
  }
  return host;
}

/** 面板级幂等：同一份 updated_at 只渲染一次（SSE 每 80ms 可能触发刷新）。 */
function shouldRender(panel: HTMLElement, key: string, stamp: string): boolean {
  const marker = `${key}:${stamp}`;
  if (panel.dataset.stageContentStamp === marker) return false;
  panel.dataset.stageContentStamp = marker;
  panel.dataset.stageContentSource = "api";
  return true;
}

// ── 版面精简规则：模型产出长度不可控，页面槽位按「精华上屏、细节收纳」处理 ──
//
// R1 结论条只放第一句（完整内容悬停可见）；
// R2 表格里的字段清单渲染成「字段名」徽标，完整含义放悬停与字段说明页；
// R3 长句列表项与策略段落按行数截断，点击展开全文；
// R4 纯演示的子分页（无真实数据源）在真实数据到达后隐藏，不拿假数据示人。

/** R1：取第一句（遇句读符号截断，过长再按字数截）；返回 [上屏文本, 是否截过]。 */
function leadSentence(text: string, maxChars = 72): [string, boolean] {
  const compact = text.replace(/\s+/g, " ").trim();
  const match = /[。！？!?；;]/.exec(compact);
  let lead = match ? compact.slice(0, match.index + 1) : compact;
  if ([...lead].length > maxChars) lead = [...lead].slice(0, maxChars).join("") + "…";
  return [lead, lead !== compact];
}

/** R3：多行截断 + 点击展开收起。截断行数由 CSS 变量控制，展开态可再点回。 */
function clampExpandable(node: HTMLElement, lines: number): HTMLElement {
  node.classList.add("stage-clamp");
  node.style.setProperty("--stage-clamp-lines", String(lines));
  node.title = t("点击展开或收起全文");
  node.addEventListener("click", () => node.classList.toggle("is-open"));
  return node;
}

/** R3 收尾：渲染后把实际没溢出的条目摘掉截断态（不给短内容留误导的手型）。
 *  隐藏面板（未激活的分页）量不到高度，保留截断态等下次展开时自然生效。 */
function settleClamps(scope: HTMLElement): void {
  window.requestAnimationFrame(() => {
    scope.querySelectorAll<HTMLElement>(".stage-clamp:not(.is-open)").forEach(node => {
      if (node.offsetParent === null) return;
      if (node.scrollHeight <= node.clientHeight + 2) {
        node.classList.remove("stage-clamp");
        node.removeAttribute("title");
      }
    });
  });
}

/** R2：字段字符串「名称：说明（单位）」→ 名称与说明两段（多种分隔符兼容）。 */
function splitField(field: string): { name: string; note: string } {
  const compact = field.replace(/\s+/g, " ").trim();
  const separator = /[:：]/.exec(compact);
  if (separator && separator.index > 0 && separator.index <= 32) {
    return {
      name: compact.slice(0, separator.index).trim(),
      note: compact.slice(separator.index + 1).trim(),
    };
  }
  const paren = /[（(]/.exec(compact);
  if (paren && paren.index > 0 && paren.index <= 32) {
    return {
      name: compact.slice(0, paren.index).trim(),
      note: compact.slice(paren.index).replace(/^[（(]|[）)]$/g, "").trim(),
    };
  }
  return { name: compact, note: "" };
}

/** R2：字段名徽标墙（超出上限折叠为 +N，悬停看完整含义）。 */
function fieldChips(fields: string[], maxVisible = 10): HTMLElement {
  const host = el("span", "stage-field-chips");
  fields.slice(0, maxVisible).forEach(field => {
    const { name, note } = splitField(field);
    const chip = el("span", "stage-field-chip", name);
    chip.title = note ? `${name}：${note}` : name;
    host.append(chip);
  });
  if (fields.length > maxVisible) {
    const more = el("span", "stage-field-chip is-more", `+${fields.length - maxVisible}`);
    more.title = t("完整字段清单见「字段说明」页");
    host.append(more);
  }
  return host;
}

/** R4：隐藏子分页入口（撤走演示页，或可填充页在真实内容就绪前先藏起）。 */
function hideWorkspaceTab(workspace: HTMLElement, key: string, fallbackKey: string): void {
  const tab = workspace.querySelector<HTMLElement>(`[data-workspace-tab="${key}"]`);
  const panel = workspace.querySelector<HTMLElement>(`[data-workspace-panel="${key}"]`);
  if (tab && !tab.hidden) {
    // 用户恰好停在该分页时先切回主页面，再撤走入口
    if (tab.classList.contains("active")) {
      workspace.querySelector<HTMLElement>(`[data-workspace-tab="${fallbackKey}"]`)?.click();
    }
    tab.hidden = true;
  }
  if (panel && tab?.hidden) panel.classList.remove("active");
}

/** 可填充分页的真实内容已就绪：放出被藏起的入口。 */
function revealWorkspaceTab(root: HTMLElement, key: string): void {
  const tab = root.querySelector<HTMLElement>(`[data-workspace-tab="${key}"]`);
  if (tab) tab.hidden = false;
}

//: 各工作区的分页处置表：demo = 永远没有真实数据源的纯演示页（真实运行直接
//: 撤走）；fillable = 有真实数据源、内容就绪后由渲染器放出的页。
const STAGE_TAB_PLAN: Array<{
  workspace: string;
  primary: string;
  demo: string[];
  fillable: string[];
}> = [
  // 清洗数据自 H4 切片 s23 起有真实数据源（dataset-profile.cleaning + outputs / decision）；
  // 原始数据自 s27 起有（dataset-profile.inputs + 表格产物预览）——数据页不再有纯演示分页
  { workspace: ".data-report-workspace", primary: "data-report", demo: [], fillable: ["raw-data", "clean-data", "field-guide"] },
  // 模型假设 / 符号表自 H3 切片 2 起有真实数据源（plan-proposal.assumptions / symbols）
  { workspace: ".model-plan-workspace", primary: "model-plan", demo: [], fillable: ["assumptions", "symbols", "implementation"] },
];

/**
 * 真实运行的子分页纪律（R4）：进入真实任务即撤走纯演示分页（今天已没有），可填充分页
 * （原始数据、清洗数据、字段说明、模型假设、符号表、实现计划）先藏起，等对应阶段的真实
 * 内容渲染后再放出。
 * 幂等，控制器每次快照刷新都可安全调用；演示页（无运行身份）不受影响。
 */
export function prepareStageTabs(root: HTMLElement): void {
  for (const plan of STAGE_TAB_PLAN) {
    const workspace = root.querySelector<HTMLElement>(plan.workspace);
    if (!workspace) continue;
    for (const key of plan.demo) hideWorkspaceTab(workspace, key, plan.primary);
    for (const key of plan.fillable) {
      const filled = workspace.querySelector<HTMLElement>(`[data-workspace-panel="${key}"]`)
        ?.dataset.stageContentSource === "api";
      if (!filled) hideWorkspaceTab(workspace, key, plan.primary);
    }
  }
}

// ── 结论条目（结果页「稳健性与风险结论」/ 数据页「清洗执行与独立审稿」共用） ──────

interface NoteContent {
  /** 判定文字（通过 / 未通过 / 通过验收…）：标题后的第一枚标签，随条目色调着色。 */
  status?: string;
  /** 实测与阈值、轮数、复跑一致性这类短事实：标题后的中性小标签。 */
  facts?: string[];
  /** 模型或脚本给的说明长句：另起一行、次要色（R3：默认两行截断、点击展开）。 */
  detail?: string;
}

/**
 * 三态条目：图标按 is-* 着色。标题行 = 名称 + 状态 / 事实小标签，说明另起一行——名称、数字与
 * 长句分层呈现，不拼成同一段。没有名称的条目（风险）说明本身就是正文。
 */
function noteItem(tone: string, iconName: string, title: string, content: NoteContent = {}): HTMLElement {
  const item = el("li", `is-${tone}`);
  const body = el("div", "stage-note-body");
  if (title) {
    const head = el("div", "stage-note-head");
    head.append(el("strong", "stage-note-title", title));
    if (content.status) head.append(el("span", `stage-note-tag is-${tone}`, content.status));
    for (const fact of content.facts ?? []) head.append(el("span", "stage-note-tag", fact));
    body.append(head);
  }
  if (content.detail) {
    const detail = richInline(content.detail);
    detail.classList.add(title ? "stage-note-detail" : "stage-note-text");
    body.append(clampExpandable(detail, 2));
  }
  item.append(icon(iconName), body);
  return item;
}

/** 几段说明接成一段：前一段已以句读收尾时不再补「。」（审稿结论常自带句号）。 */
function joinClauses(parts: string[]): string {
  return parts.filter(Boolean).reduce(
    (text, part) => (!text ? part : /[。！？；.!?;]$/.test(text) ? `${text}${part}` : `${text}。${part}`),
    "",
  );
}

/** 条目分组（结果页稳健性小节按来源分组）：带发丝线的组名 + 可选导语；没有条目的组不出现。 */
function noteGroup(title: string, items: Array<HTMLElement | null>, lead = ""): HTMLElement | null {
  const filled = items.filter((item): item is HTMLElement => item !== null);
  if (!filled.length) return null;
  const group = el("div", "stage-note-group");
  group.append(el("h3", "stage-note-group-title", title));
  if (lead) {
    const text = richInline(lead);
    text.classList.add("stage-note-lead");
    group.append(clampExpandable(text, 2));
  }
  const list = el("ul", "stage-note-list");
  list.append(...filled);
  group.append(list);
  return group;
}

/**
 * 独立审稿条目（§8.4 生成者-评审者环，三个沙盒消费方同一套）：通过一条绿勾带轮数 /
 * 意见数 / 复跑三态；僵持红叉并把未解决的阻断性意见摆出来；没派出去的审稿写明原因；
 * 审稿环之前的运行没有该键 → null（不出现）。
 */
function reviewNoteItem(subject: string, skipped: string, section: ReviewSection): HTMLElement | null {
  if (section.kind === "absent") return null;
  if (section.kind === "skipped") {
    return noteItem("warn", "warning-circle", t(skipped), { detail: section.reason });
  }
  const rerunCopy = section.rerun === "consistent" ? "复跑一致" : section.rerun === "inconsistent" ? "复跑不一致" : "未复跑";
  const findings = section.findings
    .map(row => `[${t(row.severityLabel)}] ${row.text}`)
    .join("；");
  if (section.kind === "stalemate") {
    return noteItem("fail", "x-circle", t(subject), {
      status: t("未通过"),
      facts: [`${section.rounds} ${t("轮")}`, `${section.blockers} ${t("条阻断性意见未解决")}`, t(rerunCopy)],
      detail: joinClauses([section.reason, findings && `${t("未解决意见")}：${findings}`]),
    });
  }
  return noteItem("pass", "check-circle", t(subject), {
    status: t("通过"),
    facts: [`${section.rounds} ${t("轮")}`, `${section.findings.length} ${t("条意见")}`, t(rerunCopy)],
    detail: joinClauses([section.summary, findings && `${t("意见")}：${findings}`]),
  });
}

// ── 数据准备页（DatasetProfile → data-report 面板） ─────────────────────────

function renderDataPanel(root: HTMLElement, profile: DatasetProfile): void {
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="data-report"]');
  if (!panel || !shouldRender(panel, "data", profile.updated_at)) return;

  const conclusion = panel.querySelector<HTMLElement>(".focused-conclusion-strip");
  if (conclusion) {
    // R1：结论条只放画像的第一句，完整画像悬停可见（长段落会把横条顶成文字墙）
    const [lead, trimmed] = leadSentence(profile.profile_summary);
    conclusion.replaceChildren(icon("check-circle"), el("strong", "", `${t("数据画像")}：`), richInline(lead));
    conclusion.title = trimmed ? profile.profile_summary : "";
  }

  const fieldsTotal = profile.datasets.reduce((total, item) => total + item.fields.length, 0);
  const metrics = panel.querySelector<HTMLElement>(".focused-metrics");
  if (metrics) {
    // 空态骨架里指标区是藏着的（没有真实数据不摆假数字），有画像才放出
    metrics.hidden = false;
    metrics.replaceChildren(
      ...([
        [t("数据集"), String(profile.datasets.length)],
        [t("字段数"), String(fieldsTotal)],
        [t("准备步骤"), String(profile.preparation_steps.length)],
      ] as const).map(([label, value]) => {
        const article = el("article");
        article.append(el("span", "", label), el("strong", "", value));
        return article;
      }),
    );
  }

  // 「数据问题与处理建议」表 → 真实数据清单（名称/来源/字段/质量风险）。
  // R2/R3：字段列渲染成字段名徽标（含义悬停 + 字段说明页），风险列逐条截断可展开，
  // 长文本不再把表格行撑爆。
  const issueSection = panel.querySelector<HTMLElement>(".focused-section.compact:not(.raw-preview-section)");
  const issueTable = issueSection?.querySelector<HTMLElement>("table");
  if (issueSection && issueTable) {
    issueTable.classList.remove("issue-table");
    issueTable.classList.add("stage-dataset-table");
    issueSection.querySelector("h2")?.replaceChildren(t("数据清单与质量风险"));
    const thead = el("thead");
    const headRow = el("tr");
    [t("数据集"), t("来源"), t("字段"), t("质量风险")].forEach(label => headRow.append(el("th", "", label)));
    thead.append(headRow);
    const tbody = el("tbody");
    for (const dataset of profile.datasets) {
      const row = el("tr");
      const risks = el("td", "stage-risk-cell");
      if (dataset.quality_risks.length === 0) risks.textContent = "—";
      dataset.quality_risks.forEach(risk => {
        risks.append(clampExpandable(el("div", "stage-risk-item", risk), 2));
      });
      const fieldsCell = el("td", "stage-fields-cell");
      fieldsCell.append(fieldChips(dataset.fields));
      row.append(
        el("td", "", dataset.name),
        el("td", "", dataset.source),
        fieldsCell,
        risks,
      );
      tbody.append(row);
    }
    issueTable.replaceChildren(thead, tbody);
    issueSection.hidden = profile.datasets.length === 0;
  }

  // 「原始数据预览」演示表 → 准备步骤与清洗策略（真实数据文件下发前的诚实内容）
  const preview = panel.querySelector<HTMLElement>(".raw-preview-section");
  if (preview) {
    preview.replaceChildren();
    preview.append(el("h2", "", t("准备步骤与清洗策略")));
    const steps = el("ol", "stage-step-list");
    profile.preparation_steps.forEach(step => {
      const item = el("li");
      item.append(richInline(step));
      steps.append(item);
    });
    preview.append(steps);
    const strategies = el("ul", "stage-strategy-list");
    const strategyItem = (label: string, value: string): HTMLElement => {
      const item = el("li");
      const body = el("span", "stage-strategy-body");
      body.append(richInline(value));
      // R3：策略是最容易长成一面墙的槽位，默认三行截断、点击展开
      clampExpandable(body, 3);
      item.append(el("strong", "", `${label}：`), body);
      return item;
    };
    if (profile.missing_value_strategy) {
      strategies.append(strategyItem(t("缺失值策略"), profile.missing_value_strategy));
    }
    if (profile.outlier_strategy) {
      strategies.append(strategyItem(t("异常值策略"), profile.outlier_strategy));
    }
    if (profile.derived_features.length) {
      strategies.append(strategyItem(t("衍生变量"), profile.derived_features.join("、")));
    }
    if (strategies.childElementCount) preview.append(strategies);

    // 清洗执行与独立审稿（§8.4 第三个沙盒消费方）：影响面数字来自清洗脚本的标记行
    // （G2 数据确认闸门的判定依据），审稿条目与结果页同一套；没跑 / 没跑成把原因
    // 摆出来，不让「未执行」看起来像「已清洗」；该字段出现之前的运行没有该键，不出现。
    const cleaning = describeCleaning(profile.cleaning);
    if (cleaning.kind !== "absent") {
      preview.append(el("h2", "stage-note-heading", t("清洗执行与独立审稿")));
      const list = el("ul", "stage-note-list");
      if (cleaning.kind === "skipped") {
        list.append(noteItem("warn", "warning-circle", t("清洗未执行"), { detail: cleaning.reason }));
      } else {
        const facts = [
          `${cleaning.attempts} ${t("波")}`,
          `${t("保留")} ${cleaning.rowsAfter} / ${cleaning.rowsBefore} ${t("行")}`,
          `${t("删行")} ${cleaning.deletedRatio}`,
        ];
        if (cleaning.imputed.length) {
          const targets = cleaning.imputedTargets.length
            ? `（${t("含目标列")} ${cleaning.imputedTargets.join("、")}）`
            : "";
          facts.push(`${t("插补列")} ${cleaning.imputed.join("、")}${targets}`);
        }
        list.append(noteItem(cleaning.tone, cleaning.passed ? "check-circle" : "x-circle", t("清洗结果"), {
          status: t(cleaning.passed ? "通过验收" : "未通过验收"),
          facts,
          detail: cleaning.summary,
        }));
        const review = reviewNoteItem("清洗脚本独立审稿", "清洗脚本独立审稿未执行", cleaning.review);
        if (review) list.append(review);
      }
      preview.append(list);
    }
    preview.hidden = false;
  }

  // 字段说明 / 原始数据 / 清洗数据三个可填充分页用真实内容填充（先藏起、填好放出）
  renderFieldGuidePanel(root, profile);
  renderRawDataPanel(root, profile);
  renderCleanDataPanel(root, profile);
  settleClamps(panel);
  typesetMath(panel);
}

// ── 表格产物预览（数据页「原始数据」分页 + 「清洗数据」分页的清洗后预览，H4 切片 s27） ──
//
// 每个文件独立翻页，面板重渲染时取消旧请求。

const PREVIEW_ROWS = 20;
const previewControllers = new WeakMap<HTMLElement, AbortController>();

function previewTableElement(table: ReturnType<typeof previewTable>): HTMLElement {
  const wrap = el("div", "focused-table-wrap");
  const element = el("table", "focused-table focused-template-table table-preview");
  if (table.columns.length) {
    const thead = el("thead");
    const headRow = el("tr");
    table.columns.forEach(column => headRow.append(el("th", "", column || "—")));
    thead.append(headRow);
    element.append(thead);
  }
  const tbody = el("tbody");
  for (const row of table.rows) {
    const tr = el("tr");
    row.forEach(cell => tr.append(el("td", "", cell)));
    tbody.append(tr);
  }
  element.append(tbody);
  wrap.append(element);
  return wrap;
}

function previewCountText(table: ReturnType<typeof previewTable>, offset: number): string {
  const range = table.shown ? `${offset + 1}–${offset + table.shown}` : "0";
  const shown = `${range} ${t("行")}`;
  if (table.rowCount === null) return `${shown} · ${t("总行数未计")}`;
  return `${shown} · ${t("共")} ${table.rowCount} ${t("行")}`;
}

function loadPreviewInto(host: HTMLElement, artifactId: string, signal: AbortSignal): void {
  const toolbar = el("div", "table-preview-toolbar");
  const sheetLabel = el("label", "table-preview-sheet", t("工作表"));
  const select = el("select");
  sheetLabel.append(select);
  const meta = el("span", "table-preview-meta");
  meta.setAttribute("aria-live", "polite");
  const pager = el("div", "table-preview-pager");
  const previous = el("button", "", t("上一页"));
  const next = el("button", "", t("下一页"));
  const retry = el("button", "table-preview-retry", t("重试"));
  for (const button of [previous, next, retry]) button.type = "button";
  pager.append(previous, next);
  toolbar.append(sheetLabel, meta, pager);
  const status = el("p", "table-preview-status");
  status.setAttribute("role", "status");
  const body = el("div", "table-preview-body");
  toolbar.hidden = retry.hidden = true;
  host.replaceChildren(toolbar, status, retry, body);

  let offset = 0;
  let sheet: string | undefined;
  let more = false;
  let busy = false;
  async function load(start: number, selected?: string): Promise<void> {
    if (signal.aborted || busy) return;
    busy = true;
    host.setAttribute("aria-busy", "true");
    select.disabled = previous.disabled = next.disabled = true;
    retry.hidden = true;
    status.classList.remove("is-error");
    status.hidden = false;
    status.textContent = t("正在读取表格…");
    try {
      const payload = await modelingWorkspaceApi.getArtifactPreview(artifactId, PREVIEW_ROWS, signal, start, selected);
      if (signal.aborted) return;
      const table = previewTable(payload);
      offset = payload.offset ?? 0;
      sheet = payload.sheet ?? undefined;
      more = payload.offset !== undefined && table.truncated;
      if (sheet !== undefined) {
        if (!select.options.length) select.replaceChildren(...payload.sheets.map(name => new Option(name, name)));
        select.value = sheet;
      }
      sheetLabel.hidden = sheet === undefined;
      pager.hidden = offset === 0 && !more;
      const facts = [previewCountText(table, offset)];
      if (table.delimiter) facts.push(`${t("分隔符")}：${t(delimiterLabel(table.delimiter))}`);
      if (table.encoding) facts.push(table.encoding);
      meta.textContent = facts.join(" · ");
      toolbar.hidden = false;
      body.replaceChildren();
      if (table.columns.length || table.rows.length) body.append(previewTableElement(table));
      status.textContent = table.shown ? "" : t("没有可预览的行");
      status.hidden = table.shown > 0;
    } catch (error) {
      if (signal.aborted) return;
      if (sheet !== undefined) select.value = sheet;
      status.textContent = `${t("预览不可用")}：${error instanceof Error ? error.message : String(error)}`;
      status.classList.add("is-error");
      retry.hidden = false;
      retry.onclick = () => void load(start, selected);
    } finally {
      busy = false;
      host.setAttribute("aria-busy", "false");
      select.disabled = false;
      previous.disabled = offset === 0;
      next.disabled = !more;
    }
  }
  select.onchange = () => void load(0, select.value);
  previous.onclick = () => void load(Math.max(0, offset - PREVIEW_ROWS), sheet);
  next.onclick = () => void load(offset + PREVIEW_ROWS, sheet);
  void load(0);
}

function renderRawDataPanel(root: HTMLElement, profile: DatasetProfile): void {
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="raw-data"]');
  if (!panel) return;
  const view = describeRawData(profile);
  if (view.kind === "absent") return;
  if (!shouldRender(panel, "raw-data", profile.updated_at)) return;
  previewControllers.get(panel)?.abort();
  const controller = new AbortController();
  previewControllers.set(panel, controller);
  panel.dataset.stageContentSource = "api";

  const template = el("section", "focused-template raw-data-template");
  const header = el("header", "focused-template-heading");
  const heading = el("div");
  heading.append(el("h1", "", t("原始数据")));
  header.append(heading);

  if (view.kind === "empty") {
    heading.append(el("p", "", t("本次运行没有下发数据文件")));
    header.append(el("span", "focused-template-status neutral", t("无数据文件")));
    const notice = el("div", "focused-conclusion-strip focused-template-notice raw-data-empty");
    notice.append(icon("info"), el("span", "", t("任务创建时未附带数据文件；数据阶段只做题面与附件摘要的画像，不执行清洗。")));
    template.append(header, notice);
    panel.replaceChildren(template);
    revealWorkspaceTab(root, "raw-data");
    return;
  }

  heading.append(el("p", "", t("任务创建时附带的数据文件，沙盒工作区 data/ 下的原始输入")));
  header.append(el("span", "focused-template-status neutral", `${view.total} ${t("个数据文件")} · ${view.staged} ${t("个已下发")}`));
  template.append(header);

  for (const row of view.rows) {
    const section = el("section", "focused-template-section raw-data-file");
    const title = el("div", "focused-template-section-title");
    const name = el("h2");
    name.append(el("strong", "", row.name));
    const facts = el("span", "raw-data-facts");
    facts.append(el("span", "", row.size), el("code", "raw-data-hash", row.hash));
    if (row.downloadUrl) {
      const link = el("a", "raw-data-download", t("下载"));
      link.href = row.downloadUrl;
      link.dataset.artifactDownload = row.downloadUrl;
      facts.append(link);
    }
    facts.append(el("span", `raw-data-staged is-${row.staged ? "yes" : "no"}`, t(row.staged ? "已下发到工作区" : "未下发到工作区")));
    title.append(name, facts);
    section.append(title);
    const host = el("div", "table-preview-host");
    section.append(host);
    if (row.previewable) {
      loadPreviewInto(host, row.artifactId, controller.signal);
    } else {
      host.append(el("p", "table-preview-status", t(row.downloadUrl ? "该格式不支持表格预览" : "产物不可下载，无法预览")));
    }
    template.append(section);
  }
  panel.replaceChildren(template);
  revealWorkspaceTab(root, "raw-data");
}

// ── 「清洗数据」分页（DatasetProfile.cleaning + outputs / decision → clean-data 面板，H4 切片 s23） ──
//
// 演示分页的骨架（focused-template：页头 + 状态 / 三个指标 / 小节 + 表）照用，内容全换成契约事实：
// 保留 / 删行 / 插补三个数字来自清洗脚本的标记行（G2 判定依据）、清洗产物逐行带大小 / 短哈希 / 下载
// 链接（/api/v1/artifacts/{id}/download，同产物下载一条校验路径）、清洗自述 / 独立审稿 / G2 决策各一条。
// 没有清洗（未下发数据 / 跳过）→ 诚实空态：只说没跑与原因，不摆假数字；该字段出现之前的运行 → 分页不出现。

function cleanDataMetric(label: string, value: string, note: string): HTMLElement {
  const article = el("article");
  article.append(el("span", "", label), el("strong", "", value), el("small", "", note));
  return article;
}

function renderCleanDataPanel(root: HTMLElement, profile: DatasetProfile): void {
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="clean-data"]');
  if (!panel) return;
  const view = describeCleanData(profile);
  if (view.kind === "absent") return;
  panel.dataset.stageContentSource = "api";

  const template = el("section", "focused-template clean-data-template");
  const header = el("header", "focused-template-heading");
  const heading = el("div");
  heading.append(el("h1", "", t("清洗数据")));
  header.append(heading);

  if (view.kind === "skipped") {
    heading.append(el("p", "", t("本次运行没有执行数据清洗")));
    header.append(el("span", "focused-template-status neutral", t("未执行")));
    const notice = el("div", "focused-conclusion-strip focused-template-notice clean-data-empty");
    notice.append(icon("info"), el("span", "", `${t("未执行原因")}：${view.reason}。${t("后续阶段直接使用 data/ 下的原始文件。")}`));
    template.append(header, notice);
    panel.replaceChildren(template);
    revealWorkspaceTab(root, "clean-data");
    return;
  }

  heading.append(el("p", "", t("清洗脚本的执行结果、清洗后数据与独立审稿")));
  const status = el("span", `focused-template-status${view.passed ? "" : " is-failed"}`);
  status.append(icon(view.passed ? "check-circle" : "x-circle"), document.createTextNode(` ${t(view.statusLabel)} · ${view.attempts} ${t("波")}`));
  header.append(status);

  const metrics = el("section", "focused-metrics three focused-template-metrics");
  metrics.append(
    cleanDataMetric(t("保留记录"), view.rowsAfterText, `${t("清洗前")} ${view.rowsBeforeText} · ${view.retainedRatio}`),
    cleanDataMetric(t("删行比例"), view.deletedRatio, view.deletionOverThreshold ? t("超过 G2 阈值 5%") : t("在 G2 阈值 5% 以内")),
    cleanDataMetric(
      t("插补列"),
      String(view.imputed.length),
      view.imputed.length
        ? `${view.imputed.join("、")}${view.imputedTargets.length ? `（${t("含目标列")} ${view.imputedTargets.join("、")}）` : ""}`
        : t("未插补"),
    ),
  );

  const outputsSection = el("section", "focused-template-section");
  const outputsTitle = el("div", "focused-template-section-title");
  outputsTitle.append(
    el("h2", "", t("清洗产物")),
    el("span", "", `${view.dataOutputs.length} ${t("个数据表")}${view.script ? ` · ${t("含清洗脚本")}` : ""}`),
  );
  outputsSection.append(outputsTitle);
  if (view.outputs.length) {
    const wrap = el("div", "focused-table-wrap");
    const table = el("table", "focused-table focused-template-table clean-data-outputs");
    const thead = el("thead");
    const headRow = el("tr");
    [t("文件"), t("角色"), t("大小"), t("SHA-256"), t("下载")].forEach(label => headRow.append(el("th", "", label)));
    thead.append(headRow);
    const tbody = el("tbody");
    for (const row of view.outputs) {
      const tr = el("tr", row.downloadUrl ? "" : "is-pending");
      const nameCell = el("td");
      nameCell.append(el("strong", "", row.name));
      const downloadCell = el("td");
      if (row.downloadUrl) {
        const link = el("a", "clean-data-download", t("下载"));
        link.href = row.downloadUrl;
        link.dataset.artifactDownload = row.downloadUrl;
        downloadCell.append(link);
      } else {
        downloadCell.append(el("span", "clean-data-unavailable", t("不可下载")));
      }
      tr.append(
        nameCell,
        el("td", "", t(row.roleLabel)),
        el("td", "", row.size),
        el("td", "clean-data-hash", row.hash),
        downloadCell,
      );
      tbody.append(tr);
    }
    table.append(thead, tbody);
    wrap.append(table);
    outputsSection.append(wrap);
  } else {
    outputsSection.append(el("p", "clean-data-empty-outputs", t("没有登记到清洗产物（cleaned/ 目录为空或产物未采集）。")));
  }

  // 老版本沙盒登记的 JSON / XLSX 可能没有清洗后数据的角色，按原角色显示。
  previewControllers.get(panel)?.abort();
  const previewController = new AbortController();
  previewControllers.set(panel, previewController);
  const previewSections: HTMLElement[] = [];
  for (const row of view.outputs) {
    if (!row.downloadUrl) continue;
    const cleaned = row.role === "cleaned_data";
    if (!cleaned && !(row.role === "other" && /\.(json|xlsx)$/i.test(row.name))) continue;
    const section = el("section", "focused-template-section clean-data-preview");
    const title = el("div", "focused-template-section-title");
    const heading2 = el("h2");
    heading2.append(document.createTextNode(`${t(cleaned ? "清洗后预览" : "文件预览")} · `), el("strong", "", row.name));
    title.append(heading2);
    if (cleaned) title.append(el("span", "", `cleaned/${row.name}`));
    section.append(title);
    const host = el("div", "table-preview-host");
    section.append(host);
    if (isPreviewableName(row.name, null)) {
      loadPreviewInto(host, row.artifactId, previewController.signal);
    } else {
      host.append(el("p", "table-preview-status", t("该格式不支持表格预览")));
    }
    previewSections.push(section);
  }

  // 探索性图件（s32）：清洗沙盒顺手画的图（清洗前后分布 / 缺失情况），编号与论文图件清单一致；
  // 字段缺席或为空都不摆——图是可选附带物，没有图不是问题，不编一句「没有图」占位
  const figureSections: HTMLElement[] = [];
  if (view.figures && view.figures.total > 0) {
    const section = el("section", "focused-template-section clean-data-figures");
    const title = el("div", "focused-template-section-title");
    title.append(
      el("h2", "", t("探索性图件")),
      el("span", "", `${view.figures.total} ${t("张")}（${view.figures.withImage} ${t("张可预览")}）· ${t("编号与论文图件清单一致")}`),
    );
    section.append(title, figureStrip(view.figures.cards));
    figureSections.push(section);
  }

  const notesSection = el("section", "focused-template-section");
  const notesTitle = el("div", "focused-template-section-title");
  notesTitle.append(el("h2", "", t("结论与决策")));
  notesSection.append(notesTitle);
  const notes = el("ul", "stage-note-list clean-data-notes");
  if (view.summary) notes.append(noteItem("info", "chat-text", t("清洗工程师自述"), { detail: view.summary }));
  const review = reviewNoteItem("清洗脚本独立审稿", "清洗脚本独立审稿未执行", view.review);
  if (review) notes.append(review);
  if (view.decision) {
    const when = localizedMoment(view.decision.resolvedAt);
    const downstream = view.decision.usesCleaned === false
      ? t("后续阶段使用 data/ 原始文件")
      : view.decision.usesCleaned ? t("后续阶段使用 cleaned/ 清洗后数据") : "";
    notes.append(noteItem(view.decision.usesCleaned === null ? "warn" : "pass", "gavel", t("G2 数据确认"), {
      status: t(view.decision.label),
      facts: [`${view.decision.actor} · ${when}`],
      detail: joinClauses([view.decision.comment ?? "", downstream]),
    }));
  } else {
    notes.append(noteItem("info", "info", t("G2 数据确认"), {
      detail: view.deletionOverThreshold || view.imputedTargets.length
        ? t("影响面超过阈值，等待人工确认数据处理方式")
        : t("影响面在阈值内，未触发人工确认；后续阶段使用清洗后数据"),
    }));
  }
  notesSection.append(notes);

  template.append(header, metrics, outputsSection, ...previewSections, ...figureSections, notesSection);
  panel.replaceChildren(template);
  settleClamps(panel);
  revealWorkspaceTab(root, "clean-data");
}

/** 「字段说明」分页：数据清单里的真实字段逐条列成表（名称/说明/所属数据集）。 */
function renderFieldGuidePanel(root: HTMLElement, profile: DatasetProfile): void {
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="field-guide"]');
  if (!panel) return;
  const fieldsTotal = profile.datasets.reduce((total, item) => total + item.fields.length, 0);
  if (fieldsTotal === 0) return;
  panel.dataset.stageContentSource = "api";

  const header = el("header", "focused-template-heading");
  const heading = el("div");
  heading.append(el("h1", "", t("字段说明")), el("p", "", t("来自数据准备阶段的真实字段清单")));
  header.append(heading, el("span", "focused-template-status neutral", `${fieldsTotal} ${t("个字段")}`));

  const section = el("section", "focused-template-section");
  const wrap = el("div", "focused-table-wrap");
  const table = el("table", "focused-table focused-template-table stage-field-table");
  const thead = el("thead");
  const headRow = el("tr");
  [t("字段"), t("说明"), t("所属数据集"), t("来源")].forEach(label => headRow.append(el("th", "", label)));
  thead.append(headRow);
  const tbody = el("tbody");
  for (const dataset of profile.datasets) {
    for (const field of dataset.fields) {
      const { name, note } = splitField(field);
      const row = el("tr");
      const nameCell = el("td");
      nameCell.append(el("strong", "", name));
      row.append(
        nameCell,
        el("td", "", note || "—"),
        el("td", "", dataset.name),
        el("td", "", dataset.source),
      );
      tbody.append(row);
    }
  }
  table.append(thead, tbody);
  wrap.append(table);
  section.append(wrap);

  const template = el("section", "focused-template");
  template.append(header, section);
  panel.replaceChildren(template);
  revealWorkspaceTab(root, "field-guide");
}

// ── 建模方案页（PlanProposal → model-plan 面板） ────────────────────────────

/** 结论条 / 实现计划里的时间戳：随界面语言走，与运行元信息行同一种格式。 */
function localizedMoment(iso: string): string {
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  return moment.toLocaleString(currentLocale() === "en-US" ? "en-US" : "zh-CN");
}

function planDetail(
  plan: PlanProposal["plans"][number],
  rationale: string | null,
  recommended: boolean,
  decision: PlanDecisionView | null = null,
): HTMLElement {
  const detail = el("section", "focused-plan-detail selected-plan-overview");
  const listBlock = (label: string, items: string[], clampLines?: number): HTMLElement => {
    const block = el("div");
    const list = el("ul");
    items.forEach(text => {
      const item = el("li");
      // R3：真实产出的步骤/风险可能是成段长文，默认截断、点击展开。
      // 截断体包在内层（li 直接上 -webkit-box 会丢列表圆点）。
      const body = el("span", "stage-clamp-body");
      body.append(richInline(text));
      if (clampLines) clampExpandable(body, clampLines);
      item.append(body);
      list.append(item);
    });
    block.append(el("h2", "", label), list);
    return block;
  };

  const approach = el("div");
  const role = planRoleLabel(plan);
  const title = role ? `${t("建模思路")} · ${t(role)}` : t("建模思路");
  approach.append(el("h2", "", title), richBlock(plan.approach));
  const condition = fallbackCondition(plan);
  if (condition) approach.append(el("p", "", `${t("启用条件")}：${condition}`));
  detail.append(approach);

  // 实现语言随 G1 一并确认（设计 §7.4）：有就亮出来；旧运行没有该键则不猜
  const language = languageLabel(plan.language);
  if (language) {
    const block = el("div");
    block.append(el("h2", "", t("实现语言")), el("p", "", language));
    detail.append(block);
  }

  if (plan.steps.length) detail.append(listBlock(t("实验步骤"), plan.steps, 3));
  if (plan.risks.length) detail.append(listBlock(t("主要风险"), plan.risks, 3));
  if (recommended && rationale) {
    const why = el("div");
    why.append(el("h2", "", t("推荐理由")), richBlock(rationale));
    detail.append(why);
  }
  // 用户确认时写的备注是决策的一部分，原文示人（不做 markdown 渲染，不改写）
  if (decision && decision.chosenPlanId === plan.id && decision.comment) {
    const note = el("div");
    note.append(el("h2", "", t("确认备注")), el("p", "", decision.comment));
    detail.append(note);
  }
  return detail;
}

/** 结论条一句话：有台账写「已确认采用」+ 确认时间；没有沿用「建议采用」口径。 */
function planConclusion(
  proposal: PlanProposal,
  plan: PlanProposal["plans"][number],
  decision: PlanDecisionView | null,
): string {
  if (!decision) {
    return `${t("建议采用方案")} ${plan.id}（${plan.name}），${t("推荐理由与风险见下方方案详情")}`;
  }
  const origin = decision.asRecommended
    ? `（${t("即推荐方案")}）`
    : `（${t("改选自推荐方案")} ${proposal.recommended_plan_id}）`;
  return `${t("已确认采用方案")} ${plan.id}（${plan.name}）${origin}，${t("确认于")} ${localizedMoment(decision.resolvedAt)}`;
}

function renderModelPanel(root: HTMLElement, proposal: PlanProposal): void {
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="model-plan"]');
  // 台账落地不改 updated_at（那是方案产出时间），签名要连 resolved_at 一起看
  if (!panel || !shouldRender(panel, "model", planProposalStamp(proposal))) return;

  const decision = describePlanDecision(proposal);
  const recommendedPlan = pickRecommendedPlan(proposal);
  // 页面聚焦的方案：用户确认了哪一案就是哪一案；还没确认时是推荐案
  const focusedPlan = (decision ? proposal.plans.find(plan => plan.id === decision.chosenPlanId) : undefined)
    ?? recommendedPlan;

  // 结论条只放一句可扫读的结论；完整推荐理由在下方详情的「推荐理由」栏，
  // 长理由塞进横条会把整块顶成一面文字墙。
  const strip = panel.querySelector<HTMLElement>(".focused-conclusion-strip");
  if (strip && focusedPlan) {
    strip.replaceChildren(icon("check-circle"), el("span", "", planConclusion(proposal, focusedPlan, decision)));
  }

  const list = panel.querySelector<HTMLElement>(".focused-plan-list");
  const detailHost = panel.querySelector<HTMLElement>(".focused-plan-detail");
  if (!list || !detailHost || !focusedPlan) return;

  const renderDetail = (plan: PlanProposal["plans"][number]): void => {
    detailHost.replaceChildren(
      ...planDetail(plan, proposal.rationale, plan.id === proposal.recommended_plan_id, decision).children,
    );
    settleClamps(detailHost);
    typesetMath(detailHost);
  };

  // 行结构与演示行同构（radio + 标题 + 三个摘要 + 展开箭头）：
  // CSS 按子项顺序摆位（第一行标题 / 核心方法 / 步骤数，第二行整行主要风险），
  // 少一个子项会让「主要风险」跑到第一行、第二行空掉。
  list.replaceChildren(
    ...proposal.plans.map(plan => {
      const row = el("button", "focused-plan-row");
      row.type = "button";
      row.dataset.stagePlanId = plan.id;
      if (plan.id === proposal.recommended_plan_id) row.dataset.stagePlanRecommended = "true";
      const selected = plan.id === focusedPlan.id;
      if (selected) row.classList.add("selected");
      const title = el("strong", "", `${t("方案")} ${plan.id} `);
      // 标题沿用单个徽标。确认后优先显示决策，详情始终保留建模角色。
      const adopted = decision !== null && plan.id === decision.chosenPlanId;
      const legacy = plan.id === proposal.recommended_plan_id ? "推荐主方案" : "备选方案";
      const label = adopted ? "已采用" : planRoleLabel(plan) ?? legacy;
      const small = el("small", adopted ? "stage-plan-adopted" : "", `（${t(label)}）`);
      if (adopted) small.dataset.stagePlanAdopted = decision.optionId;
      title.append(small);
      // R1：行内摘要只放第一句，全文在下方方案详情；风险独占第二行，单行省略兜底在 CSS
      const [riskLead] = leadSentence(plan.risks[0] ?? "—", 90);
      const riskCell = el("span", "", `${t("主要风险")}：${riskLead}`);
      if (plan.risks[0]) riskCell.title = plan.risks.join("\n");
      const methodCell = el("span", "", `${t("核心方法")}：${plan.name}`);
      methodCell.title = plan.name;
      row.append(
        el("span", "plan-radio"),
        title,
        methodCell,
        el("span", "", `${t("实验步骤")}：${plan.steps.length}`),
        riskCell,
        icon(selected ? "caret-up" : "caret-down"),
      );
      row.addEventListener("click", () => {
        list.querySelectorAll(".focused-plan-row").forEach(item => {
          const on = item === row;
          item.classList.toggle("selected", on);
          const chevron = item.querySelector<HTMLElement>(":scope > i");
          if (chevron) chevron.className = `ph ph-caret-${on ? "up" : "down"}`;
        });
        renderDetail(plan);
      });
      return row;
    }),
  );
  renderDetail(focusedPlan);

  // 三个子分页都由方案契约填充：假设表 / 符号表来自归约后的规范化（缺席时
  // 分页保持藏起），实现计划用聚焦方案（已确认的那一案，或推荐案）的真实步骤
  renderAssumptionsPanel(root, proposal);
  renderSymbolsPanel(root, proposal);
  renderImplementationPanel(root, proposal, focusedPlan, decision);
}

/** 可填充分页的真实内容这次没有到（规范化失败 / 旧运行）：清空并收回入口。 */
function withdrawWorkspaceTab(root: HTMLElement, workspaceSelector: string, key: string, primary: string): void {
  const workspace = root.querySelector<HTMLElement>(workspaceSelector);
  const panel = workspace?.querySelector<HTMLElement>(`[data-workspace-panel="${key}"]`);
  if (!workspace || !panel) return;
  delete panel.dataset.stageContentSource;
  panel.replaceChildren();
  hideWorkspaceTab(workspace, key, primary);
}

/** 「方案 A」/「全局」/「共享」这类归属列的文案（sharedLabel 已翻译）。 */
function scopeLabel(planId: string | null, sharedLabel: string): string {
  return planId === null ? sharedLabel : `${t("方案")} ${planId}`;
}

/** 表头 + 表体的骨架（沿用演示表格的类名，样式无需新增）。 */
function focusedTable(className: string, headers: string[]): { table: HTMLTableElement; tbody: HTMLTableSectionElement } {
  const table = el("table", `focused-table focused-template-table ${className}`);
  const thead = el("thead");
  const headRow = el("tr");
  headers.forEach(label => headRow.append(el("th", "", label)));
  thead.append(headRow);
  const tbody = el("tbody");
  table.append(thead, tbody);
  return { table, tbody };
}

/**
 * 「模型假设」分页：全局假设 + 方案特定假设六列表（编号 / 假设 / 适用范围 /
 * 依据 / 影响 / 状态），底部「验证重点」点名待检验与重点验证的条目——这是
 * 用户在 G1 决策卡前核对方案前提的地方，也是论文「模型假设」一节的底稿。
 */
function renderAssumptionsPanel(root: HTMLElement, proposal: PlanProposal): void {
  const section = describeAssumptions(proposal);
  if (section.kind === "absent") {
    withdrawWorkspaceTab(root, ".model-plan-workspace", "assumptions", "model-plan");
    return;
  }
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="assumptions"]');
  if (!panel) return;
  panel.dataset.stageContentSource = "api";

  const header = el("header", "focused-template-heading");
  const heading = el("div");
  heading.append(
    el("h1", "", t("模型假设")),
    el("p", "", `${section.globalCount} ${t("项全局假设")} · ${section.planCount} ${t("项方案特定假设")}`),
  );
  header.append(heading, el("span", "focused-template-status neutral", `${section.rows.length} ${t("项")}`));

  const notice = el("div", "focused-conclusion-strip focused-template-notice");
  if (section.focus.length === 0) {
    notice.append(icon("check-circle"), el("span", "", t("全部假设均由题面或数据直接支持。")));
  } else {
    notice.append(
      icon("warning-circle"),
      el("span", "", `${section.focus.length} ${t("项假设待检验或需重点验证，实验阶段将据此安排敏感性与稳健性检验。")}`),
    );
  }

  const { table, tbody } = focusedTable("assumption-table", [
    "#", t("假设"), t("适用范围"), t("依据"), t("影响"), t("状态"),
  ]);
  section.rows.forEach(row => {
    const tr = el("tr");
    const text = el("td");
    text.append(richInline(row.text));
    const status = el("td", "", t(STATUS_LABELS[row.status]));
    status.dataset.stageAssumptionStatus = row.status;
    tr.append(
      el("td", "", row.id),
      text,
      el("td", "", scopeLabel(row.planId, t("全局"))),
      el("td", "", row.basis || "—"),
      el("td", "", t(IMPACT_LABELS[row.impact])),
      status,
    );
    tbody.append(tr);
  });
  const wrap = el("div", "focused-table-wrap");
  wrap.append(table);
  const tableSection = el("section", "focused-template-section");
  tableSection.append(wrap);

  const template = el("section", "focused-template");
  template.append(header, notice, tableSection);
  if (section.focus.length) {
    const callout = el("footer", "focused-template-callout");
    callout.append(
      el("strong", "", t("验证重点")),
      el("span", "", `${t("建议围绕以下假设做敏感性与稳健性检验：")}${section.focus.join("、")}`),
    );
    template.append(callout);
  }
  panel.replaceChildren(template);
  revealWorkspaceTab(root, "assumptions");
  typesetMath(panel);
}

/**
 * 「符号表」分页：共享符号 + 方案专有符号六列表（符号 / 类型 / 定义 / 单位 /
 * 范围 / 适用方案）。符号是不带 $ 的 LaTeX，这里统一包成行内公式交给排版器。
 */
function renderSymbolsPanel(root: HTMLElement, proposal: PlanProposal): void {
  const section = describeSymbols(proposal);
  if (section.kind === "absent") {
    withdrawWorkspaceTab(root, ".model-plan-workspace", "symbols", "model-plan");
    return;
  }
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="symbols"]');
  if (!panel) return;
  panel.dataset.stageContentSource = "api";

  const header = el("header", "focused-template-heading");
  const heading = el("div");
  heading.append(
    el("h1", "", t("符号表")),
    el("p", "", `${section.sharedCount} ${t("个共享符号")} · ${section.planCount} ${t("个方案专有符号")}`),
  );
  header.append(heading, el("span", "focused-template-status neutral", `${section.rows.length} ${t("个符号")}`));

  const { table, tbody } = focusedTable("symbol-table", [
    t("符号"), t("类型"), t("定义"), t("单位"), t("范围"), t("适用方案"),
  ]);
  section.rows.forEach(row => {
    const tr = el("tr");
    const symbol = el("td");
    const strong = el("strong");
    strong.append(richInline(`$${row.symbol}$`));
    symbol.append(strong);
    const definition = el("td");
    definition.append(richInline(row.definition));
    tr.append(
      symbol,
      el("td", "", t(KIND_LABELS[row.kind])),
      definition,
      el("td", "", row.unit ?? "—"),
      el("td", "", row.range ?? "—"),
      el("td", "", scopeLabel(row.planId, t("共享"))),
    );
    tbody.append(tr);
  });
  const wrap = el("div", "focused-table-wrap");
  wrap.append(table);
  const footer = el("footer", "focused-template-footer");
  footer.append(
    el("span", "", `${section.rows.length} ${t("个符号")}`),
    el("span", "", t("同一含义在各方案中使用同一符号")),
  );
  const tableSection = el("section", "focused-template-section");
  tableSection.append(wrap, footer);

  const template = el("section", "focused-template");
  template.append(header, tableSection);
  panel.replaceChildren(template);
  revealWorkspaceTab(root, "symbols");
  typesetMath(panel);
}

/** 「实现计划」分页：聚焦方案（已确认的那一案 / 推荐案）的实验步骤 + 主要风险 + 推荐理由（真实产出）。 */
function renderImplementationPanel(
  root: HTMLElement,
  proposal: PlanProposal,
  plan: PlanProposal["plans"][number],
  decision: PlanDecisionView | null = null,
): void {
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="implementation"]');
  if (!panel || plan.steps.length === 0) return;
  panel.dataset.stageContentSource = "api";

  const header = el("header", "focused-template-heading");
  const heading = el("div");
  const confirmed = decision !== null && decision.chosenPlanId === plan.id;
  const subtitle = [`${t(confirmed ? "来自已确认的方案" : "来自方案")} ${plan.id}（${plan.name}）`];
  const language = languageLabel(plan.language);
  const role = planRoleLabel(plan);
  if (role) subtitle.push(t(role));
  if (language) subtitle.push(`${t("实现语言")} ${language}`);
  heading.append(el("h1", "", t("实现计划")), el("p", "", subtitle.join(" · ")));
  header.append(heading, el("span", "focused-template-status neutral", `${plan.steps.length} ${t("步")}`));

  const stepsSection = el("section", "focused-template-section");
  const stepsTitle = el("div", "focused-template-section-title");
  stepsTitle.append(el("h2", "", t("实验步骤")), el("span", "", t("按执行顺序")));
  const steps = el("ol", "stage-step-list");
  plan.steps.forEach(step => {
    const item = el("li");
    item.append(richInline(step));
    steps.append(item);
  });
  stepsSection.append(stepsTitle);
  const condition = fallbackCondition(plan);
  if (condition) stepsSection.append(el("p", "", `${t("启用条件")}：${condition}`));
  stepsSection.append(steps);

  const template = el("section", "focused-template");
  template.append(header, stepsSection);

  if (plan.risks.length) {
    const risksSection = el("section", "focused-template-section");
    const risksTitle = el("div", "focused-template-section-title");
    risksTitle.append(el("h2", "", t("主要风险")));
    const risks = el("ul", "stage-strategy-list");
    plan.risks.forEach(risk => {
      const item = el("li");
      item.append(richInline(risk));
      risks.append(item);
    });
    risksSection.append(risksTitle, risks);
    template.append(risksSection);
  }

  if (proposal.rationale && plan.id === proposal.recommended_plan_id) {
    const callout = el("footer", "focused-template-callout");
    callout.append(el("strong", "", t("推荐理由")), el("span", "", proposal.rationale));
    template.append(callout);
  }
  panel.replaceChildren(template);
  revealWorkspaceTab(root, "implementation");
  typesetMath(panel);
}

// ── 实验与验证页（ExperimentSummary → experiment-report 面板） ──────────────

const VERDICT_COPY: Record<string, { icon: string; label: string; tone: string }> = {
  pass: { icon: "check-circle", label: "结果通过", tone: "pass" },
  concerns: { icon: "warning-circle", label: "结果可用（有保留意见）", tone: "warn" },
  fail: { icon: "x-circle", label: "结果未通过", tone: "fail" },
};

/**
 * 「较上一轮」条目（robustness.round_comparison）：回退重做后的复检与上一轮未过检查的对照。
 * 契约口径只计数与点名、不判好坏，所以用中性的 info 态，不借通过 / 未通过的颜色。
 */
function roundComparisonItem(view: RoundComparisonView): HTMLElement {
  const facts = [t(view.auto ? "图按条件边自动回退后复检" : "回退重做后复检")];
  if (view.iteration !== null) facts.push(`${t("回退轮次")} ${view.iteration}`);
  facts.push(`${t("上一轮未通过")} ${view.failedOfTotal}`);
  const buckets: string[] = [];
  if (view.resolved.length) {
    buckets.push(`${t("转为通过")} ${view.resolved.length}：${view.resolved.join("、")}`);
  }
  if (view.stillFailing.length) {
    const names = view.stillFailing.map(row => {
      const numbers = [
        row.value !== null ? `${t("实测")} ${row.value}` : "",
        row.threshold !== null ? `${t("阈值")} ${row.threshold}` : "",
      ].filter(Boolean);
      return numbers.length ? `${row.name}（${numbers.join("，")}）` : row.name;
    });
    buckets.push(`${t("仍未通过")} ${view.stillFailing.length}：${names.join("、")}`);
  }
  if (view.notRechecked.length) {
    buckets.push(`${t("本轮未复检")} ${view.notRechecked.length}（${t("本轮脚本里没有同 id 的检查")}）：${view.notRechecked.join("、")}`);
  }
  return noteItem("info", "clock-counter-clockwise", t("较上一轮"), { facts, detail: buckets.join("；") });
}

function renderExperimentsPanel(root: HTMLElement, summary: ExperimentSummary): void {
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="experiment-report"]');
  if (!panel || !shouldRender(panel, "experiments", summary.updated_at)) return;

  const validation = summary.validation;
  const conclusion = panel.querySelector<HTMLElement>(".focused-report-conclusion");
  if (conclusion) {
    const verdict = VERDICT_COPY[validation?.verdict ?? ""]
      ?? { icon: "info", label: "实验已完成", tone: "warn" };
    // 结论条按判定结果着色：未通过是红叉、保留意见是黄色警示，不能一律绿色
    conclusion.classList.remove("is-pass", "is-warn", "is-fail");
    conclusion.classList.add(`is-${verdict.tone}`);
    // R1：结论条只放第一句，完整结论悬停可见（详情在下方稳健性小节）
    const summaryText = validation?.validation_summary || summary.approach_summary;
    const [lead, trimmed] = leadSentence(summaryText);
    conclusion.replaceChildren(
      icon(verdict.icon),
      el("strong", "", `${t(verdict.label)}：`),
      richInline(lead),
    );
    conclusion.title = trimmed ? summaryText : "";
  }

  const metricsHost = panel.querySelector<HTMLElement>(".focused-metrics");
  if (metricsHost) {
    const entries = Object.entries(summary.metrics ?? {});
    metricsHost.hidden = entries.length === 0;
    metricsHost.replaceChildren(
      ...entries.slice(0, 6).map(([key, value]) => {
        const article = el("article");
        // 指标名来自实验代码的原始键：下划线换空格便于折行，数值做千分位格式化
        article.append(
          el("span", "", key.replace(/_/g, " ")),
          el("strong", "", formatMetricValue(value)),
        );
        return article;
      }),
    );
  }

  // 演示图表没有真实数据序列：真实链路下隐藏，指标以上方卡片呈现
  const chart = panel.querySelector<HTMLElement>(".focused-experiment-chart");
  if (chart) chart.hidden = true;

  const notes = panel.querySelectorAll<HTMLElement>(".focused-experiment-notes article");
  const robustness = notes[0];
  if (robustness) {
    // 条目按来源分四组、各带组名：沙盒复跑的稳健性检查放最前——数字来自检验脚本的标记行
    // （G3 结果采用闸门的判定依据），一句话结论与论文引用的是同一句，作组导语；没跑成 / 没跑
    // 时把原因摆出来，不让「未执行」看起来像「全过」。独立审稿、评审判读（模型给出）与风险依次在后。
    const groups: Array<HTMLElement | null> = [];
    const rerun = describeRobustness(validation?.robustness);
    if (rerun.kind === "executed") {
      // 回退重做后的复检：导语只说本轮，「上一轮没过的那几项这轮怎样了」紧随其后、先于逐项
      const items: HTMLElement[] = rerun.comparison ? [roundComparisonItem(rerun.comparison)] : [];
      for (const row of rerun.rows) {
        const measured = [
          row.value !== null ? `${t("实测")} ${row.value}` : "",
          row.threshold !== null ? `${t("阈值")} ${row.threshold}` : "",
        ].filter(Boolean).join(" · ");
        const facts = measured ? [measured] : [];
        if (row.round) facts.push(t(row.round === "resolved" ? "较上一轮转为通过" : "较上一轮仍未通过"));
        items.push(noteItem(row.tone, row.tone === "pass" ? "check-circle" : "x-circle", row.name, {
          status: t(row.tone === "pass" ? "通过" : "未通过"),
          facts,
          detail: row.detail,
        }));
      }
      groups.push(noteGroup(t("稳健性复跑"), items, rerun.summary));
    } else if (rerun.kind === "unfinished") {
      groups.push(noteGroup(t("稳健性复跑"), [
        noteItem("warn", "warning-circle", t("稳健性复跑未完成"), { detail: rerun.summary }),
      ]));
    } else if (rerun.kind === "skipped") {
      groups.push(noteGroup(t("稳健性复跑"), [
        noteItem("warn", "warning-circle", t("稳健性复跑未执行"), { detail: rerun.reason }),
      ]));
    }
    // 独立审稿（§8.4 生成者-评审者环）紧随复跑：同为代码侧的独立证据，G3 的另一半依据。
    // 实验代码一条、检验脚本一条（条目构造与数据页的清洗审稿共用）。
    groups.push(noteGroup(t("独立审稿"), [
      reviewNoteItem("实验代码独立审稿", "实验代码独立审稿未执行", describeReview(summary.review)),
      reviewNoteItem("检验脚本独立审稿", "检验脚本独立审稿未执行", describeReview(validation?.robustness?.review)),
    ]));
    groups.push(noteGroup(t("评审判读"), (validation?.checks ?? []).map(check => {
      const tone = check.result === "pass" ? "pass" : check.result === "warn" ? "warn" : "fail";
      const iconName = tone === "pass" ? "check-circle" : tone === "warn" ? "warning-circle" : "x-circle";
      return noteItem(tone, iconName, check.name, { detail: check.note });
    })));
    groups.push(noteGroup(t("风险提示"), (validation?.risks ?? []).map(risk => (
      noteItem("warn", "shield-warning", "", { detail: risk })
    ))));
    const filled = groups.filter((group): group is HTMLElement => group !== null);
    robustness.replaceChildren(el("h2", "", t("稳健性与风险结论")), ...filled);
    robustness.hidden = filled.length === 0;
  }
  const advice = notes[1];
  if (advice) {
    // 空态骨架里两个 article 都是藏着的，填进真实内容才放出（没有实现思路就不摆空标题）
    advice.hidden = !summary.approach_summary.trim();
    advice.replaceChildren(el("h2", "", t("实现思路")), richBlock(summary.approach_summary));
  }
  settleClamps(panel);
  typesetMath(panel);
}

// ── 结果页「结果图表」分页 / 成果页「论文文件」分页（H5 切片 s25：真实图件与文献展示） ──
//
// 图源只有两处：experiment-summary.figures（实验 / 检验沙盒真实落盘并被采集的图，编号与论文清单一致）
// 与 document-draft.figures / references（论文清单：含论文阶段补画的图与 inserted 标记；已验证引用库）。
// 缩略图 = 同源产物下载地址（Cookie 鉴权、下载即哈希核验），没有产物 id 的图只列文字行，绝不拼 404；
// 两个分页都只填 resultDocument 骨架的 .complete-project-name 与 .result-summary（.deliverables 文件表仍
// 由工作台控制器按产物 kind 填）。

/**
 * 图件卡：缩略图（有产物 id）或占位 + 三段固定结构的说明——
 * 头行「图 N · 来源阶段 · 已插入 / 未插入」、图题、脚行「文件名 · 下载」。
 * 卡片只负责「一眼认出是哪张图」：模型给的图题长短不可控（一张三百字、另一张一个字没写），
 * 180px 的卡里怎么排都排不下，所以图题固定三行截断、不在卡内展开，完整图题悬停可见；
 * 点击后的放大查看（figure-lightbox）只放大图本身。脚行钉在卡底，同一行的卡等高；画图工程师没给图题时
 * 退回文件名，脚行不再重复一遍。缩略图是一枚按钮（键盘可达，Enter 同样打开放大查看）。
 */
function figureCardElement(card: FigureCard): HTMLElement {
  const figure = el("figure", `result-figure${card.imageUrl ? "" : " is-missing"}`);
  let media: HTMLElement;
  if (card.imageUrl) {
    const button = el("button", "result-figure-media");
    button.type = "button";
    button.title = t("放大查看");
    button.setAttribute("aria-label", `${t("放大查看")} ${t("图")} ${card.number}`);
    const img = document.createElement("img");
    img.loading = "lazy";
    img.decoding = "async";
    img.src = card.imageUrl;
    img.alt = `${card.label} ${card.caption}`;
    button.append(img, icon("magnifying-glass-plus"));
    media = button;
  } else {
    media = el("div", "result-figure-media");
    media.append(icon("image"), el("span", "", t("产物未登记")));
  }
  const caption = el("figcaption");

  const head = el("div", "result-figure-head");
  head.append(
    el("span", "result-figure-number", `${t("图")} ${card.number}`),
    el("span", "result-figure-stage", t(card.stage)),
  );
  if (card.inserted !== null) {
    head.append(el("span", `result-figure-inserted is-${card.inserted ? "yes" : "no"}`, t(card.inserted ? "已插入正文" : "未插入正文")));
  }

  const untitled = card.caption === card.name;
  const title = el("strong", `result-figure-caption${untitled ? " is-filename" : ""}`, card.caption);
  // 悬停看全文；截没截到都给，短图题的悬停只是重复一遍，不误导
  title.title = card.caption;

  const foot = el("div", "result-figure-foot");
  if (!untitled) {
    const name = el("span", "result-figure-name", card.name);
    name.title = card.name;
    foot.append(name);
  }
  if (card.imageUrl) {
    const link = el("a", "result-figure-download", t("下载"));
    link.href = card.imageUrl;
    link.dataset.artifactDownload = card.imageUrl;
    foot.append(link);
  }

  caption.append(head, title, foot);
  figure.append(media, caption);
  return figure;
}

/** 图件条：按编号排开的卡；点击任一张（下载链接除外）打开放大查看，条内其余可预览的图可左右翻。 */
function figureStrip(cards: readonly FigureCard[]): HTMLElement {
  const strip = el("div", "result-figure-strip");
  cards.forEach(card => strip.append(figureCardElement(card)));
  strip.addEventListener("click", event => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target || target.closest("a")) return;
    const figure = target.closest<HTMLElement>(".result-figure");
    if (!figure || figure.parentElement !== strip) return;
    const index = [...strip.children].indexOf(figure);
    if (!cards[index]?.imageUrl) return;
    event.preventDefault();
    openFigureLightbox(cards, index, figure.querySelector<HTMLElement>("button.result-figure-media"));
  });
  return strip;
}

function renderResultFigures(root: HTMLElement, summary: ExperimentSummary): void {
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="charts"]');
  if (!panel) return;
  const view = describeResultFigures(summary);
  // 该字段出现之前的运行：分页保持骨架空态，不编一句「没有图」
  if (view.kind === "absent" || !shouldRender(panel, "result-figures", summary.updated_at)) return;
  const name = panel.querySelector<HTMLElement>(".complete-project-name");
  const rows = panel.querySelector<HTMLElement>(".result-summary");
  if (!name || !rows) return;
  if (view.kind === "empty") {
    name.textContent = t("本次实验与检验没有产出图件");
    rows.replaceChildren(summaryRow(t("图件"), t("实验 / 检验脚本未落盘任何图件；论文阶段若按总编规划补画，图件见论文文件分页。")));
    return;
  }
  name.textContent = `${t("实验图件")} ${view.total} ${t("张")}（${view.withImage} ${t("张可预览")}）`;
  rows.replaceChildren(
    summaryRow(t("图件来源"), view.stages.map(stage => t(stage)).join(" / ")),
    summaryRow(t("图件"), figureStrip(view.cards)),
  );
}

function renderPaperPackagePanel(root: HTMLElement, draft: DocumentDraft): void {
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="paper-package"]');
  if (!panel) return;
  const view = describePaperPackage(draft);
  // 图件清单与引用库都缺席（两个字段出现之前的运行）：分页保持骨架空态
  if ((!view.figures && !view.references) || !shouldRender(panel, "paper-package", draft.updated_at)) return;
  const name = panel.querySelector<HTMLElement>(".complete-project-name");
  const rows = panel.querySelector<HTMLElement>(".result-summary");
  if (!name || !rows) return;
  name.textContent = draft.title;

  const children: HTMLElement[] = [];
  if (view.figures) {
    const block = el("div");
    block.append(el("div", "", `${view.figures.total} ${t("张")}（${t("已插入")} ${view.figures.inserted} ${t("张")}）`));
    if (view.figures.cards.length) block.append(figureStrip(view.figures.cards));
    children.push(summaryRow(t("论文附图"), block));
  }
  if (view.references) {
    const block = el("div");
    block.append(el("div", "", `${view.references.total} ${t("条")}（${t("已引用")} ${view.references.cited} ${t("条")}）`));
    if (view.references.items.length) {
      const list = el("ol", "paper-reference-list");
      for (const item of view.references.items) {
        const li = el("li", item.cited ? "is-cited" : "is-uncited");
        const label = el("span", "paper-reference-label", item.label);
        let titleNode: HTMLElement;
        if (item.url) {
          const link = el("a", "paper-reference-title", item.title);
          link.href = item.url;
          link.target = "_blank";
          link.rel = "noopener";
          titleNode = link;
        } else {
          titleNode = el("span", "paper-reference-title", item.title);
        }
        const meta = el("span", "paper-reference-meta");
        const facts = [t(item.source)];
        if (item.verification) facts.push(t(item.verification));
        if (item.key) facts.push(`\\cite{${item.key}}`);
        facts.push(t(item.cited ? "已引用" : "未引用"));
        meta.textContent = facts.join(" · ");
        li.append(label, titleNode, meta);
        li.title = item.text;
        list.append(li);
      }
      block.append(list);
    }
    children.push(summaryRow(t("参考文献"), block));
  }
  rows.replaceChildren(...children);
}

// ── G4 定稿闸门卡片的内嵌证据（H5 切片 s30） ────────────────────────────────────────
//
// 审批选项（控制器渲染的 .approval-options[data-approval-options=<id>]）摆在用户面前时，同一屏给出决定所需的事实：
// 终稿审计分类计数 + 前几处发现、已插入论文附图的缩略图、参考文献引用计数、交付记录五项一致性检查的未过项。
// 证据块是选项列表的前一个兄弟节点（控制器只认「CTA 的前一个兄弟」是选项列表，所以只能插在选项之前）；
// 只有成果清单的交付记录处于「等待确认交付」且 approval_id 与卡片一致才挂，门一解决就摘掉。

const APPROVAL_EVIDENCE_ATTR = "data-approval-evidence";

function evidenceSection(key: string, label: string, body: HTMLElement | string): HTMLElement {
  const section = el("div", "approval-evidence-section");
  section.dataset.evidenceSection = key;
  section.append(el("strong", "approval-evidence-label", label));
  if (typeof body === "string") section.append(el("span", "", body));
  else section.append(body);
  return section;
}

function renderApprovalEvidence(root: HTMLElement, outputs: StageOutputsPayload): void {
  const hosts = [...root.querySelectorAll<HTMLElement>("[data-approval-options]")];
  const evidence = describeApprovalEvidence(outputs.document_draft, outputs.delivery_manifest);
  // 不是挂起的 G4（没门 / 已解决 / 模拟链）：摘掉遗留的证据块
  if (!evidence || !outputs.delivery_manifest) {
    root.querySelectorAll<HTMLElement>(`[${APPROVAL_EVIDENCE_ATTR}]`).forEach(node => node.remove());
    return;
  }
  const stamp = approvalEvidenceStamp(evidence, outputs.document_draft, outputs.delivery_manifest);
  for (const host of hosts) {
    if (host.dataset.approvalOptions !== evidence.approvalId) continue;
    const previous = host.previousElementSibling;
    const existing = previous instanceof HTMLElement && previous.hasAttribute(APPROVAL_EVIDENCE_ATTR) ? previous : null;
    if (existing?.dataset.approvalEvidenceStamp === stamp) {
      existing.hidden = host.hidden;
      continue;
    }
    const block = existing ?? el("div", "approval-evidence");
    block.setAttribute(APPROVAL_EVIDENCE_ATTR, evidence.approvalId);
    block.dataset.approvalEvidenceStamp = stamp;
    block.hidden = host.hidden;
    const details = el("details");
    details.open = block.querySelector("details")?.open ?? false;
    const summary = el("summary", "approval-evidence-title", t("定稿前的事实核对"));
    if (evidence.audit) {
      summary.append(el("span", evidence.audit.total ? "approval-evidence-warn" : "approval-evidence-ok",
        evidence.audit.total ? `${evidence.audit.total} ${t("处")}` : t("通过")));
    }
    details.append(summary);
    const children: HTMLElement[] = [];

    if (evidence.audit) {
      const body = el("div");
      if (evidence.audit.total === 0) {
        body.append(el("span", "approval-evidence-ok", t("数值、图表与引用审计全部通过")));
      } else {
        body.append(el("span", "approval-evidence-warn", `${t("终稿审计发现")} ${evidence.audit.total} ${t("处")}（${evidence.audit.kinds.map(kind => `${kind.count} ${t(kind.label)}`).join("、")}）`));
        const list = el("ul", "approval-evidence-findings");
        for (const finding of evidence.audit.top) {
          const item = el("li");
          item.append(el("span", "approval-evidence-scope", finding.scope));
          finding.numbers.forEach(token => item.append(el("code", "approval-evidence-token", token)));
          item.append(el("span", "approval-evidence-reason", finding.detail || t(finding.reason)));
          list.append(item);
        }
        if (evidence.audit.more > 0) {
          list.append(el("li", "approval-evidence-more", `${t("另有")} ${evidence.audit.more} ${t("处，见论文页「终稿审计」")}`));
        }
        body.append(list);
      }
      children.push(evidenceSection("audit", t("终稿审计"), body));
    } else {
      children.push(evidenceSection("audit", t("终稿审计"), t("论文未做终稿审计")));
    }

    if (evidence.figures) {
      const body = el("div");
      body.append(el("span", "", `${evidence.figures.total} ${t("张")}（${t("已插入")} ${evidence.figures.inserted} ${t("张")}）`));
      if (evidence.figures.cards.length) {
        const strip = el("div", "approval-evidence-figures");
        const cards = evidence.figures.cards;
        cards.forEach((card, index) => {
          const figure = el("figure", `approval-evidence-figure${card.inserted ? " is-inserted" : ""}`);
          const img = document.createElement("img");
          img.loading = "lazy";
          img.decoding = "async";
          img.src = card.imageUrl ?? "";
          img.alt = `${card.label} ${card.caption}`;
          const caption = el("figcaption", "", `${t("图")} ${card.number} · ${card.caption}${card.inserted ? "" : `（${t("未插入正文")}）`}`);
          figure.append(img, caption);
          if (card.imageUrl) {
            // 与成果页图件卡同一入口：点缩略图放大看，同卡片里的其他附图可左右翻
            figure.classList.add("is-viewable");
            figure.tabIndex = 0;
            figure.setAttribute("role", "button");
            figure.setAttribute("aria-label", `${t("放大查看")} ${t("图")} ${card.number}`);
            const open = (): void => openFigureLightbox(cards, index, figure);
            figure.addEventListener("click", open);
            figure.addEventListener("keydown", event => {
              if (event.key !== "Enter" && event.key !== " ") return;
              event.preventDefault();
              open();
            });
          }
          strip.append(figure);
        });
        body.append(strip);
        if (evidence.figures.more > 0) body.append(el("span", "approval-evidence-more", `${t("另有")} ${evidence.figures.more} ${t("张，见成果页「论文文件」")}`));
      } else if (evidence.figures.total > 0) {
        body.append(el("span", "approval-evidence-more", t("图件没有登记产物，无法预览")));
      }
      children.push(evidenceSection("figures", t("论文附图"), body));
    }

    if (evidence.references) {
      children.push(evidenceSection("references", t("参考文献"), `${evidence.references.total} ${t("条")}（${t("已引用")} ${evidence.references.cited} ${t("条")}）`));
    }

    if (evidence.checks) {
      const body = el("div");
      body.append(el("span", evidence.checks.failed.length ? "approval-evidence-warn" : "approval-evidence-ok", `${evidence.checks.passed} / ${evidence.checks.total} ${t("项通过")}`));
      if (evidence.checks.failed.length) {
        const list = el("ul", "approval-evidence-findings");
        for (const check of evidence.checks.failed) {
          const item = el("li");
          item.append(el("span", "approval-evidence-scope", `${t(CHECK_LABELS[check.id] ?? check.label)}：`), el("span", "approval-evidence-reason", check.detail));
          list.append(item);
        }
        body.append(list);
      }
      children.push(evidenceSection("checks", t("一致性检查"), body));
    }

    details.append(...children);
    block.replaceChildren(details);
    if (!existing) host.insertAdjacentElement("beforebegin", block);
  }
}

// ── 论文编辑页（DocumentDraft → 编辑器正文；用户草稿优先，新到正文流式呈现） ──

/** 只有用户亲手编辑过的现场才算本机草稿（落盘时带 user_edited 标记）；
 *  旧记录或 Agent/模板快照没有该标记，不阻止真实论文正文的渲染。 */
function hasUserPaperDraft(editor: HTMLElement): boolean {
  return editor.dataset.userEdited === "true" || (!editor.dataset.projectDraft && readUserPaperDraft() !== null);
}

/** 论文阶段还没产出，编辑器里却恢复出一篇串台存进来的别的任务的论文：记录降级，
 *  编辑器、大纲与字数回到模板空态（空态插画随占位段落重新挂上）。 */
function dropLeakedPaperDraft(root: HTMLElement): void {
  if (!demoteLeakedPaperDraft()) return;
  const editor = root.querySelector<HTMLElement>('.editor-page[contenteditable="true"]');
  if (!editor) return;
  const placeholder = el("p", "editor-placeholder");
  placeholder.append(el("br"));
  editor.replaceChildren(placeholder);
  delete editor.dataset.userEdited;
  refreshPaperWordCount(editor);
  const status = editor.closest(".paper-editor")?.querySelector<HTMLElement>("[data-editor-savestate]");
  if (status) status.textContent = t("编辑内容自动保存到本机");
  const outline = root.querySelector<HTMLElement>(".paper-editor-workspace .outline");
  if (outline?.querySelector("a")) {
    rebuildPaperOutline(root, []);
    const note = el("p", "stage-empty-state outline-empty", t("论文大纲将在论文生成后显示。"));
    note.dataset.stageEmpty = "";
    outline.append(note);
  }
}

function reduceMotion(): boolean {
  if (document.documentElement.dataset.reduceMotion === "on") return true;
  return window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;
}

interface DraftBlock {
  element: HTMLElement;
  /** 归属大纲条目序号（正文标题/关键词行为 null），流式过程中用于同步大纲状态。 */
  outlineIndex: number | null;
  /** 论文头部（标题 / 摘要 / 关键词）：分章直播从不推送这些块，终稿接管直播进度时据此对齐。 */
  head?: boolean;
}

interface OutlineEntry {
  href: string;
  label: string;
}

// ── 图件清单（正文插图 `![图 N 标题](文件名)` → 产物下载链接）────────────────
//
// 分章直播的 paper_section 事件只带章节正文，不带图件清单；而清单其实早就到了——
// 数据 / 实验 / 检验阶段的图件随各自的阶段产出投影到页面，论文阶段补画的图随
// paper_outline 事件下来。这里按工作台根节点记住见过的全部图件，直播章节与终稿
// 用同一张表解析插图，用户看直播时图就在正文里，而不是等终稿到了才整篇替换。

const knownFigures = new WeakMap<HTMLElement, Map<string, string>>();

function rememberFigures(root: HTMLElement, figures: readonly FigureSource[] | null | undefined): void {
  if (!figures?.length) return;
  let table = knownFigures.get(root);
  if (!table) {
    table = new Map();
    knownFigures.set(root, table);
  }
  for (const figure of figures) {
    if (figure.name && figure.artifact_id) table.set(figure.name, figure.artifact_id);
  }
}

function knownFigureSources(root: HTMLElement): FigureSource[] {
  const table = knownFigures.get(root);
  return table ? [...table].map(([name, artifact_id]) => ({ name, artifact_id })) : [];
}

/**
 * 真实图件的加载态：请求中给一个有高度的占位盒（否则未到的图只是 2px 边框，看着就是
 * 「没有图」），加载失败明说而不是留白。listener 挂在元素上，块随后被打字机搬进编辑器也带着。
 */
function watchFigureImages(scope: HTMLElement): void {
  scope.querySelectorAll<HTMLImageElement>("figure.md-figure > img").forEach(image => {
    const figure = image.parentElement!;
    figure.dataset.brokenLabel = t("图件加载失败，请刷新页面或到成果页重新下载");
    const settle = (): void => figure.classList.remove("is-loading");
    if (image.complete && image.naturalWidth > 0) return;
    figure.classList.add("is-loading");
    image.addEventListener("load", settle, { once: true });
    image.addEventListener("error", () => {
      settle();
      figure.classList.add("is-broken");
    }, { once: true });
  });
}

/** 正文块 + 大纲条目（摘要与各章节；与优秀论文一致，摘要进大纲）。 */
function buildDraftBlocks(
  draft: DocumentDraft,
  extraFigures: readonly FigureSource[] = [],
): { blocks: DraftBlock[]; entries: OutlineEntry[] } {
  const blocks: DraftBlock[] = [];
  const entries: OutlineEntry[] = [];
  blocks.push({ element: el("h1", "", draft.title), outlineIndex: null, head: true });
  if (draft.abstract) {
    const abstractIndex = entries.length;
    entries.push({ href: "#section-abstract", label: t("摘要") });
    const heading = el("h2", "paper-abstract-heading", t("摘要"));
    heading.id = "section-abstract";
    blocks.push({ element: heading, outlineIndex: abstractIndex, head: true });
    blocks.push({ element: el("p", "paper-abstract", draft.abstract), outlineIndex: abstractIndex, head: true });
    if (draft.keywords.length) {
      const keywords = el("p", "paper-keywords");
      keywords.append(el("strong", "", `${t("关键词")}：`), document.createTextNode(draft.keywords.join("；")));
      blocks.push({ element: keywords, outlineIndex: abstractIndex, head: true });
    }
  } else if (draft.keywords.length) {
    const keywords = el("p", "paper-keywords");
    keywords.append(el("strong", "", `${t("关键词")}：`), document.createTextNode(draft.keywords.join("；")));
    blocks.push({ element: keywords, outlineIndex: null, head: true });
  }
  // 真实图件：正文 `![图 N 标题](文件名)` 只在文件名命中 DocumentDraft.figures（本次运行
  // 采集到的图件、有产物 id）时解析成同源产物下载链接出图；其余图片语法保持纯文本。
  // 终稿清单缺条目（老运行 / 节点没拿到产物 id）时退到页面已知的阶段图件表。
  const resolveImage = figureImageResolver([...(draft.figures ?? []), ...extraFigures]);
  draft.sections.forEach((section, index) => {
    const outlineIndex = entries.length;
    entries.push({ href: `#section-${index}`, label: section.heading });
    const heading = el("h2", "", section.heading);
    heading.id = `section-${index}`;
    blocks.push({ element: heading, outlineIndex });
    const body = el("div");
    body.innerHTML = renderMarkdown(section.content, { resolveImage });
    wrapWideTables(body);
    watchFigureImages(body);
    [...body.children].forEach(child => blocks.push({ element: child as HTMLElement, outlineIndex }));
  });
  return { blocks, entries };
}

/** 正文表格套一层横向滚动容器：多列数字表的最小宽度常超过纸面，不套的话整张纸面
 *  跟着出横向滚动条；套上后表格在自己的框里滚，纸面与其它段落纹丝不动。 */
function wrapWideTables(scope: HTMLElement): void {
  scope.querySelectorAll<HTMLTableElement>(":scope > table.md-table").forEach(table => {
    const wrap = el("div", "md-table-wrap");
    table.replaceWith(wrap);
    wrap.append(table);
  });
}

/** 大纲条目的指纹：同一批标题不重建链接（重建会丢掉 active / done 态）。 */
function outlineSignature(entries: OutlineEntry[]): string {
  return entries
    .map(entry => `${entry.href}\u0000${entry.label.replace(/\s+/g, " ").trim()}`)
    .join("\u0001");
}

function rebuildPaperOutline(root: ParentNode, entries: OutlineEntry[]): HTMLAnchorElement[] {
  const outline = root.querySelector<HTMLElement>(".paper-editor-workspace .outline");
  if (!outline) return [];
  const heading = outline.querySelector(".outline-heading");
  const links = entries.map(entry => {
    const link = el("a") as HTMLAnchorElement;
    link.setAttribute("href", entry.href);
    link.append(el("span", "outline-status"), document.createTextNode(entry.label));
    return link;
  });
  outline.replaceChildren(...(heading ? [heading] : []), ...links);
  outline.dataset.outlineSignature = outlineSignature(entries);
  return links;
}

function markOutlineDone(link: HTMLAnchorElement | undefined): void {
  const status = link?.querySelector<HTMLElement>(".outline-status");
  if (!status || status.classList.contains("done")) return;
  status.classList.add("done");
  status.replaceChildren(icon("check"));
}

function setOutlineActive(links: HTMLAnchorElement[], active: HTMLAnchorElement | undefined): void {
  links.forEach(link => link.classList.toggle("active", link === active));
}

/** 正文重建后大纲链接是新节点（bindPaperEditor 绑的旧监听随旧节点失效），
 *  在这里补回平滑滚动 + 滚动跟随高亮，行为与演示态一致。 */
const outlineSpyBound = new WeakSet<HTMLElement>();

function bindOutlineNavigation(editor: HTMLElement, links: HTMLAnchorElement[]): void {
  links.forEach(link => link.addEventListener("click", event => {
    event.preventDefault();
    // 兄弟链接在点击时现查：分章直播会陆续补挂新链接，闭包快照会漏掉它们
    const siblings = [...(link.closest(".outline")?.querySelectorAll<HTMLAnchorElement>("a") ?? [])];
    setOutlineActive(siblings.length ? siblings : links, link);
    editor.querySelector<HTMLElement>(link.getAttribute("href") ?? "")
      ?.scrollIntoView({ behavior: "smooth", block: "start" });
  }));
  if (outlineSpyBound.has(editor)) return;
  outlineSpyBound.add(editor);
  let pending = false;
  editor.addEventListener("scroll", () => {
    if (pending) return;
    pending = true;
    window.requestAnimationFrame(() => {
      pending = false;
      spyOutline(editor);
    });
  }, { passive: true });
}

/** 按编辑器当前滚动位置高亮大纲条目：最后一个顶部已越过「编辑器顶部下 96px」的章。 */
function spyOutline(editor: HTMLElement): void {
  const outline = editor.closest(".editor-layout")?.querySelector<HTMLElement>(".outline");
  const items = outline ? [...outline.querySelectorAll<HTMLAnchorElement>("a")] : [];
  const anchors = items
    .map(link => ({ link, node: editor.querySelector<HTMLElement>(link.getAttribute("href") ?? "") }))
    .filter((item): item is { link: HTMLAnchorElement; node: HTMLElement } => Boolean(item.node));
  if (!anchors.length) return;
  const threshold = editor.getBoundingClientRect().top + 96;
  let current = anchors[0];
  anchors.forEach(item => {
    if (item.node.getBoundingClientRect().top <= threshold) current = item;
  });
  setOutlineActive(items, current.link);
}

// ── 大纲跟正文走（编辑器内容不是 renderEditorPanel 灌进去的那些场合） ─────────
//
// renderEditorPanel 只在把 Agent 定稿灌进编辑器时顺手建大纲。编辑器内容另有来源时
// ——本机草稿恢复（用户编辑过的现场按「用户主权」挡住定稿渲染，而那份草稿多半就是
// 上次渲染出来的定稿：点过一次撤销 / 加粗就算「用户编辑过」）、用户自己增删改标题、
// 论文阶段还没产出而用户先写了——大纲一直停在模板的「论文大纲将在论文生成后显示」，
// 正文明明一万六千字（2026-09-17 报障）。大纲是正文的目录：正文在，目录就该在。

/** 分章直播还没写完（大纲由它预挂全部章节、逐章打勾）或打字机还在逐字上屏（章标题
 *  尚未全部落进编辑器）时，从编辑器现状反推大纲只会把待写章节抹掉——让路。 */
function outlineOwnedByStream(editor: HTMLElement): boolean {
  const live = livePaperState.get(editor);
  if (live && live.rendered.size < live.total) return true;
  return (activePaperStreams.get(editor)?.pending ?? 0) > 0;
}

const outlineSyncBound = new WeakSet<HTMLElement>();
const outlineSyncTimers = new WeakMap<HTMLElement, number>();
const OUTLINE_SYNC_DEBOUNCE_MS = 300;

/** 用户编辑正文时（input，300ms 防抖）按编辑器现状重建大纲：改了章标题、加了一章、
 *  删了一章都跟着变。每台编辑器只挂一次。 */
function bindOutlineSync(root: ParentNode, editor: HTMLElement): void {
  if (outlineSyncBound.has(editor)) return;
  outlineSyncBound.add(editor);
  editor.addEventListener("input", () => {
    const timer = outlineSyncTimers.get(editor);
    if (timer) window.clearTimeout(timer);
    outlineSyncTimers.set(editor, window.setTimeout(() => {
      outlineSyncTimers.delete(editor);
      if (editor.isConnected) syncPaperOutlineFromEditor(root);
    }, OUTLINE_SYNC_DEBOUNCE_MS));
  });
}

/**
 * 大纲以编辑器里实际存在的章标题（h2）为准重建：与 buildDraftBlocks 的口径一致——
 * 论文标题是 h1 不进目录，「摘要」与各章是 h2，小节是 h3（paper_section 提示词约定）。
 * 没有 id 的标题补 section-N 锚点（点击跳转要用），已有锚点原样保留，与定稿渲染一致。
 * 标题集合没变时不重建（保住 active 态）；正文里一个章标题都没有时，模板空态不动、
 * 残留的旧链接换成一句说明。
 */
export function syncPaperOutlineFromEditor(root: ParentNode = document): void {
  const editor = root.querySelector<HTMLElement>('.editor-page[contenteditable="true"]');
  if (!editor) return;
  bindOutlineSync(root, editor);
  if (outlineOwnedByStream(editor)) return;
  const outline = root.querySelector<HTMLElement>(".paper-editor-workspace .outline");
  if (!outline) return;
  const headings = [...editor.querySelectorAll<HTMLHeadingElement>("h2")]
    .filter(heading => (heading.textContent ?? "").trim().length > 0);
  if (!headings.length) {
    if (!outline.querySelector("a")) return;
    rebuildPaperOutline(root, []);
    const note = el("p", "stage-empty-state outline-empty", t("正文中还没有章节标题。"));
    note.dataset.stageEmpty = "";
    outline.append(note);
    return;
  }
  const used = new Set([...editor.querySelectorAll<HTMLElement>("[id]")].map(node => node.id));
  headings.forEach((heading, index) => {
    if (heading.id) return;
    let id = `section-${index}`;
    for (let suffix = 2; used.has(id); suffix += 1) id = `section-${index}-${suffix}`;
    heading.id = id;
    used.add(id);
  });
  const entries: OutlineEntry[] = headings.map(heading => ({
    href: `#${heading.id}`,
    label: (heading.textContent ?? "").trim(),
  }));
  if (outline.querySelector("a") && outline.dataset.outlineSignature === outlineSignature(entries)) return;
  const links = rebuildPaperOutline(root, entries);
  bindOutlineNavigation(editor, links);
  links.forEach(link => markOutlineDone(link));
  spyOutline(editor);
}

function refreshPaperWordCount(editor: HTMLElement): void {
  const counter = editor.closest(".paper-editor")?.querySelector<HTMLElement>("[data-editor-wordcount]");
  if (!counter) return;
  const count = (editor.innerText || "").replace(/\s+/g, "").length;
  counter.textContent = `${count.toLocaleString()} 字`;
}

// ── 论文正文打字机：分章直播与终稿共用同一条队列 ────────────────────────────
//
// 「一个字一个字出现」是论文页的核心观感，但正文往往在用户停留于别的阶段面板时
// 到达（分章事件与终稿投影都不挑时机）。旧实现只在编辑器当下可见时才播动画，
// 藏在别的面板后面就整段直落——用户切回论文页看到的永远是「直接出现」。
// 现在改成：内容先入队，编辑器不可见时暂停（低频探可见性），切回来才开始逐字
// 上屏；多章排队按顺序播；节奏按积压量自适应；用户一开始编辑立即整段放行。

const activePaperStreams = new WeakMap<HTMLElement, PaperTypewriter>();

export function stopPaperStream(editor: HTMLElement): void {
  activePaperStreams.get(editor)?.cancel();
}
/** 每个（运行, 版本）只播一次流式动画：阶段间软切换来回不重播。 */
const streamedDraftKeys = new Set<string>();
/** 只对新鲜产出（论文刚写完）做流式呈现，重开历史任务时直接完整渲染。 */
const STREAM_FRESH_WINDOW_MS = 10 * 60_000;

/** 打字节奏（字/秒）：积压越多越快、尾段放慢到逐字可辨；上限约每帧五字，仍看得出是在打字。 */
const TYPING_MIN_CPS = 48;
const TYPING_MAX_CPS = 320;
/** 速度 = 积压字数 / 该系数（再夹到上下限之间）：一万五千字的终稿约一分半播完，单章半分钟上下。 */
const TYPING_BACKLOG_DIVISOR = 24;
/** 编辑器被别的阶段面板挡着时，按此间隔探一次可见性。 */
const TYPING_HIDDEN_POLL_MS = 200;
/** 从后台标签切回时两帧间隔可达数秒，不能一口气补上那么多字。 */
const TYPING_MAX_FRAME_MS = 100;
/** 打字过程中字数统计的刷新间隔（帧）：innerText 触发排版，不能每帧算。 */
const TYPING_WORDCOUNT_EVERY = 30;

interface TypingUnit { node: Text; full: string; }
interface TypingBlock { block: DraftBlock; units: TypingUnit[]; }
interface TypingJob {
  blocks: TypingBlock[];
  onSettled: () => void;
  /** 播完后大纲高亮落点：first = 回到首项（整篇）；keep = 停在当前章（分章）。 */
  activeOnSettle: "first" | "keep";
  /** 轮到它时整段直落：SSE 重放的历史章节排在正在打字的章节之后，只保顺序不播动画。 */
  instant: boolean;
}

interface EnqueueOptions {
  activeOnSettle?: "first" | "keep";
  instant?: boolean;
  /** 开头这么多字不打、直接放出（仅对空队列有意义）：终稿接管分章直播时已看过的部分不重播。 */
  skipChars?: number;
}

class PaperTypewriter {
  private readonly jobs: TypingJob[] = [];
  private readonly caret: HTMLElement;
  private blockIndex = 0;
  private unitIndex = 0;
  /** 时间预算换算成字数后的小数余量，跨帧累积保证平均速度准确。 */
  private carry = 0;
  private lastTick = 0;
  private ticks = 0;
  private frame = 0;
  private hiddenTimer = 0;
  private pendingChars = 0;
  private revealedChars = 0;
  private detached = false;

  constructor(private readonly editor: HTMLElement) {
    this.caret = el("span", "editor-stream-caret");
    this.caret.setAttribute("contenteditable", "false");
    this.caret.setAttribute("aria-hidden", "true");
    editor.dataset.streaming = "true";
    editor.addEventListener("beforeinput", this.flush);
  }

  /** 还没上屏的字数（含排队章节）。 */
  get pending(): number {
    return this.pendingChars;
  }

  /** 已上屏的字数（逐字与直落都算）。 */
  get revealed(): number {
    return this.revealedChars;
  }

  enqueue(blocks: DraftBlock[], onSettled: () => void, options: EnqueueOptions = {}): void {
    const typing = blocks.map(block => {
      const walker = document.createTreeWalker(block.element, NodeFilter.SHOW_TEXT);
      const units: TypingUnit[] = [];
      while (walker.nextNode()) {
        const node = walker.currentNode as Text;
        units.push({ node, full: node.data });
        this.pendingChars += node.data.length;
        node.data = "";
      }
      return { block, units };
    });
    this.jobs.push({
      blocks: typing,
      onSettled,
      activeOnSettle: options.activeOnSettle ?? "keep",
      instant: options.instant ?? false,
    });
    if (options.skipChars) this.advance(options.skipChars, false);
    this.schedule();
  }

  /** 用户开始编辑（beforeinput）：余下内容立即整段放行，再交还控制权，绝不吃掉输入。 */
  readonly flush = (): void => {
    this.advance(Number.POSITIVE_INFINITY, false);
    this.detach();
  };

  /** 丢弃队列（正文即将被整体替换）；已上屏的部分原样留在编辑器里。 */
  cancel(): void {
    this.jobs.length = 0;
    this.detach();
  }

  private outlineLinks(): HTMLAnchorElement[] {
    // 分章直播过程中大纲会被按需补挂，链接必须现取而不是入队时快照
    const outline = this.editor.closest(".editor-layout")?.querySelector(".outline");
    return outline ? [...outline.querySelectorAll<HTMLAnchorElement>("a")] : [];
  }

  /** 按预算放出字符；预算耗尽前处理完的章节立即收尾。instant 章节不计预算。 */
  private advance(budget: number, animate: boolean): void {
    const editor = this.editor;
    while (this.jobs.length) {
      const job = this.jobs[0];
      const item = job.blocks[this.blockIndex];
      if (!item) {
        this.jobs.shift();
        this.blockIndex = 0;
        this.unitIndex = 0;
        if (job.activeOnSettle === "first") {
          const links = this.outlineLinks();
          setOutlineActive(links, links[0]);
        }
        job.onSettled();
        continue;
      }
      if (budget <= 0 && !job.instant) break;
      if (!item.block.element.isConnected) {
        if (animate) item.block.element.classList.add("stream-in");
        editor.append(item.block.element);
        // 光标落到新块第一段文字的起点（块内、行内）；块里没有文字（图 / 分隔线）
        // 才退到块后，下一块接上时随即挪走
        const first = item.units[0];
        if (first) this.followCaret(first);
        else item.block.element.insertAdjacentElement("afterend", this.caret);
        if (item.block.outlineIndex !== null) {
          const links = this.outlineLinks();
          setOutlineActive(links, links[item.block.outlineIndex]);
        }
      }
      const unit = item.units[this.unitIndex];
      if (!unit) {
        if (item.block.outlineIndex !== null) markOutlineDone(this.outlineLinks()[item.block.outlineIndex]);
        this.blockIndex += 1;
        this.unitIndex = 0;
        continue;
      }
      const remaining = unit.full.length - unit.node.data.length;
      const step = job.instant ? remaining : Math.min(budget, remaining);
      unit.node.data = unit.full.slice(0, unit.node.data.length + step);
      this.followCaret(unit);
      budget -= step;
      this.pendingChars -= step;
      this.revealedChars += step;
      if (unit.node.data.length >= unit.full.length) this.unitIndex += 1;
    }
  }

  /** 光标紧跟正在写入的文本节点之后（同一行内），随最后一个字移动。
   *  旧实现把它挂在块元素（p / h2）之后，行内盒落在块级元素之间必然被挤成单独一行，
   *  看起来永远在正在输出的文字下面。已在位时不重插：搬动 DOM 会重启闪烁动画。 */
  private followCaret(unit: TypingUnit): void {
    // 结构容器之间的空白文本（表格行 / 列表项之间）承载不了行内盒，跳过不动
    if (!unit.full.trim()) return;
    const node = unit.node;
    const parent = node.parentNode;
    if (!parent || this.caret.previousSibling === node) return;
    parent.insertBefore(this.caret, node.nextSibling);
  }

  private schedule(): void {
    if (this.detached || this.frame || this.hiddenTimer) return;
    this.frame = window.requestAnimationFrame(this.tick);
  }

  private readonly tick = (now: number): void => {
    this.frame = 0;
    if (this.detached) return;
    const editor = this.editor;
    if (editor.offsetParent === null) {
      // 编辑器被别的阶段面板挡着：暂停，切回论文页再从当前位置继续，不追赶
      this.lastTick = 0;
      this.hiddenTimer = window.setTimeout(() => {
        this.hiddenTimer = 0;
        this.schedule();
      }, TYPING_HIDDEN_POLL_MS);
      return;
    }
    const elapsed = this.lastTick ? Math.min(now - this.lastTick, TYPING_MAX_FRAME_MS) : 16;
    this.lastTick = now;
    const cps = Math.min(TYPING_MAX_CPS, Math.max(TYPING_MIN_CPS, this.pendingChars / TYPING_BACKLOG_DIVISOR));
    this.carry += (cps * elapsed) / 1000;
    const budget = Math.floor(this.carry);
    this.carry -= budget;
    // 跟随写入进度吸底；用户主动上滚查看时不打扰
    const stick = editor.scrollHeight - editor.scrollTop - editor.clientHeight < 140;
    this.advance(budget, true);
    if (stick) editor.scrollTop = editor.scrollHeight;
    this.ticks += 1;
    if (this.ticks % TYPING_WORDCOUNT_EVERY === 0) refreshPaperWordCount(editor);
    if (!this.jobs.length) {
      this.detach();
      return;
    }
    this.schedule();
  };

  private detach(): void {
    if (this.detached) return;
    this.detached = true;
    if (this.frame) window.cancelAnimationFrame(this.frame);
    if (this.hiddenTimer) window.clearTimeout(this.hiddenTimer);
    this.frame = 0;
    this.hiddenTimer = 0;
    this.caret.remove();
    delete this.editor.dataset.streaming;
    this.editor.removeEventListener("beforeinput", this.flush);
    if (activePaperStreams.get(this.editor) === this) activePaperStreams.delete(this.editor);
  }
}

/** 取编辑器上正在播的打字机，没有就新建一台。 */
function typewriterFor(editor: HTMLElement): PaperTypewriter {
  let typewriter = activePaperStreams.get(editor);
  if (!typewriter) {
    typewriter = new PaperTypewriter(editor);
    activePaperStreams.set(editor, typewriter);
  }
  return typewriter;
}

/** 论文头部（标题 / 摘要 / 关键词）的字数：终稿接管直播进度时用来对齐偏移。 */
function headChars(blocks: DraftBlock[]): number {
  return blocks.reduce(
    (sum, block) => (block.head ? sum + (block.element.textContent ?? "").length : sum),
    0,
  );
}

// ── 分章直播（run.log 的 paper_outline / paper_section 事件 → 编辑器实时上屏） ──

interface LivePaperState {
  total: number;
  /** 已上屏的章节序号（1 起），SSE 重连重放靠它去重。 */
  rendered: Set<number>;
}

const livePaperState = new WeakMap<HTMLElement, LivePaperState>();

function liveEditor(root: HTMLElement): HTMLElement | null {
  const editor = root.querySelector<HTMLElement>('.editor-page[contenteditable="true"]');
  if (!editor) return null;
  // 终稿已渲染（重看历史任务时事件重放）或用户已有草稿：直播一律不动编辑器
  if (editor.dataset.stageDraftVersion !== undefined) return null;
  if (hasUserPaperDraft(editor)) return null;
  return editor;
}

/** 论文骨架已定（paper_outline 事件）：清空演示正文，大纲预挂全部章节为待写。 */
export function preparePaperOutline(
  root: HTMLElement,
  payload: { total: number; headings: string[]; figures?: readonly FigureSource[] },
): void {
  // 论文阶段补画的图随骨架事件下来：先记住，章节里插到它们时才解析得出图
  rememberFigures(root, payload.figures);
  const editor = liveEditor(root);
  if (!editor || livePaperState.has(editor)) return;
  livePaperState.set(editor, { total: payload.total, rendered: new Set() });
  const entries = payload.headings.map((label, index) => ({
    href: `#section-${index}`,
    label,
  }));
  const links = rebuildPaperOutline(root, entries);
  bindOutlineNavigation(editor, links);
  activePaperStreams.get(editor)?.cancel();
  editor.replaceChildren();
  refreshPaperWordCount(editor);
}

/** 单章完成（paper_section 事件）：正文按打字机节奏追加，大纲随章打勾。 */
export function appendPaperSection(
  root: HTMLElement,
  payload: { index: number; total: number; heading: string; content: string },
  animate: boolean,
): void {
  const editor = liveEditor(root);
  if (!editor) return;
  let state = livePaperState.get(editor);
  if (!state) {
    // 没收到骨架事件（重连从中段开始等）：以本章信息补建直播状态
    state = { total: payload.total, rendered: new Set() };
    livePaperState.set(editor, state);
    editor.replaceChildren();
  }
  if (state.rendered.has(payload.index)) return;
  state.rendered.add(payload.index);

  // 大纲缺项时按需补挂（骨架事件丢失的兜底），保持 href 与终稿一致
  const outline = root.querySelector<HTMLElement>(".paper-editor-workspace .outline");
  if (outline) {
    const existing = outline.querySelectorAll("a").length;
    for (let index = existing; index < payload.index; index += 1) {
      const link = el("a") as HTMLAnchorElement;
      link.setAttribute("href", `#section-${index}`);
      link.append(el("span", "outline-status"), document.createTextNode(
        index === payload.index - 1 ? payload.heading : `第 ${index + 1} 章`,
      ));
      outline.append(link);
      bindOutlineNavigation(editor, [link]);
    }
  }
  const links = outline ? [...outline.querySelectorAll<HTMLAnchorElement>("a")] : [];

  const outlineIndex = payload.index - 1;
  const heading = el("h2", "", payload.heading);
  heading.id = `section-${outlineIndex}`;
  const blocks: DraftBlock[] = [{ element: heading, outlineIndex }];
  const body = el("div");
  // 直播章节同样出图：按页面已知的图件表（数据 / 实验 / 检验阶段的产出 + 论文阶段补图）解析
  body.innerHTML = renderMarkdown(payload.content, {
    resolveImage: figureImageResolver(knownFigureSources(root)),
  });
  wrapWideTables(body);
  watchFigureImages(body);
  [...body.children].forEach(child => blocks.push({ element: child as HTMLElement, outlineIndex }));

  const settle = (): void => {
    typesetMath(editor);
    refreshPaperWordCount(editor);
  };
  const typed = animate && !reduceMotion();
  if (typed || activePaperStreams.has(editor)) {
    // 排进打字机队列：上一章还在打字时本章等它打完再开始，直播永远按章节顺序推进；
    // 编辑器藏在别的面板后面时先攒着，用户切回论文页才开始逐字出现。
    // 重放的历史章节若排在正在打字的章节之后，轮到时整段直落（只保顺序）。
    typewriterFor(editor).enqueue(blocks, settle, { activeOnSettle: "keep", instant: !typed });
    return;
  }
  blocks.forEach(block => editor.append(block.element));
  markOutlineDone(links[outlineIndex]);
  setOutlineActive(links, links[outlineIndex]);
  settle();
}

const latestManuscript = new WeakMap<HTMLElement, DocumentDraft>();

export function restoreStageManuscript(editor: HTMLElement): void {
  const root = editor.closest<HTMLElement>("[data-modeling-shell]");
  const draft = root && latestManuscript.get(root);
  if (root && draft) renderEditorPanel(root, draft);
}

function renderEditorPanel(root: HTMLElement, draft: DocumentDraft): void {
  latestManuscript.set(root, draft);
  const editor = root.querySelector<HTMLElement>('.editor-page[contenteditable="true"]');
  if (!editor) return;
  // 用户主权：用户编辑过的本机草稿绝不覆盖；同一版本正文只填充一次。
  if (editor.dataset.stageDraftVersion === String(draft.version)) return;
  if (hasUserPaperDraft(editor)) {
    // 正文不动，但大纲要按编辑器里实际的章标题给：恢复的草稿就是用户看到的论文，
    // 目录不能停在模板空态（2026-09-17 报障：正文一万六千字、大纲「将在论文生成后显示」）
    syncPaperOutlineFromEditor(root);
    return;
  }
  editor.dataset.stageDraftVersion = String(draft.version);

  const { blocks, entries } = buildDraftBlocks(draft, knownFigureSources(root));
  const links = rebuildPaperOutline(root, entries);
  bindOutlineNavigation(editor, links);
  // 之后用户改标题 / 加章节，大纲跟着编辑器走
  bindOutlineSync(root, editor);

  const settle = (): void => {
    typesetMath(editor);
    refreshPaperWordCount(editor);
  };

  // 分章直播的进度：直播是否已把章节送进编辑器、其中还有多少字没打出来
  const live = livePaperState.get(editor);
  const liveRendered = Boolean(live && live.rendered.size > 0);
  livePaperState.delete(editor);
  const typewriter = activePaperStreams.get(editor);
  const livePending = typewriter?.pending ?? 0;
  const liveRevealed = typewriter?.revealed ?? 0;
  typewriter?.cancel();

  const streamKey = `${draft.run_id}:${draft.version}`;
  const updatedMs = new Date(draft.updated_at).getTime();
  const fresh = Number.isFinite(updatedMs) && Date.now() - updatedMs < STREAM_FRESH_WINDOW_MS;
  const motion = !reduceMotion();
  let typed: boolean;
  let skipChars = 0;
  if (liveRendered) {
    // 直播章节全打完：静默换成终稿（正文一致，只是补齐标题 / 摘要 / 关键词与图件）。
    // 还有章节没打完（多半是用户一直没停在论文页）：终稿接着打——头部与已看过的
    // 部分直接放出，从直播停下的位置继续逐字出现，不重播、也不整篇直落。
    typed = livePending > 0 && motion;
    if (typed && liveRevealed > 0) skipChars = headChars(blocks) + liveRevealed;
  } else {
    typed = fresh && !streamedDraftKeys.has(streamKey) && motion;
  }
  streamedDraftKeys.add(streamKey);

  editor.replaceChildren();
  if (typed) {
    typewriterFor(editor).enqueue(blocks, settle, { activeOnSettle: "first", skipChars });
    return;
  }
  editor.replaceChildren(...blocks.map(block => block.element));
  links.forEach(link => markOutlineDone(link));
  setOutlineActive(links, links[0]);
  settle();
}

// ── 论文页「终稿审计」弹框（DocumentDraft.frozen_numbers / audit_findings → 工具栏按钮 + 独立弹框） ──
//
// G4 定稿交付闸门的证据面：卡片 title 只点得出前两处发现，完整清单与发现在契约字段里。
// 审计链三条（数值 / 图表 / 引用）的发现同列一张表，每条按 kind 给原因、违规 token 成 chip。
// 审计说的是智能体那一版正文，不是用户的本机草稿：既不进 contenteditable 纸面（不会被草稿保存 / 导出
// 带走），也不再压在纸面上方占位——论文页只留工具栏一枚「终稿审计」按钮（有发现时带计数），
// 点开是一张独立弹框（复用 .modal-backdrop / .modal 的视觉语言），关闭键 / Esc / 点遮罩关闭，焦点回按钮。
// 弹框开着时若 SSE 推来新一版审计，就地换内容、不打断阅读；离开论文页时自动收起。

const PAPER_AUDIT_TOGGLE_ATTR = "data-paper-audit-toggle";
const PAPER_AUDIT_DIALOG_CLASS = "paper-audit-dialog";

function paperAuditChip(text: string): HTMLElement {
  return el("code", "paper-audit-chip", text);
}

interface PaperAuditView {
  stamp: string;
  tone: "warn" | "clean" | "muted";
  iconName: string;
  findingCount: number;
  /** 一句结论：冻结数字条数 + 三链判定（+ 图件 / 文献计数，契约有该字段才有）。 */
  verdict: string;
  /** 发现列表 + 冻结清单 / 真实图件 / 参考文献库三张表 + 口径：真要上屏时才搭。 */
  body: () => HTMLElement;
}

/** 契约没有审计字段（旧运行 / 模拟节点）→ null：不拿空弹框示人。 */
function describePaperAuditView(draft: DocumentDraft): PaperAuditView | null {
  const section = describePaperAudit(draft);
  if (section.kind === "absent") return null;

  const tone = section.kind === "findings" ? "warn" : section.kind === "clean" ? "clean" : "muted";
  const rows = section.rows;
  const judgement = section.kind === "findings"
    ? summarizeFindingKinds(section.findings).map(entry => `${entry.count} ${t(entry.label)}`).join("、")
    : section.kind === "clean"
      ? t("数值、图表与引用审计全部通过")
      : t("未做终稿审计");
  // 真实图件计数（figure_render 第一步）：有图件的运行才多这一句，无图运行文案逐字不变
  const figures = summarizeFigures(draft.figures);
  const figureNote = figures
    ? `，${t("N 张真实图件，已插入 M 张").replace("N", String(figures.total)).replace("M", String(figures.inserted))}`
    : "";
  // 已验证文献计数（refs/ 第一步）：同理，只有引用库非空的运行才多这一句
  const references = summarizeReferences(draft.references);
  const referenceNote = references
    ? `，${t("N 条已验证文献，正文引用 M 条").replace("N", String(references.total)).replace("M", String(references.cited))}`
    : "";

  const body = (): HTMLElement => {
    const host = el("div", "paper-audit-body");
    if (section.kind === "findings") {
      const list = el("ul", "paper-audit-findings");
      for (const finding of section.findings) {
        const item = el("li");
        const text = el("div");
        text.append(el("strong", "", `${finding.scope}：`));
        // 违规 token 原样成 chip（数值 / 「图 N」「表 N」/ 引用标记），用户可直接去正文里搜
        finding.numbers.forEach(token => text.append(paperAuditChip(token)));
        const reason = FINDING_KIND_REASONS[finding.kind];
        // 契约 enum 之外的 kind：按节点给的说明原样示人
        text.append(el("span", "paper-audit-reason", reason ? t(reason) : finding.detail || finding.kind));
        item.append(icon("warning-circle"), text);
        list.append(item);
      }
      host.append(el("h4", "", t("审计发现")), list);
    }

    host.append(el("h4", "", t("数字冻结清单")));
    if (rows.length === 0) {
      host.append(el("p", "paper-audit-empty", t("上游阶段没有可冻结的数字，正文数值只能引用材料中已有的数值")));
    } else {
      const table = el("table", "paper-audit-table");
      const thead = el("thead");
      const head = el("tr");
      for (const label of ["编号", "数值", "含义", "出处"]) head.append(el("th", "", t(label)));
      thead.append(head);
      const tbody = el("tbody");
      for (const row of rows) {
        const tr = el("tr");
        const value = el("td", "paper-audit-value");
        value.append(paperAuditChip(row.value));
        tr.append(
          el("td", "paper-audit-id", row.id),
          value,
          el("td", "", row.label),
          el("td", "paper-audit-source", `${t(row.stage)} · ${row.path}`),
        );
        tbody.append(tr);
      }
      table.append(thead, tbody);
      host.append(table);
    }

    if (figures) {
      // 真实图件清单：编号是正文「图 N」的唯一合法编号；未插入的图如实列出（人裁「有图没用」）
      host.append(el("h4", "", t("真实图件")));
      const table = el("table", "paper-audit-table paper-audit-figures");
      const thead = el("thead");
      const head = el("tr");
      for (const label of ["编号", "文件名", "出处", "说明", "状态"]) head.append(el("th", "", t(label)));
      thead.append(head);
      const tbody = el("tbody");
      for (const figure of draft.figures ?? []) {
        const tr = el("tr");
        const name = el("td", "paper-audit-value");
        name.append(paperAuditChip(figure.name));
        // 图题长短由模型决定（同一张表里常是一条三百字、其余一个字没有）：截三行、悬停看全文，行高才齐。
        // 截断挂在单元格内层的块上——line-clamp 直接加在 td 上会把行切在半行处。
        const caption = el("td");
        const captionText = el("div", "paper-audit-figure-caption", figure.caption || "—");
        if (figure.caption) captionText.title = figure.caption;
        caption.append(captionText);
        tr.append(
          el("td", "paper-audit-id", `${t("图")} ${figure.number}`),
          name,
          el("td", "paper-audit-source", t(FROZEN_STAGE_LABELS[figure.source_stage] ?? figure.source_stage)),
          caption,
          el("td", figure.inserted ? "paper-audit-figure-inserted" : "paper-audit-figure-unused",
            t(figure.inserted ? "已插入" : "未插入")),
        );
        tbody.append(tr);
      }
      table.append(thead, tbody);
      host.append(table);
    }

    if (references) {
      // 已验证引用库：编号是正文 [n] 与参考文献条目的唯一合法编号；未引用的条目如实列出
      host.append(el("h4", "", t("参考文献库")));
      const table = el("table", "paper-audit-table paper-audit-references");
      const thead = el("thead");
      const head = el("tr");
      for (const label of ["编号", "条目", "来源", "状态"]) head.append(el("th", "", t(label)));
      thead.append(head);
      const tbody = el("tbody");
      for (const row of referenceRows(draft.references ?? [])) {
        const tr = el("tr");
        const entry = el("td", "paper-audit-reference-entry");
        // 出处链接只放行 http(s)（referenceRows 已过滤）；条目正文原文放悬停，标题上屏
        if (row.url) {
          const link = el("a", "", row.title) as HTMLAnchorElement;
          link.href = row.url;
          link.target = "_blank";
          link.rel = "noopener noreferrer";
          entry.append(link);
        } else {
          entry.append(document.createTextNode(row.title));
        }
        entry.title = row.text;
        tr.append(
          el("td", "paper-audit-id", row.label),
          entry,
          el("td", "paper-audit-source", t(row.source)),
          el("td", row.cited ? "paper-audit-figure-inserted" : "paper-audit-figure-unused",
            t(row.cited ? "已引用" : "未引用")),
        );
        tbody.append(tr);
      }
      table.append(thead, tbody);
      host.append(table);
    }

    host.append(el("p", "paper-audit-note", t("口径：正文数值须来自冻结清单或输入材料（题面常数靠材料放行），一位数不计；引用的图须是本次运行产出的图件、引用的表须有带编号的表题；引用标记与参考文献须来自已验证的引用库。")));
    return host;
  };

  return {
    stamp: paperAuditStamp(draft),
    tone,
    iconName: tone === "warn" ? "warning-circle" : tone === "clean" ? "check-circle" : "list-numbers",
    findingCount: section.kind === "findings" ? section.findings.length : 0,
    verdict: `${rows.length} ${t("项冻结数字")}，${judgement}${figureNote}${referenceNote}`,
    body,
  };
}

/** 当前那枚工具栏按钮：每版审计都会换一枚新的，所以按选择器现取，不在闭包里攥着旧节点。 */
function paperAuditToggleNode(): HTMLElement | null {
  return document.querySelector<HTMLElement>(`[${PAPER_AUDIT_TOGGLE_ATTR}]`);
}

function openPaperAuditDialog(view: PaperAuditView): void {
  closePaperAuditDialog();
  const backdrop = el("div", `modal-backdrop ${PAPER_AUDIT_DIALOG_CLASS} is-${view.tone}`);
  backdrop.dataset.paperAuditStamp = view.stamp;
  backdrop.tabIndex = -1;

  const modal = el("section", "modal");
  modal.setAttribute("role", "dialog");
  modal.setAttribute("aria-modal", "true");
  modal.setAttribute("aria-label", t("终稿审计"));

  const close = el("button", "paper-audit-close");
  close.type = "button";
  close.title = t("关闭");
  close.setAttribute("aria-label", t("关闭"));
  close.append(icon("x"));
  const head = el("header", "paper-audit-head");
  head.append(icon(view.iconName), el("h2", "", t("终稿审计")), close);

  modal.append(head, el("p", "paper-audit-verdict", view.verdict), view.body());
  backdrop.append(modal);

  const dispose = (): void => {
    document.removeEventListener("omm:stage-shown", dispose);
    backdrop.remove();
    const toggle = paperAuditToggleNode();
    toggle?.setAttribute("aria-expanded", "false");
    toggle?.classList.remove("is-active");
    toggle?.focus();
  };
  close.addEventListener("click", dispose);
  backdrop.addEventListener("click", event => {
    if (event.target === backdrop) dispose();
  });
  backdrop.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    // legacy 外壳的全局 Esc 会直接摘掉任意 .modal-backdrop：自己先处理完（含焦点回归）再拦下
    event.stopPropagation();
    dispose();
  });
  // 软切换到别的阶段页时不留一张盖住新页面的弹框
  document.addEventListener("omm:stage-shown", dispose);

  document.body.append(backdrop);
  backdrop.focus({ preventScroll: true });
  const toggle = paperAuditToggleNode();
  toggle?.setAttribute("aria-expanded", "true");
  toggle?.classList.add("is-active");
}

function closePaperAuditDialog(): void {
  document.querySelector<HTMLElement>(`.${PAPER_AUDIT_DIALOG_CLASS}`)?.remove();
}

/** 弹框正开着时收到新一版审计：就地换结论与正文，不关它、也不动用户的滚动之外的状态。 */
function syncOpenPaperAuditDialog(view: PaperAuditView): void {
  const backdrop = document.querySelector<HTMLElement>(`.${PAPER_AUDIT_DIALOG_CLASS}`);
  if (!backdrop || backdrop.dataset.paperAuditStamp === view.stamp) return;
  backdrop.dataset.paperAuditStamp = view.stamp;
  backdrop.className = `modal-backdrop ${PAPER_AUDIT_DIALOG_CLASS} is-${view.tone}`;
  backdrop.querySelector(".paper-audit-head > i")?.replaceWith(icon(view.iconName));
  const verdict = backdrop.querySelector<HTMLElement>(".paper-audit-verdict");
  if (verdict) verdict.textContent = view.verdict;
  backdrop.querySelector(".paper-audit-body")?.replaceWith(view.body());
}

function renderPaperAudit(root: HTMLElement, draft: DocumentDraft): void {
  const toolbar = root.querySelector<HTMLElement>(".paper-editor-workspace article.paper-editor > .editor-toolbar");
  if (!toolbar) return;
  const existingToggle = toolbar.querySelector<HTMLElement>(`[${PAPER_AUDIT_TOGGLE_ATTR}]`);
  const view = describePaperAuditView(draft);
  if (!view) {
    // 旧运行 / 模拟节点没有审计字段：把上一份的入口与弹框一并摘掉
    existingToggle?.remove();
    closePaperAuditDialog();
    return;
  }
  if (existingToggle?.dataset.paperAuditStamp === view.stamp) return;

  const toggle = el("button", `paper-audit-toggle is-${view.tone}`);
  toggle.type = "button";
  toggle.dataset.paperAuditStamp = view.stamp;
  toggle.setAttribute(PAPER_AUDIT_TOGGLE_ATTR, "");
  toggle.setAttribute("aria-haspopup", "dialog");
  toggle.setAttribute("aria-expanded", "false");
  toggle.title = t("查看终稿审计");
  toggle.append(icon(view.iconName), el("span", "", t("终稿审计")));
  if (view.findingCount > 0) toggle.append(el("span", "paper-audit-count", String(view.findingCount)));
  toggle.addEventListener("click", () => openPaperAuditDialog(view));

  // 入口插在「检查」之前；工具栏没有行动区（非标准骨架）时退到工具栏末尾，不让审计无处可看
  const actions = toolbar.querySelector<HTMLElement>(".paper-editor-inline-actions");
  if (existingToggle) existingToggle.replaceWith(toggle);
  else if (actions) actions.prepend(toggle);
  else toolbar.append(toggle);
  syncOpenPaperAuditDialog(view);
}

// ── 最终成果页（DeliveryManifest → final-summary 面板） ─────────────────────

function summaryRow(label: string, content: string | HTMLElement): HTMLElement {
  const row = el("div", "summary-row");
  row.append(el("span", "", label));
  if (typeof content === "string") row.append(el("span", "", content));
  else row.append(content);
  return row;
}

const deliveryMetricLabels = new Map([
  ["cv_accuracy", "交叉验证准确率"], ["cv_baseline_accuracy", "基线准确率"],
  ["cv_accuracy_gain", "准确率提升"], ["cv_accuracy_se", "准确率标准误"],
  ["model_selected", "选用模型"], ["model_selection", "模型选择"],
  ["evaluation_protocol", "评估方案"], ["checks", "检查结果"],
]);

function deliveryMetrics(entries: [string, unknown][]): HTMLElement {
  const block = el("div", "delivery-metrics");
  const numeric = entries.filter(([, value]) => typeof value === "number" && Number.isFinite(value));
  const priority = ["cv_accuracy", "cv_baseline_accuracy", "cv_accuracy_gain"];
  const featured = [
    ...priority.flatMap(key => numeric.filter(([name]) => name === key)),
    ...numeric.filter(([key]) => !priority.includes(key)),
  ].slice(0, 3);
  if (featured.length) {
    const strip = el("dl", "delivery-metric-strip");
    for (const [key, raw] of featured) {
      const value = Number(raw);
      let display = Math.abs(value) > 0 && Math.abs(value) < 0.0001
        ? value.toExponential(2) : formatMetricValue(value);
      if (priority.includes(key)) {
        const percent = (value * 100).toLocaleString(currentLocale(), { maximumFractionDigits: 2 });
        display = key === "cv_accuracy_gain"
          ? (value > 0 ? "+" : "") + percent + " " + t("个百分点")
          : percent + "%";
      }
      const item = el("div");
      item.append(el("dt", "", t(deliveryMetricLabels.get(key) ?? key)), el("dd", "", display));
      strip.append(item);
    }
    block.append(strip);
  }

  const details = el("details", "delivery-metric-details");
  details.append(el("summary", "", t("全部指标") + " (" + entries.length + ")"));
  const list = el("dl", "delivery-metric-list");
  for (const [key, value] of entries) {
    const item = el("div");
    const data = el("dd");
    if (value !== null && typeof value === "object") {
      const nested = el("details");
      nested.append(el("summary", "", t("查看内容") + " (" + Object.keys(value).length + ")"),
        el("pre", "", JSON.stringify(value, null, 2)));
      data.append(nested);
    } else {
      data.textContent = value == null ? "—" : String(value);
    }
    item.append(el("dt", "", key), data);
    list.append(item);
  }
  details.append(list);
  block.append(details);
  return block;
}

function formatTimestamp(value: string): string {
  const ms = new Date(value).getTime();
  if (!Number.isFinite(ms)) return value;
  return new Date(ms).toLocaleString(currentLocale() === "en-US" ? "en-US" : "zh-CN");
}

/** 交付状态一句：状态 + 确认时间（有则带）。 */
function deliveryStatusText(view: DeliveryView): string {
  const label = t(view.statusLabel);
  return view.confirmedAt ? `${label} · ${formatTimestamp(view.confirmedAt)}` : label;
}

function renderCompletePanel(root: HTMLElement, manifest: DeliveryManifest): void {
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="final-summary"]');
  if (!panel || !shouldRender(panel, "complete", manifest.updated_at)) return;

  if (manifest.problem_title) {
    const name = panel.querySelector<HTMLElement>(".complete-project-name");
    if (name) name.textContent = manifest.problem_title;
  }

  const summary = panel.querySelector<HTMLElement>(".result-summary");
  if (!summary) return;
  const rows: HTMLElement[] = [];
  const metricEntries = Object.entries(manifest.key_metrics ?? {});
  if (metricEntries.length) {
    rows.push(summaryRow(t("关键指标"), deliveryMetrics(metricEntries)));
  }
  if (manifest.validation_verdict) {
    const verdict = VERDICT_COPY[manifest.validation_verdict]?.label ?? manifest.validation_verdict;
    rows.push(summaryRow(t("检验结论"), t(verdict)));
  }
  if (manifest.paper_citation) {
    const citation = el("span");
    citation.textContent = manifest.paper_citation.title
      + (manifest.paper_citation.keywords.length ? `（${manifest.paper_citation.keywords.join("；")}）` : "");
    rows.push(summaryRow(t("论文"), citation));
  }
  rows.push(summaryRow(t("产物数量"), `${manifest.artifacts.length}`));
  // 交付记录（DeliveryManifest 真实化）：有真实论文的运行才多这两行，模拟链 / 旧接口逐字不变
  const delivery = describeDelivery(manifest);
  if (delivery) {
    const status = el("span", `delivery-status is-${delivery.tone}`, deliveryStatusText(delivery));
    rows.push(summaryRow(t("交付状态"), status));
    rows.push(summaryRow(
      t("一致性检查"),
      `${delivery.summary.passed} / ${delivery.summary.total} ${t("项通过")}`,
    ));
  }
  if (rows.length) summary.replaceChildren(...rows);
}

// ── 成果页「交付记录」分页（DeliveryManifest.delivery + artifacts[].sha256 → 现有摘要槽位） ──
//
// 文件 + 哈希 + 一致性结果的正面：交付状态（G4 回放）、五项确定性检查逐条给依据、终稿审计计数、
// 文件计数与每个文件的登记哈希。全是契约里的事实，页面不下结论。.deliverables 文件表仍由
// 工作台控制器按产物 kind 填，这里只填 .complete-project-name 与 .result-summary。

const CHECK_LABELS: Record<string, string> = {
  paper_artifact_ready: "论文草稿产物可读且哈希对得上",
  audit_clean: "终稿审计 0 发现",
  figures_delivered: "已插入图件都有可下载产物",
  metrics_in_paper: "实验指标出现在论文里",
  validation_reported: "检验结论在场",
};

function renderDeliveryRecordPanel(root: HTMLElement, manifest: DeliveryManifest): void {
  const panel = root.querySelector<HTMLElement>('[data-workspace-panel="delivery-record"]');
  if (!panel) return;
  const delivery = describeDelivery(manifest);
  // 没有交付记录（模拟链 / 未到论文阶段 / 旧接口）：分页保持空态，不编一条记录
  if (!delivery || !shouldRender(panel, "delivery-record", manifest.updated_at)) return;

  if (manifest.problem_title) {
    const name = panel.querySelector<HTMLElement>(".complete-project-name");
    if (name) name.textContent = manifest.problem_title;
  }
  const summary = panel.querySelector<HTMLElement>(".result-summary");
  if (!summary) return;

  const status = el("span", `delivery-status is-${delivery.tone}`, deliveryStatusText(delivery));
  if (delivery.comment) status.append(el("span", "delivery-comment", `「${delivery.comment}」`));

  const checks = el("ul", "delivery-checks");
  for (const check of delivery.checks) {
    const item = el("li", check.passed ? "is-passed" : "is-failed");
    item.append(
      icon(check.passed ? "check-circle" : "warning-circle"),
      el("strong", "", t(CHECK_LABELS[check.id] ?? check.label)),
      el("span", "delivery-check-detail", check.detail),
    );
    checks.append(item);
  }
  const checksBlock = el("div");
  checksBlock.append(
    el("div", "", `${delivery.summary.passed} / ${delivery.summary.total} ${t("项通过")}`),
    checks,
  );

  const audit = delivery.audit;
  const auditText = audit
    ? `${audit.findings_total} ${t("处发现")}，${audit.frozen_numbers_total} ${t("项冻结数字")}，`
      + `${audit.figures_inserted} / ${audit.figures_total} ${t("张图件已插入")}，`
      + `${audit.references_cited} / ${audit.references_total} ${t("条文献已引用")}`
    : t("论文未做终稿审计");

  const files = el("div");
  files.append(el("div", "", `${delivery.files.total} ${t("个文件")}，${delivery.files.ready} ${t("个可下载")}，${delivery.files.hashed} ${t("个已登记 SHA-256")}`));
  const list = el("ul", "delivery-files");
  for (const row of delivery.rows) {
    const item = el("li", row.ready ? "" : "is-pending");
    item.append(el("span", "delivery-file-name", row.name), el("code", "delivery-file-hash", row.hash));
    list.append(item);
  }
  files.append(list);

  // 交付包：服务端把 manifest.json + SHA256SUMS + README（中英）+ 校验报告 + 全部可下载文件打成一个 zip
  // （逐文件哈希核验，对不上的不进包）。链接与产物下载走同一条 [data-artifact-download]
  // 拦截（同源整页导航）；成果页的「下载全部」按钮同时改指向这个包。
  const packageUrl = deliveryPackageUrl(manifest.run_id);
  const packageLink = el("a", "delivery-package-link", t("下载交付包（zip）"));
  packageLink.href = packageUrl;
  packageLink.dataset.artifactDownload = packageUrl;
  const packageRow = el("div", "delivery-package");
  packageRow.append(
    packageLink,
    el("span", "delivery-package-note", t("manifest.json + SHA256SUMS + README（中英）+ 校验报告 + 全部可下载文件，逐文件哈希已核验")),
  );
  files.append(packageRow);
  root.querySelectorAll<HTMLButtonElement>('[data-action="download-all"]').forEach(button => {
    button.dataset.deliveryPackageUrl = packageUrl;
    button.textContent = t("下载交付包");
  });

  summary.replaceChildren(
    summaryRow(t("交付状态"), status),
    summaryRow(t("一致性检查"), checksBlock),
    summaryRow(t("终稿审计"), auditText),
    summaryRow(t("文件"), files),
  );
}

// ── 入口 ─────────────────────────────────────────────────────────────────────

/** 把五类正文填进对应面板；契约为 null 的阶段保留空态骨架（不再回落演示内容）。 */
export function renderStageContent(root: HTMLElement, outputs: StageOutputsPayload): void {
  // 各阶段的真实图件先记账：论文分章直播时章节正文里的插图就能按它解析出图
  rememberFigures(root, outputs.dataset_profile?.cleaning?.figures);
  rememberFigures(root, outputs.experiment_summary?.figures);
  rememberFigures(root, outputs.document_draft?.figures);
  if (outputs.dataset_profile) renderDataPanel(root, outputs.dataset_profile);
  if (outputs.plan_proposal) renderModelPanel(root, outputs.plan_proposal);
  if (outputs.experiment_summary) {
    renderExperimentsPanel(root, outputs.experiment_summary);
    renderResultFigures(root, outputs.experiment_summary);
  }
  if (outputs.document_draft) {
    renderPaperAudit(root, outputs.document_draft);
    renderEditorPanel(root, outputs.document_draft);
    renderPaperPackagePanel(root, outputs.document_draft);
  } else {
    dropLeakedPaperDraft(root);
    // 论文阶段还没产出：编辑器里若有恢复的本机草稿（用户先写了），大纲同样按正文现状给
    syncPaperOutlineFromEditor(root);
  }
  if (outputs.delivery_manifest) {
    renderCompletePanel(root, outputs.delivery_manifest);
    renderDeliveryRecordPanel(root, outputs.delivery_manifest);
  }
  // G4 挂起时把定稿证据挂到审批卡上；不挂 / 已解决则摘掉
  renderApprovalEvidence(root, outputs);
}
