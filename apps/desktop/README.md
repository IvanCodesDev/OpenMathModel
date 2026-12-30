# OpenMathModel 桌面版

桌面版用 Tauri 2 加载现有 Web 构建，在本机启动独立的 Python 服务。安装包包含 CPython 3.12.13、科学计算依赖、API、建模流程、提示词和打印脚本。使用者无需安装 Python、Node、数据库或另行启动 Web 服务。

## 在对话中操作电脑

配置可用的模型后，可直接要求助手查询本机磁盘空间、内存和 CPU，或让它检查项目、编辑文件、运行测试、打开本地应用。无需开启联网搜索或预先连接文件夹。已连接的文件夹仍可使用原有工具和授权流程。

基础系统信息按需读取并交给当前模型。Windows PowerShell 或 macOS shell 命令、通过系统打开文件和程序均需在本机弹窗逐次确认。请核对目录、完整命令和路径，只允许你理解的操作。命令以当前账户权限执行，可能改动文件、访问网络。输出会传给所选模型，并可能保存到会话历史中。不要批准涉及密钥、口令或其他敏感资料的命令。

拒绝或两分钟未确认会结束本轮工具调用。每条命令限时 60 秒，可通过停止回复中断。已经产生的文件改动不会自动撤销，已打开的独立应用也不会自动关闭。打开应用后，助手无法直接看到窗口内容。

## 联网查证

发送前勾选输入框下方的「联网搜索」，输入简短的公开关键词或公开 HTTP(S) 链接。关键词查询通过 Exa 检索，直接提供链接时由桌面服务读取来源。每轮最多读取两个来源。「查阅公开来源」会区分已读网页和搜索摘要。搜索服务限流或网站暂时无法访问时，可稍后重试或直接提供公开链接。

联网选择只对本次发送或提交生效。未勾选时不会根据消息中的网址或关键词自动发起查证。请勿在检索词或链接中包含敏感信息。此选项独立于远程模型调用和论文原件下载。

## 离线查资料

从 0.1.3 开始，桌面服务内置赛题、论文目录、方法卡和误用提醒。可以让助手“查 2024 MCM C 的原题和关联论文”或“查最短路径的适用条件和常见误用”。检索本身无需联网，生成回答仍需可用的模型。论文记录仅提供目录或摘要，缺题名时使用带标记的检索标签。

### 按需阅读论文

安装包只带目录。打开「优秀论文」可以浏览和搜索，点击一篇论文时，桌面服务先检查当前工作区的 `.openmathmodel/paper-files/` 和自动缓存。开发运行还会检查仓库的 `datasets/raw/sources`。缺少原件时，服务从目录登记的公开来源联网获取文件，核对大小、PDF 文件头和摘要后再交给阅读器。首次阅读需要能访问来源，第三方站点能看到请求的文件和访问者的网络地址。请求不携带桌面登录凭据或项目内容。

GitHub 论文按指定提交读取，必要时尝试 jsDelivr 镜像。泰迪杯使用主办方直链。华数杯、亚太赛和 MathorCup 只提供合集，首次点击会下载对应的一个合集（约 10–119 MiB），校验后缓存其中匹配的论文，随后删除临时压缩包。RAR 解压使用系统自带的 tar。2014 泰迪杯 C2 的已知残缺版本暂不列入可读清单，更新为有效原件后自动恢复。

自动缓存保存在当前工作区的 `.openmathmodel/paper-cache/`。PDF 缓存预算为 512 MiB，超出时优先清理最近最少使用的文件。目录、临时下载和解压需要额外空间。仍在缓存中的论文可离线重读，切换工作区后缓存独立。用户自行放入 `paper-files/` 的文件不参与清理。关闭软件后可删除 `paper-cache/` 释放空间。

### 发布论文目录更新

1. 用仓库现有采集流程更新论文数据。执行 `python datasets/recipes/build_knowledge_library.py --release`。内容变化时写入新的 UTC 发布时间，重复生成相同内容保留原时间。
2. 复核 `apps/web/src/data/knowledge-library.json` 的变更、来源、摘要和时间，按项目发布流程将这份索引发布到公开仓库的 `main` 分支。无需上传论文、缓存或安装包。仅发布软件版本标签不会刷新在线索引。
3. 桌面端访问论文目录时从 [公开索引](https://raw.githubusercontent.com/IvanCodesDev/OpenMathModel/main/apps/web/src/data/knowledge-library.json) 后台检查更新。列表可见时每分钟询问本机服务，服务每 5 分钟最多检查一次上游，网络错误后 1 分钟可重试。上游缓存会带来额外延迟。新目录先校验再原子替换，离线、格式不兼容或旧版本沿用原目录。文件摘要变化后下次点击自动取新文件。已打开的正文保持当前内容，重新进入详情后使用新版。

在线更新只影响桌面「优秀论文」列表和正文。内置助手检索快照、其他知识库和软件本身随安装包更新。新增下载域名、新的 ZIP/RAR 合集或目录格式需要同步更新桌面服务的来源规则和校验值，再发布兼容版本。

从 0.1.4 开始，使用本地知识库的对话按行检查引文。回答末尾的「本轮本地资料」会补列漏标的已读卡片，标明仅检索、节选或题名缺失等情况。正文中的未知卡片会显示「未找到对应的本地依据」。检查无需额外模型调用。涉及具体数字和结论时，仍需查看原始资料。

0.1.8 在对话及论文中[核对引文与已读节选](../../docs/development/citation-evidence.md)。可检查明确引语、常见数值和单位以及部分相反的适用条件。核验范围限于实际取得的资料。

## 专项评审

0.1.5 内置[按风险触发的专项评审](../../docs/development/specialist-review.md)。部署审批后对新任务启用。默认仍按原有审稿流程运行。

## 自动参数实验

0.1.6 支持通过任务 API [登记参数网格、消融组件和敏感性增量](../../docs/development/experiment-studies.md)。0.1.7 增加双参数交互分析和群体占比变化估计。本地 Python 沙盒自动选参并生成 `results_study.json`。原有任务默认不增加试验次数。

## 阶段版本对比

0.1.9 可在任务对话中输入「查看方案版本历史」「对比实验最近两版」或「对比论文 v1 和 v2」。只读取本任务已保存的阶段输出，支持指定子问题和分页。[查看对比规则和范围](../../docs/development/stage-comparison.md)。

0.1.10 可在任务对话输入「批注 论文 v2：核对摘要中的样本数」，再输入「查看论文 v2 批注」。个人批注保存在工作区内，随任务清理，不随桌面文件同步上传。[个人批注用法](../../docs/development/stage-annotations.md)。

## 开始使用

Windows 版直接打开建模页面。按 F10 或右键单击左上角的水母标志，可打开「工作区」和「帮助」菜单。拖动右上角三个窗口按钮左侧的空白处可移动窗口，双击可在最大化和还原之间切换。侧栏和正文外沿使用轻微的半透明浅灰底，正文保持白底。实际透光效果取决于 Windows 的透明效果设置。

1. Windows x64 运行 `*-setup.exe`，按当前用户安装。系统需要 WebView2。macOS 构建目标为 12.3 及以上，按 Apple Silicon 和 Intel 分别生成 DMG。
2. 首次打开使用系统账户下的默认工作区。在「工作区 → 切换工作区」选择已有的本机目录，确认后应用重启。切换前保存草稿并等当前任务结束。原工作区保留在原处。
3. 在「帮助 → 检查本地运行环境」验证读表、计算、科学库和实际资源限制。在设置里添加可用的本机或远程模型。安装包不包含模型权重、账户或 API 密钥。选择远程模型时，发给模型的提示词和数据片段会离开本机。
4. 在原有新任务页选择或拖入附件。确认方案后查看实验、论文和交付结果。HTML 转 PDF 需要本机可用的 Chrome、Edge 或 Chromium，单独的 WebView 不能替代打印引擎。
5. 需要交换文件时打开项目，再用「工作区 → 同步当前项目」。核对服务地址、项目 ID 和方向后再确认。范围、冲突处理与重试见[桌面项目同步](../../docs/development/desktop-sync.md)。

## 文件、凭据与执行边界

- 应用设置在 Windows 的 `%LOCALAPPDATA%\com.ivancodesdev.openmathmodel` 或 macOS 的 `~/Library/Application Support/com.ivancodesdev.openmathmodel`。默认工作区为其下的 `Projects`。所选文件夹内只有 `.openmathmodel` 用于管理本地数据。应用不会扫描其余文件作为项目输入。
- 同一工作区只允许一个服务打开。工作区密钥和各站点会话分别保存到 Windows 凭据管理器或 macOS 钥匙串。模型配置经 AES-GCM 加密。项目附件、实验产物及其余 SQLite 内容没有整库加密。**复制文件夹不能代替密钥备份**。迁移前先导出交付包。密钥不可用或标记不符时，应用拒绝覆盖原数据。
- 启动票据只使用一次。服务绑定随机 IPv4 回环端口，校验来源和临时会话。空闲 12 小时后重新打开应用。同步命令限随包提供的同步窗口使用。桌面服务使用单用户 SQLite 与内置调度器，线上 API 仍由独立 Worker 消费任务。
- 默认同时运行 1 个任务，最多 2 个。单次实验限时 300 秒，实验工作目录上限 256 MiB。标准输出和错误各最多收集 262,144 个字符。Windows 另以 Job 限制 CPU 时间 240 秒和内存 4,096 MiB。macOS 当前没有启用同等的逐任务 CPU 和内存硬限制。这些限制不能隔离任意不可信代码，运行陌生脚本前请使用独立的受限环境。
- 「帮助 → 查看本机诊断记录」打开本机日志。只记录事件类别、时间、版本和系统，超过 128 KiB 轮换并保留上一份。不会自动上传日志。意外退出后重新打开应用可访问已保存的项目。

## 构建与验证

在目标平台的仓库根目录执行。需要 Node 24、npm、uv、Rust stable。Windows 需要 MSVC C++ 构建工具和 Windows SDK，macOS 需要 Xcode 命令行工具。首次构建需要联网下载工具和锁定依赖。

```sh
npm ci
npm --prefix apps/desktop ci
npm --prefix apps/desktop run build
```

构建产物位于 `apps/desktop/src-tauri/target/release/bundle` 下的 `nsis/` 或 `dmg/`。开发运行用 `npm --prefix apps/desktop run dev`。仅修改原生壳且已有同版资源时可以追加 `-- --prepared`。运行时版本和 wheel 哈希由 `scripts/runtime.lock` 固定。只有主动升级依赖时才执行 `prepare-runtime.py --lock` 并复核三种目标平台。

```sh
cargo test --locked --release --features custom-protocol --manifest-path apps/desktop/src-tauri/Cargo.toml
uv run --no-project --managed-python --python 3.12.13 python -I apps/desktop/scripts/verify-bundle.py --resources "<资源目录>"
```

修改知识库快照、方法卡或案例后，运行 `npm --prefix apps/desktop run prepare:resources` 重新生成 Web 资源和 Python 数据副本。构建检查会隔离开发目录，核对索引、来源、题号匹配和方法卡关联。验证对话工具时使用预设的调用顺序，不消耗模型额度。

资源目录为 Windows 安装目录或 macOS 的 `OpenMathModel.app/Contents/Resources`。脚本在独立临时工作区验证包内容、回环授权、计算、密钥加密和重启恢复。系统密钥库测试需要交互账户，在上面的 cargo 命令后追加 `-- --include-ignored`。 [桌面构建工作流](../../.github/workflows/desktop.yml) 仅生成验收包，不发布版本。

## 更新与分发

普通本地构建使用新版安装包升级，不访问更新服务器。启用「帮助 → 检查更新」需在构建前配置以下内容。

- `OMM_DESKTOP_UPDATE_URL` 为公开的 HTTPS 更新清单地址。`OMM_DESKTOP_UPDATE_PUBKEY` 填 Tauri 公钥文件的完整 Base64 内容。
- 仅在受信任的构建环境提供 `TAURI_SIGNING_PRIVATE_KEY` 或 `TAURI_SIGNING_PRIVATE_KEY_PATH` 和密码 `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`。私钥放在仓库外。更新签名独立于 Windows Authenticode 和 Apple Developer ID。macOS 默认用临时签名，公开分发还需开发者证书及公证。
- 同步提升 `package.json` 与 Cargo 版本并刷新锁文件。收集各平台生成的更新包及同名 `.sig`。为两个 Mac 架构使用不同文件名。按实际发布平台传入参数，校验文件、签名及绑定版本后生成静态清单。

```sh
node apps/desktop/scripts/update-manifest.mjs https://example.org/downloads/ windows-x86_64=OpenMathModel_0.1.10_x64-setup.exe darwin-aarch64=OpenMathModel-arm64.app.tar.gz darwin-x86_64=OpenMathModel-x64.app.tar.gz > latest.json
```

发布时先上传包，最后更新清单。安装前需要用户确认。校验失败时保留当前应用。
