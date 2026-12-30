"""六阶段真实节点的最新成功输出 → 五类页面正文投影。

数据源是 ``run_domain_events``（执行事实来源，见 engine_glue.py 顶部说明）：
按 seq 顺序重放 STEP_STARTED/STEP_SUCCEEDED 事件，记录每个 step_id 归属的节点，
再把 STEP_SUCCEEDED 的 ``payload.outputs`` 按节点覆盖式收敛为「该节点最新一次
成功输出」——重试/退回重做时旧尝试的输出自然被新尝试覆盖。

模拟链路（sim-0.1，未配置自定义 API）的节点只产出 ``{"label": ...}``，不含
契约要求的字段：对应投影整体为 null（与各契约描述一致——「模拟链或阶段未
完成时该投影整体为 null」）。判定依据是各阶段节点 output_schema 的必填键
（profile_summary / plans / approach_summary / verdict / title），空值兜底
对象会违反契约硬约束（plans 的 minItems=1、verdict 的 enum）把接口打成 500。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from omm_agent_core import (
    WORK_SEQUENCE, AgentEvent, ArtifactRef, EventType, ReduceError, SequenceError,
    StepStatus, TransitionError, replay_events,
)
from omm_agent_core.validation import reconcile_assumptions, validation_decision
from omm_agent_skills.figures import figure_inventory
from omm_agent_skills.frozen_numbers import (
    NUMBER_PATTERN, normalize_number_token, rounds_to_allowed, section_measurements,
)
from omm_agent_skills.plan_tournament import verified_ledger
from omm_agent_tools.method_external import observation_status
from omm_contracts import (
    ApprovalDecisionType,
    ApprovalStatus,
    DatasetProfile,
    DeliveryManifest,
    DocumentDraft,
    ExperimentSummary,
    PlanProposal,
    ProblemFrame,
)
from omm_contracts.v1.plan_proposal import MethodEvidenceEntry, MethodExternalReview, PlanRole, PlanTournament

from .api_models import StageOutputs
from .blobstore import ArtifactBlobStore, has_readable_local_content
from .device_experiment_store import withdrawn_output_ids
from .evidence_recovery import validation_snapshot
from .stage_evidence import adopted_device_fingerprint
from .stage_versions import verified_stage_content
from .orm import (
    ApprovalRequestRow,
    ArtifactRow,
    DomainEventRow,
    StageOutputRow,
    StepRunRow,
    TaskRunRow,
)
from .serialize import artifact_file_name, as_utc, contract_artifact_kind, iso_z


def superseded_step_ids(steps: Iterable[StepRunRow]) -> set[str]:
    """同一节点多趟 step 里，除最近一趟（attempt 最大）之外的 step id。

    修订回合重做（ADR-0013）与失败重试都会让同一节点出现多趟；成果页与交付
    清单只列最近一趟产出的文件——审批门承诺的正是「原有成果由本轮新结果替换」，
    两轮产物并列（重名两两、数量翻倍）会让用户分不清哪份是现行的。旧趟的产物
    行与内容对象都还在库里（可审计、可经 /artifacts/{id}/download 直接取），
    只是不再列出。上传附件没有 producer_step，不受影响。
    """
    latest: dict[str, tuple[tuple[int, Any, str], str]] = {}
    seen: set[str] = set()
    for step in steps:
        seen.add(step.id)
        rank = (int(step.attempt or 0), step.created_at, step.id)
        current = latest.get(step.node)
        if current is None or rank > current[0]:
            latest[step.node] = (rank, step.id)
    return seen - {step_id for _, step_id in latest.values()}


def matches_artifact_ref(row: ArtifactRow, ref: ArtifactRef) -> bool:
    """The registered file must still be the exact output of the original lane."""
    return (
        row.producer_step == ref.producer_step and row.id == ref.artifact_id
        and row.uri == ref.uri and row.sha256 == ref.sha256 and row.size_bytes == ref.size
        and row.media_type == ref.media_type
        and row.kind == contract_artifact_kind(ref.kind, row.name)
    )


@dataclass(frozen=True)
class RestoredArtifact:
    """A checkpoint carried into a successful join, bound to its original producer."""

    lane_id: str
    ref: ArtifactRef
    origin_status: str

    def matches(
        self, row: ArtifactRow, origin: StepRunRow | None, current: StepRunRow | None,
    ) -> bool:
        ref = self.ref
        return (
            origin is not None and current is not None and current.status == "SUCCEEDED"
            and current.node == origin.node and current.attempt > origin.attempt
            and origin.status == self.origin_status
            and self.origin_status in ("FAILED", "SUCCEEDED")
            and row.run_id == origin.run_id == current.run_id
            and row.producer_step == origin.id and matches_artifact_ref(row, ref)
        )


def current_pass_artifacts(
    artifact_rows: Iterable[ArtifactRow], steps: Iterable[StepRunRow],
    stages: dict[str, StageState] | None = None,
) -> list[ArtifactRow]:
    """过滤掉被后一趟替换的产物（见 :func:`superseded_step_ids`）。"""
    step_list = list(steps)
    superseded = superseded_step_ids(step_list)
    if stages is not None:
        superseded.update(step.id for step in step_list
                          if step.node in stages and stages[step.node].step_id != step.id)
    # A checkpoint retains its original producer. Match only references republished
    # by this successful attempt, never every artifact from the failed attempt.
    by_id = {step.id: step for step in step_list}
    restored = {
        ident: (record, by_id.get(stage.step_id))
        for stage in (stages or {}).values() if stage.step_id and stage.step_id not in superseded
        for ident, record in stage.restored.items()
    }
    selected = []
    for row in artifact_rows:
        if row.id in restored:
            record, current = restored[row.id]
            if record.matches(row, by_id.get(row.producer_step or ""), current):
                selected.append(row)
        elif row.producer_step not in superseded:
            selected.append(row)
    return selected

_PROBLEM_ANALYSIS = "PROBLEM_ANALYSIS"
_DATA_PREPARATION = "DATA_PREPARATION"
_MODEL_PLANNING = "MODEL_PLANNING"
_EXPERIMENTING = "EXPERIMENTING"
_VALIDATING = "VALIDATING"
_PAPER_WRITING = "PAPER_WRITING"

#: 契约 verdict 枚举（experiment-summary / delivery-manifest 共用 $defs）。
_VERDICTS = frozenset({"pass", "concerns", "fail"})

#: 各节点「有契约实质内容」的判定键（读侧空投影与写侧落行共用同一门槛，
#: 见各节点 prompt output_schema 的必填键）：模拟节点只有 {"label"} 不落行。
REQUIRED_OUTPUT_KEYS: dict[str, str] = {
    _PROBLEM_ANALYSIS: "title",
    _DATA_PREPARATION: "profile_summary",
    _MODEL_PLANNING: "plans",
    _EXPERIMENTING: "approach_summary",
    _VALIDATING: "verdict",
    _PAPER_WRITING: "title",
}

#: stage_outputs 表的 schema_id：标注 content 是「该节点 outputs 原文」的形状
#: 版本；六类页面正文契约（dataset-profile.v1 等）由读侧投影组装，不在此处。
STAGE_OUTPUT_SCHEMA_IDS: dict[str, str] = {
    node: f"{node.lower().replace('_', '-')}.outputs.v1" for node in REQUIRED_OUTPUT_KEYS
}


class StageState:
    """一个节点的「最新成功输出」：outputs 随后续 STEP_SUCCEEDED 覆盖，count 计成功次数。

    step_id 是产出这一版的那一趟 step：审批请求的 ``evidence.requested_by_step``
    指向同一个 id，决策台账据此只认「对这一版方案」的确认（退回重做后是新趟、
    新审批，旧决策自然不再套用）。

    公开给 workspace_view 复用（执行计划的本题化文案同样以阶段最新输出为数据源）。
    """

    __slots__ = ("at", "count", "outputs", "restored", "step_id")

    def __init__(self) -> None:
        self.outputs: dict[str, Any] = {}
        self.at: Optional[datetime] = None
        self.count = 0
        self.step_id: Optional[str] = None
        self.restored: dict[str, RestoredArtifact] = {}


def _dt(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def invalidated_stages(event_type: str, payload: dict) -> tuple[str, ...]:
    if event_type in ("RUN_REDO", "RUN_RETRIED"):
        target = payload.get("target_state")
    elif event_type == "REVIEW_RESOLVED" and payload.get("approved") and payload.get("rerun"):
        target = payload.get("resume_state")
    else:
        return ()
    order = tuple(state.value for state in WORK_SEQUENCE)
    return order[order.index(target):] if target in order else ()


def replay_stage_outputs(
    session: Session, run_id: str, *, through_step: str | None = None,
) -> tuple[dict[str, StageState], dict[str, str]]:
    """重放领域事件：(节点 → 最新成功输出状态, step_id → 归属节点)。"""
    query = select(DomainEventRow).where(DomainEventRow.run_id == run_id)
    if through_step:
        # Historical replay must stop at the selected join, before a later redo.
        end = select(DomainEventRow.seq).where(
            DomainEventRow.run_id == run_id,
            DomainEventRow.event_type == "STEP_SUCCEEDED",
            DomainEventRow.payload["step_id"].as_string() == through_step,
        ).order_by(DomainEventRow.seq).limit(1).scalar_subquery()
        query = query.where(DomainEventRow.seq <= end)
    rows = session.scalars(query.order_by(DomainEventRow.seq)).all()

    step_nodes: dict[str, str] = {}
    stages: dict[str, StageState] = {}
    retries: dict[str, str] = {}
    joined: dict[str, list[str]] = {}
    for row in rows:
        payload = row.payload or {}
        for node in invalidated_stages(row.event_type, payload):
            state = stages.setdefault(node, StageState())
            state.outputs, state.at, state.step_id = {}, _dt(row.created_at), None
        if row.event_type == "STEP_STARTED":
            step_id = payload.get("step_id")
            node = payload.get("state")
            if step_id is not None and node is not None:
                step_nodes[str(step_id)] = str(node)
                origin = payload.get("resume_lanes_from")
                if isinstance(origin, str) and origin:
                    retries[str(step_id)] = origin
                if payload.get("lane_order"):
                    stage = stages.setdefault(str(node), StageState())
                    stage.outputs, stage.at, stage.step_id = {}, _dt(row.created_at), None
            continue
        if row.event_type == "STEP_SUCCEEDED":
            step_id = str(payload.get("step_id"))
            node = step_nodes.get(step_id)
            if node is None:
                continue
            state = stages.setdefault(node, StageState())
            state.outputs = dict(payload.get("outputs") or {})
            state.at = _dt(row.created_at)
            state.count += 1
            state.step_id = step_id
            if step_id in retries and isinstance(payload.get("artifact_ids"), list):
                joined[step_id] = _strs(payload["artifact_ids"])
    if any(stage.step_id in joined for stage in stages.values()):
        _restore_checkpoint_artifacts(run_id, rows, stages, retries, joined)
    return stages, step_nodes


def overlay_stage_output_rows(
    session: Session, run_id: str, stages: dict[str, StageState]
) -> None:
    """stage_outputs 表的 current 行覆盖事件重放结果（表是版本化的持久事实）。

    旧运行没有行（表晚于运行上线）→ 重放结果原样保留；新运行两者一致，
    表行额外带上跨重试的版本号（count=version，superseded 历史可审计）。
    """
    rows = session.execute(
        select(StageOutputRow).where(
            StageOutputRow.run_id == run_id,
            StageOutputRow.status == "current",
        ).order_by(StageOutputRow.version.desc())
    ).scalars()
    seen: set[str] = set()
    for row in rows:
        if row.node in seen:
            continue  # An older current flag must never restore another attempt.
        seen.add(row.node)
        state = stages.setdefault(row.node, StageState())
        if state.at is not None and state.step_id is None:
            continue  # Historical databases may still mark a withdrawn version current.
        if state.step_id and row.producer_step_id and state.step_id != row.producer_step_id:
            continue
        try:
            content = dict(verified_stage_content(row))
        except ValueError:
            # A damaged persisted copy cannot replace the last success event.
            # Explicit version reads and replay still reject that copy.
            continue
        if state.restored and content != state.outputs:
            state.restored.clear()
        state.outputs = content
        state.at = as_utc(row.created_at)
        state.count = max(state.count, int(row.version))
        if row.producer_step_id:
            state.step_id = str(row.producer_step_id)


def _strs(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    return [str(v) for v in values]


def problem_frame(run_id: str, state: Optional[StageState]) -> Optional[ProblemFrame]:
    """读题正文投影（problem-frame.v1，H1）。

    门槛=objectives 在场（prompt v5 起 required；只有 title 的远古输出投影为
    null）。subquestions 是 v6 新增字段——旧运行未产出时如实给空列表（契约
    required 但允许空，消费方以空列表理解「未分解」）。
    """
    if state is None:
        return None
    outputs = state.outputs
    if "title" not in outputs or "objectives" not in outputs:
        return None
    subquestions = []
    for entry in outputs.get("subquestions") or []:
        if not isinstance(entry, dict):
            continue
        subquestions.append(
            {
                "id": str(entry.get("id") or ""),
                "text": str(entry.get("text") or ""),
                "depends_on": _strs(entry.get("depends_on")),
            }
        )
    return ProblemFrame(
        run_id=run_id,
        title=str(outputs.get("title") or ""),
        problem_type=str(outputs.get("problem_type") or ""),
        objectives=_strs(outputs.get("objectives")),
        constraints=_strs(outputs.get("constraints")),
        data_requirements=_strs(outputs.get("data_requirements")),
        key_assumptions=_strs(outputs.get("key_assumptions")),
        subquestions=subquestions,
        updated_at=iso_z(state.at),
    )


_CLEANING_STATUSES = frozenset({"passed", "failed"})


def _non_negative_int(value: Any) -> int:
    """标记行数字 → 契约的非负整数；bool / 负数 / 非数值一律归 0（不编数字）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


#: 清洗产物角色（契约 enum cleaning_output_role）与清洗脚本的登记文件名（nodes.py 发布回调同一口径）。
_CLEANING_ROLE_DATA = "cleaned_data"
_CLEANING_ROLE_SCRIPT = "script"
_CLEANING_ROLE_FIGURE = "figure"
_CLEANING_ROLE_OTHER = "other"
_CLEANING_SCRIPT_NAME = "cleaning.py"
#: G2 数据确认闸门在审批表里的样子（nodes.py `_g2_review` 的 review_meta：evidence.gate = "G2"）。
_G2_GATE = "G2"


def _cleaning_output_role(row: ArtifactRow) -> str:
    name = artifact_file_name(row)
    if row.kind == "code" or name == _CLEANING_SCRIPT_NAME:
        return _CLEANING_ROLE_SCRIPT
    if contract_artifact_kind(row.kind, row.name) == "table":
        return _CLEANING_ROLE_DATA
    if row.kind == "figure":
        return _CLEANING_ROLE_FIGURE
    return _CLEANING_ROLE_OTHER


def _adopted_artifact_ids(report: Any) -> set[str] | None:
    """Only the chosen wave's registered outputs and final script, or None for legacy reports."""
    if not isinstance(report, Mapping) or "adopted_artifacts" not in report:
        return None
    adopted, produced = report.get("adopted_artifacts"), report.get("produced_artifacts")
    allowed = {
        ident for ident in adopted if isinstance(ident, str) and ident in produced
    } if isinstance(adopted, list) and isinstance(produced, list) else set()
    code = report.get("final_code_artifact")
    if isinstance(code, str) and code:
        allowed.add(code)
    return allowed


def _restore_checkpoint_artifacts(
    run_id: str, rows: Iterable[DomainEventRow], stages: dict[str, StageState],
    retries: dict[str, str], joined: dict[str, list[str]],
) -> None:
    """Use the engine's retry validation, including multiple successive lane failures."""
    try:
        snapshot = replay_events(run_id, "", (
            AgentEvent(row.run_id, row.seq, EventType(row.event_type), row.payload, row.created_at)
            for row in rows
        ))
    except (
        ReduceError, SequenceError, TransitionError, ValueError, TypeError, KeyError, AttributeError,
    ):
        # Incomplete history cannot justify including any superseded artifact.
        return
    steps = {step.step_id: step for step in snapshot.steps}
    if len(steps) != len(snapshot.steps):
        return
    for node, key in ((_EXPERIMENTING, "sandbox_report"), (_VALIDATING, "robustness")):
        state = stages.get(node)
        if not state or not state.step_id or state.step_id not in joined:
            continue
        step = steps.get(state.step_id)
        if not step or step.status is not StepStatus.SUCCEEDED or step.state.value != node:
            continue
        outputs = state.outputs.get("lane_outputs")
        workspaces = state.outputs.get("lane_workspaces")
        if not isinstance(outputs, dict) or not isinstance(workspaces, dict):
            continue
        adopted = _adopted_artifact_ids(state.outputs.get(key)) or set()
        adopted.intersection_update(joined[state.step_id])
        published = {ref.artifact_id: ref for ref in step.artifacts if ref.artifact_id in adopted}
        previous = steps.get(retries[state.step_id])
        if previous is None:
            continue
        for lane, record in previous.lanes.items():
            if step.lanes.get(lane) != record:
                continue
            body = outputs.get(lane)
            if (not isinstance(body, dict) or body != record.get("outputs")
                    or not record.get("workspace") or record["workspace"] != workspaces.get(lane)):
                continue
            # Locate the first attempt that actually ran this lane, not a
            # later failed attempt which itself resumed the same checkpoint.
            origin = previous
            while origin.step_id in retries:
                earlier = steps.get(retries[origin.step_id])
                if earlier is None or earlier.lanes.get(lane) != record:
                    break
                origin = earlier
            report = body.get(key)
            if isinstance(report, dict) and "adopted_artifacts" not in report:
                # Match join_lanes' legacy rule. Never widen an explicit empty adoption list.
                report = {**report, "adopted_artifacts": report.get("produced_artifacts")}
            chosen = _adopted_artifact_ids(report) or set()
            for raw in record.get("artifacts") or ():
                if not isinstance(raw, dict) or not isinstance(raw.get("artifact_id"), str):
                    continue
                ref = published.get(raw["artifact_id"])
                if (ref and ref.artifact_id in chosen and ref.producer_step == origin.step_id
                        and raw == ref.to_dict()):
                    state.restored[ref.artifact_id] = RestoredArtifact(
                        lane, ref, origin.status.value
                    )


def _cleaning_outputs(
    rows: Iterable[ArtifactRow], blobs: Optional[ArtifactBlobStore]
) -> list[dict[str, Any]]:
    """数据准备节点登记的产物 → 契约 ``cleaning_output[]``：清洗后数据表在前、脚本其后、探索性图件再后、
    其余最后；同角色按登记顺序。下载地址与成果清单同一判定（READY 且内容对象可读）。"""
    entries: list[tuple[int, int, dict[str, Any]]] = []
    order = {_CLEANING_ROLE_DATA: 0, _CLEANING_ROLE_SCRIPT: 1, _CLEANING_ROLE_FIGURE: 2, _CLEANING_ROLE_OTHER: 3}
    for index, row in enumerate(rows):
        role = _cleaning_output_role(row)
        downloadable = (
            blobs is not None
            and row.status == "READY"
            and has_readable_local_content(blobs, row.uri, row.sha256)
        )
        entries.append((order[role], index, {
            "artifact_id": row.id,
            "name": artifact_file_name(row),
            "role": role,
            "media_type": row.media_type or "application/octet-stream",
            "size_bytes": row.size_bytes,
            "sha256": _registered_sha256(row.sha256),
            "download_url": f"/api/v1/artifacts/{row.id}/download" if downloadable else None,
        }))
    return [entry for _, _, entry in sorted(entries, key=lambda item: (item[0], item[1]))]


def _cleaning_decision(
    state: StageState, approvals: Iterable[ApprovalRequestRow]
) -> Optional[dict[str, Any]]:
    """这一版清洗的 G2 决策（dataset-profile.v1 ``cleaning.decision``）。

    只认 ``evidence.gate == "G2"`` 且 ``requested_by_step`` 指向产出这一版的那一趟 step、
    已解决的审批；仍挂起 / 闸门未触发 → None。多条（理论上）取最晚解决的。
    """
    if not state.step_id:
        return None
    candidates: list[tuple[str, ApprovalRequestRow, dict[str, Any]]] = []
    for approval in approvals:
        if approval.status != ApprovalStatus.RESOLVED.value:
            continue
        evidence = approval.evidence if isinstance(approval.evidence, dict) else {}
        if str(evidence.get("gate") or "") != _G2_GATE:
            continue
        if str(evidence.get("requested_by_step") or "") != state.step_id:
            continue
        resolution = approval.resolution if isinstance(approval.resolution, dict) else {}
        option_id = str(resolution.get("option_id") or "")
        if not option_id:
            continue
        candidates.append((str(resolution.get("resolved_at") or ""), approval, resolution))
    if not candidates:
        return None
    resolved_at, approval, resolution = max(candidates, key=lambda item: item[0])
    comment = resolution.get("comment")
    return {
        "approval_id": approval.id,
        "option_id": str(resolution["option_id"]),
        "actor": str(resolution.get("actor") or "user"),
        "comment": comment.strip() if isinstance(comment, str) and comment.strip() else None,
        "resolved_at": resolved_at or iso_z(as_utc(approval.requested_at)),
    }


def _cleaning_report(
    raw: Any,
    outputs: Optional[list[dict[str, Any]]] = None,
    decision: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """数据节点的 ``cleaning`` 输出 → 契约 ``cleaning_report``（dataset-profile.v1）。

    节点写的是过程全貌（llm_calls / target_columns / 产物引用 / 波次…），契约只要
    结论：执行与否及原因、最终采用波的验收结论、影响面四个数字两张列表、清洗工程师
    自述、独立审稿结论。白名单投影——契约 ``additionalProperties=false``，任何未
    清洗的键都会把接口打成 500。

    - 未执行（工具 / 监督者 / 会话端口缺席、无数据文件、预算不足、子代理未完成）：
      status null、数字 0、列表空、summary 空、review null，reason 原样保留；
    - 执行：数字按标记行取非负整数，删行比例缺失时按前后行数重算并夹到 [0, 1]；
      status 越界归 failed；review 走 ``_review_report``；
    - ``outputs``（清洗产物：登记表确定性推导）与 ``decision``（G2 决策）由调用方算好传入：
      执行过才带产物，决策有就带（未执行时两者分别为空表 / null）；
    - ``figures``（清洗沙盒的探索性图件）按节点写的 ``cleaning.figures`` 经图件清单编号
      （``_data_figures``），未执行为空表；
    - 该字段出现之前的运行 / 模拟节点没有该键 → None（契约 null）。
    """
    if not isinstance(raw, dict):
        return None
    executed = raw.get("executed") is True
    if not executed:
        return {
            "executed": False,
            "status": None,
            "reason": str(raw.get("reason") or ""),
            "attempts": 0,
            "rows_before": 0,
            "rows_after": 0,
            "rows_deleted_ratio": 0.0,
            "imputed_columns": [],
            "imputed_target_columns": [],
            "summary": "",
            "review": None,
            "outputs": [],
            "decision": None,
            "figures": [],
        }
    rows_before = _non_negative_int(raw.get("rows_before"))
    rows_after = _non_negative_int(raw.get("rows_after"))
    ratio = raw.get("rows_deleted_ratio")
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
        ratio = (1.0 - rows_after / rows_before) if rows_before > 0 else 0.0
    status = str(raw.get("status") or "").strip().lower()
    return {
        "executed": True,
        "status": status if status in _CLEANING_STATUSES else "failed",
        "reason": "",
        "attempts": _non_negative_int(raw.get("attempts")),
        "rows_before": rows_before,
        "rows_after": rows_after,
        "rows_deleted_ratio": round(min(1.0, max(0.0, float(ratio))), 4),
        "imputed_columns": [c for c in _strs(raw.get("imputed_columns")) if c.strip()],
        "imputed_target_columns": [
            c for c in _strs(raw.get("imputed_target_columns")) if c.strip()
        ],
        "summary": str(raw.get("summary") or ""),
        "review": _review_report(raw.get("review")),
        "outputs": list(outputs or []),
        "decision": decision,
        "figures": _data_figures(raw),
    }


#: 数据准备图件的来源阶段（dataset-profile.v1 enum data_figure_stage）。
_DATA_FIGURE_STAGE = "DATA_PREPARATION"


def _data_figures(cleaning: Mapping[str, Any]) -> list[dict[str, Any]]:
    """节点 ``cleaning.figures``（清洗沙盒采集到的探索性图件）→ 契约 ``data_figure[]``。

    编号走论文节点同一张清单（``figure_inventory``：数据准备阶段的图最先编号、文件名去重），数据页、
    结果页与论文里的「图 N」因此指同一张图。artifact_id 空串归 null；来源阶段越界的条目剔除。
    """
    figures: list[dict[str, Any]] = []
    for item in figure_inventory({_DATA_FIGURE_STAGE: {"cleaning": dict(cleaning)}}):
        if str(item.get("source_stage") or "") != _DATA_FIGURE_STAGE:
            continue
        figures.append({
            "number": int(item["number"]),
            "name": str(item["name"]),
            "artifact_id": str(item.get("artifact_id") or "").strip() or None,
            "caption": str(item.get("caption") or ""),
            "source_stage": _DATA_FIGURE_STAGE,
        })
    return figures


#: 旧数据准备产出没有下发记录，按当时仅支持 CSV 的规则回读。
_STAGED_INPUT_SUFFIX = ".csv"
_STAGED_INPUT_BYTES_LIMIT = 10 * 1024 * 1024


def _data_inputs(
    params: Any,
    project_id: str,
    rows_by_id: Mapping[str, ArtifactRow],
    blobs: Optional[ArtifactBlobStore],
    staged_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """运行参数 ``attachment_metadata[]`` → 契约 ``data_input[]``（dataset-profile.v1 ``inputs``）。

    产物属于本项目才有大小、哈希和下载地址。数据准备记下成功下发的附件 id；
    历史产出没有这份记录时沿用原来的 CSV 规则。
    """
    entries = (params or {}).get("attachment_metadata") if isinstance(params, dict) else None
    if not isinstance(entries, list):
        return []
    inputs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        artifact_id = str(entry.get("artifact_id") or "").strip()
        name = str(entry.get("name") or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip()
        if not artifact_id or artifact_id in seen:
            continue
        seen.add(artifact_id)
        row = rows_by_id.get(artifact_id)
        same_project = row is not None and row.project_id == project_id
        downloadable = (
            same_project
            and blobs is not None
            and row.status == "READY"
            and has_readable_local_content(blobs, row.uri, row.sha256)
        )
        size = row.size_bytes if same_project else None
        inputs.append({
            "artifact_id": artifact_id,
            "name": name or (row.name if same_project else "") or artifact_id,
            "media_type": (row.media_type if same_project and row.media_type else None) or "application/octet-stream",
            "size_bytes": size,
            "sha256": _registered_sha256(row.sha256) if same_project else None,
            "download_url": f"/api/v1/artifacts/{artifact_id}/download" if downloadable else None,
            "staged": (same_project and artifact_id in staged_ids) if staged_ids is not None else bool(
                same_project
                and name.lower().endswith(_STAGED_INPUT_SUFFIX)
                and bool(row.sha256)
                and (size or 0) <= _STAGED_INPUT_BYTES_LIMIT
            ),
        })
    return inputs


def _dataset_profile(
    run_id: str,
    state: Optional[StageState],
    artifact_rows: Iterable[ArtifactRow] = (),
    blobs: Optional[ArtifactBlobStore] = None,
    approvals: Iterable[ApprovalRequestRow] = (),
    inputs: Optional[list[dict[str, Any]]] = None,
) -> Optional[DatasetProfile]:
    if state is None:
        return None
    outputs = state.outputs
    if "profile_summary" not in outputs:
        # sim 节点/旧运行：没有契约实质字段，该阶段视为「尚无可用正文」
        return None
    datasets = []
    for entry in outputs.get("datasets") or []:
        if not isinstance(entry, dict):
            continue
        datasets.append(
            {
                "name": str(entry.get("name") or ""),
                "source": str(entry.get("source") or ""),
                "fields": _strs(entry.get("fields")),
                "quality_risks": _strs(entry.get("quality_risks")),
            }
        )
    # A single step may have several repair waves, each with an orders.csv and
    # a cleaning.py. Keep the approved wave inspectable even if G2 chose raw.
    selected = _adopted_artifact_ids(outputs.get("cleaning"))
    current_rows = [row for row in artifact_rows if selected is None or row.id in selected]
    return DatasetProfile(
        run_id=run_id,
        profile_summary=str(outputs.get("profile_summary") or ""),
        datasets=datasets,
        preparation_steps=_strs(outputs.get("preparation_steps")),
        missing_value_strategy=outputs.get("missing_value_strategy"),
        outlier_strategy=outputs.get("outlier_strategy"),
        derived_features=_strs(outputs.get("derived_features")),
        # 清洗执行结论 + 独立审稿（§8.4 第三个沙盒消费方）；该字段出现之前的运行 → null。
        # 清洗产物（cleaned/ 数据表 + cleaning.py）与 G2 决策由登记表 / 审批表确定性推导。
        cleaning=_cleaning_report(
            outputs.get("cleaning"),
            outputs=_cleaning_outputs(current_rows, blobs),
            decision=_cleaning_decision(state, approvals),
        ),
        # 下发给数据阶段的原始数据文件（运行参数附件 → 产物登记表；调用方算好传入，缺省空表）
        inputs=list(inputs or []),
        updated_at=iso_z(state.at),
    )


def _plan_proposal(
    run_id: str,
    state: Optional[StageState],
    approvals: Iterable[ApprovalRequestRow] = (),
) -> Optional[PlanProposal]:
    if state is None:
        return None
    outputs = state.outputs
    plans = []
    for entry in outputs.get("plans") or []:
        if not isinstance(entry, dict):
            continue
        # 角色由归约确定，不能从编号、锦标赛推荐或最终采用的方案倒推。
        role = next((item for item in PlanRole if item.value == entry.get("role")), None)
        condition = entry.get("fallback_condition")
        if role != PlanRole.fallback or not isinstance(condition, str):
            condition = ""
        plans.append(
            {
                "id": str(entry.get("id") or ""),
                "name": str(entry.get("name") or ""),
                "role": role,
                "fallback_condition": condition.strip() or None,
                "approach": str(entry.get("approach") or ""),
                "steps": _strs(entry.get("steps")),
                "risks": _strs(entry.get("risks")),
                "language": _language_or_none(entry.get("language")),
            }
        )
    if not plans:
        # sim 节点或退化输出：契约要求 plans 至少一项（minItems=1），空表投影为 null
        return None
    plan_ids = {plan["id"] for plan in plans if plan["id"]}
    recommended_plan_id = str(outputs.get("recommended_plan_id") or "")
    tournament = None
    if verified_ledger(raw := outputs.get("tournament"), plans, recommended_plan_id):
        try:
            tournament = PlanTournament.model_validate(raw)
        except ValidationError:
            pass
    return PlanProposal(
        run_id=run_id,
        plans=plans,
        recommended_plan_id=recommended_plan_id,
        rationale=outputs.get("rationale"),
        assumptions=_assumptions(outputs.get("assumptions"), plan_ids),
        symbols=_symbols(outputs.get("symbols"), plan_ids),
        method_evidence=_method_evidence(outputs.get("method_evidence"), plan_ids),
        tournament=tournament,
        decision=_plan_decision(
            state, approvals, [plan["id"] for plan in plans], recommended_plan_id
        ),
        updated_at=iso_z(state.at),
    )


def _method_evidence(raw: Any, plan_ids: set[str]) -> list[MethodEvidenceEntry] | None:
    """Project the recorded version without looking up the current knowledge snapshot."""
    if not isinstance(raw, list):
        return None
    evidence = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        try:
            item = MethodEvidenceEntry.model_validate({**row, "external_reviews": None})
        except ValidationError:
            continue
        cited_by = [key for key in item.cited_by if key in plan_ids or key in ("user", "rationale")]
        if cited_by:
            reviews = None
            if isinstance(row.get("external_reviews"), list):
                reviews = []
                for record in row["external_reviews"]:
                    try:
                        review = MethodExternalReview.model_validate(record)
                        status = observation_status([o.model_dump() for o in review.observations])
                    except ValueError:
                        continue
                    if status == review.status.value:
                        reviews.append(review)
            evidence.append(item.model_copy(update={"cited_by": cited_by, "external_reviews": reviews}))
    return evidence


def _language_or_none(value: Any) -> Optional[str]:
    """方案卡实现语言：节点已归一到小写标识；旧运行没有该键 → null（消费者按 python 理解）。"""
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return None


#: G1 决策台账里算「正向确认」的选项：采用推荐案 / 改用某备选案。拒绝导致重做，
#: 不是对这一版方案的决策（与 omm_agent_skills.nodes 的 G1 选项 id 同一口径）。
_G1_DECISION_TYPE = ApprovalDecisionType.confirm_plan.value
_G1_RESOLVED = ApprovalStatus.RESOLVED.value
_G1_APPROVE_OPTION_ID = "approve"
_G1_ADOPT_OPTION_PREFIX = "adopt:"


def _plan_decision(
    state: StageState,
    approvals: Iterable[ApprovalRequestRow],
    plan_ids: list[str],
    recommended_plan_id: str,
) -> Optional[dict[str, Any]]:
    """这一版方案的 G1 决策（plan-proposal.v1 ``decision``）。

    只认 ``confirm_plan`` 且已解决、``evidence.requested_by_step`` 指向产出这一版
    的那一趟 step 的审批——同一趟不会挂两次审批，多条（理论上）取最晚解决的。
    ``chosen_plan_id`` 复现 ``chosen_plan`` 的选案规则（adopt 目标在表内 → 它；
    否则推荐案；否则首案），前端与下游节点因此看到同一个方案。
    """
    if not state.step_id or not plan_ids:
        return None
    candidates: list[tuple[str, ApprovalRequestRow, dict[str, Any]]] = []
    for approval in approvals:
        if approval.decision_type != _G1_DECISION_TYPE or approval.status != _G1_RESOLVED:
            continue
        evidence = approval.evidence if isinstance(approval.evidence, dict) else {}
        if str(evidence.get("requested_by_step") or "") != state.step_id:
            continue
        resolution = approval.resolution if isinstance(approval.resolution, dict) else {}
        option_id = str(resolution.get("option_id") or "")
        if option_id != _G1_APPROVE_OPTION_ID and not option_id.startswith(_G1_ADOPT_OPTION_PREFIX):
            continue
        candidates.append((str(resolution.get("resolved_at") or ""), approval, resolution))
    if not candidates:
        return None
    resolved_at, approval, resolution = max(candidates, key=lambda item: item[0])
    option_id = str(resolution["option_id"])
    chosen = option_id[len(_G1_ADOPT_OPTION_PREFIX):] if option_id.startswith(_G1_ADOPT_OPTION_PREFIX) else ""
    if chosen not in plan_ids:
        chosen = recommended_plan_id if recommended_plan_id in plan_ids else plan_ids[0]
    comment = resolution.get("comment")
    return {
        "approval_id": approval.id,
        "option_id": option_id,
        "chosen_plan_id": chosen,
        "actor": str(resolution.get("actor") or "user"),
        "comment": comment.strip() if isinstance(comment, str) and comment.strip() else None,
        "resolved_at": resolved_at or iso_z(as_utc(approval.requested_at)),
    }


#: 假设表 / 符号表的契约枚举（plan-proposal.v1 $defs.assumption / $defs.symbol）。
_ASSUMPTION_IMPACTS = frozenset({"low", "medium", "high"})
_ASSUMPTION_STATUSES = frozenset({"confirmed", "to_verify", "critical"})
_SYMBOL_KINDS = frozenset({"set", "parameter", "variable", "objective", "other"})
_GLOBAL_SCOPE = "global"


def _text_or_none(value: Any) -> Optional[str]:
    """可空文本列（unit / range）：非字符串或空白 → null。"""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _assumptions(raw: Any, plan_ids: set[str]) -> Optional[list[dict[str, Any]]]:
    """节点 outputs.assumptions → 契约 assumption[]（H3 切片 2）。

    键不存在（切片 2 之前的运行、无监督者的单次调用路径）或规范化失败写下的 null
    → null；畸形条目（缺 id / text、枚举值不在契约内）逐条剔除——契约
    additionalProperties=false 且枚举硬约束，透传等于让一条脏数据把整个接口打成
    500。scope 不是 "global" 也不是现有方案 id 时归为全局：方案被归约改名后，
    假设本身仍是有效信息，不因归属对不上而丢。
    """
    if not isinstance(raw, list):
        return None
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        entry_id = str(item.get("id") or "").strip()
        text = str(item.get("text") or "").strip()
        impact = item.get("impact")
        status = item.get("status")
        if not entry_id or not text:
            continue
        if impact not in _ASSUMPTION_IMPACTS or status not in _ASSUMPTION_STATUSES:
            continue
        scope = str(item.get("scope") or "").strip()
        if scope not in plan_ids:
            scope = _GLOBAL_SCOPE
        entries.append(
            {
                "id": entry_id,
                "text": text,
                "scope": scope,
                "basis": str(item.get("basis") or ""),
                "impact": impact,
                "status": status,
            }
        )
    return entries


def _symbols(raw: Any, plan_ids: set[str]) -> Optional[list[dict[str, Any]]]:
    """节点 outputs.symbols → 契约 symbol[]（同上：缺省 null、畸形剔除）。

    plan_id 对不上现有方案时归为共享（null）；符号两侧若残留 ``$`` 定界一并剥掉，
    前端按行内公式统一包一层。
    """
    if not isinstance(raw, list):
        return None
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or "").strip().strip("$").strip()
        definition = str(item.get("definition") or "").strip()
        kind = item.get("kind")
        if not symbol or not definition or kind not in _SYMBOL_KINDS:
            continue
        plan_id = item.get("plan_id")
        plan_id = str(plan_id).strip() if isinstance(plan_id, str) and plan_id.strip() in plan_ids else None
        entries.append(
            {
                "symbol": symbol,
                "kind": kind,
                "definition": definition,
                "unit": _text_or_none(item.get("unit")),
                "range": _text_or_none(item.get("range")),
                "plan_id": plan_id,
            }
        )
    return entries


def _number_or_none(value: Any) -> Optional[float]:
    """标记行里的数值；bool 是 int 的子类但不算数字，其它非数值一律 null。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _threshold(value: Any) -> Any:
    """阈值允许数值或脚本给出的文字口径（如「≤ 0.05」）；空串 / 其它类型 → null。"""
    number = _number_or_none(value)
    if number is not None:
        return number
    if isinstance(value, str) and value.strip():
        return value
    return None


_REVIEW_VERDICTS = frozenset({"accept", "reject"})
_REVIEW_SEVERITIES = frozenset({"blocker", "major", "minor"})


def _review_report(raw: Any) -> Optional[dict[str, Any]]:
    """生成者-评审者环的 ``review`` 输出 → 契约 ``review_report``（experiment-summary.v1）。

    实验节点 ``outputs["review"]`` 与验证节点 ``robustness["review"]`` 同一形状
    （nodes._run_review_loop）：未执行 ``{executed: false, reason, llm_calls[, rounds,
    rerun]}``；已执行还带 verdict / findings / blockers / summary / rerun / stalemate。
    契约九键全必填且 additionalProperties=false：未执行形状补齐空值；过程字段
    （llm_calls、rerun 的 metrics / diff）剔除；意见逐条清洗（无 issue 剔除、
    severity 枚举外按 minor、缺 id 按序补）；``blockers`` 按投影后的意见重算。
    审稿环之前的运行与模拟节点没有该键 → null（契约允许）。
    """
    if not isinstance(raw, dict):
        return None
    executed = raw.get("executed") is True
    findings: list[dict[str, Any]] = []
    if executed:
        for index, entry in enumerate(raw.get("findings") or [], start=1):
            if not isinstance(entry, dict):
                continue
            issue = str(entry.get("issue") or "").strip()
            if not issue:
                continue
            severity = str(entry.get("severity") or "").strip().lower()
            findings.append(
                {
                    "id": str(entry.get("id") or "").strip() or f"R{index}",
                    "severity": severity if severity in _REVIEW_SEVERITIES else "minor",
                    "location": str(entry.get("location") or "").strip(),
                    "issue": issue,
                    "fix_hint": str(entry.get("fix_hint") or "").strip(),
                }
            )
    verdict = raw.get("verdict") if executed else None
    rounds = raw.get("rounds")
    rerun = raw.get("rerun")
    rerun_consistent: Optional[bool] = None
    if isinstance(rerun, dict) and rerun.get("executed") is True:
        rerun_consistent = rerun.get("consistent") is True
    return {
        "executed": executed,
        "verdict": verdict if verdict in _REVIEW_VERDICTS else None,
        "rounds": rounds if isinstance(rounds, int) and not isinstance(rounds, bool) and rounds >= 0 else 0,
        "findings": findings,
        "blockers": sum(1 for finding in findings if finding["severity"] == "blocker"),
        "summary": str(raw.get("summary") or "") if executed else "",
        "stalemate": raw.get("stalemate") is True,
        "rerun_consistent": rerun_consistent,
        "reason": str(raw.get("reason") or ""),
    }


def _positive_int_or_none(value: Any) -> Optional[int]:
    """正整数（bool 不算）；其它一律 None（轮次「不知道」就写 null，不编 0）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _round_check_refs(raw: Any) -> list[dict[str, Any]]:
    """跨轮对比里的检查引用列表 → 契约 ``round_check_ref[]``：缺 id 剔除、缺名回落 id。"""
    refs: list[dict[str, Any]] = []
    for entry in raw if isinstance(raw, list) else []:
        if not isinstance(entry, dict):
            continue
        check_id = str(entry.get("id") or "").strip()
        if not check_id:
            continue
        refs.append({"id": check_id, "name": str(entry.get("name") or check_id)})
    return refs


def _round_comparison(raw: Any) -> Optional[dict[str, Any]]:
    """验证节点 ``robustness["round_comparison"]``（nodes._round_comparison，s35）→ 契约
    ``round_comparison``（experiment-summary.v1，s40）。

    节点只在「回退目标覆盖检验 ∧ 上一轮 robustness 跑成且有未过项」时产出，三桶按检查 id
    求交；这里只做形状收敛：七键补齐、引用列表逐条清洗（缺 id 剔除）、``still_failing`` 的
    实测 / 阈值走与 ``robustness_check`` 相同的数值口径、``iteration`` 非正整数归 null、
    ``auto`` 强制布尔。首轮检验 / 旧运行没有该键 → null（契约允许）。
    """
    if not isinstance(raw, dict):
        return None
    still_failing: list[dict[str, Any]] = []
    for entry in raw.get("still_failing") if isinstance(raw.get("still_failing"), list) else []:
        if not isinstance(entry, dict):
            continue
        check_id = str(entry.get("id") or "").strip()
        if not check_id:
            continue
        still_failing.append(
            {
                "id": check_id,
                "name": str(entry.get("name") or check_id),
                "value": _number_or_none(entry.get("value")),
                "threshold": _threshold(entry.get("threshold")),
            }
        )
    return {
        "iteration": _positive_int_or_none(raw.get("iteration")),
        "auto": raw.get("auto") is True,
        "previous_total": _non_negative_int(raw.get("previous_total")),
        "previous_failed": _round_check_refs(raw.get("previous_failed")),
        "resolved": _round_check_refs(raw.get("resolved")),
        "still_failing": still_failing,
        "not_rechecked": _round_check_refs(raw.get("not_rechecked")),
    }


def _robustness_report(raw: Any) -> Optional[dict[str, Any]]:
    """验证节点 ``robustness`` 输出 → 契约 ``robustness_report``（experiment-summary.v1）。

    节点产出两种形状（ValidationNode._execute_checks）：未执行 ``{executed: false,
    reason}``（工具 / 监督者 / 会话出口 / 实验脚本 / 预算任一缺席）；已执行时还带
    过程字段（attempts / llm_calls / summary / failed_checks / final_code_artifact /
    produced_artifacts）。契约七键全必填且 additionalProperties=false：未执行形状
    补齐空值，过程字段剔除（活动流另有展示）。沙盒化之前的运行与模拟节点没有该键
    → null（契约允许）。计数按投影后的 checks 重算，保证 ``checks_total ==
    len(checks)`` 的契约不变量不受个别畸形项被剔除的影响。检验脚本的独立审稿
    （``review``，§8.4）与回退重做后的跨轮对比（``round_comparison``，s35 / s40）随
    报告一起投影为可选键；复跑未执行时两者都是 null（没跑就没有可比的本轮结果）。
    """
    if not isinstance(raw, dict):
        return None
    executed = raw.get("executed") is True
    checks: list[dict[str, Any]] = []
    if executed:
        for entry in raw.get("checks") or []:
            if not isinstance(entry, dict):
                continue
            check_id = str(entry.get("id") or "").strip()
            if not check_id or not isinstance(entry.get("passed"), bool):
                continue
            checks.append(
                {
                    "id": check_id,
                    "name": str(entry.get("name") or check_id),
                    "passed": entry["passed"],
                    "value": _number_or_none(entry.get("value")),
                    "threshold": _threshold(entry.get("threshold")),
                    **({"operator": entry["operator"].strip()}
                       if isinstance(entry.get("operator"), str) and entry["operator"].strip() else {}),
                    **{field: entry[field] for field in ("value_metric", "threshold_metric")
                       if isinstance(entry.get(field), str) and entry[field].strip()},
                    "detail": str(entry.get("detail") or ""),
                    # 该检查针对的模型假设（验证节点已按已知假设 id 归一化，
                    # 这里只挡住非字符串）；通用检查 / 旧运行 → null
                    "assumption_id": _text_or_none(entry.get("assumption_id")),
                }
            )
    status = raw.get("status") if executed else None
    return {
        "executed": executed,
        "status": str(status) if status is not None else None,
        "summary_text": str(raw.get("summary_text") or "") if executed else "",
        "checks": checks,
        "checks_total": len(checks),
        "checks_failed": sum(1 for check in checks if not check["passed"]),
        "reason": str(raw.get("reason") or ""),
        "review": _review_report(raw.get("review")),
        "round_comparison": _round_comparison(raw.get("round_comparison")) if executed else None,
    }


def _validation_report(state: Optional[StageState]) -> Optional[dict[str, Any]]:
    if state is None:
        return None
    outputs = reconcile_assumptions(state.outputs)
    if outputs.get("verdict") not in _VERDICTS:
        # sim 节点没有 verdict；契约 enum 不接受空串兜底，报告整体视为未产出
        return None
    checks = []
    for entry in outputs.get("checks") or []:
        if not isinstance(entry, dict):
            continue
        checks.append(
            {
                "name": str(entry.get("name") or ""),
                "result": str(entry.get("result") or ""),
                "note": str(entry.get("note") or ""),
            }
        )
    verdict, summary = validation_decision(outputs)
    return {
        "verdict": verdict,
        "checks": checks,
        "risks": _strs(outputs.get("risks")),
        "validation_summary": summary,
        "robustness": _robustness_report(outputs.get("robustness")),
    }


#: 实验 / 检验图件的来源阶段（experiment-summary.v1 enum experiment_figure_stage）。
_EXPERIMENT_FIGURE_STAGES = ("EXPERIMENTING", "VALIDATING")


def _experiment_figures(
    experimenting: StageState,
    validating: Optional[StageState],
    data_preparation: Optional[StageState] = None,
) -> list[dict[str, Any]]:
    """实验 / 检验节点写在 outputs 里的真实图件 → 契约 ``experiment_figure[]``。

    编号与论文节点的图件清单同一规则（``omm_agent_skills.figures.figure_inventory``：数据准备的
    探索性图最先、实验图其后、检验图再后、文件名去重、先到先得），结果页与论文里的「图 N」因此指
    同一张图——所以数据阶段的图也要进清单参与编号，只是不出现在实验投影里；论文阶段补画的图同理。
    artifact_id 空串归 null（页面据此不拼下载链接）；来源阶段越界的条目剔除。
    """
    prior: dict[str, Mapping[str, Any]] = {}
    if data_preparation is not None:
        prior["DATA_PREPARATION"] = data_preparation.outputs
    prior["EXPERIMENTING"] = experimenting.outputs
    if validating is not None:
        prior["VALIDATING"] = validating.outputs
    figures: list[dict[str, Any]] = []
    for item in figure_inventory(prior):
        stage = str(item.get("source_stage") or "")
        if stage not in _EXPERIMENT_FIGURE_STAGES:
            continue
        figures.append({
            "number": int(item["number"]),
            "name": str(item["name"]),
            "artifact_id": str(item.get("artifact_id") or "").strip() or None,
            "caption": str(item.get("caption") or ""),
            "source_stage": stage,
        })
    return figures


def _experiment_summary(
    run_id: str,
    experimenting: Optional[StageState],
    validating: Optional[StageState],
    data_preparation: Optional[StageState] = None,
) -> Optional[ExperimentSummary]:
    if experimenting is None:
        return None
    outputs = experimenting.outputs
    if "approach_summary" not in outputs:
        # sim 节点/旧运行：不是真实实验节点的产出，正文投影为 null
        return None
    validation = _validation_report(validating)
    updated_at = validating.at if (validating is not None and validating.at is not None) else experimenting.at
    return ExperimentSummary(
        run_id=run_id,
        approach_summary=str(outputs.get("approach_summary") or ""),
        metrics=dict(outputs.get("metrics") or {}),
        stdout_tail=str(outputs.get("stdout_tail") or ""),
        experiment_summary=str(outputs.get("experiment_summary") or ""),
        validation=validation,
        # 实验代码的独立审稿结论（§8.4 生成者-评审者环）；审稿环之前的运行 → null
        review=_review_report(outputs.get("review")),
        # 实验 / 检验沙盒真实落盘的图件（结果页图件展示的唯一图源）；数据阶段的探索性图参与编号
        figures=_experiment_figures(experimenting, validating, data_preparation),
        updated_at=iso_z(updated_at),
    )


#: 冻结清单条目允许的出处阶段（契约 enum；论文阶段自己不产数字）。
_FROZEN_SOURCE_STAGES = frozenset(
    {"DATA_PREPARATION", "MODEL_PLANNING", "EXPERIMENTING", "VALIDATING"}
)
#: 审计发现类型（契约 enum）：数值 / 图表 / 引用 / 事实冲突或核对未完成。
_AUDIT_FINDING_KINDS = frozenset(
    {"unsourced_number", "phantom_figure", "phantom_table", "unverified_citation",
     "semantic_inconsistency", "semantic_review_incomplete", "page_length", "page_review_incomplete", "evidence_gap"}
)
#: 真实图件的来源阶段（契约 enum）：实验 / 检验沙盒顺手画的图，与论文阶段按总编规划、
#: 只用本次运行真实数据补画的图（figure_render 第二步）。
_FIGURE_SOURCE_STAGES = frozenset({"DATA_PREPARATION", "EXPERIMENTING", "VALIDATING", "PAPER_WRITING"})
#: 引用条目的来源（契约 enum）：方案引用的知识库先例 / 用户提供并匹配到知识库的资料。
_REFERENCE_SOURCES = frozenset({"plan_citation", "user_reference", "web_research"})
#: 引用 key（`\cite{key}`）与记录级验证三态（契约 enum）。
_REFERENCE_KEY = re.compile(r"^[a-z_][a-z0-9_]*$")
_REFERENCE_VERIFICATIONS = frozenset({"source_verified", "title_matched", "unverified"})
_HTTP_URL = re.compile(r"^https?://\S+$")


def _positive_int(value: Any) -> Optional[int]:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        return None
    return value


def _references(raw: Any) -> Optional[list[dict[str, Any]]]:
    """节点 outputs.references → 契约 paper_reference[]（缺键 → null；畸形条目逐条剔除）。

    编号非正整数、标题为空、来源不在 enum 的条目剔除；url 不是 http(s) → null（编辑页不给
    可疑链接做成超链接）；card_id 空串 → null；cited 强制布尔。
    """
    if not isinstance(raw, list):
        return None
    references: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        number = _positive_int(item.get("number"))
        title = str(item.get("title") or "").strip()
        source = str(item.get("source") or "")
        if number is None or not title or source not in _REFERENCE_SOURCES:
            continue
        url = str(item.get("url") or "").strip()
        card_id = str(item.get("card_id") or "").strip()
        key = str(item.get("key") or "").strip()
        verification = str(item.get("verification") or "").strip()
        references.append(
            {
                "number": number,
                "title": title,
                "text": str(item.get("text") or "").strip() or title,
                "url": url if _HTTP_URL.match(url) else None,
                "source": source,
                "card_id": card_id or None,
                "cited": bool(item.get("cited")),
                # refs/ 文件化：稳定 key 与记录级验证状态（老运行没有 → null；脏值不透）
                "key": key if _REFERENCE_KEY.match(key) else None,
                "verification": verification if verification in _REFERENCE_VERIFICATIONS else None,
            }
        )
    return references


def _figures(raw: Any) -> Optional[list[dict[str, Any]]]:
    """节点 outputs.figures → 契约 paper_figure[]（缺键 → null；畸形条目逐条剔除）。

    编号非正整数、文件名为空、来源阶段不在 enum 的条目剔除；artifact_id 空串归 null
    （编辑页据此不解析成图，而不是拼出一个 404 的下载链接）。
    """
    if not isinstance(raw, list):
        return None
    figures: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        number = item.get("number")
        name = str(item.get("name") or "").strip()
        stage = str(item.get("source_stage") or "")
        if (
            not isinstance(number, int)
            or isinstance(number, bool)
            or number < 1
            or not name
            or stage not in _FIGURE_SOURCE_STAGES
        ):
            continue
        artifact_id = str(item.get("artifact_id") or "").strip()
        figures.append(
            {
                "number": number,
                "name": name,
                "artifact_id": artifact_id or None,
                "caption": str(item.get("caption") or ""),
                "source_stage": stage,
                "inserted": bool(item.get("inserted")),
            }
        )
    return figures


def _frozen_numbers(raw: Any) -> Optional[list[dict[str, Any]]]:
    """节点 outputs.frozen_numbers → 契约 frozen_number[]。

    键不存在（H5 之前的运行、回退单次生成之前的旧草稿）→ null；畸形条目
    （值不是数、缺 id、出处阶段不在 enum）逐条剔除——契约 additionalProperties=false，
    直接透传等于让一条脏数据把整个 stage-outputs 接口打成 500。
    """
    if not isinstance(raw, list):
        return None
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        entry_id = str(item.get("id") or "").strip()
        value = _number_or_none(item.get("value"))
        stage = str(item.get("source_stage") or "")
        if not entry_id or value is None or stage not in _FROZEN_SOURCE_STAGES:
            continue
        entries.append(
            {
                "id": entry_id,
                "label": str(item.get("label") or entry_id),
                "value": value,
                "source_stage": stage,
                "source_path": str(item.get("source_path") or ""),
            }
        )
    return entries


def _audit_findings(raw: Any) -> Optional[list[dict[str, Any]]]:
    """节点 outputs.audit_findings → 契约 audit_finding[]（同上：缺省 null、畸形剔除）。

    kind 不在契约 enum 里的条目剔除（透传会让 additionalProperties=false 的契约把整个
    接口打成 500）；新审计类型必须先进契约 enum 再进这张白名单。
    """
    if not isinstance(raw, list):
        return None
    findings: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "")
        if kind not in _AUDIT_FINDING_KINDS:
            continue
        findings.append(
            {
                "scope": str(item.get("scope") or ""),
                "kind": kind,
                "numbers": _strs(item.get("numbers")),
                "detail": str(item.get("detail") or ""),
            }
        )
    return findings


def _document_draft(run_id: str, state: Optional[StageState]) -> Optional[DocumentDraft]:
    if state is None:
        return None
    outputs = state.outputs
    if "title" not in outputs:
        # sim 节点/旧运行：没有论文契约字段，草稿投影为 null
        return None
    sections = []
    for entry in outputs.get("sections") or []:
        if not isinstance(entry, dict):
            continue
        sections.append(
            {
                "heading": str(entry.get("heading") or ""),
                "content": str(entry.get("content") or ""),
            }
        )
    return DocumentDraft(
        run_id=run_id,
        title=str(outputs.get("title") or ""),
        abstract=str(outputs.get("abstract") or ""),
        keywords=_strs(outputs.get("keywords")),
        sections=sections,
        version=max(state.count, 1),
        updated_at=iso_z(state.at),
        frozen_numbers=_frozen_numbers(outputs.get("frozen_numbers")),
        audit_findings=_audit_findings(outputs.get("audit_findings")),
        figures=_figures(outputs.get("figures")),
        references=_references(outputs.get("references")),
    )


_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def _registered_sha256(value: Any) -> Optional[str]:
    """产物登记哈希 → 契约 ``sha256``（64 位小写十六进制才认，其余 → null，不把脏值当哈希示人）。"""
    text = str(value or "").strip().lower()
    return text if _SHA256_HEX.match(text) else None


def _artifact_projection(
    row: ArtifactRow, producer_node: Optional[str], blobs: ArtifactBlobStore, *,
    verify_sha256: bool = False,
) -> dict[str, Any]:
    downloadable = row.status == "READY" and has_readable_local_content(
        blobs, row.uri, row.sha256, verify_sha256=verify_sha256, expected_size=row.size_bytes,
    )
    return {
        "id": row.id,
        "kind": contract_artifact_kind(row.kind, row.name),
        "name": row.name,
        "media_type": row.media_type or "application/octet-stream",
        "size_bytes": row.size_bytes,
        "status": row.status,
        "producer_node": producer_node,
        "download_url": f"/api/v1/artifacts/{row.id}/download" if downloadable else None,
        # 「文件 + 哈希」：交付清单直接带登记摘要（下载端点按同一值核验）
        "sha256": _registered_sha256(row.sha256),
    }


#: G4 定稿闸门在审批表里的样子（engine_glue REVIEW_REQUESTED：evidence.gate = "G4"）与
#: 两个选项 id（omm_agent_skills.nodes.G4_CONFIRM_OPTION_ID / G4_REDO_OPTION_ID 同一口径）。
_G4_GATE = "G4"
_G4_CONFIRM_OPTION_ID = "confirm_delivery"
_G4_REDO_OPTION_PREFIX = "redo:"
#: 交付状态（契约 enum）。
_DELIVERY_NOT_READY = "not_ready"
_DELIVERY_PENDING = "pending_confirmation"
_DELIVERY_CONFIRMED = "confirmed"
_DELIVERY_RETURNED = "returned_for_revision"
_DELIVERY_UNATTENDED = "unattended"


def _g4_approval(
    paper: StageState, approvals: Iterable[ApprovalRequestRow]
) -> Optional[ApprovalRequestRow]:
    """产出当前这一版论文的那一趟 step 挂的 G4 审批（多条取最晚请求的那条）。"""
    if not paper.step_id:
        return None
    matches = [
        approval
        for approval in approvals
        if isinstance(approval.evidence, dict)
        and str(approval.evidence.get("gate") or "") == _G4_GATE
        and str(approval.evidence.get("requested_by_step") or "") == paper.step_id
    ]
    if not matches:
        return None
    return max(matches, key=lambda approval: (as_utc(approval.requested_at) or datetime.min.replace(tzinfo=timezone.utc), approval.id))


def _delivery_status(approval: Optional[ApprovalRequestRow]) -> tuple[str, Optional[str], Optional[str]]:
    """G4 审批 → (交付状态, 确认时间, 用户备注)。"""
    if approval is None:
        return _DELIVERY_UNATTENDED, None, None
    resolution = approval.resolution if isinstance(approval.resolution, dict) else {}
    comment = resolution.get("comment")
    comment_text = comment.strip() if isinstance(comment, str) and comment.strip() else None
    if approval.status == ApprovalStatus.PENDING.value:
        return _DELIVERY_PENDING, None, None
    if approval.status == ApprovalStatus.RESOLVED.value:
        option_id = str(resolution.get("option_id") or "")
        if option_id == _G4_CONFIRM_OPTION_ID:
            if resolution.get("actor") == "harness":
                return _DELIVERY_UNATTENDED, None, None
            resolved_at = str(resolution.get("resolved_at") or "") or iso_z(as_utc(approval.requested_at))
            return _DELIVERY_CONFIRMED, resolved_at, comment_text
        if option_id.startswith(_G4_REDO_OPTION_PREFIX):
            return _DELIVERY_RETURNED, None, comment_text
    return _DELIVERY_NOT_READY, None, comment_text


def _check(check_id: str, label: str, passed: bool, detail: str) -> dict[str, Any]:
    return {"id": check_id, "label": label, "passed": bool(passed), "detail": detail}


def _paper_measurements(outputs: dict[str, Any]) -> set[str]:
    """复用审稿数值口径，过滤章节号、图号与引用，保留负号和科学计数法。"""
    parts = [str(outputs.get("abstract") or "")]
    for entry in outputs.get("sections") or []:
        if isinstance(entry, dict):
            parts.append("## " + str(entry.get("heading") or "").lstrip("# "))
            parts.append(str(entry.get("content") or ""))
    readings = set()
    for token in section_measurements("\n".join(parts)):
        # The frozen table has no units. A percent sign changes the scale of a bare number.
        match = NUMBER_PATTERN.match(token.removeprefix("-"))
        if match and not token.endswith("%"):
            readings.add(("-" if token.startswith("-") else "") + match[0])
    return readings


def _metric_present(value: float, readings: set[str]) -> bool:
    magnitude = normalize_number_token(str(value))
    if magnitude is None:
        return False
    exact = ("-" if value < 0 else "") + magnitude
    # Rounding is directional: the printed value may round the evidence, never the reverse.
    return exact in readings or any(rounds_to_allowed(token, (exact,)) for token in readings)


def _delivery_record(
    paper: Optional[StageState],
    approvals: Iterable[ApprovalRequestRow],
    artifacts: list[dict[str, Any]],
    paper_artifact_id: Optional[str],
    validation_verdict: Optional[str],
) -> Optional[dict[str, Any]]:
    """交付记录（delivery-manifest.v1 ``delivery``）：G4 状态 + 审计计数 + 五项确定性一致性检查 + 文件计数。

    只有真实论文草稿在场（PAPER_WRITING outputs 带 title）才有；模拟链 / 未到论文阶段 → null，
    不装作有交付记录。检查全是代码判定、如实给 passed 与依据，不经模型。
    """
    if paper is None or "title" not in paper.outputs:
        return None
    outputs = paper.outputs
    approval = _g4_approval(paper, approvals)
    status, confirmed_at, comment = _delivery_status(approval)

    frozen = _frozen_numbers(outputs.get("frozen_numbers"))
    findings = _audit_findings(outputs.get("audit_findings"))
    figures = _figures(outputs.get("figures")) or []
    references = _references(outputs.get("references")) or []
    by_kind: dict[str, int] = {}
    for finding in findings or []:
        by_kind[finding["kind"]] = by_kind.get(finding["kind"], 0) + 1
    audit: Optional[dict[str, Any]] = None
    if findings is not None:
        audit = {
            "findings_total": len(findings),
            "findings_by_kind": by_kind,
            "frozen_numbers_total": len(frozen or []),
            "figures_total": len(figures),
            "figures_inserted": sum(1 for figure in figures if figure["inserted"]),
            "references_total": len(references),
            "references_cited": sum(1 for reference in references if reference["cited"]),
        }

    by_id = {artifact["id"]: artifact for artifact in artifacts}
    ready_ids = {artifact["id"] for artifact in artifacts if artifact["download_url"]}

    checks: list[dict[str, Any]] = []
    paper_artifact = by_id.get(paper_artifact_id or "")
    if paper_artifact is not None and paper_artifact["download_url"]:
        digest = paper_artifact.get("sha256") or ""
        checks.append(_check(
            "paper_artifact_ready", "论文草稿产物可读且哈希对得上", True,
            f"{paper_artifact['name']}（{digest[:12]}…）" if digest else paper_artifact["name"],
        ))
    else:
        checks.append(_check(
            "paper_artifact_ready", "论文草稿产物可读且哈希对得上", False,
            "论文草稿产物缺失或内容对象不可读" if paper_artifact is None else f"{paper_artifact['name']} 未就绪、不可读或内容哈希、长度不一致",
        ))

    if findings is None:
        checks.append(_check("audit_clean", "终稿审计 0 发现", False, "论文未做终稿审计"))
    elif findings:
        summary = "、".join(f"{kind} {count} 处" for kind, count in sorted(by_kind.items()))
        checks.append(_check("audit_clean", "终稿审计 0 发现", False, f"终稿审计发现 {len(findings)} 处（{summary}）"))
    else:
        checks.append(_check("audit_clean", "终稿审计 0 发现", True, "数值、图表与引用审计 0 违规"))

    inserted = [figure for figure in figures if figure["inserted"]]
    if not inserted:
        checks.append(_check("figures_delivered", "已插入图件都有可下载产物", True, "本次运行的论文没有插入图件"))
    else:
        delivered = [figure for figure in inserted if figure["artifact_id"] in ready_ids]
        missing = [figure["name"] for figure in inserted if figure["artifact_id"] not in ready_ids]
        detail = f"{len(delivered)} / {len(inserted)} 张已插入图件有可下载产物"
        if missing:
            detail += f"；缺：{'、'.join(missing[:3])}{'…' if len(missing) > 3 else ''}"
        checks.append(_check("figures_delivered", "已插入图件都有可下载产物", not missing, detail))

    metrics = [entry for entry in (frozen or []) if entry["source_stage"] == "EXPERIMENTING"]
    if not metrics:
        checks.append(_check("metrics_in_paper", "实验指标出现在论文里", True, "冻结清单里没有实验指标"))
    else:
        readings = _paper_measurements(outputs)
        missing_ids = [entry["id"] for entry in metrics if not _metric_present(entry["value"], readings)]
        detail = f"{len(metrics) - len(missing_ids)} / {len(metrics)} 个实验指标出现在论文正文或摘要中"
        if missing_ids:
            detail += f"；未出现：{'、'.join(missing_ids[:3])}{'…' if len(missing_ids) > 3 else ''}"
        checks.append(_check("metrics_in_paper", "实验指标出现在论文里", not missing_ids, detail))

    checks.append(_check(
        "validation_reported", "检验结论在场", validation_verdict is not None,
        f"检验结论：{validation_verdict}" if validation_verdict else "检验阶段没有给出结论",
    ))

    return {
        "status": status,
        "paper_version": max(paper.count, 1),
        "approval_id": approval.id if approval is not None else None,
        "confirmed_at": confirmed_at,
        "comment": comment,
        "audit": audit,
        "checks": checks,
        "files_total": len(artifacts),
        "files_ready": len(ready_ids),
        "files_hashed": sum(1 for artifact in artifacts if artifact.get("sha256")),
    }


def _delivery_artifact_rows(
    run: TaskRunRow,
    stages: dict[str, StageState],
    rows: Iterable[ArtifactRow],
    approvals: Iterable[ApprovalRequestRow],
    inputs: Iterable[ArtifactRow] = (),
) -> list[ArtifactRow]:
    """Package adopted outputs and explicit inputs, not every sandbox repair wave.

    Historical records remain available through the artifact API.
    With G2 use_raw, only figures actually inserted in the paper are retained
    from cleaning, as document dependencies rather than adopted model inputs.
    """
    selected: dict[str, set[str] | None] = {}
    raw_steps: set[str] = set()
    paper = stages.get(_PAPER_WRITING)
    inventory = paper.outputs.get("figures") if paper else None
    figures = inventory if isinstance(inventory, list) else []
    # A completed writer publishes its approved inventory, including usable
    # figures that weren't inserted. Failed review waves stay in artifact history.
    # Older writers with no inventory cannot distinguish those two cases.
    paper_step = paper.step_id if paper and isinstance(inventory, list) else None
    approved_figures = {
        item["artifact_id"] for item in figures
        if isinstance(item, Mapping) and isinstance(item.get("artifact_id"), str)
    }
    inserted = {
        item.get("artifact_id") for item in figures
        if isinstance(item, Mapping) and item.get("inserted") is True
    }
    for node, key in ((_DATA_PREPARATION, "cleaning"),
                      (_EXPERIMENTING, "sandbox_report"), (_VALIDATING, "robustness")):
        state = stages.get(node)
        if state is None or not state.step_id:
            continue
        report = state.outputs.get(key)
        allowed = _adopted_artifact_ids(report)
        if node == _DATA_PREPARATION:
            decision = _cleaning_decision(state, approvals)
            if decision and decision["option_id"] == "use_raw":
                raw_steps.add(state.step_id)
                allowed = inserted if allowed is None else allowed & inserted
        selected[state.step_id] = allowed

    result: dict[str, ArtifactRow] = {}
    paper_scripts: set[str] = set()
    has_approved_plot = False
    validation = stages.get(_VALIDATING)
    recovered = validation_snapshot(run.id, run.project_id, validation.outputs) if validation else None
    for row in rows:
        if row.project_id != run.project_id or row.run_id != run.id:
            continue
        # 另存的 TeX、HTML 和 PDF 也可能带运行 ID，但没有论文生产步骤。
        # 题面等明确采用的原始附件由下方 inputs 按 ID 单独收录。
        if row.kind == "paper" and not row.producer_step:
            continue
        if row.producer_step in raw_steps and row.kind != "figure":
            continue
        if paper_step and row.producer_step == paper_step:
            if row.kind == "figure":
                if row.id not in approved_figures:
                    continue
                has_approved_plot = True
            elif row.kind == "code" and (row.name or "").startswith("paper_figures."):
                paper_scripts.add(row.id)
        allowed = selected.get(row.producer_step or "")
        is_snapshot = (recovered is not None and row.id == recovered.artifact_id
                       and row.producer_step == validation.step_id and row.sha256 == recovered.sha256)
        if allowed is None or row.id in allowed or is_snapshot:
            result[row.id] = row
    if not has_approved_plot:
        for script_id in paper_scripts:
            result.pop(script_id, None)
    for row in inputs:
        if row.project_id == run.project_id:
            result.setdefault(row.id, row)
    return list(result.values())


def _manuscript_id(
    run: TaskRunRow, paper: Optional[StageState], rows: list[ArtifactRow],
) -> str | None:
    if paper is None or not paper.step_id:
        return None
    drafts = [
        row for row in rows
        if row.run_id == run.id and row.project_id == run.project_id
        and row.producer_step == paper.step_id and row.kind == "paper"
        and row.media_type == "text/markdown"
    ]
    if "manuscript_artifact_id" in paper.outputs:
        bound = paper.outputs["manuscript_artifact_id"]
        return next((row.id for row in drafts if row.id == bound), None)
    # Old stages did not store the ID. Use the writer's filename, or its only
    # Markdown paper for older stores with a different filename.
    named = [row for row in drafts if (row.uri or "").rsplit("/", 1)[-1] == "paper-draft.md"]
    candidates = named or drafts
    return candidates[0].id if len(candidates) == 1 else None


def _delivered_device_executions(experiment: StageState | None) -> list[dict[str, Any]]:
    if experiment is None:
        return []
    branches = experiment.outputs.get("lane_outputs")
    parts = sorted(branches.items()) if isinstance(branches, dict) else [(None, experiment.outputs)]
    executions = []
    for lane, body in parts:
        if not isinstance(body, Mapping):
            continue
        fingerprint = adopted_device_fingerprint(body, body.get("language", "python"))
        if fingerprint is None or fingerprint.execution_device is None:
            continue
        device = fingerprint.execution_device
        executions.append({
            "lane_id": lane, "runtime": fingerprint.runtime, "runtime_version": fingerprint.version,
            **device.model_dump(mode="json", exclude={"output_directories", "system"}),
        })
    return executions


def _delivery_manifest(
    run: TaskRunRow,
    stages: dict[str, StageState],
    step_nodes: dict[str, str],
    artifact_rows: list[ArtifactRow],
    blobs: ArtifactBlobStore,
    approvals: Iterable[ApprovalRequestRow] = (),
) -> Optional[DeliveryManifest]:
    analysis = stages.get(_PROBLEM_ANALYSIS)
    experimenting = stages.get(_EXPERIMENTING)
    validating = stages.get(_VALIDATING)
    paper = stages.get(_PAPER_WRITING)

    problem_title = None
    if analysis is not None:
        title = str(analysis.outputs.get("title") or "").strip()
        problem_title = title or None

    # 只有真实实验节点的产出才算「实验已完成」；sim 实验不是真实实验，指标保持 null
    key_metrics = None
    if experimenting is not None and "approach_summary" in experimenting.outputs:
        key_metrics = dict(experimenting.outputs.get("metrics") or {})
    validation_verdict = validation_decision(validating.outputs)[0] if validating is not None else None
    if validation_verdict not in _VERDICTS:
        validation_verdict = None

    paper_artifact_id = _manuscript_id(run, paper, artifact_rows)
    artifacts = [
        _artifact_projection(
            row, step_nodes.get(row.producer_step or ""), blobs, verify_sha256=row.id == paper_artifact_id,
        )
        for row in artifact_rows
    ]

    paper_citation = None
    if paper is not None and "title" in paper.outputs:
        outputs = paper.outputs
        paper_citation = {
            "title": str(outputs.get("title") or ""),
            "abstract": outputs.get("abstract"),
            "keywords": _strs(outputs.get("keywords")),
            "artifact_id": paper_artifact_id,
        }

    has_content = (
        bool(artifacts)
        or problem_title is not None
        or key_metrics is not None
        or validation_verdict is not None
        or paper_citation is not None
    )
    if not has_content:
        return None

    times = [t for t in (as_utc(run.updated_at),) if t is not None]
    times.extend(t for t in (as_utc(state.at) for state in stages.values()) if t is not None)
    times.extend(t for t in (as_utc(row.created_at) for row in artifact_rows) if t is not None)

    return DeliveryManifest(
        run_id=run.id,
        problem_title=problem_title,
        artifacts=artifacts,
        key_metrics=key_metrics,
        device_executions=_delivered_device_executions(experimenting) or None,
        validation_verdict=validation_verdict,
        paper_citation=paper_citation,
        # 交付记录：G4 状态 + 审计计数 + 一致性检查 + 文件计数（真实论文在场才有）
        delivery=_delivery_record(paper, approvals, artifacts, paper_artifact_id, validation_verdict),
        updated_at=iso_z(max(times)) if times else iso_z(run.updated_at),
    )


def build_stage_outputs(
    session: Session, run: TaskRunRow, blobs: ArtifactBlobStore
) -> StageOutputs:
    outputs, _ = build_stage_projection(session, run, blobs)
    return outputs


def build_stage_projection(
    session: Session, run: TaskRunRow, blobs: ArtifactBlobStore
) -> tuple[StageOutputs, dict[str, StageState]]:
    """Let delivery resolve branch receipts from the same replay as its manifest."""
    stages, step_nodes = replay_stage_outputs(session, run.id)
    overlay_stage_output_rows(session, run.id, stages)
    steps = list(
        session.execute(select(StepRunRow).where(StepRunRow.run_id == run.id)).scalars()
    )
    # 交付清单只列每个节点最近一趟的产物：修订重做后旧趟成果不再并列
    artifact_rows = current_pass_artifacts(
        session.execute(
            select(ArtifactRow)
            .where(ArtifactRow.run_id == run.id)
            .order_by(ArtifactRow.created_at.asc(), ArtifactRow.id.asc())
        ).scalars(),
        steps, stages,
    )

    # G1 决策台账进方案投影：审批行是决策的持久事实（resolution 由动作层落库）
    approvals = list(
        session.execute(
            select(ApprovalRequestRow).where(ApprovalRequestRow.run_id == run.id)
        ).scalars()
    )

    # 清洗产物 = 数据准备节点最近一趟登记的产物（cleaned/ 数据表、cleaning.py）
    cleaning_rows = [
        row for row in artifact_rows
        if step_nodes.get(row.producer_step or "") == _DATA_PREPARATION
    ]
    # 原始数据输入 = 运行参数里的附件（项目级产物，不在 run 的产物表里）
    attachment_ids = [
        str(entry.get("artifact_id") or "")
        for entry in ((run.params or {}).get("attachment_metadata") or [])
        if isinstance(entry, dict) and str(entry.get("artifact_id") or "").strip()
    ]
    attachment_rows: dict[str, ArtifactRow] = {}
    if attachment_ids:
        attachment_rows = {
            row.id: row
            for row in session.execute(
                select(ArtifactRow).where(ArtifactRow.id.in_(attachment_ids))
            ).scalars()
        }

    # Device tasks can pin an input directly without adding it to the chat attachments.
    delivery_inputs = list(attachment_rows.values())
    experiment = stages.get(_EXPERIMENTING)
    baseline = experiment.outputs.get("device_baseline") if experiment else None
    spec = baseline.get("spec") if isinstance(baseline, Mapping) else None
    if isinstance(spec, Mapping) and isinstance(spec.get("input_id"), str):
        source = session.get(ArtifactRow, spec["input_id"])
        if (source and source.project_id == run.project_id and source.run_id in (None, run.id)
                and source.sha256 == spec.get("input_sha256")):
            delivery_inputs.append(source)
    withdrawn = withdrawn_output_ids(session, run.id)
    delivery_rows = [row for row in artifact_rows if row.id not in withdrawn]

    return StageOutputs(
        run_id=run.id,
        problem_frame=problem_frame(run.id, stages.get(_PROBLEM_ANALYSIS)),
        dataset_profile=_dataset_profile(
            run.id,
            stages.get(_DATA_PREPARATION),
            cleaning_rows,
            blobs,
            approvals,
            inputs=_data_inputs(
                run.params, run.project_id, attachment_rows, blobs,
                stages[_DATA_PREPARATION].outputs.get("staged_attachment_ids")
                if _DATA_PREPARATION in stages else None,
            ),
        ),
        plan_proposal=_plan_proposal(run.id, stages.get(_MODEL_PLANNING), approvals),
        experiment_summary=_experiment_summary(
            run.id, stages.get(_EXPERIMENTING), stages.get(_VALIDATING), stages.get(_DATA_PREPARATION)
        ),
        document_draft=_document_draft(run.id, stages.get(_PAPER_WRITING)),
        delivery_manifest=_delivery_manifest(
            run, stages, step_nodes,
            _delivery_artifact_rows(run, stages, delivery_rows, approvals, delivery_inputs),
            blobs, approvals,
        ),
    ), stages
