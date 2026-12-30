"""Explicit task-chat commands for private notes on persisted stage versions."""

from __future__ import annotations

import json
import re

from pydantic import ValidationError
from sqlalchemy.orm import Session

from .errors import ApiError
from .stage_annotations import (
    AnnotationAction,
    AnnotationCreate,
    change_annotation,
    create_annotation,
    get_annotation,
    list_annotations,
)
from .stage_versions import MAX_STAGE_VERSION
from .version_queries import STAGE_ALIASES

_TARGET = r"(?P<stage>" + "|".join(STAGE_ALIASES) + r")\s*[vV](?P<v>[0-9]{1,10})"
_ADD = re.compile(
    r"批注\s*" + _TARGET + r"(?:\s+(?P<path>/[^\s：:]*))?\s*[:：](?P<body>.*)", re.DOTALL
)
_LIST = re.compile(
    r"查看\s*"
    + _TARGET
    + r"\s*(?P<open>未解决)?批注(?:[，,]?\s*第\s*(?P<page>[1-9][0-9]{0,6})\s*页)?[。]?"
)
_STATUS = re.compile(r"(?P<verb>解决|重开)批注\s+(?P<id>ann_[0-9a-f]{24})\s+r(?P<rev>[0-9]{1,10})")
_SHOW = re.compile(
    r"查看批注\s+(?P<id>ann_[0-9a-f]{24})(?:[，,]?\s*第\s*(?P<page>[1-9][0-9]?)\s*页)?"
)
_GUIDE = re.compile(r"批注帮助")
_HELP = (
    "可输入「批注 实验 v1 /metrics/rmse：核对单位」或「查看实验 v1 批注」。"
    "省略字段路径可批注整个版本。"
)


def annotation_command(text: str) -> re.Match[str] | None:
    text = text.strip()
    for pattern in (_ADD, _LIST, _STATUS, _SHOW, _GUIDE):
        if match := pattern.fullmatch(text):
            return match
    return None


def _inline(text: str) -> str:
    return " ".join(text.split()).translate(str.maketrans("`<>", "｀＜＞"))


def annotation_reply(db: Session, user: str, run: str, command: re.Match[str]) -> str:
    try:
        if command.re is _GUIDE:
            return _HELP + "批注仅自己可见，不改变建模进度。"
        if command.re is _SHOW:
            detail = get_annotation(db, user, command["id"], run_id=run)
            number = int(command["page"] or 1)
            body = _inline(detail.text)
            part = body[(number - 1) * 600 : number * 600]
            if not part:
                return "这一页没有批注正文。"
            status = "已解决" if detail.resolved else "待处理"
            location = _inline(detail.path or "整个版本")
            answer = f"v{detail.version} · {status} · r{detail.revision} · `{location}`\n\n`{part}`"
            if len(body) > number * 600:
                answer += f"\n\n下一页「查看批注 {detail.id} 第 {number + 1} 页」。"
            return answer
        if command.re is _STATUS:
            updated = change_annotation(
                db,
                user,
                command["id"],
                AnnotationAction(
                    action="resolve" if command["verb"] == "解决" else "reopen",
                    revision=int(command["rev"]),
                ),
                run_id=run,
            )
            return f"批注已{command['verb']}，当前修订号为 r{updated.revision}。"
        stage, version = command["stage"], int(command["v"])
        node = STAGE_ALIASES[stage]
        if not 1 <= version <= MAX_STAGE_VERSION:
            return "版本号超出范围，请先查看版本历史。"
        if command.re is _ADD:
            payload = AnnotationCreate(
                version=version, path=command["path"] or "", text=command["body"]
            )
            # Deduplicate even if a disconnected client repeats the turn with different spacing.
            # Keep the private-note key used by the 0.1.10 desktop preview.
            token = json.dumps(
                {**payload.model_dump(), "reviewer_id": None},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            saved = create_annotation(db, user, run, node, payload, f"chat:{node}:{token}")
            if saved.resolved:
                return f"相同批注已解决。可输入「重开批注 {saved.id} r{saved.revision}」。"
            return (
                f"{stage} v{version} 的个人批注已保存。\n\n"
                f"输入「查看{stage} v{version} 批注」查看，"
                f"或用「解决批注 {saved.id} r{saved.revision}」标记完成。"
            )
        page = int(command["page"] or 1)
        result = list_annotations(
            db,
            user,
            run_id=run,
            node=node,
            version=version,
            resolved=False if command["open"] else None,
            offset=(page - 1) * 5,
            limit=5,
        )
        if not result.items:
            return "这一页没有批注。" if page > 1 else f"{stage} v{version} 暂无符合条件的批注。"
        lines = [f"{stage} v{version} · 第 {page} 页"]
        for item in result.items:
            text = _inline(item.text)
            excerpt = text[:90] + ("…" if len(text) > 90 else "")
            status = "已解决" if item.resolved else "待处理"
            verb = "重开" if item.resolved else "解决"
            lines.append(f"- {status} · `{excerpt}`\n  {verb}批注 {item.id} r{item.revision}")
        lines.append("输入「查看批注 编号」可查看正文和位置。")
        if result.next_offset is not None:
            lines.append(
                f"下一页「查看{stage} v{version} {command['open'] or ''}批注，第 {page + 1} 页」。"
            )
        return "\n\n".join(lines)
    except ValidationError:
        return "请检查版本号、修订号和批注内容。正文限 1 至 2000 字。" + _HELP
    except ApiError as exc:
        return exc.message
