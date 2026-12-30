import type {
  CreateProjectInput,
  CreateTaskRunInput,
  ModelingWorkspaceView,
  Project,
  TaskRun,
} from "@openmathmodel/contracts";
import { requestTimeoutSeconds } from "../preferences/network-preferences";
import { autoRetryEnabled } from "../preferences/agent-preferences";
import { fetchJsonWithRetry } from "./fetch-retry";

export interface TaskRunActionInput {
  action: "approve" | "pause" | "resume" | "retry";
  approval_id?: string | null;
  option_id?: string | null;
  client_token?: string | null;
}

/** 步骤运行记录（/steps）：执行轨迹的真实耗时与尝试次数来源。 */
export interface WorkspaceStepRun {
  id: string;
  node: string;
  attempt: number;
  status: string;
  failure_class?: string | null;
  failure_message?: string | null;
  created_at: string;
  started_at?: string | null;
  ended_at?: string | null;
}

interface ErrorEnvelope {
  code?: string;
  message?: string;
  request_id?: string;
}

export class WorkspaceApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId?: string;

  constructor(status: number, payload: ErrorEnvelope) {
    super(payload.message ?? "建模工作台请求失败");
    this.status = status;
    this.code = payload.code ?? "UNKNOWN_ERROR";
    this.requestId = payload.request_id;
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  // 高级设置「请求超时」：超时信号与调用方自己的中止信号并联，谁先触发听谁的。
  const timeoutSeconds = requestTimeoutSeconds();
  const timeout = AbortSignal.timeout(timeoutSeconds * 1000);
  const signal = init.signal ? AbortSignal.any([init.signal, timeout]) : timeout;
  const headers = new Headers(init.headers);
  headers.set("Accept", "application/json");
  let response: Response;
  let payload: unknown;
  try {
    ({ response, payload } = await fetchJsonWithRetry(() => fetch(path, {
      ...init,
      signal,
      credentials: "same-origin",
      headers,
    }), {
      enabled: autoRetryEnabled(),
      method: init.method ?? "GET",
      idempotent: !!headers.get("Idempotency-Key"),
      signal,
    }));
  } catch (error) {
    if (error instanceof DOMException && error.name === "TimeoutError") {
      throw new Error(`请求超过 ${timeoutSeconds} 秒未响应，已中止；可在设置中心「高级设置」调整请求超时。`);
    }
    throw error;
  }
  if (!response.ok) {
    throw new WorkspaceApiError(response.status, (payload ?? {}) as ErrorEnvelope);
  }
  return payload as T;
}

export type TaskIntakeRoute = "start" | "propose" | "clarify" | "reply";
export type TaskIntakeKind = "chat" | "knowledge" | "file_analysis" | "modeling_task";
export type TaskIntakeMissing = "problem" | "objective" | "data";

/** 首页对话里的一轮原话（不含注入的任务 / 附件 / 模式块），随接待判定上送。 */
export interface TaskIntakeTurn {
  role: "user" | "assistant";
  text: string;
}

/** 上一轮接待提议、等用户确认的建模任务（ADR-0024）。 */
export interface TaskIntakePendingTask {
  goal: string;
  domain: string;
}

/**
 * 发送前接待判定的结果（ADR-0024）：route=start 才创建任务（goal 用 task_goal），
 * propose / clarify / reply 由首页对话原地回应。intent 是旧三值、与 route 对齐；
 * route 等字段旧后端没有，读取时按 intent 兜底。
 */
export interface TaskIntakeResult {
  intent: "modeling_task" | "needs_info" | "chat";
  reply: string;
  source: "heuristic" | "judge" | "fallback";
  route?: TaskIntakeRoute;
  understanding?: {
    kind: TaskIntakeKind;
    speech_act: string;
    execution: boolean;
    requires_modeling: boolean;
    continuation: "new" | "continue";
    domain: string;
    missing: TaskIntakeMissing[];
    confidence: number;
  };
  task_goal?: string;
  context_excerpt?: string;
  /** 首页对话模型是否可用；false = 未配置接口，直接展示 reply。 */
  chat_ready?: boolean;
}

/** POST /task-runs/{id}/revisions 的受理回执（ADR-0013）。
 *  `suggested_stage` 是服务端建议的重做起点，已作为审批门里唯一的 recommended 项；
 *  最终起点由用户在审批门拍板，本回执只负责把人带到那道门前。 */
export interface RunRevisionReceipt {
  run_id: string;
  round: number;
  approval_id: string;
  suggested_stage: string;
  note_id: string;
}

/** 修改要求正文上限，与服务端 RunRevisionInput.text 的 max_length 对齐；
 *  超长在前端就拦下来，别等服务端回 422 才告诉用户白写了。 */
export const RUN_REVISION_TEXT_LIMIT = 2000;

/** GET /task-runs/{id}/stage-outputs：五类页面正文（未产出的阶段为 null）。 */
export interface StageOutputsPayload {
  run_id: string;
  problem_frame?: import("@openmathmodel/contracts").ProblemFrame | null;
  dataset_profile: import("@openmathmodel/contracts").DatasetProfile | null;
  plan_proposal: import("@openmathmodel/contracts").PlanProposal | null;
  experiment_summary: import("@openmathmodel/contracts").ExperimentSummary | null;
  document_draft: import("@openmathmodel/contracts").DocumentDraft | null;
  delivery_manifest: import("@openmathmodel/contracts").DeliveryManifest | null;
}

export interface StageVersionInfo {
  version: number;
  schema_id: string;
  content_hash: string;
  status: string;
  created_at: string;
  producer_step_id: string | null;
}

export interface StageVersionHistory {
  run_id: string;
  node: string;
  versions: StageVersionInfo[];
  next_before: number | null;
}

type StageChangeKind = "added" | "removed" | "changed" | "reordered";
export interface StageVersionComparison {
  run_id: string;
  node: string;
  base: StageVersionInfo;
  target: StageVersionInfo;
  lane_id: string | null;
  counts: Record<StageChangeKind, number>;
  changes: Array<{
    kind: StageChangeKind;
    before_path: string | null;
    after_path: string | null;
    before: string | null;
    after: string | null;
    truncated: boolean;
    delta: string | null;
  }>;
  next_offset: number | null;
}

export interface StageAnnotationInput {
  version: number;
  path?: string;
  text: string;
}

export interface StageAnnotation {
  id: string;
  node: string;
  version: number;
  run_id: string;
  path: string;
  content_hash: string;
  text: string;
  revision: number;
  resolved: boolean;
  created_at: string;
  updated_at: string;
}

export interface StageAnnotationAction {
  action: "resolve" | "reopen";
  revision: number;
}

export interface StageAnnotationQuery {
  project_id?: string;
  run_id?: string;
  node?: string;
  version?: number;
  resolved?: boolean;
  offset?: number;
  limit?: number;
}

interface StageOutputVersion {
  run_id: string;
  node: string;
  version: number;
  content_hash: string;
  content: Record<string, unknown>;
  problem_frame: import("@openmathmodel/contracts").ProblemFrame | null;
}

/** 一页原始数据或清洗产物，工作簿另带当前工作表与可选表名。 */
export interface ArtifactPreviewPayload {
  artifact_id: string;
  name: string;
  media_type: string;
  size_bytes: number | null;
  sha256: string | null;
  encoding: string;
  delimiter: string;
  format: "delimited" | "json" | "xlsx";
  offset: number;
  sheet: string | null;
  sheets: string[];
  columns: string[];
  rows: string[][];
  /** 数据行总数；服务端未全量计数（超大文件）时为 null。 */
  row_count: number | null;
  truncated: boolean;
}

export const modelingWorkspaceApi = {
  createProject(input: CreateProjectInput, signal?: AbortSignal, requestToken?: string): Promise<Project> {
    return request<Project>("/api/v1/projects", {
      method: "POST",
      signal,
      headers: {
        "Content-Type": "application/json",
        ...(requestToken ? { "Idempotency-Key": requestToken } : {}),
      },
      body: JSON.stringify(input),
    });
  },

  /** 发送前接待判定（ADR-0024）：服务端绝不报错，判定失败时按本地强证据给出路由。 */
  runTaskIntake(
    input: {
      goal: string;
      has_attachments: boolean;
      /** 浏览器已解析的附件证据（名字+正文摘录）；附件本身不构成「开始建模」 */
      attachments?: { name: string; excerpt: string; characters: number }[];
      /** 首页对话的最近几轮原话（≤12 条）：「好的，开始吧」「就用刚才那个数据」才有所指 */
      history?: TaskIntakeTurn[];
      /** 上一轮接待提议、等确认的任务 */
      pending_task?: TaskIntakePendingTask;
      /** 确认页点了「开始任务」：明确的执行意图 */
      confirmed?: boolean;
    },
    signal?: AbortSignal,
  ): Promise<TaskIntakeResult> {
    return request<TaskIntakeResult>("/api/v1/task-intake", {
      method: "POST",
      signal,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    });
  },

  /** 五类页面正文（数据画像/建模方案/实验总结/论文草稿/交付清单）。 */
  getStageOutputs(runId: string, signal?: AbortSignal): Promise<StageOutputsPayload> {
    return request<StageOutputsPayload>(
      `/api/v1/task-runs/${encodeURIComponent(runId)}/stage-outputs`,
      { signal },
    );
  },

  listStageVersions(runId: string, node: string, options: { before?: number; limit?: number } = {}, signal?: AbortSignal) {
    const params = new URLSearchParams();
    if (options.before !== undefined) params.set("before", String(options.before));
    if (options.limit !== undefined) params.set("limit", String(options.limit));
    return request<StageVersionHistory>(
      `/api/v1/task-runs/${encodeURIComponent(runId)}/stage-outputs/${encodeURIComponent(node)}/versions?${params}`,
      { signal },
    );
  },

  compareStageVersions(runId: string, node: string, base: number, target: number,
    options: { lane_id?: string; offset?: number; limit?: number } = {}, signal?: AbortSignal) {
    const params = new URLSearchParams({ base: String(base), target: String(target) });
    if (options.lane_id !== undefined) params.set("lane_id", options.lane_id);
    if (options.offset !== undefined) params.set("offset", String(options.offset));
    if (options.limit !== undefined) params.set("limit", String(options.limit));
    return request<StageVersionComparison>(
      `/api/v1/task-runs/${encodeURIComponent(runId)}/stage-outputs/${encodeURIComponent(node)}/compare?${params}`,
      { signal },
    );
  },

  createStageAnnotation(runId: string, node: string, input: StageAnnotationInput,
    idempotencyKey: string, signal?: AbortSignal) {
    return request<StageAnnotation>(
      `/api/v1/task-runs/${encodeURIComponent(runId)}/stage-outputs/${encodeURIComponent(node)}/annotations`,
      {
        method: "POST",
        signal,
        headers: { "Content-Type": "application/json", "Idempotency-Key": idempotencyKey },
        body: JSON.stringify(input),
      },
    );
  },

  listStageAnnotations(options: StageAnnotationQuery = {}, signal?: AbortSignal) {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(options)) {
      if (value !== undefined) params.set(key, String(value));
    }
    return request<{ items: StageAnnotation[]; next_offset: number | null }>(
      `/api/v1/stage-annotations?${params}`, { signal },
    );
  },

  getStageAnnotation(id: string, signal?: AbortSignal) {
    return request<StageAnnotation>(`/api/v1/stage-annotations/${encodeURIComponent(id)}`, { signal });
  },

  updateStageAnnotation(id: string, input: StageAnnotationAction, signal?: AbortSignal) {
    return request<StageAnnotation>(`/api/v1/stage-annotations/${encodeURIComponent(id)}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
      signal,
    });
  },

  getStageOutputVersion(runId: string, node: string, version: number, signal?: AbortSignal): Promise<StageOutputVersion> {
    return request<StageOutputVersion>(
      `/api/v1/task-runs/${encodeURIComponent(runId)}/stage-outputs/${encodeURIComponent(node)}?version=${version}`,
      { signal },
    );
  },

  /** offset 是跳过的数据行数。未指定 sheet 时读取第一张工作表。 */
  getArtifactPreview(artifactId: string, rows = 20, signal?: AbortSignal, offset = 0, sheet?: string): Promise<ArtifactPreviewPayload> {
    const params = new URLSearchParams({ rows: String(rows) });
    if (offset) params.set("offset", String(offset));
    if (sheet !== undefined) params.set("sheet", sheet);
    return request<ArtifactPreviewPayload>(
      `/api/v1/artifacts/${encodeURIComponent(artifactId)}/preview?${params}`,
      { signal },
    );
  },

  /** 历史事件一页（首屏一次性水合活动流用；after 为游标，最大页长 1000）。 */
  listRunEvents(
    runId: string,
    after: number,
    signal?: AbortSignal,
  ): Promise<{ items: import("@openmathmodel/contracts").AgentEvent[] }> {
    const params = new URLSearchParams({ after: String(after), limit: "1000" });
    return request<{ items: import("@openmathmodel/contracts").AgentEvent[] }>(
      `/api/v1/task-runs/${encodeURIComponent(runId)}/events/history?${params}`,
      { signal },
    );
  },

  /** 项目列表；默认只含未归档，archived=true 时只看已归档。 */
  listProjects(
    options: {
      archived?: boolean;
      limit?: number;
      offset?: number;
      /** stats = 每项附带最新运行投影与产物计数（服务端一次聚合，切片②）。 */
      include?: "stats";
      /** 按项目名或最新运行目标模糊搜索（大小写不敏感）。 */
      q?: string;
      /** 按最新运行归桶：active = 未到终态；done = 已完成。 */
      state?: "active" | "done";
    } = {},
    signal?: AbortSignal,
  ): Promise<{ items: Project[]; total: number }> {
    const params = new URLSearchParams({ limit: String(options.limit ?? 50) });
    if (options.archived) params.set("archived", "true");
    if (options.offset) params.set("offset", String(options.offset));
    if (options.include) params.set("include", options.include);
    if (options.q) params.set("q", options.q);
    if (options.state) params.set("state", options.state);
    return request<{ items: Project[]; total: number }>(`/api/v1/projects?${params}`, { signal });
  },

  /** 当前用户的运行列表（创建时间倒序）；传 projectId 只看单个项目（运行历史）。 */
  listTaskRuns(
    limit = 20,
    projectId?: string,
    signal?: AbortSignal,
  ): Promise<{ items: TaskRun[]; total: number }> {
    const params = new URLSearchParams({ limit: String(limit) });
    if (projectId) params.set("project_id", projectId);
    return request<{ items: TaskRun[]; total: number }>(`/api/v1/task-runs?${params}`, {
      signal,
    });
  },

  /** 项目维护：重命名与归档/取消归档（侧栏「最近任务」的操作菜单）。 */
  updateProject(
    projectId: string,
    input: { name?: string; archived?: boolean },
    signal?: AbortSignal,
  ): Promise<Project> {
    return request<Project>(`/api/v1/projects/${encodeURIComponent(projectId)}`, {
      method: "PATCH",
      signal,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
    });
  },

  /** 删除项目及其全部运行与产物；不可恢复，仅隐藏请用归档。 */
  deleteProject(projectId: string, signal?: AbortSignal): Promise<void> {
    return request<void>(`/api/v1/projects/${encodeURIComponent(projectId)}`, {
      method: "DELETE",
      signal,
    });
  },

  createTaskRun(
    input: CreateTaskRunInput,
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<TaskRun> {
    return request<TaskRun>("/api/v1/task-runs", {
      method: "POST",
      signal,
      headers: {
        "Content-Type": "application/json",
        "Idempotency-Key": idempotencyKey,
      },
      body: JSON.stringify(input),
    });
  },

  get(runId: string, signal?: AbortSignal): Promise<ModelingWorkspaceView> {
    return request<ModelingWorkspaceView>(
      `/api/v1/task-runs/${encodeURIComponent(runId)}/workspace`,
      { signal },
    );
  },

  steps(runId: string, signal?: AbortSignal): Promise<{ items: WorkspaceStepRun[] }> {
    return request<{ items: WorkspaceStepRun[] }>(
      `/api/v1/task-runs/${encodeURIComponent(runId)}/steps`,
      { signal },
    );
  },

  /** 运行中追加补充要求（§11.3 方案 A）：落库后在后续每次节点执行时注入提示词。
   *  运行已到终态时服务端返回 409 RUN_FINISHED，由调用方如实向用户说明。 */
  postRunNote(
    runId: string,
    text: string,
    scope = "global",
    signal?: AbortSignal,
  ): Promise<{ id: string }> {
    return request<{ id: string }>(`/api/v1/task-runs/${encodeURIComponent(runId)}/notes`, {
      method: "POST",
      signal,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, scope }),
    });
  },

  /** 对已完成的运行提出修改要求（ADR-0013）：重开运行并挂审批门等用户确认重做起点。
   *  本接口只受理不推进——真正重跑要等用户在审批门里选定起点。
   *  409 分三种：RUN_NOT_COMPLETED（运行还没跑完）、REVISION_LIMIT_REACHED（三轮已满）、
   *  以及 /notes 那边的 RUN_FINISHED（终态但不是 COMPLETED，如失败/取消），调用方分别给话。 */
  postRunRevision(
    runId: string,
    text: string,
    signal?: AbortSignal,
  ): Promise<RunRevisionReceipt> {
    return request<RunRevisionReceipt>(
      `/api/v1/task-runs/${encodeURIComponent(runId)}/revisions`,
      {
        method: "POST",
        signal,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      },
    );
  },

  act(runId: string, input: TaskRunActionInput, signal?: AbortSignal): Promise<unknown> {
    const idempotencyKey = input.client_token ?? crypto.randomUUID().replaceAll("-", "");
    return request(`/api/v1/task-runs/${encodeURIComponent(runId)}/actions`, {
      method: "POST",
      signal,
      headers: {
        "Content-Type": "application/json",
        "Idempotency-Key": idempotencyKey,
      },
      body: JSON.stringify({ ...input, client_token: idempotencyKey }),
    });
  },
};

export const WORKSPACE_EVENT_TYPES = [
  "run.created",
  "run.status_changed",
  "run.node_changed",
  "run.log",
  "step.started",
  "step.succeeded",
  "stage.output.updated",
  "step.failed",
  "approval.requested",
  "approval.resolved",
  "artifact.published",
  "paper.export.finished",
] as const;
