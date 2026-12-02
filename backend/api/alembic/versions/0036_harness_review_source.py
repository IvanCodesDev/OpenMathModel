"""Bind a reviewer invocation to its original device execution evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0036_harness_review_source"
down_revision = "0035_experiment_device_defaults"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("device_harness_invocations", sa.Column("review_source_job_id", sa.String(64)))


def downgrade():
    op.drop_column("device_harness_invocations", "review_source_job_id")
