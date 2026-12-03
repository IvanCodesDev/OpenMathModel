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

`progress` 可在中断或失败后运行。它核对题面和原始附件，记录已采用阶段的版本与哈希、缺少的阶段、失败原因和模型用量。`sandbox` 按执行工具统计全流程的运行、失败和中断次数，包含清洗与复跑。只有已完成的解答才能导出和评分。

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

| 公开示例解答 | 问题分析 | 建模严谨性 | 实用与科学性 | 结果与偏差分析 | 均分 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 2024 C 温网 | 8 | 7 | 9 | 9 | 8.25 |
| 2024 D 五大湖 | 8 | 7 | 9 | 8 | 8.00 |

六次独立建模运行均完成读题、数据准备和方案选择。下表的调用数含同一运行从检查点继续的记录。两道题均缺交付稿，配对覆盖为 0/2，候选均分和分差缺评。

| 赛题 | 本机建模模型 | 完成的模型调用 | 已完成实验子问题 | 最终停点 |
| --- | --- | ---: | ---: | --- |
| 温网 | Qwen2.5 7B / Coder 7B | 144 | 0 | 把超过 24 小时的时长按钟点解析。 |
| 温网 | gpt-oss-20b MXFP4 | 41 | 1 | 第一项复跑成功，第二项过滤后训练集为空。 |
| 温网 | Qwen3-Coder-30B-A3B Q4_K_M | 111 | 2 | 第三项绘制势头变化时，结果表各列长度不一致。 |
| 五大湖 | Qwen2.5 7B / Coder 7B | 207 | 0 | 未产出可复核指标。旧运行超过 180 次额度，修复后重试被限额拦下。 |
| 五大湖 | gpt-oss-20b MXFP4 | 32 | 0 | 第一项实验的末 4 次请求均正常结束，接口返回的正文和工具调用均为空。 |
| 五大湖 | Qwen3-Coder-30B-A3B Q4_K_M | 59 | 0 | 核对工作表路径后，脚本调用的 `fillna(method='bfill')` 与本机 pandas 接口不兼容。 |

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
