# Agent Evals

固定回复用于核对引擎控制流。真实模型的质量评测使用独立的题目、模型记录和裁判回执。

## H8 · MM-Bench

从仓库根目录使用项目 Python 运行下列命令。工具固定了上游 Git 修订与文件清单，首次读取时验证原始文件并将它们缓存到 `datasets/raw/mmbench/`。加在子命令前的 `--offline` 允许重复使用本地缓存。[上游数据与评分器](https://github.com/usail-hkust/LLM-MM-Agent/tree/74d84f393a0557d41ae45a01625d15e0d61df983/MMBench)

```shell
python tools/mmbench.py inventory --verify-inputs --out runs/evals/mmbench/inventory.json
python tools/mmbench.py prepare 2024_C --out runs/evals/mmbench/cases/2024_C
python tools/mmbench.py baseline 2024_C --out runs/evals/mmbench/baseline/2024_C
```

`inventory` 列出全部 111 道题、题面指纹、附件数量、缺件以及沙箱限制。加 `--verify-inputs` 会下载并逐个校验满足提交条件的题目附件。`prepare` 保存题面和该题数据目录，重复执行时重新校验已有文件。上游另提供 2024_C 和 2024_D 两份示例解答，可作为同题基线。

### 发起建模与导出

本机设置 `OMM_BENCH_SESSION` 为项目所有者的登录会话值。以下命令将已校验的材料上传到指定项目，创建真实建模任务。模型调用使用该账号的建模配置。`--max-model-calls` 限制整次基准任务的成功回复数，恢复任务后从已记录的用量继续计数。复用同一个 `--state` 文件可继续此前的提交。

```shell
python tools/mmbench.py --offline submit 2024_C --prepared runs/evals/mmbench/cases/2024_C --api http://localhost:8000 --project PROJECT_ID --state runs/evals/mmbench/submission.json --max-model-calls 80
python tools/mmbench.py --offline progress 2024_C --run RUN_ID --out runs/evals/mmbench/progress.json
python tools/mmbench.py --offline export 2024_C --run RUN_ID --out runs/evals/mmbench/candidate/2024_C
```

在项目里按正常流程完成任务。评测运行关闭本项目的历年赛题、论文卡片检索，清单中只上传该题的题面和数据。导出命令在可读取服务端数据库和产物目录的机器上运行，沿用 `OMM_DATABASE_URL` 等部署配置。它核对原始附件、已采用的六个阶段版本、选定方案、各分支脚本和交付论文。输出目录包含官方格式的 `solution.json` 和保存运行、模型用量及产物指纹的 `source.json`。使用新目录保存另一版解答。

`progress` 核对题面和原始附件，记录已采用阶段的版本与哈希、缺少的阶段、失败原因和模型用量。`lane_execution` 按尝试列出已完成的子问题（`completed_lane_ids`）、完成记录中明确缺少独立审稿结论的子问题（`unreviewed_lane_ids`），以及失败事件点名的子问题（`failed_lane_id`）。旧记录未说明审稿状态时不作推断。`sandbox` 统计含清洗与复跑在内的执行次数、失败和中断。只有已完成的解答才能导出和评分。

### 裁判与同题对比

先用 `prompts` 检查将发送的四份裁判输入。裁判显式通过 `judge` 启动，两边需使用相同的端点、模型和参数。在线服务的密钥放在 `OMM_BENCH_JUDGE_KEY`，本地兼容端点可使用回环 HTTP。每份解答需要四次有效裁决。评分回执逐维保存，重试复核已完成维度，仅请求剩余维度。

```shell
python tools/mmbench.py prompts 2024_C --solution runs/evals/mmbench/candidate/2024_C --out runs/evals/mmbench/candidate-prompts.json
python tools/mmbench.py judge 2024_C --solution runs/evals/mmbench/candidate/2024_C --url https://api.openai.com/v1 --model gpt-4o
python tools/mmbench.py judge 2024_C --solution runs/evals/mmbench/baseline/2024_C --url https://api.openai.com/v1 --model gpt-4o
python tools/mmbench.py --offline compare --candidate runs/evals/mmbench/candidate --baseline runs/evals/mmbench/baseline --case 2024_C --require-complete --out runs/evals/mmbench/report
```

评分器采用固定上游版本的四组提示词。该版本的官方加载器只把 `tasks` 传给裁判，顶层题面保存在解答中用于核验身份。每个维度的两项细则各计 1–10 分。对比按同一批配对题计算候选与基线均值和差值，输出 JSON、Markdown 和双方缺评题号。省略 `--case` 时按全库统计覆盖率，`--require-complete` 要求全部选题都有双方回执。

本机 llama.cpp 裁判偶尔会漏写评分标签。两边都可在 `judge` 加 `--llama-score-tags`，让解码器按上游格式输出两组理由和整数分数。理由和分值由模型生成，回执记录格式约束的 SHA-256。约束不同的两组评分不能配对。

### 本机 MM-Bench 实测

固定题库版本 `74d84f393a0557d41ae45a01625d15e0d61df983`，以 Qwen2.5-7B-Instruct Q4_K_M 为裁判，温度 0.7、top_p 0.9，采用上述评分标签约束。表中各项满分为 10，均分对四维等权。

| 解答 | 问题分析 | 建模严谨性 | 实用与科学性 | 结果与偏差分析 | 均分 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2024 C 温网 · OpenMathModel 续跑组 | 6 | 5 | 6 | 8 | **6.25** |
| 2024 C 温网 · 公开基线 | 8 | 7 | 9 | 9 | **8.25** |
| 2024 D 五大湖 · 公开基线 | 8 | 7 | 9 | 8 | 8.00 |

温网续跑组完成 1/1 道登记题的同题配对，四维均分比公开基线低 2.00 分。该组在评分前选定原始组的 512 次调用检查点，复制后追加 387 次，累计 899/1,536 次。候选来自正式交付的运行，导出时核对了原始附件、采用的六个阶段版本、论文和七份实验源码。两份解答使用相同题面、裁判和评分规则。[完整配对报告](reports/mmbench-2024-c-local.json)

温网第二轮复检中，五个子问题产生了 19 项稳健性检查，12 项通过、7 项未通过，另两个子问题没有产出结构化检查结果。交付稿共 7 章、48 页，终稿审计保留了 44 项发现，其中包括 32 项证据缺口和 3 项未完成的语义核查。五大湖仅有公开基线分数。这次开发验收的配对均分只覆盖温网这一题。

#### 原始组与独立高预算组记录

原始组的六次独立建模运行均完成读题、数据准备和方案选择。下表的调用数含同一运行从检查点继续的记录。原始组两道题均缺交付稿，配对覆盖为 0/2。

| 赛题 | 本机建模模型 | 完成的模型调用 | 已完成实验子问题 | 最终停点 |
| --- | --- | ---: | ---: | --- |
| 温网 | Qwen2.5 7B / Coder 7B | 144 | 0 | 把超过 24 小时的时长按钟点解析。 |
| 温网 | gpt-oss-20b MXFP4 | 41 | 1 | 第一项复跑成功，第二项过滤后训练集为空。 |
| 温网 | Qwen3-Coder-30B-A3B Q4_K_M | 512 | 7/7 | 第七次实验的七项均复跑一致，其中四项被独立审稿驳回，三项未形成审稿结论。随后完成六项检验流程，第七项触及整次运行的调用上限。 |
| 五大湖 | Qwen2.5 7B / Coder 7B | 207 | 0 | 未产出可复核指标。旧运行超过 180 次额度，修复后重试被限额拦下。 |
| 五大湖 | gpt-oss-20b MXFP4 | 32 | 0 | 第一项实验的末 4 次请求均正常结束，接口返回的正文和工具调用均为空。 |
| 五大湖 | Qwen3-Coder-30B-A3B Q4_K_M | 512 | 5/6 | 第十五次执行完成前五项，第六项触及整次运行的模型调用上限。前五项未取得独立审稿通过且复跑一致的联合记录。 |

另登记一组本机评测，每题上限 1,536 次成功模型调用。两题均以新的数据库和运行编号从读题开始，沿用同一建模模型、题面、附件和裁判配置。公开基线评分文件逐字节复用。两组各自记录调用数、失败和配对结果。

| 1,536 次组首次执行 | 已用调用 | 实验进展 | 停点 |
| --- | ---: | --- | --- |
| 温网 | 153 | 完成前三项 | 第四项的分组回调读取不到发球方字段 `server`。 |
| 五大湖 | 117 | 完成前两项 | 第三项拼表后向单列 `Date` 写入了多列数据。 |

两题各从失败检查点重试一次，调用数继续累计。温网达到 305/1,536，完成 5/7 个实验子问题，在第六项调用当前 pandas 不支持的 `fillna(method="ffill")` 时停止。五大湖达到 141/1,536，重试的第一项读取了缺少 `01-` 前缀的工作表路径。

温网随后保留已完成的五项实验及各自的审稿意见，从第六项续跑了三次。前两次因合表产生同名指标列而停止，第三次在测试集选取了尚未生成的特征。该独立组最终累计 325/1,536 次调用，五大湖为 141/1,536，配对覆盖仍为 0/2。

五大湖第三次实验尝试完成了 3/6。回放第一项脚本时，执行前检查定位到全量水位均值进入验证误差的两行代码。独立复验中，30B 模型用 2017 年以前的 204 个月份观测拟合一个常数，在 2017 年的 12 个观测上得到 RMSE 0.569813；仅改变验证期水位后，训练均值不变。第 4 项的局部合表修复也通过逐值核对，五张表共有 276 个年月键和 1,380 个值。这两项局部复验单独记录，不计入候选稿评分。

第五次尝试将工作表编号 03 拼成了 02。用其路径生成代码局部复验时，30B 模型先列目录，再根据失败源码的 SHA-256 提交替换。五张湖泊表各读到 23 行，复跑结果一致。

第六次尝试后，沙盒在 pandas 报错回执中给出对应行的等价写法。在该次完整脚本的独立兼容性复验中，30B 模型只修改了填充调用。修复后的结果表在空工作区复跑时逐字节一致。该脚本用 2017 年验证水位同时拟合和评分，基线也使用了验证水位均值。执行前检查现可定位该基线误差；此次复验不计入实验通过数或候选评分。

第七次尝试的第四项脚本有两处旧版 RMSE 调用，且只取了 2017 年第一条水位观测。修复后在空工作区复验，12 个月的真值与两组预测逐项符合独立复算。按原脚本使用全部非 2017 年数据训练，线性回归基线的 RMSE 为 0.516198 米，历史均值方案为 0.543734 米。

第八次在第一项选中了零列。第九次的第一项脚本给空观测赋 RMSE 0，新检查在该脚本第 109 行将其退回修复。第二项请求为 32,773 token，本机模型窗口为 32,768。用同一模型的分词器回放最后一轮修复中的 11 条助手消息，精简过期源码及未执行的多余调用后，消息正文从 17,560 降至 3,628 token。这里仅计助手历史，整题尚未产出候选稿。

第七次的第二项结果表缺月份，第四项按行对照原表时，12 个月的真值均错位。仅把 2017 年安大略湖真值调高 3 米，旧基线的 12 个预测也都升高 3 米。独立复验改用 2017 年以前的 204 个月训练，以其他四湖的同月水位估计安大略湖水位，并按年月交付。改变验证真值后预测保持不变。12 个月的 RMSE 为 0.251231 米，打乱行序后复算一致。独立评分脚本会拒绝缺月、额外的重复月份、无效月份和真值被修改的表格。此项只验证同期水位估计。

第十次第二项把安大略湖 2017 年 12 月的 74.77 米用作五湖各自的真值，并用这些值的均值拟合基线。原表仅 1/5 行相符。回放该脚本时，更新后的执行器在第 112 行退回修复。第三项按行横拼 11 张表后生成了重名的年份列。独立合表复验使用清洗后的 CSV，覆盖 2000—2022 年的 276 个年月键，2,544 个非空值、492 个空格均与清洗输入相符，打乱行序后结果一致。上传的 XLSX 有 2,548 个实测值、488 个缺测格。按工作表与年月逐格复核，清洗少保留了 8 个实测值，并填补了 4 个原始缺测格。调度优化仍需单独验证。

第三项模型在读表请求后自行续写了表格，下一轮请求达到 33,043 token，超过本机 32,768 的窗口。回放该条真实回复，更新后的流式接收器在第 132 个字符所在的事件识别出模拟回执并结束读取。按同一个模型的分词器计算，该条回复原有 20,883 token，下一轮只需保留读表调用的 32 token。

第十一次第一项的首版脚本报告覆盖五组湖泊水位。结果表有 23 行、97 列，圣克莱尔湖的 12 个月份列全部缺失，6 张河流表读入后均未参与计算。该版复跑一致，独立审稿驳回。回放两次相同脚本和中间一次读表请求，三条助手消息的正文由 2,773 降至 1,496 token，三份工具回执均保留。

修复稿在找不到实测水位时改取目标值，5 行均写成 175 米、偏差为零。复跑仍一致，第二轮审稿再次驳回。第二项连续生成重复注释，使下一次请求达到 33,765 token，超出 32,768 的窗口。用本轮两段真实输出回放，流式接收器分别在 3,048 / 2,740 token 停止，原回复分别有 20,379 / 22,701 token。非流式格式重试保留首尾及指纹，两条未执行源码的助手历史分别占 1,057 / 968 token。

单独复验第一项的观测数据时，给定五组水位节点的表号，纠正渥太华河与圣劳伦斯河测站的上下游端点后，本机 30B 模型从上传原表生成了 5 组水位、6 条河流的 3,036 行记录。单位、端点、2,548 个实测值和 488 个缺测格均通过核对。打乱 11 张表，并把 2017 年 1 月尼亚加拉河流量增加 17 m³/s，只有对应观测发生变化。本项验证限于观测数据和流向，水位调度算法及整题评分尚待验证。

本机 30B 模型的读表恢复测试把窗口设为 2,048 token。服务端拒绝了 7,130 token 的请求；harness 缩短已读片段后继续，同一张表只读一次，返回苏必利尔湖 2000 年 1 月水位 183.16 米，与原表一致。

从第十一次实验检查点单独重跑第二项，两次均越过原有窗口报错。首次使用 41 次模型调用，脚本将模型与基线误差写死为 0 和 10，两轮审稿驳回。加入执行前检查后复测，写死的误差被当场退回。30 次调用后产出 5 行结果，均为原表的 2017 年湖泊平均水位；预测直接引用实测，误差仍为零，审稿驳回。随后用该稿复验，新检查在第 142 行拦住了同位置真值充当预测的计算。两段反复生成注释的修复回复也已回放，在第 6,064、6,382 个字符处停止接收。

单独复验安大略湖调度时，给定单步响应方程、月度目标和历史出流范围，并纠正训练时点跨界。模型使用 2017 年前 60 个完整月度转换拟合。在 2017 年的 12 个月中，全部输出均与工作簿独立复算一致；打乱行序、分别修改 1 月和 12 月实测水位，以及改变 5 月入流，均通过核对。按同一方程，模拟水位到月度目标的平均绝对偏差为 0.319 米，代入历史出流为 0.309 米。其中 4 个月的历史出流超过训练上限，算例未显示全年偏差改善。整题配对覆盖仍为 0/2。

### 题库检索回归

```shell
python tools/mmbench.py --offline retrieval --k 5 --out runs/evals/mmbench/retrieval.json
```

该命令用独立题面查询项目知识库，通过赛事、年份和题号确定目标卡片。报告分别给出题库覆盖、已覆盖题目的前 k 命中率、倒数排名均值，以及返回记录中带来源编号和链接的数量。检索指标和解题质量分开统计。

### 方法卡检索回归

```shell
python -m omm_agent_evals.method_retrieval --k 3 --out runs/evals/method-retrieval.json
python -m omm_agent_evals.method_retrieval --k 3 --labels datasets/samples/method-retrieval-transfer.json --out runs/evals/transfer-retrieval.json
python -m omm_agent_evals.method_retrieval --k 3 --labels datasets/samples/method-retrieval-neighbors.json --out runs/evals/neighbors-retrieval.json
python -m omm_agent_evals.method_retrieval --k 3 --labels datasets/samples/method-retrieval-contrasts.json --out runs/evals/contrasts-retrieval.json
```

四组场景单独计分。原有 16 条覆盖常用方法和误用，迁移 12 条加入中英文表述。相邻方法 12 条在引入英文导言前冻结，区分聚类和网络等相近任务。干扰场景 12 条在引入场景译文和关联赛题摘要前冻结，检查不同任务目标及无关背景对排名的影响。[原有场景](../../datasets/samples/method-retrieval.json) · [迁移场景](../../datasets/samples/method-retrieval-transfer.json) · [相邻方法场景](../../datasets/samples/method-retrieval-neighbors.json) · [干扰场景](../../datasets/samples/method-retrieval-contrasts.json)

每份报告列出精确名称和别名的首位命中数，以及场景的首位命中、前 k 命中、MRR@k（首个正确结果排名倒数的均值，未命中计零）、逐题排名和输入 SHA-256。

用 `compare` 比较同一组样例的两次运行。

```shell
python -m omm_agent_evals.method_retrieval compare runs/evals/before.json runs/evals/after.json --out runs/evals/diff.json
```

两次运行须使用相同的 k、题库快照和样例文件 SHA-256，并能按查询、卡片类型和预期结果配对。差异报告记录两份输入报告、方法卡快照和检索模块的指纹，按场景列出修复、漏检与排名变化。旧报告缺少的检索模块指纹显示为 `null`。

第五组 `datasets/samples/method-retrieval-objectives.json` 单独评测 10 个任务目标。给 `method_retrieval` 传入该文件生成报告后，可回放公开样例，将已复核的漏检写入对应陷阱卡。

```shell
python -m omm_agent_evals.method_cases propose --suite objectives --report objectives.json --out candidates.json
python -m omm_agent_evals.method_cases publish --suite objectives --report objectives.json --review candidates.json --id CASE_SHA256 --out apps/web/src/data/method-cases.json
```

发布前工具通过原检索代码、两份快照和公开标签重新计算排名。`knowledge_read("pitfall:shortest-path", section="cases")` 可读取案例类型、返回的候选、题号和来源摘要指纹。
