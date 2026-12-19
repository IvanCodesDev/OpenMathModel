"""Verify the stored envelope before reading a historical stage or one of its lanes."""

from __future__ import annotations

from typing import Any

from .evidence_recovery import output_hash
from .orm import StageOutputRow

# stage_outputs.version is a SQL Integer on both supported database backends.
MAX_STAGE_VERSION = 2**31 - 1


def verified_stage_content(row: StageOutputRow) -> dict[str, Any]:
    # The hash covers the complete envelope, not only the selected lane. Computing
    # a new hash for an altered lane would otherwise give it a valid-looking digest.
    content = row.content
    if not isinstance(content, dict) or output_hash(content) != row.content_hash:
        raise ValueError("阶段产物摘要与登记版本不符")
    lanes = content.get("lane_outputs")
    if lanes is not None and (
        not isinstance(lanes, dict)
        or not lanes
        or any(not key.strip() or not isinstance(value, dict) for key, value in lanes.items())
    ):
        raise ValueError("阶段版本的子问题记录格式无效")
    return content
