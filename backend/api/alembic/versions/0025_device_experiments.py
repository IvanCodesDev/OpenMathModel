"""Queue versioned numerical experiments on paired devices."""

import sqlalchemy as sa
from alembic import op

revision = "0025_device_experiments"
down_revision = "0024_device_probes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "device_experiments",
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
        sa.Column("spec_hash", sa.String(64), nullable=False),
        sa.Column("spec", sa.JSON(), nullable=False),
        sa.Column("artifact_id", sa.String(64)),
        sa.Column("output_sha256", sa.String(64)),
        sa.Column("error", sa.String(500)),
        sa.UniqueConstraint("run_id", "device_id", "spec_hash", name="uq_device_experiment_spec"),
    )
    op.create_index(
        "ix_experiment_claim", "device_experiments", ["device_id", "status", "created_at"]
    )


def downgrade() -> None:
    op.drop_table("device_experiments")
