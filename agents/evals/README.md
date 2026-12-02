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

本机设置 `OMM_BENCH_SESSION` 为项目所有者的登录会话值。以下命令将已校验的材料上传到指定项目，创建真实建模任务。模型调用使用该账号的建模配置，`--max-model-calls` 可限制调用次数。复用同一个 `--state` 文件可继续此前的提交。

```shell
python tools/mmbench.py --offline submit 2024_C --prepared runs/evals/mmbench/cases/2024_C --api http://localhost:8000 --project PROJECT_ID --state runs/evals/mmbench/submission.json --max-model-calls 80
python tools/mmbench.py --offline export 2024_C --run RUN_ID --out runs/evals/mmbench/candidate/2024_C
```

在项目里按正常流程完成任务。评测运行关闭本项目的历年赛题、论文卡片检索，清单中只上传该题的题面和数据。导出命令在可读取服务端数据库和产物目录的机器上运行，沿用 `OMM_DATABASE_URL` 等部署配置。它核对原始附件、已采用的六个阶段版本、选定方案、各分支脚本和交付论文。输出目录包含官方格式的 `solution.json` 和保存运行、模型用量及产物指纹的 `source.json`。使用新目录保存另一版解答。

### 裁判与同题对比

先用 `prompts` 检查将发送的四份裁判输入。裁判显式通过 `judge` 启动，两边需使用相同的端点、模型和参数。在线服务的密钥放在 `OMM_BENCH_JUDGE_KEY`，本地兼容端点可使用回环 HTTP。每份解答需要四次有效裁决。评分回执逐维保存，重试复核已完成维度，仅请求剩余维度。

```shell
python tools/mmbench.py prompts 2024_C --solution runs/evals/mmbench/candidate/2024_C --out runs/evals/mmbench/candidate-prompts.json
python tools/mmbench.py judge 2024_C --solution runs/evals/mmbench/candidate/2024_C --url https://api.openai.com/v1 --model gpt-4o
python tools/mmbench.py judge 2024_C --solution runs/evals/mmbench/baseline/2024_C --url https://api.openai.com/v1 --model gpt-4o
python tools/mmbench.py --offline compare --candidate runs/evals/mmbench/candidate --baseline runs/evals/mmbench/baseline --case 2024_C --require-complete --out runs/evals/mmbench/report
```

评分器采用固定上游版本的四组提示词。该版本的官方加载器只把 `tasks` 传给裁判，顶层题面保存在解答中用于核验身份。每个维度的两项细则各计 1–10 分。对比按同一批配对题计算候选与基线均值和差值，输出 JSON、Markdown 和双方缺评题号。省略 `--case` 时按全库统计覆盖率，`--require-complete` 要求全部选题都有双方回执。

### 题库检索回归

```shell
python tools/mmbench.py --offline retrieval --k 5 --out runs/evals/mmbench/retrieval.json
```

该命令用独立题面查询项目知识库，通过赛事、年份和题号确定目标卡片。报告分别给出题库覆盖、已覆盖题目的前 k 命中率、倒数排名均值，以及返回记录中带来源编号和链接的数量。检索指标和解题质量分开统计。

### 方法卡检索回归

```shell
python -m omm_agent_evals.method_retrieval --k 3 --out runs/evals/method-retrieval.json
```

使用生产检索器，分别报告方法名、标识符和受控别名的精确命中，以及 16 条项目维护的中英文场景查询的前 k 命中。每条场景记录预期卡、实际排序与首次命中名次。报告保留两份快照与样例集的 SHA-256，便于比较不同版本。[样例及标注](../../datasets/samples/method-retrieval.json)
