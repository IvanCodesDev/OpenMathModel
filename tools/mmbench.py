"""Run the H8 MM-Bench evaluation from pinned inputs to a paired report."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from omm_agent_evals.mmbench_data import Benchmark, atomic_write, sha256, write_json
from omm_agent_evals.mmbench_scores import (
    compare,
    evaluate,
    markdown,
    prompts,
    public_solution,
    read_solution,
    save_solution,
)
from omm_agent_evals.mmbench_tasks import prepare, submission_issues, submit

ROOT = Path(__file__).resolve().parents[1]

# llama.cpp can enforce the published answer tags while the judge supplies both
# unrestricted explanations and both scores. Bind this setting to both receipts.
_JUDGE_TAG_GRAMMAR = r'''root ::= criterion "\n" criterion
criterion ::= "<reason>" [^<]+ "</reason>\n<score>" ("10" | [1-9]) "</score>"
'''


def endpoint(url: str) -> str:
    parts = urlsplit(url)
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Use a server URL without credentials, query or fragment")
    if parts.scheme != "https" and not (
        parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ValueError("Use HTTPS or a local loopback HTTP endpoint")
    return url.rstrip("/")


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--cache",
        type=Path,
        default=ROOT / "datasets/raw/mmbench",
        help="Verified upstream content cache",
    )
    p.add_argument("--offline", action="store_true", help="Read only cached upstream files")
    commands = p.add_subparsers(dest="command", required=True)
    retrieval = commands.add_parser(
        "retrieval", help="Measure exact problem retrieval in a product snapshot"
    )
    retrieval.add_argument(
        "--snapshot", type=Path, default=ROOT / "apps/web/src/data/knowledge-library.json"
    )
    retrieval.add_argument("--k", type=int, default=5)
    retrieval.add_argument("--out", type=Path, required=True)
    inventory = commands.add_parser(
        "inventory", help="Check all published problem statements and attachment declarations"
    )
    inventory.add_argument("--out", type=Path, required=True)
    inventory.add_argument(
        "--verify-inputs", action="store_true", help="Verify all supported case attachments"
    )
    for name in ("prepare", "baseline", "submit", "export", "progress", "prompts", "judge"):
        cmd = commands.add_parser(name)
        cmd.add_argument("case", help="Official case ID, for example 2024_C")
        if name in ("prepare", "baseline", "export", "progress", "prompts"):
            cmd.add_argument("--out", type=Path, required=True)
        if name in ("prompts", "judge"):
            cmd.add_argument("--solution", type=Path, required=True)
        if name == "submit":
            cmd.add_argument("--prepared", type=Path, required=True)
            cmd.add_argument("--project", required=True)
            cmd.add_argument("--api", required=True, help="OpenMathModel server origin")
            cmd.add_argument(
                "--state", type=Path, required=True, help="Reusable local submission receipt"
            )
            cmd.add_argument("--max-model-calls", type=int, default=None)
        if name in ("export", "progress"):
            cmd.add_argument("--run", required=True)
        if name == "judge":
            cmd.add_argument(
                "--url", required=True, help="OpenAI-compatible judge endpoint including /v1"
            )
            cmd.add_argument("--model", default="gpt-4o")
            cmd.add_argument(
                "--llama-score-tags", action="store_true",
                help="Constrain llama.cpp output to the two published reason/score pairs",
            )
    report = commands.add_parser(
        "compare", help="Compare two batches under identical judging conditions"
    )
    report.add_argument("--candidate", type=Path, required=True)
    report.add_argument("--baseline", type=Path, required=True)
    report.add_argument("--case", action="append", dest="cases")
    report.add_argument("--require-complete", action="store_true")
    report.add_argument("--out", type=Path, required=True)
    return p


def export_run(args, case):
    from mmbench_run_export import export_solution, run_progress
    from omm_api.blobstore import LocalContentStore
    from omm_api.config import get_settings
    from omm_api.db import Database
    from sqlalchemy import text

    cfg = get_settings()
    db = Database(cfg.database_url)
    try:
        with db.session_factory() as session:
            if db.engine.dialect.name == "postgresql":
                session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            elif db.engine.dialect.name == "sqlite":
                session.execute(text("BEGIN"))
            blobs = LocalContentStore(cfg.artifacts_dir)
            if args.command == "progress":
                report = run_progress(session, blobs, args.run, case)
                write_json(args.out, report)
                return report
            solution, evidence = export_solution(session, blobs, args.run, case)
        return save_solution(case, args.out, solution, evidence)
    finally:
        db.dispose()


def judge_solution(args, bench, case):
    url = endpoint(args.url)
    key = os.getenv("OMM_BENCH_JUDGE_KEY")
    model = args.model.strip()
    if not model:
        raise ValueError("An explicit judge model is required")
    conditions = {
        "provider": url,
        "model": model,
        "temperature": 0.7,
        "top_p": 0.9,
        "max_tokens": 4000,
        "rubric_git_blob": bench.files["MMBench/evaluation/prompts.py"].blob,
    }
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    generation = {}
    if args.llama_score_tags:
        generation["grammar"] = _JUDGE_TAG_GRAMMAR
        conditions["score_grammar_sha256"] = sha256(_JUDGE_TAG_GRAMMAR.encode())
    with httpx.Client(timeout=180, headers=headers) as client:

        def complete(prompt):
            response = client.post(
                url + "/chat/completions",
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.7,
                    "top_p": 0.9,
                    "max_tokens": 4000,
                    "n": 1,
                    **generation,
                },
            )
            response.raise_for_status()
            data = response.json()
            choices = data.get("choices") or []
            if len(choices) != 1 or choices[0].get("finish_reason") != "stop":
                raise ValueError(
                    "Incomplete judge response; resume the evaluation after resolving the issue"
                )
            raw = choices[0]["message"]["content"]
            if not isinstance(raw, str) or not isinstance(data.get("model"), str):
                raise ValueError("Judge response lacks text or resolved model identity")
            return raw, data["model"], data.get("usage") or {}

        evaluate(bench, case, args.solution, conditions, complete)
    return {"case": case.id, "judgment": str(args.solution / "judgment.json")}


def main(argv=None) -> int:
    p = parser()
    args = p.parse_args(argv)
    try:
        bench = Benchmark(args.cache, offline=args.offline)
        if args.command == "retrieval":
            from omm_agent_evals.mmbench_retrieval import evaluate_retrieval

            report = evaluate_retrieval(bench, args.snapshot, k=args.k)
            write_json(args.out, report)
            print(f"{report['hits']} hits in {report['covered']} covered cases at k={args.k}")
            return 0
        if args.command == "inventory":
            result = bench.inventory()
            for row in result["cases"]:
                case = bench.case(row["case_id"])
                row["submission_issues"] = submission_issues(case)
                if args.verify_inputs and not row["submission_issues"]:
                    row["verified_inputs"] = {
                        case.data_name(file): sha256(bench.read(file)) for file in case.attachments
                    }
            write_json(args.out, result)
            ready = sum(not row["submission_issues"] for row in result["cases"])
            print(f"{len(result['cases'])} cases; {ready} meet submission requirements")
            return 0
        if args.command == "compare":
            report = compare(
                bench,
                args.candidate,
                args.baseline,
                args.cases or bench.case_ids(),
                require_complete=args.require_complete,
            )
            write_json(args.out / "comparison.json", report)
            atomic_write(args.out / "comparison.md", markdown(report).encode())
            print(f"{report['paired']}/{report['expected']} paired cases")
            return 0
        case = bench.case(args.case)
        if args.command == "prepare":
            result = prepare(bench, case, args.out)
            print(f"{case.id}: {len(result['attachments'])} attached files")
        elif args.command == "baseline":
            public_solution(bench, case, args.out)
            print(args.out / "solution.json")
        elif args.command == "submit":
            from omm_api.config import SESSION_COOKIE_NAME

            token = os.environ.get("OMM_BENCH_SESSION")
            if not token:
                raise ValueError(
                    "Set OMM_BENCH_SESSION to the session token of the selected project owner"
                )
            with httpx.Client(
                base_url=endpoint(args.api), cookies={SESSION_COOKIE_NAME: token}, timeout=90
            ) as client:
                print(
                    submit(
                        client,
                        args.project,
                        case,
                        args.prepared,
                        args.state,
                        max_model_calls=args.max_model_calls,
                    )
                )
        elif args.command == "export":
            print(export_run(args, case)["solution_sha256"])
        elif args.command == "progress":
            report = export_run(args, case)
            print(f"{report['status']}: {len(report['stages'])} adopted stages")
        elif args.command == "prompts":
            solution, _ = read_solution(case, args.solution, bench=bench)
            write_json(args.out, prompts(bench, solution))
            print(args.out)
        else:
            print(json.dumps(judge_solution(args, bench, case), ensure_ascii=False))
    except (ValueError, KeyError, OSError, httpx.HTTPError) as exc:
        print(f"MMBENCH_ERROR {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
