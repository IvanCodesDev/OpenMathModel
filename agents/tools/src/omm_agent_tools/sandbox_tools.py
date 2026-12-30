"""沙盒 Agent 的工作区工具集（设计 §7.1，H2）。

沙盒 Agent 的全部动作面 = 五个工具：``ws_list / ws_read / ws_write /
python_run(code_run) / env_probe``——写码、跑码、读产物、探环境，除此之外
没有任何触达。四个新工具都经 ``TaskWorkspace`` 的路径安全原语（越界拒绝、
原子写、配额），tier 按最小授权标注（读=readonly、写=workspace_write），
由 RecordingInvoker 统一审计与执行（TOOL_CALLED 事件、超时、崩溃隔离）。

``env_probe`` 产出可复现性指纹（§7.3）：运行时/版本/依赖清单哈希——
SandboxRunReport.env_fingerprint 的数据源；同指纹+同种子+同数据的冷启动
重跑，指标应在浮点容差内一致。H7 切片 1 起它同时是 ExecutorProfile（§13.3）
的数据源：``languages`` 块逐语言报可用 / 版本 / 可执行文件 / 可用包 / 该语言
自己的 deps_hash，``available_languages`` 是能跑的语言顺位表——节点侧按任务卡
language 取对应块拼 SandboxRunReport.env_fingerprint（接线刀）。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import platform
from collections.abc import Callable, Mapping
from typing import Any

from omm_agent_core import ToolResult
from omm_agent_core.sandbox_packages import PYTHON_PROBE_CANDIDATES

from .registry import ToolCallContext, ToolHandler, ToolSpec
from .runners import LANGUAGE_SPECS, LanguageProbe, local_languages, probe_language
from .workspace import TaskWorkspace, WorkspaceViolation

__all__ = [
    "ENV_PROBE_PACKAGE_CANDIDATES",
    "WS_READ_DEFAULT_CHARS",
    "WS_READ_MAX_CHARS",
    "env_fingerprint",
    "language_fingerprint",
    "sandbox_workspace_specs",
]

#: env_probe 输出里逐语言块的形状（探测事实 + 该语言的三键指纹），供接线刀直接取用。
ProbeSource = Callable[[], Mapping[str, LanguageProbe]]

#: ws_read 单次返回的正文硬上限（``limit`` 封顶；节点侧整读按它翻页）。
WS_READ_MAX_CHARS = 20_000

#: ws_read 缺省一段的长度：模型经内环读文件，loops 层把整段观察 JSON 截在 4000 字符，
#: 一段连同元数据与 JSON 转义要装得下，``next_offset`` 才对得上模型真看到的位置。
#: 不设观察上限时仍以此值预览表格和逐行 JSON，脚本可直接读取完整数据。
WS_READ_DEFAULT_CHARS = 3_000

#: env_probe 探测的第三方包候选：与实验提示词的 import 白名单同一来源口径
#: （engine_glue 侧按 sys.executable 探测注入提示词；此处探测的是工具进程
#: 自身，Tier0 沙箱与调用方共享解释器，两者事实一致）。
ENV_PROBE_PACKAGE_CANDIDATES = PYTHON_PROBE_CANDIDATES


def _deps_hash(packages: list[str]) -> str:
    canonical = json.dumps(sorted(packages), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def language_fingerprint(probe: LanguageProbe) -> dict[str, Any]:
    """一种语言的 sandbox-run-report.v1 三键指纹 + 探测事实（接线刀按 language 取用）。

    不可用的语言 version 为空串、deps_hash 对空清单取哈希——形状齐、值如实，
    消费方看 ``available`` 决定要不要用。
    """
    return {
        "runtime": probe.language,
        "version": probe.version or "",
        "deps_hash": _deps_hash(list(probe.packages)),
        "available": probe.available,
        "executable": probe.executable,
        "available_packages": sorted(probe.packages),
        "detail": probe.detail,
    }


def _default_probes() -> Mapping[str, LanguageProbe]:
    """未注入 code_run 时按各语言缺省候选探测（缓存在 runners 里，进程内只跑一次）。"""
    return {language: probe_language(LANGUAGE_SPECS[language]) for language in local_languages()}


def env_fingerprint(probes: ProbeSource | None = None) -> dict[str, Any]:
    """运行环境指纹：SandboxRunReport.env_fingerprint 的生成器。

    顶层 ``runtime / version / deps_hash / available_packages`` 是 Python 的、在
    工具进程内探测（Tier0 沙箱与调用方共享解释器，两者事实一致），形状与值
    自 H2 起不变。deps_hash 只对「候选包是否可用」的清单取哈希（不含具体小版本
    ——清单变化才是复现风险的主信号）。

    ``languages`` 块按语言给 :func:`language_fingerprint`（含在 ``-I`` / ``--vanilla``
    与清洗环境下子进程探到的版本与包，与 code_run 同条件——那才是「生成的代码
    能不能 import」的诚实答案）；``available_languages`` 按 §7.4 顺位列能跑的。
    """
    available = sorted(
        name
        for name in ENV_PROBE_PACKAGE_CANDIDATES
        if importlib.util.find_spec(name) is not None
    )
    language_blocks = {
        language: language_fingerprint(probe)
        for language, probe in (probes or _default_probes)().items()
    }
    return {
        "runtime": "python",
        "version": platform.python_version(),
        "deps_hash": _deps_hash(available),
        "available_packages": available,
        "languages": language_blocks,
        "available_languages": [
            language for language, block in language_blocks.items() if block["available"]
        ],
    }


def _ws_list(workspace: TaskWorkspace):
    def handler(arguments: dict[str, Any], _ctx: ToolCallContext) -> ToolResult:
        prefix = str(arguments.get("prefix") or "").strip()
        files = workspace.list_files()
        if prefix:
            files = [name for name in files if name.startswith(prefix)]
        return ToolResult(status="succeeded", output={"files": files})

    return handler


def _non_negative_int(arguments: Mapping[str, Any], key: str, default: int | None) -> int | None:
    raw = arguments.get(key)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{key} 必须是非负整数，收到 {raw!r}") from None
    if value < 0:
        raise ValueError(f"{key} 必须是非负整数，收到 {raw!r}")
    return value


def _ws_read(
    workspace: TaskWorkspace, default_chars: int | None, max_chars: int | None
) -> ToolHandler:
    """按字符分段读：``offset`` 起读至多 ``limit`` 字符；没读完给 ``next_offset`` 续读。

    元数据排在 ``text`` 之前：观察被下游截断时丢的也只是正文尾巴，续读位置不丢。
    ``default_chars`` 是没给 ``limit`` 时的段长、``max_chars`` 是段长封顶，``None`` 即不设。
    """

    def handler(arguments: dict[str, Any], _ctx: ToolCallContext) -> ToolResult:
        path = str(arguments.get("path") or "")
        table = path.lower().endswith((".csv", ".tsv", ".jsonl", ".ndjson"))
        workbook = path.lower().endswith((".xlsx", ".xlsm"))
        try:
            offset = _non_negative_int(arguments, "offset", 0) or 0
            default_page = default_chars
            if default_page is None and (table or workbook):
                default_page = WS_READ_DEFAULT_CHARS
            limit = _non_negative_int(arguments, "limit", default_page)
        except ValueError as exc:
            return ToolResult(status="failed", error=str(exc))
        try:
            sheets = workspace.worksheet_paths(path) if workbook else []
            if path.lower().endswith((".png", ".jpg", ".jpeg")):
                raw = workspace.read_bytes(path)
                if raw.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
                    # The text tool cannot inspect pixels. Preserve a stable
                    # observation so repeated redraws can be distinguished.
                    return ToolResult(
                        status="failed",
                        error=(f"图片 {path} 是二进制文件，ws_read 不能查看图像。"
                               "请核对生成脚本、产物和实测指标，不要重复读取相同图片。"),
                        output={"binary_image": True, "path": path, "size_bytes": len(raw),
                                "sha256": hashlib.sha256(raw).hexdigest()},
                    )
                text = raw.decode("utf8").replace("\r\n", "\n").replace("\r", "\n")
            else:
                text = "\n".join(sheets) if sheets else workspace.read_text(path)
        except WorkspaceViolation as exc:
            return ToolResult(status="failed", error=str(exc))
        except FileNotFoundError:
            return ToolResult(status="failed", error=f"文件不存在：{path}。请用 ws_list 核对工作区相对路径。")
        except UnicodeDecodeError:
            return ToolResult(
                status="failed",
                error=f"文件不是 UTF-8 文本（二进制产物请经 artifact 通道读取）：{path}",
            )
        if offset > len(text):
            return ToolResult(
                status="failed",
                error=f"offset={offset} 超出文件长度（{path} 共 {len(text)} 字符）",
            )
        size = None if limit is None else max(limit, 1)
        if max_chars is not None:
            size = max_chars if size is None else min(size, max_chars)
        elif (table or workbook) and size is not None:
            size = min(size, WS_READ_MAX_CHARS)
        chunk = text[offset:] if size is None else text[offset : offset + size]
        end = offset + len(chunk)
        truncated = end < len(text)
        output = {
            "path": path, "offset": offset, "total_chars": len(text),
            "truncated": truncated, "next_offset": end if truncated else None,
        }
        if sheets:
            output.update(content_kind="worksheet_index", worksheet_count=len(sheets),
                          usage="这是原工作簿的工作表目录。使用 ws_read 读取下列 CSV 路径以核对表头和数据行。")
        elif table:
            output.update(
                table_preview=True, usage="计算整张表时直接在脚本中读取此路径。仅需定点核对时再取其他片段。",
            )
        output["text"] = chunk
        return ToolResult(status="succeeded", output=output)

    return handler


def _ws_write(workspace: TaskWorkspace):
    def handler(arguments: dict[str, Any], _ctx: ToolCallContext) -> ToolResult:
        path = str(arguments.get("path") or "")
        text = str(arguments.get("text") or "")
        # 新建还是覆盖：收尾运行清理失败运行留下的文件时，只删它们新建的
        created = not workspace.exists(path)
        try:
            if workspace.is_source_input(path):
                return ToolResult(
                    status="failed", error=f"输入文件只读：{path}。请将处理结果写入其他路径。",
                )
            if path.lower().endswith((".png", ".jpg", ".jpeg", ".gif")):
                return ToolResult(
                    status="failed", error="ws_write 只接收文本。请在运行脚本中绘制并保存图像。",
                )
            workspace.write_text(path, text)
        except WorkspaceViolation as exc:
            return ToolResult(status="failed", error=str(exc))
        return ToolResult(
            status="succeeded",
            output={"path": path, "bytes": len(text.encode("utf-8")), "created": created},
        )

    return handler


def _env_probe(probes: ProbeSource | None) -> ToolHandler:
    def handler(_arguments: dict[str, Any], _ctx: ToolCallContext) -> ToolResult:
        return ToolResult(status="succeeded", output=env_fingerprint(probes))

    return handler


def sandbox_workspace_specs(
    workspace: TaskWorkspace,
    probes: ProbeSource | None = None,
    *,
    read_chars: int | None = WS_READ_DEFAULT_CHARS,
    max_read_chars: int | None = WS_READ_MAX_CHARS,
) -> list[ToolSpec]:
    """沙盒 Agent 工具集中除执行工具外的四件（执行工具 = ``python_run`` 与 / 或
    ``code_run``，由装配方一并注册；``python_run`` 保留为过渡别名，事件与预算
    账本连续）。

    ``probes`` 让 env_probe 报装配方真正启用的语言（传 ``code_run.probes``：含
    注入的可执行文件路径）；不传就按各语言缺省候选探测。探测惰性发生在第一次
    env_probe 调用、进程内缓存，注册本身不起子进程。``read_chars`` / ``max_read_chars``
    是 ws_read 的缺省段长与段长封顶。段长未指定时，表格和逐行 JSON 默认分页。
    """
    if read_chars is None and max_read_chars is None:
        read_text = "普通文本从 offset（缺省 0）起读到文件末尾，给 limit 可指定字符数"
    else:
        read_text = (
            f"从 offset（缺省 0）起读 limit 字符（缺省 "
            f"{read_chars if read_chars is not None else '读到文件末尾'}"
            f"{f'、至多 {max_read_chars}' if max_read_chars is not None else ''}）"
        )
    return [
        ToolSpec(
            name="ws_list",
            description="列出工作区内的文件（可选 prefix 过滤）；只读。",
            handler=_ws_list(workspace),
            risk="low",
            timeout_s=10.0,
            tier="readonly",
        ),
        ToolSpec(
            name="ws_read",
            description=(
                f"读取工作区内的 UTF-8 文本文件：{read_text}；"
                "表格与逐行 JSON 默认分页，完整计算可交给脚本。"
                "没读完时 truncated=true 并给 next_offset，带它续读；只读。"
            ),
            handler=_ws_read(workspace, read_chars, max_read_chars),
            risk="low",
            timeout_s=15.0,
            required_args=("path",),
            tier="readonly",
        ),
        ToolSpec(
            name="ws_write",
            description="向工作区写入 UTF-8 文本文件（原子写、路径越界拒绝、配额受限）。",
            handler=_ws_write(workspace),
            risk="medium",
            timeout_s=15.0,
            required_args=("path", "text"),
            tier="workspace_write",
        ),
        ToolSpec(
            name="env_probe",
            description=(
                "探测执行环境：运行时/版本/可用第三方包与依赖指纹（可复现性记录用），"
                "以及各实现语言（python / r …）是否可用、版本与可用包；只读。"
            ),
            handler=_env_probe(probes),
            risk="low",
            # 第一次调用会为每种语言各起一个探测子进程（R 冷启动约 1 s），之后进程内缓存。
            timeout_s=90.0,
            tier="readonly",
        ),
    ]
