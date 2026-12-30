"""多语言 Runner（设计 §7.4，H7 切片 1）：统一 ``code_run`` 入口按 ``language`` 分发。

统一执行契约（§7.4，语言中立）：脚本落到 ``steps/<step_id>/<main.ext>``、子进程
cwd = 工作区根、环境白名单、超时杀进程、stdout / stderr 截断、新建或改写的文件
按后缀归类采集为产物；指标协议同样语言中立——脚本自己打印 ``OMM_METRICS_JSON: {...}``
行 / 落 ``metrics.json``，执行核不解析（那是执行体与节点的事）。超时与截断都可由装配方
关掉（``timeout_s=None`` / ``output_limit=None``）；不限时的部署要给 ``should_stop``，
任务取消时由它把正在跑的脚本连同子进程一起杀掉。

每语言一个 :class:`LanguageSpec`（启动命令、脚本名、可执行文件候选、额外需要
透传的环境变量、版本 / 包探测），共用同一个 :class:`SubprocessRunner` 执行核。
Python、R 可直接使用。MATLAB 由运行机器的所有者显式启用并通过许可证探测。

沙箱边界与 python_runner 相同（Tier0，§7.2）：Windows 回收 Job 内的后代进程，
POSIX 回收同一进程组；脚本仍使用当前账号的文件与网络权限。R 的前端在 POSIX 上是 shell 脚本、在 Windows 上要
从 ``LOCALAPPDATA`` 推算用户库目录，所以 R 额外透传一组**路径类**环境变量
（PATH / HOME / LOCALAPPDATA / R_LIBS_* …）——它们不是秘密；用户密钥类变量
一律不透传。
"""

from __future__ import annotations

import ast
import contextlib
import difflib
import glob
import hashlib
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from omm_agent_core import ArtifactRef, ToolResult
from omm_agent_core.ports import ArtifactStore
from omm_agent_core.sandbox_packages import PYTHON_PROBE_CANDIDATES

from .registry import ToolCallContext
from .run_memo import ExperimentTrialMemo
from .table_profile import cleaned_shape
from .workspace import TaskWorkspace, WorkspaceArtifactStore, WorkspaceViolation

__all__ = [
    "ENV_ALLOWLIST",
    "KIND_BY_SUFFIX",
    "LANGUAGE_ALIASES",
    "LANGUAGE_SPECS",
    "MPLCONFIGDIR",
    "PLANNED_LANGUAGES",
    "PYTHON_SPEC",
    "ProcessLimits",
    "R_SPEC",
    "CompletedRun",
    "LanguageProbe",
    "LanguageSpec",
    "SubprocessRunner",
    "artifact_kind",
    "base_sandbox_env",
    "capped_timeout",
    "clear_probe_cache",
    "clip_output",
    "describe_available",
    "normalize_language",
    "probe_language",
    "resolve_executable",
    "run_process_tree",
    "runner_env",
]

#: 所有语言的子进程都拿到的最小环境（Windows 安全子集 + POSIX 最小值）；不含 PATH、
#: 不含任何用户密钥。语言额外需要的变量在各自 LanguageSpec.env_passthrough 里声明。
ENV_ALLOWLIST: tuple[str, ...] = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    # POSIX minimum for the same code path on CI/containers.
    "LANG",
    "LC_ALL",
)

OUTPUT_LIMIT = 32 * 1024
MAX_ARTIFACTS = 128
MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
# Keep the previous worst-case byte budget (16 * 8 MiB), while allowing
# many small result tables and nested validation receipts to be registered.
MAX_TOTAL_ARTIFACT_BYTES = 128 * 1024 * 1024

#: 版本 / 包探测的子进程预算：R 冷启动约 1 s，MATLAB 级别的运行时后续按需放宽。
PROBE_TIMEOUT_S = 60.0

#: 产物 kind 按后缀（packages/contracts artifact.kind enum），采集的文件不经翻译
#: 直接投影到 v1 契约。`.pdf` 有意不映射为 figure：论文管线把 figure 产物当可内嵌
#: 图片插进正文（figures.py），PDF 进去只会得到一张空图——Rscript 默认图形设备落的
#: `Rplots.pdf` 归 other，模板要求图件显式存 png / svg。
KIND_BY_SUFFIX: Mapping[str, str] = {
    ".svg": "figure",
    ".png": "figure",
    ".jpg": "figure",
    ".jpeg": "figure",
    ".gif": "figure",
    ".csv": "table",
    ".tsv": "table",
    ".py": "code",
    ".r": "code",
    ".m": "code",
    ".jl": "code",
    ".log": "log",
    ".txt": "log",
    ".json": "dataset",
    ".rds": "dataset",
    ".rdata": "dataset",
    ".rda": "dataset",
}

#: 语言别名 → 契约小写标识。与 omm_agent_skills.nodes._LANGUAGE_ALIASES 逐字同口径
#: （skills 不 import tools，两边各存一份；改一处必须改另一处，test_runners 有对照用例
#: 锁住本表的键值）。认不出的原样小写后交给路由判定。
LANGUAGE_ALIASES: Mapping[str, str] = {
    "python": "python", "python3": "python", "py": "python", "cpython": "python",
    "r": "r", "rscript": "r", "r language": "r", "r 语言": "r",
    "matlab": "matlab",
    "julia": "julia",
}

#: §7.4 v3.42 拍板的后续语言：已登记、本刀无执行器。路由到它们时错误文案说清
#: 「尚无执行器」而不是「未知语言」，好让方案阶段的 G1 确认与执行阶段的失败对得上。
PLANNED_LANGUAGES: Mapping[str, str] = {
    "julia": "Julia（未列入 v3.42 拍板范围）",
}

#: 探测脚本打印的单行标记，探测器只认这一行（前面可能有包加载噪声）。
_PROBE_LINE = re.compile(r"^OMM_PROBE_JSON:\s*(\{.*\})\s*$", re.MULTILINE)
_VERSION_IN_TEXT = re.compile(r"(\d+\.\d+(?:\.\d+)?)")


def normalize_language(value: Any) -> str:
    """单个语言值 → 小写标识（空值 → 空串）。"""
    text = str(value or "").strip().lower()
    return LANGUAGE_ALIASES.get(text, text)


@dataclass(frozen=True)
class LanguageSpec:
    """一种实现语言的启动约定：执行核只认这张表，不认语言名。

    ``argv`` / ``probe_argv`` 里的 ``{executable}`` / ``{script}`` 在运行时替换；
    ``executables`` 按序解析——绝对路径直接存在性判定，命令名走 PATH；
    ``search_globs`` 是 PATH 找不到时的兜底安装目录通配（``{ENV}`` 取环境变量，
    缺就跳过），按版本号倒序取最新。
    """

    language: str
    label: str  # 错误文案的主语（python_run 的既有文案用 "python"）
    script_name: str
    argv: tuple[str, ...]
    executables: tuple[str, ...]
    version_argv: tuple[str, ...]
    probe_argv: tuple[str, ...] = ()
    probe_script: str = ""
    package_candidates: tuple[str, ...] = ()
    env_passthrough: tuple[str, ...] = ()
    env_overrides: tuple[tuple[str, str], ...] = ()
    search_globs: tuple[str, ...] = ()

    def command(self, executable: str, script: str, *, cwd: Path | None = None) -> list[str]:
        if self.language == "matlab":
            file = Path(script).absolute()
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,62}", file.stem):
                raise ValueError("MATLAB 脚本名需要是有效的 MATLAB 标识符")
            root = (cwd or file.parent).absolute()
            def literal(path: Path) -> str:
                return "'" + str(path).replace("'", "''") + "'"

            # run(file) changes the current folder to the script's folder. Resolve
            # the script on the search path so its relative data/output paths use cwd.
            statement = (
                f"cd({literal(root)}); addpath({literal(file.parent)},'-begin'); "
                f"assert(strcmp(which('{file.stem}'),{literal(file)})); {file.stem}"
            )
            return [executable, *_MATLAB_FLAGS, "-sd", str(root), "-batch", statement]
        return [
            part.replace("{executable}", executable).replace("{script}", script)
            for part in self.argv
        ]


#: 在 ``python -I`` 与清洗环境下探测：与 python_run 同条件才是「生成的代码能不能 import」
#: 的诚实答案（GPU 探针的同一教训：用户 site-packages 里的包在父进程 import 得到、
#: 在 -I 下不行）。
_PYTHON_PROBE_SCRIPT = (
    "import importlib.metadata as meta, importlib.util, json, platform\n"
    f"cands = {json.dumps(list(PYTHON_PROBE_CANDIDATES))}\n"
    "pk = [n for n in cands if importlib.util.find_spec(n) is not None]\n"
    "versions = {}\n"
    "for name in pk:\n"
    "    try: versions[name] = meta.version('scikit-learn' if name == 'sklearn' else name)\n"
    "    except meta.PackageNotFoundError: pass\n"
    "info = {'version': platform.python_version(), 'packages': pk, 'package_versions': versions}\n"
    "print('OMM_PROBE_JSON: ' + json.dumps(info))\n"
)

#: matplotlib 的配置 / 字体缓存目录：清洗环境里没有 HOME / USERPROFILE，不给它就每次运行
#: 新建临时目录、重建字体缓存，还往 stderr 打一段警告（混进失败诊断）。放工作区外的固定
#: 目录跨运行复用——放工作区里会被产物扫描当成本次产物。
MPLCONFIGDIR = os.path.join(tempfile.gettempdir(), "omm-sandbox-matplotlib")

#: ``-I`` 隐含 ``-E``：沙盒解释器本身不读任何 ``PYTHON*`` 环境变量，UTF-8 模式只能由命令行
#: ``-X utf8`` 给（缺了它 Windows 上 stdout 与不写 encoding 的 open() 都按 GBK）。
#: ``env_overrides`` 的两个 PYTHON* 变量仍要留：脚本自己再起的、不带 ``-I`` 的 Python 子进程
#: 靠它们走 UTF-8。
PYTHON_SPEC = LanguageSpec(
    language="python",
    label="python",
    script_name="main.py",
    # -I ignores PYTHONDONTWRITEBYTECODE. Keep signed app bundles and shared runtimes read-only.
    argv=("{executable}", "-I", "-X", "utf8", "-B", "{script}"),
    executables=(sys.executable,),
    version_argv=("--version",),
    probe_argv=("{executable}", "-I", "-X", "utf8", "-B", "-c", _PYTHON_PROBE_SCRIPT),
    package_candidates=PYTHON_PROBE_CANDIDATES,
    env_passthrough=("CUDA_VISIBLE_DEVICES",),
    env_overrides=(
        ("PYTHONIOENCODING", "utf-8"),
        ("PYTHONUTF8", "1"),
        ("MPLBACKEND", "Agg"),
        ("MPLCONFIGDIR", MPLCONFIGDIR),
    ),
)

#: R 侧包候选：jsonlite 是指标协议的首选序列化器（基础 R 不带，缺席时模板退回
#: sprintf 手写 JSON）；其余是建模常用件。MASS / Matrix 随 R 发行版自带，可当探测器
#: 本身是否工作的对照。
_R_PACKAGE_CANDIDATES: tuple[str, ...] = (
    "jsonlite",
    "MASS",
    "Matrix",
    "ggplot2",
    "data.table",
    "dplyr",
    "tidyr",
    "readr",
    "lme4",
    "forecast",
    "igraph",
    "deSolve",
    "lpSolve",
)

_R_PACKAGE_VECTOR = ", ".join(f'"{name}"' for name in _R_PACKAGE_CANDIDATES)
_R_PROBE_SCRIPT = (
    f"pk <- c({_R_PACKAGE_VECTOR}); "
    "ok <- vapply(pk, function(p) suppressWarnings(requireNamespace(p, quietly = TRUE)), "
    "logical(1)); "
    'vers <- vapply(pk[ok], function(p) as.character(utils::packageVersion(p)), character(1)); '
    'cat("OMM_PROBE_JSON: {\\"version\\": \\"", R.version$major, ".", R.version$minor, '
    '"\\", \\"packages\\": [", paste(sprintf("\\"%s\\"", pk[ok]), collapse = ", "), '
    '"], \\"package_versions\\": {", paste(sprintf("\\"%s\\":\\"%s\\"", pk[ok], vers), collapse = ","), '
    '"}}\\n", sep = "")'
)

R_SPEC = LanguageSpec(
    language="r",
    label="Rscript",
    script_name="main.R",
    # --vanilla = --no-save --no-restore --no-site-file --no-init-file --no-environ：
    # 不读用户 profile / .Renviron，同输入冷启动可复现（§7.3）。
    argv=("{executable}", "--vanilla", "{script}"),
    executables=("Rscript",),
    version_argv=("--version",),
    probe_argv=("{executable}", "--vanilla", "-e", _R_PROBE_SCRIPT),
    package_candidates=_R_PACKAGE_CANDIDATES,
    # 路径类变量，不是秘密：R 前端在 POSIX 是 shell 脚本（要 PATH 上的 sh / sed）；
    # Windows 上用户库 R_LIBS_USER 由 LOCALAPPDATA 推算，缺了就找不到用户装的 jsonlite。
    env_passthrough=(
        "PATH",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "APPDATA",
        "R_HOME",
        "R_USER",
        "R_LIBS",
        "R_LIBS_USER",
        "R_LIBS_SITE",
        "TMPDIR",
    ),
    # Windows 安装器默认不改 PATH（winget 装完 Rscript 也不在 PATH 上）。
    search_globs=(
        "{ProgramFiles}/R/R-*/bin/Rscript.exe",
        "{ProgramFiles(x86)}/R/R-*/bin/Rscript.exe",
        "{LOCALAPPDATA}/Programs/R/R-*/bin/Rscript.exe",
    ),
)

_MATLAB_FLAGS = ("-wait", "-noFigureWindows") if os.name == "nt" else ("-nodisplay",)
_MATLAB_PROBE = (
    "assert(license('test','MATLAB')); p=struct(); "
    "t={'optim','Optimization_Toolbox';'stats','Statistics_Toolbox';'signal','Signal_Toolbox';"
    "'images','Image_Toolbox';'symbolic','Symbolic_Toolbox';"
    "'parallel','Distrib_Computing_Toolbox'}; "
    "for i=1:size(t,1), v=ver(t{i,1}); "
    "if ~isempty(v) && license('test',t{i,2}), "
    "p.(t{i,1})=v(1).Version; end; end; "
    "disp(['OMM_PROBE_JSON: ' jsonencode(struct('version',version,"
    "'packages',{fieldnames(p)'},'package_versions',p))])"
)
MATLAB_SPEC = LanguageSpec(
    language="matlab", label="MATLAB", script_name="main.m", argv=(),
    executables=("matlab",), version_argv=(),
    probe_argv=("{executable}", *_MATLAB_FLAGS, "-batch", _MATLAB_PROBE),
    package_candidates=("optim", "stats", "signal", "images", "symbolic", "parallel"),
    env_passthrough=("PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                     "MLM_LICENSE_FILE", "LM_LICENSE_FILE"),
    search_globs=("{ProgramFiles}/MATLAB/R*/bin/matlab.exe", "/usr/local/MATLAB/R*/bin/matlab",
                  "/Applications/MATLAB_R*.app/bin/matlab"),
)


LANGUAGE_SPECS: Mapping[str, LanguageSpec] = {
    PYTHON_SPEC.language: PYTHON_SPEC,
    R_SPEC.language: R_SPEC,
    MATLAB_SPEC.language: MATLAB_SPEC,
}


def restrict_planning_languages(available: Sequence[str]) -> tuple[str, ...]:
    policy = os.environ.get("OMM_IMPLEMENTATION_LANGUAGES", "").strip()
    if not policy:
        return tuple(available)
    allowed = {normalize_language(item) for item in policy.split(",") if item.strip()}
    if unknown := allowed - LANGUAGE_SPECS.keys():
        raise ValueError("OMM_IMPLEMENTATION_LANGUAGES 包含未知语言 " + ", ".join(sorted(unknown)))
    selected = tuple(name for name in available if name in allowed)
    if not selected:
        raise ValueError("OMM_IMPLEMENTATION_LANGUAGES 指定的运行时均不可用")
    return selected


def local_lane_limit(configured: int) -> int:
    affinity = getattr(os, "sched_getaffinity", None)
    try:
        cores = len(affinity(0)) if affinity else (os.cpu_count() or 1)
    except OSError:
        cores = os.cpu_count() or 1
    return min(configured, max(cores, 1))


def local_languages() -> tuple[str, ...]:
    """MATLAB licenses belong to the local operator. A run cannot opt the host in."""
    enabled = os.environ.get("OMM_LOCAL_MATLAB", "").strip().lower() in {"true", "1", "yes"}
    return tuple(name for name in LANGUAGE_SPECS if name != "matlab" or enabled)


# -- 环境与可执行文件 -----------------------------------------------------------


def base_sandbox_env() -> dict[str, str]:
    """所有语言共用的清洗环境（白名单子集，无 PATH、无密钥）。"""
    return {key: os.environ[key] for key in ENV_ALLOWLIST if key in os.environ}


def runner_env(spec: LanguageSpec) -> dict[str, str]:
    """某语言子进程的完整环境 = 公共白名单 + 该语言声明的透传 + 固定注入。"""
    env = base_sandbox_env()
    for key in spec.env_passthrough:
        if key in os.environ:
            env[key] = os.environ[key]
    env.update(spec.env_overrides)
    # Matplotlib uses WINDIR to discover installed fonts on the first render.
    if os.name == "nt" and spec.language == "python":
        windows_dir = os.environ.get("WINDIR") or env.get("SYSTEMROOT")
        if windows_dir:
            env["WINDIR"] = windows_dir
    # Windows R's UCRT rejects the POSIX name C.UTF-8 and silently parses UTF-8
    # script literals in the C code page. Keep C sorting and a UTF-8 character set.
    locale = (env.get("LC_ALL") or env.get("LANG", "")).lower()
    if os.name == "nt" and spec.language == "r" and locale in {"c.utf-8", "c.utf8"}:
        env.pop("LC_ALL", None)
        env.update(LANG="C", LC_CTYPE=".UTF-8")
    return env


def _version_key(path: str) -> tuple[int, ...]:
    """安装目录名里的版本号（R-4.6.1 → (4, 6, 1)），新版排前。"""
    match = re.search(r"(\d+(?:\.\d+)+)", Path(path).parent.parent.name)
    if match is None:
        return ()
    return tuple(int(part) for part in match.group(1).split("."))


def _expand_glob(pattern: str) -> str | None:
    def substitute(match: re.Match[str]) -> str:
        value = os.environ.get(match.group(1))
        if value is None:
            raise KeyError(match.group(1))
        return value

    try:
        return re.sub(r"\{([^}]+)\}", substitute, pattern)
    except KeyError:
        return None


def resolve_executable(spec: LanguageSpec, override: str | None = None) -> str | None:
    """找到该语言的可执行文件绝对路径；找不到返回 None（调用方决定文案）。

    ``override`` 是装配方指定的路径 / 命令名（例如测试注入的 Rscript 替身、或
    ExecutorProfile 指定的解释器）——给了就只认它，不再回落候选表。
    """
    if spec.language == "matlab" and not override:
        if "matlab" not in local_languages():
            return None
        override = os.environ.get("OMM_MATLAB_EXECUTABLE") or None
    candidates = (override,) if override else spec.executables
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        if path.is_absolute() or os.sep in candidate or (os.altsep and os.altsep in candidate):
            if path.is_file():
                return str(path)
            continue
        found = shutil.which(candidate)
        if found:
            return found
    if override:
        return None
    hits: list[str] = []
    for pattern in spec.search_globs:
        expanded = _expand_glob(pattern)
        if expanded:
            hits.extend(
                os.path.normpath(hit) for hit in glob.glob(expanded) if Path(hit).is_file()
            )
    if not hits:
        return None
    hits.sort(key=lambda path: (_version_key(path), path), reverse=True)
    return hits[0]


# -- 探测（ExecutorProfile 数据源） ------------------------------------------------


@dataclass(frozen=True)
class LanguageProbe:
    """一种语言在本执行器上的事实：可用与否、版本、可执行文件、候选包里可用的子集。

    进 env_probe 输出的 ``languages`` 块，也是 §13.3 ExecutorProfile.languages 的
    数据源；``detail`` 在不可用时说明原因（可行动：装什么、放哪）。
    """

    language: str
    available: bool
    version: str | None
    executable: str | None
    packages: tuple[str, ...]
    detail: str
    # None indicates a legacy or version-only probe. An empty mapping was actually measured.
    package_versions: tuple[tuple[str, str], ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "language": self.language,
            "available": self.available,
            "version": self.version,
            "executable": self.executable,
            "packages": list(self.packages),
            "detail": self.detail,
        }


_probe_cache: dict[tuple[str, str | None], LanguageProbe] = {}
_probe_lock = threading.Lock()


def clear_probe_cache() -> None:
    with _probe_lock:
        _probe_cache.clear()


def _parse_probe_output(text: str) -> tuple[str | None, tuple[str, ...], dict[str, str] | None]:
    version: str | None = None
    packages: tuple[str, ...] = ()
    versions = None
    for match in _PROBE_LINE.finditer(text):
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        raw_version = str(payload.get("version") or "").strip()
        version = raw_version or version
        raw_packages = payload.get("packages")
        if isinstance(raw_packages, list):
            packages = tuple(str(item) for item in raw_packages if str(item).strip())
            raw_versions = payload.get("package_versions")
            if isinstance(raw_versions, dict):
                versions = {
                    name: value for name, value in raw_versions.items()
                    if name in packages and isinstance(value, str) and value
                }
    return version, packages, versions


def _run_probe(
    spec: LanguageSpec, executable: str, timeout_s: float
) -> tuple[str | None, tuple[str, ...], dict[str, str] | None, str]:
    """跑一次探测子进程：优先带包清单的 probe_argv，退回只探版本的 version_argv。

    与正式运行走同一个 :func:`run_process_tree`（同环境、同超时杀树语义）：探测挂住
    不能拖死 env_probe 工具线程。
    """
    env = runner_env(spec)
    cwd = os.getcwd()
    if spec.probe_argv:
        try:
            done = run_process_tree(
                [part.replace("{executable}", executable) for part in spec.probe_argv],
                cwd=cwd,
                env=env,
                timeout_s=timeout_s,
            )
        except OSError as exc:
            return None, (), None, f"探测子进程失败：{type(exc).__name__}: {exc}"
        if done.timed_out:
            return None, (), None, f"探测子进程超过 {timeout_s}s 被杀"
        version, packages, versions = _parse_probe_output(done.stdout + "\n" + done.stderr)
        if version and done.returncode == 0:
            return version, packages, versions, "probe"
        if not spec.version_argv:
            return None, (), None, f"运行时或许可证自检失败（退出码 {done.returncode}）"
    try:
        done = run_process_tree(
            [executable, *spec.version_argv], cwd=cwd, env=env, timeout_s=timeout_s
        )
    except OSError as exc:
        return None, (), None, f"版本探测失败：{type(exc).__name__}: {exc}"
    if done.timed_out:
        return None, (), None, f"版本探测超过 {timeout_s}s 被杀"
    match = _VERSION_IN_TEXT.search(done.stdout + "\n" + done.stderr)
    if match is None:
        return None, (), None, f"版本探测无法解析（退出码 {done.returncode}）"
    return match.group(1), (), None, "version"


def probe_language(
    spec: LanguageSpec,
    executable: str | None = None,
    *,
    timeout_s: float | None = None,
    use_cache: bool = True,
) -> LanguageProbe:
    """探测某语言：解析可执行文件 → 子进程报版本与可用包。结果按 (语言, 指定路径) 缓存。

    探测跑在与 code_run 相同的环境里（同解释器、同白名单），否则「探到了、跑不了」
    会把不存在的能力写进 ExecutorProfile。任何失败都收成 ``available=False`` +
    可行动的 detail，不抛异常——探测器不该让 env_probe 工具崩溃。
    """
    resolved = resolve_executable(spec, executable)
    key = (spec.language, resolved if spec.language == "matlab" else executable)
    if use_cache:
        with _probe_lock:
            cached = _probe_cache.get(key)
        if cached is not None:
            return cached

    if resolved is None:
        where = "、".join(spec.executables) or spec.label
        result = LanguageProbe(
            language=spec.language,
            available=False,
            version=None,
            executable=None,
            packages=(),
            detail=(
                f"未找到 {spec.label} 可执行文件（候选：{where}；PATH 与默认安装目录均无）。"
                f"安装 {spec.label} 后重启执行器，或在装配时显式指定路径。"
            ),
        )
    else:
        timeout = (
            timeout_s
            if timeout_s is not None
            else (90 if spec.language == "matlab" else PROBE_TIMEOUT_S)
        )
        version, packages, versions, how = _run_probe(spec, resolved, timeout)
        if version is None:
            result = LanguageProbe(
                language=spec.language,
                available=False,
                version=None,
                executable=resolved,
                packages=(),
                detail=f"{spec.label} 在 {resolved} 找到但无法运行：{how}",
            )
        else:
            result = LanguageProbe(
                language=spec.language,
                available=True,
                version=version,
                executable=resolved,
                packages=packages,
                detail=f"{spec.label} {version}（{how}）",
                package_versions=tuple(sorted(versions.items())) if versions is not None else None,
            )
    if use_cache:
        with _probe_lock:
            _probe_cache[key] = result
    return result


# -- 执行核 ------------------------------------------------------------------------


@dataclass(frozen=True)
class ProcessLimits:
    """Aggregate user CPU seconds and committed memory for one process tree."""

    cpu_seconds: int | None = None
    memory_mib: int | None = None

    def __post_init__(self) -> None:
        for value in (self.cpu_seconds, self.memory_mib):
            if value is not None and (type(value) is not int or not 1 <= value <= 2**31 - 1):
                raise ValueError("Process limits require positive 32-bit integers")

    @property
    def requested(self) -> bool:
        return self.cpu_seconds is not None or self.memory_mib is not None


@dataclass(frozen=True)
class CompletedRun:
    """一次子进程运行的事实。

    超时或被叫停时 returncode 为 None，stdout / stderr 为被杀前的部分输出。
    """

    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool
    stopped: bool = False
    resources: dict[str, Any] | None = None


#: 杀掉进程树后再收管道的宽限：正常情况瞬时；只有被杀漏的孤儿还握着管道才会等满。
_DRAIN_AFTER_KILL_S = 5.0

#: 给了 ``should_stop`` 时多久问它一次：任务取消到脚本被杀最多差这么久。
_STOP_POLL_S = 1.0


def _stop_requested(should_stop: Callable[[], bool]) -> bool:
    try:
        return bool(should_stop())
    except Exception:  # noqa: BLE001 - 问不到就当没叫停，绝不因探针故障杀掉正常运行
        return False


def capped_timeout(requested: Any, ceiling: float | None) -> float | None:
    """调用方请求的时限与装配上限取小；``None`` 表示不限时（两边都没给就不限）。"""
    if requested is None:
        return ceiling
    value = float(requested)
    return value if ceiling is None else min(value, ceiling)


class _CapturedStream:
    def __init__(self, limit: int | None, *, keep_error_tail: bool = False):
        self.limit = limit
        # Tracebacks end with the exception. Reserve room after warnings and library logs.
        self.tail_limit = min(4096, (limit + 1) // 2) if limit and keep_error_tail else 0
        self.tail = ""
        self.chunks: list[str] = []
        self.length = 0

    def drain(self, stream: Any) -> None:
        # readline() would allocate the entire line before applying the budget.
        with stream, contextlib.suppress(OSError, ValueError):
            while chunk := stream.read(8192):
                if self.limit is None:
                    self.chunks.append(chunk)
                else:
                    if self.length < self.limit:
                        self.chunks.append(chunk[: self.limit - self.length])
                    if self.tail_limit:
                        self.tail = (self.tail + chunk)[-self.tail_limit:]
                self.length += len(chunk)

    def text(self, *, failed: bool = False) -> str:
        value = "".join(self.chunks)
        if self.limit is not None and self.length > self.limit:
            marker = f"\n...(+{self.length - self.limit} chars truncated)"
            if failed and self.tail_limit:
                return value[: self.limit - self.tail_limit] + marker + "\n" + self.tail
            return value + marker
        return value


def run_process_tree(
    command: Sequence[str], *, cwd: str, env: Mapping[str, str], timeout_s: float | None,
    should_stop: Callable[[], bool] | None = None, output_limit: int | None = None,
    process_limits: ProcessLimits = ProcessLimits(),
) -> CompletedRun:
    """Own the launched tree through timeout, cancellation and output collection."""
    if sys.platform == "win32":
        from .windows_job import windows_job

        owner = windows_job(process_limits.cpu_seconds, process_limits.memory_mib)
    elif process_limits.requested:
        raise OSError("当前执行器仅在 Windows 上支持进程组 CPU 和内存配额")
    else:
        owner = contextlib.nullcontext(None)

    with owner as job:
        proc = subprocess.Popen(
            job.command(command) if job else list(command), cwd=cwd, env=dict(env),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", start_new_session=job is None,
        )
        stdout = _CapturedStream(output_limit)
        stderr = _CapturedStream(output_limit, keep_error_tail=True)
        readers = [
            threading.Thread(target=capture.drain, args=(stream,), daemon=True)
            for capture, stream in ((stdout, proc.stdout), (stderr, proc.stderr))
        ]
        timed_out = stopped = False
        cpu_limit = process_limits.cpu_seconds
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        try:
            for reader in readers:
                reader.start()
            while True:
                wait_s = _STOP_POLL_S if should_stop is not None or cpu_limit is not None else None
                if deadline is not None:
                    remaining = max(deadline - time.monotonic(), 0.0)
                    wait_s = remaining if wait_s is None else min(wait_s, remaining)
                try:
                    proc.wait(timeout=wait_s)
                    break
                except subprocess.TimeoutExpired:
                    if deadline is not None and time.monotonic() >= deadline:
                        timed_out = True
                        break
                    if should_stop is not None and _stop_requested(should_stop):
                        stopped = True
                        break
                    # Native job termination can lag behind its accounting under load.
                    if job and cpu_limit is not None and job.cpu_limit_reached(cpu_limit):
                        break
        finally:
            # A script may exit successfully with a background writer still holding a pipe.
            if sys.platform != "win32":
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            if proc.poll() is None:
                if job:
                    job.terminate()
                # Also stop an interpreter launcher still starting the trusted bootstrap.
                proc.kill()
                proc.wait(timeout=_DRAIN_AFTER_KILL_S)
        resources = job.finish() if job else None
    returncode = proc.returncode
    if resources and cpu_limit is not None and resources["user_cpu_seconds"] >= cpu_limit:
        resources["cpu_limit_reached"] = True
        returncode = returncode or 1
    # Closing the job ends remaining Windows descendants before snapshotting files.
    deadline = time.monotonic() + _DRAIN_AFTER_KILL_S
    for reader in readers:
        reader.join(max(0.0, deadline - time.monotonic()))
    return CompletedRun(
        returncode=None if timed_out or stopped else returncode,
        stdout=stdout.text(), stderr=stderr.text(failed=returncode != 0), timed_out=timed_out,
        stopped=stopped, resources=resources,
    )


def artifact_kind(name: str) -> str:
    if name.startswith("cleaned/") and name.lower().endswith((".xlsx", ".json")):
        return "table"
    return KIND_BY_SUFFIX.get(os.path.splitext(name)[1].lower(), "other")


def _fillna_repair_line(source_line: str) -> str:
    """Offer a line edit only for a simple chain of literal fill directions."""
    if not source_line or len(source_line) > 400:
        return ""
    line = source_line.strip()
    try:
        statements = ast.parse(line).body
    except (SyntaxError, ValueError):
        return ""
    if len(statements) != 1 or not isinstance(statements[0], (ast.Assign, ast.AnnAssign, ast.Expr)):
        return ""
    node = statements[0].value
    source = line.encode()
    # AST columns are UTF-8 byte offsets. Edit the outer call first (right to left).
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr != "fillna":
            break
        options = {kw.arg: kw.value for kw in node.keywords}
        method = options.get("method")
        if (node.args or not isinstance(method, ast.Constant)
                or method.value not in ("ffill", "bfill")
                or options.keys() - {"method", "limit", "axis"}):
            return ""
        if any(not isinstance(value, ast.Constant) for value in options.values()):
            return ""
        if node.func.end_col_offset is None or node.end_col_offset is None:
            return ""
        end = node.func.end_col_offset
        start = end - len("fillna")
        if source[start:end] != b"fillna" or not source[end:].lstrip().startswith(b"("):
            return ""
        args = ", ".join(
            source[kw.col_offset:kw.end_col_offset].decode()
            for kw in node.keywords if kw.arg != "method"
        )
        source = source[:start] + f"{method.value}({args})".encode() + source[node.end_col_offset:]
        node = node.func.value
    changed = source.decode()
    return changed if changed != line else ""


def _pandas_error_hint(stderr: str, source_line: str = "") -> str:
    # Inspect the terminal exception, since an earlier error may have been handled.
    terminal = stderr.rstrip().rsplit("\n", 1)[-1]
    missing = re.fullmatch(r"KeyError: '([^'\r\n]{1,80})'", terminal)
    trace = stderr.rsplit("Traceback (most recent call last):", 1)[-1].replace("\\", "/")
    if (terminal == "IndexError: single positional indexer is out-of-bounds"
            and '/pandas/core/indexing.py"' in trace and "in _validate_integer" in trace
            and ".iloc[" in source_line):
        if not re.search(r"\.iloc\[\s*0\s*\]", source_line):
            return ("\niloc 按从零开始的行位置取值。核对所给位置和表长；若变量是年份、年月或样本键，"
                    "先检查它是否在 index 中，再用 loc 按标签取值。")
        note = "\n按位置取首项的结果为空。核对筛选前后的行数、实际键、类型和范围。"
        if re.search(r"month|period|年月|月份", source_line, re.I):
            note += "逐月取前后期时，用月度 Period 或连续月序对齐，核对跨年与缺月。"
        return note + "若原件确实缺观测，保留缺测并报告有效样本数。"
    if (terminal.startswith("KeyError:") and " not in index" in terminal
            and '/pandas/core/frame.py"' in trace and "self.columns._get_indexer_strict(" in trace):
        return (
            "\n批量选列时缺少部分字段。核对报错列名、原表表头和每步合表后的 columns。"
            "pandas merge 的 suffixes 仅用于当次重名列；多来源同结构表可先为各表的测量列按来源命名，再按观测键合并。"
            "保留任务要求的来源，逐一核对输出字段。直接过滤掉报错列会缩小数据覆盖范围。"
        )
    merge_key = re.fullmatch(
        r"ValueError: You are trying to merge on ([\w\[\], .-]+) and ([\w\[\], .-]+) columns for key '([^'\r\n]{1,80})'\..*",
        terminal,
    )
    if merge_key and "/pandas/core/reshape/merge.py" in trace:
        left, right, key = merge_key.groups()
        return (
            f"\n连接键 {key} 左右两侧的类型分别为 {left} 和 {right}。"
            "先查看两侧实际取值，再按其含义统一编码；月份缩写和月份数字需要同一份映射。"
            "核对转换后的唯一键、缺失键及匹配数，再进行连接。按行号拼接无法保证配对。"
        )
    if (terminal == "ValueError: cannot reindex on an axis with duplicate labels"
            and '/pandas/core/frame.py"' in trace and "return self.where(key)" in trace):
        return (
            "\n筛选条件是一张 DataFrame。检查用于筛选的列名是否重复、条件的维度以及行列索引是否唯一。"
            "同结构来源表按列 concat 后，按名称取一个键可能得到多列。回到原表按来源命名测量列，"
            "再按唯一观测键连接。直接删除同名列可能丢失整张来源表的数据。"
        )
    duplicate = re.fullmatch(r"ValueError: The column label '([^'\r\n]{1,80})' is not unique\.", terminal)
    if duplicate and "/pandas/core/reshape/merge.py" in trace and "_get_label_or_level_values" in trace:
        key = duplicate[1]
        return (
            f"\n连接表里有多列名为 {key}。先分别检查左右表的 columns 和每个键的来源。"
            "若是多张表横向 concat 造成的，请回到拼接前，按实际观测键逐表 merge。"
            f"若多张表的列是相同时段，可先逐表 melt(id_vars=[{key!r}], var_name='时段', value_name=来源名)，"
            f"再按 [{key!r}, '时段'] 连接，核对键的唯一性。按任务需要保留未匹配记录。"
            "仅保留第一份同名列会沿用原行序，可能配错观测。"
        )
    if (missing and '/pandas/core/frame.py"' in trace and "in __getitem__" in trace
            and "get_loc(" in trace):
        return (
            f"\n数据表找不到列 {missing[1]}。读取实际的 columns；若报错来自合表后的选列，"
            "先将两侧同名的测量列分别命名（如 source_actual 和 reported_actual），"
            "再按观测键连接、比较两列。"
        )
    if re.fullmatch(
        r"TypeError: (?:NDFrame|Series|DataFrame)\.fillna\(\) got an unexpected keyword argument 'method'",
        terminal,
    ):
        revised = _fillna_repair_line(source_line)
        hint = (
            "\n当前 pandas 的 fillna 不接受 method。保留原填充方向："
            "前向填充用 .ffill()，后向填充用 .bfill()；有 axis 或 limit 时保留原参数。"
            "按时间预测时另行核对填充值在预测时点是否可得。"
        )
        return hint + (f"\n报错行的等价 API 写法：{revised}" if revised else "")
    if terminal.startswith("pandas.errors.MergeError: Passing 'suffixes' which cause duplicate columns"):
        return (
            "\n多表连接生成了同名列。先核对每张表一行代表什么，区分连接键和测量列。"
            "若相同列名表示不同时段，删除原先直接合并宽表的循环，在原位置保留时段列名，用 "
            "df.melt(id_vars=标识列, var_name=时段列, value_name=来源名)，"
            "再按标识列和时段列连接长表，核对键的唯一性和观测数。"
            "若重名列是独立指标，则在连接前按来源命名。在报错行之后追加处理或只改 validate 都无法修复。"
        )
    return ""


def _frame_length_hint(stderr: str, code: str, line: int) -> str:
    if not stderr.rstrip().endswith("ValueError: All arrays must be of the same length"):
        return ""
    trace = stderr.rsplit("Traceback (most recent call last):", 1)[-1].replace("\\", "/")
    if '/pandas/core/internals/construction.py"' not in trace:
        return ""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return ""
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and node.lineno <= line <= node.end_lineno
                and getattr(node.func, "attr", getattr(node.func, "id", "")) == "DataFrame"):
            continue
        data = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "data"), None)
        if isinstance(data, ast.Dict):
            labels = [key.value[:60] for key in data.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)]
            if labels:
                return ("\n结果表构造时列长不同。先核对这些列的长度及样本键：" + "、".join(labels[:10])
                        + "。若预测只覆盖部分样本，在生成每条预测时同时保存其样本键，"
                          "再按键连接观测与基线。直接按最短列截取可能导致样本错位。")
    return ""


def _json_scalar_hint(stderr: str) -> str:
    trace = stderr.rstrip().rsplit("Traceback (most recent call last):", 1)[-1].replace("\\", "/")
    match = re.fullmatch(
        r"TypeError: Object of type (bool_?|u?int(?:8|16|32|64)|float(?:16|32|64)) is not JSON serializable",
        trace.rsplit("\n", 1)[-1],
    )
    if not match or '/json/encoder.py"' not in trace:
        return ""
    kind = match[1]
    native = "bool" if kind.startswith("bool") else "float" if kind.startswith("float") else "int"
    return (f"\nJSON 编码器收到类型 {kind}。若为 NumPy 标量，在创建该字段时用 {native}(value)，"
            "或在已经 import numpy as np 的脚本中给 json.dumps 增加 default=np.generic.item。"
            "后者也处理嵌套值，保留 allow_nan=False。")


def _sklearn_metric_hint(stderr: str, code: str, line: int) -> str:
    trace = stderr.rstrip().rsplit("Traceback (most recent call last):", 1)[-1]
    terminal = trace.rsplit("\n", 1)[-1]
    normalized = trace.replace("\\", "/")
    if (terminal == "ValueError: at least one array or dtype is required"
            and '/sklearn/metrics/_regression.py"' in normalized
            and "np.result_type(*dtypes_orig)" in trace):
        return (
            "\n回归指标在读取输入表的列类型时得到了空列表。请查看真值表和预测表的 "
            "shape、columns，以及选列条件实际匹配的列名。先从原表字段构造目标列，"
            "再按观测键对齐两张表。若多张表用同一组列记录不同时段，"
            "可先把时段列转成长表，再按来源区分测量值。"
        )
    mismatch = re.fullmatch(
        r"ValueError: Found input variables with inconsistent numbers of samples: \[([\d, ]+)\]",
        terminal,
    )
    if mismatch and '/sklearn/metrics/_regression.py"' in normalized:
        return (
            f"\n回归指标收到的样本数为 [{mismatch[1]}]。按相同观测键对齐真值与预测。"
            "用完整留出表构造 X_val（每条观测一行）再调用 model.predict(X_val)。"
            "若基线按定义是训练集估计的单个常数，可用 np.full(len(y_true), 常数) 生成预测。"
            "逐样本计算的模型预测应重新生成；截短真值会改变评估范围。"
        )
    if (not trace.endswith("TypeError: got an unexpected keyword argument 'squared'")
            or '/sklearn/utils/_param_validation.py"' not in normalized):
        return ""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        return ""
    names: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "sklearn.metrics":
            names.update(a.asname or a.name for a in node.names if a.name == "mean_squared_error")
        elif isinstance(node, ast.ImportFrom) and node.module == "sklearn":
            modules.update(a.asname or a.name for a in node.names if a.name == "metrics")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sklearn.metrics":
                    modules.add(alias.asname or alias.name)
                elif alias.name == "sklearn":
                    modules.add((alias.asname or alias.name) + ".metrics")
    calls = []
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        if not ((isinstance(func, ast.Name) and func.id in names)
                or (isinstance(func, ast.Attribute) and func.attr == "mean_squared_error"
                    and isinstance(func.value, (ast.Attribute, ast.Name))
                    and ast.unparse(func.value) in modules)):
            continue
        flag = next((kw for kw in call.keywords if kw.arg == "squared"), None)
        if flag is not None:
            calls.append((call, flag))
    for call, flag in calls:
        if not call.lineno <= line <= (call.end_lineno or call.lineno):
            continue
        hint = (
            "\n当前 sklearn 的 mean_squared_error 不接受 squared。计算 RMSE 时导入 "
            "from sklearn.metrics import root_mean_squared_error 并用它替换旧调用。"
            "计算 MSE 时保留 mean_squared_error 并移除 squared。"
            "两种写法都保留原来的样本、权重和 multioutput 参数。请核对脚本里的其他同类调用。"
        )
        if isinstance(flag.value, ast.Constant) and type(flag.value.value) is bool:
            if not flag.value.value:
                call.func = ast.Name(id="root_mean_squared_error", ctx=ast.Load())
            call.keywords.remove(flag)
            example = ast.unparse(call)
            if len(example) <= 240:
                hint += f"\n本次调用可写为 {example}"
        other_lines = sorted({other.lineno for other, _ in calls if other is not call})
        if other_lines:
            hint += "\n其他传入 squared 的指标调用行号：" + "、".join(map(str, other_lines[:8]))
        return hint
    return ""


def _missing_input_hint(stderr: str, root: Path, files: Mapping[Path, tuple[int, int]]) -> str:
    # Use the captured workspace inventory. A diagnostic never selects a replacement input.
    match = re.search(
        r"""^FileNotFoundError: \[Errno 2\] [^\n]*?: (['"])([^\r\n]{1,512})\1$""",
        stderr.rstrip(), re.MULTILINE,
    )
    if not match:
        return ""
    requested = Path(match[2])
    if (
        not requested.parts or requested.parts[0] not in {"data", "cleaned"}
        or ".." in requested.parts
    ):
        return ""
    directory = root / requested.parent
    names = [p.name for p, (size, _) in files.items() if size >= 0 and p.parent == directory]
    if requested.name in names:
        return ""
    if requested.suffix.lower() == ".csv":
        numbered_sheet = re.compile(r"[0-9]+-(.+\.csv)", re.IGNORECASE)
        numbered = numbered_sheet.fullmatch(requested.name)
        sheet = numbered[1] if numbered else requested.name
        normalized = sheet.replace("_", " ").casefold()
        matches = [name for name in names if (match := numbered_sheet.fullmatch(name))
                   and match[1].replace("_", " ").casefold() == normalized]
        if len(matches) == 1:
            actual = (requested.parent / matches[0]).as_posix()
            return (
                f"\n同目录中名称相近的输入文件：{actual}。请用 ws_list 核对所需表的完整路径，"
                "保留原文件名的编号和空格。按目录中已有的路径读取，不要用 enumerate 或替换空格拼文件名。"
            )
    nearby = difflib.get_close_matches(requested.name, names, n=2, cutoff=0.8)
    if not nearby:
        return ""
    choices = "、".join((requested.parent / name).as_posix() for name in nearby)
    return f"\n同目录中名称相近的输入文件：{choices}。请核对文件内容后使用实际路径。"


def _written_paths(
    root: Path, before: dict[Path, tuple[int, int]], after: dict[Path, tuple[int, int]]
) -> dict[str, list[str]]:
    """本次运行在工作区里新建 / 改写 / 删掉的文件（工作区相对路径，空的不列）。

    产物引用只带文件名；收尾运行要删掉失败运行留下的文件，得知道它们在工作区的哪个位置、
    是这次新建的还是原本就在。
    """

    def relative(paths: Iterable[Path]) -> list[str]:
        return sorted(path.relative_to(root).as_posix() for path in paths)

    written = {
        "created_files": relative(path for path in after if path not in before),
        "modified_files": relative(
            path for path, state in after.items() if path in before and before[path] != state
        ),
        "deleted_files": relative(path for path in before if path not in after),
    }
    return {key: paths for key, paths in written.items() if paths}


def clip_output(text: str, limit: int | None = OUTPUT_LIMIT) -> str:
    """保头截断（``None`` = 原样返回）。"""
    if limit is not None and len(text) > limit:
        return text[:limit] + f"\n...(+{len(text) - limit} chars truncated)"
    return text


class SubprocessRunner:
    """一种语言的子进程执行核：脚本落盘 → 快照 → 运行 → 截断 → 采集产物。

    与 python_run 的历史行为逐字节一致（PythonSandbox 现在只是它的薄壳）：脚本写到
    ``steps/<step_id>/<script_name>``、cwd = 工作区根（ws_* / 断言 / 下发数据都说
    工作区相对路径，生成代码里的相对路径必须落到同一个根）、快照在写脚本之后
    （脚本本身不算产物）、扫全工作区（代码可在根下任意位置建文件）。快照记每个文件的
    大小与修改时间，新建和改写都算本次产物：回退重做那一轮重写上一轮同名的图 / 结果表，
    只认新建就采集不到。

    ``timeout_s`` / ``output_limit`` 为 ``None`` 即不限时、不截断；``should_stop`` 返回真时
    正在跑的脚本连同子进程被杀掉，这次运行按失败返回。
    """

    def __init__(
        self,
        spec: LanguageSpec,
        workspace: TaskWorkspace,
        *,
        executable: str | None = None,
        timeout_s: float | None = 60.0,
        store: ArtifactStore | None = None,
        output_limit: int | None = OUTPUT_LIMIT,
        should_stop: Callable[[], bool] | None = None,
        process_limits: ProcessLimits = ProcessLimits(),
    ) -> None:
        self.spec = spec
        self._workspace = workspace
        self._store = store or WorkspaceArtifactStore(workspace)
        self._executable_override = executable
        self.timeout_s = timeout_s
        self.output_limit = output_limit
        self._should_stop = should_stop
        self._process_limits = process_limits
        self._trial_memo = ExperimentTrialMemo()
        self._warm_session = None
        self._warm_scope: tuple[str, str] | None = None
        self._close_warm = None
        self._matlab_lock = threading.Lock()

    @property
    def language(self) -> str:
        return self.spec.language

    def resolve_executable(self) -> str | None:
        return resolve_executable(self.spec, self._executable_override)

    def probe(self, *, use_cache: bool = True) -> LanguageProbe:
        return probe_language(self.spec, self._executable_override, use_cache=use_cache)

    def available(self) -> bool:
        if self.language == "matlab":
            return self.probe().available
        return self.resolve_executable() is not None

    def _matlab_run(self, command, ctx, cwd, env, limit, warm):
        from .matlab_session import MatlabTrialSession, run_cold

        scope = (ctx.run_id, ctx.step_id)
        # Per-process CPU/memory quotas and all independent reviews use a fresh process.
        warm = warm and not self._process_limits.requested
        with self._matlab_lock:
            session = self._warm_session
            if session and (not warm or self._warm_scope != scope or session.done.is_set()):
                self._close_warm()
                self._warm_session = session = None
            if warm and session is None:
                session = MatlabTrialSession.open(command, env)
                if session:
                    self._warm_session = session
                    self._warm_scope = scope
                    self._close_warm = weakref.finalize(self, session.close)
            if session:
                try:
                    return session.execute(command[-1], limit, self._should_stop, self.output_limit)
                except (OSError, ValueError, KeyError, TypeError):
                    self._close_warm()
                    self._warm_session = None
                    raise
            return run_cold(
                command, cwd, env, limit, self._should_stop, self.output_limit, self._process_limits
            )

    def close(self) -> None:
        """Release a retained local license immediately when the caller finishes."""
        with self._matlab_lock:
            if self._warm_session is not None:
                self._close_warm()
                self._warm_session = None

    def run(
        self, code: str, ctx: ToolCallContext, timeout_s: float | None = None,
        *, check_figure_layout: bool | str = False, memoize: bool = False, warm: bool = False,
        verification: dict | None = None,
    ) -> ToolResult:
        try:
            self._workspace.restore_source_inputs()
        except (OSError, WorkspaceViolation) as exc:
            return ToolResult(status="failed", error=f"原始输入无法恢复：{exc}")
        if verification or not memoize or (self._should_stop and self._should_stop()):
            return self._execute(
                code, ctx, timeout_s, check_figure_layout=check_figure_layout, warm=warm, verification=verification
            )
        probe = self.probe()
        options = {
            "run": ctx.run_id,
            "step": ctx.step_id,
            "timeout": capped_timeout(timeout_s, self.timeout_s),
            "layout": check_figure_layout,
            "warm": warm,
        }
        memo = self._trial_memo
        before = memo.snapshot(self._workspace)
        key = memo.key_for(before, code, probe, options)
        hit = memo.lookup(key)
        if hit is not None:
            return hit
        result = self._execute(
            code, ctx, timeout_s, check_figure_layout=check_figure_layout, warm=warm
        )
        retained = None
        if (
            key is not None
            and result.ok
            and result.output.get("artifact_capture_complete") is not False
        ):
            after = memo.snapshot(self._workspace)
            own_script = f"steps/{ctx.step_id}/{self.spec.script_name}"
            if after is not None and all(
                after.get(name) == digest for name, digest in before.items() if name != own_script
            ):
                retained = memo.key_for(after, code, probe, options)
        memo.record(retained, result)
        return result

    def _execute(
        self, code: str, ctx: ToolCallContext, timeout_s: float | None = None,
        *, check_figure_layout: bool | str = False, warm: bool = False,
        verification: dict | None = None,
    ) -> ToolResult:
        """运行一段代码；输出 dict = exit_code / stdout / stderr / files[/ skipped_files]，
        另有本次新建 / 改写 / 删掉的工作区相对路径（created_files / modified_files /
        deleted_files，空的不列；超时或被叫停的运行也报，它写下的文件同样留在工作区）。"""
        limit = capped_timeout(timeout_s, self.timeout_s)
        executable = self.resolve_executable()
        if executable is None:
            probe = self.probe()
            return ToolResult(
                status="failed",
                error=f"{self.spec.label} 运行时不可用：{probe.detail}",
            )

        step_dir_rel = f"steps/{ctx.step_id}"
        script_name = f"{step_dir_rel}/{self.spec.script_name}"
        script_path = self._workspace.write_text(script_name, code)

        scan_root = self._workspace.root
        before = self._workspace.file_states()

        check_layout = check_figure_layout in (True, "advisory") and self.language in {"python", "r"}
        command = self.spec.command(executable, str(script_path), cwd=scan_root)
        env = runner_env(self.spec)
        observations = [] if check_layout else None
        verify = self.language == "python" and bool(verification)
        accesses = None
        with tempfile.TemporaryDirectory() if check_layout or verify else contextlib.nullcontext() as scratch:
            entry = len(command) - 1
            if check_layout and self.language == "python":
                receipt = Path(scratch) / "layout.json"
                command[-1:] = [str(Path(__file__).with_name("figure_layout.py")), str(script_path), str(receipt)]
            elif scratch is not None and "--vanilla" in command:
                # Preserve the real --file, commandArgs(), top-level execution and auto-print.
                # The bundled profile replaces the user's entirely, including a project .Rprofile.
                vanilla = command.index("--vanilla")
                command[vanilla:vanilla + 1] = ["--no-environ", "--no-site-file", "--no-restore", "--no-save"]
                env.update(
                    R_PROFILE_USER=str(Path(__file__).with_name("figure_layout.R")),
                    OMM_R_FIGURE_LAYOUT=scratch,
                )
            if verify:
                control = Path(scratch) / "inputs.json"
                control.write_text(json.dumps(verification), encoding="utf-8")
                command[entry:entry] = [str(Path(__file__).with_name("verification_inputs.py")), str(control)]
            try:
                if self.language == "matlab":
                    completed = self._matlab_run(command, ctx, scan_root, env, limit, warm)
                else:
                    completed = run_process_tree(
                        command, cwd=str(scan_root), env=env,
                        timeout_s=limit, should_stop=self._should_stop,
                        output_limit=self.output_limit, process_limits=self._process_limits,
                    )
            except OSError as exc:
                return ToolResult(status="failed", error=f"{self.spec.label} 执行器错误：{exc}")
            if verify and completed.returncode == 0:
                with contextlib.suppress(OSError, ValueError):
                    accesses = json.loads((Path(scratch) / "opened.json").read_text(encoding="utf-8"))
            if check_layout and not completed.timed_out and not completed.stopped:
                if self.language == "r":
                    from .figure_layout import read_r_layouts

                    observations = read_r_layouts(Path(scratch))
                elif receipt.is_file():
                    with contextlib.suppress(OSError, ValueError):
                        observations = json.loads(receipt.read_text(encoding="utf-8"))
        try:
            changed_inputs = self._workspace.restore_source_inputs()
        except (OSError, WorkspaceViolation) as exc:
            return ToolResult(status="failed", error=f"运行后原始输入无法核验：{exc}")
        if changed_inputs:
            guidance = "请从原表重新计算，将清洗表和结果写入新路径。"
            if any(path.startswith("cleaned/") for path in changed_inputs):
                guidance = (
                    "清洗表已由数据准备阶段交付。删除对上述只读路径的写入和删除操作，"
                    "直接读取清洗表。若需从原表独立复核，在内存中计算并比较，仅将本轮结果写到新路径。"
                )
            return ToolResult(
                status="failed",
                error="脚本改写了原始输入，已恢复：" + "、".join(changed_inputs)
                + "。本次结果未采用。" + guidance,
            )
        after = self._workspace.file_states()
        written = _written_paths(scan_root, before, after)
        streams = {
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            # Explicit receipt: absence of changed-file fields in older runners
            # is not proof that a diagnostic left the accepted results intact.
            "workspace_unchanged": before == after,
        }
        if completed.resources is not None:
            streams["process_resources"] = completed.resources
        if completed.timed_out:
            return ToolResult(
                status="timeout",
                error=f"{self.spec.label} run exceeded {limit}s and was killed",
                output={**streams, **written},
            )
        if completed.stopped:
            return ToolResult(
                status="failed",
                error=f"任务已取消：{self.spec.label} 运行被中止，整棵进程树已结束",
                output={**streams, **written},
            )

        if verify and completed.returncode == 0:
            if not isinstance(accesses, list) or not all(isinstance(path, str) for path in accesses):
                return ToolResult(status="failed", error="独立复核缺少文件访问回执，请正常完成脚本。")
            streams["verification_opened"] = accesses
            if "OMM_METRICS_JSON" in completed.stdout:
                for key, label in (("originals", "原始数据"), ("results", "已交付的实验结果表")):
                    paths = verification.get(key, [])
                    if paths and not set(paths).intersection(accesses):
                        return ToolResult(status="failed", error=f"独立复核脚本未打开{label}。"
                                          "请用同一脚本从原表重算，读取结果表逐项比较，禁止重写结果。"
                                          + "可读路径：" + "、".join(paths[:6]), output=streams)
        if completed.returncode == 0:
            # Bind the runner's own input, never a value printed by the script.
            # Compare bytes before publishing any products. Workspace tools
            # normalize line endings, which would hide a change of version.
            try:
                staged = self._workspace.read_bytes(script_name)
            except (OSError, WorkspaceViolation):
                staged = None
            if staged != code.encode("utf-8"):
                return ToolResult(
                    status="failed", output={**streams, **written},
                    error="运行入口文件已改变或无法读取。本次结果未采用，请保留执行脚本原文。",
                )
            streams["executed_script_sha256"] = hashlib.sha256(staged).hexdigest()
        captured, skipped, layouts, cleaned = self._collect_artifacts(
            before, after, ctx, observations
        )
        artifacts = tuple(captured.values())
        layout_errors = [
            row for row in layouts if row["status"] in {"overlap", "clipped", "missing_glyphs"}
        ]
        output: dict[str, Any] = {
            "exit_code": completed.returncode,
            **streams,
            "files": [ref.uri for ref in artifacts],
            **written,
        }
        if skipped:
            output["skipped_files"] = skipped
            output["artifact_capture_complete"] = False
        if layouts:
            output["figure_layout"] = layouts
        if cleaned:
            output["cleaned_tables"] = cleaned

        if completed.returncode != 0:
            error = f"{self.spec.label} exited with code {completed.returncode}"
            if verify and "PermissionError: 独立复核尝试改写只读文件" in completed.stderr:
                error += ("\n独立复核不得写入清洗表或结果表。删除所有保存和导出步骤，"
                          "只在内存中从原表复算，并读取已交付的结果表进行比较。")
            if self.language == "python":
                # The last 1,500 characters of a library traceback often contain only
                # library internals. Keep the innermost frame in the submitted source.
                pattern = rf'^  File "{re.escape(str(script_path))}", line ([1-9][0-9]{{0,8}})\b'
                frames = re.findall(pattern, completed.stderr, re.MULTILINE)
                lines = code.splitlines()
                source_line = ""
                scalar_hint = _json_scalar_hint(completed.stderr)
                if frames and 0 < (line := int(frames[-1])) <= len(lines):
                    source_line = lines[line - 1]
                    error += f"\n提交脚本第 {line} 行：{source_line.strip()[:240]}"
                    error += _sklearn_metric_hint(completed.stderr, code, line)
                    error += _frame_length_hint(completed.stderr, code, line)
                    if "DictReader" in code and re.search(
                        r"TypeError: '[<>]=?' not supported between instances of "
                        r"(?:'str' and '(?:int|float)'|'(?:int|float)' and 'str')$",
                        completed.stderr.rstrip(),
                    ):
                        error += ("\ncsv.DictReader 返回字符串。先检查空值和非法值，将数值列转换为 float 或 int，"
                                  "把转换后的数值保存到后续统计使用的记录中，再进行比较。")
                    last_error = completed.stderr.rstrip().rsplit("\n", 1)[-1]
                    if "DictReader" in code and last_error in (
                        "ValueError: could not convert string to float: ''",
                        "ValueError: invalid literal for int() with base 10: ''",
                    ):
                        error += ("\ncsv.DictReader 空单元格返回空字符串，单查 None 无效。"
                                  "转换前先取 text = (row.get(field) or '').strip()，"
                                  "text 为空时按题面缺失值规则处理，不要填成零。")
                    if "DictWriter" in code and last_error.startswith(
                        "ValueError: dict contains fields not in fieldnames:"
                    ):
                        error += ("\ncsv.DictWriter 的表头与写入行的键不匹配。"
                                  "若题面要求保留原列，用 reader.fieldnames 作为完整表头。"
                                  "若限定输出列，请逐行只构造允许的键，避免静默丢列。")
                    if last_error in ("NameError: name 'ws_read' is not defined",
                                     "NameError: name 'ws_list' is not defined"):
                        error += ("\nws_read 和 ws_list 是单独调用的工作区工具。删除脚本内的工具调用，"
                                  "直接用 open 读取已核实的工作区相对路径。")
                    if missing_module := re.fullmatch(
                        r"NameError: name '(np|plt|json)' is not defined(?:\. Did you forget to import 'json'\?)?",
                        last_error,
                    ):
                        output["missing_import"] = {"line": line, "name": missing_module[1]}
                    missing_dir = re.fullmatch(
                        r"OSError: Cannot save file into a non-existent directory: '(cleaned|figures)'",
                        last_error,
                    )
                    missing_file = re.fullmatch(
                        r"FileNotFoundError: \[Errno 2\] No such file or directory: "
                        r"'(cleaned|figures)/[^/\\']+'", last_error,
                    )
                    if missing := missing_dir or missing_file:
                        output["missing_output_dir"] = {"line": line, "directory": missing[1]}
                    if completed.stderr.rstrip().endswith((
                        "TypeError: NDFrame.fillna() got an unexpected keyword argument 'method'",
                        "TypeError: Series.fillna() got an unexpected keyword argument 'method'",
                        "TypeError: DataFrame.fillna() got an unexpected keyword argument 'method'",
                    )) and (fixed := _fillna_repair_line(source_line)):
                        output["fillna_line_edit"] = {"line": line, "before": source_line.strip(), "after": fixed}
                    if scalar_hint:
                        output["metrics_json_error_line"] = line
                    elif re.fullmatch(r"NameError: name 'json' is not defined(?:\. Did you forget to import 'json'\?)?",
                                      completed.stderr.rstrip().rsplit("\n", 1)[-1]):
                        output["metrics_json_missing_import_line"] = line
                error += _pandas_error_hint(completed.stderr, source_line)
                error += scalar_hint
                error += _missing_input_hint(completed.stderr, scan_root, after)
            return ToolResult(
                status="failed",
                error=error,
                output=output,
                artifacts=tuple(artifacts),
            )
        if skipped:
            return ToolResult(
                status="failed",
                error="运行已结束，但产物采集不完整：" + "；".join(skipped)
                      + "。请整理输出或拆分文件后重新登记，不能将缺失的产物视为已交付。",
                output=output,
                artifacts=tuple(artifacts),
            )
        if layout_errors:
            details = []
            edges = {"left": "左边", "bottom": "底边", "right": "右边", "top": "顶边"}
            guide_names = {"tick.x": "横轴刻度", "tick.y": "纵轴刻度", "tick.z": "Z 轴刻度",
                           "legend": "图例文字", "legend.key": "图例符号", "legend.frame": "图例背景",
                           "panel": "子图背景", "title": "标题",
                           "axis.x": "横轴名称", "axis.y": "纵轴名称", "axis.z": "Z 轴名称"}
            for row in layout_errors:
                if row.get("missing_glyphs"):
                    glyphs = "".join(row["missing_glyphs"])
                    details.append(
                        f"{row['path']} 中文缺字「{glyphs}」。请在创建图件前把已安装的中文字体"
                        "（如 Microsoft YaHei、Noto Sans CJK SC、PingFang SC）放在西文字体前面。"
                        "环境缺少中文字体时可用含义一致的英文标签"
                    )
                if row.get("overlaps"):
                    pair = row["overlaps"][0]
                    details.append(f"图件标题重叠：{row['path']}「{pair['first_text']}」与「{pair['second_text']}」"
                                   f"垂直相交 {pair['height_pt']} pt")
                for label in row.get("clipped_labels", ()):
                    outside = "、".join(f"{edges[k]} {v} pt" for k, v in label["outside_pt"].items())
                    details.append(f"坐标轴标签被裁切：{row['path']} 的 {label['axis'].upper()} 轴"
                                   f"「{label['text']}」超出{outside}")
                for label in row.get("clipped_guides", ()):
                    outside = "、".join(f"{edges[k]} {v} pt" for k, v in label["outside_pt"].items())
                    details.append(f"{row['path']} 的{guide_names[label['kind']]}「{label['text']}」"
                                   f"被裁切，超出{outside}")
                for pair in row.get("guide_overlaps", ()):
                    a, b = pair["first"], pair["second"]
                    details.append(f"{row['path']} 的{guide_names[a['kind']]}「{a['text']}」与"
                                   f"{guide_names[b['kind']]}「{b['text']}」重叠")
            grouped = [text if count == 1 else f"{text}（{count} 处）" for text, count in Counter(details).items()]
            issue = "。".join(grouped) + "。请保留面板标题、轴标签、单位、分类刻度、图例系列和原有统计量，调整边距、图幅、刻度排布或图例位置后重新导出。"
            if check_figure_layout == "advisory":
                output["figure_layout_warning"] = issue
            else:
                return ToolResult(status="failed", error=issue, output=output, artifacts=tuple(artifacts))
        return ToolResult(
            status="succeeded", output=output, artifacts=artifacts,
            artifact_paths={ref.artifact_id: path for path, ref in captured.items()},
        )

    def _collect_artifacts(
        self,
        before: dict[Path, tuple[int, int]],
        after: dict[Path, tuple[int, int]],
        ctx: ToolCallContext,
        observations: list[dict[str, Any]] | None,
    ) -> tuple[dict[str, ArtifactRef], list[str], list[dict[str, Any]], list[dict[str, Any]]]:
        artifacts: dict[str, ArtifactRef] = {}
        cleaned: list[dict[str, Any]] = []
        skipped: list[str] = []
        layouts: list[dict[str, Any]] = []
        # Different devices or grob names can yield identical image bytes. A less
        # informative observation must not erase an established title collision.
        rank = {"checked": 1, "missing_glyphs": 2, "clipped": 3, "overlap": 4}
        direct = {}
        ambiguous_clipping = set()
        title_collisions = {}
        by_digest: dict[str, dict[str, Any]] = {}
        for row in observations or ():
            digest = row.get("sha256")
            if not digest:
                continue
            previous = by_digest.get(digest)
            if previous is not None and any(row.get(key, []) != previous.get(key, [])
                    for key in ("clipped_labels", "clipped_guides", "guide_overlaps")):
                ambiguous_clipping.add(digest)
            if row.get("overlaps"):
                title_collisions[digest] = row
            direct[row["path"], digest] = row
            if previous is None or rank.get(row["status"], 0) > rank.get(previous["status"], 0):
                by_digest[digest] = row
        observed_paths = {r["path"] for r in observations or ()}
        changed = sorted(path for path, state in after.items() if before.get(path) != state)
        captured_bytes = 0
        for path in changed:
            relative = path.relative_to(self._workspace.root).as_posix()
            # restore_source_inputs already rejected byte changes. A timestamp
            # change alone must not turn a staged dependency into a lane output.
            try:
                if after[path][0] >= 0 and self._workspace.is_source_input(relative):
                    continue
            except (OSError, WorkspaceViolation) as exc:
                skipped.append(f"{relative} ({exc})")
                continue
            if len(artifacts) >= MAX_ARTIFACTS:
                skipped.append(f"{path.name} (artifact limit {MAX_ARTIFACTS})")
                continue
            size = after[path][0]
            if size > MAX_ARTIFACT_BYTES:
                skipped.append(f"{path.name} ({size} bytes over limit)")
                continue
            if captured_bytes + size > MAX_TOTAL_ARTIFACT_BYTES:
                skipped.append(f"{path.name} (total artifact bytes over limit {MAX_TOTAL_ARTIFACT_BYTES})")
                continue
            try:
                content = self._workspace.read_snapshot_file(path, after[path])
            except (OSError, WorkspaceViolation) as exc:
                skipped.append(f"{relative} ({exc})")
                continue
            if observations is not None:
                digest = hashlib.sha256(content).hexdigest() if by_digest else None
                strongest = by_digest.get(digest)
                authored = direct.get((relative, digest))
                # An off-page label can leave exactly the same bytes as an
                # intentionally unlabelled figure. Respect the actual export.
                row = authored or strongest
                if authored is None and digest in ambiguous_clipping:
                    row = {"status": "unverified", "sha256": digest}
                collision = title_collisions.get(digest)
                if collision and not row.get("overlaps"):
                    title_fields = ("status", "title_count", "minimum_vertical_gap_pt", "overlaps")
                    row = {**row, **{key: collision[key] for key in title_fields}}
                    if "title_labels" in collision:
                        row["title_labels"] = collision["title_labels"]
                if row is not None:
                    layouts.append({**row, "path": relative})
                    if row["status"] in {"overlap", "clipped", "missing_glyphs"}:
                        continue
                elif relative in observed_paths or artifact_kind(path.name) == "figure":
                    layouts.append({"path": relative, "status": "unverified"})
            media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            artifacts[relative] = self._store.put(
                run_id=self._workspace.run_id,
                kind=artifact_kind(relative),
                name=path.name,
                content=content,
                media_type=media_type,
                producer_step=ctx.step_id,
            )
            if shape := cleaned_shape(content, relative):
                ref = artifacts[relative]
                cleaned.append({
                    "path": relative, "artifact_id": ref.artifact_id, "sha256": ref.sha256, **shape,
                })
            captured_bytes += len(content)
        return artifacts, skipped, layouts, cleaned


def describe_available(runners: Sequence[SubprocessRunner]) -> str:
    """给错误文案用的「当前可用语言」清单（按顺位、只列真的能跑的）。"""
    names = [runner.language for runner in runners if runner.available()]
    return "、".join(names) if names else "（无）"
