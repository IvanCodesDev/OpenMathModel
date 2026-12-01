"""Identify staged device outputs by declared filename as well as job and offset."""

import sqlalchemy as sa
from alembic import op

revision = "0029_named_device_outputs"
down_revision = "0028_device_output_chunks"
branch_labels = None
depends_on = None


def replace_staging(*, named: bool) -> None:
    # Preserve in-flight rows.csv on either database while changing the primary key.
    old = sa.table(
        "device_output_chunks",
        *(
            sa.column(k)
            for k in (
                "job_id",
                "name",
                "offset",
                "file_sha256",
                "total_size",
                "lease_hash",
                "content",
            )
        ),
    )
    temporary = "device_chunks_named" if named else "device_chunks_rows"
    new = op.create_table(
        temporary,
        sa.Column(
            "job_id",
            sa.String(64),
            sa.ForeignKey("device_experiments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        *([sa.Column("name", sa.String(64), primary_key=True)] if named else []),
        sa.Column("offset", sa.Integer, primary_key=True),
        sa.Column("file_sha256", sa.String(64), nullable=False),
        sa.Column("total_size", sa.Integer, nullable=False),
        sa.Column("lease_hash", sa.String(64), nullable=False),
        sa.Column("content", sa.LargeBinary, nullable=False),
    )
    cols = list(new.columns.keys())
    data = sa.select(
        *(sa.literal("rows.csv") if k == "name" else old.c[k] for k in cols)
    ).select_from(old)
    if not named:
        data = data.where(old.c.name == "rows.csv")
    op.execute(new.insert().from_select(cols, data))
    op.drop_table(old.name)
    op.rename_table(temporary, old.name)


def upgrade():
    op.add_column("device_experiment_attempts", sa.Column("chunked_outputs", sa.Boolean))
    replace_staging(named=True)


def downgrade():
    replace_staging(named=False)
    op.drop_column("device_experiment_attempts", "chunked_outputs")
