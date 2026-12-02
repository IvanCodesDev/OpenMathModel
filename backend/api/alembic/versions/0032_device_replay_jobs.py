"""Queue paired-device reproductions independently of the modeling workflow."""

import sqlalchemy as sa
from alembic import op

revision = "0032_device_replay_jobs"
down_revision = "0031_replay_verifications"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "device_replay_jobs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "run_id",
            sa.String(64),
            sa.ForeignKey("task_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "device_id", sa.String(64), sa.ForeignKey("executor_devices.id", ondelete="SET NULL")
        ),
        sa.Column(
            "stage_output_id",
            sa.String(64),
            sa.ForeignKey("stage_outputs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("stage_version", sa.Integer(), nullable=False),
        sa.Column("lane_id", sa.Text()),
        sa.Column("lane_key", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.BigInteger(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("retry_from", sa.Integer(), nullable=False),
        sa.Column("lease_hash", sa.String(64)),
        sa.Column("lease_until", sa.BigInteger(), nullable=False),
        sa.Column("language", sa.String(16)),
        sa.Column("code_sha256", sa.String(64)),
        sa.Column("task_sha256", sa.String(64)),
        sa.Column("result_sha256", sa.String(64)),
        sa.Column("error", sa.String(500)),
        sa.UniqueConstraint("stage_output_id", "lane_key", name="uq_device_replay_stage_lane"),
    )
    op.create_index(
        "ix_device_replay_claim",
        "device_replay_jobs",
        ["status", "language", "code_sha256", "created_at"],
    )
    op.create_index("ix_device_replay_run", "device_replay_jobs", ["run_id", "stage_version"])

    op.create_table(
        "device_replay_attempts",
        sa.Column(
            "job_id",
            sa.String(64),
            sa.ForeignKey("device_replay_jobs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("delivery", sa.Integer(), primary_key=True),
        sa.Column("device_id", sa.String(64), nullable=False),
        sa.Column("profile_sha256", sa.String(64), nullable=False),
        sa.Column("lease_hash", sa.String(64), nullable=False),
        sa.Column("claimed_at", sa.BigInteger(), nullable=False),
        sa.Column("ended_at", sa.BigInteger()),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("error", sa.String(500)),
    )


def downgrade():
    op.drop_table("device_replay_attempts")
    op.drop_table("device_replay_jobs")
