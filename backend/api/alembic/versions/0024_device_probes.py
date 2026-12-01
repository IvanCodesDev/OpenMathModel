"""Persist device pairing and leased environment probes."""

import sqlalchemy as sa
from alembic import op

revision = "0024_device_probes"
down_revision = "0023_paper_editor_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "executor_devices",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "owner", sa.String(32), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("pairing_hash", sa.String(64), unique=True),
        sa.Column("pairing_until", sa.BigInteger(), nullable=False),
        sa.Column("token_hash", sa.String(64), unique=True),
    )
    op.create_index("ix_executor_devices_owner", "executor_devices", ["owner"])
    op.create_table(
        "device_probes",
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
        sa.Column("result", sa.JSON()),
        sa.UniqueConstraint("run_id", "device_id", name="uq_probe_run_device"),
    )
    op.create_index("ix_probe_claim", "device_probes", ["device_id", "status", "created_at"])


def downgrade() -> None:
    op.drop_table("device_probes")
    op.drop_table("executor_devices")
