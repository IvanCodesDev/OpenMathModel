"""Stage bounded device output chunks until the result transaction commits."""

import sqlalchemy as sa
from alembic import op

revision = "0028_device_output_chunks"
down_revision = "0027_device_output_files"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("device_experiment_attempts", sa.Column("chunked_rows", sa.Boolean()))
    op.create_table(
        "device_output_chunks",
        sa.Column(
            "job_id",
            sa.String(64),
            sa.ForeignKey("device_experiments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("offset", sa.Integer(), primary_key=True),
        sa.Column("file_sha256", sa.String(64), nullable=False),
        sa.Column("total_size", sa.Integer(), nullable=False),
        sa.Column("lease_hash", sa.String(64), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("device_output_chunks")
    op.drop_column("device_experiment_attempts", "chunked_rows")
