"""Measure exact lookups and independently labeled scenarios on the deployed card index."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

from omm_agent_tools.knowledge import SEARCH_MAX_LIMIT, KnowledgeLibrary

from .mmbench_data import write_json

ROOT = Path(__file__).resolve().parents[4]


def evaluate(snapshot: Path, labels: Path, k: int) -> dict[str, Any]:
    if not 1 <= k <= SEARCH_MAX_LIMIT:
        raise ValueError(f"k must be between 1 and {SEARCH_MAX_LIMIT}")
    library_raw = snapshot.read_bytes()
    vault = KnowledgeLibrary.method_vault_path(snapshot)
    if vault is None:
        raise ValueError("Expected knowledge-library.json with adjacent method-cards.json")
    library = KnowledgeLibrary.from_payload(
        json.loads(library_raw), source=str(snapshot), method_vault=vault
    )
    vault_raw = vault.read_bytes()
    digest = hashlib.sha256(vault_raw).hexdigest()
    if not library.method_vault_sha256 or digest != library.method_vault_sha256:
        raise ValueError(library.method_vault_issue or "Method vault changed during evaluation")
    methods = json.loads(vault_raw)["methods"]
    exact: list[dict[str, str | None]] = []
    aliases: list[dict[str, str | None]] = []
    for slug, record in methods.items():
        for kind in ("method", "pitfall"):
            ident = f"{kind}:{slug}"
            for rows, queries in ((exact, (record["title"], slug)), (aliases, record["aliases"])):
                for query in dict.fromkeys(queries):
                    top = library.search(query, kind=kind, limit=1)
                    rows.append(
                        {"query": query, "expected": ident, "top": top[0]["id"] if top else None}
                    )

    labels_raw = labels.read_bytes()
    cases = json.loads(labels_raw)
    if not isinstance(cases, list) or not cases:
        raise ValueError("Expected a nonempty scenario list")
    scenarios = []
    for case in cases:
        kind, query, expected = case["kind"], case["query"], case["expected"]
        if (
            kind not in ("method", "pitfall")
            or not isinstance(query, str)
            or not query.strip()
            or not isinstance(expected, list)
            or not expected
            or any(s not in methods for s in expected)
        ):
            raise ValueError(f"Invalid scenario label: {case}")
        relevant = [f"{kind}:{slug}" for slug in expected]
        hits = library.search(query, kind=kind, limit=k)
        ids = [hit["id"] for hit in hits]
        rank = next((i for i, ident in enumerate(ids, 1) if ident in relevant), None)
        scenarios.append(
            {"query": query, "kind": kind, "expected": relevant, "top": ids, "rank": rank}
        )

    return {
        "knowledge_sha256": hashlib.sha256(library_raw).hexdigest(),
        "method_vault_sha256": digest,
        "scenario_labels_sha256": hashlib.sha256(labels_raw).hexdigest(),
        "k": k,
        "exact_cases": len(exact),
        "exact_top1": sum(r["expected"] == r["top"] for r in exact),
        "exact_misses": [r for r in exact if r["expected"] != r["top"]],
        "alias_cases": len(aliases),
        "alias_top1": sum(r["expected"] == r["top"] for r in aliases),
        "alias_misses": [r for r in aliases if r["expected"] != r["top"]],
        "scenario_count": len(scenarios),
        "scenario_hits": sum(r["rank"] is not None for r in scenarios),
        "scenarios": scenarios,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--snapshot", type=Path, default=ROOT / "apps/web/src/data/knowledge-library.json"
    )
    parser.add_argument(
        "--labels", type=Path, default=ROOT / "datasets/samples/method-retrieval.json"
    )
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = evaluate(args.snapshot, args.labels, args.k)
    write_json(args.out, report)
    print(
        f"Exact top-1: {report['exact_top1']}/{report['exact_cases']}. "
        f"Scenario top-{args.k}: {report['scenario_hits']}/{report['scenario_count']}."
    )


if __name__ == "__main__":
    main()
