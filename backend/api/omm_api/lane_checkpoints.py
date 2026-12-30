"""Verify immutable lane evidence before offering checkpoints to the graph."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from omm_agent_core.models import ArtifactRef, StepRun, StepStatus
from omm_agent_core.states import TaskState
from omm_agent_skills.paper_evidence import source_repair_plan
from omm_agent_tools.run_memo import ExperimentTrialMemo
from omm_agent_tools.workspace import TaskWorkspace, WorkspaceViolation
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .blobstore import has_readable_local_content
from .stage_evidence import StageEvidenceReader, _selected_stage
from .stage_outputs import matches_artifact_ref


class LaneCheckpoints:
    def __init__(self, workspace: TaskWorkspace, reader: StageEvidenceReader) -> None:
        self.workspace = workspace
        self.reader = reader

    def digest(self, key: str) -> str | None:
        # Validation copies the experiment's workspace, not just its published tables.
        try:
            files = ExperimentTrialMemo.snapshot(self.workspace.existing_lane(key))
        except (OSError, WorkspaceViolation, RuntimeError):
            return None
        if files is None:
            return None
        return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()

    def _verified(
        self,
        step: StepRun,
        record: dict[str, Any],
        selected: set[str],
        registered: dict[str, ArtifactRef],
    ) -> bool:
        if step.state is TaskState.EXPERIMENTING:
            saved = record.get("workspace_sha256")
            if not saved or saved != self.digest(record["workspace"]):
                return False
        refs = {ref["artifact_id"]: ref for ref in record["artifacts"]}
        with Session(self.reader.bind) as session:
            for ident in selected:
                ref = ArtifactRef.from_dict(refs[ident])
                # A failed join may have stored a blob without publishing its row.
                if step.status is StepStatus.SUCCEEDED or ident in registered:
                    row = self.reader._row(session, ident)
                    if (
                        row is None
                        or registered.get(ident) != ref
                        or not matches_artifact_ref(row, ref)
                    ):
                        return False
                if not has_readable_local_content(
                    self.reader.blobs,
                    ref.uri,
                    ref.sha256,
                    verify_sha256=True,
                    expected_size=ref.size,
                ):
                    return False
        return True

    def verify(self, step: StepRun, paper: dict[str, Any] | None) -> set[str]:
        stage = step.state.value
        key = "sandbox_report" if step.state is TaskState.EXPERIMENTING else "robustness"
        blocked: set[str] = set()
        if paper is not None:
            plan = source_repair_plan(paper.get("source_evidence"))
            if not plan or plan["target_state"] != paper.get("source_repair_target"):
                return set()
            blocked = {p["artifact_id"] for p in plan["problems"] if p["stage"] == stage}
            if "" in blocked:
                return set()  # A stage-wide manifest defect has no reliable owner.

        candidates = set()
        registered = {ref.artifact_id: ref for ref in step.artifacts}
        known = set()
        for lane, record in step.lanes.items():
            body = record.get("outputs")
            problems: list[tuple[str, str, str, str]] = []
            selected = {item[1] for item in _selected_stage(stage, key, body, problems, lane)}
            known.update(selected)
            if not isinstance(body, dict) or problems or not selected or selected & blocked:
                continue
            report = body[key]
            if step.state is TaskState.EXPERIMENTING and report.get("status") != "passed":
                continue
            if step.state is TaskState.VALIDATING and report.get("executed") is False:
                continue
            try:
                if self._verified(step, record, selected, registered):
                    candidates.add(lane)
            except (OSError, SQLAlchemyError, ValueError, KeyError, TypeError, AttributeError):
                continue
        return candidates if blocked <= known else set()
