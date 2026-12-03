"""Measure exact lookups and independently labeled scenarios on the deployed card index."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

from omm_agent_tools import knowledge
from omm_agent_tools.knowledge import SEARCH_MAX_LIMIT, KnowledgeLibrary

from .mmbench_data import canonical, sha256, write_json

ROOT = Path(__file__).resolve().parents[4]


def _scenario_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ranks = [row["rank"] for row in rows if row["rank"] is not None]
    return {
        "scenario_count": len(rows),
        "scenario_hits": len(ranks),
        "scenario_top1": ranks.count(1),
        "scenario_mrr_at_k": sum(1 / rank for rank in ranks) / len(rows),
    }


def evaluate(snapshot: Path, labels: Path, k: int) -> dict[str, Any]:
    if type(k) is not int or not 1 <= k <= SEARCH_MAX_LIMIT:
        raise ValueError(f"k must be between 1 and {SEARCH_MAX_LIMIT}")
    library_raw = snapshot.read_bytes()
    vault = KnowledgeLibrary.method_vault_path(snapshot)
    if vault is None:
        raise ValueError("Expected knowledge-library.json with adjacent method-cards.json")
    library = KnowledgeLibrary.from_payload(
        json.loads(library_raw), source=str(snapshot), method_vault=vault
    )
    vault_raw = vault.read_bytes()
    digest = sha256(vault_raw)
    if not library.method_vault_sha256 or digest != library.method_vault_sha256:
        raise ValueError(library.method_vault_issue or "Method vault changed during evaluation")
    methods = json.loads(vault_raw)["methods"]
    exact: list[dict[str, str | None]] = []
    aliases: list[dict[str, str | None]] = []
    for slug, record in methods.items():
        for card_kind in ("method", "pitfall"):
            ident = f"{card_kind}:{slug}"
            for rows, queries in ((exact, (record["title"], slug)), (aliases, record["aliases"])):
                for query in dict.fromkeys(queries):
                    top = library.search(query, kind=card_kind, limit=1)
                    rows.append(
                        {"query": query, "expected": ident, "top": top[0]["id"] if top else None}
                    )

    labels_raw = labels.read_bytes()
    cases = json.loads(labels_raw)
    if not isinstance(cases, list) or not cases:
        raise ValueError("Expected a nonempty scenario list")
    scenarios = []
    seen = set()
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError(f"Invalid scenario label: {case}")
        kind, query, expected = case.get("kind"), case.get("query"), case.get("expected")
        if (
            kind not in ("method", "pitfall")
            or not isinstance(query, str)
            or not query.strip()
            or not isinstance(expected, list)
            or not expected
            or any(not isinstance(s, str) or s not in methods for s in expected)
            or len(set(expected)) != len(expected)
            or (kind, query) in seen
        ):
            raise ValueError(f"Invalid scenario label: {case}")
        seen.add((kind, query))
        relevant = [f"{kind}:{slug}" for slug in expected]
        hits = library.search(query, kind=kind, limit=k)
        ids = [hit["id"] for hit in hits]
        rank = next((i for i, ident in enumerate(ids, 1) if ident in relevant), None)
        scenarios.append(
            {"query": query, "kind": kind, "expected": relevant, "top": ids, "rank": rank}
        )

    return {
        "knowledge_sha256": sha256(library_raw),
        "method_vault_sha256": digest,
        "retriever_module_sha256": sha256(Path(knowledge.__file__).read_bytes()),
        "scenario_labels_sha256": sha256(labels_raw),
        "k": k,
        "exact_cases": len(exact),
        "exact_top1": sum(r["expected"] == r["top"] for r in exact),
        "exact_misses": [r for r in exact if r["expected"] != r["top"]],
        "alias_cases": len(aliases),
        "alias_top1": sum(r["expected"] == r["top"] for r in aliases),
        "alias_misses": [r for r in aliases if r["expected"] != r["top"]],
        **_scenario_stats(scenarios),
        "scenarios": scenarios,
    }


def _report_cases(report: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    for key in (
        "knowledge_sha256",
        "scenario_labels_sha256",
        "method_vault_sha256",
        "retriever_module_sha256",
    ):
        if key == "retriever_module_sha256" and key not in report:
            continue  # Earlier E6 reports did not fingerprint the ranking module.
        if not isinstance(report.get(key), str) or not re.fullmatch(r"[a-f0-9]{64}", report[key]):
            raise ValueError(f"Invalid {key}")
    k, rows = report.get("k"), report.get("scenarios")
    if type(k) is not int or not 1 <= k <= SEARCH_MAX_LIMIT:
        raise ValueError("Invalid k")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Expected nonempty scenarios")
    cases = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid scenario")
        kind, query = row.get("kind"), row.get("query")
        if kind not in ("method", "pitfall") or not isinstance(query, str) or not query.strip():
            raise ValueError("Invalid scenario kind or query")
        for field in ("expected", "top"):
            ids = row.get(field)
            if (
                not isinstance(ids, list)
                or any(
                    not isinstance(i, str)
                    or not re.fullmatch(rf"{kind}:[a-z0-9]+(?:-[a-z0-9]+)*", i)
                    for i in ids
                )
                or len(ids) != len(set(ids))
            ):
                raise ValueError(f"Invalid {field} IDs for {query!r}")
        if not row["expected"] or len(row["top"]) > k:
            raise ValueError(f"Invalid expected IDs or top-{k} length for {query!r}")
        rank = next((i for i, ident in enumerate(row["top"], 1) if ident in row["expected"]), None)
        if (
            "rank" not in row
            or (row["rank"] is not None and type(row["rank"]) is not int)
            or row["rank"] != rank
        ):
            raise ValueError(f"Inconsistent rank for {query!r}")
        if (kind, query) in cases:
            raise ValueError(f"Duplicate scenario {(kind, query)!r}")
        cases[kind, query] = row
    rank_metrics = {"scenario_top1", "scenario_mrr_at_k"}
    # Historical E6 reports kept each rank but only published count and hits.
    legacy = "retriever_module_sha256" not in report and rank_metrics.isdisjoint(report)
    for name, actual in _scenario_stats(rows).items():
        if legacy and name in rank_metrics:
            continue
        value = report.get(name)
        if name == "scenario_mrr_at_k":
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not 0 <= value <= 1
                or not math.isclose(value, actual, rel_tol=1e-12)
            ):
                raise ValueError(f"Inconsistent {name}")
        elif type(value) is not int or value != actual:
            raise ValueError(f"Inconsistent {name}")
    for family in ("exact", "alias"):
        total, hits, misses = (report.get(f"{family}_{key}") for key in ("cases", "top1", "misses"))
        if (
            type(total) is not int
            or type(hits) is not int
            or not 0 <= hits <= total
            or not isinstance(misses, list)
            or len(misses) != total - hits
        ):
            raise ValueError(f"Inconsistent {family} lookup statistics")
    return cases


def _change(before: int | None, after: int | None) -> str:
    if after is None:
        return "still_missed" if before is None else "new_miss"
    if before is None:
        return "fixed_miss"
    if after != before:
        return "rank_drop" if after > before else "rank_gain"
    return "unchanged_hit"


def compare(before: Path, after: Path) -> dict[str, Any]:
    """Pair independently labeled scenarios; either the ranking code or the vault may change."""
    reports = []
    cases = []
    provenance = []
    for path in (before, after):
        raw = path.read_bytes()
        report = json.loads(raw)
        if not isinstance(report, dict):
            raise ValueError(f"Expected an E6 method retrieval report: {path}")
        cases.append(_report_cases(report))
        reports.append(report)
        provenance.append(
            {
                "report_sha256": sha256(raw),
                "method_vault_sha256": report["method_vault_sha256"],
                "retriever_module_sha256": report.get("retriever_module_sha256"),
                **_scenario_stats(report["scenarios"]),
            }
        )
    shared = {}
    for key in ("k", "knowledge_sha256", "scenario_labels_sha256"):
        if reports[0][key] != reports[1][key]:
            raise ValueError(f"Incompatible {key}")
        shared[key] = reports[0][key]
    left, right = cases
    if left.keys() != right.keys():
        raise ValueError("Incompatible scenario queries or kinds")
    counts = dict.fromkeys(
        ("new_miss", "fixed_miss", "rank_drop", "still_missed", "rank_gain", "unchanged_hit"), 0
    )
    findings = []
    for case_key, old in left.items():
        new = right[case_key]
        if old["expected"] != new["expected"]:
            raise ValueError(f"Incompatible expected IDs for {case_key!r}")
        change = _change(old["rank"], new["rank"])
        counts[change] += 1
        if change != "unchanged_hit":
            label = {name: old[name] for name in ("kind", "query", "expected")}
            findings.append(
                {
                    **label,
                    "case_sha256": sha256(canonical(label)),
                    "change": change,
                    "before": {"rank": old["rank"], "top": old["top"]},
                    "after": {"rank": new["rank"], "top": new["top"]},
                }
            )
    return {
        "schema": "openmathmodel/method-retrieval-comparison/v1",
        **shared,
        "before": provenance[0],
        "after": provenance[1],
        "counts": counts,
        "cases": findings,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    if sys.argv[1:2] == ["compare"]:
        parser.prog += " compare"
        parser.description = (
            "Compare E6 scenario reports and list retrieval regressions and repairs."
        )
        parser.add_argument("before", type=Path)
        parser.add_argument("after", type=Path)
        parser.add_argument("--out", type=Path, required=True)
        args = parser.parse_args(sys.argv[2:])
        if args.out.resolve() in {args.before.resolve(), args.after.resolve()}:
            parser.error("Output must be separate from the input reports")
        try:
            diff = compare(args.before, args.after)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        write_json(args.out, diff)
        print(", ".join(f"{key}: {count}" for key, count in diff["counts"].items()))
        return
    parser.epilog = "To compare saved reports, use: compare BEFORE AFTER --out FILE"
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
        f"Scenario top-{args.k}: {report['scenario_hits']}/{report['scenario_count']}. "
        f"MRR@{args.k}: {report['scenario_mrr_at_k']:.3f}."
    )


if __name__ == "__main__":
    main()
