# ADR-0021：多语言 Runner——`code_run(language)` 统一入口、语言随方案确认钉死、R 先行

- 状态：Accepted。Python、R 执行链与本地 MATLAB 执行器已接线。MATLAB 正版许可证冷启动待实测。
- 日期：2026-09-09
- 关联：ADR-0011（编排选型：有界循环与节点注册表）、ADR-0013（终态可返工）、设计文档 §7「执行体：沙盒 Agent 与多语言运行」（§7.2 沙箱分级、§7.3 可复现性、§7.4 多语言 Runner 与 v3.42 语言范围拍板、§7.5 运行记忆化）、§13.3 本地执行器与能力路由

## 背景

沙盒最初只有 `python_run`。方案卡的 `language` 随 G1 确认并由能力列表约束。2026-10-24 用户修订语言范围：产品执行范围为 **Python、R、MATLAB**；Python / R 已落地，MATLAB 随本地执行代理推进并使用本机许可证。该范围替代原 v3.42 的多语言范围。

同时有三条既有纪律不能让多语言冲垮：**验收以确定性断言为准、不接受自述**；**无匹配执行器显式失败、不静默换语言**（§7.4）；**如实标未执行、不装作查过**（R-C）。

## 决策

### 1. 一个工具名、按 `language` 分发；`python_run` 保留为过渡别名

`agents/tools` 新增 `code_run`（`CodeRunSandbox`，tier `execute`）：`arguments = {code, language?, timeout_s?}`，`language` 缺省 `python`，别名归一（`python3 / py → python`、`rscript → r`，与 skills 的方案卡别名表逐字同口径，测试锁对照）。每种语言一个 `LanguageSpec`（脚本名、启动参数模板、可执行文件候选、额外环境透传、探测方式），共用同一个 `SubprocessRunner` 执行核——脚本落 `steps/<step>/<main.ext>`、cwd = 工作区根、环境白名单、超时、stdout / stderr 截断、新建文件按后缀采集为产物；指标协议语言中立（`OMM_METRICS_JSON:` 行 / `metrics.json`）。

路由按已登记语言、部署启用状态和运行时探测结果分别报错。未知语言返回 E210，执行阶段只运行 G1 确认的语言。

`python_run`（`PythonSandbox`）改为同一执行核的薄壳：名字、构造签名、输出键集、文案逐字不变——预算账本（`tool == python_run` 计沙箱次数）、评测金轨迹、既有装配点继续工作，迁移到 `code_run` 是装配层的事。

### 2. 语言是任务卡的事实，不是模型的选择

harness `SandboxTask` 新增 `language`（缺省 `python`）与 `run_tool`（缺省 `python_run`），非 Python 语言必须走 `code_run`（构造期校验）。执行体的运行跟踪器把 `python_run` 与 `code_run` 同计 R2 预算与证据，并把语言钉在任务卡上：`code_run` 漏传 `language` → 补任务卡语言；传了别的语言、或语言不是 python 却调 `python_run` → 退回一条观察（不执行、不计预算），大小写 / 别名归一后相同则改写成契约标识放行。别名归一由调用方注入（`run_sandbox_task(normalize_language=)`），harness 不 import tools / skills、不存第三份别名表。波次提示词对 `code_run` 任务卡点明「language 固定为 `<lang>`，不要换用其它语言」；`python_run` 任务卡措辞与 H2 以来逐字相同。

### 3. R Runner：`Rscript --vanilla`，路径类环境透传，安装目录兜底

`R_SPEC`：`Rscript --vanilla main.R`（不读 `.Rprofile` / `.Renviron`，冷启动可复现），可执行文件先 PATH `which`，Windows 安装器不改 PATH 时按 `Program Files\R\R-*\bin\Rscript.exe` 版本倒序兜底；装配方可用 `executables={"r": path}` 点名（点名即只认它、不回落）。环境 = 公共白名单 + R 需要的**路径类**变量（`PATH / HOME / USERPROFILE / HOMEDRIVE / HOMEPATH / LOCALAPPDATA / APPDATA / R_HOME / R_USER / R_LIBS* / TMPDIR`）——实测缺 `LOCALAPPDATA` 时 `R_LIBS_USER` 变成 `/R/win-library/4.x`，用户装的包（jsonlite）找不到；密钥类变量一律不透传。基础 R 没有 jsonlite：指标行由模板教模型用 `sprintf` 手写 JSON，`env_probe` 如实报可用包。产物后缀表补 `.r / .m / .jl → code`、`.rds / .rdata / .rda → dataset`；**`.pdf` 有意不入 `figure`**——论文管线把 figure 当可内嵌图片，Rscript 默认设备落的 `Rplots.pdf` 归 other，模板要求显式 `png()` / `svg()`。

### 4. 超时杀整棵进程树（顺手修的既有 bug）

`Rscript.exe → cmd.exe → Rterm.exe`。`subprocess.run(timeout)` 只杀直接子进程，孙进程握着 stdout 管道，`communicate()` 要等脚本自然跑完——实测 `Sys.sleep(12)` 超时 2 s 的调用 12.46 s 才返回且脚本跑完了，「超时」名存实亡；Python 脚本自己 spawn 子进程同病。执行核改为 `Popen + communicate(timeout)`，超时后 Windows `taskkill /F /T`、POSIX 新会话 + `killpg(SIGKILL)`，再收一次管道取回被杀前的部分输出（实测 2.4 s 返回、无残留进程）。附带：`stdin` 改 `DEVNULL`，脚本里的 `input()` 立即 EOFError 而不是挂到超时。探测子进程走同一条路。

### 5. `env_probe` 是 ExecutorProfile 的数据源

`env_probe` 输出顶层 `runtime / version / deps_hash / available_packages`（Python，形状与算法不变）之外新增 `languages`：逐语言 `runtime / version / deps_hash（该语言可用包清单哈希）/ available / executable / available_packages / detail`，与 `available_languages` 顺位表。探测跑在与 `code_run` 相同的环境里（`-I` / `--vanilla` + 白名单），否则「探到了、跑不了」会把不存在的能力写进 ExecutorProfile；任何失败收成 `available=False` + 可行动 detail，从不抛。接线刀据此把 `IMPLEMENTATION_LANGUAGES` 从常量改成随探测解锁（R 可用 = `("python", "r")`），并按任务卡语言取 `languages[lang]` 三键填 SandboxRunReport 的 `env_fingerprint`（契约不变）。

### 6. 非 Python 的确定性检查如实「未执行」

静态检查与符号核验都是 Python `ast` 实现。`run_static_checks(..., language)` 对非 Python 返回一条 `not_run` 信息项（severity `info`，不阻断），而不是空列表——空列表在审稿材料里读作「0 项发现 = 查过没问题」，与「没查」是两件事；`check_symbols(..., language)` 返回 `skipped` + 记号总数，记号既不算命中也不算未命中，材料与质量警告写「未执行」。审稿环照常（审稿人读码不依赖 ast）。

### 7. 沙盒模板按语言分 variant

`<stage>.sandbox.<lang>`：`experiment_code / data_cleaning / validating / paper_figures` 各有 `.sandbox.r` 变体，与 Python 卡同阶段、同占位符、同必填输出键（节点换模板不换变量与终答校验），正文换成 R 纪律（`code_run` + language 固定、`--vanilla` 相对路径、只准基础 R / recommended / 可用包且禁 `install.packages()`、`set.seed`、`sprintf` 指标行、显式 `png()/svg()` + `dev.off()`、`tryCatch` 隔离画图、`stop()` 非零退出）。节点按任务卡语言选 variant、`experiment.R` 路径、`engine_glue` 的 prompt → 节点 / 任务类型映射补四个 id 归接线刀。

### 8. 本地执行和复算

G1 的候选语言取运行时探测结果。部署可用 `OMM_IMPLEMENTATION_LANGUAGES=python,r` 收窄候选。配对设备承担实验时，R 需要设备报告隔离 R 能力，并且承担验证和绘图的 worker 可以运行 R。隔离 CUDA 任务使用 Python。设备离线时，作业排队等待。

本机操作者用进程环境变量 `OMM_LOCAL_MATLAB=1` 启用 MATLAB，必要时用 `OMM_MATLAB_EXECUTABLE` 指定绝对路径。执行器用 `-batch` 验证许可证、版本和工具箱，按所选语言发布 `.m` 代码。清洗发生在 G1 之前，默认为 Python，可用运行参数 `cleaning_language` 指定。验证、补图和独立复跑沿用已确认语言。

确定性实验可设置 `params.memoize_experiments=true`。连续试算命中时复用上一次成功的产物。相同步骤重新进入时，worker 核对脚本、工作区文件、参数、运行时和已采用产物的 SHA-256，再复用此前冷复核通过的沙盒报告。缓存保存在当前 worker 进程内，最多保留八份报告。显式重做、审稿修复、收尾重放和独立复核都走实际执行。

`params.matlab_warm=true` 让同一步骤的初次试算共用一个 MATLAB 进程，每个 worker 同时使用一个执行席位。切换步骤、冷复核、取消或超时会回收会话；空闲 30 秒自动退出。有进程资源配额的试算使用独立进程。

独立设备工具的 `--run-task --isolated` 支持 Windows AppContainer + Job Object 和 Linux x86_64 bubblewrap。执行器校验选定的脚本和输入，只导出清单声明的文件；v6 回执记录隔离策略与配额，冷复算要求原系统和策略。仅离线任务可用命令行显式授权客户端联网，复算时须再次授权。配对 Harness 的远程首次执行仍使用 Linux 隔离运行时。MATLAB 使用本机信任的原生执行路径。使用方法见[设备执行器](../../backend/device/README.md)。

## 验收

Python、R 使用实际解释器测试。R 覆盖附件清洗、方案确认、实验、检验、论文补图与独立复跑。MATLAB 的接口与会话协议有独立回归，持证机器使用 `python tools/verify-local-matlab.py` 验证实际冷启动、冷复算、热会话复位和输出摘要。
