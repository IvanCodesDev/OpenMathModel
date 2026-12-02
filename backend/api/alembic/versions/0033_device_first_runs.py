"""Store first execution bundles and receipts under the owning run."""

import sqlalchemy as sa
from alembic import op

revision = "0033_device_first_runs"
down_revision = "0032_device_replay_jobs"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "device_first_runs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "run_id",
            sa.String(64),
            sa.ForeignKey("task_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "device_id",
            sa.String(64),
            sa.ForeignKey("executor_devices.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("lease_hash", sa.String(64)),
        sa.Column("lease_until", sa.BigInteger(), nullable=False),
        sa.Column("language", sa.String(16), nullable=False),
        sa.Column("task_sha256", sa.String(64), nullable=False),
        sa.Column("code_sha256", sa.String(64), nullable=False),
        sa.Column("package", sa.LargeBinary(), nullable=False),
        sa.Column("result", sa.LargeBinary()),
        sa.Column("result_sha256", sa.String(64)),
        sa.Column("retry_from", sa.Integer(), nullable=False),
        sa.Column("error", sa.String(500)),
        sa.Column("failure_reason", sa.String(16)),
        sa.UniqueConstraint("run_id", "device_id", "task_sha256", name="uq_first_run_target_task"),
    )
    op.create_index(
        "ix_first_run_claim", "device_first_runs", ["device_id", "status", "language", "created_at"]
    )


def downgrade():
    op.drop_table("device_first_runs")
