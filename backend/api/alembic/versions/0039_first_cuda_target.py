"""Bind Harness GPU first runs to the image and device negotiated on claim."""

import sqlalchemy as sa
from alembic import op

revision = "0039_first_cuda_target"
down_revision = "0038_first_runtime_returns"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "device_first_runs",
        sa.Column("requires_cuda", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("device_first_runs", sa.Column("cuda_image", sa.String(71)))
    op.add_column("device_first_runs", sa.Column("cuda_device", sa.String(48)))


def downgrade():
    for column in ("cuda_device", "cuda_image", "requires_cuda"):
        op.drop_column("device_first_runs", column)
