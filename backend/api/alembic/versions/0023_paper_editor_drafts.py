"""Persist project editor drafts and compare-and-swap revisions."""

from alembic import op
import sqlalchemy as sa

revision = "0023_paper_editor_drafts"
down_revision = "0022_unlimited_concurrent_runs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "paper_editor_drafts",
        sa.Column("project_id", sa.String(64), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("html", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("paper_editor_drafts")
