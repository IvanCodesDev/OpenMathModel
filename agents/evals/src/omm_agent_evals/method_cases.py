"""Review a failure from a frozen public method evaluation and publish its typed evidence."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any

from omm_agent_tools import knowledge
from omm_agent_tools.method_cases import SUITES, fingerprint, reviewed_cases

from .method_retrieval import ROOT, _report_cases
from .mmbench_data import receipt_lock, sha256, write_json

_VAULT = ROOT / "apps/web/src/data/method-cards.json"


def proposals(
    report: Path, suite: str, vault: Path = _VAULT
) -> tuple[dict[str, Any], dict[str, str]]:
    if suite not in SUITES:
        raise ValueError("Only repository public benchmark suites can produce reviewed cases")
    labels_raw = (ROOT / "datasets/samples" / f"{SUITES[suite]}.json").read_bytes()
    source = report.read_bytes()
    measured = json.loads(source)
    rows = _report_cases(measured)
    labels = json.loads(labels_raw)
    if measured["scenario_labels_sha256"] != sha256(labels_raw) or len(rows) != len(labels):
        raise ValueError("Public benchmark labels do not match this report")
    raw = vault.read_bytes()
    if measured["method_vault_sha256"] != sha256(raw):
        raise ValueError("Supply the exact method vault used for the evaluation with --vault")
    library_raw = vault.with_name("knowledge-library.json").read_bytes()
    if sha256(library_raw) != measured["knowledge_sha256"] or sha256(
        Path(knowledge.__file__).read_bytes()
    ) != measured.get("retriever_module_sha256"):
        raise ValueError("Re-run in the checkout and knowledge snapshot recorded in the report")
    library = knowledge.KnowledgeLibrary.from_payload(json.loads(library_raw), method_vault=vault)
    if library.method_vault_sha256 != measured["method_vault_sha256"]:
        raise ValueError("Method vault changed during case verification")
    introductions = {
        slug: m["claims"]["introduction"][0]["sha256"]
        for slug, m in json.loads(raw)["methods"].items()
    }
    candidates = {}
    for index, label in enumerate(labels, 1):
        kind = label["kind"]
        row = rows.get((kind, label["query"]))
        if row is None or row["expected"] != [f"{kind}:{slug}" for slug in label["expected"]]:
            raise ValueError("Report does not reproduce the registered public case labels")
        hits = library.search(label["query"], kind=kind, limit=measured["k"])
        if row["top"] != [hit["id"] for hit in hits]:
            raise ValueError("Recorded ranking does not reproduce on the registered query")
        if row["rank"] is not None:
            continue
        for method in label["expected"]:
            item = {
                "type": "retrieval_miss",
                "suite": suite,
                "case_number": index,
                "kind": kind,
                "method": method,
                "introduction_sha256": introductions[method],
                "case_sha256": fingerprint(label),
                "labels_sha256": sha256(labels_raw),
                "report_sha256": sha256(source),
                "method_vault_sha256": sha256(raw),
                "retriever_module_sha256": measured.get("retriever_module_sha256"),
                "knowledge_sha256": measured["knowledge_sha256"],
                "k": measured["k"],
                "returned": row["top"],
            }
            candidates[fingerprint(item)] = item
    catalog = {"version": 1, "cases": candidates}
    reviewed_cases(catalog, introductions)
    return catalog, introductions


def publish(
    report: Path, suite: str, review: Path, approved: str, target: Path, vault: Path
) -> None:
    expected, introductions = proposals(report, suite, vault)
    submitted = reviewed_cases(json.loads(review.read_bytes()), introductions)
    if approved not in submitted or submitted[approved] != expected["cases"].get(approved):
        raise ValueError("Selected review does not match the checked public evidence")
    lock = (
        Path(tempfile.gettempdir()) / f"omm-method-cases-{fingerprint(str(target.resolve()))}.lock"
    )
    with receipt_lock(lock):
        old = (
            reviewed_cases(json.loads(target.read_bytes()), introductions)
            if target.exists()
            else {}
        )
        old[approved] = submitted[approved]
        write_json(target, {"version": 1, "cases": dict(sorted(old.items()))})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("propose", "publish"):
        command = commands.add_parser(action)
        command.add_argument("--report", type=Path, required=True)
        command.add_argument("--suite", choices=sorted(SUITES), required=True)
        command.add_argument("--vault", type=Path, default=_VAULT)
        command.add_argument("--out", type=Path, required=True)
        if action == "publish":
            command.add_argument("--review", type=Path, required=True)
            command.add_argument("--id", required=True)
    args = parser.parse_args()
    try:
        if args.action == "propose":
            if args.out.name == "method-cases.json":
                raise ValueError(
                    "Write candidates to a review file; publish selects an approved record"
                )
            candidates, _ = proposals(args.report, args.suite, args.vault)
            write_json(args.out, candidates)
            print(f"{len(candidates['cases'])} review candidates")
        else:
            publish(args.report, args.suite, args.review, args.id, args.out, args.vault)
            print(f"Published {args.id}")
    except (KeyError, TypeError, ValueError, OSError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
