"""Version-bound references to exact selection counts and integer totals."""
from __future__ import annotations

import base64
import json
import re


def short_integer_quote(quote):
    """The JSON reader can locate a short, unsigned integer in a scalar value."""
    return isinstance(quote, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,2})", quote) is not None


def valid_evidence_quote(quote, *, json_values):
    return isinstance(quote, str) and (len(quote.strip()) >= 4 or (json_values and short_integer_quote(quote)))


def _reference(entry, filters, *, record=None, quote="", sum_column=None):
    selection = {"sha256": entry["sha256"], "filters": dict(filters)}
    if record is not None:
        selection["record"] = record
    if quote:
        selection["quote"] = quote
    kind = "count"
    if sum_column is not None:
        selection["sum_column"] = sum_column
        kind = "sum"
    encoded = base64.urlsafe_b64encode(json.dumps(
        selection, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode()).decode().rstrip("=")
    source = f"artifact:{entry['artifact_id']}#{kind}={encoded}"
    return source if statistic_selection(source, {entry["artifact_id"]: entry}) else None


def count_reference(entry, filters, *, record=None, quote=""):
    return _reference(entry, filters, record=record, quote=quote)


def count_selection(source, tables):
    return statistic_selection(source, tables) if "#count=" in source else None


def statistic_selection(source, tables):
    """Decode only canonical, bounded references to the currently verified artifact."""
    if len(source) > 16_384:
        return None
    match = re.fullmatch(r"artifact:([^#]+)#(count|sum)=([A-Za-z0-9_-]+)", source)
    entry = tables.get(match[1]) if match else None
    if not entry or not entry.get("hash_verified"):
        return None
    try:
        raw = base64.b64decode(match[3] + "=" * (-len(match[3]) % 4), altchars=b"-_", validate=True)
        selection = json.loads(raw)
        required = {"sha256", "filters"}
        if match[2] == "sum":
            required.add("sum_column")
        if (not isinstance(selection, dict) or not required <= selection.keys()
                or selection.keys() - (required | {"record", "quote"})
                or not isinstance(selection["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", selection["sha256"])
                or selection["sha256"] != entry["sha256"]):
            return None
        if match[2] == "sum" and selection["sum_column"] not in entry["table"]["columns"]:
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
        if "quote" in selection and not valid_evidence_quote(
            selection["quote"], json_values=entry["table"].get("format") == "json_pointer"
        ):
            return None
        canonical = json.dumps(
            selection, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        ).encode()
        if raw != canonical or base64.urlsafe_b64encode(raw).decode().rstrip("=") != match[3]:
            return None
        return match[1], {k: v for k, v in selection.items() if k != "sha256"}
    except (ValueError, UnicodeError, RecursionError):
        return None


def integer_sum_source(entry, filters, column, total, matched, **selection):
    if (not isinstance(total, str) or not re.fullmatch(r"0|-?[1-9][0-9]{0,95}", total)
            or type(matched) is not int or not 0 < matched <= entry["table"]["rows"]):
        return None
    source = _reference(entry, filters, sum_column=column, **selection)
    if source is None:
        return None
    body = {"artifact_id": entry["artifact_id"], "sha256": entry["sha256"], "filters": dict(filters),
            **selection, "column": column, "matched": str(matched), "integer_sum": total}
    return {"id": source, "stage": entry["stage"], "role": "同一筛选范围内全部匹配记录的整数列合计。",
            "text": json.dumps(body, ensure_ascii=False, sort_keys=True)}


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
