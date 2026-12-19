import { createFileIcon } from "../attachments/file-icon";
import { attachRowDetail, createStreamItem, formatElapsed, markActivity, wireExpandable, type ActivityKind } from "./stream-item";
import { artifactDownloadUrl } from "./paper-figures";
import { renderWebSources } from "./stream-item";
import type { WebSource } from "../tasks/conversation-log";
import { ACCEPT_ATTRIBUTE, describeFormat } from "../attachments/formats";
import { uploadSupplement } from "../attachments/upload";
import { TERMINAL_TASK_RUN_STATUSES, type ModelingWorkspaceView } from "@openmathmodel/contracts";
import { mountComposerAttachments } from "../attachments/composer-attachments";
import { invalidateMe } from "../auth/api";
import { currentLocale, t } from "../i18n/locale";
import { configureConversation, hydrateConversation } from "./agent-chat";
import { redirectToLogin } from "./auth-guard";
import {
  applyChosenOption,
  decisionHeading,
  REJECT_OPTION_ID,
  shouldOfferOptions,
  type ChosenApprovalOption,
} from "./approval-options";
import { notifyRunStatusChange } from "../notifications/desktop-notifications";
import { saveHistoryEnabled } from "../preferences/privacy-preferences";
import { forgetLastTask, rememberLastTask } from "../tasks/last-task-record";
import type { ScreenId } from "../types/screens";
import { renderMarkdown } from "../text/markdown";
import { typesetMath } from "../text/math-typeset";
import {
  modelingWorkspaceApi,
  WORKSPACE_EVENT_TYPES,
  WorkspaceApiError,
} from "./modeling-workspace-api";
import { hydrateRecentTasks } from "./recent-tasks";
import { appendPaperSection, preparePaperOutline, prepareStageTabs, renderStageContent } from "./stage-content";
import { hideTaskTodos, renderTaskTodos, type TaskTodoItem } from "./task-todo-panel";
import {
  openAttachmentsDialog,
  openTaskHeaderMenu,
  renderHeaderAttachments,
} from "./task-header-actions";
import { mountTaskStartFlow } from "./task-start-controller";
import {
  describeToolCall,
  modelCallKey,
  isQuietTool,
  paperProgressText,
  paperRewriteTitle,
  processGroupTitle,
  reviewText,
  subagentGroupTitle,
  subagentOutcome,
  thinkingStage,
  type SubagentRef,
  type TraceStep,
} from "./trace-rows";

const ACTIVE_RUN_KEY = "openmathmodel.activeRunId";
const ACTIVE_PROJECT_KEY = "openmathmodel.activeProjectId";
const RUN_ID_PATTERN = /^run_[0-9a-f]{32}$/;
const MODELING_SCREENS = new Set<ScreenId>([
  "running",
  "data",
  "model",
  "experiments",
  "editor",
  "complete",
]);
const ROUTE_BY_GO = {
  running: "/task/running",
  data: "/workspace/data",
  model: "/workspace/model-plan",
  experiments: "/workspace/experiments",
  editor: "/workspace/paper-editor",
  complete: "/task/complete",
} as const;
const STATUS_LABELS: Record<string, string> = {
  QUEUED: "排队中",
  RUNNING: "进行中",
  WAITING_APPROVAL: "待确认",
  PAUSED: "已暂停",
  COMPLETED: "已完成",
  FAILED: "执行失败",
  CANCELLED: "已取消",
};
/** 服务端在这些状态下会给 SSE 发 stream.end 收尾（routers/events.py 的 _TERMINAL）。 */
const TERMINAL_RUN_STATUSES = new Set<string>(TERMINAL_TASK_RUN_STATUSES);
let activeCleanup: (() => void) | undefined;

function activeRunId(): string | null {
  const params = new URL(window.location.href).searchParams;
  if (params.get("demo") === "1") return null;
  if (params.has("run_id")) {
    const queryRunId = params.get("run_id") ?? "";
    if (!RUN_ID_PATTERN.test(queryRunId)) return null;
    sessionStorage.setItem(ACTIVE_RUN_KEY, queryRunId);
    return queryRunId;
  }
  const saved = sessionStorage.getItem(ACTIVE_RUN_KEY);
  return saved && RUN_ID_PATTERN.test(saved) ? saved : null;
}

function runAwareUrl(path: string, runId: string, projectId?: string): string {
  const url = new URL(path, window.location.origin);
  url.searchParams.set("run_id", runId);
  if (projectId) url.searchParams.set("project_id", projectId);
  return `${url.pathname}${url.search}${url.hash}`;
}

function navigate(path: string, runId: string, projectId?: string): void {
  window.location.href = runAwareUrl(path, runId, projectId);
}

function replaceText(element: Element | null, value: string): void {
  if (element) element.textContent = value;
}

// ── AI 对话微动效（动效语言参考 aicss.dev 的 Streaming Text / To-do List 组件，
//    按产品黑灰白体系与现有 DOM 重写实现；全部尊重 prefers-reduced-motion）──

function prefersReducedMotion(): boolean {
  return window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false;
}

const streamingTexts = new WeakMap<HTMLElement, { text: string; timer?: number }>();

/** 打字机式文本更新：同一元素文本未变化时不动；变化时逐字浮现。 */
function setStreamingText(element: HTMLElement, text: string): void {
  const previous = streamingTexts.get(element);
  if (previous?.text === text) return;
  if (previous?.timer !== undefined) window.clearInterval(previous.timer);
  if (prefersReducedMotion() || text.length > 420) {
    element.textContent = text;
    streamingTexts.set(element, { text });
    return;
  }
  let shown = 0;
  element.textContent = "";
  const timer = window.setInterval(() => {
    shown += 3;
    element.textContent = text.slice(0, shown);
    if (shown >= text.length) {
      window.clearInterval(timer);
      streamingTexts.set(element, { text });
    }
  }, 12);
  streamingTexts.set(element, { text, timer });
}

function pageStatusForDisplay(
  view: ModelingWorkspaceView,
  page: ModelingWorkspaceView["pages"][number],
): ModelingWorkspaceView["pages"][number]["status"] {
  // 兼容尚未升级工作台投影的旧 API：排队态在界面上始终保持“待开始”。
  if (view.run_status === "QUEUED" && page.key === view.active_page && page.status === "RUNNING") {
    return "PENDING";
  }
  return page.status;
}

function parseIso(value: string | null | undefined): number | null {
  if (!value) return null;
  const ms = new Date(value).getTime();
  return Number.isNaN(ms) ? null : ms;
}

function renderStatus(root: HTMLElement, screen: ScreenId, view: ModelingWorkspaceView): void {
  root.dataset.runId = view.run_id;
  root.dataset.projectId = view.project_id;
  root.dataset.activeNode = view.active_node;
  root.dataset.activePage = view.active_page;
  root.dataset.runStatus = view.run_status;
  const viewedPage = view.pages.find(item => item.key === screen);
  root.dataset.stageStatus = viewedPage ? pageStatusForDisplay(view, viewedPage) : "PENDING";
  root.dataset.workspaceSource = "api";
  root.dataset.integrationState = "ready";
  sessionStorage.setItem(ACTIVE_RUN_KEY, view.run_id);
  sessionStorage.setItem(ACTIVE_PROJECT_KEY, view.project_id);
  // 每次真实渲染都刷新“最近使用的任务”，供「启动时恢复上次任务」下次开机读取；
  // 「保存任务历史」（数据与隐私）关闭时不留本机记录。
  if (saveHistoryEnabled()) rememberLastTask(view.run_id, view.project_id);

  root.querySelectorAll<HTMLElement>('[data-bind="project-name"], .focused-task-name span, .task-toolbar h2')
    .forEach(element => replaceText(element, view.project_name));
  // 状态徽标与首气泡在空态骨架里都是藏着的（没有真实运行就不摆「加载中…」
  // 和一个只剩「Agent」头像的空壳），拿到真实快照才放出。
  root.querySelectorAll<HTMLElement>(".run-status").forEach(element => {
    element.hidden = false;
    element.classList.toggle("complete", view.run_status === "COMPLETED");
    element.replaceChildren(Object.assign(document.createElement("b"), { ariaHidden: "true" }));
    element.append(` ${STATUS_LABELS[view.run_status] ?? view.run_status}`);
  });
  root.querySelectorAll<HTMLElement>(".chat-scroll .assistant-block:not(.follow-up-reply)")
    .forEach(block => { block.hidden = false; });

  const stagePane = root.querySelector<HTMLElement>(".focused-stage-pane, .modeling-stage-pane");
  if (stagePane) {
    stagePane.dataset.workspacePage = screen;
    stagePane.dataset.stageStatus = root.dataset.stageStatus;
  }
  view.pages.forEach(page => {
    root.querySelectorAll<HTMLElement>(`[data-workspace-page="${page.key}"], [data-focused-stage="${page.key}"]`)
      .forEach(element => { element.dataset.stageStatus = pageStatusForDisplay(view, page); });
  });
}

/** 用户在审批门里手选的那一项（ADR-0013 第 14 项）；null 表示沿用服务端预选。 */
let chosenApprovalOption: ChosenApprovalOption | null = null;

// Preview only. The existing confirmation action is the sole decision submission.
function previewPlanChoice(root: HTMLElement, choice: string): void {
  const plans = root.querySelectorAll<HTMLElement>("[data-stage-plan-id]");
  Array.from(plans).find(row => choice === "approve"
    ? row.dataset.stagePlanRecommended === "true"
    : choice === `adopt:${row.dataset.stagePlanId}`)?.click();
}

function withChosenOption(
  view: ModelingWorkspaceView,
  action: ModelingWorkspaceView["agent"]["action"],
): ModelingWorkspaceView["agent"]["action"] {
  return applyChosenOption(view.pending_approval, action, chosenApprovalOption);
}

function actionForScreen(
  screen: ScreenId,
  view: ModelingWorkspaceView,
): ModelingWorkspaceView["agent"]["action"] {
  if (screen !== view.active_page) {
    const activePage = view.pages.find(page => page.key === view.active_page);
    return {
      kind: "navigate",
      label: `前往${activePage?.label ?? "当前阶段"}`,
      target_route: view.suggested_route,
      approval_id: null,
      option_id: null,
    };
  }
  const currentRoute = ROUTE_BY_GO[screen as keyof typeof ROUTE_BY_GO];
  if (view.agent.action.kind === "navigate" && view.agent.action.target_route === currentRoute) {
    return {
      kind: "none",
      label: view.agent.state === "QUEUED" ? "等待任务开始" : "Agent 正在执行",
      target_route: null,
      approval_id: null,
      option_id: null,
    };
  }
  if (screen === "model" && view.agent.action.kind === "approve") {
    return withChosenOption(view, {
      ...view.agent.action,
      label: "确认 Agent 当前方案并继续",
    });
  }
  return withChosenOption(view, view.agent.action);
}

function agentSummaryForScreen(screen: ScreenId, view: ModelingWorkspaceView): string {
  if (screen === "model" && view.agent.action.kind === "approve") {
    return `${view.agent.summary} 右侧方案正文目前是演示模板，本次操作确认的是 Agent 当前后端方案。`;
  }
  return view.agent.summary;
}

/**
 * 思考/规划阶段：题意解析（问题分析页）真正完成之前都算规划中。此时执行
 * 计划面板只显示「正在思考并规划…」的思考态；首阶段落定（成功/失败）或
 * 后续阶段已启动时，说明计划已经产生，面板才揭示计划列表。
 * 运行离开 QUEUED/RUNNING（暂停、待审批、终态）时需要展示状态，同样揭示。
 *
 * 规划期单向：首阶段一旦落定过（事件流里见过失败 / 成功 / 审批门），「重试题意
 * 解析」把运行放回 RUNNING + 全 PENDING 也不再算规划中。否则每次重试首气泡都会
 * 被重新「解封」——新一次尝试的过程行写回页面顶端、摘要清空、执行计划面板退回
 * 思考态，用户在底部点了按钮却要翻到顶上看进度（2026-09-17 报障）。
 */
function isPlanningPhase(root: HTMLElement, view: ModelingWorkspaceView): boolean {
  if (streamState(root).firstStageSettled) return false;
  if (view.run_status === "QUEUED") return true;
  if (view.run_status !== "RUNNING") return false;
  return view.pages.every(page => (
    page.key === "running"
      ? page.status === "PENDING" || page.status === "RUNNING"
      : page.status === "PENDING"
  ));
}

// ── 活动流：思考/工具/叙述交替的细粒度过程（数据 = run.log 等领域事件） ────

const STAGE_OUTPUT_LABELS: Record<string, string> = {
  PROBLEM_ANALYSIS: "题意解析",
  DATA_PREPARATION: "数据准备",
  MODEL_PLANNING: "建模方案",
  EXPERIMENTING: "实验运行",
  VALIDATING: "结果验证",
  PAPER_WRITING: "论文撰写",
};

/** 阶段产出 → 可展开详情的纯文本（执行轨迹的「看到智能体做了什么」主体）。 */
function formatStageOutputs(node: string, outputs: Record<string, unknown>): string {
  const str = (value: unknown): string => (typeof value === "string" ? value.trim() : "");
  const list = (value: unknown): string[] =>
    Array.isArray(value) ? value.map(item => str(item)).filter(Boolean) : [];
  const section = (label: string, items: string[]): string =>
    items.length ? `${label}：\n${items.map(item => `- ${item}`).join("\n")}` : "";
  const parts: string[] = [];
  if (node === "PROBLEM_ANALYSIS") {
    if (str(outputs.title)) parts.push(`标题：${str(outputs.title)}`);
    if (str(outputs.problem_type)) parts.push(`问题类型：${str(outputs.problem_type)}`);
    parts.push(section("目标问题", list(outputs.objectives)));
    parts.push(section("约束条件", list(outputs.constraints)));
    parts.push(section("数据需求", list(outputs.data_requirements)));
    parts.push(section("关键假设", list(outputs.key_assumptions)));
    const questions = Array.isArray(outputs.subquestions) ? outputs.subquestions : [];
    parts.push(section(t("子问题"), questions.flatMap(question => {
      const text = str(question?.text);
      if (!text) return [];
      const dependencies = list(question.depends_on);
      return [`${[str(question.id), text].filter(Boolean).join(" · ")}${dependencies.length ? `（${t("依赖")} ${dependencies.join("、")}）` : ""}`];
    })));
    const outline = Array.isArray(outputs.plan_outline)
      ? (outputs.plan_outline as Array<Record<string, unknown>>)
        .map(item => str(item?.text)).filter(Boolean)
      : [];
    parts.push(section("执行计划", outline));
  } else if (node === "DATA_PREPARATION") {
    if (str(outputs.profile_summary)) parts.push(`数据画像：${str(outputs.profile_summary)}`);
    const datasets = Array.isArray(outputs.datasets)
      ? (outputs.datasets as Array<Record<string, unknown>>)
        .map(item => [str(item?.name), str(item?.source)].filter(Boolean).join("｜")).filter(Boolean)
      : [];
    parts.push(section("数据清单", datasets));
    parts.push(section("准备步骤", list(outputs.preparation_steps)));
    if (str(outputs.missing_value_strategy)) parts.push(`缺失值策略：${str(outputs.missing_value_strategy)}`);
    if (str(outputs.outlier_strategy)) parts.push(`异常值策略：${str(outputs.outlier_strategy)}`);
    parts.push(section("衍生变量", list(outputs.derived_features)));
  } else if (node === "MODEL_PLANNING") {
    const plans = Array.isArray(outputs.plans)
      ? (outputs.plans as Array<Record<string, unknown>>)
      : [];
    for (const plan of plans) {
      const head = `方案 ${str(plan?.id)}｜${str(plan?.name)}：${str(plan?.approach)}`;
      const steps = section("  步骤", list(plan?.steps));
      const risks = section("  风险", list(plan?.risks));
      parts.push([head, steps, risks].filter(Boolean).join("\n"));
    }
    if (str(outputs.recommended_plan_id)) parts.push(`推荐方案：${str(outputs.recommended_plan_id)}`);
    if (str(outputs.rationale)) parts.push(`推荐理由：${str(outputs.rationale)}`);
  } else if (node === "EXPERIMENTING") {
    if (str(outputs.approach_summary)) parts.push(`实现思路：${str(outputs.approach_summary)}`);
    const metrics = outputs.metrics && typeof outputs.metrics === "object"
      ? Object.entries(outputs.metrics as Record<string, unknown>).map(([key, value]) => `${key} = ${String(value)}`)
      : [];
    parts.push(section("核心指标", metrics));
    // stdout_tail 已由节点侧截到 2000 字（nodes._STDOUT_TAIL_CHARS），
    // 这里不再二次裁剪：展开详情就是给用户看完整尾部的地方
    const stdout = str(outputs.stdout_tail);
    if (stdout) parts.push(`运行输出（尾部）：\n${stdout}`);
  } else if (node === "VALIDATING") {
    if (str(outputs.verdict)) parts.push(`总体结论：${str(outputs.verdict)}`);
    const checks = Array.isArray(outputs.checks)
      ? (outputs.checks as Array<Record<string, unknown>>)
        .map(item => [str(item?.name), str(item?.result), str(item?.note)].filter(Boolean).join("｜")).filter(Boolean)
      : [];
    parts.push(section("逐项检查", checks));
    parts.push(section("主要风险", list(outputs.risks)));
    if (str(outputs.validation_summary)) parts.push(`检验结论：${str(outputs.validation_summary)}`);
    // 沙盒复跑的稳健性检查（G3 的判定依据）：数字来自检验脚本的标记行；
    // 没跑成/没跑时把原因如实列出，不让「未执行」看起来像「全过」
    const robustness = outputs.robustness && typeof outputs.robustness === "object"
      ? (outputs.robustness as Record<string, unknown>)
      : null;
    if (robustness && robustness.executed === true) {
      if (str(robustness.summary_text)) parts.push(`稳健性复跑：${str(robustness.summary_text)}`);
      const num = (value: unknown): string => (typeof value === "number" ? String(value) : str(value));
      const robustnessChecks = Array.isArray(robustness.checks)
        ? (robustness.checks as Array<Record<string, unknown>>)
          .map(item => [
            str(item?.name) || str(item?.id),
            item?.passed === true ? "通过" : "未通过",
            num(item?.value) ? `value ${num(item?.value)}｜阈值 ${num(item?.threshold) || "—"}` : "",
            str(item?.detail),
          ].filter(Boolean).join("｜")).filter(Boolean)
        : [];
      parts.push(section("逐项稳健性检查", robustnessChecks));
    } else if (robustness && str(robustness.reason)) {
      parts.push(`稳健性复跑：未执行——${str(robustness.reason)}`);
    }
  } else if (node === "PAPER_WRITING") {
    if (str(outputs.title)) parts.push(`标题：${str(outputs.title)}`);
    if (str(outputs.abstract)) parts.push(`摘要：${str(outputs.abstract)}`);
    const keywords = list(outputs.keywords);
    if (keywords.length) parts.push(`关键词：${keywords.join("；")}`);
    const sections = Array.isArray(outputs.sections)
      ? (outputs.sections as Array<Record<string, unknown>>)
        .map(item => str(item?.heading)).filter(Boolean)
      : [];
    parts.push(section("章节", sections));
  }
  return parts.filter(Boolean).join("\n\n");
}

interface PendingStreamRow {
  element: HTMLElement;
  sinceServerMs: number | null;
  /** 行标题原文（重试计数、落定时的后缀都以它为基底）。 */
  titleBase: string;
  /** 同一 key 的第几次尝试（模型调用失败自动重试时递增，行复用不堆叠）。 */
  /** 实时生成区（llm_delta 事件流入的可展开详情），首个增量到达时创建。 */
  livePre?: HTMLElement;
  /** 实时生成区的文本节点：打字机逐字往里追加（appendData 摊销 O(1)）。 */
  liveText?: Text;
  /** 还没打上屏的增量（服务端按秒批量下发，前端逐字匀速消化）。 */
  liveQueue?: string;
  liveTimer?: number;
}

interface AgentStreamState {
  host: HTMLElement | null;
  seen: Set<number>;
  /** 待落定的行（模型调用、等待确认等）：key → 行元素与状态 */
  pending: Map<string, PendingStreamRow>;
  /** 当前处理的是首连回放的历史事件（决定落点，见 resolveStreamHost）。 */
  replaying: boolean;
  /** 回放中的这条历史事件的服务端时间：按它决定落在哪一轮对话之后（historyTraceHost）。 */
  replayAtMs: number | null;
  /** 已受理的修订轮次（ADR-0013）：0 = 首轮；之后进入的阶段都属于第 N 轮修改的重做。 */
  revisionRound: number;
  /** 首阶段是否已经落定过（成功 / 失败 / 进审批门）。规划期只有一次：之后哪怕运行
   *  回到「RUNNING 且六个阶段全 PENDING」（重试题意解析），也不再算规划中——快照
   *  本身分不出「首次规划」与「第 N 次重试」，这一位由事件流（实时与首连回放）维护。 */
  firstStageSettled: boolean;
  /** 用户刚从主操作按钮发出动作：本次尝试的行到达时视口跟着走到底，直到用户自己
   *  动滚动条或本次尝试落定（见 armFollowTail）。 */
  followTail: boolean;
  /** 进行中的子代理会话组：spawn 与 result 之间到达的行都收进它（见 openSubagent）。 */
  subagent: SubagentGroup | null;
}

/** 子代理会话组（两级折叠的第一种组）：并行派发的一批（如三路方案提议人）共用一组，
 *  最后一个 result 到达才收束。 */
interface SubagentGroup {
  container: HTMLElement;
  body: HTMLElement;
  /** 组所在的活动流：落点换了（会话期间对话区多了新的一轮）就在新落点接续段。 */
  host: HTMLElement;
  spawns: SubagentRef[];
  open: number;
  failedLabel: string;
  durationMs: number;
}

const streamByRoot = new WeakMap<HTMLElement, AgentStreamState>();

function streamState(root: HTMLElement): AgentStreamState {
  let state = streamByRoot.get(root);
  if (!state) {
    state = {
      host: null,
      seen: new Set(),
      pending: new Map(),
      replaying: false,
      replayAtMs: null,
      revisionRound: 0,
      firstStageSettled: false,
      followTail: false,
      subagent: null,
    };
    streamByRoot.set(root, state);
  }
  return state;
}

/** 阶段行的轮次后缀：同一阶段在修订重做后会再出现一遍，不标轮次看起来像重复卡片
 *  （ADR-0013 第 16 项）。首轮不加后缀，既有文案逐字不变。 */
function revisionSuffix(state: AgentStreamState): string {
  return state.revisionRound > 0 ? `（第 ${state.revisionRound} 轮修改）` : "";
}

/** 计划是否已揭示：renderAgent 维护的 planPhase 到达 revealed，或事件流已经见过首阶段
 *  落定。后者是为了不依赖快照刷新的时机——SSE 帧先入活动流、快照 80ms 后才刷新，
 *  失败叙述到达时 planPhase 还停在上一状态；重试首阶段时快照又会把它放回 planning。 */
function planRevealed(root: HTMLElement): boolean {
  return root.dataset.planPhase === "revealed" || streamState(root).firstStageSettled;
}

/** 首条 Agent 消息是否已「封口」：开场分析结束且计划已揭示。封口后新的运行事件
 *  不再挤回首气泡，而是按时间顺序流向对话末尾（见 resolveStreamHost）。 */
function firstAssistantMessage(root: HTMLElement, scroll: HTMLElement): { block: HTMLElement | null; sealed: boolean } {
  const block = scroll.querySelector<HTMLElement>(".assistant-block:not(.follow-up-reply)");
  if (!block) return { block: null, sealed: false };
  const pending = block.dataset.openingState === "pending";
  return { block, sealed: !pending && planRevealed(root) };
}

/** 对话回复块里的运行步骤区：回复正文（与复制按钮）之后直接挂活动流，只建一次。
 *  对话即控制面（ADR-0018）之后，「继续」「用方案 B」这类话是由对话轮自己把运行推
 *  起来的：回复与随之而来的执行步骤是同一轮的两半，属于同一条 Agent 消息——不能在
 *  还在生成的回复下面再立一个带署名的新块，否则页面上两个「Agent」同时活着
 *  （2026-09-07 用户截图：上面「正在生成回复」、下面「收起执行步骤」各转各的）。
 *  步骤区上方不再摆「收起执行步骤」折叠头（2026-09-17 用户要求整体撤下）：步骤行
 *  本来就少、每行自带展开详情，多一层折叠只是噪音。 */
function replyRunTraceHost(replyBlock: HTMLElement): HTMLElement {
  const existing = replyBlock.querySelector<HTMLElement>(":scope > .agent-stream.run-trace");
  if (existing) return existing;
  const host = document.createElement("div");
  host.className = "agent-stream run-trace";
  replyBlock.append(host);
  return host;
}

/** 对话末尾的执行轨迹落点：
 *  - 尾部已是轨迹块 → 继续续写；
 *  - 尾部是对话回复块（生成中或已完成）→ 写进该回复块内部的运行步骤区
 *    （replyRunTraceHost），不另起署名块；
 *  - 尾部就是首条 Agent 消息（还没有任何对话）→ 返回 null，调用方续写在首气泡摘要
 *    下方的活动流里。此前这里会另起一个紧挨着首气泡的「Agent」轨迹块：两个相邻署名
 *    中间什么都没有，而刷新后的历史回放又把同一批行放回首气泡（早于全部追问的事件
 *    落首气泡），实时与重进两种形态对不上（2026-09-17 拍板合并）；
 *  - 尾部是用户消息等其它元素 → 另起一个与首条 Agent 消息同构的轨迹块
 *    （署名 + 活动流）。
 *  这些规则合起来保证执行过程与对话在页面上严格按发生顺序交替，且 Agent 不会
 *  连着出现两个署名。署名从所在对话面板里现成的 Agent 署名克隆（总览页是首气泡的，
 *  阶段页左栏是面板顶部的）。活动流同样标 .run-trace：它是「这个块承载过运行事件」
 *  的唯一标记，主操作按钮只跟这样的块（见 followConversationTail）。 */
function tailTraceHost(scroll: HTMLElement): HTMLElement | null {
  const tail = scroll.lastElementChild;
  if (tail instanceof HTMLElement) {
    if (tail.classList.contains("agent-activity-block")) {
      return tail.querySelector<HTMLElement>(".agent-stream");
    }
    if (tail.classList.contains("follow-up-reply")) return replyRunTraceHost(tail);
    if (tail.classList.contains("assistant-block")) return null;
  }
  const block = document.createElement("div");
  block.className = "assistant-block follow-up-reply agent-activity-block";
  const identity = scroll.closest<HTMLElement>(".chat-pane")?.querySelector<HTMLElement>(".assistant-id")
    ?? scroll.querySelector<HTMLElement>(".assistant-id");
  if (identity) block.append(identity.cloneNode(true));
  const host = document.createElement("div");
  host.className = "agent-stream run-trace";
  block.append(host);
  scroll.append(block);
  return host;
}

/** 首连回放的历史事件按发生时间落位：找最后一条发起时间不晚于该事件的对话轮
 *  （重建的用户气泡带 data-turn-at，服务端时间），事件写进它的回复块内部的运行
 *  步骤区——与这条事件当初实时到达时的落点完全一致。早于全部追问的事件（或页面
 *  上没有带时间戳的轮）返回 null，由调用方落回首气泡 / 摘要下方的活动流。
 *
 *  此前历史事件一律落回首气泡：用户在对话里说「重试」后切到别的阶段页再回来（整页
 *  导航），重试的新进度全在页面顶端，底部的对话看不到任何动静，得往上翻几屏才找到
 *  （2026-09-07 用户报障）。 */
function historyTraceHost(scroll: HTMLElement, atMs: number | null): HTMLElement | null {
  if (atMs === null) return null;
  let anchor: HTMLElement | null = null;
  for (const message of scroll.querySelectorAll<HTMLElement>(":scope > .user-message[data-turn-at]")) {
    const turnAt = parseIso(message.dataset.turnAt);
    if (turnAt === null) continue;
    if (turnAt > atMs) break; // 轮按发起时间升序重建，后面的只会更晚
    anchor = message;
  }
  const reply = anchor?.nextElementSibling;
  if (!(reply instanceof HTMLElement) || !reply.classList.contains("follow-up-reply")) return null;
  return replyRunTraceHost(reply);
}

/** 对话区：任务总览页是 .chat-scroll，五个阶段页的左栏是 .focused-agent-scroll。 */
function conversationScroll(root: HTMLElement): HTMLElement | null {
  return root.querySelector<HTMLElement>(".chat-scroll, .focused-agent-scroll");
}

interface PrimaryActionSlot {
  /** 真实运行的主操作按钮（总览页首气泡末尾的 .running-live-cta / 阶段页左栏的 .focused-stage-cta）。 */
  cta: HTMLElement;
  /** 按钮的老家：紧跟原位的隐藏占位，对话被清空时按钮退回这里，绝不随某个块一起消失。 */
  home: HTMLElement;
}

const primaryActionSlots = new WeakMap<HTMLElement, PrimaryActionSlot>();

function primaryActionSlot(root: HTMLElement): PrimaryActionSlot | null {
  const existing = primaryActionSlots.get(root);
  if (existing?.home.isConnected) return existing;
  const cta = [...root.querySelectorAll<HTMLElement>("[data-agent-cta]")]
    .find(element => !element.closest("[data-demo-only]"));
  if (!cta) return null;
  const home = document.createElement("span");
  home.hidden = true;
  home.dataset.agentCtaHome = "true";
  // 放在按钮之后而不是之前：renderApprovalOptions 靠 cta.previousElementSibling 找已有的
  // 选项列表，前面多一个占位会让它每次刷新都再建一份
  cta.insertAdjacentElement("afterend", home);
  const slot = { cta, home };
  primaryActionSlots.set(root, slot);
  return slot;
}

/** 对话里承载过运行事件的 Agent 块：回复块内部的运行步骤区（replyRunTraceHost）与
 *  对话尾部的执行轨迹块（tailTraceHost）都带 `.agent-stream.run-trace`。普通一问一答的
 *  回复块（只有正文，或只有回复自身的 .reply-trace 过程区）不算——它们与运行状态无关。 */
function runTraceBlocks(scroll: HTMLElement): HTMLElement[] {
  return [...scroll.querySelectorAll<HTMLElement>(":scope > .assistant-block.follow-up-reply")]
    .filter(block => block.querySelector(":scope > .agent-stream.run-trace") !== null);
}

/** 主操作按钮跟着运行事件走，而不是跟着对话尾部走。
 *
 *  2026-09-07 的版本把按钮搬到对话里最后一条 Agent 消息的末尾：用户随后报障——按钮总在
 *  最底下，问一句「为什么失败」之类与运行无关的话，回复下面也顶着一颗「重试当前阶段」
 *  （2026-09-17）。现在只跟**承载过运行事件的块**：对话里最后一个 `.run-trace` 所在的
 *  Agent 块（阶段失败 / 等待确认的叙述就写在那里）存在时，把审批选项列表与按钮一起搬到
 *  它的末尾，「重试当前阶段」紧挨着「「X」阶段失败。」出现；之后的普通对话不再带走它。
 *  没有这样的块（运行事件都在首气泡 / 摘要下方）时按钮留在原位。搬的是按钮本体：文案、
 *  禁用态、点击处理与幂等 token 全部沿用，两个地方不会分叉。演示夹具的 CTA 不动。 */
function followConversationTail(root: HTMLElement): void {
  const scroll = conversationScroll(root);
  if (!scroll) return;
  const slot = primaryActionSlot(root);
  if (!slot) return;
  const { cta, home } = slot;
  const previous = cta.previousElementSibling;
  const options = previous instanceof HTMLElement && previous.dataset.approvalOptions !== undefined
    ? previous
    : null;
  const evidence = options?.previousElementSibling;
  const movable = options ? (evidence?.hasAttribute("data-approval-evidence") ? [evidence, options, cta] : [options, cta]) : [cta];
  const blocks = runTraceBlocks(scroll);
  const tail = blocks[blocks.length - 1];
  if (!tail) {
    if (home.previousElementSibling !== cta) home.before(...movable);
    return;
  }
  if (tail.lastElementChild !== cta) tail.append(...movable);
}

/** 实时事件是否该排到对话末尾（而不是摘要下方的固定活动流）。
 *  - 总览页：首条 Agent 消息封口之后（开场分析结束、计划已揭示）；
 *  - 阶段页左栏没有首气泡与开场分析：计划揭示且**已经有对话**时才排到末尾——没有
 *    对话时保持「摘要 → 步骤 → 主操作」的固定形态，不为一条步骤另立署名块。 */
function liveEventsFlowToTail(root: HTMLElement, scroll: HTMLElement): boolean {
  if (scroll.classList.contains("chat-scroll")) {
    const { block, sealed } = firstAssistantMessage(root, scroll);
    return block !== null && sealed;
  }
  const tail = scroll.lastElementChild;
  return planRevealed(root)
    && tail instanceof HTMLElement
    && (tail.classList.contains("user-message") || tail.classList.contains("follow-up-reply"));
}

/** 解析本条过程行的落点：
 *  - 首条消息未封口（或阶段页还没有对话）：锚定在摘要之后——开场分析结束前
 *    保持隐藏，揭示时与计划一起放行（先思考 → 再计划 → 后过程）；
 *  - 实时事件：写入对话末尾的执行轨迹块，与后续对话按时间交替；没有对话时
 *    （tailTraceHost 返回 null）同样续写在首气泡摘要下方的活动流里；
 *  - 首连回放的历史事件：按发生时间落到对应对话轮的回复块之后（historyTraceHost），
 *    早于全部追问的仍落回首气泡——重进任务时页面与当初实时看到的一模一样。 */
function resolveStreamHost(root: HTMLElement, state: AgentStreamState): HTMLElement | null {
  const scroll = conversationScroll(root);
  if (scroll) {
    if (state.replaying) {
      const host = historyTraceHost(scroll, state.replayAtMs);
      if (host) return host;
    } else if (liveEventsFlowToTail(root, scroll)) {
      const host = tailTraceHost(scroll);
      if (host) return host;
    }
  }
  if (state.host?.isConnected) return state.host;
  const anchor = root.querySelector<HTMLElement>("[data-agent-summary]");
  if (!anchor) return null;
  const host = document.createElement("div");
  host.className = "agent-stream";
  // 开场分析尚未落定时不显示过程行：renderAgent 在揭示时统一放行
  if (anchor.closest<HTMLElement>(".assistant-block")?.dataset.openingState === "pending") {
    host.hidden = true;
  }
  anchor.insertAdjacentElement("afterend", host);
  state.host = host;
  return host;
}

/** 追加过程行之后视口要不要跟到底：用户本来就停在底部附近（120px 内）时跟随；
 *  刚从主操作按钮发出动作（followTail）时无条件跟随——按钮可能停在页面中段
 *  （失败块之后又聊过几句），新一次尝试的行落在更下面的对话末尾，不跟过去用户
 *  就只看到按钮消失、什么都没发生。 */
function shouldStickToTail(root: HTMLElement, scroll: HTMLElement | null): boolean {
  if (!scroll) return false;
  if (streamState(root).followTail) return true;
  return scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 120;
}

const FOLLOW_USER_SCROLL_EVENTS = ["wheel", "touchstart", "pointerdown"] as const;

/** 主操作按钮的动作被服务端受理后：视口跟着本次尝试走。先把对话末尾滚进视野
 *  （按钮可能在页面中段），之后每条新行到达都吸底，直到用户自己动滚动条或本次
 *  尝试落定（disarmFollowTail）。 */
function armFollowTail(root: HTMLElement): void {
  const state = streamState(root);
  const scroll = conversationScroll(root);
  if (!scroll) return;
  state.followTail = true;
  const release = (): void => {
    state.followTail = false;
    FOLLOW_USER_SCROLL_EVENTS.forEach(type => scroll.removeEventListener(type, release));
  };
  FOLLOW_USER_SCROLL_EVENTS.forEach(type => scroll.addEventListener(type, release, { passive: true }));
  const reduce = document.documentElement.dataset.reduceMotion === "on"
    || (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false);
  scroll.scrollTo({ top: scroll.scrollHeight, behavior: reduce ? "auto" : "smooth" });
}

/** 本次尝试落定（失败 / 进审批门 / 完成）：最后一条行与重新出现的按钮已经在视野里，
 *  之后的行（下一次尝试）不再自动带走用户的视口。 */
function disarmFollowTail(root: HTMLElement): void {
  streamState(root).followTail = false;
}

/** 把节点放进活动流里的某个容器（活动流本身或组的折叠体）：入场动画、主操作按钮归位、
 *  吸底跟随与直接追加到活动流同一套。 */
function placeInStream(root: HTMLElement, container: HTMLElement, node: HTMLElement): void {
  const state = streamState(root);
  const scroll = root.querySelector<HTMLElement>(".chat-scroll, .focused-agent-scroll");
  const stick = shouldStickToTail(root, scroll);
  // 首连回放的历史行不重播入场动画：重进任务时执行轨迹应当「本来就在」，
  // 而不是一条条动画重演；只有实时新事件才浮现入场。
  if (!state.replaying) node.classList.add("stream-in");
  container.append(node);
  // 步骤区可能刚在尾部回复块里新建（replyRunTraceHost 追加在块末）：主操作按钮要重新压到最后
  followConversationTail(root);
  if (stick && scroll) scroll.scrollTop = scroll.scrollHeight;
}

/** 追加一行：子代理会话进行中收进会话组（会话期间发生的事按时间留在会话里），否则落活动流。 */
function streamAppend(root: HTMLElement, node: HTMLElement): void {
  const state = streamState(root);
  const host = resolveStreamHost(root, state);
  if (!host) return;
  const body = subagentBody(root, state, host);
  placeInStream(root, body ?? host, node);
  if (body && state.subagent) refreshActivityGroup(state.subagent.container);
}

function streamNarration(root: HTMLElement, text: string): void {
  const paragraph = document.createElement("p");
  paragraph.className = "stream-narration";
  paragraph.textContent = text;
  streamAppend(root, paragraph);
}

/** 模型调工具前对这一步的一句说明：作为 agent 旁白夹在组内的过程行之间，组行下方显示最新一句。 */
function streamAgentNote(root: HTMLElement, text: string, promptId: string): void {
  const paragraph = document.createElement("p");
  paragraph.className = "stream-agent-note";
  paragraph.textContent = text;
  appendProcess(root, paragraph, { step: "note", promptId });
}

/** 审稿结论：加粗的一句结论 + 审稿人的总结原话，直接可读、不折叠。 */
function streamReview(root: HTMLElement, review: { heading: string; summary: string }): void {
  const block = document.createElement("div");
  block.className = "analysis-copy stream-note stream-review";
  const lead = document.createElement("p");
  const strong = document.createElement("strong");
  strong.textContent = review.heading;
  lead.append(strong);
  block.append(lead);
  if (review.summary) {
    const body = document.createElement("div");
    body.innerHTML = renderMarkdown(review.summary);
    block.append(body);
    typesetMath(block);
  }
  streamAppend(root, block);
}

// ── 两级折叠：子代理会话组与连续过程行组 ─────────────────────────────────────

interface ProcessMeta {
  step: TraceStep;
  promptId?: string;
  elapsedMs?: number;
}

/** 组容器：组行（图标 · 标题 · 用时 · 折叠箭头）、组里最新一句 agent 旁白、折叠体。
 *  沿用「写入产物文件 ×N」的 .stream-group 结构，默认收起。 */
function createActivityGroup(kind: "process" | "subagent", icon: string, title: string): HTMLElement {
  const container = document.createElement("div");
  container.className = "stream-item stream-group stream-activity";
  container.dataset.activity = kind;
  container.innerHTML = `
    <div class="stream-row is-expandable" role="button" tabindex="0" aria-expanded="false">
      <i class="ph ph-${icon}" aria-hidden="true"></i>
      <span class="stream-title"><span class="stream-activity-title"></span></span>
      <time class="stream-elapsed"></time>
      <i class="ph ph-caret-down stream-chevron" aria-hidden="true"></i>
    </div>
    <p class="stream-activity-note" hidden></p>
    <div class="stream-group-body" hidden></div>`;
  setActivityTitle(container, title);
  markActivity(container, "执行");
  wireExpandable(
    container.querySelector<HTMLElement>(":scope > .stream-row")!,
    container.querySelector<HTMLElement>(":scope > .stream-group-body")!,
  );
  return container;
}

function activityBody(group: HTMLElement): HTMLElement {
  return group.querySelector<HTMLElement>(":scope > .stream-group-body")!;
}

function setActivityTitle(group: HTMLElement, title: string): void {
  const node = group.querySelector<HTMLElement>(":scope > .stream-row .stream-activity-title");
  if (node) node.textContent = title;
}

/** 组行随组内变化刷新：过程组的标题与累计用时、进行中的标题扫光。 */
function refreshActivityGroup(group: HTMLElement): void {
  if (group.dataset.activity === "process") {
    const rows = [...activityBody(group).children].filter((node): node is HTMLElement => node instanceof HTMLElement);
    const steps = rows.map(row => row.dataset.traceStep).filter(Boolean) as TraceStep[];
    markActivity(group, steps.every(step => step === "think") ? "思考"
      : steps.every(step => ["read", "list", "probe", "search"].includes(step)) ? "查证" : "执行");
    setActivityTitle(group, processGroupTitle(rows.map(row => row.dataset.promptId ?? ""), steps));
    const total = rows.reduce((sum, row) => sum + (Number(row.dataset.elapsedMs) || 0), 0);
    const time = group.querySelector<HTMLElement>(":scope > .stream-row > .stream-elapsed");
    if (time) time.textContent = total > 0 ? formatElapsed(total) : "";
  }
  const active = group.dataset.open === "true"
    || activityBody(group).querySelector(":scope > .stream-item.is-waiting") !== null;
  group.querySelector(":scope > .stream-row .stream-activity-title")?.classList.toggle("thinking-shimmer", active);
}

function refreshGroupOf(group: HTMLElement | null): void {
  if (group?.isConnected) refreshActivityGroup(group);
}

function containingGroup(node: HTMLElement): HTMLElement | null {
  return node.parentElement?.closest<HTMLElement>(".stream-activity") ?? null;
}

/** 组行下方那一行显示组里最新一句 agent 旁白：收起时也能看到它此刻在想什么。 */
function showLatestNote(group: HTMLElement, item: HTMLElement): void {
  if (item.dataset.traceStep !== "note") return;
  const line = group.querySelector<HTMLElement>(":scope > .stream-activity-note");
  if (!line) return;
  line.textContent = item.textContent ?? "";
  line.hidden = false;
}

/** 过程行（思考 / 工具 / 旁白）的落点：子代理会话中收进会话组；否则与紧挨着的上一条过程行
 *  归成一组——第二条到达时把上一条一起收进新组（只有一条时套组反而多一层），被叙述、阶段
 *  产出、审稿结论等关键节点隔断就另起一组。 */
function appendProcess(root: HTMLElement, item: HTMLElement, meta: ProcessMeta): void {
  item.dataset.traceStep = meta.step;
  if (meta.promptId) item.dataset.promptId = meta.promptId;
  if (meta.elapsedMs) item.dataset.elapsedMs = String(meta.elapsedMs);
  const state = streamState(root);
  const host = resolveStreamHost(root, state);
  if (!host) return;
  const sessionBody = subagentBody(root, state, host);
  if (sessionBody && state.subagent) {
    placeInStream(root, sessionBody, item);
    showLatestNote(state.subagent.container, item);
    refreshActivityGroup(state.subagent.container);
    return;
  }
  const tail = host.lastElementChild instanceof HTMLElement ? host.lastElementChild : null;
  let group = tail?.dataset.activity === "process" ? tail : null;
  if (!group && tail?.dataset.traceStep) {
    group = createActivityGroup("process", "list-checks", "");
    if (!state.replaying) group.classList.add("stream-in");
    tail.before(group);
    activityBody(group).append(tail);
    showLatestNote(group, tail);
  }
  if (!group) {
    placeInStream(root, host, item);
    return;
  }
  placeInStream(root, activityBody(group), item);
  showLatestNote(group, item);
  refreshActivityGroup(group);
}

function startGroupClock(group: HTMLElement, sinceMs: number | null): void {
  group.dataset.open = "true";
  const time = group.querySelector<HTMLElement>(":scope > .stream-row > .stream-elapsed");
  if (!time) return;
  // 与等待行同规则：锚定服务端时间，刷新重进时接着真实起点走秒
  const since = Math.min(sinceMs ?? Date.now(), Date.now());
  time.dataset.elapsedSince = String(since);
  time.textContent = formatElapsed(Date.now() - since);
}

function stopGroupClock(group: HTMLElement, durationMs: number): void {
  delete group.dataset.open;
  const time = group.querySelector<HTMLElement>(":scope > .stream-row > .stream-elapsed");
  if (!time) return;
  delete time.dataset.elapsedSince;
  if (durationMs > 0) time.textContent = formatElapsed(durationMs);
}

/** 子代理派发：开一个会话组，或并入同一落点上正在进行的那批并行派发。 */
function openSubagent(root: HTMLElement, state: AgentStreamState, ref: SubagentRef, eventMs: number | null): void {
  const host = resolveStreamHost(root, state);
  if (!host) return;
  const current = state.subagent;
  if (current && current.container.isConnected && current.host === host) {
    current.spawns.push(ref);
    current.open += 1;
    setActivityTitle(current.container, subagentGroupTitle(current.spawns));
    refreshActivityGroup(current.container);
    return;
  }
  const group = createActivityGroup("subagent", "robot", subagentGroupTitle([ref]));
  startGroupClock(group, eventMs);
  placeInStream(root, host, group);
  state.subagent = {
    container: group,
    body: activityBody(group),
    host,
    spawns: [ref],
    open: 1,
    failedLabel: "",
    durationMs: 0,
  };
  refreshActivityGroup(group);
}

/** 会话中到达的行该落进哪个折叠体。会话期间落点换了（对话区多了新的一轮）就在新落点接一个
 *  续段组，行与对话仍按发生顺序交替。 */
function subagentBody(root: HTMLElement, state: AgentStreamState, host: HTMLElement): HTMLElement | null {
  const current = state.subagent;
  if (!current) return null;
  if (!current.container.isConnected) {
    state.subagent = null;
    return null;
  }
  if (current.host === host) return current.body;
  const since = Number(current.container.querySelector<HTMLElement>(":scope > .stream-row > .stream-elapsed")
    ?.dataset.elapsedSince);
  const previous = current.container;
  stopGroupClock(previous, 0);
  refreshActivityGroup(previous);
  const group = createActivityGroup("subagent", "robot", `${subagentGroupTitle(current.spawns)}（续）`);
  startGroupClock(group, Number.isFinite(since) ? since : null);
  placeInStream(root, host, group);
  Object.assign(current, { container: group, body: activityBody(group), host });
  return current.body;
}

/** 子代理收束：result 到达（并行的一批等最后一个），或阶段失败 / 进程重启把会话打断
 *  （interrupted 为标题后缀）；阶段正常推进时传空串，只收组不标失败。 */
function closeSubagent(state: AgentStreamState, result: Record<string, unknown> | null, interrupted = ""): void {
  const current = state.subagent;
  if (!current) return;
  if (result) {
    const outcome = subagentOutcome(String(result.envelope_status ?? ""));
    if (outcome.failed && !current.failedLabel) current.failedLabel = outcome.label || "未完成";
    current.durationMs = Math.max(current.durationMs, Number(result.duration_ms) || 0);
    current.open -= 1;
    if (current.open > 0) return;
  } else if (interrupted) {
    current.failedLabel = interrupted;
  }
  state.subagent = null;
  const group = current.container;
  stopGroupClock(group, current.durationMs);
  if (current.failedLabel) {
    const icon = group.querySelector<HTMLElement>(":scope > .stream-row > i");
    if (icon) icon.className = "ph-fill ph-warning-circle";
    setActivityTitle(group, `${subagentGroupTitle(current.spawns)}（${current.failedLabel}）`);
  }
  refreshGroupOf(group);
}

/** 从失败 / 暂停 / 审批门回到 RUNNING 的迁移：重试、恢复、确认——都说明首阶段早已落定过。 */
const RESUMED_FROM_STATUSES = new Set(["FAILED", "PAUSED", "WAITING_APPROVAL", "COMPLETED"]);

/** 哪些事件说明首阶段已经落定过（规划期结束，且不可逆）：任何步骤的成功 / 失败、
 *  任何审批门、运行离开 QUEUED/RUNNING，以及从失败 / 暂停 / 审批回到 RUNNING。
 *  实时与首连回放走同一判据，刷新重进时也能从历史里得出同样的结论。 */
function markFirstStageSettled(type: string, payload: Record<string, unknown>): boolean {
  if (type === "step.succeeded" || type === "step.failed" || type === "approval.requested") return true;
  if (type !== "run.status_changed") return false;
  const to = String(payload.to ?? "");
  if (to !== "QUEUED" && to !== "RUNNING") return true;
  return to === "RUNNING" && RESUMED_FROM_STATUSES.has(String(payload.from ?? ""));
}

/** 只对确定命中的瞬态失败给一句「怎么办」；其余类别的归类是保守兜底（没命中规则一律
 *  CODE_DEFECT），拿它下结论会误导排查方向，原因文案本身已经说了该做什么。 */
const FAILURE_CLASS_HINTS: Record<string, string> = {
  TRANSIENT: "多为模型接口或网络的瞬态问题，直接重试通常能过。",
};

/** 阶段失败：叙述行 + 直接可见的原因段落（不折叠——这是此刻最要紧的一句话），
 *  主操作按钮随即跟到它下面（followConversationTail），「原因 + 动作」在同一处。
 *  原因来自事件 payload（run.status_changed 的 message / failure_class，服务端在
 *  RUN_FAILED 时随迁移一并下发），所以刷新重进时按历史原样重建。 */
function streamFailure(root: HTMLElement, reason: string, payload: Record<string, unknown>): void {
  streamNarration(root, `${reason}。`);
  const message = typeof payload.message === "string" ? payload.message.trim() : "";
  if (!message) return;
  const note = document.createElement("div");
  note.className = "analysis-copy stream-note stream-failure";
  note.dataset.activityKind = "待处理";
  const body = document.createElement("p");
  body.className = "stream-failure-message";
  body.textContent = message;
  note.append(body);
  const hint = FAILURE_CLASS_HINTS[String(payload.failure_class ?? "")];
  if (hint) {
    const tip = document.createElement("p");
    tip.className = "stream-failure-hint";
    tip.textContent = t(hint);
    note.append(tip);
  }
  streamAppend(root, note);
}

function streamMissingMaterials(root: HTMLElement, missing: string[]): void {
  const note = document.createElement("div");
  note.className = "analysis-copy stream-note";
  note.dataset.activityKind = "待处理";
  for (const message of missing) {
    const paragraph = document.createElement("p");
    paragraph.textContent = message;
    note.append(paragraph);
  }
  const input = document.createElement("input");
  input.type = "file";
  input.accept = ACCEPT_ATTRIBUTE;
  input.hidden = true;
  const button = document.createElement("button");
  button.type = "button";
  button.className = "material-supplement";
  button.textContent = t("补充附件");
  const status = document.createElement("span");
  status.setAttribute("role", "status");
  button.onclick = () => input.click();
  input.onchange = async () => {
    const file = input.files?.[0];
    if (!file || !root.dataset.runId || !root.dataset.projectId) return;
    button.disabled = true;
    status.textContent = t("正在上传…");
    try {
      await uploadSupplement(file, root.dataset.projectId, root.dataset.runId);
      status.textContent = `${t("已补充附件")} · ${file.name}`;
    } catch (error) {
      status.textContent = error instanceof Error ? error.message : t("上传失败");
    } finally {
      input.value = "";
      button.disabled = false;
    }
  };
  const actions = document.createElement("div");
  actions.className = "stream-cta";
  actions.append(button, status, input);
  note.append(actions);
  streamAppend(root, note);
}

interface StreamRowOptions {
  activity?: ActivityKind;
  webSources?: WebSource[];
  artifactId?: string;
  key?: string;
  icon: string;
  title: string;
  elapsedMs?: number;
  /** 等待中的行：服务端开始时间（落定时求差），并实时走秒 */
  waitingSinceMs?: number | null;
  detail?: string;
  mono?: boolean;
  /** 同类行归组（用户要求：大批同类行平铺难看）：连续同组行折进一个
   *  可展开的组行，组标题计数递增；被其他行隔断则另起新组，时序不乱。 */
  group?: StreamRowGroup;
  /** 过程行（思考 / 工具调用）：按两级折叠落位（见 appendProcess）。 */
  process?: ProcessMeta;
}

interface StreamRowGroup {
  key: string;
  title: string;
  icon: string;
}

/** 归组落行：尾部已是同组容器则续写；尾部是同组散行则升格成组容器
 *  （首条同类行保持散行——只有一条时套组反而多一层）；否则按散行落下。 */
function appendGrouped(root: HTMLElement, item: HTMLElement, group: StreamRowGroup): void {
  const state = streamState(root);
  const host = resolveStreamHost(root, state);
  if (!host) return;
  const parent = subagentBody(root, state, host) ?? host;
  const tail = parent.lastElementChild instanceof HTMLElement ? parent.lastElementChild : null;
  let body = tail?.classList.contains("stream-group") && tail.dataset.groupKey === group.key
    ? tail.querySelector<HTMLElement>(".stream-group-body")
    : null;
  if (!body && tail?.classList.contains("stream-item") && tail.dataset.groupKey === group.key) {
    const container = document.createElement("div");
    container.className = "stream-item stream-group";
    container.dataset.groupKey = group.key;
    container.innerHTML = `
      <div class="stream-row is-expandable" role="button" tabindex="0" aria-expanded="false">
        <i class="ph ph-${group.icon}" aria-hidden="true"></i>
        <span class="stream-title"><span></span><span class="stream-group-count"></span></span>
        <i class="ph ph-caret-down stream-chevron" aria-hidden="true"></i>
      </div>
      <div class="stream-group-body" hidden></div>`;
    container.querySelector<HTMLElement>(".stream-title > span")!.textContent = group.title;
    markActivity(container, group.key === "supplements" ? "查证" : "产出");
    const groupBody = container.querySelector<HTMLElement>(".stream-group-body")!;
    wireExpandable(container.querySelector<HTMLElement>(".stream-row")!, groupBody);
    if (!state.replaying) container.classList.add("stream-in");
    parent.append(container);
    groupBody.append(tail); // 把先落下的散行收编进组，保持发生顺序
    body = groupBody;
  }
  if (!body) {
    item.dataset.groupKey = group.key;
    streamAppend(root, item);
    return;
  }
  const scroll = root.querySelector<HTMLElement>(".chat-scroll, .focused-agent-scroll");
  const stick = shouldStickToTail(root, scroll);
  body.append(item);
  const badge = body.parentElement?.querySelector<HTMLElement>(".stream-group-count");
  if (badge) badge.textContent = `×${body.children.length}`;
  followConversationTail(root);
  if (stick && scroll) scroll.scrollTop = scroll.scrollHeight;
}

// ── 实时生成区的打字机：服务端按秒批量下发增量，前端逐字匀速上屏 ────────────

const LIVE_TYPE_TICK_MS = 24;

function stopLiveTyping(entry: PendingStreamRow): void {
  if (entry.liveTimer !== undefined) {
    window.clearInterval(entry.liveTimer);
    entry.liveTimer = undefined;
  }
}

/** 把积压的增量一次性全部上屏（落定、行复用重置前调用）。 */
function flushLiveTyping(entry: PendingStreamRow): void {
  stopLiveTyping(entry);
  if (entry.liveText && entry.liveQueue) {
    entry.liveText.appendData(entry.liveQueue);
    entry.liveQueue = "";
  }
}

function liveTypeTick(entry: PendingStreamRow): void {
  if (!entry.liveText || !entry.liveQueue) {
    stopLiveTyping(entry);
    return;
  }
  // 逐字输出；积压过大时按比例加速追赶（约 1.2 秒内消化完当前积压），
  // 视觉上仍是打字节奏而不是整段闪现。
  const take = Math.max(1, Math.round(entry.liveQueue.length / 50));
  entry.liveText.appendData(entry.liveQueue.slice(0, take));
  entry.liveQueue = entry.liveQueue.slice(take);
  const detail = entry.livePre?.parentElement;
  if (entry.livePre && detail instanceof HTMLElement && !detail.hidden) {
    entry.livePre.scrollTop = entry.livePre.scrollHeight;
  }
  if (!entry.liveQueue) stopLiveTyping(entry);
}

function enqueueLiveDelta(entry: PendingStreamRow, text: string): void {
  if (!entry.livePre) {
    // 默认折叠：不打扰主流程，想看的用户自己展开（展开后自动吸底跟随）
    entry.livePre = attachRowDetail(entry.element, { live: true, open: false });
    entry.liveText = document.createTextNode("");
    entry.livePre.append(entry.liveText);
  }
  entry.liveQueue = (entry.liveQueue ?? "") + text;
  if (prefersReducedMotion() || document.documentElement.dataset.reduceMotion === "on") {
    flushLiveTyping(entry);
    return;
  }
  if (entry.liveTimer === undefined) {
    entry.liveTimer = window.setInterval(() => liveTypeTick(entry), LIVE_TYPE_TICK_MS);
  }
}

/** 标题入场扫光：与「思考中…」同款渐变从左到右扫两遍后恢复常规配色。 */
function shineTitleOnce(title: HTMLElement): void {
  if (prefersReducedMotion() || document.documentElement.dataset.reduceMotion === "on") return;
  title.classList.add("title-shine-once");
  title.addEventListener("animationend", () => title.classList.remove("title-shine-once"), { once: true });
}

function streamRow(root: HTMLElement, options: StreamRowOptions): HTMLElement {
  const state = streamState(root);
  const step = options.process?.step;
  const activity = options.activity ?? (step === "think" ? "思考" : step && ["read", "search", "list", "probe"].includes(step) ? "查证" : "执行");
  const item = createStreamItem(options.icon, options.title, activity);
  renderWebSources(item, options.webSources);
  item.classList.toggle("is-waiting", options.waitingSinceMs !== undefined);
  const title = item.querySelector<HTMLElement>(".stream-title")!;
  const timeCell = item.querySelector<HTMLElement>(".stream-elapsed")!;
  if (options.artifactId) {
    const link = document.createElement("a");
    link.href = artifactDownloadUrl(options.artifactId);
    link.textContent = title.textContent;
    title.replaceChildren(link);
  }
  if (options.waitingSinceMs !== undefined) {
    // 进行中的行：标题持续扫光（与「思考中…」同一动效语言），落定时移除
    title.classList.add("thinking-shimmer");
    // 走秒锚定事件的服务端时间：刷新重进时在途调用接着真实起点累计，
    // 不再每次进页从 0 重走（钟差导致事件时间超前本地时取本地，保证非负）
    const since = Math.min(options.waitingSinceMs ?? Date.now(), Date.now());
    timeCell.dataset.elapsedSince = String(since);
    timeCell.textContent = formatElapsed(Date.now() - since);
    if (options.key) {
      state.pending.set(options.key, {
        element: item,
        sinceServerMs: options.waitingSinceMs ?? null,
        titleBase: options.title,
      });
    }
  } else if (options.elapsedMs !== undefined) {
    timeCell.textContent = formatElapsed(options.elapsedMs);
  }
  // 已落定的新行（阶段产出、沙箱执行等）：实时到达时标题扫光入场；
  // 首连回放的历史行不重播动画。
  if (options.waitingSinceMs === undefined && !state.replaying) shineTitleOnce(title);
  if (options.detail) {
    const pre = attachRowDetail(item, { mono: options.mono });
    pre.textContent = options.detail;
  }
  if (options.group) {
    appendGrouped(root, item, options.group);
  } else if (options.process) {
    appendProcess(root, item, options.process);
  } else {
    streamAppend(root, item);
  }
  return item;
}

/** 移除等待中的行：被信息更完整的行整体替换时用（与「落定」不同，不保留元素）。 */
function dropPendingStreamRow(root: HTMLElement, key: string): PendingStreamRow | undefined {
  const state = streamState(root);
  const entry = state.pending.get(key);
  if (!entry) return undefined;
  state.pending.delete(key);
  stopLiveTyping(entry);
  const group = containingGroup(entry.element);
  entry.element.remove();
  refreshGroupOf(group);
  return entry;
}

/** 等待中的行落定：优先用服务端时间差，取不到再退回本地走秒值。 */
function settleStreamRow(
  root: HTMLElement,
  key: string,
  endedServerMs: number | null,
  options: { failed?: boolean; title?: string } = {},
): void {
  const state = streamState(root);
  const entry = state.pending.get(key);
  if (!entry) return;
  state.pending.delete(key);
  flushLiveTyping(entry);
  entry.element.classList.remove("is-waiting");
  const title = entry.element.querySelector<HTMLElement>(".stream-title");
  if (title) {
    title.classList.remove("thinking-shimmer");
    if (options.title) {
      title.textContent = options.title;
    } else {
      title.textContent = entry.titleBase;
    }
  }
  const timeCell = entry.element.querySelector<HTMLElement>(".stream-elapsed");
  if (timeCell) {
    if (entry.sinceServerMs !== null && endedServerMs !== null) {
      timeCell.textContent = formatElapsed(endedServerMs - entry.sinceServerMs);
      entry.element.dataset.elapsedMs = String(Math.max(0, endedServerMs - entry.sinceServerMs));
    }
    delete timeCell.dataset.elapsedSince;
  }
  const icon = entry.element.querySelector<HTMLElement>(".stream-row > i");
  if (icon) icon.className = options.failed ? "ph-fill ph-warning-circle" : "ph-fill ph-check-circle";
  // 实时生成区随落定收起（内容保留，可点击回看）
  const live = entry.element.querySelector<HTMLElement>(".stream-detail.is-live");
  if (live && !live.hidden) {
    live.hidden = true;
    entry.element.querySelector(".stream-row")?.setAttribute("aria-expanded", "false");
  }
  refreshGroupOf(containingGroup(entry.element));
}

/** 把所有进行中的模型调用行落定（步骤失败、运行终态时调用，不碰审批行）。 */
function settlePendingLlmRows(
  root: HTMLElement,
  endedServerMs: number | null,
  failed: boolean,
): void {
  const state = streamState(root);
  for (const key of [...state.pending.keys()]) {
    if (!key.startsWith("llm:")) continue;
    const entry = state.pending.get(key);
    settleStreamRow(root, key, endedServerMs, {
      failed,
      ...(failed && entry ? { title: `${entry.titleBase}（本次调用中断）` } : {}),
    });
  }
}

/** 一条领域事件 → 活动流内容；step.* 归上方时间线，不在这里重复。
 *
 * ``replay`` 只影响落点，处理逻辑与实时事件完全一致。标记打在 state 上而不是
 * 逐层透传：streamNarration / streamRow 只在本函数内调用，且整条链路同步无重入。
 */
function ingestStreamEvent(
  root: HTMLElement,
  event: { sequence?: number; type?: string; payload?: Record<string, unknown>; created_at?: string },
  replay: boolean,
  runId: string,
  signal: AbortSignal,
): void {
  const sequence = Number(event.sequence);
  const state = streamState(root);
  if (!Number.isFinite(sequence) || state.seen.has(sequence)) return;
  state.seen.add(sequence);
  const payload = event.payload ?? {};
  const eventMs = parseIso(event.created_at ?? null);
  state.replaying = replay;
  state.replayAtMs = replay ? eventMs : null;
  // 首阶段落定的判据在解析落点之前更新：失败叙述本身就该落在时间线末尾，而不是
  // 等 80ms 后的快照刷新把 planPhase 翻过来（那之前到达的帧全按旧状态落回首气泡）。
  if (markFirstStageSettled(event.type ?? "", payload)) state.firstStageSettled = true;

  switch (event.type) {
    case "stage.output.updated": {
      const version = Number(payload.version);
      if (payload.node !== "PROBLEM_ANALYSIS" || !Number.isSafeInteger(version) || version < 1) return;
      const row = root.querySelector<HTMLElement>(`[data-problem-version="${version}"]`);
      const detail = row?.querySelector("pre");
      if (!row || !detail) return;
      void modelingWorkspaceApi.getStageOutputVersion(runId, "PROBLEM_ANALYSIS", version, signal)
        .then(output => {
          if (signal.aborted || output.run_id !== runId || output.node !== payload.node ||
              output.version !== version || output.content_hash !== payload.content_hash || !output.problem_frame) return;
          detail.textContent = formatStageOutputs(output.node, {
            ...output.problem_frame, plan_outline: output.content.plan_outline,
          });
          row.dataset.contentHash = output.content_hash;
        }).catch(() => { /* The durable completion event already supplies the details if offline. */ });
      return;
    }
    case "run.node_changed": {
      closeSubagent(state, null);
      // COMPLETED 是端点不是阶段：服务端给不出中文名（label 落成枚举原文），
      // 且紧随的 run.status_changed 已经叙述「全部阶段完成」，这里不再重复。
      if (String(payload.to ?? "") === "COMPLETED") return;
      const label = String(payload.label ?? payload.to ?? "");
      if (label) streamNarration(root, `进入「${label}」阶段${revisionSuffix(state)}。`);
      return;
    }
    case "run.status_changed": {
      const reason = String(payload.reason ?? "").trim();
      const to = String(payload.to ?? "");
      if (to === "FAILED") closeSubagent(state, null, "已中断");
      if (to === "CANCELLED") closeSubagent(state, null, "已取消");
      if (to === "FAILED") {
        // 失败原因跟着失败落在同一处（2026-09-17）：此前尾部只有一句「「X」阶段失败。」，
        // 真正的原因只经快照写进首气泡顶部的摘要，用户得翻回顶上才知道为什么。
        streamFailure(root, reason || "任务失败", payload);
      } else if (reason && reason !== "任务开始") {
        streamNarration(root, `${reason}。`);
      }
      // 运行到达终态：所有还在走秒的模型调用行一并落定，不留永远转圈的僵尸行
      if (to === "FAILED" || to === "CANCELLED") settlePendingLlmRows(root, eventMs, true);
      if (to === "COMPLETED") settlePendingLlmRows(root, eventMs, false);
      // 本次尝试落定：视口停在这里，后续尝试的行不再自动带走用户
      if (to !== "RUNNING" && to !== "QUEUED") disarmFollowTail(root);
      return;
    }
    case "run.log": {
      const kind = String(payload.kind ?? "");
      if (kind === "llm_call_started") {
        // 调用开始即出走秒行：一次模型调用动辄一两分钟，没有这行的话调用期间
        // 活动流完全静默、结束时整批闪现。结束事件到达时被 thinking 行整体
        // 替换（推理模型）或就地落定（无思考内容的模型）。
        const key = modelCallKey(payload);
        const stage = thinkingStage(String(payload.prompt_id ?? ""));
        // repair = 上次输出没过结构校验、这次带着错误反馈重生成：如实标注
        const title = `深度思考${stage ? ` · ${stage}` : ""}`;
        // 同一提示词的上一次调用还没落定（调用失败重试、进程重启续跑、历史
        // 回放的孤儿行）：复用同一行推进尝试计数，绝不堆出一排相同的走秒行。
        const existing = state.pending.get(key);
        if (existing) {
          existing.sinceServerMs = eventMs;
          const titleNode = existing.element.querySelector<HTMLElement>(".stream-title");
          if (titleNode) titleNode.textContent = title;
          const timeCell = existing.element.querySelector<HTMLElement>(".stream-elapsed");
          if (timeCell) {
            // 与新行同规则：锚定事件时间，重放的重试行也从真实起点累计
            const since = Math.min(eventMs ?? Date.now(), Date.now());
            timeCell.dataset.elapsedSince = String(since);
            timeCell.textContent = formatElapsed(Date.now() - since);
          }
          // 新一次尝试是全新生成：上次失败尝试的半截增量不再保留
          stopLiveTyping(existing);
          existing.liveQueue = "";
          if (existing.liveText) existing.liveText.data = "";
          delete existing.element.dataset.lastChannel;
          return;
        }
        streamRow(root, {
          key,
          icon: "sparkle",
          title,
          waitingSinceMs: eventMs,
          process: { step: "think", promptId: String(payload.prompt_id ?? "") },
        });
        return;
      }
      if (kind === "llm_delta") {
        // 模型生成的实时增量：流入走秒行的可展开详情（默认折叠）。实时逐字
        // 打上屏；历史回放直接批量归位——已落定调用的增量随 thinking 行整体
        // 替换不重复，在途调用刷新前已生成的内容则原样找回（不再整段丢失）。
        const entry = state.pending.get(modelCallKey(payload));
        if (!entry) return;
        const channel = String(payload.channel ?? "");
        // 思考与正文之间空一行，阅读时能分清两段
        const glue = channel === "text" && entry.element.dataset.lastChannel === "reasoning"
          ? "\n\n"
          : "";
        entry.element.dataset.lastChannel = channel;
        enqueueLiveDelta(entry, glue + String(payload.text ?? ""));
        if (replay) flushLiveTyping(entry);
        return;
      }
      if (kind === "llm_call_failed") {
        // 自动修复保留原行，最终失败由阶段的终态事件解释。
        return;
      }
      if (kind === "thinking") {
        const key = modelCallKey(payload);
        dropPendingStreamRow(root, key);
        const promptId = String(payload.prompt_id ?? "");
        const stage = thinkingStage(promptId);
        const elapsedMs = Number(payload.elapsed_ms) || 0;
        streamRow(root, {
          icon: "sparkle",
          title: `深度思考${stage ? ` · ${stage}` : ""}`,
          elapsedMs,
          detail: String(payload.text ?? ""),
          process: { step: "think", promptId, elapsedMs },
        });
        return;
      }
      if (kind === "agent_note") {
        const text = String(payload.text ?? "").trim();
        if (text) streamAgentNote(root, text, String(payload.prompt_id ?? ""));
        return;
      }
      if (kind === "user_note") {
        const message = typeof payload.message === "string" ? payload.message.trim() : "";
        if (message && !String(payload.text ?? "").startsWith("/paper-review-existing")) streamNarration(root, message);
        return;
      }
      if (kind === "llm_call") {
        // 无思考内容的模型不会发 thinking：调用摘要到达时就地落定走秒行。
        // 对话页不显示模型/接口等信息（与聊天回复的既有政策一致）：llm_call 过程事件
        // 本身不进活动流；用量透明度只体现在设置中心的本机用量记录。早退避免落入下方
        // 通用 run.log 兜底把 payload（含模型名）原样展示出来。
        settleStreamRow(root, modelCallKey(payload), eventMs);
        return;
      }
      if (kind === "materials_ingested") {
        // 题意解析开始前读取了哪些材料：用户最需要确认「智能体真的看了我的文件」
        const attachments = Array.isArray(payload.attachments)
          ? (payload.attachments as unknown[]).map(item => String(item ?? "")).filter(Boolean)
          : [];
        const references = Array.isArray(payload.references)
          ? (payload.references as unknown[]).map(item => String(item ?? "")).filter(Boolean)
          : [];
        const total = attachments.length + references.length;
        if (!total) return;
        streamRow(root, {
          icon: "paperclip",
          activity: "查证",
          title: `已接收题目材料 ×${total}`,
          detail: [...attachments, ...references.map(titleText => `@${titleText}`)].join("\n"),
        });
        return;
      }
      if (kind === "revision_requested") {
        // 修订回合受理（ADR-0013）：之后进入的阶段都属于这一轮修改的重做，
        // 阶段行据此标轮次；回执本身有现成人话 message，不落原始 JSON 兜底。
        const round = Number(payload.round);
        state.revisionRound = Number.isFinite(round) && round > 0 ? round : state.revisionRound + 1;
        const message = String(payload.message ?? "").trim();
        if (message) streamNarration(root, message.endsWith("。") ? message : `${message}。`);
        return;
      }
      if (kind === "executor_restarted") {
        closeSubagent(state, null, "已中断");
        return;
      }
      if (kind === "budget_limit" || kind === "auto_redo_exhausted" || kind === "redo_requested") {
        // 这些事件会改变剩余工作或执行预算，用户需要知道其影响。
        const message = String(payload.message ?? "").trim();
        if (message) streamNarration(root, message.endsWith("。") ? message : `${message}。`);
        return;
      }
      const tool = typeof payload.tool === "string" ? payload.tool : "";
      if (tool.startsWith("subagent:")) {
        // 子代理的派发与收束审计（TOOL_CALLED{tool:"subagent:<kind>"}）：不单独成行，
        // 而是开 / 收一个会话组，期间的思考与工具行都收进去（两级折叠）
        if (payload.phase === "spawn") {
          openSubagent(root, state, { kind: tool.slice("subagent:".length), goal: String(payload.goal ?? "") }, eventMs);
        } else if (payload.phase === "result") {
          closeSubagent(state, payload);
        }
        return;
      }
      if (isQuietTool(tool)) return;
      const toolRow = tool ? describeToolCall(payload) : null;
      if (toolRow) {
        streamRow(root, {
          icon: toolRow.icon,
          title: toolRow.title,
          elapsedMs: toolRow.elapsedMs,
          detail: toolRow.detail || undefined,
          mono: toolRow.mono,
          process: { step: toolRow.step, elapsedMs: toolRow.elapsedMs },
        });
        return;
      }
      const review = reviewText(kind, payload);
      if (review) {
        streamReview(root, review);
        return;
      }
      const progress = paperProgressText(kind, payload);
      if (progress) {
        streamNarration(root, progress);
        return;
      }
      if (kind === "paper_targeted_rewrite") {
        streamRow(root, { icon: "pencil-simple", title: paperRewriteTitle(payload) });
        return;
      }
      // 论文分章直播：骨架事件预挂大纲，章节事件把正文实时推进编辑器
      if (kind === "paper_outline") {
        const headings = Array.isArray(payload.headings)
          ? (payload.headings as unknown[]).map(item => String(item ?? ""))
          : [];
        streamNarration(root, `论文骨架已定：共 ${Number(payload.total) || headings.length} 章。`);
        // 论文阶段补画的图件（figure_render 第二步）随骨架事件带下来，章节里插到它们时要能出图
        const rendered = Array.isArray(payload.figures_rendered) ? (payload.figures_rendered as unknown[]) : [];
        const figures = rendered.flatMap(item => {
          const entry = (item ?? {}) as Record<string, unknown>;
          const name = String(entry.name ?? "").trim();
          const artifactId = String(entry.artifact_id ?? "").trim();
          return name && artifactId ? [{ name, artifact_id: artifactId }] : [];
        });
        preparePaperOutline(root, {
          total: Number(payload.total) || headings.length,
          headings,
          figures,
        });
        return;
      }
      if (kind === "paper_section") {
        const index = Number(payload.index) || 0;
        const total = Number(payload.total) || 0;
        const heading = String(payload.heading ?? "");
        streamRow(root, {
          icon: "file-text",
          title: `已完成章节 ${index}/${total}：${heading}`,
        });
        appendPaperSection(root, {
          index,
          total,
          heading,
          content: String(payload.content ?? ""),
        }, !replay);
        return;
      }
      // 未声明用户可读语义的日志留在事件记录。实时展示与历史回放共用此出口。
      return;
    }
    case "step.succeeded": {
      // 阶段完成：先输出智能体的进度叙述正文（progress_note，直接可读、
      // 不折叠——叙述与过程行交替），再挂结构化「阶段产出」可展开明细。
      // 模拟节点只有 {label}，两者都为空则不渲染。
      closeSubagent(state, null);
      const node = String(payload.node ?? "");
      const label = STAGE_OUTPUT_LABELS[node];
      const outputs = (payload.outputs ?? {}) as Record<string, unknown>;
      if (!label) return;
      const note = typeof outputs.progress_note === "string" ? outputs.progress_note.trim() : "";
      if (note) {
        const paragraph = document.createElement("div");
        paragraph.className = "analysis-copy stream-note";
        paragraph.innerHTML = renderMarkdown(note);
        typesetMath(paragraph);
        streamAppend(root, paragraph);
      }
      const detail = formatStageOutputs(node, outputs);
      const report = outputs.web_research as { sources?: WebSource[]; notes?: string[] } | undefined;
      if (node === "PROBLEM_ANALYSIS" && report) {
        if (report.sources?.length) streamRow(root, {
          icon: "globe", title: t("查阅公开来源"), activity: "查证", webSources: report.sources,
        });
        for (const note of new Set(report.notes ?? [])) streamNarration(root, note);
      }
      if (Array.isArray(outputs.missing_materials)) {
        const missing = outputs.missing_materials.filter((line): line is string => typeof line === "string" && !!line.trim());
        if (missing.length) streamMissingMaterials(root, missing);
      }
      if (detail) {
        const row = streamRow(root, {
          icon: "clipboard-text",
          activity: "产出",
          title: `阶段产出 · ${label}${revisionSuffix(state)}`,
          detail,
        });
        if (node === "PROBLEM_ANALYSIS" && typeof payload.output_version === "number") {
          row.dataset.problemVersion = String(payload.output_version);
        }
      }
      return;
    }
    case "step.failed": {
      // 阶段失败（含进程中断后的修复落定）：进行中的模型调用行与子代理会话一并按失败
      // 收尾，后续重试会开新的走秒行。
      settlePendingLlmRows(root, eventMs, true);
      closeSubagent(state, null, "已中断");
      return;
    }
    case "approval.requested": {
      streamRow(root, {
        key: `approval:${String(payload.approval_id ?? sequence)}`,
        icon: "hand-palm",
        activity: "待处理",
        title: `等待确认：${String(payload.title ?? "") || "需要人工确认"}`,
        waitingSinceMs: eventMs,
      });
      return;
    }
    case "approval.resolved": {
      const key = `approval:${String(payload.approval_id ?? "")}`;
      const entry = state.pending.get(key);
      settleStreamRow(root, key, eventMs, { title: entry?.titleBase.replace(/^等待确认/, "已处理") });
      return;
    }
    case "artifact.published": {
      // 一个阶段常一口气写十几个文件：连续的「写入」行归进一个可展开的
      // 组行（写入产物文件 ×N），活动流不再被同类小标题刷屏。
      const name = String(payload.name ?? payload.kind ?? "文件");
      streamRow(root, {
        icon: "file-arrow-down",
        title: payload.supplement ? `已补充 ${name}` : name,
        activity: payload.supplement ? "查证" : "产出",
        artifactId: typeof payload.artifact_id === "string" ? payload.artifact_id : undefined,
        group: payload.supplement
          ? { key: "supplements", title: "补充附件", icon: "paperclip" }
          : { key: "artifacts", title: "产出文件", icon: "files" },
      });
      return;
    }
    default:
      return;
  }
}

/** 新的多选项门刚出现时把决策块滚进视野（2026-09-02 走查观感）：修订门的选项列表
 *  往往超出一屏，CTA 又被输入框上方浮动的「执行计划」面板压在折叠线以下，用户看不出
 *  下面还有选项和确认键。每道门只滚一次（以审批 id 记账），之后的快照刷新与用户改选
 *  不再抢滚动条。
 *
 *  必须等首屏历史水合完成（`root.dataset.streamHydrated`）再滚：首个快照渲染出选项时
 *  活动流还是空的，紧接着 hydrateHistory 会在选项上方插入整段执行轨迹，此刻滚到的位置
 *  马上被顶走（2026-09-02 实机复验：从运行页点 CTA 进成果页，只滚了 31px、选项仍在
 *  视口下方 700px，而记账已写、不会再滚）。水合完成后控制器会再渲染一次，那一次才记账。
 *
 *  滚完还要核对一拍：首屏之后布局仍会变（摘要段落的打字机最长约 1.7s 才打完、页面层
 *  恢复本机对话气泡、阶段正文拉取回来再渲染），而任何一次同步的 `scrollTop =` 赋值都会
 *  打断进行中的平滑滚动——一次 fire-and-forget 的 scrollTo 本质上保证不了落点（2026-09-02
 *  第三遍复验：记账已写、scrollTop 却停在 0 两秒多，之后才滚到一个按旧布局算出的位置）。
 *  所以 REVEAL_SETTLE_MS 后再量一次：决策块顶部不在视口上半区就按此刻的布局直接落位；
 *  这期间用户已经自己碰过滚动条则不再干预。 */
const REVEAL_SETTLE_MS = 900;
const REVEAL_USER_SCROLL_EVENTS = ["wheel", "touchstart", "pointerdown"] as const;

function revealApprovalOptions(root: HTMLElement, host: HTMLElement, approvalId: string, hidden: boolean): void {
  if (hidden || host.dataset.revealedFor === approvalId) return;
  if (root.dataset.streamHydrated !== "true") return;
  host.dataset.revealedFor = approvalId;
  const scroll = host.closest<HTMLElement>(".focused-agent-scroll, .chat-scroll");
  if (!scroll) return;
  const hostTopInScroll = () => host.getBoundingClientRect().top - scroll.getBoundingClientRect().top;
  const scrollHostToTop = (behavior: ScrollBehavior) => {
    scroll.scrollTo({ top: Math.max(0, hostTopInScroll() + scroll.scrollTop - 8), behavior });
  };
  const reduce = document.documentElement.dataset.reduceMotion === "on"
    || (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false);
  scrollHostToTop(reduce ? "auto" : "smooth");

  let userScrolled = false;
  const markUserScroll = () => { userScrolled = true; };
  REVEAL_USER_SCROLL_EVENTS.forEach(type => scroll.addEventListener(type, markUserScroll, { passive: true }));
  window.setTimeout(() => {
    REVEAL_USER_SCROLL_EVENTS.forEach(type => scroll.removeEventListener(type, markUserScroll));
    if (userScrolled || !host.isConnected || !scroll.isConnected || !host.offsetParent) return;
    const top = hostTopInScroll();
    if (top >= -1 && top <= scroll.clientHeight / 2) return;
    scrollHostToTop("auto");
  }, REVEAL_SETTLE_MS);
}

/**
 * 审批门的选项列表（ADR-0013 第 14 项）：把选项摆在 CTA 上方让用户挑重做起点。
 *
 * 摆不摆由 `shouldOfferOptions` 定；这里只负责渲染。修订门必须摆出来的理由见
 * ADR §3：从问题分析重做和从论文撰写重做差一个数量级的花费，服务端只把建议项标成
 * recommended、绝不替用户默选，不给改选入口的话「知情同意」就是一句空话。
 */
function renderApprovalOptions(
  root: HTMLElement,
  view: ModelingWorkspaceView,
  action: ModelingWorkspaceView["agent"]["action"],
  hidden: boolean,
): void {
  const approval = view.pending_approval;
  const show = shouldOfferOptions(approval, action);
  const selectedId = action.kind === "approve" ? action.option_id : null;

  root.querySelectorAll<HTMLButtonElement>("[data-agent-cta]").forEach(cta => {
    const previous = cta.previousElementSibling;
    const existing = previous instanceof HTMLElement && previous.dataset.approvalOptions !== undefined
      ? previous
      : null;
    if (!show || approval === null) {
      if (existing?.previousElementSibling?.hasAttribute("data-approval-evidence")) existing.previousElementSibling.remove();
      existing?.remove();
      return;
    }
    const host = existing ?? document.createElement("div");
    host.className = "approval-options";
    const signature = JSON.stringify([approval.id, approval.title, approval.options, currentLocale()]);
    const reuse = existing?.dataset.optionsSignature === signature;
    if (!reuse && host.previousElementSibling?.hasAttribute("data-approval-evidence")) host.previousElementSibling.remove();
    host.dataset.optionsSignature = signature;
    host.dataset.approvalOptions = approval.id;
    host.hidden = hidden;
    const heading = decisionHeading(approval);
    if (heading) {
      if (!reuse) {
        const label = document.createElement("label");
        label.className = "approval-picker";
        label.hidden = approval.options.length === 1;
        label.append(t("处理方式"));
        const select = document.createElement("select");
        select.dataset.approvalPicker = approval.id;
        const placeholder = new Option(t("请选择处理方式"), "");
        placeholder.disabled = true;
        select.add(placeholder);
        for (const option of approval.options) {
          select.add(new Option(option.label + (option.recommended ? ` · ${t("建议")}` : ""), option.id));
        }
        label.append(select);
        const hint = document.createElement("p");
        hint.className = "approval-picker-hint";
        const details = document.createElement("details");
        const summary = document.createElement("summary");
        summary.textContent = t("审批说明");
        details.append(summary, approval.title);
        host.replaceChildren(label, hint, details);
        host.removeAttribute("role");
        host.removeAttribute("aria-label");
      }
      const select = host.querySelector("select")!;
      select.value = selectedId ?? "";
      const hint = host.querySelector<HTMLElement>(".approval-picker-hint")!;
      hint.textContent = approval.options.find(option => option.id === selectedId)?.description ?? "";
      hint.hidden = !hint.textContent;
      if (!existing) cta.insertAdjacentElement("beforebegin", host);
      revealApprovalOptions(root, host, approval.id, hidden);
      return;
    }
    // 同一道门重复渲染（SSE 每来一帧都会走到这里）时只更新选中态，不重建 DOM——
    // 重建会打断用户正在用键盘走的焦点。
    if (existing && reuse) {
      existing.querySelectorAll<HTMLButtonElement>("[data-approval-option]").forEach(button => {
        const active = button.dataset.approvalOption === selectedId;
        button.classList.toggle("is-selected", active);
        button.setAttribute("aria-checked", String(active));
      });
      // 覆盖「渲染时还被开场分析压着、随后放行」与「首屏历史尚未水合」的时序：
      // 放行 / 水合完成后的那次渲染仍要滚一次
      revealApprovalOptions(root, existing, approval.id, hidden);
      return;
    }
    const legend = document.createElement("p");
    legend.className = "approval-options-legend";
    legend.textContent = approval.title;
    const children: HTMLElement[] = [legend];
    approval.options.forEach(option => {
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.approvalOption = option.id;
      button.setAttribute("role", "radio");
      const active = option.id === selectedId;
      button.setAttribute("aria-checked", String(active));
      button.classList.toggle("is-selected", active);
      button.classList.toggle("is-withdraw", option.id === REJECT_OPTION_ID);
      const label = document.createElement("strong");
      label.textContent = option.label;
      button.append(label);
      if (option.recommended) {
        const badge = document.createElement("span");
        badge.className = "approval-option-badge";
        badge.textContent = t("建议");
        button.append(badge);
      }
      if (option.description) {
        const description = document.createElement("small");
        description.textContent = option.description;
        button.append(description);
      }
      children.push(button);
    });
    host.replaceChildren(...children);
    host.setAttribute("role", "radiogroup");
    host.setAttribute("aria-label", approval.title);
    if (!existing) cta.insertAdjacentElement("beforebegin", host);
    revealApprovalOptions(root, host, approval.id, hidden);
  });
}

function renderAgent(root: HTMLElement, screen: ScreenId, view: ModelingWorkspaceView): void {
  const planning = isPlanningPhase(root, view);

  // 规划阶段通知页面层开启「开场思考」回复（与聊天消息同构的真实模型调用）。
  // 每次快照刷新都会走到这里，用 dataset 标记保证每个运行只广播一次。
  if (planning && root.dataset.openingAnnounced !== view.run_id) {
    root.dataset.openingAnnounced = view.run_id;
    document.dispatchEvent(new CustomEvent("omm:run-planning", { detail: { runId: view.run_id } }));
  }

  // 时序：先思考、后回应。开场分析（真实模型回复）结束前，首气泡内的摘要、
  // CTA 与已到达的执行过程行一起保持隐藏，结束后按「思考 → 摘要 → 过程」的
  // 顺序放行。页面层在回复落定时把 data-opening-state 置为 done 并广播
  // omm:opening-analysis-done。
  const stepsBlock = root.querySelector<HTMLElement>(".chat-scroll .assistant-block:not(.follow-up-reply)");
  const openingPending = stepsBlock?.dataset.openingState === "pending";
  const planParts = stepsBlock
    ? [...stepsBlock.querySelectorAll<HTMLElement>("[data-agent-summary], [data-agent-cta], .agent-stream")]
    : [];
  planParts.forEach(part => { part.hidden = Boolean(openingPending); });

  // 计划相位（planning → revealed）：执行计划面板的揭示时机与活动流的
  // 首气泡封口判定共用这一标记；运行中途刷新时首次渲染即 revealed，不重播动画。
  root.dataset.planPhase = planning || openingPending ? "planning" : "revealed";

  // 阶段计划不再画进聊天消息：输入框上方的可折叠「执行计划」面板承载，
  // 条目文案优先用服务端派生的本任务计划短句（问题分析的 plan_outline，
  // 方案确认后实验条目细化为选中方案），未产出时回退固定阶段名；
  // 勾选状态始终来自 pages.status（引擎执行事实），文本变化不影响状态语义。
  // 「正在思考并规划…」只在真的有生成在进行时出现：排队等待执行器（QUEUED
  // 且开场分析已结束）不是思考，此时整个面板隐藏，避免拿思考态糊弄等待。
  if (view.run_status === "QUEUED" && !openingPending) {
    hideTaskTodos(root);
  } else {
    renderTaskTodos(root, {
      runId: view.run_id,
      planning: planning || Boolean(openingPending),
      items: view.pages.map(page => {
        const display = pageStatusForDisplay(view, page);
        const status: TaskTodoItem["status"] = display === "SUCCEEDED"
          ? "done"
          : display === "FAILED"
            ? "failed"
            : display === "RUNNING" || display === "WAITING_APPROVAL" || display === "PAUSED"
              ? "active"
              : "pending";
        return { key: page.key, label: page.plan_text ?? page.label, status };
      }),
    });
  }

  // 摘要区保持稳定的 title/paragraph 元素：文本未变时不重建，变化时打字机浮现，
  // 避免每次 SSE 刷新都重放动画。
  const renderCopy = (host: HTMLElement | null): void => {
    if (!host) return;
    // 规划阶段不显示「任务正在排队」占位摘要：思考态已由步骤区扫光行
    // 与开场思考回复承担，这里只清空演示残留。
    if (planning) {
      host.replaceChildren();
      host.dataset.agentState = view.agent.state;
      return;
    }
    let title = host.querySelector<HTMLElement>("strong[data-agent-title]");
    let paragraph = host.querySelector<HTMLElement>("p[data-agent-text]");
    if (!title || !paragraph) {
      title = document.createElement("strong");
      title.dataset.agentTitle = "true";
      paragraph = document.createElement("p");
      paragraph.dataset.agentText = "true";
      host.replaceChildren(title, paragraph);
    }
    const heading = decisionHeading(view.pending_approval);
    title.textContent = heading ? t(heading) : view.agent.title;
    setStreamingText(paragraph, heading ? t("等待人工确认") : agentSummaryForScreen(screen, view));
    host.dataset.agentState = view.agent.state;
  };
  renderCopy(root.querySelector<HTMLElement>(".focused-agent-copy"));
  renderCopy(root.querySelector<HTMLElement>(".modeling-agent-copy[data-agent-summary]"));

  // 页面可能同时存在演示 CTA（真实运行时被 CSS 隐藏）与真实模式 CTA（data-live-only），
  // 统一写入同一后端动作，点击处理按就近的 [data-agent-cta] 生效。
  // 只在真的有事要用户做时才出现：规划阶段没有可执行动作；kind 为 none（运行中
  // 「Agent 正在执行」、排队「等待任务开始」、已取消「任务已结束」）也不再摆一颗禁用的
  // 占位按钮（2026-09-17 用户要求：不要一直显示，该显示的时候才显示）。
  const action = actionForScreen(screen, view);
  const ctaHidden = planning || Boolean(openingPending) || action.kind === "none";
  renderApprovalOptions(root, view, action, ctaHidden);
  root.querySelectorAll<HTMLButtonElement>("[data-agent-cta]").forEach(cta => {
    cta.removeAttribute("data-go");
    cta.dataset.agentAction = action.kind;
    const choice = action.kind === "approve" && decisionHeading(view.pending_approval)
      ? view.pending_approval?.options.find(option => option.id === action.option_id) : null;
    cta.textContent = choice?.label ?? action.label;
    // 多选项审批门没选中任何一项时按钮点了也是 no-op（服务端要求显式 option_id），
    // 与其让用户点空，不如禁用它、由上方选项列表引导先选一项。
    cta.disabled = action.kind === "none"
      || (action.kind === "approve" && action.option_id === null);
    cta.hidden = ctaHidden;
  });
  // 主操作跟着运行事件所在的块走（followConversationTail）：选项列表刚由
  // renderApprovalOptions 摆在按钮上方，一起搬。
  followConversationTail(root);
}

function formatBytes(value: number | null): string {
  if (value === null) return "—";
  if (value < 1024) return `${value} B`;
  if (value < 1024 ** 2) return `${(value / 1024).toFixed(1)} KB`;
  if (value < 1024 ** 3) return `${(value / 1024 ** 2).toFixed(1)} MB`;
  return `${(value / 1024 ** 3).toFixed(1)} GB`;
}

function artifactKinds(screen: ScreenId, panel: string | undefined): Set<string> | null {
  if (screen === "experiments") {
    if (panel === "charts") return new Set(["figure"]);
    if (panel === "results-table") return new Set(["table", "dataset"]);
    if (panel === "run-log") return new Set(["log"]);
    if (panel === "model-code") return new Set(["code", "model"]);
  }
  if (screen === "complete") {
    if (panel === "paper-package") return new Set(["paper", "report"]);
    if (panel === "data-code-package") return new Set(["dataset", "code", "model"]);
    if (panel === "delivery-record") return new Set(["log", "other"]);
    if (panel === "final-summary") return null;
  }
  return new Set();
}

function createArtifactRow(
  artifact: ModelingWorkspaceView["artifacts"][number],
): HTMLDivElement {
  const row = document.createElement("div");
  row.className = "deliverable";
  row.dataset.artifactId = artifact.id;
  const name = document.createElement("span");
  name.className = "deliverable-name";
  name.append(createFileIcon(artifact.name, artifact.media_type), artifact.name);
  const mediaType = document.createElement("span");
  const statusLabel = {
    PENDING: "待就绪",
    READY: "可下载",
    STALE: "已过期",
    DELETED: "已删除",
  }[artifact.status];
  mediaType.textContent = `${artifact.kind.toUpperCase()} · ${statusLabel}`;
  const size = document.createElement("span");
  size.textContent = formatBytes(artifact.size_bytes);
  const download = document.createElement("button");
  download.type = "button";
  download.className = "open-file";
  if (artifact.status === "READY" && artifact.download_url) {
    download.dataset.artifactDownload = artifact.download_url;
    download.setAttribute("aria-label", `下载 ${artifact.name}`);
  } else {
    download.disabled = true;
    download.setAttribute("aria-label", `${artifact.name}${statusLabel}`);
  }
  download.innerHTML = '<i class="ph ph-download-simple" aria-hidden="true"></i>';
  row.dataset.artifactStatus = artifact.status;
  row.append(name, mediaType, size, download);
  return row;
}

type DeliveryFile = ModelingWorkspaceView["artifacts"][number];

function deliveryFileCategory(file: DeliveryFile): string {
  const format = describeFormat(file.name, file.media_type);
  if (file.kind === "log") return "运行日志";
  if (file.kind === "code" || file.kind === "model") return "代码与模型";
  if (file.kind === "figure" || format.artwork === "image") return "图件";
  if (format.artwork === "json") return "结构化数据";
  if (file.kind === "table" || format.artwork === "csv" || format.artwork === "excel") return "数据表格";
  if (format.route === "archive") return "压缩包";
  if (file.kind === "paper" || file.kind === "report" || format.artifactKind === "paper"
    || format.artifactKind === "report") return "文档与报告";
  return file.kind === "dataset" ? "数据文件" : "其他文件";
}

const deliveryListState = new WeakMap<HTMLElement, { runId: string; signature: string }>();

function renderDeliveryFolders(list: HTMLElement, runId: string, files: DeliveryFile[]): void {
  const previous = deliveryListState.get(list);
  const signature = JSON.stringify([currentLocale(), files]);
  if (previous?.runId === runId && previous.signature === signature) return;
  const open = new Set(previous?.runId === runId
    ? Array.from(list.querySelectorAll<HTMLDetailsElement>("details[open]"), item => item.dataset.folder)
    : []);
  deliveryListState.set(list, { runId, signature });
  const header = list.querySelector<HTMLElement>(":scope > .deliverable-head");
  list.querySelectorAll(":scope > .deliverable, :scope > details").forEach(item => item.remove());
  list.classList.toggle("delivery-folders", files.length > 0);
  if (!files.length) {
    list.append(createEmptyArtifactRow());
    return;
  }

  const stages = new Map<string, Map<string, DeliveryFile[]>>();
  for (const file of files) {
    const stage = file.producer_node ?? "";
    const types = stages.get(stage) ?? new Map<string, DeliveryFile[]>();
    stages.set(stage, types);
    const type = deliveryFileCategory(file);
    if (!types.has(type)) types.set(type, []);
    types.get(type)!.push(file);
  }
  function folder(key: string[], label: string, count: number): HTMLDetailsElement {
    const details = document.createElement("details");
    details.dataset.folder = JSON.stringify(key);
    details.open = open.has(details.dataset.folder);
    const summary = document.createElement("summary");
    const title = document.createElement("span");
    title.textContent = t(label);
    const total = document.createElement("small");
    total.textContent = String(count) + " " + t("个文件");
    summary.append(title, total);
    details.append(summary);
    return details;
  }

  for (const [stage, types] of stages) {
    const label = stage ? STAGE_OUTPUT_LABELS[stage] ?? (stage === "COMPLETED" ? "最终成果" : stage) : "原始附件";
    const size = Array.from(types.values()).reduce((total, items) => total + items.length, 0);
    const group = folder([stage], label, size);
    for (const [type, items] of types) {
      const subgroup = folder([stage, type], type, items.length);
      if (header) subgroup.append(header.cloneNode(true));
      subgroup.append(...items.map(createArtifactRow));
      group.append(subgroup);
    }
    list.append(group);
  }
}

function createEmptyArtifactRow(): HTMLDivElement {
  const row = document.createElement("div");
  row.className = "deliverable";
  row.dataset.artifactEmpty = "true";
  const name = document.createElement("span");
  name.className = "deliverable-name";
  name.textContent = "该阶段尚未发布产物";
  row.append(name, Object.assign(document.createElement("span"), { textContent: "—" }), Object.assign(document.createElement("span"), { textContent: "—" }), document.createElement("span"));
  return row;
}

function renderArtifacts(root: HTMLElement, screen: ScreenId, view: ModelingWorkspaceView): void {
  const pageArtifactIds = new Set(
    screen === "complete"
      ? view.artifacts.map(artifact => artifact.id)
      : view.pages.find(page => page.key === screen)?.artifact_ids ?? [],
  );
  root.querySelectorAll<HTMLElement>("[data-workspace-panel]").forEach(panel => {
    const list = panel.querySelector<HTMLElement>(".deliverables");
    if (!list) return;
    const allowed = artifactKinds(screen, panel.dataset.workspacePanel);
    if (allowed?.size === 0) return;
    const pageArtifacts = view.artifacts.filter(artifact => pageArtifactIds.has(artifact.id));
    const artifacts = allowed === null
      ? pageArtifacts
      : pageArtifacts.filter(artifact => allowed.has(artifact.kind));
    if (screen === "complete" && panel.dataset.workspacePanel === "final-summary") {
      renderDeliveryFolders(list, view.run_id, artifacts);
      list.dataset.workspaceSource = "api";
      return;
    }
    list.querySelectorAll(":scope > .deliverable").forEach(row => row.remove());
    list.append(...(artifacts.length ? artifacts.map(createArtifactRow) : [createEmptyArtifactRow()]));
    list.dataset.workspaceSource = "api";
  });

  // 这一行由变量拼接而成，DOM 翻译器匹配不到整段，逐段过词典。
  const runStatusLabel = t(STATUS_LABELS[view.run_status] ?? view.run_status);
  const updatedAt = new Date(view.updated_at).toLocaleString(
    currentLocale() === "en-US" ? "en-US" : "zh-CN",
  );
  replaceText(
    root.querySelector(".focused-run-meta"),
    `${t("运行 ID")}: ${view.run_id} | ${t("状态")}: ${runStatusLabel} | ${t("更新时间")}: ${updatedAt}`,
  );
}

function decorateNavigation(root: HTMLElement, view: ModelingWorkspaceView): void {
  root.querySelectorAll<HTMLAnchorElement>("a[href]").forEach(link => {
    // 页内锚点（论文大纲 #section-N）解析后的 pathname 恰好等于当前工作台路由，
    // 改写会把目录跳转变成整页导航，必须跳过。
    if (link.getAttribute("href")?.startsWith("#")) return;
    const url = new URL(link.href, window.location.origin);
    if (!Object.values(ROUTE_BY_GO).some(path => path === url.pathname)) return;
    link.href = runAwareUrl(url.pathname, view.run_id, view.project_id);
  });
}

function renderWorkspace(root: HTMLElement, screen: ScreenId, view: ModelingWorkspaceView): void {
  root.querySelectorAll<HTMLElement>("[data-workspace-loading]").forEach(element => {
    delete element.dataset.workspaceLoading;
    if (element instanceof HTMLButtonElement) element.disabled = false;
  });
  // 真实运行的子分页纪律：纯演示分页撤走，可填充分页待真实内容就绪再放出
  prepareStageTabs(root);
  renderStatus(root, screen, view);
  renderHeaderAttachments(root, view);
  renderAgent(root, screen, view);
  renderArtifacts(root, screen, view);
  decorateNavigation(root, view);
  if (screen === "editor") {
    root.querySelectorAll<HTMLButtonElement>('[data-action="continue-paper"]').forEach(button => {
      const ready = view.run_status === "COMPLETED";
      button.disabled = !ready;
      button.textContent = t(ready ? "查看成果" : "Agent 正在撰写");
      button.dataset.workspaceControlled = "true";
    });
  }
  root.querySelectorAll<HTMLButtonElement>('[data-action="download-all"]').forEach(button => {
    // 交付记录分页一旦挂上交付包地址（真实论文在场），这颗按钮就是「下载交付包」；否则只导出文本清单
    button.textContent = button.dataset.deliveryPackageUrl ? "下载交付包" : "导出文件清单";
    button.dataset.workspaceControlled = "true";
  });
}

function renderError(root: HTMLElement, error: unknown): void {
  // 会话中途失效：进页面时 auth-guard 看到的还是有效缓存，401 到这里才暴露。
  // 不在运行页上摆一句「请先登录」让人对着空壳发呆，直接送去登录页，登录后回来。
  if (error instanceof WorkspaceApiError && error.status === 401) {
    invalidateMe();
    redirectToLogin();
    return;
  }
  root.dataset.integrationState = "error";
  const copy = root.querySelector<HTMLElement>(
    ".focused-agent-copy, .modeling-agent-copy[data-agent-summary]",
  );
  if (!copy) return;
  const message = error instanceof WorkspaceApiError
    ? error.message
    : error instanceof Error
      ? error.message
      : "建模状态同步失败";
  const title = document.createElement("strong");
  title.textContent = "状态同步需要处理";
  const paragraph = document.createElement("p");
  paragraph.textContent = message;
  copy.replaceChildren(title, paragraph);
  // 首气泡在空态下整块藏着；真实故障要说得出口，这里连壳一起放出。
  copy.closest<HTMLElement>(".assistant-block")?.removeAttribute("hidden");
}

/** 「去对话里补充题面」（E610）：焦点送进本页对话输入框；发出去的补充由服务端改判为带题面补充的重试。 */
function focusConversationInput(root: HTMLElement): void {
  const input = root.querySelector<HTMLTextAreaElement>(".chat-composer textarea");
  if (!input) return;
  input.scrollIntoView({ block: "nearest" });
  input.focus();
}

function downloadArtifactManifest(view: ModelingWorkspaceView): void {
  const rows = view.artifacts.map(artifact => [
    artifact.name,
    artifact.kind.toUpperCase(),
    artifact.status,
    formatBytes(artifact.size_bytes),
    artifact.download_url ?? t("不可下载"),
  ].join("\t"));
  const content = [t("文件名称\t类型\t状态\t大小\t下载地址"), ...rows].join("\n");
  const url = URL.createObjectURL(new Blob([content], { type: "text/plain;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = `${view.project_name}${t("-交付文件清单.txt")}`;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 0);
}

export function mountModelingWorkspace(screen: ScreenId): void {
  // 必须早于 mountTaskStartFlow：任务创建流程要从输入框的附件集合里取解析结果。
  mountComposerAttachments();
  mountTaskStartFlow(screen);
  activeCleanup?.();
  activeCleanup = undefined;
  if (!MODELING_SCREENS.has(screen)) return;

  const root = document.querySelector<HTMLElement>("[data-modeling-shell]");
  const runId = activeRunId();
  if (!root || !runId) {
    // 演示态不携带任何运行身份：对话上下文一并解绑，避免残留上一任务。
    configureConversation(null);
    if (root) root.dataset.integrationState = "demo";
    return;
  }

  const abortController = new AbortController();
  let currentView: ModelingWorkspaceView | undefined;
  let currentScreen: ScreenId = screen;
  let eventSource: EventSource | undefined;
  let refreshTimer: number | undefined;
  let reconnectTimer: number | undefined;
  let reconnectDelay = 600;
  let refreshVersion = 0;
  let appliedVersion = 0;
  let refreshing = false;
  let refreshPending = false;
  let unavailable = false;
  let lastSequence: number | undefined;
  // 首连回放的边界：连接那一刻快照里的最大事件序号。序号不超过它的都是历史，
  // 用来决定活动流的落点（见 resolveStreamHost）。连接后冻结，不随刷新推进，
  // 否则实时事件也会被当成历史挤回首气泡。
  let replayThrough: number | undefined;
  let streamEnded = false;
  let disposed = false;
  let actionPending = false;
  let actionToken: string | undefined;
  let actionFingerprint: string | undefined;
  // 对话归属绑定 + 服务端对话轮拉齐的一次性过程：所有刷新都等它落定再渲染工作台
  let conversationReady: Promise<void> | null = null;
  // 本页刚提交过修订撤回：随后的 WAITING_APPROVAL → COMPLETED 是回落不是新完成，
  // 桌面通知按此静默（走查观感：撤回后再弹一次「任务已完成」）。观察到状态真正
  // 变化后即清除，不影响之后任何一次真实完成的提醒。
  let revisionWithdrawn = false;

  // ── 合并工作台（B 方案）：五个阶段面板同存于一个页面，阶段间跳转是软切换 ──
  const WORKSPACE_STAGE_SET = new Set<ScreenId>(["data", "model", "experiments", "editor", "complete"]);
  const stageForPath = (path: string): ScreenId | undefined => (
    (Object.entries(ROUTE_BY_GO) as [ScreenId, string][]).find(([, route]) => route === path)?.[0]
  );

  const switchStage = (stage: ScreenId): void => {
    if (!currentView || stage === currentScreen) return;
    currentScreen = stage;
    // 面板显隐、URL pushState 与顶栏铬件由模板层 showWorkspaceStage 完成（事件解耦，避免模块循环依赖）。
    document.dispatchEvent(new CustomEvent("omm:show-stage", {
      detail: {
        stage,
        url: runAwareUrl(ROUTE_BY_GO[stage as keyof typeof ROUTE_BY_GO], currentView.run_id, currentView.project_id),
      },
    }));
    renderWorkspace(root, currentScreen, currentView);
  };

  const navigateTo = (path: string): void => {
    if (!currentView) return;
    const stage = stageForPath(path);
    if (stage && WORKSPACE_STAGE_SET.has(stage) && WORKSPACE_STAGE_SET.has(currentScreen)) {
      switchStage(stage);
      return;
    }
    navigate(path, currentView.run_id, currentView.project_id);
  };

  // 浏览器前进/后退（popstate）由模板层换面板后广播 stage-shown，这里同步投影渲染。
  const onStageShown = (event: Event): void => {
    const stage = (event as CustomEvent<{ stage?: ScreenId }>).detail?.stage;
    if (!stage || stage === currentScreen || !WORKSPACE_STAGE_SET.has(stage)) return;
    currentScreen = stage;
    if (currentView) renderWorkspace(root, currentScreen, currentView);
  };
  document.addEventListener("omm:stage-shown", onStageShown);

  // 开场分析落定：立即重渲染放行计划部分，不等下一次 SSE 刷新
  const onOpeningDone = (): void => {
    if (!disposed && currentView) renderWorkspace(root, currentScreen, currentView);
  };
  document.addEventListener("omm:opening-analysis-done", onOpeningDone);

  const refresh = async (showError = true): Promise<void> => {
    if (disposed || unavailable) return;
    const version = ++refreshVersion;
    try {
      const view = await modelingWorkspaceApi.get(runId, abortController.signal);
      // 操作后的主动刷新可能赶在重试中的旧快照前返回，不允许旧响应把页面倒退。
      if (disposed || unavailable || version < appliedVersion
        || (view.latest_event_sequence ?? 0) < (currentView?.latest_event_sequence ?? 0)) return;
      appliedVersion = version;
      // 首屏快照没有“上一个状态”，此时不提醒：用户刚打开页面，不该被历史状态打扰。
      const previousStatus = currentView?.run_status;
      const showDelivery = currentScreen === "editor" && previousStatus !== undefined
        && previousStatus !== "COMPLETED" && view.run_status === "COMPLETED" && !revisionWithdrawn
        && !document.activeElement?.closest('[contenteditable="true"], textarea, input');
      notifyRunStatusChange({
        runId: view.run_id,
        projectId: view.project_id,
        projectName: view.project_name,
        previous: previousStatus,
        current: view.run_status,
        // 同一运行第二次进入同一状态（G2→G1 两道门、修订第 2 轮完成）要各自提醒
        approvalId: view.pending_approval?.id ?? null,
        eventSequence: view.latest_event_sequence,
        revisionWithdrawn,
      });
      // 撤回标记只管到下一次真实状态变化为止（撤回的回落本身就是那次变化）
      if (previousStatus && previousStatus !== view.run_status) revisionWithdrawn = false;
      // 问题分析产出实际题目后服务端会自动重命名项目：侧栏「最近任务」跟着换名
      if (currentView && currentView.project_name !== view.project_name) {
        void hydrateRecentTasks();
      }
      currentView = view;
      // 终态收过 stream.end 之后运行又活了（「重试当前阶段」把 FAILED 置回 RUNNING、
      // 修订重开把 COMPLETED 置回 WAITING_APPROVAL）：事件流必须重接，否则新一次
      // 尝试的 step.started / llm_call_* / 再次失败一条都到不了页面——徽标停在
      // 「进行中」、执行计划面板停在思考态、CTA 隐藏，看起来就是「点了没反应」
      // （2026-09-05 用户报障，本地库里 RUN_RETRIED 后 28 秒的第二次失败页面全无感知）。
      if (streamEnded && !TERMINAL_RUN_STATUSES.has(view.run_status)) reopenStream();
      // 首个快照到手即绑定对话归属并从服务端拉齐这个运行的全部对话轮（ADR-0016：
      // 记录与生成都在服务端，仍在生成的轮带半截正文回来）；页面层随后把首条
      // 气泡换成该运行的真实题面、重建对话气泡、续接直播。必须先于首次
      // renderWorkspace：规划阶段广播 omm:run-planning 时页面要已经知道服务端
      // 有没有开场轮，否则会重复发起一次开场分析。
      if (!conversationReady) {
        conversationReady = (async () => {
          configureConversation(view.run_id, view.goal);
          const turns = await hydrateConversation(view.run_id);
          if (disposed) return;
          document.dispatchEvent(new CustomEvent("omm:conversation-restore", {
            detail: { runId: view.run_id, goal: view.goal, turns },
          }));
        })();
      }
      // 并发的刷新（SSE 事件触发）同样等对话拉齐，不抢在恢复之前渲染
      await conversationReady;
      if (disposed || unavailable || currentView !== view) return;
      if (showDelivery) switchStage("complete");
      else renderWorkspace(root, currentScreen, view);
      // 五类页面正文（数据画像/方案/实验/论文/交付）：拉取失败或阶段未产出
      // 时保留演示模板，绝不阻断主视图刷新；渲染器内部按 updated_at 幂等。
      void modelingWorkspaceApi.getStageOutputs(runId, abortController.signal)
        .then(outputs => {
          if (!disposed && !unavailable && currentView === view) renderStageContent(root, outputs);
        })
        .catch(() => undefined);
    } catch (error) {
      if (disposed || unavailable || version < appliedVersion
        || (error instanceof DOMException && error.name === "AbortError")) return;
      if (error instanceof WorkspaceApiError && [401, 403, 404].includes(error.status)) {
        unavailable = true;
        eventSource?.close();
        if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
      }
      if (error instanceof WorkspaceApiError && error.status === 404) {
        // 运行已不存在（如本地库重置）时清除活动身份，其余流程页可回到演示态自愈；
        // 当前页仍按错误语义原位提示。启动恢复记录一并清掉，下次开机不再跳向死链。
        if (sessionStorage.getItem(ACTIVE_RUN_KEY) === runId) {
          sessionStorage.removeItem(ACTIVE_RUN_KEY);
          sessionStorage.removeItem(ACTIVE_PROJECT_KEY);
        }
        forgetLastTask(runId);
        hideTaskTodos(root);
      }
      if (showError || unavailable) renderError(root, error);
    }
  };

  const scheduleRefresh = (): void => {
    // 连续的事件不能无限推迟刷新。慢请求期间只合并出一次后续刷新。
    if (disposed || unavailable || refreshTimer !== undefined) return;
    if (refreshing) {
      refreshPending = true;
      return;
    }
    refreshTimer = window.setTimeout(async () => {
      refreshTimer = undefined;
      refreshing = true;
      await refresh(false);
      refreshing = false;
      if (refreshPending) {
        refreshPending = false;
        scheduleRefresh();
      }
    }, 80);
  };

  /**
   * 首屏一次性水合历史事件：REST 分页拉全量，同步喂给活动流（单个任务内上屏、
   * 不重演入场动画），SSE 随后只接实时增量。此前历史靠 SSE 从头逐帧重放，
   * 重进任务时整段轨迹一条条动画加载（2026-08-31 用户报障）。
   * 拉取失败时 lastSequence 维持原样，SSE 按旧路径从头回放兜底，功能不减。
   */
  const hydrateHistory = async (): Promise<void> => {
    try {
      let after = 0;
      for (;;) {
        const { items } = await modelingWorkspaceApi.listRunEvents(runId, after, abortController.signal);
        if (disposed || items.length === 0) return;
        for (const item of items) ingestStreamEvent(root, item, true, runId, abortController.signal);
        const tail = items[items.length - 1]?.sequence ?? 0;
        if (tail <= after) return;
        after = tail;
        lastSequence = Math.max(lastSequence ?? 0, tail);
        if (items.length < 1000) return;
      }
    } catch {
      // 历史拉取失败（网络/权限）：退回 SSE 全量回放，只是入场略慢
    }
  };

  const connectEvents = (): void => {
    if (disposed || unavailable || streamEnded) return;
    // 活动流完全由事件重建：正常路径 hydrateHistory 已拉完历史（lastSequence
    // 就位），这里只接增量；水合失败时 lastSequence 为空，让服务端从头回放兜底。
    // 快照的 latest_event_sequence 不能拿来当首连起点——那等于宣称「历史我都
    // 有了」，结果是重进任务后执行轨迹一片空白。
    replayThrough ??= currentView?.latest_event_sequence ?? 0;
    const url = new URL(`/api/v1/task-runs/${encodeURIComponent(runId)}/events`, window.location.origin);
    if (lastSequence) url.searchParams.set("after", String(lastSequence));
    const source = new EventSource(`${url.pathname}${url.search}`);
    eventSource = source;
    const active = () => !disposed && !unavailable && !streamEnded && source === eventSource;
    const reconnect = (): void => {
      if (!active()) return;
      source.close();
      eventSource = undefined;
      // EventSource 不暴露 HTTP 状态，快照请求负责识别登录过期和任务删除。
      scheduleRefresh();
      reconnectTimer = window.setTimeout(connectEvents, reconnectDelay);
      reconnectDelay = Math.min(reconnectDelay * 2, 10000);
    };
    source.addEventListener("open", () => {
      if (active() && reconnectDelay > 600) scheduleRefresh();
    });
    const onWorkspaceEvent = (event: Event): void => {
      if (!active()) return;
      const message = event as MessageEvent;
      const sequence = Number(message.lastEventId);
      // 只有归属与内容都正确的帧才推进游标，坏帧之后从上一条重新读。
      try {
        const frame = JSON.parse(String(message.data));
        if (!Number.isSafeInteger(sequence) || sequence <= 0 || frame?.sequence !== sequence
          || frame.run_id !== runId || frame.type !== event.type) return reconnect();
        if (sequence <= (lastSequence ?? 0)) return;
        ingestStreamEvent(root, frame, sequence <= (replayThrough ?? 0), runId, abortController.signal);
        lastSequence = sequence;
        reconnectDelay = 600;
      } catch {
        return reconnect();
      }
      scheduleRefresh();
    };
    WORKSPACE_EVENT_TYPES.forEach(type => source.addEventListener(type, onWorkspaceEvent));
    source.addEventListener("stream.end", () => {
      if (!active()) return;
      streamEnded = true;
      scheduleRefresh();
      source.close();
    });
    source.addEventListener("error", reconnect);
  };

  // 终态之后运行被重新打开时重接事件流（after=lastSequence，只接新增量）。两条路
  // 都会走到这里：refresh 看见非终态快照（重试失败阶段）、对话层受理修订成功广播
  // omm:run-reopened（ADR-0013）。
  const reopenStream = (): void => {
    if (disposed || unavailable) return;
    reconnectDelay = 600;
    streamEnded = false;
    eventSource?.close();
    if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
    connectEvents();
  };

  // 已完成的运行被修订要求重新打开（ADR-0013）：服务端在终态时已经发过 stream.end、
  // 这里也把 SSE 关掉不再重连，于是 COMPLETED → WAITING_APPROVAL 这一步页面上什么都
  // 收不到——修订门不出现、状态仍写着「已完成」、也没有「需要你确认」的提醒，直到用户
  // 手动刷新（2026-09-02 无头浏览器走查实测）。对话层受理成功后广播本事件，这里
  // 立刻重新接上事件流并拉一次快照。
  const onRunReopened = (event: Event): void => {
    const detail = (event as CustomEvent<{ runId?: string }>).detail;
    if (disposed || detail?.runId !== runId) return;
    reopenStream();
    void refresh(false);
  };
  document.addEventListener("omm:run-reopened", onRunReopened);

  const onClick = (event: MouseEvent): void => {
    const target = event.target instanceof Element ? event.target : null;
    // 顶栏附件与「更多操作」：真实运行绑定后由这里接管，演示弹层不再出现。
    const headerFiles = target?.closest<HTMLElement>('[data-action="files"]');
    if (headerFiles && currentView) {
      event.preventDefault();
      event.stopPropagation();
      openAttachmentsDialog(currentView);
      return;
    }
    const headerMore = target?.closest<HTMLElement>('[data-action="more"]');
    if (headerMore && currentView) {
      event.preventDefault();
      event.stopPropagation();
      openTaskHeaderMenu(headerMore, currentView, () => void refresh(false));
      return;
    }

    const controlledTarget = target?.closest<HTMLElement>(
      '[data-go], [data-agent-cta], [data-action="continue-paper"], [data-action="download-all"]',
    );
    if (controlledTarget && !currentView) {
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    const download = target?.closest<HTMLElement>("[data-artifact-download]");
    if (download?.dataset.artifactDownload) {
      event.preventDefault();
      event.stopPropagation();
      window.location.href = download.dataset.artifactDownload;
      return;
    }

    const downloadAll = target?.closest<HTMLButtonElement>('[data-action="download-all"]');
    if (downloadAll && currentView) {
      event.preventDefault();
      event.stopPropagation();
      // 有交付包（真实论文在场）就整包下载 zip；否则退回文本清单
      if (downloadAll.dataset.deliveryPackageUrl) {
        window.location.href = downloadAll.dataset.deliveryPackageUrl;
        return;
      }
      downloadArtifactManifest(currentView);
      return;
    }

    const completePaper = target?.closest<HTMLButtonElement>('[data-action="continue-paper"]');
    if (completePaper && currentView) {
      event.preventDefault();
      event.stopPropagation();
      if (currentView.run_status === "COMPLETED") {
        navigateTo(ROUTE_BY_GO.complete);
      }
      return;
    }

    const approvalOption = target?.closest<HTMLButtonElement>("[data-approval-option]");
    if (approvalOption?.dataset.approvalOption && currentView?.pending_approval) {
      event.preventDefault();
      event.stopPropagation();
      // 只记选择、不提交：真正生效仍要点下面那个确认按钮。修订门这一下可能触发
      // 整条下游链路重跑并追加一份配额，不能让「点了个单选」等于「已经开跑」。
      chosenApprovalOption = {
        approvalId: currentView.pending_approval.id,
        optionId: approvalOption.dataset.approvalOption,
      };
      previewPlanChoice(root, chosenApprovalOption.optionId);
      renderAgent(root, currentScreen, currentView);
      return;
    }

    const cta = target?.closest<HTMLButtonElement>("[data-agent-cta]");
    if (cta && currentView) {
      event.preventDefault();
      event.stopPropagation();
      if (actionPending) return;
      const action = actionForScreen(currentScreen, currentView);
      if (action.kind === "navigate" && action.target_route) {
        navigateTo(action.target_route);
        return;
      }
      if (action.kind === "supplement") {
        focusConversationInput(root);
        return;
      }
      if (!["approve", "pause", "resume", "retry"].includes(action.kind)) return;
      if (action.kind === "approve" && !action.option_id) {
        // 多选项审批门（修订门、G2 数据闸门）的选项就摆在按钮上方；「方案页」那句
        // 只对 G1 方案确认成立，对修订门说出来是驴唇不对马嘴。
        const message = shouldOfferOptions(currentView.pending_approval, action)
          ? "请先在上方选项中选定一项，再确认"
          : "请先在当前方案页选择要采用的方案";
        renderError(root, new Error(message));
        return;
      }
      actionPending = true;
      cta.disabled = true;
      cta.textContent = "正在提交…";
      let actionFailed = false;
      const fingerprint = JSON.stringify({
        action: action.kind,
        approval_id: action.approval_id,
        option_id: action.option_id,
      });
      if (!actionToken || actionFingerprint !== fingerprint) {
        actionToken = crypto.randomUUID().replaceAll("-", "");
        actionFingerprint = fingerprint;
      }
      void modelingWorkspaceApi.act(runId, {
        action: action.kind as "approve" | "pause" | "resume" | "retry",
        approval_id: action.approval_id,
        option_id: action.option_id,
        client_token: actionToken,
      }, abortController.signal).then(
        async () => {
          actionToken = undefined;
          actionFingerprint = undefined;
          // 撤回已被服务端受理：紧随其后回落到 COMPLETED 的快照不再当作新完成提醒
          revisionWithdrawn = action.kind === "approve" && action.option_id === REJECT_OPTION_ID;
          await refresh();
          if (disposed) return;
          // 让运行再动起来的动作（重试 / 恢复 / 确认）：视口跟着新一次尝试走——
          // 用户在按钮处点的，反馈就该出现在视线里，而不是让人去找（2026-09-17 报障）。
          if (action.kind !== "pause") armFollowTail(root);
          // 阶段推进体验：方案确认（非退回重做）后直接进入“实验与验证”页跟随执行。
          // 这是用户显式确认动作的延续；ADR-0007 禁止的是“加载时自动跳页”，不适用于此。
          if (
            action.kind === "approve"
            && action.option_id !== "reject"
            && currentScreen === "model"
            && currentView
          ) {
            navigateTo(ROUTE_BY_GO.experiments);
          }
        },
        error => {
          actionFailed = true;
          if (disposed || (error instanceof DOMException && error.name === "AbortError")) return;
          renderError(root, error);
        },
      ).finally(() => {
        actionPending = false;
        if (!currentView) return;
        const currentAction = actionForScreen(currentScreen, currentView);
        cta.disabled = currentAction.kind === "none";
        // 动作生效后运行重新转起来（kind 回到 none）：按钮随之收起，不留「Agent 正在执行」占位
        cta.hidden = currentAction.kind === "none";
        cta.textContent = currentAction.label;
        if (!actionFailed) renderAgent(root, currentScreen, currentView);
      });
      return;
    }

    const goTarget = target?.closest<HTMLElement>("[data-go]");
    const go = goTarget?.dataset.go as keyof typeof ROUTE_BY_GO | undefined;
    if (go && ROUTE_BY_GO[go] && currentView) {
      event.preventDefault();
      event.stopPropagation();
      navigateTo(ROUTE_BY_GO[go]);
    }
  };

  const onKeyDown = (event: KeyboardEvent): void => {
    if (!['Enter', ' '].includes(event.key)) return;
    const target = event.target instanceof Element ? event.target : null;
    // 演示时间线阶段行的键盘导航（与点击同语义：纯导航，带运行身份）。
    const stepLink = target?.closest<HTMLElement>(".focused-activity-list [data-go]");
    const go = stepLink?.dataset.go as keyof typeof ROUTE_BY_GO | undefined;
    if (go && ROUTE_BY_GO[go] && currentView) {
      event.preventDefault();
      navigateTo(ROUTE_BY_GO[go]);
    }
  };

  const onApprovalChange = (event: Event): void => {
    const select = event.target;
    if (!(select instanceof HTMLSelectElement) || !currentView?.pending_approval
      || select.dataset.approvalPicker !== currentView.pending_approval.id) return;
    chosenApprovalOption = { approvalId: currentView.pending_approval.id, optionId: select.value };
    previewPlanChoice(root, select.value);
    renderAgent(root, currentScreen, currentView);
  };
  root.addEventListener("change", onApprovalChange);
  root.addEventListener("click", onClick, true);
  root.addEventListener("keydown", onKeyDown, true);

  // 对话层新增的轮（用户气泡 + 回复块）由页面层直接写进对话区，控制器没有回调可接，
  // 只能观察对话区直接子节点的增减，据此把主操作按钮搬到新的尾部（followConversationTail）。
  // 只看直接子节点：按钮搬进块内是孙节点变化，不会反过来触发自己。
  const conversationHost = conversationScroll(root);
  const tailObserver = conversationHost && typeof MutationObserver !== "undefined"
    ? new MutationObserver(() => {
        if (!disposed) followConversationTail(root);
      })
    : undefined;
  if (conversationHost && tailObserver) tailObserver.observe(conversationHost, { childList: true });

  // 进行中阶段的耗时实时走秒（0.1s 精度由 formatElapsed 决定，500ms 刷新足够平滑）
  const elapsedTicker = window.setInterval(() => {
    root.querySelectorAll<HTMLElement>("[data-elapsed-since]").forEach(cell => {
      const since = Number(cell.dataset.elapsedSince);
      if (Number.isFinite(since)) cell.textContent = formatElapsed(Date.now() - since);
    });
  }, 500);

  const cleanup = (): void => {
    if (disposed) return;
    disposed = true;
    abortController.abort();
    eventSource?.close();
    if (refreshTimer !== undefined) window.clearTimeout(refreshTimer);
    if (reconnectTimer !== undefined) window.clearTimeout(reconnectTimer);
    window.clearInterval(elapsedTicker);
    tailObserver?.disconnect();
    document.removeEventListener("omm:stage-shown", onStageShown);
    document.removeEventListener("omm:opening-analysis-done", onOpeningDone);
    document.removeEventListener("omm:run-reopened", onRunReopened);
    root.removeEventListener("click", onClick, true);
    root.removeEventListener("change", onApprovalChange);
    root.removeEventListener("keydown", onKeyDown, true);
    window.removeEventListener("pagehide", cleanup);
    window.removeEventListener("online", onOnline);
  };
  activeCleanup = cleanup;
  window.addEventListener("pagehide", cleanup, { once: true });

  root.dataset.integrationState = "loading";
  // 同一壳层可能被复用给另一个运行：历史水合标记按本次挂载重新计；活动流状态
  // （已见序号、在途行、首阶段是否落定过）是上一个运行的，不能带进新运行。
  delete root.dataset.streamHydrated;
  if (root.dataset.runId && root.dataset.runId !== runId) streamByRoot.delete(root);
  root.querySelectorAll<HTMLElement>(
    '[data-go], [data-agent-cta], [data-action="continue-paper"], [data-action="download-all"], '
    + '[data-action="files"], [data-action="more"]',
  ).forEach(element => {
    element.dataset.workspaceLoading = "true";
    if (element instanceof HTMLButtonElement) element.disabled = true;
  });
  const initialize = async (): Promise<void> => {
    await refresh();
    if (disposed || unavailable || !currentView) return;
    // 先把 replayThrough 冻结在快照序号上（水合本身会推高 lastSequence，
    // 不能反过来把水合期间产生的新事件也算成历史）。
    replayThrough ??= currentView.latest_event_sequence ?? 0;
    await hydrateHistory();
    if (disposed || unavailable) return;
    // 历史就位、布局不再被整段轨迹顶动：此刻再渲染一次，让审批门的选项列表
    // 按最终位置滚进视野（revealApprovalOptions 在此之前一律不滚也不记账）。
    root.dataset.streamHydrated = "true";
    renderWorkspace(root, currentScreen, currentView);
    connectEvents();
    // 水合期间可能产生新事件，它们已被历史接口取走，首条 SSE 不会再通知。
    if ((lastSequence ?? 0) > (currentView.latest_event_sequence ?? 0)) scheduleRefresh();
  };
  const onOnline = (): void => {
    if (disposed || unavailable) return;
    if (!currentView && root.dataset.integrationState === "error") {
      root.dataset.integrationState = "loading";
      void initialize();
    } else if (root.dataset.streamHydrated === "true") {
      if (!streamEnded && !eventSource) reopenStream();
      scheduleRefresh();
    }
  };
  window.addEventListener("online", onOnline);
  void initialize();
}
