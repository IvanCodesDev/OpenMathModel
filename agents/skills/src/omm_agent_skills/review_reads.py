"""Local read coverage for a single read-only calculation review.

Table pages can be folded to locators in the model's history. Remember a small
window of the actual excerpts the model received. Never change a tool result
or skip an inspection based on this hint.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# ws_read allows a single 20k character page. Keep the same aggregate budget
# even when the reviewer asks for larger pages than the default.
_PAGE_CHARS = 20_000
_WINDOW_CHARS = 32 * 8192
_WINDOW_PAGES = 32
SCRIPT_CARD_CHARS = 12_000


def compact_check_echo(
    prompt: str, materials: Mapping[str, Any], stdout: str, metrics: Mapping[str, Any],
) -> str:
    """Replace only a duplicate metrics-only stdout excerpt on a rendered review card.

    A clipped JSON suffix is easy to mistake for a second, incomplete check.
    Keep the raw receipt unchanged. A warning, extra key, dropped check, changed
    value or missing section means the excerpt must stay visible as well.
    """
    shown, tail = materials.get("checks"), materials.get("stdout_tail")
    rows = metrics.get("checks")
    if (not isinstance(shown, str) or not isinstance(tail, str) or len(tail) < 512
            or not stdout.endswith(tail) or not isinstance(rows, list) or not rows
            or set(metrics) != {"checks", "unverified_assumptions"}
            or metrics["unverified_assumptions"] != []):
        return prompt
    try:
        echo = "OMM_METRICS_JSON: " + json.dumps(metrics, ensure_ascii=False, allow_nan=False)
        if stdout not in (echo, echo + "\n", echo + "\r\n"):
            return prompt
        # _normalize_checks adds a null link to checks with no assumption.
        # Compare typed JSON, not Python equality (False == 0, 1 == 1.0).
        original = [{"assumption_id": None, **item} for item in rows]
        displayed = json.loads(shown)
        if (json.dumps(displayed, ensure_ascii=False, allow_nan=False) != shown
                or json.dumps(original, sort_keys=True) != json.dumps(displayed, sort_keys=True)):
            return prompt
    except (TypeError, ValueError, RecursionError):
        return prompt
    detail_line, echo_line = "\n" + shown + "\n", "\n" + tail + "\n"
    if (prompt.count(detail_line) != 1 or prompt.count(echo_line) != 1
            or prompt.index(detail_line) >= prompt.index(echo_line)):
        return prompt
    return prompt.replace(
        echo_line,
        "\n标准输出仅含一行 OMM_METRICS_JSON，checks 与上表逐项一致"
        "（无关联假设时标为 null），unverified_assumptions 为空数组。\n",
        1,
    )


def visible_script_sources(
    prompt: str, materials: Mapping[str, Any],
) -> list[tuple[str, str, int]]:
    """Use only unabridged text in one unambiguous, rendered Python fence."""
    found = []
    for key, label in (("experiment_code", "实验脚本"), ("checks_code", "复核脚本"),
                       ("cleaning_code", "清洗脚本")):
        code = materials.get(key)
        if (not isinstance(code, str) or len(code) < 256 or "```" in code
                or "\n# …（脚本" in code or "\n# 已省略框架自带的实验调度函数" in code):
            continue
        fence = "```python\n" + code + "\n```"
        if prompt.count(fence) == 1:
            found.append((label, code, prompt.index(fence) + len("```python\n")))
    return found


def cleaning_review_ready(
    prompt: str, materials: Mapping[str, Any], code: str,
    table: Mapping[str, Any] | None, rerun: Mapping[str, Any],
) -> bool:
    """Only describe a complete review packet, never decide whether to accept it.

    The upload comparison and column counters come from _unchanged_table_evidence,
    not from the script's stdout. Bind them to the adopted and rerun receipts.
    """
    comparison = rerun.get("table_comparison")
    raw = materials.get("impact")
    if (not table or not isinstance(comparison, Mapping) or rerun.get("executed") is not True
            or rerun.get("consistent") is not True or comparison.get("status") != "matched"
            or not table.get("path") or comparison.get("path") != table["path"]
            or not re.fullmatch(r"[0-9a-f]{64}", str(table.get("sha256")))
            or not comparison.get("original") == comparison.get("rerun") == table["sha256"]
            or code != materials.get("cleaning_code") or not isinstance(raw, str)
            or not raw or prompt.count(raw) != 1
            or not any(label == "清洗脚本" for label, _, _ in
                       visible_script_sources(prompt, materials))):
        return False
    try:
        impact = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(impact, dict) or impact.get("原表与清洗表字节一致") is not True:
        return False
    facts = impact.get("全表实测")
    if not isinstance(facts, dict):
        return False
    counts = facts.get("逐列格式计数")
    rows = table.get("rows")
    return (
        type(rows) is int and rows > 0
        and all(type(n) is int and n == rows for n in (
            facts.get("记录数"), impact.get("rows_before"), impact.get("rows_after"),
        ))
        and isinstance(counts, dict) and 0 < len(counts) <= 8
        and len(counts) == facts.get("字段数") and ",".join(counts) == table.get("header")
        and all(isinstance(c, dict) and type(c.get("空白")) is int for c in counts.values())
    )


def script_copy_note(
    files: Sequence[str], materials: Mapping[str, Any], prompt: str,
    read: Callable[[str, int], Mapping[str, Any]],
) -> str:
    """Compare a bounded set of step copies with the actual visible scripts.

    Never equate filenames, partial pages, digests from other runs or snippets.
    The tool trace retains every comparison and further reads remain available.
    """
    sources = {}
    for label, code, _ in visible_script_sources(prompt, materials):
        if len(code) > _PAGE_CHARS:
            continue
        if code in sources:
            return ""
        sources[code] = label
    if not sources:
        return ""
    limit = max(map(len, sources))
    copies: dict[str, list[str]] = {}
    candidates = sorted({p for p in files if re.fullmatch(
        r"steps/[A-Za-z0-9_-]{1,80}/main\.py", p,
    )})
    for path in candidates[:6]:
        page = read(path, limit)
        text = page.get("text")
        if (page.get("path") != path or type(page.get("offset")) is not int or page["offset"]
                or page.get("truncated") is not False or page.get("next_offset") is not None
                or not isinstance(text, str) or type(page.get("total_chars")) is not int
                or page["total_chars"] != len(text) or text not in sources):
            continue
        copies.setdefault(sources[text], []).append(path)
    if not copies:
        return ""
    return (
        "\n系统本轮已整读并逐字比对。以下步骤文件的全文与任务卡所列脚本文本相同："
        + json.dumps(copies, ensure_ascii=False, separators=(",", ":"))
        + "。副本不能当作独立复算。执行身份、数据来源和算法正确性仍须另行核对。"
    )


def verifier_card_limit(experiment_code: str) -> int:
    """Lend unused space to the paired verifier without exceeding a single read.

    Only an intact, visible experiment can donate space. The combined script
    budget stays at two ordinary cards, even for a nearly empty experiment.
    """
    if not 256 <= len(experiment_code) <= SCRIPT_CARD_CHARS or "```" in experiment_code:
        return SCRIPT_CARD_CHARS
    return min(_PAGE_CHARS, 2 * SCRIPT_CARD_CHARS - len(experiment_code))


@dataclass(frozen=True)
class ReadFragment:
    path: str
    size: int
    start: int
    text: str

    @property
    def end(self) -> int:
        return self.start + len(self.text)

    def conflicts(self, other: ReadFragment) -> bool:
        left, right = max(self.start, other.start), min(self.end, other.end)
        return self.size != other.size or (
            left < right and self.text[left - self.start:right - self.start]
            != other.text[left - other.start:right - other.start]
        )


def table_fragment(page: Mapping[str, Any]) -> ReadFragment | None:
    """Accept a receipt only if all of its character boundaries agree."""
    path, size = page.get("path"), page.get("total_chars")
    start, text = page.get("offset"), page.get("text")
    if (not isinstance(path, str) or not path or page.get("table_preview") is not True
            or not isinstance(text, str) or not text or type(size) is not int
            or type(start) is not int or start < 0):
        return None
    current = ReadFragment(path, size, start, text)
    if (current.end > size or page.get("truncated") is not (current.end < size)
            or (current.end < size and type(page.get("next_offset")) is not int)
            or page.get("next_offset") != (current.end if current.end < size else None)):
        return None
    return current


def table_read_hint(
    history: tuple[ReadFragment, ...], page: Mapping[str, Any],
    *, include_overlap: bool = False,
) -> tuple[tuple[ReadFragment, ...], str]:
    """Only report wholly repeated slices unless presenting the latest page.

    Commit only after the model call succeeds. An overflow retry may display
    fewer characters than the original tool result. An overlap hint is for
    presentation only and must never justify dropping a partial page.
    """
    current = table_fragment(page)
    if not current:
        return history, ""
    path, start, size = current.path, current.start, current.size
    prior = [r for r in history if r.path == path]
    if any(current.conflicts(r) for r in prior):
        history = tuple(r for r in history if r.path != path)
        prior = []

    # A targeted reread can straddle several adjacent pages. An overlap
    # with even one new character still counts as new evidence.
    frontier, covered, overlap = 0, start, 0
    for r in sorted(prior, key=lambda item: item.start):
        if r.start <= frontier:
            frontier = max(frontier, r.end)
        overlap += max(0, min(r.end, current.end) - max(covered, r.start))
        covered = max(covered, r.end)
    length = len(current.text)
    if overlap < length:
        if length > _PAGE_CHARS:
            return history, ""
        history = (*history[-(_WINDOW_PAGES - 1):], current)
        total = sum(len(r.text) for r in history)
        while total > _WINDOW_CHARS:
            total -= len(history[0].text)
            history = history[1:]
        if include_overlap and overlap >= 256 and 4 * overlap >= length:
            return history, (
                f"\n[审稿提示] 本次完整展示了片段 [{start}, {current.end})，"
                f"其中 {overlap} 个字符与此前抽查重合，"
                f"另有 {length - overlap} 个字符的位置不在近期抽查范围内。"
                "重合部分不构成独立证据。请核对脚本与执行回执，按具体疑点定位记录。"
            )
        return history, ""

    extent = (
        "之前的回执已覆盖该表全部字符位置。"
        if frontier == size else
        f"已有回执中，首个未覆盖的字符位置是 offset={frontier}。"
    )
    return history, (
        f"\n[审稿提示] 本次片段 [{start}, {current.end}) 与此前读取的相同。{extent}"
        "这只说明读取范围，不能证明计算正确。需要核查疑点时可直接定位相关记录。"
        "若无新的取证需求，请提交审稿结论，保留无法核实的事项。"
    )
