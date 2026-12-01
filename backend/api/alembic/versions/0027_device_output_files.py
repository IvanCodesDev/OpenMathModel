"""Bind multi-output deliveries to the attempt that produced them."""

import sqlalchemy as sa
from alembic import op

revision = "0027_device_output_files"
down_revision = "0026_device_profiles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("device_experiment_attempts", sa.Column("output_files", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("device_experiment_attempts", "output_files")
