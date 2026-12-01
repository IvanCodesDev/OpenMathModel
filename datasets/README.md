# Datasets

本目录管理数据集的**定义与血缘**，不把大型原始数据直接提交到仓库。

## 分区

- `catalog/`：数据集 manifest、许可、来源、schema、校验和与负责人。
- `samples/`：用于开发和测试的小型、可提交样例。
- `recipes/`：下载、生成、校验、清洗、特征处理和切分配方。
- `knowledge/` 保存方法卡的中英文检索别名和经过核对的外部来源。
- `raw/`：原始不可变数据，仅本地/对象存储。
- `interim/`：处理中间结果，可随时重建。
- `processed/`：实验输入，必须能由 raw + recipe 重建。

## 推荐 manifest

```yaml
name: SAMPLE_DATASET
version: 1.0.0
source: SOURCE_URI
license: LICENSE_ID
sha256: SHA256
schema: catalog/SAMPLE_DATASET.schema.json
recipe: recipes/SAMPLE_DATASET.py
splits:
  train: OBJECT_URI
  validation: OBJECT_URI
```

规则：`raw/` 永不原地修改；任何处理结果都生成新版本；实验只引用确定版本和校验和。

## 方法卡与陷阱卡

方法原文和三语言配方沿用 Web 方法库的两份 TypeScript 数据。方法检索还会读取 49 条英文导言、147 条适用场景译文和 49 条输出译文。修改中文原文时，复核对应译文并更新其 `source_sha256`。同一字段内的译文按原文顺序排列，编译时会检查条数和每条原文摘要。旧快照仍可使用原有语料。[方法卡检索译文](knowledge/method-introductions.en.json)

```shell
node datasets/recipes/compile_method_cards.mjs build
node datasets/recipes/compile_method_cards.mjs audit
node datasets/recipes/compile_method_cards.mjs audit --snapshot runs/archive/method-cards.json
```

编译结果为 `apps/web/src/data/method-cards.json`。部署时将它放在 `knowledge-library.json` 同一目录。每条正文和代码示例都保留源文件行号与文本 SHA-256，来源表保存统一 LF 换行后的文件 SHA-256。审计差异定位到方法、字段和条目，并返回非零退出码。仓内 CI 会复核当前快照。

Agent 可以用 `knowledge_search(kind="method")` 查方法，用 `kind="pitfall"` 查误用，再用 `knowledge_read` 按章节读取。方法卡提供 overview、selection、procedure、validation、recipe，陷阱卡提供 avoid、corrections、checks。建模方案接口的 `plan_proposal.method_evidence` 保留运行当时的来源和引用方。项目编写的建议在此追溯，论文参考文献沿用原有来源核验流程。

49 种方法均附上游依据，覆盖 110 条卡片内容、56 个问题和 92 份固定版本文件。调用 `knowledge_read(card_id, section="external")` 可查看实现、适用条件和原文行号。例如，PyMCDM 1.3.1 的 AHP 指南给出 `CR < 0.1`，默认实现接受等号。提议材料优先列出同一条件下有分歧的判据和出处，引用过长时指向 `external` 章节。采用卡片的方案保存当时的证据。[外部来源清单](knowledge/method-evidence.json)

```shell
node datasets/recipes/compile_method_cards.mjs verify-sources
node datasets/recipes/compile_method_cards.mjs verify-sources --git
node datasets/recipes/compile_method_cards.mjs verify-sources --offline
node datasets/recipes/compile_method_cards.mjs compare-source sk-kmeans f159b78dc59f250cdde8fe391a21f0bc871960ad
node datasets/recipes/compile_method_cards.mjs compare-release scikit-learn/scikit-learn f159b78dc59f250cdde8fe391a21f0bc871960ad --git
```

`verify-sources` 核验文件和指定行的 SHA-256。GitHub 接口限流时可加 `--git`，直接从固定提交的文件树读取原件。两种传输共用按仓库、提交、路径和内容摘要绑定的缓存。CI 首次使用 Git 取件，缓存命中后用 `--offline` 复核。`build` 优先使用已核验的副本，`audit` 离线比对发布快照与当前清单。

`compare-source` 比较单份文件，`compare-release` 比较仓库内所有已引用的文件。两者均可加 `--git`。同一段原文出现多次时，工具核对原版本和候选版本的相邻内容，只有能唯一定位时才接受。所有引用可定位返回 0，内容改变、位置仍有歧义或确认原文件已移除返回 2。批量报告在 `methods_to_review` 列出受影响的方法。网络或版本核对失败返回 1，并保留已查结果与错误。要采用新版本，需更新清单并重新构建。

## 官方赛题采集（Wave A）

### 2026-12-01 增量更新

新增 2026 国赛 A–E 五道完整赛题（原题 PDF、结构化正文与逐题附件），以及两篇
参赛队公开论文：2026 A《圆柱形中药材热湿耦合烘干与收缩边界模型》、
2025 C《NIPT 的时点选择与胎儿的异常判定》。论文奖项按作者说明登记为辽宁省三等奖、
省级一等奖，均固定 Git commit 与文件 blob SHA，原件仅保存在本地。
当前发布快照为 **194 道赛题、1,610 条论文记录**；既有记录保持不变。

```powershell
python datasets/recipes/refresh_cumcm_2026.py
python datasets/recipes/ingest_community_award_papers.py all
python datasets/recipes/build_knowledge_library.py
```

来源与国赛包 SHA-256 固定在 `catalog/cumcm-2026-refresh.json`。同一清单另登记
中国大学生在线的 8 篇 2026 官方论文展示入口；这些是禁止转载的图片展览，
不下载页图、不转制 PDF，也不计入阅读器论文数。2026 美赛官方论文需要会员，未采集。
本批没有更新美赛题面：该来源台账尚未允许索引。

本批检查：增量 ID、原有记录不变、PDF 去重、原件与附件哈希、附件 ZIP 完整性、
原始 PDF 首页渲染及 Web 生产构建。全量 `-RequireRuntimeData` 校验另发现本地缺少
`tipdm_cup_official` 的历史运行 manifest；这是全量来源运行记录的缺口，本批未补造记录。

首批来源、抓取边界、频率和许可状态集中维护在
[`catalog/source-registry.json`](./catalog/source-registry.json)。任何 Adapter 开始抓取前必须先通过注册表校验和
`robots.txt` 检查；许可未完成人工复核的内容只进入本地不可变原始层，不进入产品索引或再分发包。

```powershell
# 1. 校验来源台账
python datasets/recipes/collect_official_problems.py validate

# 2. 采集 3 个官方站点近 5 年的页面元数据（每个来源最多 25 页）
python datasets/recipes/collect_official_problems.py collect `
  --source all --years 2021:2025 --max-pages 25

# 3. 人工确认来源和许可后，按来源下载公开附件
python datasets/recipes/collect_official_problems.py collect `
  --source SOURCE_ID --years 2021:2025 --max-pages 100 --include-attachments

# 4. 从固定 Git commit 下载 2023–2024 年 A–F 完整赛题与随题附录，
#    按原文顺序提取段落、标题、列表、表格、公式文本和图片
python datasets/recipes/ingest_mathmodel_full_problems.py all

# 5. 暂存主办方发布的赛题归档（校验和固定后再解压）。
#    华数杯按场次发布：historical 覆盖 2020–2025，此后每届单独一个包，
#    赛事结束后才收录；省略 --edition 表示处理全部场次。
python datasets/recipes/stage_huashu_cup_archive.py all
python datasets/recipes/stage_mathorcup_archives.py all

#    泰迪杯按题发布单个 PDF 而不是整届压缩包，逐份固定字节数与 SHA-256；
#    2017、2018 详情页已失效，2021 年起迁至 BdRace 平台且题面需注册后下载，
#    这两段缺口记录在来源注册表里，不从镜像补齐。
python datasets/recipes/stage_tipdm_cup_statements.py all

#    2021 年起泰迪杯迁到主办方自建平台，赛题以富文本经公开接口发布。
#    快照全部 21 道并固定校验和；其中 20 道正文被平台截断（省略号或公众号引流），
#    只有未截断的才会进入赛题库。
python datasets/recipes/stage_tipdm_bdrace_statements.py all

#    电工杯 18 届题面全部走 download.jsp 的人机验证，只能采集元数据；
#    该脚本记录官方标题、通知页与稳定文件 id，并拒绝把验证页当作压缩包。
python datasets/recipes/discover_electric_cup.py discover

#    统计建模大赛不出赛题：每届只发布一个主题（2021 年前为选题类别与要求），
#    参赛队自拟题目。官网通知的主题小节即该赛事发布的全部"题面"，
#    逐届快照官网通知并固定校验和，入库时只取主题/选题小节。
python datasets/recipes/stage_tjjmds_notices.py all

#    优秀论文（第二批赛事）。国赛论文只有知网专栏与纸质论文选，官网不提供下载，
#    因此与美赛论文一样取自固定 commit 的社区快照；评述、评阅要点、赛题附件，
#    以及文件名带参赛队员姓名的文件都不收。
python datasets/recipes/ingest_cumcm_paper_fulltext.py all

#    华数杯、亚太赛、MathorCup 的优秀论文由主办方在报名平台的「历年优秀论文」
#    公告里以压缩包发布：按固定字节数与 SHA-256 下载，解压后按年份/题组归一化，
#    再逐篇读封面。RAR 用系统自带的 bsdtar 解开，不引入额外二进制依赖。
python datasets/recipes/stage_award_paper_bundles.py all

#    泰迪杯在竞赛官网逐篇发布优秀作品，封面写明作品名称、荣获奖项与作品单位；
#    成员与指导老师姓名属个人信息，不解析、不入库。
python datasets/recipes/stage_tipdm_award_papers.py all

#    近几届（国赛 2021–2025、华为杯 2024–2025）没有任何公开合集：官方只发获奖名单，
#    社区合集也停在更早的年份。这份 recipe 逐篇登记参赛队自己公开的获奖论文，
#    固定到具体 commit 与文件，奖项等级以来源自述为准，说不清奖项的不收。
python datasets/recipes/ingest_community_award_papers.py all

# 6. 将官方站点快照与完整题面规范化为前端赛题库/优秀论文数据
& "$env:USERPROFILE\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe" `
  datasets/recipes/ingest_full_problem_archives.py all

# 7. 合并所有完整题面和论文索引
python datasets/recipes/build_knowledge_library.py
```

采集结果：

- `raw/objects/<sha256-prefix>/`：内容寻址对象，相同内容只保存一次。
- `raw/snapshots/<source>/<run-id>/manifest.json`：不可变运行清单、HTTP 校验器、来源链接和错误。
- `interim/<source>/http-state.json`：ETag/Last-Modified 与内容哈希状态，可重建。
- `interim/<source>/<run-id>-discovered-links.json`：待规范化的题目与附件候选链接。
- `raw/sources/github/zhanwen-MathModel/source-manifest.json`：17 份题面原文件的 Git blob、SHA-256 和固定 commit 清单。
- `interim/github_zhanwen_mathmodel/full-problems.json`：12 道完整赛题的原序结构化内容块。
- 同一 interim 清单还包含仓库内 2004–2023 年 685 份优秀论文 PDF 的逐篇结构化索引。
- `raw/sources/paper-archives/<赛事>/<年份>/<题组>/<编号>.pdf`：第二批赛事的优秀论文原件
  （国赛 300 篇、泰迪杯 95 篇、MathorCup 50 篇、亚太赛 24 篇、华数杯 18 篇、华为杯近两届 2 篇）。
  开发服务器的 `/paper-files/archive/…` 路由直接读这里；这批论文只索引不再分发，原件不入库。
- `interim/cumcm_paper_fulltext/papers.json`、`interim/award_paper_bundles/papers.json`、
  `interim/tipdm_award_papers/papers.json`、`interim/community_award_papers/papers.json`：
  上述论文的封面解析结果（题名、参赛编号、院校、摘要、关键词与方法标签）。
- 全国大学生统计建模大赛的获奖论文只以《获奖论文选》纸质图书和知网收录发布，官网不提供
  全文下载，因此该赛事目前只有赛题（主题）入库，没有论文；缺口记录在来源注册表里。
- `apps/web/public/problem-assets/<problem-id>/`：从 DOCX 提取并转换为浏览器可显示格式的题面插图。
- `apps/web/public/problem-figures/<problem-id>/`：从 PDF 原题提取的内嵌插图，不使用整页截图替代正文。
- `apps/web/public/problem-files/<problem-id>/`：可点击下载的原题 PDF，以及按赛题归档的随题数据附件包。
- `datasets/raw/sources/full-problem-archives/tipdm-cup/manifest.json`：泰迪杯 4 届 11 份题面的固定字节数与 SHA-256。
- `datasets/raw/sources/full-problem-archives/tipdm-cup-bdrace/manifest.json`：泰迪杯平台接口的 8 届 21 道快照，逐题标注正文是否完整。
- PDF 之外的富文本题面由 `recipes/pdf_layout.py` 的同级模块 `recipes/html_layout.py` 转成同一套结构化块。
- `datasets/raw/sources/full-problem-archives/electric-cup/manifest.json`：电工杯 18 届 36 道题的官方标题与附件 id；附件本身不可采集，不进入赛题库。
- `datasets/raw/sources/full-problem-archives/tjjmds/manifest.json`：统计建模大赛 8 届官网通知快照与提取出的正文，各届主题在 recipe 中固定并逐次核对。
- PDF 正文从文本层转换为标题、段落和列表等结构化块；CUMCM 在前端统一显示为“国赛”。
- `apps/web/src/data/knowledge-library.json`：由 Recipe 生成、通过 Schema 校验的前端发布快照。

运行数据均被 `.gitignore` 排除；仓库只提交 Registry、Schema、Recipe 和小型可审查样例。
