"""论文终稿审计链（H5：§8.4「审计者链」的确定性实现）。

三条审计顺序过终稿，全是**代码判定**、不经模型转述，结果统一成 ``audit_finding``
（scope / kind / numbers / detail）进 DocumentDraft 与 G4 卡片；不硬阻断，交人裁：

- **数值审计**（``frozen_numbers.audit_document``）：正文数值 ∈ 冻结清单 ∪ 材料数值；
- **图表审计**：正文引用的「图 N」必须对应**真实图件**（图题编号匹配、插图 url 在本次
  运行产出的图件集合里），「表 N」必须在全文找得到带该编号表题的 Markdown 表格；
- **引用审计**：正文引用标记（``[n]`` / ``\\cite{key}``）与「参考文献」章的条目必须来自
  已验证的引用库（refs/）。

真实图件集合由 ``figures.figure_inventory`` 从实验 / 检验沙盒真正采集到的图件产物生成
（文件名 + 产物 id），调用方按 ``available_figures`` 传入：写手只能插清单里的图，编号在
alt 或图题里写明才算定义。引用库由 ``references.reference_inventory`` 从方案阶段解析到的
知识库卡片（方案引用的先例 + 用户提供的资料，记录级出处 URL）编成，调用方按
``verified_refs``（编号集合）与 ``reference_titles``（编号 → 标题）传入：标记 ``[n]`` 的 n
须在库里，参考文献章的条目须与库条目一致；库为空时写手引用的任何文献都无从核实，如实记为
发现——这正是 §9 硬规则「引用必须带出处 id」「模拟内容必须标明」在论文阶段的兜底。

``numbers`` 字段沿用契约既有名字（删属性 = BREAKING），装的是取样后的违规 token：
数值 / 图表编号 / 引用标记。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from html import unescape
from html.entities import html5
from typing import Any
from urllib.parse import unquote

from .citation_evidence import REASONS, check_claim, sentences
from .frozen_numbers import AUDIT_SAMPLE_LIMIT, audit_document, is_data_cell
from .paper_assumptions import AssumptionEvidence, review_assumptions

FINDING_PHANTOM_FIGURE = "phantom_figure"
FINDING_PHANTOM_TABLE = "phantom_table"
FINDING_UNVERIFIED_CITATION = "unverified_citation"

#: 图 / 表编号：「图 1」「图1」「图 3-2」「图 2.1」「Figure 1」「Fig. 1」「Table 2」。
_LABEL_NUMBER = r"(\d{1,2}(?:[-–.]\d{1,2})?)"
_FIGURE_REF = re.compile(
    rf"(?<![地附插图])(?:图|Figure|Fig\.)\s*{_LABEL_NUMBER}(?![\d.])"
)
_TABLE_REF = re.compile(rf"(?<![附图])(?:表|Table)\s*{_LABEL_NUMBER}(?![\d.])")
# Compact descriptions of workbook sizes are not numbered table references.
_TABLE_ROW_COUNTS = re.compile(r"[二三四五六七八九十两]表\s*\d+(?:\s*[/／、]\s*\d+)+\s*行")
#: 表题 / 图题所在行：行首可带加粗、标题井号、HTML 标签等标记。
_CAPTION_PREFIX = r"^\s*(?:[*_#>\-]+\s*|<[^>]+>\s*)*"
_TABLE_CAPTION = re.compile(rf"{_CAPTION_PREFIX}(?:表|Table)\s*{_LABEL_NUMBER}(?![\d.])")
_FIGURE_CAPTION = re.compile(rf"{_CAPTION_PREFIX}(?:图|Figure|Fig\.)\s*{_LABEL_NUMBER}(?![\d.])")
#: Markdown 表格行 / 分隔行。
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_SEPARATOR = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*$")
# Only standalone figures become blocks in the paper editor and print layout.
_MARKDOWN_IMAGE = re.compile(
    r'''!\[([^\]\n]*)\]\([ \t]*(?:<([^<>\n]+)>|((?:[^\s<>()]|\([^\s<>()]*\))+))'''
    r'''(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'))?[ \t]*\)'''
)
_IMAGE_ATTRIBUTE = r'''([a-zA-Z_:][\w:.-]*)[ \t]*=[ \t]*(?:"([^"\n]*)"|'([^'\n]*)')'''
_HTML_IMAGE = re.compile(rf'''<img((?:[ \t]+{_IMAGE_ATTRIBUTE})+)[ \t]*/?>''', re.I)
_HTML_ENTITY = re.compile(r"&(#(?:[xX][\da-fA-F]+|\d+)|[A-Za-z][A-Za-z\d]*);", re.ASCII)
_FENCED_CODE = re.compile(r"```[\s\S]*?(?:```|\Z)")
_DISPLAY_MATH = re.compile(r"\$\$[\s\S]+?\$\$|\\\[[\s\S]+?\\\]")
_INLINE_CODE = re.compile(r"`[^`\n]+`")
#: 表题与表格之间允许隔的行数（空行、说明一句）。
_CAPTION_WINDOW = 2

#: 引用标记：[3] / [1,4] / [2-5] / ［6］；排除 Markdown 链接 [x](y)、图片 ![x](y)、脚注 [^n]。
_CITATION_MARK = re.compile(
    r"(?<!!)[\[［](\d{1,3}(?:\s*[,，\-–]\s*\d{1,3})*)[\]］](?!\()"
)
_LATEX_CITE = re.compile(r"\\cite[tp]?\*?(?:\[[^\]]*\])?\{([^}]*)\}")
_PROSE_MARK = re.compile(_CITATION_MARK.pattern + "|" + _LATEX_CITE.pattern)
_MATH_SEGMENT = re.compile(
    r"\$\$.*?\$\$|\$[^$\n]*?\$|\\\(.*?\\\)|\\\[.*?\\\]", re.DOTALL
)
_REFERENCE_HEADING = re.compile(r"参考文献|references|bibliography", re.IGNORECASE)
_MARKDOWN_HEADING = re.compile(r"^\s*#{1,6}\s*(.+?)\s*#*\s*$")
#: 参考文献条目：[1] … / 1. … / 1、… / （1）…
_REFERENCE_ENTRY = re.compile(r"^\s*(?:[\[［(（]\s*(\d{1,3})\s*[\]］)）]|(\d{1,3})\s*[.．、)）])\s*\S")


def _scopes(sections: Sequence[Mapping[str, Any]], abstract: str) -> list[tuple[str, str]]:
    """(scope 名, 正文) 序列：各章按序号计、标题原样，最后是摘要。"""
    scopes = [
        (f"第{index}章《{str(section.get('heading') or f'第 {index} 章')}》", str(section.get("content") or ""))
        for index, section in enumerate(sections, start=1)
    ]
    scopes.append(("摘要", abstract or ""))
    return scopes


def _finding(scope: str, kind: str, tokens: Sequence[str], detail: str) -> dict[str, Any]:
    return {
        "scope": scope,
        "kind": kind,
        "numbers": list(tokens[:AUDIT_SAMPLE_LIMIT]),
        "detail": detail,
    }


def _unique(tokens: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for token in tokens:
        if token not in seen:
            seen.add(token)
            out.append(token)
    return out


def _join(tokens: Sequence[str], limit: int = 3) -> str:
    return "、".join(tokens[:limit]) + ("…" if len(tokens) > limit else "")


# ── 图表审计 ──────────────────────────────────────────────────────────────


def _basename(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0]


def figure_link_name(url: str, available: set[str]) -> str | None:
    """文件名和相对路径可以指向同一产物；外部链接不能靠同名文件冒充该产物。"""
    path = url.strip().replace("\\", "/")
    if re.match(r"^(?:[a-z][a-z0-9+.-]*:|//)", path, re.IGNORECASE):
        return None
    if path in available:
        return path
    name = _basename(re.split(r"[?#]", path, maxsplit=1)[0])
    if name in available:
        return name
    if re.search(r"%(?![0-9a-fA-F]{2})", name):
        return None
    try:
        decoded = unquote(name, errors="strict")
    except UnicodeDecodeError:
        return None
    return decoded if "/" not in decoded and "\\" not in decoded and decoded in available else None


def _is_table_line(line: str) -> bool:
    return bool(_TABLE_ROW.match(line) or _TABLE_SEPARATOR.match(line))


def _table_blocks(lines: Sequence[str]) -> list[tuple[int, int]]:
    """Markdown 表格块的 (起, 止) 行号（含分隔行才算表格，单根竖线的句子不算）。"""
    blocks: list[tuple[int, int]] = []
    start: int | None = None
    for index, line in enumerate(lines + [""]):
        if _is_table_line(line):
            if start is None:
                start = index
            continue
        if start is not None:
            if any(_TABLE_SEPARATOR.match(row) for row in lines[start:index]):
                blocks.append((start, index - 1))
            start = None
    return blocks


def table_placement_problem(text: str, *, results: bool) -> str:
    blocks = _table_blocks(text.splitlines())
    if results:
        if len(blocks) != 1 or defined_table_numbers(text) != {"1"} or re.search(r"表\s*T\d+", text):
            return "本章应只列一张统计结果表。表题单独成行，以「表 1 」开头，正文也用「表 1」引用。"
    elif blocks or re.search(r"表\s*T?\d+", text):
        return "本章只写文字和必要公式。请移除表格、表题和表号引用，用文字简述必要定义。统计结果集中留给结果章。"
    return ""


def defined_table_numbers(text: str) -> set[str]:
    """带编号表题、且表题 ±N 行内有 Markdown 表格的「表 N」编号。"""
    lines = text.splitlines()
    blocks = _table_blocks(lines)
    defined: set[str] = set()
    for index, line in enumerate(lines):
        match = _TABLE_CAPTION.match(line)
        if not match or _is_table_line(line):
            continue
        near = any(
            start - _CAPTION_WINDOW <= index <= end + _CAPTION_WINDOW for start, end in blocks
        )
        if near:
            defined.add(match.group(1))
    return defined


def table_data_rows(text: str) -> list[tuple[str, str, str]]:
    """只登记实际数据单元格及其行身份、列口径；定性表的文字允许精简。"""
    lines = text.splitlines()
    captions = [
        (index, m.group(1)) for index, line in enumerate(lines) if (m := _TABLE_CAPTION.match(line))
    ]

    def cells(row: str) -> list[str]:
        return [cell.strip() for cell in re.split(r"(?<!\\)\|", row.strip().strip("|"))]

    rows = []
    for start, end in _table_blocks(lines):
        separator = next(i for i in range(start, end + 1) if _TABLE_SEPARATOR.match(lines[i]))
        if separator <= start:
            continue
        label = next(
            (
                label
                for index, label in captions
                if start - _CAPTION_WINDOW <= index <= end + _CAPTION_WINDOW
            ),
            "",
        )
        header = cells(lines[separator - 1])
        identifiers = {
            index
            for index, name in enumerate(header)
            if re.search(r"编号|序号|标识|(?<!\w)(?:id|no\.?)(?!\w)", name, re.IGNORECASE)
        }
        dimensions = {
            index
            for index, name in enumerate(header)
            if not re.search(
                r"备注|说明|描述|解释|分析|要点|\b(?:note|comment|description)s?\b",
                name,
                re.IGNORECASE,
            )
        }
        for line in lines[separator + 1 : end + 1]:
            row = cells(line)
            if len(row) != len(header):
                continue
            measured = {
                index
                for index, value in enumerate(row)
                if index not in identifiers and is_data_cell(value)
            }
            if measured:
                selected = sorted({0} | dimensions | identifiers | measured)
                rows.append((label, " | ".join(header[i] for i in selected), " | ".join(row[i] for i in selected)))
    return rows


def _without_figure_examples(text: str) -> str:
    """Mask literal blocks without changing the line numbers needed to associate captions."""
    def mask(match: re.Match[str]) -> str:
        return "\ufffc" + "\n" * match[0].count("\n") + "\ufffc"

    text = _FENCED_CODE.sub(mask, text.replace("\r\n", "\n").replace("\r", "\n"))
    return _DISPLAY_MATH.sub(lambda m: mask(m) if "\n" in m[0] else m[0], text)


def _figure_prose(text: str) -> str:
    return _INLINE_CODE.sub("\ufffc", _without_figure_examples(text))


def _image_entity(match: re.Match[str]) -> str:
    entity = match[1]
    if not entity.startswith("#"):
        return html5.get(entity + ";", match[0])
    hexadecimal = entity[1:2].lower() == "x"
    digits = (entity[2:] if hexadecimal else entity[1:]).lstrip("0") or "0"
    # A Unicode scalar has at most seven decimal digits. Model text may contain
    # arbitrarily long references; never pass those directly to int/unescape.
    code = int(digits, 16 if hexadecimal else 10) if len(digits) <= 7 else 0
    if code == 0 or 0xD800 <= code <= 0xDFFF or code > 0x10FFFF:
        return "\ufffd"
    return unescape(f"&#{code};") if 0x80 <= code <= 0x9F else chr(code)


def figure_links(text: str) -> list[tuple[str, str, int]]:
    """插图 (alt, url, 行号)，按正文出现顺序保留每次引用。"""
    found: list[tuple[str, str, int]] = []
    for index, line in enumerate(_without_figure_examples(text).splitlines()):
        line = line.strip()
        if match := _MARKDOWN_IMAGE.fullmatch(line):
            found.append((match[1], match[2] or match[3], index))
        elif match := _HTML_IMAGE.fullmatch(line):
            attrs = {
                key.lower(): _HTML_ENTITY.sub(_image_entity, double or single)
                for key, double, single in re.findall(_IMAGE_ATTRIBUTE, match[1])
                if key.lower() in {"src", "alt"}
            }
            if attrs.get("src"):
                found.append((attrs.get("alt", ""), attrs["src"], index))
    return found


def image_urls(text: str) -> list[str]:
    """正文里插图的 url（Markdown 图片与 ``<img>``），去重保序——图件清单据此标「已插入」。"""
    return _unique(url for _alt, url, _index in figure_links(text))


def _real_figure_labels(
    text: str, available_figures: set[str],
) -> tuple[set[str], dict[tuple[str, str], str]]:
    """图号可取自 alt 或邻近的图题；独立图题另外按文件和图号登记，供改稿核对。"""
    lines = _figure_prose(text).splitlines()
    defined: set[str] = set()
    captions: dict[tuple[str, str], str] = {}
    for alt, url, index in figure_links(text):
        name = figure_link_name(url, available_figures)
        if name is None:
            continue
        labels = [match.group(1) for match in _FIGURE_REF.finditer(alt)]
        lo, hi = max(0, index - _CAPTION_WINDOW), min(len(lines), index + _CAPTION_WINDOW + 1)
        for line in lines[lo:hi]:
            caption = _FIGURE_CAPTION.match(line)
            if caption:
                labels.append(caption.group(1))
                if re.search(r"\w", line[caption.end():]):
                    captions[(name, caption.group(1))] = line.strip()
        defined.update(labels)
    return defined, captions


def _references(text: str, pattern: re.Pattern[str], caption: re.Pattern[str]) -> list[str]:
    """正文里的图 / 表引用编号（图题 / 表题所在行不算引用），去重保序。"""
    labels: list[str] = []
    for line in text.splitlines():
        if caption.match(line):
            continue
        if pattern is _TABLE_REF:
            line = _TABLE_ROW_COUNTS.sub("", line)
        labels.extend(match.group(1) for match in pattern.finditer(line))
    return _unique(labels)


def chapter_figure_evidence(
    text: str, available_figures: set[str],
) -> tuple[set[str], dict[tuple[str, str], str]]:
    """分别返回正文里对真实图件的引用及其独立图题；alt 不能替代两者。"""
    lines = _figure_prose(text).splitlines()
    for _, _, index in figure_links(text):
        lines[index] = ""
    prose = "\n".join(lines)
    labels, captions = _real_figure_labels(text, available_figures)
    return labels & set(_references(prose, _FIGURE_REF, _FIGURE_CAPTION)), captions


def audit_figures_and_tables(
    sections: Sequence[Mapping[str, Any]],
    abstract: str,
    available_figures: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """图表审计：引用的图必须是真实图件，引用的表必须有带编号表题的表格。

    定义在全文范围找（图题 / 表题可能在别的章），发现按章 / 摘要报：
    ``phantom_figure`` = 幽灵图引用 + 不在产出集合里的插图；``phantom_table`` = 幽灵表引用。
    """
    available = {str(item) for item in available_figures if str(item)}
    scopes = _scopes(sections, abstract)
    whole = "\n".join(text for _, text in scopes)
    tables = defined_table_numbers(whole)
    # The abstract is a plain-text field. Captions and figures must occur in
    # the same rendered section, even when another chapter cites their number.
    figures = set().union(*(_real_figure_labels(text, available)[0] for _, text in scopes[:-1]))

    findings: list[dict[str, Any]] = []
    seen_tables = set()
    for scope, text in scopes:
        labels = defined_table_numbers(text)
        duplicates = sorted(labels & seen_tables)
        if duplicates:
            repeated = [f"表 {label}" for label in duplicates]
            findings.append(_finding(scope, FINDING_PHANTOM_TABLE, repeated,
                                     f"{scope}与前文重复使用表号（{_join(repeated)}），请统一表题和正文引用。"))
        seen_tables.update(labels)
        phantom_figures = [f"图 {label}" for label in _references(_figure_prose(text), _FIGURE_REF, _FIGURE_CAPTION) if label not in figures]
        fake_images = _unique(
            _basename(url) or url
            for _alt, url, _index in figure_links(text)
            if scope == "摘要" or figure_link_name(url, available) is None
        )
        if phantom_figures or fake_images:
            parts: list[str] = []
            if phantom_figures:
                parts.append(f"引用了 {len(phantom_figures)} 处不存在的图（{_join(phantom_figures)}）")
            if fake_images:
                if scope == "摘要":
                    parts.append(f"摘要中的插图语法不会排入 PDF，请把图件移到正文章节（{_join(fake_images)}）")
                else:
                    parts.append(f"插入了 {len(fake_images)} 张不是本次运行产出的图件（{_join(fake_images)}）")
            tail = (
                "本次运行没有可引用的真实图件"
                if not available
                else "图件须是本次运行的产出并带编号一致的图题"
            )
            findings.append(
                _finding(
                    scope,
                    FINDING_PHANTOM_FIGURE,
                    phantom_figures + fake_images,
                    f"{scope}{'，'.join(parts)}；{tail}",
                )
            )
        phantom_tables = [f"表 {label}" for label in _references(text, _TABLE_REF, _TABLE_CAPTION) if label not in tables]
        if phantom_tables:
            findings.append(
                _finding(
                    scope,
                    FINDING_PHANTOM_TABLE,
                    phantom_tables,
                    f"{scope}引用了 {len(phantom_tables)} 处没有对应表格的表（{_join(phantom_tables)}）"
                    "：全文找不到带该编号表题的 Markdown 表格",
                )
            )
    return findings


# ── 引用审计 ──────────────────────────────────────────────────────────────


def _expand_citation(mark: str) -> list[str]:
    """``1,3-5`` → ['1', '3', '4', '5']（区间过大按原样保留端点，防误写吞掉整段）。"""
    ids: list[str] = []
    for part in re.split(r"\s*[,，]\s*", mark.strip()):
        bounds = re.split(r"\s*[-–]\s*", part)
        if len(bounds) == 2 and all(b.isdigit() for b in bounds):
            lo, hi = int(bounds[0]), int(bounds[1])
            if lo <= hi <= lo + 20:
                ids.extend(str(n) for n in range(lo, hi + 1))
                continue
        ids.append(part.strip())
    return ids


def is_reference_heading(heading: str) -> bool:
    """章标题是不是「参考文献」章（整章即文献列表）：审计拆块与论文节点按库生成该章同一口径。"""
    return bool(_REFERENCE_HEADING.search(heading or ""))


def _reference_block(heading: str, text: str) -> tuple[str, str]:
    """把一章拆成 (正文, 参考文献列表)：整章是参考文献章，或正文里有「参考文献」标题行。"""
    if is_reference_heading(heading):
        return "", text
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = _MARKDOWN_HEADING.match(line)
        if match and _REFERENCE_HEADING.search(match.group(1)):
            body = "\n".join(lines[:index])
            rest = lines[index + 1:]
            for offset, line in enumerate(rest):
                if _MARKDOWN_HEADING.match(line):
                    body += "\n" + "\n".join(rest[offset:])
                    rest = rest[:offset]
                    break
            return body, "\n".join(rest)
    return text, ""


def _reference_entries(block: str) -> list[str]:
    return [entry for entry, _text in _reference_entry_lines(block)]


def _reference_entry_lines(block: str) -> list[tuple[str, str]]:
    """参考文献块里的 (编号, 条目正文) 序列，同一编号只取第一条。"""
    seen: set[str] = set()
    entries: list[tuple[str, str]] = []
    for line in block.splitlines():
        match = _REFERENCE_ENTRY.match(line)
        if not match:
            continue
        entry = match.group(1) or match.group(2)
        if entry in seen:
            continue
        seen.add(entry)
        entries.append((entry, line[match.end() - 1:].strip()))
    return entries


_TITLE_NOISE = re.compile(r"[\s\W_]+", re.UNICODE)


def _normalize_title(text: str) -> str:
    """条目一致性比对的口径：去空白与标点、casefold——写手换个标点或大小写不算改题。"""
    return _TITLE_NOISE.sub("", str(text or "")).casefold()


def cited_reference_ids(sections: Sequence[Mapping[str, Any]], abstract: str) -> set[str]:
    """正文（各章 + 摘要）里所有引用标记展开后的编号 / key 集合——引用库据此标「已引用」。

    与审计同一套正则：剥数学段、`[0,1]` 区间与 `[x](url)` 链接不算；参考文献块本身不算引用。
    """
    ids: set[str] = set()
    for (_scope, text), section in zip(_scopes(sections, abstract), list(sections) + [{}]):
        body, _block = _reference_block(str(section.get("heading") or ""), text)
        for _mark, mark_ids in _citations(body):
            ids.update(mark_ids)
    return ids


def _strip_math(text: str) -> str:
    """去掉 LaTeX 数学段（``$$…$$`` / ``$…$`` / ``\\(…\\)`` / ``\\[…\\]``）：区间 ``[0,1]``、
    矩阵下标不是引用。"""
    return _MATH_SEGMENT.sub(" ", text)


def _looks_like_interval(ids: Sequence[str]) -> bool:
    """``[0,1]`` / ``[0, 100]``：两个元素且含 0——引用编号从 1 起，这是取值区间不是文献。"""
    return len(ids) == 2 and "0" in ids


def _citations(text: str) -> list[tuple[str, list[str]]]:
    """正文引用标记 (原样, 展开后的 id 列表)，去重保序。"""
    marks: list[tuple[str, list[str]]] = []
    prose = _strip_math(text)
    for match in _CITATION_MARK.finditer(prose):
        ids = _expand_citation(match.group(1))
        if _looks_like_interval(ids):
            continue
        marks.append((match.group(0), ids))
    for match in _LATEX_CITE.finditer(text):
        keys = [key.strip() for key in match.group(1).split(",") if key.strip()]
        marks.append((match.group(0), keys))
    seen: set[str] = set()
    unique: list[tuple[str, list[str]]] = []
    for mark, ids in marks:
        if mark not in seen:
            seen.add(mark)
            unique.append((mark, ids))
    return unique


def audit_citations(
    sections: Sequence[Mapping[str, Any]],
    abstract: str,
    verified_refs: Iterable[str] = (),
    reference_titles: Mapping[str, str] | None = None,
    reference_count: int | None = None,
    excerpts: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """引用审计：引用标记与参考文献条目必须来自已验证的引用库。

    ``verified_refs`` 是本次运行引用库里已验证条目的编号 / key 集合（``references``
    模块按方案引用的知识库卡片 + 用户提供的资料编成）；空集时每一处引用都记「未经验证」，
    参考文献章的条目另记一条（写手编造文献最常见的落点）。引用了列表里没有的编号在 detail
    里点明。``reference_titles``（编号 → 库中标题）在场时再核条目正文：编号对得上、条目
    里却没有那条文献的标题，同样记发现——只核编号，写手在 ``[1]`` 下面编一条假文献照样能过。
    """
    verified = {str(item) for item in verified_refs if str(item)}
    titles = {str(key): str(value) for key, value in (reference_titles or {}).items() if str(value)}
    # 库里的条目数：verified 里既有编号 ``[n]`` 也有每条的 ``\cite{key}`` key，调用方给条目数就用它
    entry_count = reference_count if reference_count is not None else len(verified)
    why_missing = (
        f"不在本次运行的引用库（{entry_count} 条）中" if verified
        else "本次运行没有可核实的引用条目，无法核实"
    )
    scopes = _scopes(sections, abstract)
    split = [
        (scope, *_reference_block(str(section.get("heading") or ""), text))
        for (scope, text), section in zip(scopes, list(sections) + [{}])
    ]
    listed: set[str] = set()
    for _scope, _body, block in split:
        listed.update(_reference_entries(block))

    findings: list[dict[str, Any]] = []
    for scope, body, block in split:
        marks = [(mark, ids) for mark, ids in _citations(body) if not all(i in verified for i in ids)]
        if marks:
            dangling = _unique(
                i for _mark, ids in marks for i in ids if listed and i not in listed and i not in verified
            )
            tail = ""
            if dangling:
                tail = f"；其中 {_join([f'[{i}]' for i in dangling])} 在参考文献列表中没有条目"
            findings.append(
                _finding(
                    scope,
                    FINDING_UNVERIFIED_CITATION,
                    [mark for mark, _ids in marks],
                    f"{scope}有 {len(marks)} 处引用未经验证（{_join([m for m, _ in marks])}）"
                    f"：{why_missing}{tail}",
                )
            )
        if excerpts:
            prose = _INLINE_CODE.sub("", _FENCED_CODE.sub("", body))
            flagged = set()
            for sentence in sentences(prose, _PROSE_MARK):
                local = _citations(sentence)
                ids = list(dict.fromkeys(key for _, keys in local for key in keys))
                if not ids or any(key not in excerpts for key in ids):
                    continue
                claim = _LATEX_CITE.sub("", _CITATION_MARK.sub("", sentence)).strip()
                issue = check_claim(claim, [excerpts[key] for key in ids])
                if not issue or (claim, issue) in flagged:
                    continue
                flagged.add((claim, issue))
                findings.append(_finding(
                    scope, FINDING_UNVERIFIED_CITATION, [mark for mark, _ in local],
                    f"{scope}的引文「{sentence.strip()[:160]}」{REASONS[issue]}。"
                    "请核对来源，保留有依据的表述，不得只删引用标记。",
                ))
                if len(flagged) >= AUDIT_SAMPLE_LIMIT:
                    break
        entry_lines = _reference_entry_lines(block)
        entries = [entry for entry, _text in entry_lines if entry not in verified]
        if entries:
            findings.append(
                _finding(
                    scope,
                    FINDING_UNVERIFIED_CITATION,
                    [f"[{entry}]" for entry in entries],
                    f"{scope}列出的 {len(entries)} 条参考文献未经验证"
                    f"（{_join([f'[{e}]' for e in entries])}）：{why_missing}，条目真实性无法核实",
                )
            )
        # 编号对得上、条目正文却不是库里那条：库条目的标题（归一化后）必须出现在条目行里
        mismatched = [
            (entry, titles[entry])
            for entry, text in entry_lines
            if entry in verified and entry in titles
            and _normalize_title(titles[entry]) not in _normalize_title(text)
        ]
        if mismatched:
            findings.append(
                _finding(
                    scope,
                    FINDING_UNVERIFIED_CITATION,
                    [f"[{entry}]" for entry, _title in mismatched],
                    f"{scope}有 {len(mismatched)} 条参考文献条目与引用库不一致"
                    f"（{'；'.join(f'[{entry}] 库中为《{title}》' for entry, title in mismatched[:3])}"
                    f"{'…' if len(mismatched) > 3 else ''}）：条目须逐字照抄可引用文献表",
                )
            )
    return findings


# ── 审计链 ────────────────────────────────────────────────────────────────


_INFERENCE = re.compile(
    r"显著(?:高于|低于|优于|劣于)|(?:具有|存在|达到)(?:统计学?|统计上的?)(?:显著性|意义|显著差异)"
)


_ATTRIBUTION = re.compile(
    r"(?:差异|差距|差别|变化)(?:主要|完全|直接|显然)?"
    r"(?:源于|归因于|由[^。；，]{1,36}(?:引起|导致|造成))"
    r"(?!(?:四舍五入|舍入|取整|浮点|精度|统计口径))"
)


def _affirmative(match: re.Match[str]) -> bool:
    sentence = match.string
    if re.search(r"不$|未$|无$|不能|不宜|不得|不代表|不意味着|不足以|未能|未发现|没有|难以|无法|"
                 r"尚待|是否|假设|若|并非|否定|避免|并未|未必|不应|不排除|可能|尚无|未证明", sentence[:match.start()]):
        return False
    return not re.search(r"并不|不能|未检验|尚未|无依据|无法|不代表|不意味着|[？?]", sentence[match.end():])


def descriptive_summary(text: str) -> str:
    """Narrow affirmative inference in the provisional narrative, keeping values and caveats."""
    def narrow(match):
        if not _affirmative(match):
            return match[0]
        if match[0].startswith("显著"):
            return match[0][2:]
        return "仅限于本样本，不能据此判断统计显著性"

    return "".join(_INFERENCE.sub(narrow, s) for s in re.split(r"(?<=[。！？；\n])", text))


def audit_descriptive_claims(
    sections: Sequence[Mapping[str, Any]], abstract: str
) -> list[dict[str, Any]]:
    """Flag affirmative inference in a report explicitly limited to descriptive statistics."""
    findings = []
    for scope, body in _scopes(sections, abstract):
        for sentence in re.split(r"(?<=[。！？；\n])", body):
            match = next((m for m in _INFERENCE.finditer(sentence) if _affirmative(m)), None)
            attribution = next((m for m in _ATTRIBUTION.finditer(sentence) if _affirmative(m)), None)
            if attribution:
                findings.append(_finding(
                    scope, "semantic_inconsistency", [],
                    f"题面限定描述统计，请核对“{attribution[0]}”的依据。分组差异不能确定成因，只报告样本内比较。",
                ))
            if not match:
                continue
            findings.append(_finding(
                scope, "semantic_inconsistency", [],
                f"题面限定描述统计，请核对“{match[0]}”的依据。样本差异和数值复算不能证明统计显著性，请仅报告样本内比较。",
            ))
            break
    return findings


_EXPERIMENT_REFERENCE = re.compile(
    r"(?:实验|试验)(?:脚本|程序|代码)\s*[（(]\s*(?:参?见|详见)?\s*[\x60“「]?"
    r"(?P<filename>[\w.-]+\.(?:py|R|m))[\x60”」]?\s*[）)]"
)


def audit_experiment_reference(
    sections: Sequence[Mapping[str, Any]], abstract: str, script: str
) -> list[dict[str, Any]]:
    """Check explicit references to the adopted experiment, leaving other file mentions alone."""
    findings = []
    for scope, body in _scopes(sections, abstract):
        for name in _unique(m["filename"] for m in _EXPERIMENT_REFERENCE.finditer(body)):
            if name != script:
                findings.append(_finding(
                    scope, "semantic_inconsistency", [],
                    f"实验脚本文件名“{name}”与交付文件不符。请逐字引用“{script}”或省略文件名。",
                ))
    return findings


def audit_chain(
    sections: Sequence[Mapping[str, Any]],
    abstract: str,
    *,
    allowed: set[str],
    abstract_allowed: set[str] | None = None,
    available_figures: Iterable[str] = (),
    verified_refs: Iterable[str] = (),
    reference_titles: Mapping[str, str] | None = None,
    reference_count: int | None = None,
    excerpts: Mapping[str, str] | None = None,
    descriptive_only: bool = False,
    experiment_script: str = "",
    assumption_checks: AssumptionEvidence | None = None,
) -> list[dict[str, Any]]:
    """按顺序核对数值、图表、引用以及题面限定的统计口径。"""
    return [
        *audit_document(sections, abstract, allowed, abstract_allowed),
        *audit_figures_and_tables(sections, abstract, available_figures),
        *audit_citations(sections, abstract, verified_refs, reference_titles, reference_count, excerpts),
        *(audit_descriptive_claims(sections, abstract) if descriptive_only else []),
        *(audit_experiment_reference(sections, abstract, experiment_script) if experiment_script else []),
        *(_finding(scope, "semantic_inconsistency", [],
                   f"“{claim}”超出本轮假设检验的覆盖范围。{assumption_checks.summary}。")
          for scope, body in _scopes(sections, abstract) if assumption_checks
          for claim in _unique(review_assumptions(body, assumption_checks)[1])),
    ]


_KIND_LABELS = {
    "unsourced_number": "无出处数值",
    FINDING_PHANTOM_FIGURE: "图表引用不实",
    FINDING_PHANTOM_TABLE: "图表引用不实",
    FINDING_UNVERIFIED_CITATION: "引用未经验证",
    "semantic_inconsistency": "结论与依据不一致",
    "semantic_review_incomplete": "事实核对未完成",
    "evidence_gap": "待补证据",
    "page_length": "PDF 篇幅偏离要求",
    "page_review_incomplete": "PDF 页数核验未完成",
}


def count_by_kind(findings: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for finding in findings:
        kind = str(finding.get("kind") or "")
        counts[kind] = counts.get(kind, 0) + 1
    return counts


def summarize_kinds(findings: Sequence[Mapping[str, Any]]) -> str:
    """「无出处数值 2 处、图表引用不实 1 处」——G4 卡片 title 的分类计数。"""
    grouped: dict[str, int] = {}
    for kind, count in count_by_kind(findings).items():
        label = _KIND_LABELS.get(kind, kind)
        grouped[label] = grouped.get(label, 0) + count
    return "、".join(f"{label} {count} 处" for label, count in grouped.items())
