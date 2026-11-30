# Repository Tools

存放代码生成、协议检查、数据校验、开发环境、发布和仓库维护脚本。脚本必须支持无交互 CI 执行。

### 下载交付包离线核验

运行 `python tools/verify-delivery-package.py delivery.zip --require-confirmed`，无需数据库、不解压文件，检查 ZIP 内的清单、文件集合、SHA256SUMS、登记哈希、大小、重复条目与路径。输出 JSON 和整个 ZIP 的 SHA256；完整性或收录范围不一致时退出 1，通过时退出 0。

`--require-confirmed` 额外要求交付状态为已确认；省略时也能检查未确认草稿包的文件完整性。该工具不替代论文事实审查、PDF视觉验收或代码复现，也不能证明来源真实性（包内清单与内容同时被篡改需通过外部可信哈希另行识别）。

### 恢复历史检验检查项证据

在项目 Python 环境中预览：

```powershell
python tools/recover-validation-evidence.py --run RUN_ID --source-output STAGE_OUTPUT_ID
```

增加 `--apply --actor 操作者` 后，将已保存的检验检查项登记为可查询 JSON 快照。仅支持空闲运行的当前成功检验版本，并核对原始执行事件；不重新执行实验、不导入工作区未登记数值、不改历史审批。重复调用幂等。恢复后仍需复核论文，不能直接视作交付通过。规则见 `docs/development/paper-evidence-recovery.md`。

### 论文 PDF 篇幅核对

G4 原稿复核预检：`python tools/prepare-paper-review.py --run RUN_ID --source-output STAGE_OUTPUT_ID`。
增加 `--apply` 仅绑定当前稿版本；之后从正常论文修订动作进入原稿复核，跳过提纲与章节重写，不自动解决审批或重跑实验。来源或草稿版本变化会拒绝复用，详见 `docs/development/paper-evidence-recovery.md`。

在项目 Python 环境下运行 `python tools/verify-paper-pages.py paper.pdf` 可读取总页数、书签及其实际页码。核对分页后，加上 `--body 2 31` 指定摘要至正文末尾（含参考文献）的物理页码；有附录时另加 `--appendix 31 36`。两个区间可以共用交界页，报告会单列共页数。区间以外的页（如独立封面）单列为 `other_pages`。

默认下限 30 页、参考上沿 50 页，赛题有自己的规定时用 `--minimum` 和 `--upper` 指定。结果是 JSON，含 PDF 哈希和篇幅状态。仅查询书签时保留 `needs_body_range`，待核对范围后再评价正文篇幅。

### 原始数据实验冷启动复现

运行 `python tools/verify-raw-experiment-replay.py --run run_<id> --out audit-current/replay`，只读当前开发数据库，从当前实验输出登记的 Python 代码产物和项目原始 CSV/XLSX 附件，在全新工作目录重算指标。每次创建独立目录，输入与代码先核验归属、内容哈希和静态规则；运行沿用项目的隔离解释器与环境清理，默认超时 300 秒，可用 `--timeout` 调整。

报告记录阶段版本、代码与输入哈希、环境指纹、首跑/复跑指标和差异。按现有指标比较容差核对，耗时指标单列忽略。退出码 0 表示复跑成功且指标一致，1 表示执行或指标比对失败，2 表示缺少可用实验、原件或代码等前置条件。

该工具检查“原表 + 登记代码”的可复现性，不复制现有结果、清洗目录或未声明的辅助脚本。依赖这些文件的实验会如实失败，需补齐交付依赖后另行验收。它沿用当前已安装运行环境，也不替代模型有效性审查、论文审计和完整交付验收。
