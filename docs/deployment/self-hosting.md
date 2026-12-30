# 自托管运行说明

安装基础服务和数据库见[快速开始](../../README.md#快速开始)。

## 从安装包迁移数据库

源码部署可在仓库根目录执行 `python -m alembic -c backend/api/alembic.ini heads`。用 wheel 安装 API 时，配置与迁移脚本位于该 Python 环境的 `share/openmathmodel/api/`。用同一环境的 Python 定位配置文件。

```sh
python -c "import sysconfig, pathlib; print(pathlib.Path(sysconfig.get_path('data')) / 'share/openmathmodel/api/alembic.ini')"
```

把下面的路径替换为打印出的绝对路径。先设置 `OMM_DATABASE_URL` 指向目标 PostgreSQL 实例，核对当前版本并备份已有数据库，再在维护窗口执行升级。第一条命令只读安装包内的迁移记录，`current` 连接目标数据库。

```sh
python -m alembic -c "/path/to/alembic.ini" heads
python -m alembic -c "/path/to/alembic.ini" current
python -m alembic -c "/path/to/alembic.ini" upgrade head
python -m alembic -c "/path/to/alembic.ini" current
```

确认 `current` 和 `heads` 的版本一致后再启动 API 和 Worker。个人模板从 `0043_method_templates` 起可用，回退到前一版本会删除模板表。独立部署时还需提供[方法库数据快照](../development/method-templates.md#独立部署)。

## Agent 联网查证

| 用户操作 | 部署要求 | 可以看到的结果 |
| --- | --- | --- |
| 勾选输入框下方的「联网搜索」，输入公开 HTTP(S) 链接 | 服务端可访问来源网站即可 | 直接读取网页或文本 PDF，展示标题、链接、正文摘录、查阅日期。网页声明了发布日期时也会展示。 |
| 勾选「联网搜索」，输入问题，例如「全国大学生数学建模竞赛报名时间」 | 允许服务端访问 `mcp.exa.ai` 和来源网站即可。配置 `OMM_BRAVE_SEARCH_API_KEY` 后改用 Brave Search | 每轮最多发起一次搜索，尝试读取两个来源。页面无法读取时标明「仅搜索摘要」。 |

网页输入框的联网选项默认关闭。首页、任务追问和建模提交都按点击发送时的选项执行。关闭时，即使输入链接或「最新公告」也不会发起网页请求。勾选后，程序只从本轮用户原话提取公开检索词。Exa 的免 Key 服务有调用频率限制。[Exa 搜索服务说明](https://exa.ai/mcp)

API 从 `backend/api/.env` 或进程环境读取配置。使用独立 Worker 执行建模时，在 Worker 进程中设置相同环境变量，重启相应进程后生效。`OMM_WEB_RESEARCH_ENABLED=false` 可在整个服务关闭联网。旧 API 客户端省略 `web_search` 字段时沿用文本判定，主动关键词搜索仍需 Brave Key。[Brave Search API](https://brave.com/search/api/)

普通对话和建模追问在「查阅公开来源」中展示本轮资料。建模任务的题意解析会保存有来源的 `web-research.json`，模型规划将已读原文纳入后续论文可引用的资料库。每个来源最多读取 4 MiB，文本 PDF 最多取前 12 页；扫描件、登录页面和需要 JavaScript 才能生成的正文可能无法读取。来源是否支持某项结论仍需对照摘录和原文判断。

## 独立工作流进程

完成数据库迁移后，从仓库根目录启动 API。

```sh
# 在仓库根目录启动控制面。
OMM_AGENT_NODES=real OMM_EXECUTION_MODE=worker .venv/bin/python -m uvicorn omm_api.main:create_app --factory \
  --app-dir backend/api --host 127.0.0.1 --port 8000 \
  --timeout-graceful-shutdown 5
```

`real` 档位要求用户配置可用模型接口。数据库迁移完成后，在第二个终端从同一仓库根目录启动工作流 Worker。两个进程分别从环境读取 `OMM_AGENT_NODES`。

```sh
OMM_AGENT_NODES=real .venv/bin/python -m omm_api.workflow_worker
```

Worker 与 API 使用同一个 PostgreSQL 数据库、产物目录和沙盒工作目录。API 提交任务或确认审批后，Worker 在下一次轮询时领取工作，写回同一份事件日志和阶段产物。多个进程共用 PostgreSQL 推进锁，可部署备用进程。退出信号会停止接收任务并等待当前步骤写完，进程管理器的停止超时应覆盖最长步骤耗时。论文文件导出由 API 的导出线程处理。

`OMM_LANE_PARALLELISM` 控制单个任务在实验或检验阶段同时执行的子问题数，默认值为 `2`。在承担执行职责的 API 或 Worker 进程中设为 `1` 即可串行运行，重启该进程后生效。

### 设备离线排队与运行环境探测

设备主动连接 API，离线期间的作业保存在服务端数据库中。另一台电脑可以使用独立设备包。在源码仓库运行下面的命令生成 ZIP 和 SHA-256，将 ZIP 交给设备使用者。

```shell
python tools/build-device-bundle.py dist/openmathmodel-device.zip
```

在装有 uv 的设备上解压 ZIP，进入解压目录并运行 `uv run --locked python -I device.pyz --doctor`。首次运行会准备 Python 3.12 和隔离环境，输出 JSON 中的 `methods` 与 `languages` 可用于核对本机能力。以下步骤使用独立设备包；已安装项目后端的开发机也可将 `uv run --locked python -I device.pyz` 换为 `python -m omm_api.device_worker`。

设备尚未安装 uv 时，构建平台包，例如 `python tools/build-device-bundle.py dist/device-windows-x64.zip --target windows-x64`。也可指定 `--target linux-x64`（glibc 2.17+）。构建器下载固定版本的 uv 并校验 SHA-256，离线构建可用 `--uv-wheel 文件路径` 指定已下载的同平台 wheel。解压后，在以下命令中用 `.\device.cmd` 或 `sh ./device.sh` 代替 `uv run --locked python -I device.pyz`。设备首次启动仍需取得 Python 3.12 和锁定依赖，已备齐运行时与缓存的设备可离线启动。

服务使用私有 CA 时，在配对和领取命令中加入 `--ca-file ca.pem`，使用管理员提供的 CA 证书及其签发的服务域名。设备已配置 HTTP 代理且私网 API 需要直连时，将该 API 的主机名或 IP 加入设备的 `NO_PROXY`。

只有一台电脑时，可以在宿主机运行 API，在 Linux 虚拟机运行设备包。为两端配置可互访的私有网卡，让 HTTPS 服务监听宿主机的私网地址。虚拟机中的 `--api` 应填写该地址或对应域名，证书的 SAN 须包含所用的 IP 或域名。测试断线时可以保留独立的管理网卡，只关闭通向 API 的业务网卡。已领取的作业在 120 秒租约到期后可以重新领取，恢复业务网卡后可在任务的领取记录中核对两次结果。

1. 用账号登录态调用 `POST /api/v1/executor-devices`，保存返回的 `device_id`。在目标设备运行 `uv run --locked python -I device.pyz --api https://你的服务域名 --pair`，输入十分钟内有效的一次性配对码。将输出的设备令牌保存在设备的密码管理器中。
2. 用同一账号调用 `PUT /api/v1/task-runs/{run_id}/device-probes/{device_id}`。设备离线时作业保持 `queued`。同一任务和设备重复提交会返回同一份作业。
3. 在设备运行 `uv run --locked python -I device.pyz --api https://你的服务域名`，按提示输入令牌。作为后台服务运行时可通过 `OMM_DEVICE_TOKEN` 提供令牌。加 `--once` 可领取一次后退出。
4. 对第 2 步的地址发起 `GET` 查看状态和各语言的可用性、版本及依赖摘要。领取租约为 120 秒，执行期间每 30 秒续约。租约过期可由该设备重新领取，连续三次领取都未完成会标记为 `failed`。

取消建模任务会同步取消待执行的探测。解绑设备使用 `DELETE /api/v1/executor-devices/{device_id}`，令牌立即失效。跨机器连接使用 HTTPS，同机调试支持回环地址上的 HTTP。

执行器启动后会上报可用方法、语言版本、依赖摘要、系统架构及可读取的 CPU 和内存信息。用账号登录态请求 `GET /api/v1/executor-devices` 可查看自己的设备。已上报能力的设备最近 120 秒有联系时显示为 `online`，超时显示为 `offline`。旧客户端首次上报前显示为 `unreported`。执行器默认用 20 秒长轮询按排队顺序领取探测或实验，`--once` 会立即查询一次。

### 导出建模实验供设备离线复算

任务所有者登录后可下载 Python、R 或 MATLAB 实验的复算包。省略 `version` 时使用当前版本，多子问题实验需指定 `lane_id`。以下请求下载第二版 q3 分支复算 `results/total.csv` 所需的脚本与输入。

```http
GET /api/v1/task-runs/{run_id}/stage-outputs/EXPERIMENTING/replay-package?version=2&lane_id=q3&expect=results%2Ftotal.csv&preserve_output_layout=true
```

可重复传入 `expect` 选择多个输出。响应为 ZIP，`X-Content-Sha256` 给出下载内容的摘要。新实验按该版本实际下发的原始表格和直接上游分支的表格打包，保留工作表视图和分支输入路径。执行器按采用产物的 SHA-256 核对输出。需要从头复算上游时，分别下载对应分支。

将下载文件保存为 `experiment.zip`，在已安装的 Windows 设备执行器目录运行以下命令。Linux 用 `sh ./device.sh` 替换 `.\device.cmd`。任务包包含项目原始数据，脚本使用设备账号的文件与网络权限。

```powershell
.\device.cmd --run-task experiment.zip --output result.zip
.\device.cmd --verify-task experiment.zip --result result.zip --replay
```

管理员也可以在后端环境执行 `python tools/verify-raw-experiment-replay.py --run RUN_ID --export-task experiment.zip`，按需添加 `--version`、`--lane` 或 `--expect`。旧记录缺少输入快照时，仅支持按现有资料导出当前实验。缺少输出路径时需显式选择期望文件，此时仅能对照两次复跑。依赖未登记的中间文件、辅助程序或额外软件包的脚本仍可能无法独立运行。[设备执行器操作说明](../../backend/device/README.md)

发行包可在对应平台用 `python tools/verify-device-science.py "设备解压目录"` 验收。该命令分别准备基础和科学环境，随后离线拟合直线、生成图像并从原始输入再次执行，核对输出文件及包版本。缓存已备齐时加 `--offline`。

### 登记设备复算结果

任务所有者可用登录会话将 `result.zip` 作为原始请求体发回项目，最大 34 MiB。服务端从已登记的实验版本重建任务清单，核对原始输入、代码和各输出文件的 SHA-256。记录包括核对时间、匹配的产物 ID 和摘要。设备报告的解释器与依赖信息单独标为 `device_reported_*`。上传的 ZIP 和执行日志只在本次请求中使用。

```http
POST /api/v1/task-runs/{run_id}/stage-outputs/EXPERIMENTING/replay-verifications
Content-Type: application/zip

<result.zip 的二进制内容>
```

已将本次登录会话保存在 `session.cookies` 时，可直接上传。将服务地址和任务 ID 换成实际值。

```shell
curl --fail-with-body -b session.cookies -H "Content-Type: application/zip" --data-binary @result.zip "https://model.example.org/api/v1/task-runs/RUN_ID/stage-outputs/EXPERIMENTING/replay-verifications"
```

`coverage=all_adopted_outputs` 表示该版本、该分支的所有采用产物均匹配。`selected_adopted_outputs` 表示核对了其中一部分，`matched_outputs` 列出实际文件。相同 ZIP 重传会返回首次记录。旧版本缺少可对照的产物摘要时返回 409，结果包的文件或任务清单不符时返回 422。

对同一地址发 `GET` 可查询核对历史，按时间倒序排列，支持 `version`、`lane_id`、`limit` 和 `offset`。删除项目或清理任务时一并清理这些记录。已有部署升级到 Alembic 修订 `0031_replay_verifications` 后可使用这两个接口。

### 在设备上首次执行实验脚本

升级至 Alembic 修订 `0038_first_runtime_returns`。任务所有者可以将新生成的脚本指定给已配对设备。设备离线或缺少对应语言的隔离环境时，作业留在队列，任务所有者可查询状态或取消。[设备端启用与自检](../../backend/device/README.md#领取新生成的实验脚本)

以下路径相对 `/api/v1/task-runs/{run_id}/device-first-runs`，使用任务所有者的登录会话。

| 请求 | 用途 |
| --- | --- |
| `POST /from-artifacts?device_id=…` | 从本次任务的代码产物和所选数据直接入队。请求体见下例。 |
| `POST ?device_id=…` | 已有任务包时，用 `application/zip` 上传。包内脚本使用 `experiment.py` 或 `experiment.R`，输入放在 `data/` 下。 |
| `GET /{job_id}` | 查询状态、领取次数和失败原因。排队或执行中可读 `readiness.message` 了解原因，`readiness.retry_at` 给出环境归还后的最早重领时间（Unix 秒）。 |
| `GET /{job_id}/result` | 下载包含声明产物和 v3 回执的 ZIP。响应头 `X-Result-Sha256` 可用于校验下载。 |
| `POST /{job_id}/cancel` 或 `POST /{job_id}/retry` | 取消待领或执行中的任务。重试失败任务时提交最近一次查询的 `{"expected_attempts":1}`。 |

```json
{
  "code_artifact_id": "art_experiment",
  "inputs": [{"artifact_id": "art_values", "path": "data/values.csv"}],
  "outputs": ["results/metrics.csv"],
  "timeout_seconds": 60
}
```

服务端按已登记文件的实际字节固定摘要，回传时核对租约、任务清单、作业编号及每个输出文件。完成状态表示该设备交回了完整结果。实验结论仍由建模流程验证和采用。

新执行器会在启动脚本时再次探测隔离解释器。若此时环境失效，设备归还原作业并重新自检，约 15 秒后可以重领。环境归还计入领取次数，租约过期次数单独累计。脚本错误和缺少脚本所需依赖仍按各自原因记录。设备清单中的 `first_run_probe.observed_at` 是服务端最近记录该能力声明的时间，超过两分钟的报告会标为过期。

若 `readiness.code` 为 `platform_unsupported`，请将本机 Linux x86_64 虚拟机中的执行器配对，并将其设为后续任务的默认实验设备。已入队作业绑定提交时指定的设备。

在 `GET /api/v1/executor-devices` 中，`first_run_probe.isolated_cuda_preflight` 记录该设备最近上报的容器 GPU 自检。外层 `observed_at` 记录服务端接收声明的时间，内层 `checked_at` 记录设备实际完成检测的时间。本机已登记脚本的 GPU 复算仍使用原生 CUDA 能力。[设备端配置](../../backend/device/README.md#使用-nvidia-gpu-复算)

在已配置 CDI 的 Linux 开发机，可将 `OMM_TEST_ISOLATED_CUDA_IMAGE` 设为本机镜像完整 ID，运行 `python -m pytest -q 'backend/api/tests/test_device_first_worker.py::test_packaged_worker_reports_isolated_gpu[live-gpu]'`。该用例通过打包后的执行器、临时 API 和设备所有者会话验收回传结果。`OMM_TEST_ISOLATED_CUDA_DEVICE` 可指定单张显卡。

### 在另一台设备核对相同实验

在两端的仓库目录运行以下命令。`release` 表示各自设备上已解压的执行器目录。第一台设备生成交接包，然后将交接包复制到接收设备。

```sh
python tools/verify-device-portable.py create release handoff.zip
python tools/verify-device-portable.py receive release handoff.zip --output receiver.zip
# 将 receiver.zip 送回第一台设备，并使用当初发出的 handoff.zip 验证。
python tools/verify-device-portable.py verify-return release handoff.zip receiver.zip
```

默认算例只需 Python 标准库。验证 CUDA 时三条命令均加 `--fixture cuda`，预先装好依赖后可加 `--offline`。接收端独立执行和复算，再将结果与对比报告写入 `receiver.zip`。发出端用保存的原包核验回包哈希、两份执行回执和输出文件。冷复算由接收端报告。物理设备来源需在实测时另行记录。

### 建模流程自动派发设备实验

将 API 数据库升级至 `0040_experiment_default_cuda` 或更新修订，并更新配对设备的执行器。个人账号可将一台已配对设备设为默认实验设备。后续任务在创建时保存所选设备及 CUDA 要求。使用当前账号的登录会话发送以下请求。

| 请求 | 用途 |
| --- | --- |
| `PUT /api/v1/executor-devices/{device_id}/experiment-default` | 无请求体时使用 CPU；提交 JSON `{"requires_cuda":true}` 时要求隔离 GPU |
| `DELETE /api/v1/executor-devices/{device_id}/experiment-default` | 取消这台设备的默认设置 |
| `GET /api/v1/executor-devices` | 查看 `experiment_default` 和 `experiment_default_requires_cuda`，分别表示已选中该设备及已要求隔离 GPU |

也可在创建单次建模任务时指定 `params.device_first_run = {"device_id":"dev_…"}`。默认使用 CPU。对 Python 实验设置 `requires_cuda: true` 后，Harness 会等待指定设备开启隔离 GPU 首跑并通过容器自检，随后自动派单。将整个 `device_first_run` 设为 `false` 可选用服务端的常规实验流程。[设备端配置](../../backend/device/README.md#领取-harness-隔离-gpu-作业)

实验节点把每次工具调用绑定到原步骤及子问题。设备离线时，脚本在队列中等待。设备回传后，Harness 恢复已保存的模型回复和工具结果，并核对指标。审稿复算使用首跑时封存的代码和输入，独立比较指标与每个声明文件的摘要。执行出错或文件比对失败会进入修复流程。工作区保留最终采用的文件。

实验报告的 `sandbox_report.env_fingerprint.execution_device` 记录采用的设备作业、任务清单和结果 ZIP 的 SHA-256，以及隔离方式、架构与实测包版本。隔离 GPU 作业还记录固定镜像、设备选择器和容器内的显卡信息。审稿与独立复算的 `environment_comparison` 单列两次运行的环境差异。

下载阶段复算包时，`preserve_output_layout=true` 会带上首跑时预建的输出目录，适合写入 `results/total.csv` 等子目录的脚本。新版后台复算执行器会自动请求这个选项。每份租约首次下载成功后会固定任务包摘要，同一租约重试可取回相同字节。未携带设备环境记录的旧阶段沿用原任务包格式。

交付 ZIP 的 `manifest.json` 在 `device_executions` 中按子问题保存采用的设备作业和环境。可用清单中的作业 ID 下载原始任务包，再用作业记录核对结果 ZIP。[离线核对已完成的设备首跑](../../backend/device/README.md#离线核对已完成的设备首跑)

自动派发适用于实验阶段的生成、修复及审稿复算。设备脚本从任务卡选取输入表，在 `outputs` 中列出需要回传的相对路径，只打印指标时使用空列表。图件回执当前记录文件完整性，图中文字的布局测量标为未核验。

### 自动派发实验复算

服务端至少升级至 Alembic 修订 `0032_device_replay_jobs`，设备使用支持 `--replay-programs` 的执行器。设置 `OMM_DEVICE_REPLAY_DEFAULT=true` 可为新任务默认开启后台复算。单次任务的 `params.device_replay` 取 `true` 开启，取 `false` 关闭。[设备程序登记](../../backend/device/README.md#自动领取实验复算)

需要在 CUDA 环境复算 Python 脚本时，将 `params.device_replay` 设为字符串 `"cuda"`。设备须同时登记相同源码并通过 CUDA 张量自检才能领取。缺少匹配设备时复算继续排队，主建模流程照常推进。若启动前或脚本失败后的自检发现显卡不可用，作业会自动归还，保留执行重试次数。其他匹配设备可立即接手，原设备在 15 秒后可凭新的自检结果重领。

回验记录中的 `device_reported_environment.cuda` 描述这次执行时可用的 GPU 环境，脚本使用哪些算子由其源码决定。R 分支按原有 R 环境和源码匹配。[设备 GPU 配置](../../backend/device/README.md#使用-nvidia-gpu-复算)

实验阶段保存版本时，每个子问题分别入队。设备离线或暂时没有匹配程序时，建模任务继续撰写和交付。作业的 `requires_cuda` 表示领取时是否还需具备 CUDA 能力。复算成功表示该租约提交的全部采用文件与原版本逐字节匹配。实际执行环境由设备报告。源文件、输入快照或产物路径缺失时，可从作业的 `error` 查看原因。

任务所有者使用登录会话访问 `/api/v1/task-runs/{run_id}/stage-outputs/EXPERIMENTING/replay-jobs`。下表路径相对此地址。

| 请求 | 用途 |
| --- | --- |
| `GET` | 按版本倒序查看作业。可按 `version`、`lane_id` 筛选，使用 `limit`、`offset` 翻页。 |
| `POST ?version=2&lane_id=q3` | 为已有版本补排后台复算。省略分支会排入该版本的所有分支。重复请求返回原作业。 |
| `GET /{job_id}/attempts` | 按领取顺序查看设备、环境摘要、起止时间和结束原因。 |
| `POST /{job_id}/cancel` | 停止该项待领或执行中的复算。 |
| `POST /{job_id}/retry` | 重新调度失败的复算。请求体传入刚查到的领取次数，例如 `{"expected_attempts":3}`。原实验版本与领取历史保留。 |

租约为 120 秒。断线到期后，同一账号的匹配设备可以重领。每轮最多领取三次。明确报告环境不兼容的设备在环境摘要更新后才能再次领取该作业。回传时服务端重新验证设备令牌和租约，相同结果包重传会沿用首次回验记录。

### 在配对设备运行 CSV 实验

上传项目 CSV 后，用账号登录态调用 `POST /api/v1/task-runs/{run_id}/device-experiments/{device_id}`。传入上传接口返回的产物 ID、两列的列名，以及留作评估的末尾行数。例如：

```json
{"method":"linear-regression-v1","input_id":"art_example","x":"投入","y":"产出","holdout_rows":2}
```

同一接口也可核对原始数据的完整性。下面的作业按列名顺序返回数据行数 `rows` 和空白单元格计数 `missing_counts`。可以指定 1 至 16 个互不重复的列名。空字符串和纯空白字符计入缺失，数值 0 和文本 NA 保留为有值；空白记录跳过，列数不一致会报错。

```json
{"method":"csv-completeness-v1","input_id":"art_example","columns":["投入","产出"]}
```

在建模任务的 `params.device_baseline` 中使用这份作业参数，工作流会在实验阶段等待设备结果，按原始 CSV 独立复算，再把报告登记为论文证据。自动选设备时会匹配 `methods`。已有设备升级后可运行 `--doctor` 检查是否包含 `csv-completeness-v1`。

三类作业共用不超过 4 MiB 的 UTF-8 逗号分隔 CSV，所选列须有唯一表头。回归的两列须为有限数值，训练至少需要两行且自变量有变化。末尾的留出行用于比较回归与训练集均值基线的 RMSE。留出行数为 `0` 时使用训练集评估。

使用上节的设备进程领任务。API 和设备分别核对输入字节的 SHA-256。相同任务、设备、输入版本和参数重复提交会返回同一作业。原有仅支持环境探测的设备客户端需更新后才能领取回归实验。

需要按列生成结果表时，用同一接口提交 `csv-views-v1`。每项声明一个 CSV 文件名和有序列名，例如：

```json
{"method":"csv-views-v1","input_id":"输入产物 ID","views":[{"name":"指标明细.csv","columns":["月份","客流量"]},{"name":"收益.csv","columns":["月份","收入"]}]}
```

一次可声明 1 至 4 张表，每张 1 至 16 列，单表上限 8 MiB。文件名由字母、数字、中文、下划线和连字符组成，以字母、数字或中文开头并以 `.csv` 结尾。每张表按原始记录顺序输出，保留空值、引号和单元格内的换行。缺列、重名列和列宽不一致会返回失败原因。

通过 `GET /api/v1/task-runs/{run_id}/device-experiments` 查看运行状态、错误说明及完成后的 `artifact_id` 和 `output_sha256`。报告可通过项目产物列表或 `GET /api/v1/artifacts/{artifact_id}/download` 下载。回归报告含划分、拟合系数和两项误差；完整性报告含列名、行数和各列空白计数。

回传时 API 检查文件摘要、报告格式、参数和领取凭据。需要检验数值时，用登录态调用 `POST /api/v1/task-runs/{run_id}/device-experiments/{job_id}/verify`，服务端会读取登记的原文件和报告并复算。三类作业都可下载复现包离线核验。对于回归报告，也可下载原文件和报告并执行以下命令。

```shell
python -m omm_api.device_regression --input data.csv --report report.json --sha256 <output_sha256>
```

**设备产物回传。** 服务端升级至迁移 `0030_device_execution_events` 后，执行器在领取时声明 `chunked_outputs: true`。回归和完整性作业使用 v3 任务清单，支持 `csv-views-v1` 的设备可领取 v4 自定义结果表清单。清单含固定输入和预期文件。回归作业生成 `report.json` 和 `metrics.csv`，完整性作业还生成 `rows.csv`，记录从 1 开始的数据行序号与该行所选列的空白数，跳过空记录。

执行器向 `POST /api/v1/device-experiments/{job_id}/outputs/{name}/position` 查询该文件的已收字节数和前缀摘要，向同一前缀下的 `chunks` 顺序发送 64 KiB 分块（末块可短）。输入上限 4 MiB，报告 64 KiB，指标表 4 KiB，逐行明细 32 MiB。短暂断网或租约过期后重领时，逐文件核对前缀，仅传剩余字节。

全部上传后向 `POST /api/v1/device-experiments/{job_id}/result` 提交租约和 `outputs` 列表，每项含 `name`、`size_bytes` 和 `sha256`。服务端一次性登记整组文件，相同回执可重试。到 `GET /api/v1/task-runs/{run_id}/device-experiments/{job_id}/attempts` 查看 `output_files`，按产物 ID 下载。复现包保留经复算的原始报告、指标表及已声明的明细。旧设备继续使用单报告、双文件内联回传，或 v2 清单的 `rows/position` 与 `rows/chunks`。

协商 `execution_events: true` 后，执行器向 `POST /api/v1/device-experiments/{job_id}/events` 提交 `lease`、从 1 开始的 `first_seq` 和 `events` 数组。服务端按序号去重。任务状态的 `transfer.attempt_id` 标识本次领取，`received_bytes` 来自服务端分块记录，全部文件开始上传后即可得到 `total_bytes`。设备上报的 `reused_bytes` 是续传时复用的前缀大小。任务指标 `tools.device_experiments.reported_computations_by_source` 分别统计实际计算（`computed`）和读取本地结果（`local_cache`）的已上报次数。

要让建模任务自动采用设备基线，在创建任务的 `POST /api/v1/task-runs` 请求中加入以下参数。CSV 须先上传至当前项目，设备须与项目所有者配对。

```json
{"params":{"device_baseline":{"device_id":"设备 ID","input_id":"CSV 产物 ID","x":"投入","y":"产出","holdout_rows":2}}}
```

省略 `device_id` 时，服务端从本账号已上报且支持该方法的配对设备中，选择最近联系的一台。只有离线设备匹配时，任务固定给该设备并排队。没有匹配设备时，创建接口会给出启动执行器的提示。

任务创建时固定 CSV 版本。确认方案后，实验阶段自动派单。设备回传后，服务端从原始数据复算，把通过核验的报告提供给检验节点和论文证据清单。任务对话可以查询此进度。集成方可读取 `GET /api/v1/task-runs/{run_id}/device-baseline` 的 `phase`、`message`、报告摘要及采用该报告的阶段版本。未配置设备基线时返回 `null`。

设备长期离线时，可把待处理的实验改派给另一台已配对设备。先读取上述状态的 `assignment_version`，再调用 `POST /api/v1/task-runs/{run_id}/device-baseline/reassign`。

```json
{"device_id":"目标设备 ID","expected_version":1}
```

成功后原领取凭据失效，新设备沿用同一份 CSV、列名和留出划分。若并发改派导致版本过期，接口返回 409，可重新读取当前指派。原设备已有可复核的报告时会继续采用原报告。设备执行或复核失败后，也可以修复原设备并通过任务的 `retry` 动作重新领取。

### 查验设备记录与离线复现

以 `/api/v1/task-runs/{run_id}/device-experiments/{job_id}` 为前缀。用账号登录态请求 `GET .../attempts` 可查看每次领取、到期、取消或回传的时间与结果，以及完成报告的最近一次独立核验。领取时设备上报的环境与报告一起登记。升级前的作业保留原报告，缺少环境记录时该字段为空。

请求 `GET .../reproduction-package` 可下载经复核的 ZIP，含原始 CSV、原始报告、清单和标准库复算脚本。下载历史版本时附上 `?attempt_id=领取记录ID`。分享 ZIP 会同时分享输入数据。在解压目录用 Python 3.12 或更高版本运行以下命令，把占位符替换为任务接口返回的报告摘要。

```shell
python -I -S verify.py --report-sha256 <output_sha256>
```

运行指标接口 `GET /api/v1/task-runs/{run_id}/metrics` 中，`tools.device_experiments` 统计设备领取等待、持有租约的时长及各次领取最近一次复核的结果分布。各阶段的 `lane_execution` 按子问题开始和完成事件计算并发峰值与实际平均并行度。缺少完整起止记录的步骤只报告覆盖情况。

### API 健康检查与常驻服务

仓库提供 [API 服务](../../infra/deploy/openmathmodel-api.service) 和 [Worker 服务](../../infra/deploy/openmathmodel-worker.service)。两者默认使用 `omm` 账号及 `/srv/openmathmodel` 目录。先完成迁移，确保服务账号可读代码与 `.env`，可写 `backend/api/data/`。从仓库根目录安装：

```bash
sudo install -m 0644 infra/deploy/openmathmodel-{api,worker}.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now openmathmodel-worker.service openmathmodel-api.service
systemctl is-active openmathmodel-worker.service openmathmodel-api.service
curl --fail http://127.0.0.1:8000/api/health
```

可单独重启 API。Worker 收到停止信号后等待在途步骤结束，配置的 `TimeoutStopSec=infinity` 允许长实验完成。维护时可通过 `journalctl -u openmathmodel-worker -f` 查看推进日志。

### 更新 API 与工作流进程

更新前备份并等待在途步骤完成。独立部署时先停止工作流 Worker，再停止 API。更新代码和依赖、完成 Alembic 迁移与前端构建后，先启动 API 并检查健康接口，再启动同版本的 Worker。已排队的设备作业保存在数据库中，设备恢复连接后可继续领取。当前没有完整应用的镜像发布、集群部署或滚动升级方案。

### 本机多语言建模

在启动 API 和 worker 的进程环境中设置 `OMM_IMPLEMENTATION_LANGUAGES` 可限制 G1 的语言列表，例如 `python,r`。要在本机启用持证 MATLAB，再设置 `OMM_LOCAL_MATLAB=1`；安装位置不在 PATH 或标准目录时可指定 `OMM_MATLAB_EXECUTABLE`。重启相应进程后，G1 按实际探测结果列出语言。运行参数 `cleaning_language`、`memoize_experiments` 与 `matlab_warm` 分别控制清洗语言、确定性试算复用及 MATLAB 试算会话。执行和复核规则见 [ADR-0021](../adr/0021-multi-language-runner-and-code-run.md)。

## 论文草稿同步

登录后，项目编辑器将正文保存到项目草稿。其他设备打开同一项目即可恢复。云端版本已更新时，编辑器保留本页内容并提示选择版本。若看到“云端未同步”，可在连接恢复后点击“立即保存”。阶段论文与交付包保留各自的版本和审批记录。
