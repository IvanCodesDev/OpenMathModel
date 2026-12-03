# Agent Tools

统一封装文件读写、代码执行、数据查询、图表渲染、资料检索和 Artifact 发布；工具返回结构化结果与可追踪元数据。

## 执行工具（ADR-0021）

- `code_run`（`code_run.py`）：多语言统一入口，`arguments = {code, language}` 按任务卡语言分发到 `runners.py` 里的 `LanguageSpec`（今天 `python` / `r`）；语言无执行器或运行时未装 → 显式失败并列出可用语言，不静默换语言。
- `python_run`（`python_runner.py`）：过渡别名，只跑 Python；行为、文案、输出键集与 H2 以来一致，账本按名字连续。
- `runners.py`：共用的子进程执行核（脚本落 `steps/<step>/`、cwd 工作区根、环境白名单、**超时杀整棵进程树**、输出截断、产物按后缀采集）、可执行文件解析（PATH → 安装目录兜底）、`probe_language`（版本 + 可用包，进程内缓存）。Python 子进程另注入 `MPLCONFIGDIR`（系统临时目录下的固定目录，不在工作区里）：matplotlib 字体缓存跨运行复用，不再每次重建、往 stderr 打警告。
- `sandbox_tools.py`：`ws_list / ws_read / ws_write / env_probe`；`ws_read` 按字符分段读（`offset` 缺省 0、`limit` 缺省 3000 字符、至多 2 万），没读完时 `truncated=true` 并给 `next_offset` 续读——缺省一段装得进内环 4000 字符的观察上限；`env_probe` 顶层是 Python 指纹，`languages` 块逐语言报可用 / 版本 / 可执行文件 / 可用包 / deps_hash（ExecutorProfile 数据源）。
- `run_memo.py`：运行记忆化原语（§7.5）——`(代码, 语言运行时, 输入数据哈希, 参数)` 指纹与内存 / 目录两种存取实现；命中后怎么用归节点侧。

上传的 CSV、原始工作簿和工作表视图在实验工作区内用于只读输入。`ws_write` 会提示另存处理结果。执行器在脚本前后核对原始字节，发现原表被改写时恢复原表并拒收本次指标和产物。分支恢复时同样核对输入。表格预览按页读取，脚本按相同路径读取完整表。

`table_profile` 统计数据行、表头列和空单元格，并逐列记录 NA、N/A、NaN、null 等字面标记的出现次数。数据准备摘要直接采用这些统计，超过扫描上限时标明实际扫描的行数。标记的含义由数据字典或清洗方案判定。

本机没有 R 时，`agents/tools/tests` 里的真 R 用例按 `Rscript not installed on this executor` skip；CI 装 R 真跑。
