"""Lossless, addressable scalar records from an immutable JSON artifact."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterator
from difflib import get_close_matches
from typing import Any, NoReturn, cast


class _Number(str):
    pass


JsonValue = str | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
_SCALAR_KINDS = {
    _Number: "number",
    str: "string",
    bool: "boolean",
    dict: "object",
    list: "array",
    type(None): "null",
}


def pointer_hints(records: io.StringIO, pointer: object) -> list[str]:
    """Return literal selectors only; similarity does not establish metric equivalence."""
    if not isinstance(pointer, str):
        return []
    return pointer_hints_many(records, [pointer]).get(pointer, [])


def pointer_hints_many(records: io.StringIO, pointers: list[str]) -> dict[str, list[str]]:
    """Collect candidate paths once for all missing selectors in this request."""
    requested = {p for p in pointers if isinstance(p, str) and 4 <= len(p) <= 160}
    if not requested:
        return {}
    records.seek(0)
    paths = {
        row["json_pointer"] for row in csv.DictReader(records) if len(row["json_pointer"]) <= 160
    }
    records.seek(0)
    candidates = sorted(paths)
    return {p: get_close_matches(p, candidates, n=5, cutoff=0.6) for p in requested - paths}


def _object(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON contains duplicate keys")
        result[key] = value
    return result


def _nonfinite(value: str) -> NoReturn:
    raise ValueError(f"JSON contains non-finite number: {value}")


def parse_json(content: str) -> JsonValue:
    """Preserve original number tokens and require unambiguous object keys."""
    return cast(
        JsonValue,
        json.loads(
            content,
            parse_int=_Number,
            parse_float=_Number,
            parse_constant=_nonfinite,
            object_pairs_hook=_object,
        ),
    )


def scalar_text(value: JsonValue) -> str:
    return (
        str(value)
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, allow_nan=False)
    )


def iter_json_records(value: JsonValue, pointer: str = "") -> Iterator[tuple[str, str, str]]:
    if isinstance(value, dict) and value:
        for key, child in value.items():
            escaped = key.replace("~", "~0").replace("/", "~1")
            yield from iter_json_records(child, pointer + "/" + escaped)
    elif isinstance(value, list) and value:
        for index, child in enumerate(value):
            yield from iter_json_records(child, pointer + "/" + str(index))
    else:
        yield pointer, scalar_text(value), _SCALAR_KINDS[type(value)]


def json_records(content: str) -> tuple[io.StringIO, dict[str, Any]]:
    """Use RFC 6901 pointers; preserve numeric tokens without float rounding."""
    root = parse_json(content)
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    columns = ["json_pointer", "value", "value_type"]
    writer.writerow(columns)
    paths = []
    for record in iter_json_records(root):
        paths.append(record[0])
        writer.writerow(record)
    output.seek(0)
    # Selector hints are not evidence; actual values must still be read by ID/hash.
    # Expose each check's measured value before metadata from earlier checks
    # consumes the selector budget. The immutable record order stays intact.
    checks_snapshot = (
        isinstance(root, dict) and root.get("format") == "persisted-validation-checks.v1"
    )

    def selector_order(path: str) -> tuple[int, int]:
        depth = path.count("/")
        if checks_snapshot and depth == 3 and path.startswith("/checks/"):
            # detail records the model, denominator and comparison behind the scalar.
            priority = {"value": 0, "detail": 1, "passed": 2}.get(path.rsplit("/", 1)[1], 3)
            return priority, depth
        return 3, depth

    selectors = sorted((p for p in paths if len(p) <= 160), key=selector_order)[:128]
    return output, {
        "columns": columns,
        "rows": len(paths),
        "format": "json_pointer",
        "sample_values": {"json_pointer": selectors},
    }
