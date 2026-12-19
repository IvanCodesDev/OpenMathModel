"""Isolated subquestion inputs and deterministic experiment/validation stage joins."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from urllib.parse import quote

from .models import ArtifactRef, StepRun, StepStatus, TaskRunSnapshot
from .nodes import NodeContext, NodeResult
from .states import TaskState

LANE_TABLE_SUFFIXES = (".csv", ".tsv", ".json", ".xlsx")


def _review_evidence(review: dict[str, Any]) -> str:
    rerun = review.get("rerun") or {}
    if review.get("stalemate") or review.get("blockers") or review.get("verdict") == "reject":
        decision = "仍有审查问题待处理"
    elif review.get("executed") is True and review.get("verdict") == "accept":
        decision = "独立审稿通过"
    else:
        decision = "缺少独立审稿结论"
    if rerun.get("executed") is True and isinstance(rerun.get("consistent"), bool):
        return decision + ("，复跑一致" if rerun["consistent"] else "，复跑未通过一致性核对")
    return decision + "，缺少复跑一致性结论"


def _dependency_result(out: dict[str, Any], state: TaskState) -> dict[str, Any]:
    report = out if state is TaskState.EXPERIMENTING else out.get("robustness") or {}
    review = report.get("review") or {}
    material = {k: out[k] for k in ("metrics", "experiment_summary", "validation_summary") if k in out}
    material["review_evidence"] = _review_evidence(review)
    if review.get("verdict") == "accept" and not (review.get("stalemate") or review.get("blockers")):
        return material
    issues = []
    for group, field in (("findings", "issue"), ("static_findings", "detail")):
        for item in review.get(group) or []:
            if isinstance(item, dict) and item.get("severity") in ("major", "blocker") and item.get(field):
                issues.append({"location": str(item.get("location") or "")[:80], "issue": str(item[field])[:200]})
                if len(issues) == 3:
                    material["review_issues"] = issues
                    return material
    if issues:
        material["review_issues"] = issues
    return material


def _reviewed_lane_source(step: StepRun, key: str) -> ArtifactRef | None:
    record = step.lanes.get(key) or {}
    out = record.get("outputs") or {}
    review = out.get("review") or {}
    rerun = review.get("rerun") or {}
    if (review.get("executed") is not True or review.get("verdict") != "accept"
            or review.get("stalemate") or review.get("blockers")
            or rerun.get("executed") is not True or rerun.get("consistent") is not True):
        return None
    report = out.get("sandbox_report") or {}
    for raw in record.get("artifacts") or []:
        if (raw.get("kind") == "code" and raw.get("producer_step") == step.step_id
                and raw.get("artifact_id") == report.get("final_code_artifact") and report.get("status") == "passed"):
            return ArtifactRef.from_dict(raw)
    return None


def lane_context(snapshot: TaskRunSnapshot, step: StepRun, question: dict[str, Any]) -> NodeContext:
    key = question["id"]
    ctx = NodeContext.for_step(snapshot, step.state, step.step_id, step.attempt, key)
    prior = dict(ctx.prior_outputs)
    analysis = dict(prior["PROBLEM_ANALYSIS"])
    dependencies = {dep: step.lanes[dep]["outputs"] for dep in question["depends_on"]}
    folder = "validation-inputs" if step.state is TaskState.VALIDATING else "lane-inputs"
    analysis.update(
        objectives=[question["text"]],
        subquestions=[question],
        lane_id=key,
        lane_instruction="仅执行本子问题。引用上游结果时按观测键核对原始输入。原题和已选方案提供共同约束。",
        dependency_files={dep: f"data/{folder}/{i}/" for i, dep in enumerate(dependencies, 1)},
        dependency_results={dep: _dependency_result(out, step.state) for dep, out in dependencies.items()},
    )
    prior["PROBLEM_ANALYSIS"] = analysis
    if step.state is TaskState.VALIDATING:
        experiment = dict(prior["EXPERIMENTING"]["lane_outputs"][key])
        material = [
            f"子问题 {key} {question['text']}",
            str(experiment.get("experiment_summary") or experiment.get("stdout_tail") or ""),
            _review_evidence(experiment.get("review") or {}),
        ]
        baseline = prior["EXPERIMENTING"].get("device_baseline")
        if baseline:
            experiment["device_baseline"] = baseline
            material.append(baseline["summary"])
        for dep, out in dependencies.items():
            material.append(
                f"依赖 {dep} {out.get('validation_summary', '')}\n"
                f"数据目录 {analysis['dependency_files'][dep]}"
            )
        experiment["experiment_summary"] = "\n".join(material)
        prior["EXPERIMENTING"] = experiment
    feedback = dict(ctx.iteration_feedback or {})
    if "superseded" in feedback:
        feedback["superseded"] = {
            stage: data["lane_outputs"].get(key, {}) if "lane_outputs" in data else data
            for stage, data in feedback["superseded"].items()
        }
    previous_error = None
    previous_source = None
    if len(snapshot.steps) >= 2 and snapshot.steps[-1].step_id == step.step_id:
        previous = snapshot.steps[-2]
        if (previous.state is step.state and previous.status is StepStatus.FAILED
                and previous.attempt + 1 == step.attempt):
            if previous.failed_lane_id == key:
                previous_error = previous.error
                previous_source = previous.failed_lane_source
            elif step.state is TaskState.EXPERIMENTING and not dependencies and not feedback:
                # A dependent lane has new upstream tables. Only offer independent,
                # previously reviewed code as a starting point for a fresh execution.
                previous_source = _reviewed_lane_source(previous, key)
    return replace(ctx, prior_outputs=prior, iteration_feedback=feedback or None,
                   previous_lane_error=previous_error, previous_lane_source=previous_source)


def lane_tables(record: dict[str, Any], stage: TaskState) -> list[ArtifactRef]:
    report_key = "sandbox_report" if stage is TaskState.EXPERIMENTING else "robustness"
    report = record["outputs"].get(report_key) or {}
    accepted = set(report.get("adopted_artifacts", report.get("produced_artifacts", [])))
    return [
        ArtifactRef.from_dict(ref)
        for ref in record["artifacts"]
        if ref["artifact_id"] in accepted
        and ref["uri"].lower().endswith(LANE_TABLE_SUFFIXES)
    ]


def _labelled(outputs: dict[str, dict[str, Any]], field: str) -> str:
    return "\n".join(f"[{key}] {out[field]}" for key, out in outputs.items() if out.get(field))


def _rows(outputs: dict[str, dict[str, Any]], field: str, label: str) -> list[dict[str, Any]]:
    rows = []
    for key, out in outputs.items():
        prefix = quote(key, safe="") + "/"
        for item in out.get(field, []):
            if not isinstance(item, dict):
                continue
            row = dict(item)
            row[label] = f"[{key}] {row.get(label) or row.get('id') or ''}"
            for ref in ("id", "value_metric", "threshold_metric"):
                if row.get(ref) and not (ref == "id" and field == "assumption_coverage"):
                    row[ref] = prefix + str(row[ref])
            if field == "limitations" and str(item.get("id", "")).startswith("assumption:"):
                assumption = item["id"].removeprefix("assumption:")
                row["id"] = f"assumption:{prefix}{assumption}"
            if "check_ids" in row:
                row["check_ids"] = [prefix + str(check) for check in row["check_ids"]]
            rows.append(row)
    return rows


def _comparison(reports: dict[str, dict[str, Any]]) -> dict[str, Any]:
    rounds = {key: r["round_comparison"] for key, r in reports.items() if r.get("round_comparison")}
    if not rounds:
        return {}
    first = next(iter(rounds.values()))
    return {
        "round_comparison": {
            "auto": first.get("auto", False),
            "iteration": first.get("iteration"),
            "previous_total": sum(r.get("previous_total", 0) for r in rounds.values()),
            **{
                field: _rows(rounds, field, "name")
                for field in ("previous_failed", "resolved", "still_failing", "not_rechecked")
            },
        }
    }


def _review(reports: dict[str, dict[str, Any]]) -> dict[str, Any]:
    executed = [r for r in reports.values() if r.get("executed")]
    verdicts = [report.get("verdict") for report in reports.values()]
    verdict = None
    if "reject" in verdicts:
        verdict = "reject"
    elif executed and len(executed) == len(reports) and all(v == "accept" for v in verdicts):
        verdict = "accept"
    reruns = [report.get("rerun") or {} for report in reports.values()]
    panels = {lane: report["panel"] for lane, report in reports.items() if "panel" in report}
    return {
        **({"panels": panels} if panels else {}),
        "executed": bool(executed),
        "stalemate": any(r.get("stalemate") for r in reports.values()),
        "verdict": verdict,
        "rerun": {
            "executed": bool(reruns) and all(r.get("executed") for r in reruns),
            "consistent": bool(reruns) and all(r.get("consistent") for r in reruns),
        },
        "findings": _rows(reports, "findings", "issue"),
        "static_findings": _rows(reports, "static_findings", "detail"),
        "pending_lanes": [key for key, r in reports.items()
                          if not r.get("executed") or r.get("verdict") not in ("accept", "reject")],
        "rounds": max((r.get("rounds", 0) or 0 for r in reports.values()), default=0),
        "reason": _labelled(reports, "reason"),
        "summary": _labelled(reports, "summary"),
    }


def _manifest(reports: dict[str, dict[str, Any]]) -> dict[str, list[str]]:
    produced: list[str] = []
    accepted: list[str] = []
    for report in reports.values():
        original = report.get("produced_artifacts") or []
        produced.extend(original)
        adopted = report.get("adopted_artifacts", original)
        accepted.extend(x for x in adopted if x in original)
        code = report.get("final_code_artifact")
        if code:
            produced.append(code)
            accepted.append(code)
    return {
        "produced_artifacts": list(dict.fromkeys(produced)),
        "adopted_artifacts": list(dict.fromkeys(accepted)),
    }


def _figures(outputs: dict[str, dict[str, Any]], stage: TaskState) -> list[dict[str, Any]]:
    return [
        {
            **fig,
            "name": f"{stage.value.lower()}-{i}-{fig['name']}",
            "caption": f"[{key}] {fig.get('caption', '')}",
        }
        for i, (key, out) in enumerate(outputs.items(), 1)
        for fig in out.get("figures", [])
        if fig.get("name")
    ]


def join_lanes(step: StepRun) -> NodeResult:
    """Publish one aggregate after all declared outputs exist, in dependency order."""
    records = {key: step.lanes[key] for key in step.lane_order}
    outputs = {key: rec["outputs"] for key, rec in records.items()}
    merged: dict[str, Any] = {
        "lane_outputs": outputs,
        "lane_workspaces": {key: rec["workspace"] for key, rec in records.items()},
    }
    artifacts = tuple(
        ArtifactRef.from_dict(ref) for rec in records.values() for ref in rec["artifacts"]
    )
    if step.state is TaskState.EXPERIMENTING:
        reports = {key: out.get("sandbox_report") or {} for key, out in outputs.items()}
        merged.update(
            metrics={
                f"{quote(key, safe='')}/{metric}": value
                for key, out in outputs.items()
                for metric, value in out.get("metrics", {}).items()
            },
            approach_summary=_labelled(outputs, "approach_summary"),
            experiment_summary=_labelled(outputs, "experiment_summary"),
            stdout_tail=_labelled(outputs, "stdout_tail"),
            review=_review({k: o.get("review") or {} for k, o in outputs.items()}),
            figures=_figures(outputs, step.state),
            sandbox_report=_manifest(reports),
        )
    else:
        reports = {key: out.get("robustness") or {} for key, out in outputs.items()}
        checks = [row for row in _rows(reports, "checks", "name") if row.get("id")]
        verdicts = {o.get("verdict") for o in outputs.values()}
        robust = dict(
            _manifest(reports),
            checks=checks,
            checks_total=len(checks),
            checks_failed=sum(c.get("passed") is False for c in checks),
            executed=any(r.get("executed") for r in reports.values()),
            status="passed"
            if all(r.get("status") == "passed" for r in reports.values())
            else "failed",
            summary_text=_labelled(reports, "summary_text"),
            reason=_labelled(reports, "reason"),
            review=_review({k: r.get("review") or {} for k, r in reports.items()}),
            limitations=_rows(reports, "limitations", "scope"),
            figures=_figures(reports, step.state),
        )
        robust.update(
            failed_checks=[c for c in checks if c.get("passed") is False],
            unverified_assumptions={
                f"{quote(key, safe='')}/{ident}": why for key, report in reports.items()
                for ident, why in (report.get("unverified_assumptions") or {}).items()
            },
            assumption_coverage=_rows(reports, "assumption_coverage", "text"),
            **_comparison(reports),
        )
        merged.update(
            validation_summary=_labelled(outputs, "validation_summary"),
            verdict=next((v for v in ("fail", "concerns", "pass") if v in verdicts), "concerns"),
            risks=[f"[{k}] {risk}" for k, o in outputs.items() for risk in o.get("risks", [])],
            checks=_rows(outputs, "checks", "name"),
            robustness=robust,
        )
    reviews = {k: r for k, r in records.items() if r.get("review_reason")}
    if reviews:
        reason = _labelled(reviews, "review_reason")
        meta = dict(next(iter(reviews.values()))["review_meta"] or {})
        impacts = {k: (r.get("review_meta") or {}).get("impact", {}) for k, r in reviews.items()}
        # A stage-wide recommendation requires agreement across all lanes requesting review.
        recommendations = {impact.get("recommended") for impact in impacts.values()}
        recommendation = next(iter(recommendations)) if len(recommendations) == 1 else None
        # Re-running experiments also regenerates validation for every lane. A repeated
        # unresolved lane (None) still stops the stage to avoid retrying unchanged evidence.
        if meta.get("automatic_resolution") and recommendations == {"redo:EXPERIMENTING", "redo:VALIDATING"}:
            recommendation = "redo:EXPERIMENTING"
        options = {
            o["id"]: {**o, "recommended": o["id"] == recommendation}
            for rec in reviews.values()
            for o in (rec.get("review_meta") or {}).get("options", [])
        }
        evidence = merged.get("robustness", {})
        impact = {
            "lanes": impacts,
            "recommended": recommendation,
            "checks_total": evidence.get("checks_total", 0),
            "checks_failed": evidence.get("checks_failed", 0),
            "failed": evidence.get("failed_checks", []),
            "assumption_coverage": evidence.get("assumption_coverage", []),
            "limitations": evidence.get("limitations", []),
            "review_stalemate": any(i.get("review_stalemate") for i in impacts.values()),
            "checks_review_stalemate": any(
                i.get("checks_review_stalemate") for i in impacts.values()
            ),
            "reviewer_findings": _rows(impacts, "reviewer_findings", "issue"),
            "checks_reviewer_findings": _rows(impacts, "checks_reviewer_findings", "issue"),
        }
        if issue := _labelled(impacts, "criterion_issue"):
            impact["criterion_issue"] = issue
        if "round_comparison" in evidence:
            impact["round_comparison"] = evidence["round_comparison"]
        meta.update(
            title=f"{len(reviews)} 个子问题需要确认结果的采用范围",
            options=list(options.values()),
            impact=impact,
        )
        return NodeResult.needs_review(
            reason, outputs=merged, review_meta=meta, artifacts=artifacts
        )
    return NodeResult.succeeded(outputs=merged, artifacts=artifacts)
