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
from .frozen_numbers import AUDIT_SAMPLE_LIMIT, audit_document, is_data_cell, table_label_text
from .paper_assumptions import AssumptionEvidence, review_assumptions
from .paper_results import ResultEvidence, review_results

FINDING_PHANTOM_FIGURE = "phantom_figure"
FINDING_PHANTOM_TABLE = "phantom_table"
FINDING_UNVERIFIED_CITATION = "unverified_citation"

#: 图 / 表编号：「图 1」「图1」「图 3-2」「图 2.1」「Figure 1」「Fig. 1」「Table 2」。
_LABEL_NUMBER = r"(\d{1,2}(?:[-–.]\d{1,2})?)"
_FIGURE_REF = re.compile(
    rf"(?<![地附插图])(?:图|Figure|Fig\.)\s*{_LABEL_NUMBER}(?![\d.])"
)
_TABLE_REF = re.compile(rf"(?<![附图])(?:表|Table)\s*{_LABEL_NUMBER}(?![\d.])")
#: 表题 / 图题所在行：行首可带加粗、标题井号、HTML 标签等标记。
_CAPTION_PREFIX = r"^\s*(?:[*_#>\-]+\s*|<[^>]+>\s*)*"
# A sentence starting with “表 1 展示了…” is still a reference. It must
# neither name a neighbouring table nor hide later citations on the line.
_CAPTION_END = (
    r"(?![\d.]|[-–]\d|[ \t]*(?:(?:展示|列出|显示|给出|表明|可见|中(?:的|可见|列出|给出|显示))"
    r"(?=[^。\n]*[。；])|展示了|列出了|显示了|给出了|说明了|汇总了|(?:shows?|lists?|presents?|summarizes?)\b))"
)
_TABLE_CAPTION = re.compile(rf"{_CAPTION_PREFIX}(?:表|Table)\s*{_LABEL_NUMBER}{_CAPTION_END}")
_FIGURE_CAPTION = re.compile(
    rf"{_CAPTION_PREFIX}(?:图|Figure|Fig\.)\s*{_LABEL_NUMBER}{_CAPTION_END}"
)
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


def _cleaning_total(groups: Mapping[str, tuple[int, int]]) -> tuple[str, str]:
    # Each label can also have a label（code） alias. Count each group once.
    counts = [v for key, v in groups.items() if "（" not in key]
    return str(sum(raw for raw, _ in counts)), str(sum(kept for _, kept in counts))


def cleaning_table_headers(lines: Sequence[str]) -> dict[int, str]:
    """Index neutral captions by the actual three-column Markdown header."""
    headers = {}
    fence = ""
    for i, line in enumerate(lines):
        if fence:
            if re.fullmatch(rf" {{0,3}}{fence}{fence[0]}*\s*", line):
                fence = ""
            continue
        if marker := re.match(r" {0,3}(\x60{3,}|~{3,})", line):
            fence = marker[1]
            continue
        # Do not infer table type from the generated title. Exclude examples,
        # forecasts, claims and references to a different population.
        title = re.fullmatch(r"表[ \t]*\d{1,3}[ \t]+(\S.{0,63})", line.rstrip())
        if not title or not re.fullmatch(
            r"(?:分组|各组|字段|清洗|前后|去重|样本|数量|记录|条数|数据|行数|数|"
            r"分布|统计|对照|对比|变化|情况|汇总|表)+", "".join(title[1].split()),
        ):
            continue
        start = i + 1
        if start < len(lines) and not lines[start].strip():
            start += 1
        if start + 2 >= len(lines) or not _TABLE_ROW.match(lines[start + 2]):
            continue
        header = r"\|\s*组别\s*\|\s*清洗前样本数\s*\|\s*清洗后样本数\s*\|\s*"
        if not re.fullmatch(header, lines[start]):
            continue
        if not re.fullmatch(r"\|(?:\s*:?-{3,}:?\s*\|){3}\s*", lines[start + 1]):
            continue
        headers[start] = line.strip()
    return headers


def repair_copied_counts(body: str, groups: Mapping[str, tuple[int, int]]) -> tuple[str, int]:
    """Fix a copied retained column only in a complete generated first-record table."""
    if not groups or "清洗前样本数" not in body:
        return body, 0
    labels = {key for key in groups if "（" not in key}
    if not labels or "总体" in labels:
        return body, 0
    total = _cleaning_total(groups)
    lines = body.splitlines(keepends=True)
    changes = 0
    for start in cleaning_table_headers(lines):
        end = start + 2 + len(labels)
        if end > len(lines):
            continue
        if end < len(lines) and _is_table_line(lines[end]):
            footer = rf"\|\s*总体\s*\|\s*{total[0]}\s*\|\s*{total[1]}\s*\|\s*"
            if not re.fullmatch(footer, lines[end]) or (
                end + 1 < len(lines) and _is_table_line(lines[end + 1])
            ):
                continue
        seen: set[str] = set()
        edits = {}
        for j in range(start + 2, end):
            row = re.fullmatch(r"\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|\s*(\d+)\s*\|\s*", lines[j])
            if not row:
                break
            key = row[1].replace("(", "（").replace(")", "）")
            name = key.partition("（")[0]
            if key not in groups or name in seen or name not in labels:
                break
            raw, kept = groups[key]
            if row[3] != str(kept) or row[2] != row[3] or raw < kept:
                break
            seen.add(name)
            if raw != kept:
                edits[j] = lines[j][:row.start(2)] + str(raw) + lines[j][row.end(2):]
        if seen == labels:
            for j, updated in edits.items():
                lines[j] = updated
            changes += len(edits)
    return "".join(lines), changes


_CLEANING_PAIR = re.compile(
    r"(?P<group>\w{1,24})清洗前\s*(?P<raw>[0-9]{1,15})\s*个样本，"
    r"清洗后保留\s*(?P<kept>[0-9]{1,15})\s*个(?:样本)?"
)
_CLEANING_POINTER = re.compile(r"清洗前后样本分布如表[ \t]*[0-9]{1,3}[ \t]*所示，其中")


def cleaning_sentences(
    text: str, groups: Mapping[str, tuple[int, int]] | None,
) -> tuple[dict[str, str], list[str]]:
    """Only complete, unambiguous before/after statements may use the cleaning receipt."""
    if not groups or "清洗后保留" not in text or "清洗前" not in text:
        return {}, []
    expected = {k: v for k, v in groups.items() if "（" not in k}
    if len(expected) < 2:
        return {}, []
    matched: dict[str, str] = {}
    issues = []
    fence = ""
    for line in text.splitlines():
        if line.lstrip().startswith(("~~~", "\x60\x60\x60")):
            marker = line.lstrip()[:3]
            fence = "" if marker == fence else fence or marker
            continue
        if fence or line.startswith(("    ", "\t")) or line.lstrip().startswith((">", "|", "#")):
            continue
        for part in re.split(r"(?<=[。！？])", line):
            sentence = part.strip()
            if not sentence.endswith("。") or "清洗后保留" not in sentence:
                continue
            pointer = _CLEANING_POINTER.match(sentence)
            claim = sentence[pointer.end():] if pointer else sentence
            pairs = [_CLEANING_PAIR.fullmatch(s.strip()) for s in claim[:-1].split("；")]
            if len(pairs) != len(expected) or any(m is None for m in pairs):
                continue
            actual = {m["group"]: (m["raw"], m["kept"]) for m in pairs if m}
            if actual.keys() != expected.keys() or text.count(sentence) != 1:
                continue
            wrong = [k for k, (a, b) in expected.items() if actual[k] != (str(a), str(b))]
            if wrong:
                issues.append("、".join(wrong) + "清洗前后样本数与逐行核对的记录不符。")
            else:
                matched[sentence] = claim
    return matched, issues


def check_cleaning_tables(
    body: str, groups: Mapping[str, tuple[int, int]] | None,
) -> tuple[str, list[str]]:
    """Exclude only matched measurement cells from the generic number scan.

    The manuscript itself stays intact. An unrelated occurrence of a count must
    still have its own source, even in the same paragraph or a second table.
    """
    matched, issues = cleaning_sentences(body, groups)
    for sentence, claim in matched.items():
        # An unresolved table pointer needs its own check. Only exclude the
        # confirmed standalone text, never the same numbers elsewhere.
        if sentence == claim:
            body = body.replace(sentence, "。", 1)
    if not groups or "清洗前样本数" not in body:
        return body, issues
    total = _cleaning_total(groups)
    lines = body.splitlines()

    def cells(line: str) -> list[str]:
        inner = line.strip().removeprefix("|").removesuffix("|")
        return [cell.strip() for cell in inner.split("|")]

    for start, end in _table_blocks(lines):
        if (end < start + 2 or cells(lines[start]) != ["组别", "清洗前样本数", "清洗后样本数"]
                or not _TABLE_SEPARATOR.match(lines[start + 1])
                or len(cells(lines[start + 1])) != 3):
            continue
        seen: set[str] = set()
        for index in range(start + 2, end + 1):
            row = cells(lines[index])
            if len(row) != 3:
                continue
            label, raw, kept = row
            lookup = label.replace("(", "（").replace(")", "）")
            label = lookup.partition("（")[0]
            if lookup == "总体" and lookup not in groups:
                if lookup in seen:
                    issues.append("清洗前后样本数表重复列出了总体。")
                seen.add(lookup)
                if (raw, kept) == total:
                    lines[index] = "| 总体 | | |"
                else:
                    issues.append(
                        f"清洗前后总体样本数与分组记录不符，应为 {total[0]} 和 {total[1]}。"
                    )
                continue
            if lookup not in groups:
                if label in groups:
                    issues.append(f"清洗前后样本数表中{label}的分组标注与题面未能对应。")
                continue
            expected = groups[lookup]
            if label in seen:
                issues.append(f"清洗前后样本数表重复列出了{label}。")
            seen.add(label)
            if (raw, kept) == (str(expected[0]), str(expected[1])):
                lines[index] = f"| {label} | | |"
            elif raw.isdecimal() and kept.isdecimal():
                issues.append(
                    f"{label}清洗前后样本数与已采用的清洗记录不符，"
                    f"原表为 {expected[0]} 条，保留首条后为 {expected[1]} 条。"
                )
    return "\n".join(lines), issues


def _single_table(body: str) -> tuple[str, str] | None:
    if re.search(r"(?m)^\s*(?:\x60{3,}|~{3,})", body):
        return None
    lines = body.splitlines(keepends=True)
    blocks = _table_blocks(lines)
    if len(blocks) != 1:
        return None
    first, last = blocks[0]
    if last - first < 2 or not _TABLE_SEPARATOR.match(lines[first + 1]):
        return None
    caption = first - 1
    if caption > 0 and not lines[caption].strip():
        caption -= 1
    if caption < 0:
        return None
    title = lines[caption].strip()
    if not re.fullmatch(r"表[ \t]*\d{1,2}[ \t]+[^|。！？\n]{1,64}", title):
        return None
    following = next((line.strip() for line in lines[last + 1:] if line.strip()), "")
    notes = r"(?:注|来源|说明|数据源|数据来源|[*†‡]|\[\^|Note\b|Source\b)"
    if re.match(notes, following, re.I):
        return None
    return "".join(lines[caption:last + 1]).rstrip("\r\n"), title


def refer_to_repeated_table(text: str, previous: Sequence[str]) -> str:
    """Replace one verbatim, captioned Markdown repeat in a new short draft."""
    if not previous or "|" not in text:
        return text

    current = _single_table(text)
    if not current or not any(_single_table(body) == current for body in previous):
        return text
    block, title = current
    if text.count(block) != 1:
        return text
    return text.replace(block, f"详见前文的{title}。", 1)


def table_numbers_in_use(text: str) -> set[str]:
    """Reserve references too, so renumbering cannot silently resolve a missing table."""
    return set(_TABLE_REF.findall(table_label_text(text)))


def verified_table_renumber(
    original: str, candidate: str, duplicates: set[str], reserved: set[str],
) -> bool:
    """Allow a duplicate label to change only on an otherwise identical table."""
    before, after = _single_table(original), _single_table(candidate)
    if not before or not after:
        return False
    old = _TABLE_CAPTION.match(before[1])
    new = _TABLE_CAPTION.match(after[1])
    if not old or not new:
        return False
    source, target = old.group(1), new.group(1)
    return (
        source in duplicates
        and target not in reserved | table_numbers_in_use(original)
        and source not in table_numbers_in_use(candidate)
        and defined_table_numbers(original) == {source}
        and defined_table_numbers(candidate) == {target}
        and _TABLE_CAPTION.sub("表", before[0]) == _TABLE_CAPTION.sub("表", after[0])
    )


def table_placement_problem(text: str, *, results: bool, number: int = 1) -> str:
    blocks = _table_blocks(text.splitlines())
    if results:
        # In a single-table paper, a second caption next to a formula or an
        # orphan reference must be repaired before the final manuscript audit.
        # A later chapter numbered > 1 can legitimately cite earlier tables.
        if number == 1 and table_numbers_in_use(text) - {"1"}:
            return (
                "本章只保留表 1 的表题和引用。若混淆矩阵用公式展示，"
                "请直接说明行列含义并保留各项频数，不另编表号。"
            )
        if (len(blocks) != 1 or defined_table_numbers(text) != {str(number)}
                or re.search(r"表\s*T\d+", text)):
            return (
                f"本章应只列一张统计结果表。表题单独成行，以「表 {number} 」开头，"
                f"正文也用「表 {number}」引用。"
            )
    elif blocks or re.search(r"表\s*T?\d+", table_label_text(text)):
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


def length_edit_table(body: str) -> tuple[str, str] | None:
    """Identify one captioned, entirely quantitative table during prose compression."""
    if "|" not in body or not (table := _single_table(body)):
        return None
    block, title = table
    if (body.count(title) != 1 or body.count(block) != 1
            or re.search(r"<table\b|\\begin\{(?:table|tabular|longtable)", body, re.I)):
        return None
    lines = block.splitlines()
    first, last = _table_blocks(lines)[0]
    if len(table_data_rows(block)) != last - first - 1:
        return None
    return table


def restore_length_table(body: str, table: tuple[str, str]) -> str:
    """Use the unchanged caption as an anchor. Never overwrite a competing table."""
    block, title = table
    prose = _strip_math(body)
    if (body.count(title) != 1 or title not in prose or "|" in prose
            or any("|" in line and _is_table_line(line) for line in body.splitlines())
            or re.search(
                r"\x60{3}|~{3}|<table\b|\\begin\{(?:table|tabular|longtable)", body, re.I,
            )):
        return body
    lines = body.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.rstrip("\r\n") == title:
            lines[index] = block + line[len(title):]
            return "".join(lines)
    return body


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
    """正文里的图 / 表引用编号（排除题注本身的编号），去重保序。"""
    labels: list[str] = []
    for line in text.splitlines():
        if title := caption.match(line):
            line = line[title.end():]
        if pattern is _TABLE_REF:
            line = table_label_text(line)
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
    # The abstract is a plain-text field. Captions and figures must occur in
    # the same rendered section, even when another chapter cites their number.
    section_tables = [defined_table_numbers(text) for _, text in scopes[:-1]]
    tables = set().union(*section_tables)
    figures = set().union(*(_real_figure_labels(text, available)[0] for _, text in scopes[:-1]))

    findings: list[dict[str, Any]] = []
    seen_tables = set()
    for (scope, text), labels in zip(scopes, [*section_tables, set()], strict=True):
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


def restore_math_commands(text: str) -> str:
    r"""Recover JSON-decoded \text{} and \frac{}{} only inside delimited TeX."""
    if "\x09ext{" not in text and "\x0crac{" not in text:
        return text

    def restore(match: re.Match[str]) -> str:
        if match.start() and match.string[match.start() - 1] == "\\":
            return match[0]
        return re.sub(
            r"(?<!\\)(?:\x09ext(?=\{[^{}\n]+\})|\x0crac(?=\{[^{}\n]+\}\{[^{}\n]+\}))",
            lambda token: r"\text" if token[0].startswith("\t") else r"\frac",
            match[0],
        )

    # Preserve real tabs in prose, code, indented blocks and incomplete math.
    fence = ""
    lines = []
    for line in text.split("\n"):
        marker = re.match(r"\s*(`{3,}|~{3,})", line)
        if marker:
            if not fence:
                fence = marker[1]
            elif line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif not fence and not line.startswith(("    ", "\t")) and "`" not in line:
            line = _MATH_SEGMENT.sub(restore, line)
        lines.append(line)
    return "\n".join(lines)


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
    r"(?<=率)(?:具有|有)显著影响(?=[，,。；;]|$)|显著(?:高于|低于|优于|劣于)|(?:具有|存在|达到)(?:统计学?|统计上的?)(?:显著性|意义|显著差异)"
)


_ATTRIBUTION = re.compile(
    r"(?:差异|差距|差别|变化)(?:主要|完全|直接|显然)?"
    r"(?:源于|归因于|由[^。；，]{1,36}(?:引起|导致|造成))"
    r"(?!(?:四舍五入|舍入|取整|浮点|精度|统计口径))"
)


def _affirmative(match: re.Match[str]) -> bool:
    sentence = match.string
    if match[0].endswith("显著影响") and (
        not re.search(r"对[^。；，,]{1,18}率$", sentence[:match.start()])
        or re.search(r"[`‘’“”「」]|文献|引述|据称|能否|尚待", sentence)
    ):
        return False
    if re.search(r"不$|未$|无$|不能|不宜|不得|不代表|不意味着|不足以|未能|未发现|没有|难以|无法|"
                 r"尚待|是否|假设|若|并非|否定|避免|并未|未必|不应|不排除|可能|尚无|未证明", sentence[:match.start()]):
        return False
    tail = sentence[match.end():]
    # A separate qualification about sample quality does not negate a claimed
    # significant difference. Keep explicit retractions and questions intact.
    if match[0].startswith("显著") and not re.search(r"[？?]|并不|不代表|不意味着", tail):
        tail = re.sub(
            r"([，,]但(?:由于)?样本量(?:较小|有限|不足)[，,])(?:无法|不能)"
            r"(?=(?:进一步)?(?:验证|确认|判断)(?:样本独立性|字段格式|数据质量))",
            r"\1", tail,
        )
    return not re.search(r"并不|不能|未检验|尚未|无依据|无法|不代表|不意味着|[？?]", tail)


_RATE_DIFFERENCE = re.compile(
    r"存在显著(?P<metric>通过率|合格率|胜率)?差异(?=[，,。；]|$)"
    r"|(?P<rate>通过率|合格率|胜率)差异显著(?=[，,。；]|$)"
)


_UNTESTED_DIFFERENCE = re.compile(
    r"(?P<claim>\s*由表\s*[0-9]{1,3}\s*可见，\w{1,10}(?:通过率|合格率|胜率)"
    r"(?:高于|低于)\w{1,10})，但差异未超出统计显著性范围(?P<end>。\s*)"
)


def _sample_difference(sentence: str) -> str:
    """Keep a descriptive rate contrast local to the observed sample."""
    if untested := _UNTESTED_DIFFERENCE.fullmatch(sentence):
        return untested["claim"] + "，仅凭该比较无法判断统计显著性" + untested["end"]
    if ("显著" not in sentence or not re.search(r"通过率|合格率|胜率", sentence)
            or re.search(
                r"[?？‘’“”「」'\"$|\x60]|检验|置信|显著性|统计学?|文献|引述|研究|假设|可能|未|否|"
                r"不|并非|没有|难以|不能|无|尚|若|如|据称|声称|能否|证明|例如|假定|"
                r"(?:p|P)\s*(?:值|[<=>≤≥])|χ|卡方|Fisher", sentence,
            )):
        return sentence

    def local(match: re.Match[str]) -> str:
        if not _affirmative(match):
            return match[0]
        if match["rate"]:
            return match["rate"] + "在本样本中存在差异"
        return "在本样本中存在" + (match["metric"] or "") + "差异"

    return _RATE_DIFFERENCE.sub(local, sentence)


def descriptive_summary(text: str) -> str:
    """Narrow affirmative inference in the provisional narrative, keeping values and caveats."""
    def narrow(match):
        if not _affirmative(match):
            return match[0]
        if match[0].endswith("显著影响"):
            return "的影响仍需进一步检验"
        if match[0].startswith("显著"):
            return match[0][2:]
        return "仅限于本样本，不能据此判断统计显著性"

    return "".join(
        _INFERENCE.sub(narrow, _sample_difference(s)) for s in re.split(r"(?<=[。！？；\n])", text)
    )


def align_column_spelling(text: str, header: str) -> str:
    """Match unambiguous inline column references to the adopted CSV header."""
    fields = header.split(",")
    if not 1 < len(fields) <= 80 or not all(
        re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,79}", name) for name in fields
    ):
        return text
    names = {name.lower(): name for name in fields}
    if len(names) != len(fields) or "```" in text or "~~~" in text:
        return text

    def correct(match: re.Match[str]) -> str:
        token = match[1]
        name = names.get(token.lower())
        if not name or name == token:
            return match[0]
        before = match.string[max(0, match.start() - 24):match.start()].rstrip()
        after = match.string[match.end():match.end() + 24].lstrip()
        if (before.endswith(("字段", "列名", "编号", "标识"))
                or (before.endswith("按") and after.startswith(("分类", "分组", "去重")))
                or (before.endswith("由") and re.match(r"为\s*`[^`]+`\s*的记录", after))
                or (before.endswith(("依赖", "、")) and re.match(
                    r"(?:、\s*`\w+`\s*)*[一二三四五六七八九十\d]+列", after
                ))):
            return f"`{name}`"
        return match[0]

    return re.sub(r"(?<!`)`([A-Za-z_]\w{0,79})`(?!`)", correct, text)


def contest_year_hint(requirements: str, header: str = "") -> str:
    """A year attached only to a contest name does not date the sample."""
    if re.search(r"年份?|日期|时间|赛季|(?:year|season|date|timestamp)(?![a-z])", header, re.I):
        return ""
    contest = re.compile(
        r"(?<!\d)((?:19|20)\d{2})\s*年?\s*(?:(?:ICM|MCM)(?![a-z])|美赛|国赛|数学建模竞赛)",
        re.I,
    )
    years = set(contest.findall(requirements))
    if len(years) != 1:
        return ""
    year = years.pop()
    return "" if year in contest.sub("", requirements) or year in header else year


_DEDUP_INFERENCE = re.compile(
    r"(?P<basis>(?:去重|每[^\n，。；]{1,12}仅保留一条记录|去除重复记录|删除重复记录)"
    r"(?:处理|完成后|后(?:保留\s*\d{1,16}\s*条(?:有效)?记录)?)?[，,]|"
    r"去重(?:处理|后)?[，,]保留(?:首次|首条|第一条)(?:出现)?(?:的)?记录[，,]|"
    r"后续(?:相同(?:编号|键)|重复(?:编号|键)?)记录(?:均|予以)?忽略[，,])"
    r"(?:从而|进而|因此|即可|以)?"
    r"(?:确保|保证|证明)了?(?:各个|各组|每组|各)?样本(?:间|之间|的)?(?:相互|彼此)?独立性?(?:假设成立)?"
    r"(?=[。，,；！\n]|$)"
)

_ROW_COUNT_INFERENCE = re.compile(
    r"(?P<fact>(?:^|[，,])清洗前后(?:数据)?行数(?:均为\s*\d+|一致|"
    r"分别为\s*(?P<count>\d+)\s*(?:与|和|、)\s*(?P=count))"
    r"(?:[，,](?:未发现删除记录|(?:删减|删行)比例为\s*0(?:\.0+)?%?))?)"
    r"[，,](?:说明|表明|证明)数据完整性良好(?:[，,]未引入缺失或异常值)?(?=。|；|$)"
)


# Neither significance nor its absence follows from a range. Keep both
# endpoints unchanged for table verification, including inline math delimiters.
_INTERVAL = re.compile(
    r"(^|[。；])(?P<metric>\s*各(?:组|区域|地区|班次|队列)(?:合格率|通过率|胜率|准确率))"
    r"(?:之间)?无(?:统计学)?显著差异[，,]"
    r"(?P<range>均在\s*(\$?)0?\.\d+\4\s*至\s*(\$?)[01]\.\d+\5\s*之间)(?=[。；]|$)"
)


# A contrast between two observed rates restates the difference. It gives no
# explanation. Require both group labels and both extremes, with no other cause.
_GROUP_LABEL = r"(?:[A-Za-z]|[甲乙丙丁快慢一二三四五六七八九十])组(?:任务|样本)?"
_EXTREME_RESTATEMENT = re.compile(
    r"(?P<space>\s*)(?:该|这一|此)差异(?:主要)?(?:源于|归因于)"
    rf"(?P<zero>{_GROUP_LABEL})的零(?P<rate>通过率|合格率)"
    rf"[，,]而(?P<all>{_GROUP_LABEL})的全(?P=rate)(?P<end>[。；]?\s*)"
)


def row_reduction(sentence: str) -> re.Match[str] | None:
    """Parse an isolated statement, without deciding whether its values hold."""
    return re.fullmatch(
        r"清洗(?:过程)?(?:删减|删除|移除)了?([0-9]{1,16})行，保留([0-9]{1,16})行(?:有效)?(?:记录|数据)?"
        r"(，(?:删减|删行)比例为[0-9]{1,3}(?:\.[0-9]{1,10})?[%％]?)?[。；]?",
        "".join(sentence.split()),
    )


def review_sampling_scope(
    text: str, year: str, precision: tuple[str, str] | None = None, *,
    validation_script: str = "",
) -> tuple[str, list[str]]:
    """Narrow unsupported inferences in prose only. Review-only callers use the notes."""
    notes = []

    label = r"\$[A-Za-z](?:_[A-Za-z0-9])?\$"

    def narrow(match: re.Match[str]) -> str:
        if not _affirmative(match):
            return match[0]
        notes.append("按键去重不能证明样本相互独立。")
        return match["basis"] + "仅凭去重不能判断样本是否相互独立"

    def prose(line: str, following: str) -> str:
        if contrast := _EXTREME_RESTATEMENT.fullmatch(line):
            labels = (contrast["zero"], contrast["all"])
            if labels[0] != labels[1]:
                notes.append("两组的比率只能描述观察到的差异，不能解释成因。")
                return (
                    f"{contrast['space']}本样本中，{labels[0]}的{contrast['rate']}为零，"
                    f"{labels[1]}全部{contrast['rate'][:-1]}{contrast['end']}"
                )
        # Separate the choice of input from its measured row counts. The
        # former still requires full review against the actual scripts.
        split = re.fullmatch(r"(\s*(?:所有)?统计口径均以清洗后数据为准)[，,](.{1,120})", line)
        if split and row_reduction(split[2]):
            notes.append("统计口径与清洗行数应分别核对实验脚本和清洗记录。")
            return split[1] + "。" + split[2]
        observed = _sample_difference(line)
        if observed != line:
            notes.append("描述统计仅支持样本内比较，比例差异不能单独证明统计显著性。")
            line = observed
        # A matching recomputation cannot establish that the underlying data
        # or method are free of bias. Preserve the claim for full-text review.
        replay = re.fullmatch(
            r"(?P<claim>\s*(?:经独立复核，)?(?:所有指标均通过一致性检验|"
            r"共\s*\d+\s*项一致性检查全部通过))，"
            r"(?:验证了统计过程的准确性|表明统计过程可靠(?:，未发现数据处理偏差)?)。(?P<end>\s*)",
            line,
        )
        if replay:
            notes.append("一致性检验不能证明统计过程准确或排除数据处理偏差。")
            return replay["claim"] + "。复算一致不能排除数据处理偏差。" + replay["end"]
        # Keep the observed check (including subsequent failures or caveats).
        # A successful comparison is not a proof of a correct implementation.
        agreement = re.search(
            r"(?:一致性(?:检验|检查)(?:全部|均)通过|(?:指标|结果)均?与交付(?:文件|结果)(?:完全)?一致|"
            r"均?与(?:复算结果|实验指标)(?:完全)?一致|"
            r"(?:指标|通过率|合格率|准确率)均通过一致性(?:检验|检查)|分别执行并通过验证|"
            r"一致性检查项（共\s*\d+\s*项）均通过，表明统计流程可复现)"
            r"(?P<extra>，(?:(?:表明|证明|确认)(?:(?:计算|统计)(?:逻辑|过程)?(?:准确)?无误|统计过程可靠)"
            r"|清洗逻辑正确))"
            r"(?=[，。；]|$)",
            line,
        )
        if (agreement and _affirmative(agreement)
                and not re.search(r"如|引述|[‘’']", line)):
            notes.append("实测结果相符不能证明计算逻辑无误。")
            line = line[:agreement.start("extra")] + line[agreement.end("extra"):]
        # An explicit pending test contradicts an affirmative significance
        # modifier. Keep both the observed direction and the pending caveat.
        pending = re.search(
            r"[，,]但(?:该|此)?差异是否具有统计学?显著性(?:仍|尚)?需(?:要)?(?:进一步)?检验[。；]?$",
            line,
        )
        # Across a sentence boundary require an explicit reference to the
        # preceding difference and a single unambiguous comparison.
        adjacent = re.fullmatch(
            r"\s*(?:然而[，,]|但)?(?:由于样本量有限[，,])?[该此]差异是否具有统计学?显著性"
            r"(?:仍|尚)?(?:无法判断|不能确定|需进一步检验)[。；]?\s*",
            following,
        )
        if pending or (adjacent and len(re.findall(r"高于|低于|优于|劣于", line)) == 1):
            comparison = re.search(r"显著(?:高于|低于)", line)
            if (comparison and _affirmative(comparison) and not _ATTRIBUTION.search(line)
                    and not re.search(r"如|引述|[‘’']", line)):
                notes.append("显著性仍待检验，仅保留样本内比较方向。")
                line = line[:comparison.start()] + line[comparison.start() + 2:]
        if precision:
            metric, places = precision
            # Preserve the separate modelling assertion for whole-paper review.
            qualified = re.fullmatch(
                rf"(\s*)(?:所有|全部|各项)指标均按指定精度保留\s*{re.escape(places)}\s*位小数"
                r"，且(未引入额外模型或假设[。；])", line,
            )
            if qualified:
                notes.append(f"按题面限定{metric}的小数位，模型与假设另行核对。")
                line = f"{qualified[1]}{metric}按题面保留{places}位小数。{qualified[2]}"
            # The requested decimal scale is specific to the named rate. It
            # does not specify significant figures or apply to sample sizes.
            unit = (
                r"(^|[，,])(?:所有|全部|各项)指标均以\s*0\s*(?:到|至|~)\s*1\s*的小数(?:形式)?"
                rf"保留\s*{re.escape(places)}\s*位(?:有效数字|小数)"
                r"(?=。|；|，不进行因果推断。|$)"
            )
            if re.search(unit, line) and not re.search(r"假设|例如|如果|是否|并非|[？?]", line):
                notes.append(f"题面仅要求{metric}保留{places}位小数。")
                line = re.sub(unit, lambda m: f"{m[1]}{metric}按题面保留{places}位小数", line)
            blanket = (
                r"(^|[，,])(?:所有|全部|各项)指标均(?:按题面(?:精度)?要求)?保留"
                rf"\s*{re.escape(places)}\s*位小数"
                r"(?:以确保精度|，未进行单位换算或数值修约|，符合题面精度要求)?"
                r"(?=[。；]|$|[，,](?:仅(?:做|作|进行)描述(?:性)?统计|"
                r"未(?:进行|引入|使用|开展)(?:任何)?(?:推断(?:性)?(?:分析|模型|统计)|因果推断)|"
                r"未(?:作|进行)(?:进一步|额外)(?:修约|舍入)))"
            )
            if re.search(blanket, line) and not re.search(r"假设|例如|如果|是否|并非|[？?]", line):
                notes.append(f"题面仅指定{metric}的小数位，不能扩展到全部指标。")
                line = re.sub(blanket, lambda m: f"{m[1]}{metric}按题面保留{places}位小数", line)
        distribution = re.fullmatch(
            r"(\s*(?:分组)?清洗前后样本分布如表\s*\d+\s*所示)，"
            r"(?:显示|表明|说明|证明)清洗过程未引入(?:新的?)?偏差([。；]\s*)", line,
        )
        if distribution:
            notes.append("清洗前后的样本分布不能排除选择偏差。")
            line = distribution[1] + "，仅凭样本数不能排除选择偏差" + distribution[2]
        if _ROW_COUNT_INFERENCE.search(line):
            notes.append("清洗前后行数一致不能单独证明数据完整。")
            line = _ROW_COUNT_INFERENCE.sub(r"\g<fact>，仅凭行数无法判断数据完整性", line)
        if year and re.fullmatch(r"(?:19|20)\d{2}", year):
            pattern = rf"(?<![\d/—-]){year}\s*年?\s*((?:足球|篮球|排球)?赛季)(全赛季)?"
            qualified = re.search(
                r"并非|不是|不能|无法|未必|是否|假设|例如|可能|未证实|不确定|[？?]", line
            )
            if not qualified and re.search(pattern, line):
                notes.append(f"题面中的 {year} 年标识赛题，不能据此推定赛季年份。")
                line = re.sub(pattern, lambda m: m[2] or m[1], line)
        return _DEDUP_INFERENCE.sub(narrow, line)

    if (not precision and not validation_script and not (year and year in text)
            and not any(word in text for word in (
                "独立", "行数", "显著", "一致", "通过验证", "偏差", "差异", "统计口径",
            ))):
        return text, []
    lines = []
    fence = ""
    for line in text.splitlines(keepends=True):
        if fence:
            if line.strip().startswith(fence) and not line.strip().strip(fence[0]):
                fence = ""
        elif marker := re.match(r"\s*(\x60{3,}|~{3,})", line):
            fence = marker[1]
        elif (not line.startswith(("    ", "\t")) and not line.lstrip().startswith(("|", ">"))
              and not any(mark in line for mark in ("「", "“", "”", "」", '"', "://", "|", "$$"))):
            # Keep code and math opaque. A statement in the following sentence
            # is still prose even if this paragraph also names source columns.
            if validation_script and "清洗脚本" in line:
                pair = (
                    r"(?P<experiment>(?:^|[。；])\s*实验脚本\s*\x60experiment\.(?:py|R|m)\x60"
                    r"\s*(?:与|及|和))清洗脚本"
                    rf"(?=\s*\x60{re.escape(validation_script)}\x60\s*分别执行"
                    r"(?:并通过验证)?(?=[，。；]|$))"
                )
                if re.search(pair, line) and "$" not in line and line.count(chr(96)) == 4:
                    line = re.sub(pair, r"\g<experiment>复核脚本", line)
                    notes.append("交付的独立复核脚本不能标注为清洗脚本。")
            # Only traverse simple inline labels (P, P_e, etc.) between a metric
            # and its precision. Do not rewrite math, quotes or code fragments.
            if "无" in line and "显著差异" in line and "`" not in line and _INTERVAL.search(line):
                notes.append("样本比例范围不能证明组间无显著差异。")
                line = _INTERVAL.sub(r"\1\g<metric>\g<range>", line)
            if precision and "有效数字" in line:
                metric, places = precision
                digits = (
                    rf"(?P<prefix>(?:^|[，,。；])\s*{re.escape(metric)}\s*"
                    rf"(?:{label}(?:、{label}){{0,8}}\s*)?均?(?:以小数形式)?保留\s*"
                    rf"{re.escape(places)}\s*位)有效数字(?=[。，,；]|$)"
                )
                # Mask spans without shifting offsets. Ignore ambiguous delimiters,
                # and check qualifications in the sentence containing the claim.
                masked = re.sub(
                    r"\x60[^\x60\n]+\x60|\$[^$\n]+\$",
                    lambda m: m[0] if re.fullmatch(label, m[0]) else "#" * len(m[0]),
                    line,
                )
                corrected = line
                if "$" not in re.sub(label, "", masked) and "\x60" not in masked:
                    for match in reversed(list(re.finditer(digits, masked))):
                        start = masked.rfind("。", 0, match.start() + 1) + 1
                        end = masked.find("。", match.end())
                        sentence = masked[start:end if end >= 0 else len(masked)]
                        if re.search(r"假设|如|是否|并非|[？?‘’']", sentence):
                            continue
                        corrected = (
                            corrected[:match.end("prefix")] + "小数" + corrected[match.end():]
                        )
                if corrected != line:
                    notes.append(f"题面要求{metric}保留{places}位小数，不能写成有效数字。")
                    line = corrected
            # An inline column name before a claim is common in generated prose.
            parts = re.split(r"(\x60+[^\x60\n]*\x60+|\$[^$\n]+\$)", line)
            for index in range(0, len(parts), 2):
                sentences = re.split(r"(?<=[。！？；])", parts[index])
                parts[index] = "".join(
                    prose(sentence, sentences[i + 1] if i + 1 < len(sentences) else "")
                    for i, sentence in enumerate(sentences)
                )
            line = "".join(parts)
        lines.append(line)
    return "".join(lines), list(dict.fromkeys(notes))


def audit_descriptive_claims(
    sections: Sequence[Mapping[str, Any]], abstract: str
) -> list[dict[str, Any]]:
    """Flag affirmative inference in a report explicitly limited to descriptive statistics."""
    findings = []
    for scope, body in _scopes(sections, abstract):
        for sentence in re.split(r"(?<=[。！？；\n])", body):
            if _UNTESTED_DIFFERENCE.fullmatch(sentence):
                findings.append(_finding(
                    scope, "semantic_inconsistency", [],
                    "描述统计不能据此判断差异未达到统计显著性，请仅报告样本内比较。",
                ))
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
    result_checks: ResultEvidence | None = None,
    cleaning_groups: Mapping[str, tuple[int, int]] | None = None,
) -> list[dict[str, Any]]:
    """按顺序核对数值、图表、引用以及题面限定的统计口径。"""
    result_findings = []
    if result_checks:
        for index, (scope, body) in enumerate(_scopes(sections, abstract)):
            heading = sections[index].get("heading") if index < len(sections) else ""
            if is_reference_heading(str(heading or "")):
                continue
            for detail in _unique(review_results(body, result_checks, audit_gaps=True)[1]):
                result_findings.append(_finding(scope, "semantic_inconsistency", [], detail))
    number_sections = list(sections)
    if cleaning_groups:
        for index, (scope, body) in enumerate(_scopes(sections, "")[:-1]):
            if is_reference_heading(str(sections[index].get("heading") or "")):
                continue
            scanned, problems = check_cleaning_tables(body, cleaning_groups)
            number_sections[index] = {**sections[index], "content": scanned}
            result_findings.extend(
                _finding(scope, "semantic_inconsistency", [], problem)
                for problem in _unique(problems)
            )
    return [
        *audit_document(number_sections, abstract, allowed, abstract_allowed),
        *audit_figures_and_tables(sections, abstract, available_figures),
        *audit_citations(sections, abstract, verified_refs, reference_titles, reference_count, excerpts),
        *(audit_descriptive_claims(sections, abstract) if descriptive_only else []),
        *(audit_experiment_reference(sections, abstract, experiment_script) if experiment_script else []),
        *result_findings,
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
    "page_review_incomplete": "PDF 篇幅或排版待核对",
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
