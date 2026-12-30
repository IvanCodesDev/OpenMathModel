"""文本协议会话适配器：LlmPort 的会话扩展 → 内环 ChatFn。

沙盒 Agent 执行体（harness ``run_sandbox_task``）需要「多轮对话 + 工具调用」
的 ChatFn；控制面的模型出口（EngineLlmPort 及其测试替身）走用户配置的五种
协议，不依赖厂商原生 function calling。两者之间用**文本协议**衔接：

- 端口侧鸭子契约：``chat_text(messages, label=...) -> str``——收 role∈
  {system,user,assistant} 的 dict 消息序列，返回原始回复文本。传输重试、
  预算记账、过程事件全部留在端口内部（与 ``complete`` 同一条出口纪律）。
- 模型侧信封约定：需要调用工具时先写一句中文说明（端口把它发成执行轨迹里的
  agent_note 旁白），紧接着一个 JSON 对象 ``{"tool": "<工具名>", "arguments": {...}}``；
  适配器把它解析成合成 ToolCall 交给内环，工具观察以 user 消息回给模型。终答是不含
  ``tool`` 键的 JSON，原样透传给内环的 parser/validator（结构违约走 R1 修复梯）。
- 信封走样的宽容：参数与 ``tool`` 平级的扁平信封、``arguments`` 写成 JSON 字符串，都还原成
  参数；一条回复写了几个信封只执行第一个，下一条工具结果末尾告知其余没执行；工具报缺参时，
  在那条工具结果末尾附该工具的正确信封写法。
- 模型原生工具调用标记漏进正文（DeepSeek 的 ``<｜｜DSML｜｜ invoke …>`` 块）：没有 JSON 信封
  时按第一个 invoke 还原成信封执行，下一条工具结果末尾提示改回信封写法；与 JSON 信封同时
  出现时只执行信封，并告知原生标记里的调用没有执行。

协议指令文本（:func:`tool_protocol_note`）由本模块单点持有，节点装配任务卡
时拼进 task_brief——模型看到的协议说明与适配器的解析规则永远同源。
"""

from __future__ import annotations

import itertools
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, NamedTuple, Protocol, TypeGuard, runtime_checkable

from omm_agent_harness import Message, Reply, ToolCall, Usage
from omm_agent_harness.loops import TABLE_PAGE_NOTE
from omm_agent_harness.sandbox_agent import PYTHON_SOURCE_REQUEST

from .review_reads import (
    ReadFragment,
    table_fragment,
    table_read_hint,
    verifier_card_limit,
    visible_script_sources,
)

__all__ = [
    "ChatTextPort",
    "supports_chat",
    "text_protocol_chat",
    "tool_protocol_note",
]


@runtime_checkable
class ChatTextPort(Protocol):
    """LlmPort 的会话扩展（鸭子契约；core 协议保持只有 complete）。"""

    def chat_text(self, messages: list[dict[str, str]], *, label: str) -> str: ...


def supports_chat(llm: Any) -> TypeGuard[ChatTextPort]:
    return callable(getattr(llm, "chat_text", None))


#: 工具目录的协议说明（与 omm_agent_tools 的注册名对齐，装配期契约）：沙盒
#: 五件套 + 卡片知识库两个只读工具（方案阶段提议人自主检索，§10.3 切片二）。
#: code_run 是多语言统一入口（§7.4，H7）：language 由任务卡固定，执行体会退回换语言的调用。
#: 每项 = (用途说明, arguments 写法)；协议说明与缺参提示的信封示例都从这里取。
_TOOL_USAGE: dict[str, tuple[str, str]] = {
    "python_run": ("执行完整 Python 脚本。", '{"code": "<脚本源码>"}'),
    "code_run": (
        "按任务卡实现语言执行完整脚本。",
        '{"code": "<脚本源码>", "language": "<任务卡给定的语言，如 python / r>"}',
    ),
    "ws_write": (
        "写工作区 UTF-8 文本文件（整文件覆盖写入，不是追加）。",
        '{"path": "相对路径", "text": "内容"}',
    ),
    # 段长由装配决定（缺省一段约 3000 字符；观察不限长的部署一次读到文件末尾），说明只讲续读规则
    "ws_read": (
        "读工作区文本。表格首段用于核对表头，计算整表时请在脚本中读取该路径。"
        "truncated 表示还有正文，只有需要查看下一段时才用 next_offset 续读。",
        '{"path": "相对路径", "offset": 可选起始字符, "limit": 可选字符数}',
    ),
    "ws_list": ("列出工作区文件。", '{"prefix": "可选路径前缀"}'),
    "env_probe": ("探测运行环境（可用包清单）。", "{}"),
    "knowledge_search": (
        "检索赛题、论文、方法与陷阱卡，返回带出处的命中列表。",
        '{"query": "关键词", "kind": "可选 problem / paper / method / pitfall", '
        '"task_type": "可选题型或建模方向子串", "limit": 可选整数}',
    ),
    "knowledge_read": (
        "按卡片 id 读取。论文卡仅提供目录或摘要，不能据此声称已阅读全文。"
        "方法可选 selection、procedure、validation 或 recipe 等章节，"
        "陷阱可选 avoid、corrections 或 checks。external 返回已核对的外部来源、适用条件和分歧。",
        '{"card_id": "如 method:linear-programming", "section": "可选章节"}',
    ),
}

#: 沙盒任务卡的终答落点（模板里的章节名）；其它消费者按各自模板传 final_hint。
_DEFAULT_FINAL_HINT = "按「工作方式与终答要求」输出终答 JSON（终答不含 tool 键）"


def tool_protocol_note(tools: Sequence[str], final_hint: str | None = None) -> str:
    """给模型看的工具调用协议说明；tools 是本任务允许的工具名清单。

    ``final_hint`` 指向终答要求所在的章节（缺省是沙盒任务卡的「工作方式与终答
    要求」），让协议说明与调用方模板的章节名对得上。
    """
    lines = [
        f"- {name}：{_TOOL_USAGE[name][0]}arguments = {_TOOL_USAGE[name][1]}"
        for name in tools
        if name in _TOOL_USAGE
    ]
    return (
        "工具调用协议：需要执行动作时，先用一句简短的中文说明这一步要做什么、为什么"
        "（这句话会原样展示给用户，不要使用花括号），紧接着输出一个 JSON 对象，除此之外不要其它文字："
        '{"tool": "<工具名>", "arguments": {...}}。可用工具：\n'
        + "\n".join(lines)
        + "\n提交调用后结束本回合，等待执行器在下一条消息中提供结果。全部动作完成并自查达标后，"
        + (final_hint or _DEFAULT_FINAL_HINT)
        + "。"
    )


_FENCE_CHARS = "`"
#: 整段解析失败后逐个 ``{`` 试解时最多试几处（说明文字里误写的花括号、坏信封里代码的花括号）。
_MAX_SCAN_STARTS = 8
#: omm_agent_tools 注册表缺参报错的原文（``ToolRegistry.validate_args``）。
_MISSING_ARGUMENTS_MARK = "missing required arguments"

#: DeepSeek 原生工具调用标记（真库所见：``<`` + 两个全角竖线 + ``DSML`` + 两个全角竖线 + 空格 +
#: 标签名）；竖线个数与空白放宽。``parameter`` 的 ``string="false"`` 表示取值是 JSON。
_DSML_BAR = "[\uff5c|]+"
_DSML_OPEN = rf"<\s*{_DSML_BAR}\s*DSML\s*{_DSML_BAR}\s*"
_DSML_CLOSE = rf"<\s*/\s*{_DSML_BAR}\s*DSML\s*{_DSML_BAR}\s*"
_DSML_INVOKE = re.compile(
    rf'{_DSML_OPEN}invoke\s+name\s*=\s*"([^"]*)"\s*>(.*?){_DSML_CLOSE}invoke\s*>', re.DOTALL
)
_DSML_PARAMETER = re.compile(
    rf'{_DSML_OPEN}parameter\s+name\s*=\s*"([^"]*)"(?:\s+string\s*=\s*"(true|false)")?\s*>'
    rf"(.*?){_DSML_CLOSE}parameter\s*>",
    re.DOTALL,
)


def _is_envelope(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("tool"), str)
        and bool(value["tool"].strip())
    )


def _parse_envelope(raw: str) -> tuple[dict[str, Any], bool] | None:
    """尽力解析工具信封，返回 (信封, 其后是否还有信封)；不是信封（或根本不是 JSON）返回 None。"""
    candidate = raw.strip()
    if not candidate:
        return None
    parsed: Any = None
    if _FENCE_CHARS in candidate or not candidate.startswith("{"):
        # 复用技能层的宽容解析（围栏/前后杂文）
        from .nodes import extract_json

        try:
            parsed = extract_json(candidate)
        except (json.JSONDecodeError, ValueError):
            parsed = None
    else:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            parsed = None
    if parsed is None:
        # 整段不是一个 JSON：一条回复写了几个信封（首 { 到末 } 会 Extra data），或说明文字里
        # 误写了花括号——取第一个能解出来的对象，它是信封才算
        return _first_envelope(candidate)
    return (parsed, False) if _is_envelope(parsed) else None


def _first_envelope(text: str) -> tuple[dict[str, Any], bool] | None:
    decoder = json.JSONDecoder()
    start = text.find("{")
    for _ in range(_MAX_SCAN_STARTS):
        if start == -1:
            return None
        try:
            value, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            start = text.find("{", start + 1)
            continue
        if not _is_envelope(value):
            return None
        return value, '"tool"' in text[end:]
    return None


def _envelope_arguments(envelope: Mapping[str, Any]) -> dict[str, Any]:
    """信封 → 工具参数：``arguments`` 对象原样；是 JSON 字符串就解开；没有可用的
    ``arguments``（扁平信封）就把 ``tool`` 以外的顶层键当参数。"""
    arguments = envelope.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            arguments = None
    if isinstance(arguments, Mapping):
        return dict(arguments)
    return {key: value for key, value in envelope.items() if key not in ("tool", "arguments")}


def _dsml_value(raw: str, string_flag: str) -> Any:
    if string_flag != "false":
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _native_envelopes(text: str) -> list[dict[str, Any]]:
    """正文里漏出的原生（DSML）工具调用 → 信封，按出现顺序；没有就是空列表。"""
    envelopes: list[dict[str, Any]] = []
    for name, body in _DSML_INVOKE.findall(text):
        if not name.strip():
            continue
        parameters = {
            key: _dsml_value(value, string_flag)
            for key, string_flag, value in _DSML_PARAMETER.findall(body)
        }
        # 整个参数对象塞进一个名为 arguments 的 parameter（真库沙盒里的常见写法）
        arguments: Any = parameters["arguments"] if set(parameters) == {"arguments"} else parameters
        envelopes.append({"tool": name.strip(), "arguments": arguments})
    return envelopes


def _missing_arguments_hint(tool: str) -> str:
    usage = _TOOL_USAGE.get(tool)
    example = (
        f'{{"tool": "{tool}", "arguments": {usage[1]}}}'
        if usage
        else '{"tool": "<工具名>", "arguments": {...}}'
    )
    return (
        "[协议提示] 参数要放进 arguments 对象、键名照工具说明写，不能与 tool 平级。"
        f"正确写法：{example}"
    )


def _extra_envelopes_hint(tool: str) -> str:
    return (
        f"[协议提示] 上一条回复写了不止一个工具信封，只执行了第一个（{tool}），后面的都没有执行；"
        "每条回复只写一个信封，等这条结果回来再发下一个。"
    )


def _native_markup_hint(tool: str, skipped: Sequence[str]) -> str:
    rest = f"，后面的 {'、'.join(skipped)} 没有执行" if skipped else ""
    return (
        "[协议提示] 上一条回复用的是模型原生的工具调用标记（DSML），"
        f"已当作 JSON 信封执行了第一个（{tool}）{rest}；之后请按工具说明直接写 "
        '{"tool": "<工具名>", "arguments": {...}}，每条回复只写一个。'
    )


def _native_skipped_hint(tools: Sequence[str]) -> str:
    return (
        f"[协议提示] 上一条回复里还有用模型原生标记（DSML）写的工具调用（{'、'.join(tools)}），"
        "没有执行——只认 JSON 信封；每条回复只写一个信封，等这条结果回来再发下一个。"
    )


def to_wire_messages(messages: Sequence[Message]) -> list[dict[str, str]]:
    """harness Message → 端口 dict 消息；tool 观察折叠成 user 文本。

    文本协议下厂商侧没有 tool 角色的合法上下文（没有原生 tool_calls 配对），
    观察必须以 user 消息回传；前缀标注让模型区分「用户话语」与「工具结果」。
    """
    wire: list[dict[str, str]] = []
    for message in messages:
        if message.role == "tool":
            wire.append({
                "role": "user",
                "content": f"[工具执行结果]\n{message.content}",
            })
        else:
            wire.append({"role": message.role, "content": message.content})
    return wire


def _plain_read_request(content: str, page: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        request = json.loads(content)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(request, dict) or set(request) != {"tool", "arguments"}
            or request["tool"] != "ws_read" or not isinstance(request["arguments"], dict)):
        return None
    args = request["arguments"]
    if (
        set(args) <= {"path", "offset", "limit"} and args.get("path") == page.get("path")
        and type(args.get("offset", 0)) is int and args.get("offset", 0) == page.get("offset")
        and ("limit" not in args or (type(args["limit"]) is int and args["limit"] > 0))
    ):
        return args
    return None


class _TableLocator(NamedTuple):
    message_index: int
    path: str
    offset: int
    limit: int | None
    next_offset: int | None


def _fold_table_locators(
    groups: list[list[_TableLocator]],
    wire: list[dict[str, str]], omit: set[int],
) -> None:
    """Condense consecutive historical cursors, retaining order and gaps.

    A locator is not a receipt of visible text and never counts as coverage.
    Keep the first request and attach its subsequent locations to the reply.
    """
    for group in groups:
        if len(group) < 2:
            continue
        summary = {
            "path": group[0].path,
            "reads": [[r.offset, r.limit, r.next_offset] for r in group],
            "note": TABLE_PAGE_NOTE,
        }
        wire[group[0].message_index]["content"] = (
            "[历史工具回执] 从上条请求起，连续的 ws_read 定位按执行顺序列出。"
            "每项为 [offset, limit, next_offset]，空值沿用原回执或默认参数。"
            "这些位置不说明全表已核验。\n" + json.dumps(summary, ensure_ascii=False)
        )
        for item in group[1:]:
            omit.update((item.message_index - 1, item.message_index))


def _reference_visible_text(
    shown: dict[tuple[int, int, str], str], fragment: ReadFragment,
    page: Mapping[str, Any], message: dict[str, str],
) -> None:
    """Reference a verbatim historical excerpt, keeping both paths and page metadata."""
    if len(fragment.text) < 256:
        return
    key = (fragment.start, fragment.size, fragment.text)
    original = shown.setdefault(key, fragment.path)
    if original == fragment.path:
        return
    ref = {k: v for k, v in page.items() if k != "text"}
    ref["text_ref"] = {"path": original, "offset": fragment.start, "length": len(fragment.text)}
    compact = (
        "[历史工具回执] 本次片段与上文 text_ref 所指位置逐字相同。"
        "仅比对展示的文本，不代表两文件的其他内容或版本一致。\n"
        + json.dumps(ref, ensure_ascii=False)
    )
    if len(compact) < len(message["content"]):
        message["content"] = compact


def _visible_review_scripts(
    wire: list[dict[str, str]], scripts: Mapping[str, str] | None,
) -> list[tuple[str, str, int]]:
    """Locate actual rendered source, not a path or text remembered from another call."""
    if not scripts or not wire or wire[0]["role"] != "system":
        return []
    return visible_script_sources(wire[0]["content"], scripts)


def _reference_card_code(
    sources: list[tuple[str, str, int]], fragment: ReadFragment,
    page: Mapping[str, Any], message: dict[str, str], *, current_file: bool = False,
) -> bool:
    """Keep the read metadata and a verifiable coordinate into the present system message."""
    if len(fragment.text) < 256 or not fragment.path.lower().endswith(".py"):
        return False
    locations = [(label, start) for label, code, start in sources
                 if len(code) == fragment.size and code.startswith(fragment.text, fragment.start)]
    if len(locations) != 1:
        return False
    label, start = locations[0]
    ref = {k: v for k, v in page.items() if k != "text"}
    ref["code_ref"] = {"source": label, "system_offset": start + fragment.start,
                       "length": len(fragment.text)}
    description = (
        f"[工具执行结果] 本次读取的文件全文与上方{label}逐字相同，位置见 code_ref。"
        "这只核对了脚本文本，计算方法和执行结果仍须审查。\n"
        if current_file and fragment.start == 0 and fragment.end == fragment.size else
        f"[历史工具回执] 本次片段与上方{label}自 offset={fragment.start} 起的对应文本相同。"
        "仅核对所读区间，其他区间和文件身份仍须另行核实。\n"
    )
    compact = description + json.dumps(ref, ensure_ascii=False)
    if len(compact) >= len(message["content"]):
        return False
    message["content"] = compact
    return True


def _fits_review_page(path: str, source: str, limit: int | float) -> bool:
    # Count the JSON that the inner loop actually observes, including escaped
    # newlines, quotes and the ws_read envelope. Desktop sets a finite budget.
    expected = dict(path=path, offset=0, total_chars=len(source),
                    truncated=False, next_offset=None, text=source)
    return len(json.dumps(expected, ensure_ascii=False)) <= limit


def _reference_full_check(
    wire: list[dict[str, str]], messages: Sequence[Message], page: Any,
    path: str, scripts: Mapping[str, str],
) -> None:
    """Link an implicit whole-file read only while this exact task card is visible."""
    code = scripts.get("checks_code")
    if (not code or len(messages) < 3 or not isinstance(page, dict)
            or set(page) != {"path", "offset", "total_chars", "text", "truncated", "next_offset"}
            or page["path"] != path or type(page["offset"]) is not int or page["offset"] != 0
            or type(page["total_chars"]) is not int or page["total_chars"] != len(code)
            or page["text"] != code or page["truncated"] is not False
            or page["next_offset"] is not None
            or wire[-1]["content"] != "[工具执行结果]\n" + messages[-1].content
            or messages[-2].role != "assistant"
            or _plain_read_request(messages[-2].content, page) != {
                "path": path, "limit": len(code),
            }):
        return
    sources = _visible_review_scripts(wire, scripts)
    if any(label == "复核脚本" for label, _, _ in sources):
        _reference_card_code(
            sources, ReadFragment(path, len(code), 0, code), page, wire[-1], current_file=True,
        )


def _compact_review_reads(
    messages: Sequence[Message], wire: list[dict[str, str]], *, tables: bool = False,
    review_scripts: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """Keep full evidence and the latest targeted read in a read-only review."""
    prefixes: dict[str, str] = {}
    sizes: dict[str, int] = {}
    visible: tuple[ReadFragment, ...] = ()
    # This index never outlives a single prompt. Shortened context cannot
    # leave a reference to a page the reviewer no longer sees.
    original_wire = wire
    locations: dict[tuple[str, int, int], tuple[int, str]] = {}
    if tables:
        wire = [entry.copy() for entry in wire]
    shown: dict[tuple[int, int, str], str] = {}
    scripts: dict[tuple[int, int, str], str] = {}
    card = _visible_review_scripts(wire, review_scripts) if tables else []
    read_notes: set[tuple[str, str]] = set()
    repeated_scripts = False
    locators: list[list[_TableLocator]] = []
    omit: set[int] = set()
    for i, msg in enumerate(messages):
        if not i or msg.role != "tool" or messages[i - 1].role != "assistant":
            continue
        try:
            # The text protocol explicitly allows a lead-in before the JSON.
            # Use the same decoder as dispatch, otherwise narrated reads never
            # become part of the known prefix.
            parsed = _parse_envelope(messages[i - 1].content)
            page = json.loads(msg.content)
        except (ValueError, RecursionError):
            continue
        if not parsed or parsed[0].get("tool") != "ws_read" or not isinstance(page, dict):
            continue
        path, text = page.get("path"), page.get("text")
        offset, size = page.get("offset"), page.get("total_chars")
        if (tables and isinstance(path, str) and isinstance(text, str)
                and type(offset) is int and type(size) is int):
            # A text_ref only names the path, offset and excerpt length.
            # If that address has more than one version in this prompt, keep
            # all originals, including aliases formed before the conflict.
            address = (path, offset, len(text))
            if locations.setdefault(address, (size, text)) != (size, text):
                return original_wire
        if (tables and i < len(messages) - 1
                and page.keys() == {"path", "offset", "next_offset", "note"}
                and page["note"] == TABLE_PAGE_NOTE
                and wire[i]["content"] == "[工具执行结果]\n" + msg.content
                and wire[i - 1]["content"] == messages[i - 1].content):
            path, offset, end = page["path"], page["offset"], page["next_offset"]
            args = _plain_read_request(messages[i - 1].content, page)
            if (args and isinstance(path, str) and path and type(offset) is int and offset > 0
                    and (end is None or (type(end) is int and end > offset))):
                if not locators or locators[-1][-1][:2] != (i - 2, path):
                    locators.append([])
                locators[-1].append(_TableLocator(i, path, offset, args.get("limit"), end))
            continue
        if tables and page.get("table_preview") is True:
            # Only fold an older, bare read if its complete slice remains in
            # the current prompt. Memory of an earlier call is insufficient
            # after the harness has shortened or folded the history.
            visible, repeat = table_read_hint(visible, page)
            if (i == len(messages) - 1 or wire[i]["content"] != "[工具执行结果]\n" + msg.content
                    or wire[i - 1]["content"] != messages[i - 1].content
                    or page.keys() - {"path", "text", "table_preview", "offset", "total_chars",
                                      "next_offset", "usage", "truncated"}
                    or not _plain_read_request(messages[i - 1].content, page)):
                continue
            if repeat:
                omit.update((i - 1, i))
                continue
            fragment = table_fragment(page)
            if fragment:
                _reference_visible_text(shown, fragment, page, wire[i])
            continue
        if (not isinstance(path, str) or not path.lower().endswith((".py", ".r", ".m"))
                or not isinstance(text, str) or not text or type(offset) is not int or type(size) is not int
                or offset < 0 or offset + len(text) > size):
            continue
        if sizes.get(path) != size:
            prefixes.pop(path, None)
            sizes[path] = size
        if page.get("truncated") is not (offset + len(text) < size) or (
            page.get("next_offset") != offset + len(text)
            and (page.get("truncated") or page.get("next_offset") is not None)
        ):
            prefixes.pop(path, None)
            continue
        original_request = messages[i - 1].content
        lead, _, body = original_request.partition("{")
        note = (path, lead.strip())
        repeated_note = not note[1] or note in read_notes
        plain = (
            wire[i]["content"] == "[工具执行结果]\n" + msg.content
            and wire[i - 1]["content"] == original_request
            and page.keys() <= {
                "path", "offset", "total_chars", "text", "next_offset", "truncated",
            }
            and _plain_read_request("{" + body, page) is not None
        )
        if plain and note[1]:
            read_notes.add(note)
        prefix = prefixes.get(path, "")
        if offset == len(prefix):
            prefixes[path] = prefix + text
            # A step script and its published copy can have different paths.
            # Reference identical visible pages only. Never infer that either
            # path has been fully read just from its counterpart.
            if tables and plain and not note[1] and i < len(messages) - 1:
                script = ReadFragment(path, size, offset, text)
                # Never point a path alias at a receipt that is itself a reference.
                if not _reference_card_code(card, script, page, wire[i]):
                    _reference_visible_text(scripts, script, page, wire[i])
        elif len(prefix) == size and prefix.startswith(text, offset):
            if not plain or not repeated_note:
                continue  # Preserve a new reviewer question or a tool/protocol warning.
            if i == len(messages) - 1:
                # next_offset describes this fragment, not a gap in the evidence.
                # Repeating that cursor can trigger another full scan in tiny pages.
                snippet = {k: v for k, v in page.items() if k not in ("truncated", "next_offset")}
                wire[i]["content"] = (
                    "[工具执行结果]\n" + json.dumps(snippet, ensure_ascii=False)
                    + "\n[审稿提示] 上文已完整读取该脚本，本次定位的片段也完全一致，没有未读部分。"
                    "请停止翻阅此脚本。若无其他待核实文件，直接按原格式提交审稿结论。"
                )
                if repeated_scripts:
                    wire.append({"role": "user", "content": (
                        "你已经多次复读已完整提供的脚本。请依据实际证据给出包含 verdict、findings、summary 的审稿 JSON。"
                        "核对发现矛盾时明确指出。若仍缺关键证据，只查尚未展示的内容。"
                    )})
            else:
                omit.update((i - 1, i))
                repeated_scripts = True
        elif offset < len(prefix) and not prefix.startswith(text, offset):
            prefixes.pop(path, None)
    _fold_table_locators(locators, wire, omit)
    return [entry for i, entry in enumerate(wire) if i not in omit]


def _review_sample(content: str, original: str, page: dict[str, Any]) -> str:
    """Show all requested text and its position, without suggesting a full table scan."""
    if (page.get("truncated") is True and type(page.get("total_chars")) is int
            and page["total_chars"] > 8000 and page.get("text")
            and type(page.get("offset")) is int):
        sample = {k: v for k, v in page.items() if k not in ("next_offset", "usage")}
        # Only the model-facing presentation changes. The cursor and full
        # tool receipt stay available to the executor and audit trail.
        content = content.replace(original, json.dumps(sample, ensure_ascii=False), 1)
    return content + (
        "\n[审稿提示] 这是抽查片段，未显示整表。"
        "审阅全表计算请核对脚本、执行回执和上文的实测范围。"
        "若有特定疑点，可指定 offset 和 limit 定位原始记录。"
        "逐页抄读不能代替复算。证据不足时指出缺口，否则提交审稿结论。"
    )


def text_protocol_chat(
    llm: ChatTextPort, *, label: str, on_call: Callable[[], None] | None = None,
    python_script_turns: bool = False,
    review_scripts: Mapping[str, str] | None = None,
    checks_path: str = "",
    observation_limit: int | float = math.inf,
) -> Callable[[Sequence[Message]], Reply]:
    """把 ``chat_text`` 端口包成内环 ChatFn。

    ``on_call`` 是每次模型调用的计数回调（节点统计 llm_attempts 用）；
    回复的 usage 恒为零——用量记账在端口内部完成（与 ``_port_chat`` 同一
    纪律，内环的 tally 不是计费出处）。
    """
    counter = itertools.count(1)
    # Calls in fresh waves may have identical canonical JSON and observations.
    # Attach the hint to this pair of messages, not to matching text.
    hints: dict[int, tuple[Message, Message, str]] = {}
    state: dict[str, Any] = {"tool": "", "pending": []}
    last_call_id = None
    last_source_turn: Message | None = None
    consecutive_reads = 0
    repairing_python = False
    reviewer = label.endswith(("_review.default", "_review.calculation"))
    table_cursors: dict[str, int] = {}
    table_history: tuple[ReadFragment, ...] = ()
    script_cursor: tuple[str, int] | None = None

    def chat(messages: Sequence[Message]) -> Reply:
        nonlocal consecutive_reads, last_call_id, last_source_turn, repairing_python
        nonlocal script_cursor, table_history
        if on_call is not None:
            on_call()
        same_wave = bool(
            messages and messages[-1].role == "tool" and messages[-1].tool_call_id == last_call_id
        )
        if not same_wave:
            consecutive_reads = 0
        if len(messages) > 1 and messages[-1].role == "tool":
            notes = list(state["pending"])
            if _MISSING_ARGUMENTS_MARK in messages[-1].content:
                notes.append(_missing_arguments_hint(state["tool"]))
            if notes:
                hints[len(messages) - 1] = (
                    messages[-2], messages[-1], "\n".join(notes)
                )
        state["pending"] = []
        wire = to_wire_messages(messages)
        for index, (reply_message, result_message, note) in hints.items():
            if (
                0 < index < len(messages)
                and messages[index].role == "tool"
                and (messages[index] is result_message or (
                    result_message.tool_call_id is not None
                    and messages[index].tool_call_id == result_message.tool_call_id
                ))
                and messages[index - 1] is reply_message
            ):
                wire[index]["content"] += "\n\n" + note
        next_history = table_history if same_wave else ()
        if reviewer:
            wire = _compact_review_reads(
                messages, wire, tables=label.endswith("_review.calculation"),
                review_scripts=review_scripts,
            )
            script_cursor = None
            if same_wave and state["tool"] == "ws_read":
                try:
                    page = json.loads(messages[-1].content)
                except (ValueError, RecursionError):
                    page = None
                if state.pop("full_check", False) and review_scripts:
                    _reference_full_check(wire, messages, page, checks_path, review_scripts)
                if isinstance(page, dict) and page.get("table_preview") and isinstance(page.get("path"), str):
                    cursor = page.get("next_offset")
                    note = ""
                    if label.endswith("_review.calculation"):
                        next_history, note = table_read_hint(
                            next_history, page, include_overlap=True,
                        )
                    if type(cursor) is int and cursor > 0:
                        table_cursors[page["path"]] = cursor
                        if label.endswith("_review.calculation") and not note:
                            wire[-1]["content"] = _review_sample(
                                wire[-1]["content"], messages[-1].content, page,
                            )
                    else:
                        table_cursors.pop(page["path"], None)
                    if note:
                        # next_offset follows this fragment, not necessarily
                        # the first unread position. Keep the requested data
                        # and any protocol warnings. The original receipt
                        # and subsequent calls still use the actual cursor.
                        fragment = {k: v for k, v in page.items() if k not in (
                            "next_offset", "usage",
                        )}
                        wire[-1]["content"] = wire[-1]["content"].replace(
                            messages[-1].content, json.dumps(fragment, ensure_ascii=False), 1,
                        )
                        wire[-1]["content"] += note
                elif (isinstance(page, dict) and consecutive_reads >= 2
                      and isinstance(page.get("path"), str)
                      and page["path"].lower().endswith((".py", ".m", ".r"))
                      and page.get("truncated") is True
                      and type(page.get("next_offset")) is int
                      and type(page.get("offset")) is int
                      and page["next_offset"] > page["offset"] >= 0
                      and isinstance(page.get("text"), str)
                      and page["next_offset"] == page["offset"] + len(page["text"])):
                    script_cursor = page["path"], page["next_offset"]
            elif not same_wave:
                table_cursors.clear()
        missing_run = bool(messages and messages[-1].role == "user"
                           and messages[-1].content == PYTHON_SOURCE_REQUEST)
        # The tracker puts its turn reminder first, even if the file listing is truncated.
        budget_requests_source = same_wave and messages[-1].content.startswith(
            '{"turn_budget": "[回合提醒]'
        )
        # A format retry appends an assistant reply and user feedback to the same conversation.
        # Keep the requested source format for that retry. A new wave has fresh messages.
        retrying_source = (
            last_source_turn is not None and len(messages) >= 3
            and messages[-3] is last_source_turn
            and messages[-2].role == "assistant" and messages[-1].role == "user"
        )
        if not retrying_source:
            # Keep both repair formats available during read-only diagnostics.
            repairing_python = same_wave and (
                (state["tool"] == "python_run" and messages[-1].content.startswith("工具执行失败"))
                or (repairing_python and state["tool"] in {"ws_list", "ws_read"})
            )
        request_script = python_script_turns and (
            missing_run or retrying_source or budget_requests_source
            or consecutive_reads >= 2 or repairing_python
            or (same_wave and state.get("wrote_python"))
        )
        last_source_turn = messages[-1] if request_script else None
        if request_script and repairing_python:
            instruction = (
                "根据执行器诊断修复失败的源码。"
                "拿到回执中的 base_sha256 后可用 python_run 的 replace 信封。"
                "old 只需能唯一定位错误的最短原文。"
                "也可以将修正后的完整脚本放在一个 ```python 代码块中返回。"
            )
            if retrying_source:
                wire[-1]["content"] = instruction
            else:
                wire.append({"role": "user", "content": instruction})
        elif request_script and (missing_run or retrying_source):
            instruction = (
                "本回合只需编写源文件。用最终答复返回一个完整的 ```python 代码块，"
                "交给执行器运行。输入路径、字段、阶段要求和验收条件见上文的任务卡。"
                "等执行器返回结果后，再根据实测数据撰写总结。"
            )
            if retrying_source:
                wire[-1]["content"] = "上轮未收到可执行的完整源码。" + instruction
            else:
                wire[-1]["content"] += "\n" + instruction
        elif request_script:
            wire[-1]["content"] += "\n\n[执行提示]\n" + (
                "请按本阶段任务卡编写完整 Python 脚本。"
                "按工作区的真实相对路径读取完整数据，保存任务要求的文件，"
                "用 OMM_METRICS_JSON 报告实测结果。"
                "本回合可直接回复一个完整的 ```python 代码块，系统会将源码交给 python_run；"
                "下一回合会收到真实执行结果。"
            )
        raw = llm.chat_text(wire, label=label)
        table_history = next_history
        parsed: tuple[dict[str, Any], bool] | None = None
        if raw.lstrip().startswith("```python"):
            fenced = re.fullmatch(r"```python[^\S\r\n]*\r?\n(.+?)\r?\n```", raw.strip(), re.DOTALL)
            if (request_script and fenced and fenced[1].strip()
                    and not re.search(r"(?m)^\s*```", fenced[1])):
                parsed = ({"tool": "python_run", "arguments": {"code": fenced[1]}}, False)
            native = []
        else:
            # Only the executor can supply an observation. A model may echo the
            # role marker and continue with invented rows or further tool calls.
            if "[工具执行结果]" in raw:
                native_spans = [match.span() for match in _DSML_INVOKE.finditer(raw)]
                for marker in re.finditer(r"(?m)^[ \t]*\[工具执行结果\][ \t]*\r?$", raw):
                    if not any(start <= marker.start() < end for start, end in native_spans):
                        raw = raw[:marker.start()].rstrip()
                        break
            parsed = _parse_envelope(raw)
            native = _native_envelopes(raw)
        follow_ups: list[str] = []
        alongside: list[dict[str, Any]] = []
        if parsed is None and native:
            parsed = (native[0], False)
            follow_ups.append(
                _native_markup_hint(native[0]["tool"], [item["tool"] for item in native[1:]])
            )
        else:
            alongside = native
        if parsed is None:
            return Reply(content=raw, tool_calls=(), usage=Usage(0, 0, 0), model="llm-port")
        envelope, more = parsed
        name = envelope["tool"].strip()
        arguments = _envelope_arguments(envelope)
        # 原生标记只是把同一个调用又写了一遍的不算「没执行」
        missed = [
            item["tool"]
            for item in alongside
            if (item["tool"], _envelope_arguments(item)) != (name, arguments)
        ]
        if missed:
            follow_ups.append(_native_skipped_hint(missed))
        if more:
            follow_ups.append(_extra_envelopes_hint(name))
        # A targeted initial sample is useful. For sequential review scans,
        # resume at the exact receipt cursor using the tool's normal page size
        # instead of carrying a tiny sample size through the whole table.
        normal_page = False
        state["full_check"] = False
        if reviewer and name == "ws_read":
            path, offset, limit = arguments.get("path"), arguments.get("offset"), arguments.get("limit")
            if (label == "validating_review.calculation" and checks_path and path == checks_path
                    and set(arguments) == {"path"} and review_scripts
                    and _plain_read_request(raw, {"path": path, "offset": 0}) == arguments):
                # Do not page through a complete registered verifier already
                # displayed to this reviewer. The actual file is still read
                # through ws_read. Explicit ranges always keep their meaning.
                source = review_scripts.get("checks_code", "")
                visible = _visible_review_scripts(wire, review_scripts)
                experiment = next((s for k, s, _ in visible if k == "实验脚本"), "")
                if (3_000 < len(source) <= verifier_card_limit(experiment)
                        and any(k == "复核脚本" for k, _, _ in visible)
                        and _fits_review_page(path, source, observation_limit)):
                    arguments = {**arguments, "limit": len(source)}
                    normal_page = state["full_check"] = True
            elif (isinstance(path, str) and type(offset) is int
                    and table_cursors.get(path) == offset
                    and type(limit) is int and 0 < limit < 1000):
                arguments = {k: v for k, v in arguments.items() if k != "limit"}
                normal_page = True
            elif (script_cursor == (path, offset) and type(offset) is int
                  and type(limit) is int and 0 < limit < 1000):
                # Reviewers sometimes carry a 100-character header probe
                # through an entire source file. Keep the requested location,
                # use a normal-size fragment and record the actual arguments.
                arguments = {**arguments, "limit": 3000}
                normal_page = True
        state["tool"] = name
        state["wrote_python"] = (
            name == "ws_write" and str(arguments.get("path", "")).lower().endswith(".py")
        )
        state["pending"] = follow_ups
        call = ToolCall(id=f"tp_{next(counter)}", name=name, arguments=arguments)
        last_call_id = call.id
        if name in ("ws_read", "ws_list"):
            location = (name, arguments.get("path" if name == "ws_read" else "prefix"))
            consecutive_reads = consecutive_reads + 1 if location == state.get("location") else 1
            state["location"] = location
        else:
            consecutive_reads = 0
        # A model may append a full script after a read request. Only the first
        # call went to the executor. Keep the skipped source out of future turns.
        history = raw
        if normal_page or more or alongside or raw.lstrip().startswith("[本轮实际提交的调用]"):
            history = json.dumps({"tool": name, "arguments": arguments}, ensure_ascii=False)
        return Reply(content=history, tool_calls=(call,), usage=Usage(0, 0, 0), model="llm-port")

    return chat
