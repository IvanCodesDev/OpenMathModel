"""Lossless, addressable scalar records from an immutable JSON artifact."""

from __future__ import annotations

import csv
import io
import json
from difflib import get_close_matches


class _Number(str):
    pass


def pointer_hints(records: io.StringIO, pointer: str) -> list[str]:
    """Return literal selectors only; similarity does not establish metric equivalence."""
    if not isinstance(pointer, str) or not 4 <= len(pointer) <= 160:
        return []
    records.seek(0)
    paths = {row["json_pointer"] for row in csv.DictReader(records)
             if len(row["json_pointer"]) <= 160}
    records.seek(0)
    if pointer in paths:
        return []
    return get_close_matches(pointer, sorted(paths), n=5, cutoff=0.6)


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON contains duplicate keys")
        result[key] = value
    return result


def _nonfinite(value):
    raise ValueError(f"JSON contains non-finite number: {value}")


def json_records(content: str) -> tuple[io.StringIO, dict]:
    """Use RFC 6901 pointers; preserve numeric tokens without float rounding.

    Row order follows the stored JSON, including array indices. This is a view
    of verified bytes, not a new experimental result or a rewritten artifact.
    """
    root = json.loads(
        content,
        parse_int=_Number,
        parse_float=_Number,
        parse_constant=_nonfinite,
        object_pairs_hook=_object,
    )
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    columns = ["json_pointer", "value", "value_type"]
    writer.writerow(columns)
    paths = []

    def visit(value, pointer):
        if isinstance(value, dict) and value:
            for key, child in value.items():
                escaped = key.replace("~", "~0").replace("/", "~1")
                visit(child, pointer + "/" + escaped)
            return
        if isinstance(value, list) and value:
            for index, child in enumerate(value):
                visit(child, pointer + "/" + str(index))
            return
        if isinstance(value, _Number):
            text, kind = str(value), "number"
        elif isinstance(value, str):
            text, kind = value, "string"
        else:
            text = json.dumps(value, ensure_ascii=False, allow_nan=False)
            kind = (
                "null"
                if value is None
                else "boolean"
                if isinstance(value, bool)
                else "object"
                if isinstance(value, dict)
                else "array"
            )
        paths.append(pointer)
        writer.writerow([pointer, text, kind])

    visit(root, "")
    output.seek(0)
    # Selector hints are not evidence; actual values must still be read by ID/hash.
    selectors = [p for p in sorted(paths, key=lambda p: p.count("/")) if len(p) <= 160][:128]
    return output, {
        "columns": columns,
        "rows": len(paths),
        "format": "json_pointer",
        "sample_values": {"json_pointer": selectors},
    }
