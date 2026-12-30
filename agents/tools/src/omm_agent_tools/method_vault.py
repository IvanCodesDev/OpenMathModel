"""Read the compiled, first-party modeling guide used by knowledge_search/read."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, TypedDict

from .method_external import resolve_reviews, reviews_for_fields

METHOD_SECTIONS = {
    "overview": ("subtitle", "introduction"),
    "selection": ("scenarios", "assumptions", "advantages", "limitations"),
    "procedure": ("input", "workflow", "output"),
    "validation": ("metrics", "robustness"),
    "recipe": ("formula", "python", "r", "matlab"),
}
PITFALL_SECTIONS = {
    "avoid": ("antipatterns",),
    "corrections": ("pitfalls",),
    "checks": ("robustness",),
}
RECIPE_FIELDS = frozenset(METHOD_SECTIONS["recipe"])
GUIDE_ID = "omm-method-guide"
RECIPES_ID = "omm-method-recipes"

_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_HASH = re.compile(r"[0-9a-f]{64}")
_SOURCE_PATHS = {
    "guide": "apps/web/src/data/method-library.ts",
    "recipes": "apps/web/src/data/method-recipes.ts",
    "aliases": "datasets/knowledge/method-aliases.json",
}
_FIELDS = {
    field
    for groups in (METHOD_SECTIONS, PITFALL_SECTIONS)
    for fields in groups.values()
    for field in fields
}


def _string(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _line(value: object) -> bool:
    return type(value) is int and value > 0


class _RequiredClaim(TypedDict):
    line: int
    text: str
    sha256: str


class MethodClaim(_RequiredClaim, total=False):
    """Only the translation is optional, including on Python 3.10."""

    english: dict[str, str]


@dataclass(frozen=True)
class MethodRecord:
    slug: str
    title: str
    category: str
    line: int
    aliases: tuple[str, ...]
    related: tuple[str, ...]
    claims: dict[str, list[MethodClaim]]
    sources: dict[str, dict[str, str]]
    external_reviews: list[dict[str, Any]]
    external_review_warnings: list[str]
    english_introduction: str = ""
    english_scenarios: tuple[str, ...] = ()
    english_outputs: tuple[str, ...] = ()

    @property
    def source_url(self) -> str:
        return f"repo:{self.sources['guide']['path']}#L{self.line}"

    def excerpt(self, kind: str) -> str:
        return self.claims["introduction" if kind == "method" else "pitfalls"][0]["text"]

    def search_text(self, kind: str) -> str:
        # Code examples can dominate retrieval for a general modeling query.
        section_map = METHOD_SECTIONS if kind == "method" else PITFALL_SECTIONS
        return " ".join(
            c["text"]
            for section, fields in section_map.items()
            if section != "recipe"
            for field in fields
            for c in self.claims[field]
        )

    def details(self, kind: str) -> dict[str, Any]:
        groups = METHOD_SECTIONS if kind == "method" else PITFALL_SECTIONS
        sections = {}
        for section, fields in groups.items():
            sections[section] = [
                {
                    "field": field,
                    "text": claim["text"],
                    "loc": f"L{claim['line']}",
                    "sha256": claim["sha256"],
                    "source_id": RECIPES_ID if field in RECIPE_FIELDS else GUIDE_ID,
                }
                for field in fields
                for claim in self.claims[field]
            ]
        sources = {GUIDE_ID: dict(self.sources["guide"])}
        if kind == "method":
            sources[RECIPES_ID] = dict(self.sources["recipes"])
        details: dict[str, Any] = {"sections": sections, "sources": sources}
        visible_fields = {field for group in groups.values() for field in group}
        if reviews := reviews_for_fields(self.external_reviews, visible_fields):
            details["external_reviews"] = reviews
        if self.external_review_warnings:
            details["external_review_warnings"] = list(self.external_review_warnings)
        return details


def _english_translation(value: object, source_sha256: str) -> str:
    if not isinstance(value, dict) or value.get("source_sha256") != source_sha256:
        return ""
    text = value.get("text")
    if not isinstance(text, str) or not text or text.strip() != text:
        return ""
    try:
        digest = hashlib.sha256(text.encode()).hexdigest()
    except UnicodeEncodeError:
        return ""
    return text if digest == value.get("sha256") else ""


def _translated_claims(claims: list[MethodClaim]) -> tuple[str, ...]:
    return tuple(text for claim in claims
                 if (text := _english_translation(claim.get("english"), claim["sha256"])))


def parse_method_vault(raw: bytes) -> tuple[MethodRecord, ...]:
    data = json.loads(raw)
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("unsupported method vault version")
    sources = data.get("sources")
    if not isinstance(sources, dict) or set(sources) != _SOURCE_PATHS.keys():
        raise ValueError("invalid method vault sources")
    for key, expected_path in _SOURCE_PATHS.items():
        item = sources[key]
        if (
            not isinstance(item, dict)
            or item.get("path") != expected_path
            or not _HASH.fullmatch(str(item.get("sha256")))
        ):
            raise ValueError(f"invalid source: {key}")
    methods = data.get("methods")
    if not isinstance(methods, dict) or not methods:
        raise ValueError("empty or invalid method vault")
    records = []
    for slug, entry in methods.items():
        if not _SLUG.fullmatch(slug) or not isinstance(entry, dict):
            raise ValueError(f"invalid method: {slug}")
        if not all(_string(entry.get(k)) for k in ("title", "category")) or not _line(
            entry.get("line")
        ):
            raise ValueError(f"invalid method header: {slug}")
        aliases = entry.get("aliases")
        if not isinstance(aliases, list) or not aliases or not all(map(_string, aliases)):
            raise ValueError(f"invalid method aliases: {slug}")
        linked = entry.get("related_problems")
        if (
            not isinstance(linked, list)
            or not all(isinstance(v, str) and _SLUG.fullmatch(v) for v in linked)
            or len(linked) != len(set(linked))
        ):
            raise ValueError(f"invalid related problems: {slug}")
        claims = entry.get("claims")
        if not isinstance(claims, dict) or set(claims) != _FIELDS:
            raise ValueError(f"invalid claim fields: {slug}")
        for field, items in claims.items():
            if not isinstance(items, list) or not items:
                raise ValueError(f"empty claim: {slug}/{field}")
            for claim in items:
                if (
                    not isinstance(claim, dict)
                    or not _line(claim.get("line"))
                    or not _string(claim.get("text"))
                    or hashlib.sha256(claim["text"].encode()).hexdigest() != claim.get("sha256")
                ):
                    raise ValueError(f"invalid claim or digest: {slug}/{field}")
        external, warnings = resolve_reviews(
            entry.get("external_reviews", []), data.get("external_sources"), claims
        )
        records.append(
            MethodRecord(
                slug,
                entry["title"],
                entry["category"],
                entry["line"],
                tuple(aliases),
                tuple(linked),
                claims,
                sources,
                external,
                warnings,
                _english_translation(
                    entry.get("english_introduction"), claims["introduction"][0]["sha256"]
                ),
                _translated_claims(claims["scenarios"]),
                _translated_claims(claims["output"]),
            )
        )
    return tuple(records)
