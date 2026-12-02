# OpenMathModel 配对设备执行器

将 ZIP 解压到可写目录，在解压目录中打开终端。按包中的文件选择启动命令。首次运行会准备 Python 3.12，按 `uv.lock` 安装依赖，并在解压目录的 `.venv` 中保存环境。首次安装需要能访问下载源，或已在本机备好 Python 和依赖缓存。

| 解压后的文件 | 查看本机实验方法、语言、CPU 和内存 |
| --- | --- |
| `device.cmd`（Windows x64） | `.\device.cmd --doctor` |
| `device.sh`（Linux x64，glibc 2.17+） | `sh ./device.sh --doctor` |
| 仅有 `device.pyz` 的通用包 | 安装 uv 后运行 `uv run --locked python -I device.pyz --doctor` |

### 使用科学计算库

CPU 建模环境包含锁定版本的 NumPy、pandas、SciPy、scikit-learn 和 Matplotlib。Windows PowerShell 在当前终端设置开关，再检查解释器实际探测到的包版本。

```powershell
$env:OMM_DEVICE_SCIENCE = '1'
.\device.cmd --doctor --packages
```

Linux 在当前终端运行 `export OMM_DEVICE_SCIENCE=1` 和 `sh ./device.sh --doctor --packages`。启动器将科学计算环境装在 `.venv-science`，设为 `0` 即切回 `.venv`。通用包使用 `uv run --locked --extra science python -I device.pyz`。首次准备好所需环境后，可设置 `UV_OFFLINE=1` 从本机缓存运行。R 使用本机安装的 Rscript 和 R 包。

当前锁文件中的 Linux x64 科学计算依赖提供适用于 glibc 2.27 及以上版本的预编译 wheel。

### 使用 NVIDIA GPU 复算

在 Windows x64 执行器目录的 PowerShell 中运行：

```powershell
$env:OMM_DEVICE_SCIENCE = 'cuda'
.\device.cmd --doctor --packages
```

Linux x64 在当前终端运行 `export OMM_DEVICE_SCIENCE=cuda`，再运行 `sh ./device.sh --doctor --packages`。GPU 版使用独立目录 `.venv-cuda`，首次运行会下载科学计算依赖和 PyTorch 2.11.0 的 CUDA 12.8 版本。Linux 的 PyTorch wheel 要求 glibc 2.28 或更高版本。通用包使用 `uv run --locked --extra science --extra cuda python -I device.pyz --doctor --packages`。[PyTorch 官方版本说明](https://pytorch.org/get-started/previous-versions/#v2110)

自检用执行脚本的 Python 解释器在第一张可见显卡上创建整数张量并求和。成功时，`cuda` 会列出显卡、显存、计算能力、PyTorch 和 CUDA 版本。可用 `CUDA_VISIBLE_DEVICES` 限定显卡。仅在本机执行受信 Python 脚本或复算已登记脚本时使用这一环境。

将 `OMM_DEVICE_SCIENCE` 设为 `1` 或 `0` 可分别切回 CPU 科学计算或基础环境。离线启动前需先为相应配置完成一次安装。

已准备 Linux GPU 容器的设备，可在接入前检查这个隔离环境。将以下镜像参数替换为本机已安装镜像的完整 ID。镜像中须有 Python 3 和 CUDA 版 PyTorch，设备侧须已配置 rootless Podman 和 NVIDIA CDI。

```sh
sh ./device.sh --doctor --isolated-cuda-image 'sha256:<64位镜像ID>' --isolated-cuda-device 0
```

`isolated_cuda_preflight` 记录固定张量算例及隔离检查的结果。设备索引可换成单张显卡的 GPU UUID。此命令用于诊断，单独指定镜像时只上报自检结果。[NVIDIA CDI 说明](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/cdi-support.html)

要让设备所有者从服务端查询结果，可在配对后的执行器启动命令中指定同一镜像。

```sh
sh ./device.sh --api https://model.example.org --isolated-cuda-image 'sha256:<64位镜像ID>'
```

执行器首次轮询前运行自检，此后相隔至少五分钟才再次检测。设备列表的 `first_run_probe.isolated_cuda_preflight` 包含镜像、设备选择器和设备时钟记录的 `checked_at`（Unix 秒）。成功时 `cuda` 给出显卡和运行库版本，失败时为 `null`，详细原因写入设备日志。移除启动参数后，下次轮询会清除已上报的自检记录。

### 领取 Harness 隔离 GPU 作业

在已配对的 Linux 设备上，同时开启新脚本首跑并指定已安装的镜像和显卡。

```sh
sh ./device.sh --api https://model.example.org --isolated-first-runs --isolated-cuda-image 'sha256:<64位镜像ID>' --isolated-cuda-device 0
```

创建建模任务时设置 `params.device_first_run = {"device_id":"dev_…","requires_cuda":true}`。Harness 为这次实验提供 Python 和 PyTorch CUDA 的运行说明。设备通过容器自检后才可领取，首次领取会绑定镜像 ID 和设备选择器。租约重试和审稿复跑沿用这组目标。设备离线或自检失败时，作业保留在队列；状态接口的 `readiness` 会说明原因。容器自检说明显卡可用，具体算法是否使用显卡仍取决于实验脚本。

维护者可在配好 CDI 的 Linux 主机上验收发布包。下面的命令用同一个镜像和显卡执行两个独立的 Harness v5 作业，在 GPU 上求和并比较两次产物。报告保留执行器摘要、两个作业的任务与结果摘要，以及容器实测的环境。

```sh
python tools/verify-device-cuda.py ./release --harness-first-run --isolated-cuda-image "$IMAGE" --isolated-cuda-device 0 --report harness-cuda.json
```

### 离线核对已完成的设备首跑

用项目账号从同一作业下载三份文件。以 `/api/v1/task-runs/{run_id}/device-first-runs/{job_id}` 为基准地址，保存该地址的 JSON 为 `job.json`，从 `/package` 下载 `task.zip`，从 `/result` 下载 `result.zip`。将三份文件放到同一目录后运行：

```sh
sh ./device.sh --verify-task task.zip --result result.zip --first-run-record job.json
```

Windows 可用 `device.cmd` 执行相同参数。核验逐项检查登记的作业、脚本、输入及结果摘要，GPU 作业还检查首次领取时绑定的镜像和设备。这个命令只读取文件，可在没有原解释器或显卡的设备上核对。成功时输出登记的设备 ID、隔离方式和各个产物的摘要。设备 ID 来自项目账号保存的作业记录。

### 在本地容器首次执行 GPU 实验

在 Linux 设备上准备好上述镜像和单张 CDI 显卡。下例使用同目录的 `experiment.py` 和 `data/in.csv`，脚本应将结果写入 `metrics.csv`。把 `IMAGE` 换成本机镜像的完整 ID。

```sh
IMAGE='sha256:<64位镜像ID>'
sh ./device.sh --prepare-task task.json --script experiment.py --input data/in.csv --expect metrics.csv --timeout-seconds 180
sh ./device.sh --run-task task.json --output result.zip --isolated-cuda-image "$IMAGE" --isolated-cuda-device 0
sh ./device.sh --verify-task task.json --result result.zip
sh ./device.sh --verify-task task.json --result result.zip --replay --isolated-cuda-image "$IMAGE"
```

首跑支持 v1 Python 任务，输入表位于 `data/`。执行器核对输入摘要，以只读方式挂载脚本与数据，在禁网容器内检查 CUDA，再运行脚本。清单时限最多 300 秒，涵盖容器准备、执行和导出。系统内存上限为 2 GiB，可随任务或设备设置降低；此配额不限制显存。

普通核验检查结果包及文件摘要。加上 `--replay` 后会用原镜像新建容器，逐一比较声明输出的内容。两种核验都会显示首跑时记录的镜像、设备选择器和配额。未检测到指定隔离环境时，首跑会报错退出。

维护者可在源码仓库运行 `python tools/verify-device-cuda.py <执行器解压目录> --isolated-cuda-image "$IMAGE" --report cuda-check.json`。此验收会用打包后的命令在显卡上计算 17 + 25，再用新容器复算，核对输出文件、镜像和显卡记录后写入报告。

### 配对与领取作业

在 OpenMathModel 服务端生成一次性配对码。下面以 Windows 平台包为例。Linux 用 `sh ./device.sh`，通用包用 `uv run --locked python -I device.pyz`，后续参数相同。将地址替换为自己的服务地址，按提示输入配对码，并将返回的设备令牌保存到密码管理器。

```shell
.\device.cmd --api https://model.example.org --pair
```

启动执行器后，按提示输入设备令牌。后台服务可通过环境变量 `OMM_DEVICE_TOKEN` 提供令牌。加上 `--once` 可查询一次并在处理完领取的作业后退出。

```shell
.\device.cmd --api https://model.example.org
```

自托管服务使用私有证书颁发机构时，从管理员取得可信的 PEM 格式 CA 证书，在配对和启动命令上都加 `--ca-file "路径/ca.pem"`。服务地址须与证书登记的主机名相符。

当前支持环境探测、一元 CSV 回归、按列统计空白单元格，以及根据选定列生成多张自定义 CSV 结果表。自检输出的 `methods` 列出设备能领取的计算作业。更换版本时，将新包解压至新目录，停止旧进程，再用原服务地址和令牌启动。保留旧目录即可切回原版本。


逐文件回传期间，执行器会在当前用户的本地缓存目录暂存计算结果。相同设备用同一令牌重新领取任务时，校验输入、任务参数、计算程序版本和暂存文件，通过后继续交付。收到最终回执后删除本次暂存。启动或持续运行期间会清理超过 24 小时的暂存，已写完的暂存总量按 256 MiB 回收。设置环境变量 `OMM_DEVICE_CACHE_DIR` 可指定目录，设为 `off` 可关闭。缓存中的结果文件以明文保存，请使用个人目录。

## 自动领取实验复算

将允许自动复算的脚本放进本机专用目录，然后启动已配对的设备。例如在 Windows 上运行

```powershell
.\device.cmd --api https://model.example.org --replay-programs "D:\ModelPrograms"
```

目录最多登记 64 个直接子文件，支持 Python（`.py`）、R（`.R`）和 MATLAB（`.m`）。执行 MATLAB 脚本需在该设备启用已激活的解释器。服务端按语言和源码字节的 SHA-256 匹配本账号的作业。设备每五分钟刷新目录，启动脚本前再次核对。作业持续排队时，用 `--doctor --replay-programs "D:\ModelPrograms"` 查看本机摘要，与作业的 `code_sha256` 对照。换行也会改变摘要。脚本以当前设备账户权限运行，应只放入已审阅且允许处理项目数据的程序。

每次领取对应一个实验版本和一个子问题。执行器校验原始数据、复算所有采用产物，并自动回传。当解释器报告缺少依赖，且设备探测确认该包缺失时，作业回到队列。升级依赖后的本机或其他匹配设备可以接手。[后台复算的服务端设置](../../docs/deployment/self-hosting.md#自动派发实验复算)

## 领取新生成的实验脚本

Linux x86_64 设备可以为已配对账号执行尚无结果的 Python 或 R 实验。先在设备目录检查哪种语言能在隔离环境中实际启动，再开启领取。

```sh
sh device.sh --doctor --isolated-first-runs
sh device.sh --api https://model.example.org --isolated-first-runs
```

查看 `isolated_runtimes` 中各语言的 `available` 和 `detail`。此模式使用发行版的 Python 3 和可选的 R，依赖支持 `--disable-userns` 的 Bubblewrap、libseccomp 和允许创建用户命名空间的系统配置。普通轮询默认只领取原有作业。Windows 设备仍支持 CSV 作业和已登记脚本的复算。

新版执行器在领取时声明对 Harness v2 任务包的支持。选为默认实验设备后，新任务的实验脚本、修复和审稿复算会自动送到这里。只支持 v1 的旧执行器仍可领取其支持的作业。[设置默认设备和单次任务覆盖](../../docs/deployment/self-hosting.md#建模流程自动派发设备实验)

脚本只能读取挂载的系统运行库和本次任务的脚本、数据。输入文件只读，脚本的临时文件放在私有内存文件系统中，进程无法创建网络套接字。每次执行限一个进程和一个线程，最长 300 秒，地址空间上限 1 GiB。完成后仅导出清单指定的文件和有长度限制的日志。解释器和包版本以隔离自检结果为准。[服务端派发与取回结果](../../docs/deployment/self-hosting.md#在设备上首次执行实验脚本)

## 在本机复算实验脚本

每个任务可携带一个不超过 1 MiB 的脚本，最多声明 16 个输入和 16 个输出。输入、输出单文件上限均为 8 MiB，每组总量上限为 32 MiB。

设备也可以离线执行本机信任的脚本。将脚本和输入放在同一任务目录。例如 `model.py` 从 `data/values.csv` 读取数据并生成 `results/total.csv`。在任务目录中运行以下命令，将 `设备目录` 换为执行器的路径。R 脚本使用同样的命令，在设备上安装 R 后将脚本名换为 `model.R`。

```powershell
& '设备目录\device.cmd' --prepare-task task.json --script model.py --input data/values.csv --expect results/total.csv
& '设备目录\device.cmd' --run-task task.json --output result.zip
& '设备目录\device.cmd' --verify-task task.json --result result.zip --replay
```

`--prepare-task` 固定脚本和输入文件的 SHA-256。重复使用 `--input` 或 `--expect` 可声明多个文件。用 `--pack-task task.json --output sources.zip` 将任务交给另一台设备，接收方可直接运行 `--run-task sources.zip --output result.zip` 和 `--verify-task sources.zip --result result.zip --replay`。从项目实验版本下载的复算 ZIP 使用相同命令。执行器在临时目录核对清单、脚本和每个输入文件的摘要，再启动脚本。结果包保留声明的文件和执行回执。单独使用 `--verify-task` 核对清单、文件和摘要，加 `--replay` 会从原始输入再次运行，并比较每个声明文件的字节。输出文件名须尚未使用。

任务默认限时 60 秒，可用 `--timeout-seconds` 调整。Windows 将脚本和子进程纳入同一 Job Object。准备清单时用 `--cpu-seconds` 和 `--memory-mib` 指定整组进程的配额，设备可通过 `OMM_SANDBOX_CPU_SECONDS` 和 `OMM_SANDBOX_MEMORY_MIB` 进一步收紧。回执记录系统读回的配额、用户态 CPU 时间和内存峰值。Linux 使用进程组回收，收到当前平台无法执行的资源配额时会报错。脚本沿用本机账号的文件和网络权限。

本地复算支持 v1 和 v2 结果回执。新生成的 v2 回执包含架构与实测包版本。原生 Python 的 CUDA 自检通过时还会记录显卡环境，离线交换这类结果包时两端均需使用支持 CUDA 记录的执行器。`--replay` 成功后，`environment_comparison` 列出系统、架构、解释器和包版本差异，两次都有 CUDA 记录时还会给出 `cuda_matches`。包版本差异为空对象表示两次观测相同，`null` 表示缺少记录。[登记复算结果](../../docs/deployment/self-hosting.md#登记设备复算结果)

### 离线隔离执行

在 Windows 或支持 bubblewrap 的 Linux x86_64 设备上，对 Python、R 任务加 `--isolated`。以同一任务包复算时，执行器从 v6 回执读取原隔离策略。以下命令在本机完成，无需配对。

```powershell
.\device.cmd --run-task sources.zip --isolated --output isolated-result.zip
.\device.cmd --verify-task sources.zip --result isolated-result.zip --replay
```

Windows 为每次执行创建独立 AppContainer，默认禁网；Job Object 实测 CPU 和内存配额。Python 使用只读的解释器和标准库副本，R 使用本机 AppContainer 可访问的 R 安装。Linux 使用独立网络命名空间和只读输入。隔离任务最长 300 秒，内存上限 1024 MiB。需要从网络取数时，本机操作者可在 `--run-task --isolated` 命令上加 `--allow-network`，回执记录此次授权。联网任务冷复算时须再次传入同一选项。配对设备拉取任务无法指定此选项。原生任务和旧回执继续使用原执行方式。

本机已激活 MATLAB 时，设置 `OMM_LOCAL_MATLAB=1`，可用 `--prepare-task task.json --script model.m` 登记可信脚本并使用原生 `--run-task`。设备只自动领取操作者放入 `--replay-programs` 目录、语言与源码摘要均匹配的复算。仓库验收命令为 `python tools/verify-local-matlab.py`，非标准安装位置可传 `--executable`。
