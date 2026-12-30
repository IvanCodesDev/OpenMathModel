"""Version-bound evidence snapshots from persisted results; never rerun science."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass

from omm_agent_core.stream_digest import sha256_stream
from sqlalchemy import select

from .events import append_event
from .orm import ArtifactRow, DomainEventRow, StageOutputRow, StepRunRow, TaskRunRow
from .serialize import utcnow


def output_hash(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    ).hexdigest()


@dataclass(frozen=True)
class EvidenceSnapshot:
    artifact_id: str
    source_hash: str
    content: bytes
    sha256: str
    name: str = "persisted-validation-checks.json"


def validation_snapshot(run_id, project_id, output) -> EvidenceSnapshot | None:
    """Recomputable identity binds every field to the exact upstream output version."""
    report = output.get("robustness") if isinstance(output, Mapping) else None
    checks = report.get("checks") if isinstance(report, Mapping) else None
    if not isinstance(checks, list) or not checks or report.get("executed") is not True:
        return None
    if any(
        not isinstance(c, dict)
        or not isinstance(c.get("id"), str)
        or not c["id"].strip()
        or type(c.get("passed")) is not bool
        for c in checks
    ):
        return None
    if len({c["id"] for c in checks}) != len(checks):
        return None
    try:
        source_hash = output_hash(output)
        body = {
            "format": "persisted-validation-checks.v1",
            "source_output_sha256": source_hash,
            "source_stage": "VALIDATING",
            "reexecuted": False,
            "checks": {c["id"]: c for c in checks},
        }
        content = (
            json.dumps(body, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2) + "\n"
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None
    identity = json.dumps(["validation-evidence.v1", run_id, project_id, source_hash])
    ident = "art_" + hashlib.sha256(identity.encode()).hexdigest()[:32]
    return EvidenceSnapshot(ident, source_hash, content, hashlib.sha256(content).hexdigest())


def recover_validation_evidence(session, blobs, run_id, source_output_id, *, actor, apply=False):
    """Explicit local maintenance operation. Caller owns the transaction.

    Only an idle run's current successful validation can be snapshotted. No
    workspace files, model calls, approval changes or historical output edits.
    """
    run = session.scalar(select(TaskRunRow).where(TaskRunRow.id == run_id).with_for_update())
    source = session.get(StageOutputRow, source_output_id)
    if (
        run is None
        or run.status not in {"WAITING_APPROVAL", "PAUSED"}
        or run.current_node != "PAPER_WRITING"
        or source is None
        or source.run_id != run_id
        or source.node != "VALIDATING"
        or source.status != "current"
    ):
        raise ValueError("只能恢复论文阶段停靠运行的当前检验版本证据")
    step = session.get(StepRunRow, source.producer_step_id)
    latest = session.scalar(
        select(StepRunRow)
        .where(StepRunRow.run_id == run_id, StepRunRow.node == "VALIDATING")
        .order_by(StepRunRow.attempt.desc())
    )
    if step is None or latest is None or latest.id != step.id or step.status != "SUCCEEDED":
        raise ValueError("检验步骤已失效或尚未成功完成")
    spec = validation_snapshot(run_id, run.project_id, source.content)
    if spec is None or spec.source_hash != source.content_hash:
        raise ValueError("阶段记录无法核验，或缺少可恢复的检查项")
    execution = next(
        (
            event
            for event in session.scalars(
                select(DomainEventRow)
                .where(
                    DomainEventRow.run_id == run_id, DomainEventRow.event_type == "STEP_SUCCEEDED"
                )
                .order_by(DomainEventRow.seq.desc())
            )
            if event.payload.get("step_id") == step.id
        ),
        None,
    )
    if execution is None or output_hash(execution.payload.get("outputs")) != spec.source_hash:
        raise ValueError("阶段投影与原始执行事件不一致")
    code_id = source.content["robustness"].get("final_code_artifact")
    code = session.get(ArtifactRow, code_id) if code_id else None
    if (
        code is None
        or code.run_id != run_id
        or code.project_id != run.project_id
        or code.producer_step != step.id
        or code.status != "READY"
    ):
        raise ValueError("检验最终代码的运行归属或版本无效")
    row = session.get(ArtifactRow, spec.artifact_id)
    result = {
        "artifact_id": spec.artifact_id,
        "sha256": spec.sha256,
        "source_output_id": source.id,
        "source_output_sha256": spec.source_hash,
        "source_event_seq": execution.seq,
        "checks": len(source.content["robustness"]["checks"]),
        "created": False,
        "applied": False,
        "reexecuted": False,
    }
    if row is not None:
        if (
            row.run_id != run_id
            or row.project_id != run.project_id
            or row.producer_step != step.id
            or row.sha256 != spec.sha256
            or row.status != "READY"
            or row.name != spec.name
            or row.size_bytes != len(spec.content)
            or row.uri != f"local://{spec.sha256}/{spec.name}"
        ):
            raise ValueError("恢复产物登记与预期不一致")
        handle = blobs.open(spec.sha256)
        if handle is None:
            raise ValueError("已登记恢复产物内容缺失")
        with handle:
            if sha256_stream(handle) != spec.sha256:
                raise ValueError("已登记恢复产物内容损坏")
        result["applied"] = True
        return result
    if not apply:
        return result
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("恢复登记必须记录操作者")
    digest, size = blobs.put(spec.content)
    if digest != spec.sha256 or size != len(spec.content):
        raise ValueError("恢复内容存储校验失败")
    session.add(
        ArtifactRow(
            id=spec.artifact_id,
            run_id=run_id,
            project_id=run.project_id,
            kind="data",
            name=spec.name,
            uri=f"local://{digest}/{spec.name}",
            sha256=digest,
            size_bytes=size,
            media_type="application/json",
            producer_step=step.id,
            inputs=[code_id],
            status="READY",
            created_at=utcnow(),
        )
    )
    append_event(
        session,
        run_id,
        "run.log",
        {
            "kind": "stage_evidence_recovered",
            "actor": actor,
            "stage": "VALIDATING",
            **result,
            "created": True,
            "applied": True,
            "message": (
                "已从当前检验阶段记录恢复可查询的检查项快照；"
                "未重新执行实验或检验，未修改历史采用清单。"
            ),
        },
    )
    return {**result, "created": True, "applied": True}
