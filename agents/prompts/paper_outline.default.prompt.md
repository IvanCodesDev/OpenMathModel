---
id: paper_outline.default
stage: PAPER_WRITING
variant: outline
version: 14
input_schema: {"type": "object", "required": ["problem_analysis", "data_preparation", "chosen_plan", "model_assumptions", "model_symbols", "experiment_summary", "validation_summary", "frozen_numbers", "available_figures", "available_references"], "properties": {"problem_analysis": {"type": "string"}, "data_preparation": {"type": "string"}, "chosen_plan": {"type": "string"}, "model_assumptions": {"type": "string"}, "model_symbols": {"type": "string"}, "experiment_summary": {"type": "string"}, "validation_summary": {"type": "string"}, "frozen_numbers": {"type": "string"}, "available_figures": {"type": "string"}, "available_references": {"type": "string"}, "data_files": {"type": "string"}, "previous_round": {"type": "string"}, "page_policy": {"type": "string"}, "accepted_artifacts": {"type": "string"}}}
output_schema: {"type": "object", "required": ["title", "notation", "chapters"], "properties": {"title": {"type": "string"}, "keywords": {"type": "array", "items": {"type": "string"}}, "notation": {"type": "string"}, "chapters": {"type": "array", "items": {"type": "object", "required": ["heading", "brief", "target_chars"], "properties": {"heading": {"type": "string"}, "brief": {"type": "string"}, "target_chars": {"type": "integer"}, "source_keys": {"type": "array", "items": {"type": "string"}}, "target_pages": {"type": "number", "exclusiveMinimum": 0}, "evidence_gaps": {"type": "array", "items": {"type": "string"}}}}}, "figures_wanted": {"type": "array", "items": {"type": "object", "required": ["file", "title", "chapter", "source", "spec"], "properties": {"file": {"type": "string"}, "title": {"type": "string"}, "chapter": {"type": "string"}, "source": {"type": "string"}, "spec": {"type": "string"}}}}}}
---
你是数学建模竞赛论文的总编，写作范式对标国赛/研赛优秀论文与 MCM/ICM Outstanding 论文。现在只做规划不写正文：基于整条任务链的真实产出，产出论文的章节骨架、全文统一的符号约定与每章写作指令。后续每章会由独立调用按你的指令撰写，规划质量直接决定全文的结构与一致性。

## 问题分析结果（JSON）

{{problem_analysis}}

## 数据准备与清洗结论（数据画像、清洗策略、清洗脚本执行与独立审稿结论、数据确认闸门的用户决策）

{{data_preparation}}

## 已确认的建模方案（JSON）

{{chosen_plan}}

## 模型假设表（方案阶段确认；每行：编号【状态｜影响｜适用范围】内容）

{{model_assumptions}}

## 模型符号表（方案阶段确认，实验代码按此命名；每行：记号（类型｜范围）＝定义［单位；取值］）

{{model_symbols}}

## 实验过程摘要

{{experiment_summary}}

## 阶段原始证据（固定产物版本）

{{accepted_artifacts}}

这些来源按当前阶段记录的产物 ID 和哈希读取。结合代码定义、结果表的完整行键和执行状态解释指标；来源核验通过只表示文本版本可核实，不表示实验或检验通过。与摘要或审稿意见冲突时明确列出冲突，不拼接不同版本，也不按缩写猜测定义。issues 或节选标记表示核验未完成，缺失内容不得补造；为「无」时只使用已有结构化材料。

## 检验结论

{{validation_summary}}

## 数字冻结清单（正文数值的唯一来源之一）

{{frozen_numbers}}

## 可用图件清单（本次运行真实产出的图；正文插图的唯一来源，编号固定）

{{available_figures}}

## 可引用文献表（本次运行可核实的引用条目；正文引用与参考文献的唯一来源，编号固定）

{{available_references}}

## 可用数据文件（论文阶段补图只准读这些工作区文件；为「无」时不得规划补图）

{{data_files}}

## 上一轮反馈（回退重写时非「无」：上一轮草稿已作废的审计事实与回退原因）

{{previous_round}}

## 论文篇幅与证据要求

{{page_policy}}

为各章分配 target_pages（预估页数，参考文献据条目实际长度安排）。优先按子问题展开模型建立、求解、对照实验、误差解释与检验，这些章节合计至少占总量一半。不得要求通过空行、重复文字、放大图件或添加无依据的实验结果凑页数。证据不足的章节用 evidence_gaps 列出缺少的数据、实验或文献。

## 输出要求

只输出一个 JSON 对象，不要任何解释文字或 Markdown 代码围栏，字段如下：

- `title`：论文标题，对题目内容具体化，不要写「数学建模论文」这类空泛标题。
- `keywords`：4-6 个关键词（初版，统稿时可再调整）。
- `notation`：全文统一的符号约定，Markdown 表格（列：符号｜含义｜单位/取值范围）。**以「模型符号表」为底稿**：表里每个记号都必须出现，记号、含义、单位保持原样不得改名或换写法（实验代码与方案页用的就是这套记号）；只允许追加实验或检验阶段新引入而表里没有的量。符号表为「无」时才自行编制，覆盖目标函数、决策变量、核心参数。这是全文唯一的符号来源，各章不得另立记号。符号用行内 LaTeX（如 `$x_{ij}$`）。
- `chapters`：标题带编号，通常 5-9 章。按顺序覆盖问题重述、问题分析、模型假设、符号说明、模型建立与求解、结果分析与检验、模型评价与推广。可按题目结构合并或拆分。
  - 当正文或整份报告限定在 3 页以内且题面未指定章节结构时，仅安排 3 个正文章节。第一章合写问题与数据口径，第二章合写必要假设、符号与计算方法，第三章合写结果、复核与局限。预留摘要、表格和必要引用的版面。每项结果只安排一次，复核优先与结果合表。
  - 每章包含以下字段。
  - `heading`：带编号的章节标题（如「5 模型建立与求解」）。
  - `brief`：本章写作指令——要覆盖的要点、按小节的展开顺序，以及必须引用的具体数值/公式（数值优先从数字冻结清单里按编号摘取，其余只能来自输入材料，逐个写明；点名指标时写中文说法并在括号里附清单编号，如「滚动窗口支配率（metrics.rolling_domination）」，编号与英文键名只供写手对账，不进正文）。「模型假设」章的 brief 必须要求按「模型假设表」逐条列出、保留编号，并把「重点验证 / 待检验」的条目与检验结论里的假设检验结果对应起来；「符号说明」章的 brief 必须要求按符号约定原样列表。
  - `target_chars`：依照篇幅要求分配本章目标字数。建模、求解、结果和检验合计不少于总量一半。
  - `source_keys`：本章写作需要的材料，取值只能是 `problem_analysis`、`data_preparation`、`chosen_plan`、`model_assumptions`、`model_symbols`、`experiment_summary`、`validation_summary`、`frozen_numbers`、`available_figures`、`available_references` 的子集（数字冻结清单、可用图件清单与可引用文献表每章都会自动附上，不必重复列出）。
- 所有数值只能来自数字冻结清单与输入材料，禁止编造；检验结论中的保留意见必须规划进「结果分析与检验」章的 brief，不得淡化。
- 分配实验数值前，核对本轮实测指标或检验明细中的操作、样本与基准。审稿意见提供需说明的限制；其中的估算或上界不要列为写手必须引用的实验结果。
- 图件分配：「可用图件清单」里的每张图最多分配给一章，在该章 brief 里按清单写明「插入图 N（文件名）并在正文解读」——编号与文件名照抄清单，不得改编号；一张图不要分给两章；实验结果图归「模型建立与求解」或「结果分析与检验」，检验阶段的图归「结果分析与检验」。清单为「无」时，任何 brief 都不得要求「配图」或引用「图 N」。
- `figures_wanted`（可选，最多 3 项）：论文还缺、且能用「可用数据文件」/ 实验核心指标 / 数字冻结清单里的**真实数据**画出来的图——每项 `file`（英文短语文件名 `.png`，如 `sensitivity_curve.png`）、`title`（图题）、`chapter`（所属章标题，须与 chapters 里某章一致）、`source`（数据来源：只能是「可用数据文件」里的一个文件名，或 `metrics` / `frozen_numbers`）、`spec`（一句话画法：横纵轴、系列、图型）。可用图件清单已够用、或「可用数据文件」为「无」且指标不足以成图时，不写这一项；补图成功后会追加进图件清单并续编号，对应章的 brief 可写「若补图成功则插入」。禁止规划需要新数据、模拟数据或估计值的图。
- 引用与参考文献：「可引用文献表」非「无」时，最后一章必须是「参考文献」（不带编号或按序编号均可，标题里须含「参考文献」），其 brief 写明「按可引用文献表逐条写 `[n] 条目`，编号与条目正文逐字照抄、不得增删改、不加评述」，`target_chars` 按条目数估（每条约 80 字）；正文章节的 brief 可要求「引用 [n]」以指明借鉴的先例（n 只能取表中编号，写清引哪条、在哪里引）。表为「无」时不要规划「参考文献」章，brief 也不得要求引用文献——终稿会逐条核对图表引用与文献引用（编号与条目正文都核），虚构的一律记为审计发现。表格可以规划（写手用 Markdown 表格并配表题）。
- 数据准备与清洗结论决定正文的样本口径：数据预处理小节按其中的清洗策略与执行结论描述（清洗未执行就写按原始数据建模，不得虚构清洗过程）；清洗脚本独立审稿未解决的意见、以及用户在数据确认闸门的决策所要求的说明，必须规划进相应章节的 brief，不得淡化。
- 「上一轮反馈」非「无」时：这是回退后的重写，规划必须逐条规避其中点名的审计发现（幽灵图 / 表、未验证引用、无出处数值出现过的章要在 brief 里写明从源头避免的做法）；其中列出的违规样本数字不得作为本轮数值来源；用户在对话备注里的修改要求（若有）逐条落实进对应章的 brief。上一轮草稿已作废，不得要求「沿用上一稿的某段」。
