"""Bind a pending G4 or completed manuscript for review-only revision without starting a run."""

import argparse
import json

from omm_agent_core.models import AgentEvent, EventType
from omm_agent_core.reducer import replay_events
from omm_agent_skills.figures import figure_inventory
from omm_agent_skills.nodes import chosen_plan, reference_inventory
from omm_agent_skills.paper_revision import PREFIX, draft_fingerprint, existing_draft, latest_review_command
from omm_api.blobstore import LocalContentStore
from omm_api.config import Settings
from omm_api.db import Database
from omm_api.events import lock_run
from omm_api.orm import ApprovalRequestRow, DomainEventRow, RunNoteRow, StageOutputRow, TaskRunRow
from omm_api.run_control import record_run_note
from omm_api.stage_evidence import StageEvidenceReader
from sqlalchemy import select


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True)
    parser.add_argument("--source-output", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    cfg = Settings()
    db = Database(cfg.database_url)
    try:
        with db.session_factory() as session:
            run = lock_run(session, args.run) if args.apply else session.get(TaskRunRow, args.run)
            source = session.get(StageOutputRow, args.source_output)
            if (
                run is None
                or run.status not in {"WAITING_APPROVAL", "COMPLETED"}
                or source is None
                or source.run_id != run.id
                or source.node != "PAPER_WRITING"
                or source.status != "current"
            ):
                raise ValueError("需要当前G4待审批草稿或已完成运行的当前草稿")
            gate = session.scalar(
                select(ApprovalRequestRow).where(
                    ApprovalRequestRow.run_id == run.id, ApprovalRequestRow.status == "PENDING"
                )
            )
            if run.status == "COMPLETED" and gate is not None:
                raise ValueError("已完成运行仍有待处理审批")
            if run.status == "WAITING_APPROVAL" and (
                gate is None
                or not isinstance(gate.evidence, dict)
                or gate.evidence.get("gate") != "G4"
                or gate.evidence.get("requested_by_step") != source.producer_step_id
            ):
                raise ValueError("审批与草稿版本不一致")
            events = session.scalars(
                select(DomainEventRow)
                .where(DomainEventRow.run_id == run.id)
                .order_by(DomainEventRow.seq)
            ).all()
            snapshot = replay_events(
                run.id,
                run.project_id,
                [
                    AgentEvent(e.run_id, e.seq, EventType(e.event_type), e.payload, e.created_at)
                    for e in events
                ],
            )
            prior = snapshot.outputs
            if prior.get("PAPER_WRITING") != source.content:
                raise ValueError("草稿与执行事件不一致")
            command = PREFIX + draft_fingerprint(source.content)
            evidence = StageEvidenceReader(
                LocalContentStore(cfg.artifacts_dir), session.bind, run.id, run.project_id
            )(prior)
            refs = reference_inventory(
                prior, chosen_plan(prior["MODEL_PLANNING"], snapshot.review_decisions).get("id")
            )
            existing_draft(
                {"target_state": "PAPER_WRITING", "superseded": prior},
                [command],
                evidence,
                figure_inventory(prior),
                refs,
            )
            applied = False
            if args.apply:
                notes = session.scalars(
                    select(RunNoteRow.text)
                    .where(RunNoteRow.run_id == run.id, RunNoteRow.scope.in_(["global", "PAPER_WRITING"]))
                    .order_by(RunNoteRow.created_at.asc(), RunNoteRow.id.asc())
                )
                if latest_review_command(notes) != command:
                    record_run_note(session, run, command, scope="PAPER_WRITING")
                session.commit()
                applied = True
            print(
                json.dumps(
                    {
                        "source_output_id": source.id,
                        "draft_sha256": command[len(PREFIX) :],
                        "eligible": True,
                        "prepared": applied,
                        "started": False,
                    },
                    indent=2,
                )
            )
    finally:
        db.dispose()


if __name__ == "__main__":
    main()
