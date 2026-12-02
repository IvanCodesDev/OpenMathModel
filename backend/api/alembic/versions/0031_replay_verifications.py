"""Keep verified output hashes for each submitted offline experiment result."""

import sqlalchemy as sa
from alembic import op

revision = "0031_replay_verifications"
down_revision = "0030_device_execution_events"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "experiment_replay_verifications",
        sa.Column(
            "stage_output_id",
            sa.String(64),
            sa.ForeignKey("stage_outputs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("result_sha256", sa.String(64), primary_key=True),
        sa.Column("lane_id", sa.String(200)),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("report", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("experiment_replay_verifications")
