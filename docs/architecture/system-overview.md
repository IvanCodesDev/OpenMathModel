# 系统架构

> 状态基线：2026-09-02。本文明确区分“当前运行架构”“独立执行面原型”和“目标部署架构”，避免把规划写成已实现事实。

## 1. 设计目标

- **可恢复**：任务可暂停、审批、重试，并可由事件历史恢复 UI 状态。
- **可复现**：实验最终要绑定数据、代码、环境、参数、随机种子和指标。
- **可追溯**：Agent 阶段、审批、产物和论文结论有统一运行身份。
- **界面稳定**：后端语义进入现有 14 个 Web 页面，不以对接为由重做界面。
- **本地优先、可演进**：本地 PostgreSQL 与内容存储先可用，再平滑替换为服务化底座。

### 多子问题的实验与检验

默认的 `modeling-v2` 在实验和检验阶段分别按读题结果中的 `depends_on` 调度子问题。每个任务默认可同时运行两个已满足依赖的子问题。每个子问题使用独立目录，完成后立即保存结果。下游读取已采用且通过哈希校验的数据表，有空位即可开始。执行进程中断后，从记录中恢复，只补跑未完成的分支。

阶段内所有子问题成功后，执行器按既定顺序汇合并发布一个版本。论文按子问题和产物 ID 核验来源。版本端点 `GET /api/v1/task-runs/{run_id}/stage-outputs/{node}?version=N` 支持附加 `lane_id` 读取该版本中一个子问题的结果。

## 2. 当前物理架构

```mermaid
flowchart LR
  subgraph Web["apps/web"]
    Routes["14 条静态路由"]
    Templates["现有 HTML/CSS 页面模板"]
    TaskStart["新任务控制器"]
    Controller["建模工作台控制器"]
    Account["账户与安全客户端"]
  end

  subgraph API["backend/api"]
    FastAPI["FastAPI"]
    Workspace["ModelingWorkspaceView 投影"]
    Runner["工作流执行器（内嵌或独立进程）"]
    Engine["agents/core 状态机 + 真实/模拟节点"]
  end

  subgraph LocalData["当前数据面"]
    PG[("PostgreSQL")]
    Blob["本地内容寻址 Artifact Store"]
  end

  Routes --> Templates
  Templates --> TaskStart
  Templates --> Controller
  TaskStart -->|"登录 / 创建 Project 与 TaskRun"| FastAPI
  Controller -->|"GET workspace / POST actions"| FastAPI
  FastAPI -->|"SSE"| Controller
  Account -->|"/api/auth /api/account"| FastAPI
  FastAPI --> Workspace
  Workspace --> PG
  FastAPI -->|提交 / 审批| PG
  PG -->|可推进运行| Runner
  Runner --> Engine
  Engine --> PG
  Engine --> Blob
```

当前事实：

1. Web 继续由 `App.tsx` 的路径映射、`OpenMathModelScreen` 和 `openmathmodel-ui.ts` 生成页面。
2. 首页通过 `task-start-controller.ts` 保存草稿，发送时恢复登录并直接创建真实 Project/TaskRun，把 `run_id/project_id` 交给执行页；`/confirm` 是直接访问时的草稿复核入口，共用同一套提交流程。附件支持二进制上传与服务端文本抽取（扫描件经远程 OCR）。账户与安全页面使用正式 API。
3. 六个建模流程页面都会挂载 `modeling-workspace-controller.ts`，仅在 URL 或同标签页 sessionStorage 提供合法运行身份时请求 workspace API。
4. `GET /api/v1/task-runs/{run_id}/workspace` 聚合运行、步骤、待审批项和产物，作为 Agent 左栏与阶段页面状态的共同语义来源；它当前不提供右侧详细正文。
5. Web 首屏取快照，随后订阅 SSE；阶段或产物事件触发快照刷新。
6. API 使用 PostgreSQL（限定数据库，默认连 `tools/pg-dev.ps1` 的本地 5433 实例，schema 以 Alembic 为准）、本地 Artifact Store 和数据库驱动的工作流执行器；SQLite 仅测试夹具作临时隔离库使用。
7. 配置了自定义 API 的用户，六个建模阶段全部由 `agents/skills` 真实节点执行（实验阶段经 `agents/tools` 的 python 沙箱运行生成代码）；未配置或提示词缺失时整链回落 `SimStageNode` 模拟节点。

完整的前后端与 Agent 映射见[前后端与 Agent 工作台对接规范](../development/frontend-backend-agent-integration.md)。

## 3. 当前浏览器主链：新任务创建与工作台恢复

当前浏览器主链已经从首页输入延伸到真实 TaskRun：

```text
首页输入与附件元数据
  → sessionStorage TaskDraft
  → 发送：fetchMe / 现有登录模态续接
  → POST /api/v1/projects
  → POST /api/v1/task-runs（稳定 Idempotency-Key）
  → /task/running?run_id=...&project_id=...
```

`/confirm` 不在首页发送链路上：直接访问时恢复草稿复核，“开始任务”执行同一套提交流程；无草稿时进入显式 `demo=1`，不创建后端资源，也不复用旧 `activeRunId`。API 或身份错误停留在当前页（首页或确认页）并原位显示状态；重新发送未修改的草稿沿用已写回的 `project_id` 与幂等 token，不重复创建。

工作台恢复切片随后以**后端返回的 `run_id`** 为起点，覆盖工作台快照、Agent 时间线与摘要、模型方案审批、SSE 刷新，以及实验/完成页的真实 Artifact 文件清单。五类页面正文投影（`GET /task-runs/{run_id}/stage-outputs`）、附件上传/解析、G2 数据闸门确认、论文导出与完成后修订回合（ADR-0013）也已接入；项目编辑草稿可通过版本校验接口保存；工作流可在独立进程中运行。

```text
URL run_id
  → GET /api/v1/task-runs/{run_id}/workspace
  → ModelingWorkspaceView
  → 现有页面 DOM 适配器
      ├─ 顶部项目名与运行状态
      ├─ 左侧 Agent 时间线、摘要和主操作
      ├─ 右侧阶段状态
      └─ 实验/完成页 Artifact 文件行
  → EventSource /events?after=<latest_sequence>
  → 事件到达后重新获取快照
```

运行身份的实际解析顺序是：URL 显式 `demo=1` 时优先进入演示状态；否则，URL 中存在且格式合法的 `run_id` 优先并写入 `sessionStorage`，URL 未提供 `run_id` 时才读取同一标签页中合法的 `sessionStorage.openmathmodel.activeRunId`。URL 显式提供非法值，或两处都没有合法值时进入 demo 状态并且不请求 workspace API。

`suggested_route` 是导航建议，不是命令。用户打开的流程页与 `active_page` 不一致时，控制器仍在当前页面渲染同一快照，并把主操作降为“前往当前阶段”；只有用户点击后才跳转。错页加载本身不提交 `/actions`，也不推进、审批或改变 TaskRun 状态。

审批链路已经闭环：

```text
MODEL_PLANNING
  → ApprovalRequest(PENDING)
  → workspace.agent.action(kind=approve)
  → Web POST /actions（Idempotency-Key）
  → approval.resolved / run.node_changed SSE
  → workspace 快照刷新
  → Agent 时间线与主操作同步更新
```

事件是增量通知，快照是页面恢复依据。Web 不从 `run.log` 自然语言拼装表格或论文。

## 4. 独立执行进程与文件队列

自托管的 `omm_api.workflow_worker` 从 PostgreSQL 获取可推进的任务，复用控制面的阶段事件与产物投影。API 和 Worker 可分别启动与停止。`backend/worker` 的文件队列与 JSONL 日志用于离线运行和恢复验证。

配置了自定义 API 的用户，六个建模阶段已全部由 `agents/skills` 真实节点执行（实验阶段经 `agents/tools` 的 python 沙箱运行生成代码）；未配置或提示词缺失时整链回落 `SimStageNode`。文档和 UI 仍须把模拟阶段产物标识为模拟，不把它描述为完整生产智能体。

## 5. 数据与事实来源

| 数据 | 当前事实来源 | Web 消费方式 |
|---|---|---|
| 运行生命周期 | `task_runs` | `ModelingWorkspaceView.run_status/active_node` |
| 阶段尝试 | `step_runs` | `pages[].status` 聚合结果 |
| 审批 | `approval_requests` | `pending_approval` 与 `agent.action` |
| 实时通知 | `agent_events` | SSE，`sequence` 单调递增 |
| 文件元数据 | `artifacts` | `artifacts[]` 与下载 URL |
| 二进制内容 | 本地 Blob Store | `/api/v1/artifacts/{id}/download` 下载时校验 SHA-256 |
| 用户头像 | `users.avatar_sha256` + 独立头像内容存储 | `user.avatar_url` 带摘要查询串，`/api/account/avatar` 仅返回本人头像 |
| 页面详细正文 | `stage_outputs`（STEP_SUCCEEDED 最新成功产出的投影） | `GET /api/v1/task-runs/{run_id}/stage-outputs` 五类正文投影 |

领域事件表是执行事实来源，控制面表和 `ModelingWorkspaceView` 是查询投影。UI 不直接读取数据库或 Worker 文件。

## 6. Agent 与页面边界

后端输出语义，前端拥有表现：

- 后端：阶段、状态、纯文本摘要、允许动作、审批 ID、产物引用。
- 前端：HTML、CSS、图标、页面标签、表格布局、编辑器和响应式行为。
- Agent 输出不携带 HTML、CSS 类名或 DOM 选择器。
- 同一 `ModelingWorkspaceView` 同时驱动 Agent 左栏和右侧页面，避免两个区域展示不同阶段。

节点到页面的当前映射：

| 节点 | 页面 |
|---|---|
| `CREATED` / `PROBLEM_ANALYSIS` | `/task/running` |
| `DATA_PREPARATION` | `/workspace/data` |
| `MODEL_PLANNING` | `/workspace/model-plan` |
| `EXPERIMENTING` / `VALIDATING` | `/workspace/experiments` |
| `PAPER_WRITING` | `/workspace/paper-editor` |
| `COMPLETED` | `/task/complete` |

## 7. API 边界

### 7.1 当前已实现

```text
GET  /api/health
POST /api/auth/*
GET/PATCH/POST/DELETE /api/account/*（含 llm-config、privacy-settings、2FA、sessions）
GET/POST/DELETE       /api/account/avatar
POST /api/chat；POST /api/llm/test、/api/llm/models
GET/PUT  /api/usage/*（summary、export、settings）

POST     /api/v1/task-intake
POST/GET /api/v1/projects
GET/PATCH/DELETE /api/v1/projects/{project_id}
POST/GET /api/v1/projects/{project_id}/artifacts

POST/GET /api/v1/task-runs
GET      /api/v1/task-runs/{run_id}
GET      /api/v1/task-runs/{run_id}/steps
GET      /api/v1/task-runs/{run_id}/approvals
POST     /api/v1/task-runs/{run_id}/actions
POST     /api/v1/task-runs/{run_id}/notes
POST     /api/v1/task-runs/{run_id}/revisions
GET      /api/v1/task-runs/{run_id}/workspace
GET      /api/v1/task-runs/{run_id}/stage-outputs
GET      /api/v1/task-runs/{run_id}/metrics（E6 运行指标，按事件日志现算，暂无页面消费）
GET      /api/v1/task-runs/{run_id}/events/history
GET      /api/v1/task-runs/{run_id}/events

POST     /api/v1/artifacts/parse
GET      /api/v1/artifacts/{artifact_id}/download
GET      /api/v1/artifacts/{artifact_id}/text

POST     /api/v1/paper-exports
GET      /api/v1/paper-exports/{export_id}
```

错误信封统一为 `code`、`message`、`request_id`、`details`。当前 TaskRun 创建与 TaskRun `/actions` 使用 `Idempotency-Key`；这不是对所有写接口的统一实现声明。受保护资源按项目 owner 隔离。

### 7.2 已实现的页面语义契约

`packages/contracts/schemas/v1/modeling-workspace-view.schema.json` 是工作台快照事实来源，生成 Python 与 TypeScript 类型。它包含：

- 运行与项目身份；
- 当前节点、当前页面、建议路由；
- Agent 状态、摘要、当前步骤和允许动作；
- 六个流程页面的状态与产物 ID；
- 带状态的产物元数据；只有 `READY` 且具有完整存储引用与哈希的 Artifact 才提供 `download_url`；
- 当前待审批项与最新事件序号。

### 7.3 页面正文契约（已发布，只读投影）

工作台快照解决“当前在哪、Agent 显示什么、可以做什么、有哪些文件”，各阶段正文数据由五类契约经 `GET /api/v1/task-runs/{run_id}/stage-outputs` 提供（STEP_SUCCEEDED 最新成功产出的只读投影，交付清单只列最近一趟产物）：

| 页面 | 契约 | 关键内容 |
|---|---|---|
| 数据准备 | `DatasetProfile` | 指标、问题、预览、清洗记录、字段字典 |
| 建模方案 | `PlanProposal` | 2–3 个角色化方案、假设、符号、实现计划 |
| 实验结果 | `ExperimentSummary` | 指标、图表、稳健性、运行环境、产物分组 |
| 论文编辑 | `DocumentDraft` | 版本、大纲、章节、引用与检查 |
| 最终成果 | `DeliveryManifest` | 摘要、限制、交付文件、哈希与一致性检查 |

每个项目单独保存用户编辑的正文。`GET /api/v1/projects/{project_id}/paper-draft` 返回 `revision` 和 `html`，`PUT` 使用 `base_revision` 校验。并发写入发生冲突时返回 409 及当前版本，清空正文也保留版本号。

Artifact 投影是一份真实文件清单，而不是由前端生成的交付压缩包。`PENDING`、`STALE`、`DELETED` 仍可作为状态行显示，但下载按钮禁用；“导出文件清单”只导出名称、类型、状态、大小与下载地址的文本清单，不创建 ZIP 或合并归档。

### 7.4 桌面工作区

[桌面壳](../../apps/desktop/README.md)加载同一份 Web 构建。独立的本地 Python 进程同时提供静态资源和 API，使用随机回环端口、一次性启动票据和临时会话。窗口只接受该服务的导航。原生菜单管理工作区授权和系统密钥库，主页面没有通用文件系统权限。

桌面服务在所选工作区内独占 SQLite、任务目录和产物存储，复用同一状态机并在本机调度。线上 API 默认交给独立 Worker。两个部署的项目 ID、账户和数据库相互独立。[手动同步](../development/desktop-sync.md)通过项目 API 交换文件，按名称、类型和 SHA-256 去重。云端登录凭据由单独的原生窗口和私有进程管道处理。

## 8. 目标部署架构

目标态才使用下列链路：

```mermaid
flowchart LR
  Clients["Web / Desktop"] --> API["API 副本"]
  API --> PG[("PostgreSQL")]
  API --> Queue["Redis / Job Queue"]
  Queue --> Workers["Worker 池"]
  Workers --> Agent["真实 Agent 节点注册表"]
  Workers --> Object[("S3 / MinIO")]
  Workers --> PG
  PG --> Events["事件通知"]
  Events --> Clients
```

迁移原则：先保持现有 API 与契约不变，再替换执行与存储端口；不以部署升级为由更换页面路由或视觉结构。

## 9. 当前关键缺口

1. 独立 Worker 与内嵌执行器共用 PostgreSQL 推进锁。目前一个进程同时推进多个运行，多个 Worker 进程可互为备用。
2. 真实节点依赖用户配置自定义 API；未配置时仍为 `SimStageNode` 模拟链路。
3. 编辑草稿归属项目，阶段 `DocumentDraft` 与交付快照按运行保存。
4. 题意解析按项目归属读取已上传的图片和 PDF，与对话共用服务端抽取缓存。提示词保留原件 ID、SHA-256 和物理页码。混合 PDF 对缺少文字层的页调用 OCR，未识别的页码随结果记录，OCR 数值和公式须回看原页。表格与其他附件沿用各自的摘要和数据准备流程。
5. Artifact 血缘目前仍未完整投影。
6. 当前 API 自动化已经覆盖排队、待审批、完成态、完成页产物聚合、非 READY Artifact、跨项目异常关联、跨账户 404、删除/清扫链路（PostgreSQL 双方言）与 OpenAPI 组件兼容。web 包无 DOM 测试栈，浏览器自动化仍待补齐；ADR-0013 修订回合已于 2026-09-02 经无头浏览器实机走查验收。

这些项是后续开发清单，不影响当前工作台状态、审批和产物元数据闭环的可用性。
