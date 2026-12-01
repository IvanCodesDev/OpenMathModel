"""Record paired-device capabilities and the profile used to claim a job."""

import sqlalchemy as sa
from alembic import op

revision = "0026_device_profiles"
down_revision = "0025_device_experiments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_run_domain_events_run_type_seq", "run_domain_events", ["run_id", "event_type", "seq"]
    )
    op.add_column("executor_devices", sa.Column("profile", sa.JSON(), nullable=True))
    op.add_column("executor_devices", sa.Column("last_seen_at", sa.BigInteger(), nullable=True))
    op.add_column("device_experiments", sa.Column("execution_receipt", sa.JSON(), nullable=True))
    op.add_column("device_experiments", sa.Column("workflow_wait", sa.Boolean(), nullable=True))
    op.create_table(
        "device_experiment_attempts",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "job_id",
            sa.String(64),
            sa.ForeignKey("device_experiments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("delivery", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("claimed_at", sa.BigInteger(), nullable=False),
        sa.Column("ended_at", sa.BigInteger()),
        sa.Column("execution_receipt", sa.JSON()),
        sa.Column("artifact_id", sa.String(64)),
        sa.Column("output_sha256", sa.String(64)),
        sa.Column("error", sa.String(500)),
        sa.Column("last_verification", sa.JSON()),
    )
    op.create_index("ix_device_attempt_job_id", "device_experiment_attempts", ["job_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_run_domain_events_run_type_seq", table_name="run_domain_events")
    op.drop_table("device_experiment_attempts")
    op.drop_column("device_experiments", "workflow_wait")
    op.drop_column("device_experiments", "execution_receipt")
    op.drop_column("executor_devices", "last_seen_at")
    op.drop_column("executor_devices", "profile")
