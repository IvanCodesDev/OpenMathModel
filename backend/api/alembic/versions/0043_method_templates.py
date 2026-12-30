"""Private, portable method templates."""

import sqlalchemy as sa
from alembic import op

revision = "0043_method_templates"
down_revision = "0042_project_team"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "method_templates",
        sa.Column(
            "owner", sa.String(32), sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("definition", sa.JSON, nullable=False),
        sa.Column("guide_digest", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("method_templates")
