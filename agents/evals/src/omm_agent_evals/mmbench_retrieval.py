"""Measure exact problem retrieval on independently identified MCM/ICM cases."""

from __future__ import annotations

import json
import re
from pathlib import Path

from omm_agent_tools.knowledge import SEARCH_MAX_LIMIT, KnowledgeLibrary

from .mmbench_data import Benchmark, sha256

COMAP_CODE = re.compile(r"(\d{4})\s+(?:MCM|ICM)\s+([A-Z])")


def evaluate_retrieval(bench: Benchmark, snapshot: Path, *, k: int = 5) -> dict:
    if not 1 <= k <= SEARCH_MAX_LIMIT:
        raise ValueError(f"k must be between 1 and {SEARCH_MAX_LIMIT}")
    raw = snapshot.read_bytes()
    data = json.loads(raw)
    problems, papers = data["problems"], data["papers"]
    if not isinstance(problems, list) or not problems or not isinstance(papers, list):
        raise ValueError("Expected a populated project knowledge-library snapshot")
    library = KnowledgeLibrary.from_payload(
        data, source=str(snapshot), method_vault=KnowledgeLibrary.method_vault_path(snapshot)
    )
    if library.method_vault_issue:
        raise ValueError(f"Invalid method vault for benchmark: {library.method_vault_issue}")
    truth = {}
    for card in problems:
        if card.get("competition") != "COMAP MCM/ICM":
            continue
        match = COMAP_CODE.fullmatch(card.get("code", ""))
        if match and str(card.get("year")) == match[1]:
            truth.setdefault(f"{match[1]}_{match[2]}", set()).add("problem:" + card["id"])
    rows = []
    linked, returned = 0, 0
    for case_id in bench.case_ids():
        case = bench.case(case_id)
        # Relevance comes from separate contest/year/letter metadata. Neither the card title
        # nor those identifiers are appended to the query.
        query = "\n".join(
            [case.fields["background"][:1000], case.fields["problem_requirement"][:1000]]
        )
        hits = library.search(query, kind="problem", limit=k)
        ids = [h["id"] for h in hits]
        relevant = truth.get(case_id, set())
        rank = next((i for i, ident in enumerate(ids, 1) if ident in relevant), None)
        linked += sum(bool(h.get("source_id") and h.get("source_url")) for h in hits)
        returned += len(hits)
        rows.append(
            {
                "case": case_id,
                "query_sha256": sha256(query.encode()),
                "expected": sorted(relevant),
                "top": ids,
                "first_relevant_rank": rank,
            }
        )
    covered = [r for r in rows if r["expected"]]
    successful = [r for r in covered if r["first_relevant_rank"] is not None]
    return {
        "benchmark_revision": bench.case(rows[0]["case"]).identity()["revision"],
        "snapshot_sha256": sha256(raw),
        "method_vault_sha256": library.method_vault_sha256 or None,
        "dataset_version": data.get("dataset_version"),
        "query": "background[:1000] + newline + problem_requirement[:1000]",
        "k": k,
        "case_count": len(rows),
        "covered": len(covered),
        "hits": len(successful),
        "hit_rate_on_covered": len(successful) / len(covered) if covered else None,
        "hit_rate_all_cases": len(successful) / len(rows),
        "mrr_at_k_on_covered": sum(1 / r["first_relevant_rank"] for r in successful) / len(covered)
        if covered
        else None,
        "results_with_source_id_and_url": linked,
        "result_count": returned,
        "cases": rows,
    }
