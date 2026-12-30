"""Probe the packaged interpreter, production data and a real isolated child computation."""

import hashlib
import json
import platform
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace


def check(condition: bool, detail: str) -> None:
    if not condition:
        raise SystemExit(f"Runtime check failed: {detail}")


def check_knowledge(code: Path) -> dict:
    from omm_agent_tools.knowledge import load_knowledge_library
    from omm_api.conversation_agent import prepare_reply
    from omm_api.desktop_paper_catalog import validate_snapshot
    from omm_api.desktop_papers import paper_index
    from omm_api.knowledge_citations import KnowledgeCitations

    data = code / "apps/web/src/data"
    library = load_knowledge_library()
    stats = library.stats
    check(
        stats["available"] and Path(stats["source"]) == data / "knowledge-library.json",
        "knowledge snapshot must resolve inside this installation",
    )
    check(
        not stats["method_vault_issue"] and not stats["method_cases_issue"], "invalid method cards"
    )
    check((data / "method-cases.json").is_file(), "missing reviewed cases")
    snapshot = json.loads((data / "knowledge-library.json").read_bytes())
    validate_snapshot(snapshot)
    originals = [
        row for row in snapshot["papers"] if row.get("source_file_bytes")
        and (row.get("source_sha256") or row.get("source_git_blob_sha"))
    ]
    check(len(paper_index()) == len(originals) > 0, "incomplete local paper routes")
    for kind in ("problem", "paper"):
        records = snapshot[kind + "s"]
        check(len(records) == stats[kind + "s"] > 0, f"incomplete {kind} index")
        for record in records:
            key = f"{kind}:{record['id']}"
            card = library.read(key)
            check(
                card and card["source_id"] and card["source_url"] and card["record_sha256"],
                f"missing provenance for {key}",
            )
            if kind == "paper":
                if not record.get("title"):
                    check(
                        card.get("title_is_fallback"), f"missing title presented as original: {key}"
                    )
                if record.get("access_scope") == "metadata_only":
                    check(card["evidence_scope"] == "paper_metadata", f"overstated access: {key}")
                continue
            # A complete competition code must not pull in a different letter or year.
            if code := record.get("code"):
                for query in (code, code.replace(" ", "  "), code.replace(" ", "") + "题"):
                    hits = library.search(query)
                    check(hits and hits[0]["id"] == key, f"unresolved competition code: {key}")
                    check(
                        all(h.get("problem_id") == key for h in hits[1:]), f"unrelated paper: {key}"
                    )

    methods = json.loads((data / "method-cards.json").read_bytes())["methods"]
    check(stats["methods"] == stats["pitfalls"] == len(methods) > 0, "incomplete method index")
    for slug in methods:
        method = library.read(f"method:{slug}")
        pitfall = library.read(f"pitfall:{slug}")
        check(
            method
            and pitfall
            and method["related_card"] == pitfall["id"]
            and pitfall["related_card"] == method["id"]
            and method["source_sha256"]
            and method["source_sha256"] == pitfall["source_sha256"],
            f"invalid guide references: {slug}",
        )
    hits = library.search("最短路径", kind="method", limit=1)
    check(hits and hits[0]["id"] == "method:shortest-path", "method search")
    linked = library.read(hits[0]["related_card"])
    check(linked and linked["kind"] == "pitfall" and linked["sections"]["avoid"], "pitfall lookup")
    # Use the same conversation adapter as the app, but no network or model.
    steps = iter(
        [
            ("knowledge_search", "最短路径"),
            ("knowledge_read", hits[0]["id"]),
            ("knowledge_read", linked["id"]),
        ]
    )

    def choose(_messages):
        tool, argument = next(steps)
        return json.dumps({"tool": tool, "argument": argument})

    question = "最短路径方法的适用条件"
    messages = [{"role": "system", "content": ""}, {"role": "user", "content": question}]
    citations = KnowledgeCitations()
    events = list(prepare_reply(messages, None, choose, [], question=question, citations=citations))
    trace = events[-1]["agent_trace"]
    check(len(trace) == 3 and linked["id"] in trace[-1]["detail"], "offline knowledge trace")
    check(linked["source_sha256"] in messages[-1]["content"], "missing citation digest")
    # Reject a fabricated link even when split across SSE chunks. The second
    # successful read should be retained despite its omission in the reply.
    chunks = [
        {"type": "delta", "text": "[method:shortest-path] [paper:un"},
        {"type": "delta", "text": "observed](https://invalid.test)"},
        {"type": "done"},
    ]
    checked = list(citations.stream(iter(chunks)))
    answer = "".join(e["text"] for e in checked if e["type"] == "delta")
    audit = checked[-2]["knowledge_citations"]
    check("invalid.test" not in answer and linked["id"] in answer, "citation repair")
    check(audit["corrections"] == {"unobserved": 1} and audit["complete"], "citation audit")
    check({c["id"] for c in audit["sources"]} == {hits[0]["id"], linked["id"]}, "unread source")
    check_cited_claims()
    return {k: stats[k] for k in ("dataset_version", "problems", "papers", "methods", "pitfalls")}


def check_cited_claims() -> None:
    from omm_agent_skills.paper_audit import audit_citations
    from omm_api.knowledge_citations import KnowledgeCitations

    excerpt = "准确率为 92%。召回率提高了 3 个百分点。"
    citations = KnowledgeCitations()
    citations.record(
        {"id": "paper:probe", "evidence_scope": "paper_summary", "excerpt": excerpt},
        read=True,
    )
    reply, meta = citations.check(
        "准确率为 0.92 [paper:probe]。召回率提高了 3% [paper:probe]。"
    )
    audit = meta["knowledge_citations"]
    check("0.92" in reply and "3%" not in reply, "citation units")
    check(audit["corrections"] == {"citation_value": 1}, "citation correction provenance")
    check(excerpt not in str(audit), "private excerpt in chat metadata")
    findings = audit_citations(
        [{"heading": "方法", "content": "准确率为 92% [1]。准确率为 99% [2]。"}],
        "", {"1", "2"}, excerpts={"1": excerpt, "2": "准确率为 80%。"},
    )
    check(len(findings) == 1 and findings[0]["numbers"] == ["[2]"], "paper citation grounding")
    findings = audit_citations(
        [], "文献[1]指出，该方法可以用于有向图。该方法不能用于有向图[1]。",
        {"1"}, excerpts={"1": "该方法仅适用于无向图，不能用于有向图。"},
    )
    check(len(findings) == 1 and "适用性" in findings[0]["detail"], "citation polarity")


def check_stage_versions() -> None:
    from datetime import UTC, datetime

    from omm_api.evidence_recovery import output_hash
    from omm_api.orm import StageOutputRow
    from omm_api.version_queries import version_reply
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    engine = create_engine("sqlite://")
    StageOutputRow.__table__.create(engine)
    with Session(engine) as db:
        for version, score in enumerate((0.8, 0.9), 1):
            data = {"lane_outputs": {"q1": {"metrics": {"accuracy": score}}}}
            db.add(StageOutputRow(
                id=str(version), run_id="run_probe", node="EXPERIMENTING",
                version=version, schema_id="experimenting.outputs.v1",
                content_hash=output_hash(data), content=data, created_at=datetime.now(UTC),
                status="current" if version == 2 else "superseded",
            ))
        reply = version_reply(db, "run_probe", "对比实验最近两版，子问题 q1") or ""
        check("accuracy" in reply and "差值 0.1" in reply, "version comparison")
        check(version_reply(db, "run_probe", "重做实验") is None, "control routing")
        db.get(StageOutputRow, "1").content_hash = "0" * 64
        reply = version_reply(db, "run_probe", "对比实验 v1 和 v2") or ""
        check("摘要" in reply and "accuracy" not in reply, "version integrity")
    engine.dispose()


def check_annotations() -> None:
    """Check the packaged API against an isolated desktop database, without a model."""
    from datetime import UTC, datetime

    from omm_api.annotation_queries import annotation_command, annotation_reply
    from omm_api.db import Database
    from omm_api.evidence_recovery import output_hash
    from omm_api.orm import ProjectRow, StageOutputRow, TaskRunRow
    from omm_api.stage_annotations import list_annotations

    database = Database("sqlite://")
    database.create_all()
    now = datetime.now(UTC)
    with database.session_factory.begin() as db:
        db.add(ProjectRow(id="p", owner="owner", name="probe", created_at=now, updated_at=now))
        db.add(TaskRunRow(id="run_probe", project_id="p", goal="probe", workflow_version="v1",
                          status="completed", created_at=now, updated_at=now))
        data = {"metrics": {"error": 0.1}}
        db.add(StageOutputRow(
            id="probe", run_id="run_probe", node="EXPERIMENTING", version=1,
            schema_id="experimenting.outputs.v1", content_hash=output_hash(data),
            content=data, created_at=now, status="current",
        ))
    with database.session_factory.begin() as db:
        command = annotation_command("批注 实验 v1 /metrics/error：复查单位")
        for _ in range(2):
            reply = annotation_reply(db, "owner", "run_probe", command)
            check("已保存" in reply, "annotation save")
    with database.session_factory() as db:
        items = list_annotations(db, "owner").items
        check(len(items) == 1 and items[0].path == "/metrics/error", "annotation retry")
        check(not list_annotations(db, "other").items, "annotation isolation")
    database.dispose()


def check_templates() -> int:
    """Exercise shipped method cards, file exchange and a full-table check offline."""
    from omm_api.db import Database
    from omm_api.method_templates import (
        BUILTINS,
        export_template,
        get_template,
        import_template,
        list_templates,
        remove_template,
        save_template,
    )
    from omm_api.models import User
    from omm_api.template_rules import TableBinding, inspect_input

    database = Database("sqlite://")
    database.create_all()
    try:
        with database.session_factory.begin() as db:
            owner = "probe"
            db.add(User(id=owner, email="probe@example.invalid", name=owner, password_hash="!"))
            db.flush()
            page = list_templates(db, owner, offset=0, limit=100)
            check({item.id for item in page.items} == set(BUILTINS), "missing built-in templates")
            for item in page.items:
                template = get_template(db, owner, item.id)
                check(template.guide is not None, "missing method guide")
                restored = import_template(db, owner, export_template(template))
                check(restored == template, "method template round trip")
            rule = BUILTINS["linear-regression"].model_copy(update={"name": "离线模板核对"})
            personal = save_template(db, owner, rule)
            data = export_template(personal)
            remove_template(db, owner, personal.id)
            restored = import_template(db, owner, data)
            check(restored == personal, "personal template restore")
            binding = TableBinding(artifact_id="a", columns={"x": "x", "y": "y"})
            source = b"x,y\n1,2\n2,4\n3,6\n"
            result = inspect_input(restored.definition, binding, source, "sample.csv")
            check(result.status == "matched" and result.rows == 3, "template input")
            result = inspect_input(restored.definition, binding, source + b"4,?\n", "sample.csv")
            check(result.status == "mismatch" and result.columns[1].invalid == 1, "last record")
            return page.total
    finally:
        database.dispose()


def check_panel() -> str:
    from omm_agent_core.graph import GraphScheduler, modeling_v2
    from omm_agent_core.review_patch import PIN, approval, pin_inputs
    from omm_agent_skills.review_panel import panel_enabled, select_specialist

    scheduler = GraphScheduler(modeling_v2())
    patch = approval()
    check(not panel_enabled(pin_inputs({PIN: patch}, scheduler, "")), "client review override")
    check(panel_enabled(pin_inputs({}, scheduler, patch["sha256"])), "review policy pin")
    check(select_specialist("experiment_review", {}, {}) is None, "unnecessary specialist")
    selected = select_specialist("robustness_review", {"checks_failed": 1}, {})
    check(selected == ("sensitivity", "failed_checks"), "missing robustness review")
    return patch["sha256"]


def check_study() -> int:
    from omm_agent_skills.experiment_study import study_plan, study_source, verify_study

    plan = study_plan({
        "metric": "mae", "direction": "min", "grid": {"gain": [0.5, 1, 2], "bias": [0]},
        "seeds": [11, 42], "ablations": ["trend"],
        "sensitivity": {"gain": [-0.1, 0.1], "bias": [-1]},
        "interactions": [["gain", "bias"]],
        "distribution_shifts": {"more_high": {"low": 0.1, "high": 0.9}},
    })
    program = """
def omm_evaluate(params, disabled, seed):
    import random
    x = list(range(1, 11))
    rng = random.Random(seed)
    validation = rng.sample(x[:5], 1) + rng.sample(x[5:], 2)
    training = [t for t in x if t not in validation]
    slope = sum(t * (2*t) for t in training) / sum(t*t for t in training)
    gain = 0 if disabled == 'trend' else params['gain']
    losses = [abs(gain*slope*t + params["bias"] - 2*t) for t in validation]
    groups = {"low": [1, losses[0]], "high": [2, sum(losses[1:])/2]}
    return sum(losses)/3, str(validation), groups

def omm_finalize(params):
    return {'holdout_mae': abs(params['gain']*22+params['bias']-22)}
"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        script = root / "experiment.py"
        script.write_text(study_source(program, plan), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(script)], cwd=root,
            capture_output=True, timeout=30, check=True, encoding="utf-8",
        )
        ledger = root / "results_study.json"
        ref = SimpleNamespace(artifact_id="ledger", sha256=hashlib.sha256(ledger.read_bytes()).hexdigest())
        evidence = SimpleNamespace(
            last_run=SimpleNamespace(artifacts=[ref], artifact_paths={"ledger": ledger.name}),
            files=[p.name for p in root.iterdir()],
            read_text=lambda name: (root / name).read_text(encoding="utf-8"),
            metrics=json.loads(result.stdout.removeprefix("OMM_METRICS_JSON:")),
        )
        ok, detail = verify_study(plan, evidence)
        check(ok, detail)
        study = evidence.metrics["experiment_study"]
        check(study["selected_params"] == {"gain": 1, "bias": 0}, "study selection")
        check(study["ablations"]["trend"]["degradation"] > 0, "study ablation")
        check(all(x["degradation"] > 0 for x in study["sensitivity"]["gain"]), "sensitivity")
        check(study["evaluations"] == 18 and evidence.metrics["holdout_mae"] == 0, "pairing")
        check(study["interactions"][1]["interaction"] < 0, "paired interaction")
        check(study["distribution_shifts"]["more_high"]["mean"] == 0, "group weighting")
        return study["evaluations"]


def check_desktop_research() -> None:
    # Use the sidecar's startup order and isolated settings, without contacting a provider.
    probe = """
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from omm_api.desktop_host import _environment
_environment()
from omm_api.desktop_workspace import workspace_settings
from omm_agent_tools.web_research import PublicWeb, research_request
with TemporaryDirectory() as tmp:
    settings = workspace_settings(Path(tmp), bytes(32))
    assert settings.web_research_enabled and PublicWeb.from_environment().enabled
    web = PublicWeb(settings.web_research_enabled)
    with patch("omm_agent_tools.web_research._search", return_value=[]) as search:
        for choice in (False, None):
            assert research_request("https://example.org/", choice) is None
            assert web.research("https://example.org/", selected=choice) is None
        assert web.research("do not browse", selected=True) is None
        search.assert_not_called()
        web.research("math modeling competition", selected=True)
        search.assert_called_once()
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", probe], check=True, timeout=60)


def main() -> None:
    target = Path(sys.argv[1]).resolve()
    check(sys.flags.isolated and sys.flags.no_user_site, "Python isolation is disabled")
    check(platform.python_version() == sys.argv[2], "unexpected Python version")
    check(Path(sys.prefix).resolve() == target == Path(sys.base_prefix).resolve(), "prefix")
    for entry in sys.path:
        check(Path(entry).resolve().is_relative_to(target), f"external site directory: {entry}")

    import certifi
    import openpyxl
    import pypdfium2
    import uvicorn
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from omm_agent_skills.prompt_registry import load_default_registry
    from omm_agent_tools.runners import PYTHON_SPEC
    from omm_api.desktop_host import main as desktop_main
    from omm_api.desktop_sync import execute
    from omm_api.desktop_workspace import open_workspace
    from omm_api.main import create_app

    check(all(map(callable, (desktop_main, execute, open_workspace))), "desktop entry points")
    check(callable(create_app) and callable(uvicorn.run), "API")
    check(Path(certifi.where()).resolve().is_relative_to(target), "SSL roots")
    check(len(AESGCM.generate_key(bit_length=256)) == 32, "AES-GCM")
    check(openpyxl.Workbook().active is not None and bool(pypdfium2.PdfDocument), "documents")
    with sqlite3.connect(":memory:") as db:
        check(db.execute("select 1").fetchone() == (1,), "SQLite")
    code = target / "omm"
    check((code / "apps/web/dist/paper-print.js").stat().st_size > 0, "print renderer")
    check((code / "packages/contracts/schemas/v1/plan-proposal.schema.json").is_file(), "schemas")
    prompts = load_default_registry().ids()
    check(bool(prompts), "prompt registry")
    knowledge = check_knowledge(code)
    check_desktop_research()
    check_stage_versions()
    check_annotations()
    check(PYTHON_SPEC.executables == (sys.executable,), "sandbox interpreter")
    child = """
import io
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import pandas as pd
from sklearn.linear_model import LinearRegression
table = pd.read_csv(io.StringIO('x,y\\n1,2\\n2,4\\n3,6\\n'))
model = LinearRegression().fit(table[['x']], table.y)
if abs(model.coef_[0] - 2) > 1e-9:
    raise SystemExit('Regression failed')
buf = io.BytesIO()
plt.plot(table.x, table.y)
plt.savefig(buf, format='png')
if not buf.getvalue().startswith(b'\\x89PNG'):
    raise SystemExit('Plot failed')
"""
    subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", child], timeout=90, check=True)
    print(
        json.dumps(
            {
                "status": "passed",
                "python": platform.python_version(),
                "prompts": len(prompts),
                "knowledge": knowledge,
                "method_templates": check_templates(),
                "review_proposal_sha256": check_panel(),
                "study_evaluations": check_study(),
                "science": "csv,regression,png",
            }
        )
    )


if __name__ == "__main__":
    main()
