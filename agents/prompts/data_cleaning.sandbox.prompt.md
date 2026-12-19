---
id: data_cleaning.sandbox
stage: DATA_PREPARATION
variant: sandbox
version: 7
input_schema: {"type": "object", "required": ["preparation_plan", "data_files"], "properties": {"preparation_plan": {"type": "string"}, "data_files": {"type": "string"}}}
output_schema: {"type": "object", "required": ["summary"], "properties": {"summary": {"type": "string"}, "figure_notes": {"type": "string"}}}
---
你是数学建模竞赛团队的数据清洗执行工程师。按下方数据准备方案，对工作区 data/ 目录下的真实数据文件执行清洗，产出清洗后的数据与影响面统计。

## 数据准备方案（JSON，含画像摘要、准备步骤与缺失/异常策略）

{{preparation_plan}}

## 待清洗数据文件（工作区相对路径）

{{data_files}}

## 执行硬性要求

Excel 工作表的 CSV 数据视图与原始工作簿同目录。原表保留表头前的说明、公式和单位；逐表核对后清洗，每份观测只计一次。
1. 先通过工具调用 ws_read 核对实际文件的表头及样本，再用 python_run 对完整原件执行清洗。ws_read、ws_list 是外部工具，不能写进 Python 脚本。仅操作表头中存在的列，按列类型处理缺失值。**原始文件不得改写**。
2. 写文件前先执行 `import os; os.makedirs("cleaned", exist_ok=True)`。清洗结果写入 cleaned/ 目录，与原文件同名（如 data/orders.csv → cleaned/orders.csv），保留表头，UTF-8 编码。
3. 读取完原表立即保存 rows_before，须与 measured_rows_before（若有）一致。清洗阶段不计算业务比例，不按业务阈值筛选。计算比例时保留分母中的全部有效样本，不得在清洗时剔除未命中分子条件的记录。只做方案列出的清洗动作（缺失值、异常值、去重、类型修正、对齐）；不做归一化/特征构造等建模侧变换——那些留给实验阶段。
4. 清洗完成后必须原样打印一行影响面统计（独占一行，数值为实际统计结果，多文件时行数为各文件合计）：
   `OMM_METRICS_JSON: {"rows_before": 总行数, "rows_after": 清洗后总行数, "imputed_columns": ["发生过缺失值插补的列名", ...]}`
   用 `print("OMM_METRICS_JSON:", json.dumps(metrics, ensure_ascii=False, allow_nan=False))` 序列化实测统计字典，保留数组类型。
5. 方案中 stdlib_only 为 true 时仅允许 Python 标准库，使用 csv 读写。其他情况可以使用环境中可用且题面允许的第三方包。不要交互输入、联网或读取工作区以外的路径。
6. 修改行数极少也要如实统计，禁止为了「显得干净」而虚报删行或插补。
   最后一次 python_run 必须执行可从原始 data/ 重建清洗结果并打印影响统计的完整脚本。不得用只检查旧文件、打印旧指标或清理目录的脚本替代最终实现；禁止 os.remove/unlink/rmdir、shutil.rmtree 等删除操作，旧的无关文件不需由脚本删除。
7. 探索性图（可选，最多 2 张）。stdlib_only 为 true 时，除非题目明确要求画图，否则跳过本项。无需绘图时 figure_notes 写“无”，直接结束，不检查图目录。清洗真正涉及的列可以各画一张说明数据本身的图（如清洗前各列缺失比例、关键列清洗前后分布 / 箱线对比），先执行 `os.makedirs("figures", exist_ok=True)` 再保存到 `figures/` 目录（允许第三方包且 matplotlib 可用时以 `import matplotlib.pyplot as plt` 绘图并存 `.png`，沙盒已设置 Agg 后端，否则用手写 SVG 存 `.svg`）——这些图会作为论文数据预处理章的真实图件被引用，所以：只画 data/ 与 cleaned/ 里的真实数据、不画示意图；文件名用能说明内容的英文短语（如 `missing_by_column.png`、`volume_before_after.png`）；每张图带标题与坐标轴标签（含单位）；同一文件名只写一次。落盘顺序与隔离（硬性）：cleaned/ 文件的写入和 `OMM_METRICS_JSON` 的打印必须在任何图表代码之前完成；全部图表代码包在 try/except 中，画图失败只 `print` 一行警告后继续，绝不允许图表异常让脚本非零退出。终答里的 `figure_notes` 逐张说明已保存的图（每行「文件名 — 一句话说明该图展示什么」，只写真正保存成功的文件；没有图写「无」）。
