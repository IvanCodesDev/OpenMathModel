"""Keep the local preview revision recognizable without adding sharing tables.

Existing preview databases keep their historical rows. New installations only
need the private annotations schema from 0041.
"""

revision = "0042_project_team"
down_revision = "0041_stage_annotations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
