"""Private version-bound annotations."""

import sqlalchemy as sa
from alembic import op

revision = "0041_stage_annotations"
down_revision = "0040_experiment_default_cuda"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "stage_annotations",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "stage_output_id",
            sa.String(64),
            sa.ForeignKey("stage_outputs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("path", sa.String(512), nullable=False),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("resolved", sa.Boolean, nullable=False),
        sa.Column("replies", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_annotation_stage", "stage_annotations", ["stage_output_id", "created_at", "id"]
    )


def downgrade() -> None:
    op.drop_table("stage_annotations")
