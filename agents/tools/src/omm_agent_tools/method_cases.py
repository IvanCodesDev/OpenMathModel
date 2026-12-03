"""Read reviewed, source-pinned public retrieval failures without indexing benchmark text."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

SUITES = {
    "original": "method-retrieval",
    **{
        tag: f"method-retrieval-{tag}"
        for tag in ("transfer", "neighbors", "contrasts", "objectives")
    },
}
_HASH = re.compile(r"[a-f0-9]{64}")
_PINS = frozenset(
    {
        "case_sha256",
        "labels_sha256",
        "report_sha256",
        "knowledge_sha256",
        "method_vault_sha256",
        "retriever_module_sha256",
        "introduction_sha256",
    }
)
_FIELDS = _PINS | {"type", "suite", "case_number", "method", "kind", "returned", "k"}


def fingerprint(item: object) -> str:
    data = json.dumps(
        item, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(data.encode()).hexdigest()


def reviewed_cases(data: object, introductions: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "cases"}
        or type(data["version"]) is not int
    ):
        raise ValueError("Invalid method case catalog")
    rows = data["cases"]
    if data["version"] != 1 or not isinstance(rows, dict):
        raise ValueError("Unsupported method case catalog")
    accepted = {}
    for key, item in rows.items():
        if not isinstance(item, dict) or set(item) != _FIELDS or key != fingerprint(item):
            raise ValueError("Invalid method case fields or record digest")
        if any(not isinstance(item[p], str) or not _HASH.fullmatch(item[p]) for p in _PINS):
            raise ValueError("Invalid method case source digest")
        method, kind, returned, k = item["method"], item["kind"], item["returned"], item["k"]
        if (
            item["type"] != "retrieval_miss"
            or not isinstance(item["suite"], str)
            or item["suite"] not in SUITES
            or type(item["case_number"]) is not int
            or item["case_number"] < 1
            or kind not in ("method", "pitfall")
            or not isinstance(method, str)
            or method not in introductions
            or type(k) is not int
            or not 1 <= k <= 20
            or not isinstance(returned, list)
            or len(returned) > k
        ):
            raise ValueError("Invalid method case identity or retrieval settings")
        ids = {f"{kind}:{slug}" for slug in introductions}
        if (
            any(not isinstance(ident, str) or ident not in ids for ident in returned)
            or len(set(returned)) != len(returned)
            or f"{kind}:{method}" in returned
        ):
            raise ValueError("Invalid retrieval miss evidence")
        if item["introduction_sha256"] != introductions[method]:
            raise ValueError("Method case points to a changed guide introduction")
        accepted[key] = item
    return accepted
