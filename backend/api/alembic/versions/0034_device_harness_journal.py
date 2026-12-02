"""Checkpoint isolated tool invocations by step, lane and journal position."""

import sqlalchemy as sa
from alembic import op

revision = "0034_device_harness_journal"
down_revision = "0033_device_first_runs"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "device_harness_invocations",
        sa.Column(
            "run_id",
            sa.String(64),
            sa.ForeignKey("task_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "step_id",
            sa.String(64),
            sa.ForeignKey("step_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("lane_key", sa.String(64), primary_key=True),
        sa.Column("position", sa.Integer(), primary_key=True),
        sa.Column(
            "job_id",
            sa.String(64),
            sa.ForeignKey("device_first_runs.id", ondelete="CASCADE"),
            unique=True,
        ),
        sa.Column("request_hash", sa.String(64)),
        sa.Column("record", sa.JSON(none_as_null=True)),
        sa.Column("output_state", sa.JSON(none_as_null=True)),
        sa.Column("result", sa.JSON(none_as_null=True)),
    )


def downgrade():
    op.drop_table("device_harness_invocations")
