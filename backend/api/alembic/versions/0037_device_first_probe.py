"""Track the capabilities observed during the paired device's first-run poll."""

import sqlalchemy as sa
from alembic import op

revision = "0037_device_first_probe"
down_revision = "0036_harness_review_source"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("executor_devices", sa.Column("first_run_probe", sa.JSON(none_as_null=True)))
    op.add_column("executor_devices", sa.Column("first_run_probe_at", sa.BigInteger()))


def downgrade():
    op.drop_column("executor_devices", "first_run_probe_at")
    op.drop_column("executor_devices", "first_run_probe")
