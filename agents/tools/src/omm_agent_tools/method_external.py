"""Resolve reviewed passages to pinned upstream documents for method cards."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

_DIGEST = re.compile(r"[a-f0-9]{64}")
_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_PINNED = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/blob/[a-f0-9]{40}/[\w./-]+", re.ASCII)
_LINES = re.compile(r"L([1-9][0-9]*)(?:-L([1-9][0-9]*))?")


def _text(row: dict[str, Any], name: str, pattern: re.Pattern[str] | None = None) -> str:
    value = row.get(name)
    if (
        not isinstance(value, str)
        or not value.strip()
        or (pattern and not pattern.fullmatch(value))
    ):
        raise ValueError(f"invalid {name}")
    return value


def observation_status(observations: Sequence[Mapping[str, str]]) -> str:
    """Check resolved passages and classify their findings using only the recorded evidence."""
    if not observations:
        raise ValueError("missing observations")
    values: dict[str, set[str]] = {}
    seen: set[tuple[str, str]] = set()
    documents: dict[str, tuple[str, str]] = {}
    source_urls: dict[str, str] = {}
    passages: dict[str, str] = {}
    for row in observations:
        source_id, loc, url = row["source_id"], row["loc"], row["url"]
        document_url, _, anchor = url.partition("#")
        lines = _LINES.fullmatch(loc)
        if anchor != loc or not lines or not _PINNED.fullmatch(document_url):
            raise ValueError(f"invalid passage link for {source_id}: {url}")
        path_parts = document_url.removeprefix("https://github.com/").split("/")
        if any(part in {"", ".", ".."} for part in path_parts):
            raise ValueError(f"invalid pinned file path: {document_url}")
        if lines[2] and int(lines[2]) < int(lines[1]):
            raise ValueError(f"invalid range {loc}")
        identity = (source_id, row["document_sha256"])
        if documents.setdefault(document_url, identity) != identity:
            raise ValueError(f"inconsistent document identity: {document_url}")
        if source_urls.setdefault(source_id, document_url) != document_url:
            raise ValueError(f"inconsistent source URL: {source_id}")
        if passages.setdefault(url, row["sha256"]) != row["sha256"]:
            raise ValueError(f"inconsistent passage digest: {url}")
        scope, value = row["scope"], row["value"]
        if not all(s and s == s.strip() for s in (scope, value)):
            raise ValueError(f"invalid scope or value at {source_id}")
        if (document_url, scope) in seen:
            raise ValueError(f"duplicate observation at {source_id}/{scope}")
        seen.add((document_url, scope))
        values.setdefault(scope, set()).add(value)
    if any(len(v) > 1 for v in values.values()):
        return "conflict"
    if len(set.union(*values.values())) > 1:
        return "scope_dependent"
    return "agreement" if len(documents) > 1 else "single_source"


def _observations(rows: object, sources: object) -> tuple[list[dict[str, str]], str]:
    if not isinstance(rows, list) or not rows or not isinstance(sources, dict):
        raise ValueError("missing observations or source registry")
    observations = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid observation")
        source_id = _text(row, "source_id", _ID)
        source = sources.get(source_id)
        if not isinstance(source, dict):
            raise ValueError(f"missing source {source_id}")
        url = _text(source, "url")
        loc = _text(row, "loc")
        observations.append(
            {
                "source_id": source_id,
                "title": _text(source, "title"),
                "url": f"{url}#{loc}",
                "document_sha256": _text(source, "sha256", _DIGEST),
                "loc": loc,
                "sha256": _text(row, "sha256", _DIGEST),
                "scope": _text(row, "scope"),
                "value": _text(row, "value"),
                "finding": _text(row, "finding"),
            }
        )
    return observations, observation_status(observations)


def resolve_reviews(
    rows: object,
    sources: object,
    claims: Mapping[str, list[Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Keep existing local cards readable when external metadata is incomplete or stale."""
    if not isinstance(rows, list):
        return [], ["external_reviews must be a list"]
    reviews, issues = [], []
    known = {(f, c["sha256"]) for f, entries in claims.items() for c in entries}
    ids: set[str] = set()
    duplicate_ids = set()
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("id"), str):
            if row["id"] in ids:
                duplicate_ids.add(row["id"])
            ids.add(row["id"])
    for row in rows:
        try:
            if not isinstance(row, dict):
                raise ValueError("invalid review")
            ident = _text(row, "id", _ID)
            if ident in duplicate_ids:
                raise ValueError(f"duplicate review {ident}")
            targets = row.get("targets")
            if not isinstance(targets, list) or not targets:
                raise ValueError("missing target claims")
            bindings = []
            for t in targets:
                if not isinstance(t, dict):
                    raise ValueError("invalid target claim")
                field, digest = _text(t, "field"), _text(t, "sha256", _DIGEST)
                if (field, digest) not in known or (field, digest) in bindings:
                    raise ValueError(f"stale or duplicate claim: {ident}/{field}")
                bindings.append((field, digest))
            observations, status = _observations(row.get("observations"), sources)
            if row.get("status") != status:
                raise ValueError(f"inconsistent review status: {ident}")
            reviews.append(
                {
                    "id": ident,
                    "question": _text(row, "question"),
                    "status": status,
                    "targets": [{"field": f, "sha256": d} for f, d in bindings],
                    "observations": observations,
                }
            )
        except ValueError as exc:
            issues.append(str(exc))
    return reviews, issues


def reviews_for_fields(reviews: list[dict[str, Any]], fields: set[str]) -> list[dict[str, Any]]:
    result = []
    for review in reviews:
        targets = [t for t in review["targets"] if t["field"] in fields]
        if targets:
            result.append(deepcopy({**review, "targets": targets}))
    return result
