"""Retain the negotiated execution event sequence separately for each delivery."""

import sqlalchemy as sa
from alembic import op

revision = "0030_device_execution_events"
down_revision = "0029_named_device_outputs"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "device_experiment_attempts", sa.Column("execution_events", sa.JSON(none_as_null=True))
    )


def downgrade():
    op.drop_column("device_experiment_attempts", "execution_events")
