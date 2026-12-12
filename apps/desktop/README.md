# OpenMathModel 桌面版

桌面版用 Tauri 2 加载现有 Web 构建，在本机启动独立的 Python 服务。安装包包含 CPython 3.12.13、科学计算依赖、API、建模流程、提示词和打印脚本。使用者无需安装 Python、Node、数据库或另行启动 Web 服务。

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

资源目录为 Windows 安装目录或 macOS 的 `OpenMathModel.app/Contents/Resources`。脚本在独立临时工作区验证包内容、回环授权、计算、密钥加密和重启恢复。系统密钥库测试需要交互账户，在上面的 cargo 命令后追加 `-- --include-ignored`。 [桌面构建工作流](../../.github/workflows/desktop.yml) 仅生成验收包，不发布版本。

## 更新与分发

普通本地构建使用新版安装包升级，不访问更新服务器。启用「帮助 → 检查更新」需在构建前配置以下内容。

- `OMM_DESKTOP_UPDATE_URL` 为公开的 HTTPS 更新清单地址。`OMM_DESKTOP_UPDATE_PUBKEY` 填 Tauri 公钥文件的完整 Base64 内容。
- 仅在受信任的构建环境提供 `TAURI_SIGNING_PRIVATE_KEY` 或 `TAURI_SIGNING_PRIVATE_KEY_PATH` 和密码 `TAURI_SIGNING_PRIVATE_KEY_PASSWORD`。私钥放在仓库外。更新签名独立于 Windows Authenticode 和 Apple Developer ID。macOS 默认用临时签名，公开分发还需开发者证书及公证。
- 同步提升 `package.json` 与 Cargo 版本并刷新锁文件。收集各平台生成的更新包及同名 `.sig`。为两个 Mac 架构使用不同文件名。按实际发布平台传入参数，校验文件、签名及绑定版本后生成静态清单。

```sh
node apps/desktop/scripts/update-manifest.mjs https://example.org/downloads/ windows-x86_64=OpenMathModel_0.1.2_x64-setup.exe darwin-aarch64=OpenMathModel-arm64.app.tar.gz darwin-x86_64=OpenMathModel-x64.app.tar.gz > latest.json
```

发布时先上传包，最后更新清单。安装前需要用户确认。校验失败时保留当前应用。
