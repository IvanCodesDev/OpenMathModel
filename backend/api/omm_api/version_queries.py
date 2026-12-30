"""Exact, read-only task chat requests. Never pass these through intent routing."""

from __future__ import annotations

import re

from sqlalchemy.orm import Session

from .errors import ConflictError, NotFoundError
from .stage_comparison import Change, compare, history
from .stage_versions import MAX_STAGE_VERSION

_STAGES = {
    "PROBLEM_ANALYSIS": ("题意解析", "题目分析", "问题分析", "读题"),
    "DATA_PREPARATION": ("数据准备", "数据清洗", "清洗"),
    "MODEL_PLANNING": ("建模方案", "模型方案", "方案"),
    "EXPERIMENTING": ("实验", "实验结果"),
    "VALIDATING": ("检验", "验证", "模型检验"),
    "PAPER_WRITING": ("论文", "论文写作", "论文草稿"),
}
STAGE_ALIASES = {label: node for node, labels in _STAGES.items() for label in labels}
_STAGE = "(?P<stage>" + "|".join(STAGE_ALIASES) + ")"
_PREFIX = r"(?:请)?(?:帮我)?"
_LIST = re.compile(
    _PREFIX + r"(?:查看|列出|看看|查询)?" + _STAGE + r"的?(?:版本历史|历史版本|版本列表|有哪些版本)"
)
_PAIR = r"第?[vV]?([0-9]{1,10})版?(?:和|与|、|到|对比|→|vs)第?[vV]?([0-9]{1,10})版?"
_DIFF = re.compile(
    _PREFIX
    + r"(?:对比|比较)(?:一下)?"
    + _STAGE
    + r"的?(?:(?:最近|最新)[两2]个?版本?|版本|"
    + _PAIR
    + r")"
    r"(?:[，,]?子问题([A-Za-z0-9_-]{1,64}))?(?:[，,]?第([1-9][0-9]{0,6})页)?"
)
_OPS = {"added": "新增", "removed": "删除", "changed": "修改", "reordered": "调整顺序"}
_FIELDS = {
    "metrics": "指标",
    "sections": "章节",
    "title": "标题",
    "abstract": "摘要",
    "plans": "方案",
    "content": "正文",
    "recommended_plan_id": "推荐方案",
    "verdict": "检验结论",
    "lane_outputs": "子问题",
    "approach_summary": "方法概要",
    "profile_summary": "数据概要",
    "subquestions": "子问题",
    "text": "描述",
    "heading": "章标题",
    "checks": "检验项",
    "result": "结果",
    "name": "名称",
    "note": "说明",
    "evidence_requests": "待核对证据",
    "kind": "类别",
    "detail": "详情",
}


def _inline(value: str) -> str:
    # No raw Markdown, HTML, or user-controlled code-span delimiters in generated replies.
    return " ".join(value.split()).translate(str.maketrans("`<>", "｀＜＞"))[:182]


def _excerpts(before: str, after: str) -> str:
    # The API preview is already positioned at the first change. For the chat
    # bubble, cut it down again while retaining context on both sides.
    index = next(
        (i for i, (x, y) in enumerate(zip(before, after, strict=False)) if x != y),
        min(len(before), len(after)),
    )

    def clip(value: str) -> str:
        start = max(0, min(index - 10, len(value) - 32))
        excerpt = ("…" if start else "") + value[start : start + 32]
        if start + 32 < len(value):
            excerpt += "…"
        return _inline(excerpt.strip('"')) or "空"

    return f"`{clip(before)}` → `{clip(after)}`"


def _detail(change: Change) -> str:
    path = change.after_path or change.before_path or ""
    parts = [p.replace("~1", "/").replace("~0", "~") for p in path.split("/")[1:]]
    labels: list[str] = []
    for i, part in enumerate(parts):
        parent = parts[i - 1] if i else ""
        if parent in {
            "sections",
            "plans",
            "subquestions",
            "checks",
            "evidence_requests",
        } and re.fullmatch(r"[0-9]{1,9}", part):
            labels[-1] = (
                f"第 {int(part) + 1} 章"
                if parent == "sections"
                else f"{labels[-1]} {int(part) + 1}"
            )
        else:
            labels.append(part if parent == "metrics" else _FIELDS.get(part, part))
    field = " / ".join(labels) or "子问题整体"
    label = f"- {_OPS[change.kind]} `{_inline(field) or '空字段'}`"
    # Chat history may be forwarded as context in a later conversation. Do not
    # copy scripts, raw observations, arbitrary text, or nested objects into it.
    if change.delta is not None and ("metrics" in parts or parts[-1:] == ["result"]):
        return f"{label} 从 {change.before} 到 {change.after}（差值 {change.delta}）"
    if (
        parts
        and (
            parts[-1]
            in {
                "verdict",
                "abstract",
                "title",
                "heading",
                "recommended_plan_id",
                "approach_summary",
                "profile_summary",
            }
            or (parts[-1] == "content" and parts[0] == "sections")
            or ("checks" in parts and parts[-1] in {"result", "name", "note"})
        )
        and change.kind == "changed"
        and change.before
        and change.after
        and change.before.startswith(('"', "…"))
        and change.after.startswith(('"', "…"))
    ):
        return f"{label} {_excerpts(change.before, change.after)}"
    return label


def version_reply(session: Session, run_id: str, text: str) -> str | None:
    if len(text) > 160:
        return None
    query = re.sub(r"\s+", "", text).rstrip("。？！!?")
    listing = _LIST.fullmatch(query)
    match = listing or _DIFF.fullmatch(query)
    if not match:
        return None
    stage = match["stage"]
    node = STAGE_ALIASES[stage]
    if listing:
        page = history(session, run_id, node, limit=10)
        if not page.versions:
            return f"{stage}尚无已保存的阶段版本。"
        lines = [
            f"- v{v.version} · {v.created_at:%Y-%m-%d %H:%M} UTC"
            + (" · 已被替代或撤回" if v.status == "superseded" else "")
            for v in page.versions
        ]
        if page.next_before:
            lines.append("这里只列出最近 10 版。")
        if len(page.versions) > 1:
            lines.append(f"可输入「对比{stage}最近两版」。")
        return f"{stage}版本历史\n\n" + "\n".join(lines)
    _, first, second, lane, number = match.groups()
    offset = (int(number or "1") - 1) * 8
    if first:
        base, target = int(first), int(second)
        if not (1 <= base <= MAX_STAGE_VERSION and 1 <= target <= MAX_STAGE_VERSION):
            return "版本号超出范围，请先查看版本历史。"
    else:
        recent = history(session, run_id, node, limit=2).versions
        if len(recent) < 2:
            return f"{stage}已保存 {len(recent)} 版，至少需要两版才能对比。"
        target, base = (v.version for v in recent)
    try:
        result = compare(session, run_id, node, base, target, lane_id=lane, offset=offset, limit=8)
    except (NotFoundError, ConflictError) as exc:
        return exc.message
    lines = [f"{stage}" + (f"（子问题 {lane}）" if lane else "") + f" · v{base} → v{target}"]
    if result.base.schema_id != result.target.schema_id:
        lines.append("两版数据结构不同，请结合字段含义核对。")
    if result.target.status == "superseded":
        lines.append("目标版本已被替代或撤回。")
    total = sum(result.counts.values())
    if not total:
        lines.append("两版保存的内容一致。")
    elif not result.changes:
        lines.append(f"共 {total} 处变更，超出可查看的页数。")
    else:
        lines.append(
            "按字段统计，"
            + "，".join(f"{_OPS[k]} {n} 处" for k, n in result.counts.items() if n)
            + "。"
        )
        lines.append("\n".join(_detail(c) for c in result.changes))
        if result.next_offset or offset:
            lines.append(
                f"显示第 {offset + 1} 至 {offset + len(result.changes)} 处，共 {total} 处。"
            )
        if result.next_offset:
            command = f"对比{stage} v{base} 和 v{target}" + (f"，子问题 {lane}" if lane else "")
            lines.append(f"下一页可输入「{command}，第 {offset // 8 + 2} 页」。")
    return "\n\n".join(lines)
