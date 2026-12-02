"""Remember the owner's CUDA requirement for new experiment runs."""

import sqlalchemy as sa
from alembic import op

revision = "0040_experiment_default_cuda"
down_revision = "0039_first_cuda_target"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "experiment_device_defaults",
        sa.Column("requires_cuda", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade():
    op.drop_column("experiment_device_defaults", "requires_cuda")
