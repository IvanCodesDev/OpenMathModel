"""Store one optional experiment device selection per account."""

import sqlalchemy as sa
from alembic import op

revision = "0035_experiment_device_defaults"
down_revision = "0034_device_harness_journal"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "experiment_device_defaults",
        sa.Column(
            "owner", sa.String(32), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "device_id",
            sa.String(64),
            sa.ForeignKey("executor_devices.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )


def downgrade():
    op.drop_table("experiment_device_defaults")
