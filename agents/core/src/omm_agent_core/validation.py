"""Resolve model judgements against recorded validation evidence, including old runs."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Mapping
from typing import Any


def script_text_sha256(text: str) -> str:
    """ws_read normalizes line endings. Preserve every other character."""
    source = text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def script_comparison_status(receipt: Mapping[str, Any]) -> str:
    """Check byte digests of the submitted code, local executions and any published copy."""
    keys = ["source", "original", "rerun"]
    if "published" in receipt:
        keys.append("published")
    digests = set()
    for name in keys:
        value = receipt.get(name)
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            return "unverified"
        digests.add(value)
    if len(digests) != 1:
        return "changed"
    text = receipt.get("text_sha256", receipt["source"])
    if not isinstance(text, str) or not re.fullmatch(r"[0-9a-f]{64}", text):
        return "unverified"
    return "matched"


def _review_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def recorded_script_matches(step: Mapping[str, Any], source: bytes) -> bool:
    """Bind the bytes read for replay to every available receipt, including legacy text pins."""
    rerun = _review_map(_review_map(step.get("review")).get("rerun"))
    comparison = _review_map(rerun.get("script_comparison"))
    if "script_comparison" in rerun and (
        comparison.get("status") != "matched" or script_comparison_status(comparison) != "matched"
        or comparison["source"] != hashlib.sha256(source).hexdigest()
    ):
        return False
    if "script_text_sha256" in step or "text_sha256" in comparison:
        try:
            normalized = script_text_sha256(source.decode("utf-8"))
        except UnicodeDecodeError:
            return False
        return bool(step.get("script_text_sha256", normalized) == normalized
                    and comparison.get("text_sha256", normalized) == normalized)
    return True


def _same_registered_metrics(step: Mapping[str, Any], repeated: Any) -> bool:
    """Registered calculations have deterministic, typed metrics and ordered checks."""
    if step.get("implementation_method") == "registered_calculation":
        original = step.get("metrics")
        return (isinstance(original, Mapping) and bool(original) and isinstance(repeated, Mapping)
                and original == repeated
                and all(type(value) in (int, float) and type(value) is type(repeated[key])
                        for key, value in original.items()))
    if step.get("verification_method") != "raw_table_recalculation":
        return True
    checks, rerun = step.get("checks"), _review_map(repeated).get("checks")
    if (not isinstance(checks, list) or not checks or not isinstance(rerun, list)
            or len(rerun) != len(checks)):
        return False
    # An omitted optional assumption_id is serialized as null by the report.
    fields = ("id", "name", "passed", "operator", "value", "threshold", "detail", "assumption_id")
    return all(
        isinstance(left, Mapping) and isinstance(right, Mapping)
        and all(type(left.get(k)) is type(right.get(k)) and left.get(k) == right.get(k)
                for k in fields)
        for left, right in zip(checks, rerun, strict=True)
    )


def review_evidence_status(step: Mapping[str, Any], *, require_count: bool = False) -> str:
    """Do not let an accept label override a veto or contradictory rerun."""
    review = _review_map(step.get("review"))
    rerun = _review_map(review.get("rerun"))
    findings = review.get("findings", [])
    blockers = review.get("blockers", None if require_count else 0)
    table = _review_map(rerun.get("table_comparison"))
    output = _review_map(rerun.get("output_comparison"))
    script = _review_map(rerun.get("script_comparison"))
    if (review.get("verdict") == "reject" or review.get("stalemate") is True
            or (type(blockers) is int and blockers > 0)
            or (isinstance(findings, list) and any(
                _review_map(row).get("severity") in ("blocker", "major") for row in findings
            ))
            or (rerun.get("executed") is True and rerun.get("consistent") is False)
            or table.get("status") == "changed" or output.get("consistent") is False):
        return "flagged"
    if "script_comparison" in rerun:
        status = script_comparison_status(script)
        if "changed" in (script.get("status"), status):
            return "flagged"
        if status != "matched" or script.get("status") != status:
            return "incomplete"
        if ("script_text_sha256" in step
                and step["script_text_sha256"] != script.get("text_sha256", script["source"])):
            return "flagged"
    if (review.get("executed") is not True or review.get("verdict") != "accept"
            or type(blockers) is not int or blockers != 0
            or review.get("stalemate", False) is not False
            or not isinstance(findings, list)
            or any(_review_map(row).get("severity") != "minor" for row in findings)
            or rerun.get("executed") is not True or rerun.get("consistent") is not True
            or rerun.get("diff", []) != [] or rerun.get("comparison_status")
            or ("output_comparison" in rerun and (
                output.get("consistent") is not True or output.get("differences")
            ))):
        return "incomplete"
    if "table_comparison" in rerun:
        digest = table.get("original")
        if (table.get("status") != "matched" or not isinstance(digest, str)
                or not re.fullmatch(r"[0-9a-f]{64}", digest) or digest != table.get("rerun")):
            return "incomplete"
        if step.get("implementation_method") == "registered_calculation":
            pins = _review_map(step.get("calculation_output_sha256"))
            paths = _review_map(step.get("adopted_output_paths"))
            if (len(pins) != 1 or not table.get("path")
                    or table["path"] != paths.get(next(iter(pins)))
                    or digest != next(iter(pins.values()))):
                return "flagged"
    if "metrics" in rerun and not _same_registered_metrics(step, rerun["metrics"]):
        return "incomplete"
    return ""


_ASSURANCE = re.compile(
    r"(?P<lead>^|[。；\n])(?P<prefix>\s*(?:尽管|虽然)?)"
    r"(?:所有|各项|全部)(?:模型)?假设(?:均|都|全部)?(?:已经|已)?"
    r"(?:通过(?:了)?(?:检验|验证)|得到验证|验证通过)(?:或有明确证据支持)?"
    r"(?:(?P<listing>[，,]包括)|(?=[。；，,\n]|$))"
)
_QUOTED = re.compile(r'“[^”]*”|「[^」]*」|"[^"]*"|`+[^`]*`+')
_HEADING = re.compile(r"^\s*假设\s*([A-Za-z][\w-]*)\s*[:：]\s*(.+?)\s*$")


def qualify_assurance(text: str) -> str:
    """Correct categorical assurances only. Leave quotes and conditions intact."""
    quoted = [m.span() for m in _QUOTED.finditer(text)]

    def qualify(match: re.Match[str]) -> str:
        if any(a <= match.start() < b for a, b in quoted):
            return match[0]
        listing = "，初评涉及" if match["listing"] else ""
        return match["lead"] + match["prefix"] + "仍有假设未经独立检验" + listing

    return _ASSURANCE.sub(qualify, text)


def _unmeasured(report: Mapping[str, Any]) -> dict[str, str]:
    """Resolve only unique, explicitly uncovered premises in this run."""
    coverage = report.get("assumption_coverage")
    missing = report.get("uncovered_focus")
    reasons = report.get("unverified_assumptions")
    checks = report.get("checks")
    if (
        report.get("executed") is not True or report.get("status") != "passed"
        or not isinstance(coverage, list) or not isinstance(missing, list)
        or not isinstance(reasons, Mapping) or not isinstance(checks, list)
    ):
        return {}
    rows = [c for c in coverage if isinstance(c, Mapping) and isinstance(c.get("id"), str)]
    counts = Counter(row["id"] for row in rows)
    observed = {c["assumption_id"] for c in checks
                if isinstance(c, Mapping) and isinstance(c.get("assumption_id"), str)}
    return {
        row["id"]: row["text"]
        for row in rows
        if counts[row["id"]] == 1 and row["id"] in missing and row["id"] not in observed
        and isinstance(row.get("text"), str) and row["text"].strip()
        and row.get("check_ids") == [] and row.get("passed", False) is None
        and isinstance(reasons.get(row["id"]), str) and reasons[row["id"]].strip()
    }


def reconcile_assumptions(outputs: Mapping[str, Any]) -> dict[str, Any]:
    """Return a read-only projection of the preliminary checks against coverage.

    An initial pass is not a measurement. A matching number alone is not a
    link either. Never promote a warning or change a recorded script result.
    """
    projected = dict(outputs)
    report = outputs.get("robustness")
    if not isinstance(report, Mapping) or not (gaps := _unmeasured(report)):
        return projected
    for field in ("validation_summary", "progress_note"):
        if isinstance(value := outputs.get(field), str):
            projected[field] = qualify_assurance(value)
    checks = outputs.get("checks")
    if not isinstance(checks, list):
        return projected
    revised = list(checks)
    for index, item in enumerate(checks):
        if not isinstance(item, Mapping) or item.get("result") != "pass":
            continue
        heading = _HEADING.fullmatch(str(item.get("name") or ""))
        if not heading or heading[1] not in gaps:
            continue
        expected = "".join(gaps[heading[1]].split()).rstrip("。")
        if expected and "".join(heading[2].split()).rstrip("。") == expected:
            revised[index] = {
                **item,
                "result": "warn",
                "note": "初评认为符合要求，但独立复算未单独检验该假设，仍需核实。",
            }
    projected["checks"] = revised
    return projected


def validation_decision(outputs: Mapping[str, Any]) -> tuple[str, str]:
    verdict = str(outputs.get("verdict") or "")
    summary = str(outputs.get("validation_summary") or "")
    report = outputs.get("robustness")
    if not isinstance(report, Mapping):
        return verdict, summary

    failed = [
        c for c in report.get("checks") or [] if isinstance(c, Mapping) and c.get("passed") is False
    ]
    recorded = [c for c in report.get("failed_checks") or [] if isinstance(c, Mapping)]
    declared = report.get("checks_failed")
    count = max(len(failed), len(recorded), declared if type(declared) is int else 0)
    scoped = {
        row["id"]
        for row in report.get("limitations") or []
        if isinstance(row, Mapping)
        and isinstance(row.get("id"), str)
        and row["id"]
        and row.get("kind") in ("negative_result", "evidence_gap")
        and row.get("scope")
    }
    ids = {row["id"] for row in failed + recorded if isinstance(row.get("id"), str)}
    if count and (len(ids) != count or not ids <= scoped):
        return "fail", f"独立复算有 {count} 项未通过，详见逐项检查。"
    if (
        report.get("criterion_issue")
        or report.get("execution_issue")
        or (report.get("executed") and report.get("status") == "failed")
    ):
        return "fail", "检验未能按要求完成，结果尚未核实。"
    if verdict == "pass":
        if scoped:
            return "concerns", "独立审稿已确认结论的适用范围，详见检验记录。"
        if report.get("executed") is False:
            return "concerns", "仅有模型判读，未执行独立复算。"
        if report.get("unverified_assumptions") or report.get("uncovered_focus"):
            return "concerns", "仍有假设未经独立检验，详见检验记录。"
    if _unmeasured(report):
        summary = qualify_assurance(summary)
    return verdict, summary
