"""Complete audit findings bound to the exact published manuscript bytes."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any


def paper_audit_report(
    run_id: str, step_id: str, paper_id: str, manuscript: bytes,
    findings: Sequence[Mapping[str, Any]], semantic_status: str | None,
) -> dict[str, Any]:
    rows = deepcopy(list(findings))
    return {
        "format": "paper-audit-findings.v1",
        "run_id": run_id,
        "producer_step_id": step_id,
        "paper": {"artifact_id": paper_id, "sha256": hashlib.sha256(manuscript).hexdigest()},
        "semantic_review_status": semantic_status,
        "findings_total": len(rows),
        "findings_by_kind": dict(sorted(Counter(row["kind"] for row in rows).items())),
        "findings": rows,
        "scope": "Recorded audit findings, not a delivery approval or a new scientific review.",
    }
