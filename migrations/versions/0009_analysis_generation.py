"""Give each analysis a deletion identity independent of its numeric ID."""

import sqlalchemy as sa
from alembic import op

revision = "0009_analysis_generation"
down_revision = "0008"
branch_labels = None
depends_on = None

TABLE = "analysis_projects"
CONSTRAINT = "uq_analysis_projects_generation"


def upgrade() -> None:
    connection = op.get_bind()
    generation = next(
        (column for column in sa.inspect(connection).get_columns(TABLE) if column["name"] == "generation"),
        None,
    )
    if connection.dialect.name == "sqlite":
        if generation is not None and not generation["nullable"]:
            return
        if generation is None:
            op.add_column(TABLE, sa.Column("generation", sa.String(32)))
        op.execute("UPDATE analysis_projects SET generation = lower(hex(randomblob(16))) WHERE generation IS NULL")
        with op.batch_alter_table(TABLE, table_kwargs={"sqlite_autoincrement": True}) as batch:
            batch.alter_column(
                "generation", existing_type=sa.String(32), nullable=False,
                server_default=sa.text("(lower(hex(randomblob(16))))"),
            )
            batch.create_unique_constraint(CONSTRAINT, ["generation"])
    elif generation is None:
        op.add_column(
            TABLE, sa.Column("generation", sa.String(32), nullable=False,
                             server_default=sa.text("replace(gen_random_uuid()::text, '-', '')")),
        )
        op.create_unique_constraint(CONSTRAINT, TABLE, ["generation"])


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "generation" not in {column["name"] for column in inspector.get_columns(TABLE)}:
        return
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_constraint(CONSTRAINT, type_="unique")
        batch.drop_column("generation")
