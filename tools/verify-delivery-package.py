"""Verify a downloaded delivery ZIP without a database or extracting its files."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Any
from zipfile import BadZipFile, ZipFile


def audit_summary(delivery: dict) -> dict:
    """Describe declared audit metadata, without certifying scientific correctness."""
    audit = delivery.get("audit")
    if not isinstance(audit, dict):
        return {"status": "unknown", "findings_total": None, "findings_by_kind": {}}
    total, kinds = audit.get("findings_total"), audit.get("findings_by_kind")
    if (
        type(total) is not int
        or total < 0
        or not isinstance(kinds, dict)
        or any(type(n) is not int or n < 0 for n in kinds.values())
        or sum(kinds.values()) != total
    ):
        return {"status": "invalid", "findings_total": None, "findings_by_kind": {}}
    checks = delivery.get("checks", [])
    if not isinstance(checks, list):
        return {"status": "invalid", "findings_total": total, "findings_by_kind": kinds}
    clean = [c for c in checks if isinstance(c, dict) and c.get("id") == "audit_clean"]
    if len(clean) != 1 or type(clean[0].get("passed")) is not bool:
        state = "unknown"
    elif clean[0]["passed"] != (total == 0):
        state = "invalid"
    else:
        state = "clean" if total == 0 else "findings"
    return {"status": state, "findings_total": total, "findings_by_kind": kinds}


def cited_manuscript_id(
    archive: ZipFile, manifest: dict, files: list[dict], verified: dict[str, str],
) -> str | None:
    artifacts = {a["id"]: a for a in manifest["artifacts"]}
    citation = (manifest.get("paper_citation") or {}).get("artifact_id")
    cited = artifacts.get(citation)
    if not cited or citation not in verified or cited.get("kind") != "paper":
        return None
    if cited.get("producer_node") != "PAPER_WRITING":
        return None
    if cited.get("media_type") == "text/markdown":
        return citation
    # Historical manifests could cite the measured PDF. Require the writer's
    # unique manuscript and its verified pagination record for that exact PDF.
    if cited.get("media_type") != "application/pdf":
        return None
    writer_files = [
        (item, artifacts[item["artifact_id"]]) for item in files
        if item["artifact_id"] in verified
        and artifacts[item["artifact_id"]].get("producer_node") == "PAPER_WRITING"
    ]
    drafts = [
        a["id"] for item, a in writer_files if a.get("kind") == "paper"
        and a.get("media_type") == "text/markdown"
    ]
    pages = [
        item["path"] for item, a in writer_files if a.get("kind") == "report"
        and a.get("name") == "paper-page-review.json"
    ]
    if len(drafts) != 1 or len(pages) != 1:
        return None
    pagination = json.loads(archive.read(pages[0]))
    if (isinstance(pagination, dict) and pagination.get("pdf_artifact_id") == citation
            and pagination.get("pdf_sha256") == verified[citation]):
        return drafts[0]
    return None


def manuscript_matches(
    manifest: dict, package: dict, artifacts: dict[str, dict], verified: dict[str, str],
) -> bool:
    """Bind the claimed run version to the cited writer artifact and its verified ZIP entry."""
    binding = package.get("manuscript")
    ident = (manifest.get("paper_citation") or {}).get("artifact_id")
    version = (manifest.get("delivery") or {}).get("paper_version")
    if not isinstance(binding, dict) or not isinstance(ident, str) or ident not in verified:
        return False
    if type(version) is not int or version < 1 or type(binding.get("version")) is not int:
        return False
    cited = artifacts[ident]
    entries = [item for item in package["files"] if item.get("artifact_id") == ident]
    return (
        len(entries) == 1
        and cited.get("kind") == "paper"
        and cited.get("status") == "READY"
        and cited.get("producer_node") == "PAPER_WRITING"
        and cited.get("media_type") == "text/markdown"
        and binding["version"] == version
        and binding.get("artifact_id") == ident
        and binding.get("path") == entries[0]["path"]
        and binding.get("sha256") == verified[ident]
    )


def clean_pagination_problems(report: dict[str, Any]) -> list[str]:
    """Cross-check a zero-findings claim against the writer's own measurements."""
    errors = []
    # Older page reports may predate layout inspection or the page policy.
    if "layout" in report or "layout_check_sha256" in report:
        layout = report.get("layout")
        if not isinstance(layout, dict) or not isinstance(layout.get("issues"), list):
            errors.append("invalid manuscript layout inspection")
        elif layout["issues"]:
            errors.append("manuscript layout has unresolved issues")
    if "status" in report and report["status"] not in ("measured", "within_range"):
        errors.append("manuscript pagination is incomplete or outside the requested range")
    if "policy" not in report and "counted_pages" not in report:
        return errors
    policy = report.get("policy")
    if not isinstance(policy, dict) or policy.get("scope") not in ("body", "total"):
        return [*errors, "invalid manuscript page policy"]
    body, appendix = report.get("body_pages", -1), report.get("appendix_pages", -1)
    total, counted = report.get("total_pages", -1), report.get("counted_pages", -1)
    low, high = policy.get("minimum", -1), policy.get("upper", -1)
    gap = report.get("gap")
    if (
        any(type(n) is not int for n in (body, appendix, total, counted, low, high, gap))
        or body < 1 or appendix < 0 or total != body + appendix
        or counted != (body if policy["scope"] == "body" else total)
        or not 1 <= low <= counted <= high or gap != 0
    ):
        errors.append("manuscript page counts contradict a clean review")
    return errors


def pagination_problems(
    archive: ZipFile, package: dict, artifacts: dict[str, dict], verified: dict[str, str],
    *, require_clean_audit: bool = False,
) -> list[str]:
    """Only consider writer outputs. An attached problem PDF is not a typeset manuscript."""
    writer = {
        key: row for key, row in artifacts.items()
        if row.get("producer_node") == "PAPER_WRITING" and key in verified
    }
    reports = [
        item["path"] for item in package["files"]
        if (row := writer.get(item["artifact_id"])) and row.get("kind") == "report"
        and row.get("name") == "paper-page-review.json"
    ]
    if not reports:
        return []  # Older runs can lack the pagination step.
    if len(reports) != 1:
        return ["ambiguous pagination reports for the manuscript"]
    try:
        report = json.loads(archive.read(reports[0]))
    except ValueError:
        return ["unreadable pagination report"]
    if not isinstance(report, dict):
        return ["invalid pagination report"]
    errors = clean_pagination_problems(report) if require_clean_audit else []
    pdfs = [
        key for key, row in writer.items()
        if row.get("kind") == "paper" and row.get("media_type") == "application/pdf"
    ]
    references_pdf = "pdf_sha256" in report or "pdf_artifact_id" in report
    if require_clean_audit and not pdfs and (
        references_pdf or report.get("status") in ("measured", "within_range")
    ):
        return [*errors, "manuscript page report has no verified PDF"]
    if "manuscript" not in package:
        return errors  # Legacy package with no version binding.
    if ("manuscript_sha256" in report
            and report["manuscript_sha256"] != package["manuscript"]["sha256"]):
        return [*errors, "pagination was generated for a different manuscript"]
    if not pdfs and not references_pdf:
        return errors  # Pagination unavailable, no PDF was published.
    if (len(pdfs) != 1 or report.get("pdf_artifact_id") != pdfs[0]
            or report.get("pdf_sha256") != verified[pdfs[0]]):
        errors.append("pagination does not match the verified manuscript PDF")
    return errors


def audit_detail_problems(
    report: object, manifest: dict, verified: dict[str, str], manuscript_id: str | None,
) -> list[str]:
    if not isinstance(report, dict) or report.get("format") != "paper-audit-findings.v1":
        return ["unsupported audit detail format"]
    errors = []
    if report.get("run_id") != manifest.get("run_id"):
        errors.append("audit detail run differs from manifest")
    semantic = report.get("semantic_review_status")
    if semantic is not None and not isinstance(semantic, str):
        errors.append("audit detail semantic review status is malformed")
    paper = report.get("paper")
    artifacts = {a["id"]: a for a in manifest["artifacts"]}
    if not isinstance(paper, dict):
        errors.append("audit detail has no manuscript binding")
    else:
        ident = paper.get("artifact_id")
        artifact = artifacts.get(ident) if isinstance(ident, str) else None
        if (
            not artifact
            or artifact.get("kind") != "paper"
            or artifact.get("media_type") != "text/markdown"
            or ident not in verified
            or ident != manuscript_id
            or paper.get("sha256") != verified[ident]
        ):
            errors.append(
                "audit detail manuscript ID/hash does not match the cited manuscript"
            )
    rows = report.get("findings")
    if not isinstance(rows, list) or any(
        not isinstance(r, dict)
        or not isinstance(r.get("kind"), str)
        or not r["kind"].strip()
        or not isinstance(r.get("scope"), str)
        or not isinstance(r.get("detail"), str)
        or not r["detail"].strip()
        for r in rows
    ):
        errors.append("audit detail findings are malformed")
        return errors
    counts = dict(Counter(r["kind"] for r in rows))
    if semantic == "findings" and not rows:
        errors.append("semantic review declares findings but audit details are empty")
    declared = report.get("findings_by_kind")
    if (
        type(report.get("findings_total")) is not int
        or report["findings_total"] != len(rows)
        or not isinstance(declared, dict)
        or any(type(v) is not int for v in declared.values())
        or declared != counts
    ):
        errors.append("audit detail counts differ from its findings")
    summary = audit_summary(manifest.get("delivery") or {})
    if (
        summary["status"] not in {"clean", "findings"}
        or summary["findings_total"] != len(rows)
        or summary["findings_by_kind"] != counts
    ):
        errors.append("audit details differ from manifest audit summary")
    return errors


def match_device_results(manifest: dict, paths: list[Path]) -> list[dict]:
    """Bind the supplied original result archives to every adopted experiment in this delivery."""
    executions = manifest.get("device_executions") or []
    by_hash = {item["result_sha256"]: item for item in executions}
    if (
        len(by_hash) != len(executions)
        or len({item["job_id"] for item in executions}) != len(executions)
        or len({item["lane_id"] for item in executions}) != len(executions)
    ):
        raise ValueError("duplicate adopted device result or job in delivery manifest")
    matched = []
    for path in paths:
        # Take one bounded snapshot for both hash and receipt checks. Device results have
        # a 32 MiB output budget and 2 MiB for their envelope.
        limit = 34 * 1024 * 1024
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError(f"device result exceeds archive size limit: {path.name}")
        digest = hashlib.sha256(raw).hexdigest()
        item = by_hash.pop(digest, None)
        if item is None:
            raise ValueError(f"unexpected or duplicate device result: {path.name}")
        with ZipFile(io.BytesIO(raw)) as archive:
            if archive.namelist().count("receipt.json") != 1:
                raise ValueError(f"expected exactly one device receipt: {path.name}")
            with archive.open("receipt.json") as stream:
                data = stream.read(1024 * 1024 + 1)
            if len(data) > 1024 * 1024:
                raise ValueError(f"device receipt exceeds size limit: {path.name}")
            receipt = json.loads(data)
        expected_job = {
            "run_id": manifest["run_id"],
            "job_id": item["job_id"],
            "isolation": item["isolation"],
        }
        if (
            receipt.get("first_execution") != expected_job
            or receipt.get("task_sha256") != item["task_sha256"]
        ):
            raise ValueError(f"device receipt differs from the adopted job or task: {path.name}")
        env = receipt["environment"]
        cuda = env.get("cuda")
        if cuda is not None:
            resources = receipt["process_resources"]
            cuda = {**cuda, "device": resources["device"], "image": resources["image"]}
        observed = {
            "runtime": receipt["task"]["language"],
            "runtime_version": receipt["runtime_version"],
            "architecture": env["architecture"],
            "package_versions": env["package_versions"],
            "cuda": cuda,
        }
        if any(item[key] != value for key, value in observed.items()):
            raise ValueError(f"device environment differs from delivery manifest: {path.name}")
        matched.append(
            {"job_id": item["job_id"], "lane_id": item["lane_id"], "result_sha256": digest}
        )
    if by_hash:
        missing = ", ".join(sorted(item["job_id"] for item in by_hash.values()))
        raise ValueError(f"missing adopted device results: {missing}")
    return matched


def _is_audit_report(item: dict, artifact: dict) -> bool:
    # A previous run's report may be uploaded as an ordinary reference.
    # Current deliveries identify the writer in the manifest. Use the legacy
    # filename convention only when the producer field is entirely absent.
    filename = "paper-audit-findings.json"
    if "producer_node" in artifact:
        return (
            artifact["producer_node"] == "PAPER_WRITING"
            and artifact.get("kind") == "report"
            and artifact.get("name") == filename
        )
    return item.get("name") == filename or PurePosixPath(item["path"]).name == filename


def verify(
    path: Path,
    *,
    require_confirmed: bool = False,
    require_clean_audit: bool = False,
    require_audit_details: bool = False,
    require_semantic_review: bool = False,
    require_validation_pass: bool = False,
    show_findings: bool = False,
    require_manuscript: bool = False,
    audit_report: Path | None = None,
    device_results: list[Path] | None = None,
) -> dict:
    problems: list[str] = []
    verified = 0
    status = None
    verified_hashes: dict[str, str] = {}
    detail_results = []
    require_audit_details = require_audit_details or show_findings or require_semantic_review
    matched: list[dict[str, Any]] = []
    with ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            problems.append("duplicate ZIP entry names")
        for name in names:
            parts = PurePosixPath(name).parts
            if "\\" in name or name.startswith("/") or ".." in parts or ":" in name:
                problems.append(f"unsafe ZIP path: {name}")
        manifest = json.loads(archive.read("manifest.json"))
        package = json.loads(archive.read("package.json"))
        status = package.get("delivery_status")
        verdict = manifest.get("validation_verdict")
        if verdict not in (None, "pass", "concerns", "fail"):
            problems.append("invalid experiment validation verdict")
            verdict = None
        if require_validation_pass and verdict != "pass":
            problems.append("experiment validation did not pass: " + (verdict or "unknown"))
        audit = audit_summary(manifest.get("delivery") or {})
        if require_clean_audit and audit["status"] != "clean":
            problems.append("manifest audit is not clean: " + audit["status"])
        if package.get("run_id") != manifest.get("run_id"):
            problems.append("run ID differs between package and manifest")
        if status != (manifest.get("delivery") or {}).get("status"):
            problems.append("delivery status differs between package and manifest")
        if require_confirmed and status != "confirmed":
            problems.append("delivery has not been confirmed")
        artifacts = {item["id"]: item for item in manifest["artifacts"]}
        if len(artifacts) != len(manifest["artifacts"]):
            problems.append("duplicate artifact IDs in manifest")
        sums = {}
        for line in archive.read("SHA256SUMS").decode("utf-8").splitlines():
            digest, name = line.split("  ", 1)
            if name in sums:
                problems.append(f"duplicate checksum path: {name}")
            sums[name] = digest
        seen_ids, seen_paths = set(), set()
        for item in package["files"]:
            ident, name = item["artifact_id"], item["path"]
            if ident in seen_ids or name in seen_paths:
                problems.append(f"duplicate packaged artifact or path: {ident}")
            seen_ids.add(ident)
            seen_paths.add(name)
            artifact = artifacts.get(ident)
            if artifact is None or not artifact.get("download_url"):
                problems.append(f"file is not downloadable in manifest: {ident}")
                continue
            if not name.startswith("files/"):
                problems.append(f"artifact outside files/: {name}")
            if name not in names:
                problems.append(f"missing file: {name}")
                continue
            digest = hashlib.sha256()
            size = 0
            with archive.open(name) as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
                    size += len(chunk)
            actual = digest.hexdigest()
            expected = [item.get("sha256"), artifact.get("sha256"), sums.get(name)]
            if any(value != actual for value in expected):
                problems.append(f"hash mismatch: {name}")
            elif item.get("size_bytes") != size:
                problems.append(f"size mismatch: {name}")
            elif artifact.get("size_bytes") not in (None, size):
                problems.append(f"manifest size mismatch: {name}")
            else:
                verified += 1
                verified_hashes[ident] = actual
        # Older ZIPs predate this optional binding. Never silently accept a broken one.
        manuscript = None
        if "manuscript" in package:
            if manuscript_matches(manifest, package, artifacts, verified_hashes):
                manuscript = package["manuscript"]
            else:
                problems.append(
                    "manuscript binding differs from the cited paper, version or verified file"
                )
        elif require_manuscript:
            problems.append("manuscript binding is required but missing")
        if manuscript is not None or (require_clean_audit and "manuscript" not in package):
            problems.extend(pagination_problems(
                archive, package, artifacts, verified_hashes,
                require_clean_audit=require_clean_audit,
            ))
        if set(sums) != seen_paths:
            problems.append("checksum list differs from package file list")
        if {name for name in names if name.startswith("files/")} != seen_paths:
            problems.append("ZIP file set differs from package file list")
        metadata = {"manifest.json", "package.json", "SHA256SUMS", "README.txt"}
        version = package.get("format_version")
        if version == 2:
            metadata.add("verification-report.md")
        elif version != 1:
            problems.append("unsupported package format version")
        if set(names) != seen_paths | metadata:
            problems.append("ZIP entries differ from declared files and format metadata")
        expected_ids = {ident for ident, item in artifacts.items() if item.get("download_url")}
        if expected_ids != seen_ids:
            problems.append("downloadable manifest artifacts are missing or extra")
        if package.get("integrity_failures"):
            problems.append("package reports integrity failures")
        if package.get("skipped_not_ready"):
            problems.append("package contains unready artifacts")
        if any(not item.get("download_url") for item in artifacts.values()):
            problems.append("manifest contains unready artifacts")
        if not seen_ids:
            problems.append("package has no artifact files")
        reports = [
            (item["path"], item)
            for item in package["files"]
            if _is_audit_report(item, artifacts.get(item["artifact_id"], {}))
        ]
        if audit_report is not None:
            reports.append((str(audit_report), None))
        for source, item in reports:
            detail_errors = []
            if item is not None and item["artifact_id"] not in verified_hashes:
                detail_errors.append("audit detail artifact failed integrity verification")
            else:
                try:
                    raw = archive.read(source) if item is not None else audit_report.read_bytes()
                    report = json.loads(raw)
                    manuscript_id = cited_manuscript_id(
                        archive, manifest, package["files"], verified_hashes
                    )
                    detail_errors = audit_detail_problems(
                        report, manifest, verified_hashes, manuscript_id
                    )
                    if not detail_errors:
                        matched.append(report)
                except (OSError, ValueError, KeyError) as exc:
                    detail_errors = [f"audit detail could not be read: {type(exc).__name__}"]
            detail_results.append(
                {
                    "source": source,
                    "location": "package" if item else "external",
                    "status": "invalid" if detail_errors else "matched",
                    "problems": detail_errors,
                }
            )
            problems.extend(detail_errors)
        if require_audit_details and not reports:
            problems.append("audit details are required but missing")
    # Multiple attachments can each fit the summary yet describe different
    # findings. Compare rows as multisets so order is immaterial, duplicates are not.
    details: dict[str, Any] = {}
    if matched and len(matched) == len(detail_results):
        def signature(item: dict[str, Any]) -> tuple[Any, Counter[str]]:
            return item.get("semantic_review_status"), Counter(
                json.dumps(row, sort_keys=True, ensure_ascii=False) for row in item["findings"]
            )

        first = matched[0]
        if len(matched) > 1 and any(signature(other) != signature(first) for other in matched[1:]):
            problems.append("audit reports disagree on findings or semantic review status")
            for detail in detail_results:
                detail["status"] = "inconsistent"
        else:
            semantic = first.get("semantic_review_status")
            if require_semantic_review and semantic not in ("checked", "findings"):
                problems.append("completed semantic review is required")
            if show_findings or require_semantic_review:
                details["semantic_review_status"] = semantic
            if show_findings:
                details["findings"] = first["findings"]
    matched_results = []
    if device_results:
        try:
            matched_results = match_device_results(manifest, device_results)
        except (
            OSError, ValueError, KeyError, TypeError, AttributeError, BadZipFile, RuntimeError,
        ) as exc:
            problems.append(f"device evidence: {exc}")
    with path.open("rb") as stream:
        package_digest = hashlib.sha256()
        while chunk := stream.read(256 * 1024):
            package_digest.update(chunk)
        package_sha = package_digest.hexdigest()
    return {
        "status": "failed" if problems else "passed",
        "package_sha256": package_sha,
        "run_id": manifest.get("run_id"),
        "delivery_status": status,
        "validation_verdict": verdict,
        "verified_files": verified,
        **({"manuscript": manuscript} if manuscript else {}),
        "audit": audit,
        "audit_details": detail_results,
        **details,
        **({"matched_device_results": matched_results} if device_results else {}),
        "requirements": {
            "confirmed": require_confirmed,
            "clean_audit": require_clean_audit,
            "audit_details": require_audit_details,
            **({"semantic_review": True} if require_semantic_review else {}),
            **({"validation_pass": True} if require_validation_pass else {}),
            "manuscript": require_manuscript,
        },
        "problems": problems,
        "scope": (
            "File integrity, completeness and requested manifest policies; "
            "not scientific or visual acceptance."
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zip", type=Path)
    parser.add_argument("--require-confirmed", action="store_true")
    parser.add_argument(
        "--require-validation-pass", action="store_true",
        help="Require an explicit pass from the recorded experiment validation.",
    )
    parser.add_argument("--require-audit-details", action="store_true")
    parser.add_argument(
        "--show-findings", action="store_true",
        help="Include all findings from matching audit details. Requires an audit report.",
    )
    parser.add_argument(
        "--require-semantic-review", action="store_true",
        help="Require completed review. Add --require-clean-audit for zero findings.",
    )
    parser.add_argument(
        "--require-manuscript", action="store_true",
        help="Require a binding between the paper version and its verified Markdown file.",
    )
    parser.add_argument(
        "--device-result", type=Path, action="append", metavar="RESULT.ZIP",
        help="Match an original device result to this delivery. Supply once for each adopted job.",
    )
    parser.add_argument(
        "--audit-report",
        type=Path,
        help="Check a separate audit report against the packaged manuscript.",
    )
    parser.add_argument(
        "--require-clean-audit",
        action="store_true",
        help="Require zero findings and check the packaged page and layout report if present.",
    )
    args = parser.parse_args()
    try:
        result = verify(
            args.zip,
            require_confirmed=args.require_confirmed,
            require_clean_audit=args.require_clean_audit,
            require_audit_details=args.require_audit_details,
            show_findings=args.show_findings,
            require_semantic_review=args.require_semantic_review,
            require_validation_pass=args.require_validation_pass,
            require_manuscript=args.require_manuscript,
            audit_report=args.audit_report,
            device_results=args.device_result,
        )
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        BadZipFile,
        RuntimeError,
    ) as exc:
        result = {"status": "failed", "problems": [str(exc)]}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
