"""Explicit, version-bound review of an existing manuscript."""

import hashlib
import json
from copy import deepcopy

PREFIX = "/paper-review-existing "


def draft_fingerprint(previous):
    return hashlib.sha256(
        json.dumps(previous, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    ).hexdigest()


def existing_draft(feedback, requirements, evidence, figures, references):
    commands = [
        text.strip()
        for text in requirements
        if isinstance(text, str) and text.strip().startswith(PREFIX)
    ]
    if not commands:
        return None
    if commands[-1] == PREFIX + "off":
        return None
    if not feedback or feedback.get("target_state") != "PAPER_WRITING":
        return None
    previous = (feedback.get("superseded") or {}).get("PAPER_WRITING")
    if not isinstance(previous, dict) or commands[-1] != PREFIX + draft_fingerprint(previous):
        raise ValueError("原稿复核请求与当前草稿版本不一致，请重新绑定当前版本")
    sections = previous.get("sections")
    if (
        not isinstance(sections, list)
        or not sections
        or any(
            not isinstance(s, dict)
            or not isinstance(s.get("content"), str)
            or not isinstance(s.get("heading"), str)
            for s in sections
        )
        or not isinstance(previous.get("abstract"), str)
    ):
        raise ValueError("原稿结构不完整，不能直接复核")
    old = (previous.get("source_evidence") or {}).get("manifest")
    if not old or not evidence or evidence.get("status") != "verified":
        raise ValueError("原稿或当前证据尚不能完成来源校验")
    current = {r["artifact_id"]: r for r in evidence.get("manifest", [])}
    for entry in old:
        row = current.get(entry["artifact_id"])
        if (
            not row
            or row.get("sha256") != entry.get("sha256")
            or row.get("stage") != entry.get("stage")
        ):
            raise ValueError("原稿上游证据版本已改变，不能直接复用")
    available = {(f.get("artifact_id"), f.get("name"), f.get("number")) for f in figures}
    if any(
        (f.get("artifact_id"), f.get("name"), f.get("number")) not in available
        for f in previous.get("figures", [])
    ):
        raise ValueError("原稿图件依赖或编号已改变，不能直接复用")
    def normalize(rows):
        return [{k: v for k, v in r.items() if k != "cited"} for r in rows]
    if normalize(previous.get("references", [])) != normalize(references):
        raise ValueError("原稿文献版本已改变，不能直接复用")
    return deepcopy(
        {k: previous[k] for k in ("title", "abstract", "keywords", "sections") if k in previous}
    )
