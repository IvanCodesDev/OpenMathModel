# OpenMathModel 配对设备执行器

将 ZIP 解压到可写目录，在解压目录中打开终端。按包中的文件选择启动命令。首次运行会准备 Python 3.12，按 `uv.lock` 安装依赖，并在解压目录的 `.venv` 中保存环境。首次安装需要能访问下载源，或已在本机备好 Python 和依赖缓存。

| 解压后的文件 | 查看本机实验方法、语言、CPU 和内存 |
| --- | --- |
| `device.cmd`（Windows x64） | `.\device.cmd --doctor` |
| `device.sh`（Linux x64，glibc 2.17+） | `sh ./device.sh --doctor` |
| 仅有 `device.pyz` 的通用包 | 安装 uv 后运行 `uv run --locked python -I device.pyz --doctor` |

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

## 在本机复算 Python 或 R 脚本

每个任务可携带一个不超过 1 MiB 的脚本，最多声明 16 个输入和 16 个输出。输入、输出单文件上限均为 8 MiB，每组总量上限为 32 MiB。

设备也可以离线执行本机信任的脚本。将脚本和输入放在同一任务目录。例如 `model.py` 从 `data/values.csv` 读取数据并生成 `results/total.csv`。在任务目录中运行以下命令，将 `设备目录` 换为执行器的路径。R 脚本使用同样的命令，在设备上安装 R 后将脚本名换为 `model.R`。

```powershell
& '设备目录\device.cmd' --prepare-task task.json --script model.py --input data/values.csv --expect results/total.csv
& '设备目录\device.cmd' --run-task task.json --output result.zip
& '设备目录\device.cmd' --verify-task task.json --result result.zip --replay
```

`--prepare-task` 固定脚本和输入文件的 SHA-256。重复使用 `--input` 或 `--expect` 可声明多个文件。用 `--pack-task task.json --output sources.zip` 将任务交给另一台设备，解压后直接执行后两条命令。结果包保留声明的文件和执行回执。单独使用 `--verify-task` 核对清单、文件和摘要，加 `--replay` 会从原始输入再次运行，并比较每个声明文件的字节。输出文件名须尚未使用。

任务默认限时 60 秒，可用 `--timeout-seconds` 调整。Windows 将脚本和子进程纳入同一 Job Object。准备清单时用 `--cpu-seconds` 和 `--memory-mib` 指定整组进程的配额，设备可通过 `OMM_SANDBOX_CPU_SECONDS` 和 `OMM_SANDBOX_MEMORY_MIB` 进一步收紧。回执记录系统读回的配额、用户态 CPU 时间和内存峰值。Linux 使用进程组回收，收到当前平台无法执行的资源配额时会报错。脚本沿用本机账号的文件和网络权限。
