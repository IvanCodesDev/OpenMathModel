# OpenMathModel

面向数学建模全流程的 Agent 工作台：从读题、数据处理和模型实验，一路推进到结果解释、论文写作与可复现交付。

> [!IMPORTANT]
> 项目仍在持续开发中。当前 14 个 Web 页面及其视觉、布局和交互是产品界面基线；后续开发只在现有页面中接入真实数据，不另建替代页面。登录与账号安全已有 API 对接；项目、任务、步骤、审批（含 G1 方案门、G2 数据闸门与完成后修订回合）、SSE 事件、Artifact、附件解析（扫描件走远程 OCR）、五类阶段正文投影和论文导出 API 均已实现并接入现有页面；工作流可使用独立 Worker 推进，项目论文草稿可跨设备保存。

## 产品预览

![OpenMathModel 当前 Web 首页](./docs/assets/readme-product-home.png)

## 为什么是 OpenMathModel

- **一条任务贯穿全流程**：题目理解、数据准备、方案比较、代码实验、稳健性验证、论文撰写和成果导出不再散落在多个工具里。
- **Agent 过程可见、可控**：使用显式状态机推进任务，支持人工确认、暂停、恢复、重试和事件回放。
- **实验可复现**：数据版本、参数、随机种子、指标、日志和产物都纳入统一运行记录。
- **专业知识可复用**：赛题库、优秀论文库、方法库和数据 Recipe 为后续任务提供结构化上下文。
- **面向本地与云端**：桌面版在本机运行建模服务，Web 版支持自托管。桌面用户可按项目选择是否同步文件。

## 当前实现

| 模块 | 状态 | 已有能力 |
|---|---|---|
| Web | 可运行 | React + TypeScript + Vite，使用现有路由表、页面模板和 DOM 适配器承载 14 个产品页面；首页发送已真实创建 Project/TaskRun 并传播 `run_id`（`/confirm` 为直接访问的草稿复核入口），工作台状态、审批（含修订门）、SSE、Artifact 与五类阶段正文投影已原位接通；项目草稿按版本保存，编辑器提示跨设备写入冲突 |
| API | 可运行 | FastAPI、SQLAlchemy 2、Alembic、会话鉴权、项目与任务、动作幂等、SSE 事件、Artifact 校验与下载 |
| Agent | 六阶段真实节点已接线 | 显式状态机、领域事件、回放恢复；配置自定义 API 后题意解析、数据准备、建模方案、实验（python 沙箱执行生成代码）、检验、论文六阶段全部走真实 LLM 节点，未配置时回落模拟链路 |
| Worker / Tools | 已接入 API 调度 | 独立 Worker 从 PostgreSQL 领取任务，复用工作流执行器；工具层提供隔离工作区、工具允许列表和 Python 子进程执行 |
| Contracts | 可校验与生成 | OpenAPI + JSON Schema，生成 Python 模型与 TypeScript 类型，提供兼容性检查 |
| Data | 管线已建立 | 来源注册、采集、校验、内容寻址、结构化题面与前端知识库快照 |
| Desktop | Windows 已验证，macOS 真机交互待验 | Tauri 2 复用现有 Web 界面，内置 Python 建模服务，支持本地工作区、系统密钥库和按项目同步 |

## 建模主流程

```mermaid
flowchart LR
    A["输入题目与附件"] --> B["解析目标、约束与子问题"]
    B --> C["数据画像、清洗与版本化"]
    C --> D["候选方法比较与人工确认"]
    D --> E["代码生成与实验运行"]
    E --> F["评估、稳健性检查与迭代"]
    F --> G["论文写作、图表与成果导出"]
```

## 快速开始

**桌面版**　请参阅[安装与构建说明](./apps/desktop/README.md)。Windows 安装包内置 Python 和科学计算依赖，项目保存在本地。只有选定项目、指定同步方向并确认后，才会执行[云端文件同步](./docs/development/desktop-sync.md)。

**自行部署 Web 与 API**　按以下步骤安装并启动服务。

### 1. 首次安装

前置条件：Node.js `>= 20`、npm、Python `3.12`。

```powershell
git clone git@github.com:IvanCodesDev/OpenMathModel.git
cd OpenMathModel
npm install
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -e packages/contracts -e agents/core -e agents/harness -e agents/skills -e agents/tools -e "backend/api[dev]"
```

### 2. 启动完整联调（推荐）

数据库限定 PostgreSQL：首次 `.\tools\pg-dev.ps1 init`（免安装用户级实例，port 5433，随后跑一次 Alembic 迁移，见 [`backend/api/README.md`](./backend/api/README.md)）。之后不必再手动启动数据库：统一入口会自动拉起。

登录、账户设置和建模工作台都依赖 API。推荐从仓库根运行统一入口：

```powershell
npm run dev
```

该命令自动确保本地 PostgreSQL（5433）在运行（未运行则拉起），启动 API 并在健康检查通过后启动独立工作流 Worker 和 Web。若复用已有的 API，工作流由原部署推进。浏览器地址以终端输出为准，默认为 [http://localhost:5183](http://localhost:5183)（本项目固定端口，避免与其他本地 Vite 项目挤占默认 5173）。

启动后可单独确认 API：

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/health
```

预期返回包含 `status: ok` 的对象。

`npm run dev:web` 只启动 Vite。它适合查看无需后端的静态模板；若单独使用，登录和工作台 API 请求需要另一个终端先启动 API。

### 3. 手动双终端启动

需要单步调试时，在两个终端分别启动 API 和 Web。`npm run dev:api` 默认在 API 内推进任务。独立部署见[自托管运行说明](./docs/deployment/self-hosting.md)。

```powershell
# 终端 A：API（热重载）。等价于下面那条完整命令，参数已钉死，推荐直接用它：
npm run dev:api

# 手敲时两个参数缺一不可：
# --timeout-graceful-shutdown 必带：页面的 SSE 长连接永不排空，不设上限时 --reload 的
#   优雅停机会无限等待，表现为改代码后 API 失联；
# --reload-dir 必带：不加时 --reload 监视整个当前目录（含 backend/api/data/），沙盒每写
#   一个 .py（steps/*/main.py、experiment.py）API 就重启一次，会把运行中的任务打断——
#   页面上表现为思考行标「本次调用中断」、阶段反复自动重跑却永远跑不完；API 启动日志
#   会以 ERROR（omm.reload_guard）指出这一配置并给出修正命令，页面上不显示开发细节。
.venv\Scripts\python -m uvicorn omm_api.asgi:app --app-dir backend/api --reload --reload-dir backend/api/omm_api --reload-dir agents --timeout-graceful-shutdown 5 --port 8000

# 终端 B：Web
npm run dev:web
```

数据库限定 PostgreSQL：默认连 `tools/pg-dev.ps1` 的本地实例（port 5433），Docker 底座（port 5432）需显式覆盖 `OMM_DATABASE_URL`。API 启动时先探库：连不上且目标是这台本地实例，会自动执行一次 `.\tools\pg-dev.ps1 start`（`OMM_LOCAL_PG_AUTOSTART=false` 可关）；仍连不上则用一行提示退出，而不是抛驱动 traceback。首次使用仍需 `.\tools\pg-dev.ps1 init` 建库。API 文档位于 [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)，完整配置见 [`backend/api/README.md`](./backend/api/README.md)。

### 4. 用真实 `run_id` 验证工作台

以下 PowerShell 流程复用 Cookie 会话，依次完成登录、创建 Project、创建 TaskRun 和读取工作台快照。先在 Web 注册一个未启用 2FA 的开发账户，再替换示例邮箱与密码：

```powershell
$base = "http://127.0.0.1:8000"
$web = "http://localhost:5183" # 若 Vite 选择了其他端口，替换为终端输出地址
$login = Invoke-RestMethod `
  -Method Post `
  -Uri "$base/api/auth/login" `
  -ContentType "application/json" `
  -Body (@{ email = "developer@example.com"; password = "Passw0rd123" } | ConvertTo-Json) `
  -SessionVariable session

$project = Invoke-RestMethod `
  -Method Post `
  -Uri "$base/api/v1/projects" `
  -ContentType "application/json" `
  -Body (@{ name = "本地联调项目" } | ConvertTo-Json) `
  -WebSession $session

$run = Invoke-RestMethod `
  -Method Post `
  -Uri "$base/api/v1/task-runs" `
  -Headers @{ "Idempotency-Key" = "dev-$([guid]::NewGuid())" } `
  -ContentType "application/json" `
  -Body (@{ project_id = $project.id; goal = "完成一次本地建模联调" } | ConvertTo-Json) `
  -WebSession $session

$workspace = Invoke-RestMethod `
  -Uri "$base/api/v1/task-runs/$($run.id)/workspace" `
  -WebSession $session

$run.id
$project.id
$workspace | Select-Object run_status, active_node, suggested_route
"$web/task/running?run_id=$($run.id)&project_id=$($project.id)"
```

随后在已登录同一账户的浏览器中打开最后一行输出的 URL。

这条 API 流程用于独立诊断登录、Project、TaskRun 与 workspace 契约。产品页面中的“首页输入 → 发送（登录续接）→ 创建运行 → 任务执行页”也已使用同一组接口，`/confirm` 保留为直接访问时的草稿复核入口；附件已支持二进制上传与服务端文本抽取（扫描件经远程 OCR，需配置 `OMM_OCR_API_*`，见 `backend/api/.env.example`）。

### 5. 构建与检查

```powershell
npm run check
npm run build
```

### 6. 启动开发基础设施（可选）

PostgreSQL 已随[快速开始](#快速开始)成为必需依赖（免安装路径 `tools/pg-dev.ps1`，无 Docker 即可用）。本节的 Docker 底座提供另一个 PostgreSQL 实例（port 5432，需显式覆盖连接串）以及仅用于目标部署兼容性验证的 Redis 与 MinIO。安装 Docker Desktop 或兼容 Docker Compose v2 的运行时后：

```powershell
.\tools\dev-up.ps1
.\tools\verify-dev-stack.ps1
```

这会启动 PostgreSQL（pgvector）、Redis 和 MinIO。端口、凭据与关闭方式见 [`infra/README.md`](./infra/README.md)。

## 系统架构

![OpenMathModel 系统架构](./docs/assets/readme-system-architecture.png)

_架构图同时呈现当前模块和演进方向；当前实际调用链以文字说明与[系统架构](./docs/architecture/system-overview.md)为准。_

工作流可由 API 进程内的 `RunnerThread` 或独立 Worker 推进。两种方式共用 PostgreSQL 和本地产物存储，跨模块协议由 Contracts 统一约束。部署参数见[自托管运行说明](./docs/deployment/self-hosting.md)。

## 仓库导航

| 路径 | 职责 |
|---|---|
| [`apps/web`](./apps/web) | React Web 产品与 14 个页面 |
| [`apps/desktop`](./apps/desktop) | 桌面版安装、构建与本地运行说明 |
| [`backend/api`](./backend/api) | HTTP、鉴权、任务控制、事件与 Artifact API |
| [`backend/worker`](./backend/worker) | 队列、租约、事件日志与隔离执行；独立工作流进程由 API 包提供入口 |
| [`agents`](./agents) | Agent 内核、技能、工具、Prompt 与评测 |
| [`packages/contracts`](./packages/contracts) | OpenAPI、JSON Schema 和跨语言生成类型 |
| [`datasets`](./datasets) | 数据集目录规范、采集 Recipe、Schema 与样例 |
| [`infra`](./infra) | 本地开发基础设施、部署和可观测性 |
| [`docs`](./docs) | 架构、ADR、实现记录与产品路线图 |

更完整的目录与依赖边界见 [`PROJECT_STRUCTURE.md`](./PROJECT_STRUCTURE.md)。

## 开发校验

```powershell
# Web：类型检查、Lint 与生产构建
npm run check
npm run build

# API 测试
.venv\Scripts\python -m pytest backend/api/tests -q

# 契约自检与生成物一致性
.venv\Scripts\python packages/contracts/validate.py
.venv\Scripts\python packages/contracts/check_compat.py
.venv\Scripts\python packages/contracts/scripts/generate_python.py --check
```

GitHub Actions 还会校验 Web、Python、Agent 运行时与生成的 TypeScript 契约。

## 进一步阅读

- [开发文档总览](./docs/README.md)
- [Web 页面基线与前后端对接规范](./docs/development/web-ui-baseline-and-api-integration.md)
- [系统架构](./docs/architecture/system-overview.md)
- [产品路线图](./docs/product/roadmap.md)
- [仓库结构与依赖边界](./PROJECT_STRUCTURE.md)
- [数据集与采集规范](./datasets/README.md)
- [开发基础设施](./infra/README.md)
- [ADR-0001：Monorepo 边界](./docs/adr/0001-monorepo-boundaries.md)
- [ADR-0006：保留现有 Web 界面并原位接入 API](./docs/adr/0006-preserve-web-ui-and-integrate-api.md)
