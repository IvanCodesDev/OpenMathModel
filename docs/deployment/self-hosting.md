# 自托管运行说明

安装基础服务和数据库见[快速开始](../../README.md#快速开始)。

## Agent 联网查证

| 用户操作 | 部署要求 | 可以看到的结果 |
| --- | --- | --- |
| 勾选输入框下方的「联网搜索」，输入公开 HTTP(S) 链接 | 服务端可访问来源网站即可 | 直接读取网页或文本 PDF，展示标题、链接、正文摘录、查阅日期。网页声明了发布日期时也会展示。 |
| 勾选「联网搜索」，输入问题，例如「全国大学生数学建模竞赛报名时间」 | 允许服务端访问 `mcp.exa.ai` 和来源网站即可。配置 `OMM_BRAVE_SEARCH_API_KEY` 后改用 Brave Search | 每轮最多发起一次搜索，尝试读取两个来源。页面无法读取时标明「仅搜索摘要」。 |

网页输入框的联网选项默认关闭。首页、任务追问和建模提交都按点击发送时的选项执行。关闭时，即使输入链接或「最新公告」也不会发起网页请求。勾选后，程序只从本轮用户原话提取公开检索词。Exa 的免 Key 服务有调用频率限制。[Exa 搜索服务说明](https://exa.ai/mcp)

API 从 `backend/api/.env` 或进程环境读取配置。使用独立 Worker 执行建模时，在 Worker 进程中设置相同环境变量，重启相应进程后生效。`OMM_WEB_RESEARCH_ENABLED=false` 可在整个服务关闭联网。旧 API 客户端省略 `web_search` 字段时沿用文本判定，主动关键词搜索仍需 Brave Key。[Brave Search API](https://brave.com/search/api/)

普通对话和建模追问在「查阅公开来源」中展示本轮资料。建模任务的题意解析会保存有来源的 `web-research.json`，模型规划将已读原文纳入后续论文可引用的资料库。每个来源最多读取 4 MiB，文本 PDF 最多取前 12 页；扫描件、登录页面和需要 JavaScript 才能生成的正文可能无法读取。来源是否支持某项结论仍需对照摘录和原文判断。

## 独立工作流进程

`real` 档位要求用户配置可用模型接口，缺失时任务显式失败；开发体验可使用默认 `mixed` 档位。默认由 API 内嵌执行器推进。独立部署时，先运行数据库迁移，在所有 API 实例上设置 `OMM_RUNNER_ENABLED=false`，再在相同版本、相同虚拟环境中启动以下常驻进程。

```sh
OMM_AGENT_NODES=real python -m omm_api.workflow_worker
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

对于已产生文件的 Python/R 实验，自托管管理员也可以导出当前阶段的脚本和原始表格，在设备上离线复算。在能读取项目数据库与产物目录的后端环境运行以下命令。

```shell
python tools/verify-raw-experiment-replay.py --run RUN_ID --export-task experiment-task.zip
```

多分支实验加 `--lane 分支标识`。新记录按阶段采用清单导出，保留文件相对路径，并将原产物的 SHA-256 写入任务清单。可重复使用 `--expect results/total.csv` 选取需要逐字节核对的文件。旧记录缺少路径时须显式指定输出，此时可以检查复跑的一致性。任务包只带固定版本的脚本和原始表格（含工作表视图）。若脚本还依赖清洗中间文件、辅助程序或额外软件包，原始输入复算可能因缺少依赖而失败。

解压任务包后，用设备执行器的 `--run-task task.json --output result.zip` 运行，再用 `--verify-task task.json --result result.zip --replay` 复核。脚本使用设备账号的文件与网络权限。配对设备自动领取的作业范围见下文。[设备执行器操作说明](../../backend/device/README.md)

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

### 更新 API 与工作流进程

更新前备份并等待在途步骤完成。独立部署时先停止工作流 Worker，再停止 API。更新代码和依赖、完成 Alembic 迁移与前端构建后，先启动 API 并检查健康接口，再启动同版本的 Worker。已排队的设备作业保存在数据库中，设备恢复连接后可继续领取。当前没有完整应用的镜像发布、集群部署或滚动升级方案。

## 论文草稿同步

登录后，项目编辑器将正文保存到项目草稿。其他设备打开同一项目即可恢复。云端版本已更新时，编辑器保留本页内容并提示选择版本。若看到“云端未同步”，可在连接恢复后点击“立即保存”。阶段论文与交付包保留各自的版本和审批记录。
