"""Version-bound references to exact selection counts, distinct from table records."""
from __future__ import annotations

import base64
import json
import re


def count_reference(entry, filters, *, record=None, quote=""):
    selection = {"sha256": entry["sha256"], "filters": dict(filters)}
    if record is not None:
        selection["record"] = record
    if quote:
        selection["quote"] = quote
    encoded = base64.urlsafe_b64encode(json.dumps(
        selection, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode()).decode().rstrip("=")
    source = f"artifact:{entry['artifact_id']}#count={encoded}"
    return source if count_selection(source, {entry["artifact_id"]: entry}) else None


def count_selection(source, tables):
    """Decode only canonical, bounded references to the currently verified artifact."""
    if len(source) > 16_384:
        return None
    match = re.fullmatch(r"artifact:([^#]+)#count=([A-Za-z0-9_-]+)", source)
    entry = tables.get(match[1]) if match else None
    if not entry or not entry.get("hash_verified"):
        return None
    try:
        raw = base64.b64decode(match[2] + "=" * (-len(match[2]) % 4), altchars=b"-_", validate=True)
        selection = json.loads(raw)
        if (not isinstance(selection, dict) or not {"sha256", "filters"} <= selection.keys()
                or selection.keys() - {"sha256", "filters", "record", "quote"}
                or not isinstance(selection["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", selection["sha256"])
                or selection["sha256"] != entry["sha256"]):
            return None
        filters = selection["filters"]
        if (not isinstance(filters, dict)
                or any(k not in entry["table"]["columns"] or not isinstance(v, str)
                       for k, v in filters.items())):
            return None
        if "record" in selection and (
            type(selection["record"]) is not int or selection["record"] < 1
        ):
            return None
        if "quote" in selection and (not isinstance(selection["quote"], str)
                                     or len(selection["quote"].strip()) < 4):
            return None
        canonical = json.dumps(
            selection, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode()
        if raw != canonical or base64.urlsafe_b64encode(raw).decode().rstrip("=") != match[2]:
            return None
        return match[1], {k: v for k, v in selection.items() if k != "sha256"}
    except (ValueError, UnicodeError, RecursionError):
        return None


def count_source(entry, filters, matched, **selection):
    if type(matched) is not int or not 0 <= matched <= entry["table"]["rows"]:
        return None
    source = count_reference(entry, filters, **selection)
    if source is None:
        return None
    # Keep the selection beside the scalar. This is not a row or a unique-entity count.
    body = {"artifact_id": entry["artifact_id"], "sha256": entry["sha256"],
            "statistic": "matched_rows", "unit": "data_records", "filters": dict(filters),
            **selection, "matched": str(matched)}
    return {"id": source, "stage": entry["stage"],
            "role": "已核验文件的筛选匹配记录数。不是原始单元格或去重实体数。",
            "text": json.dumps(body, ensure_ascii=False, sort_keys=True)}
