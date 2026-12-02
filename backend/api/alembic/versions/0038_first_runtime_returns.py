"""Keep first-run lease deliveries separate from temporary runtime withdrawals."""

import sqlalchemy as sa
from alembic import op

revision = "0038_first_runtime_returns"
down_revision = "0037_device_first_probe"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "device_first_runs",
        sa.Column("runtime_returns", sa.Integer(), server_default="0", nullable=False),
    )


def downgrade():
    op.drop_column("device_first_runs", "runtime_returns")
