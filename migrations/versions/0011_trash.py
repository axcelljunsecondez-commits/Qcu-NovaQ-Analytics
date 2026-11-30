"""Retain analysis and upload records in Trash until their restore deadline."""

import sqlalchemy as sa
from alembic import op

revision = "0011_trash"
down_revision = "0010_single_admin"
branch_labels = None
depends_on = None

TABLES = ("analysis_projects", "datasets")


def upgrade() -> None:
    bind = op.get_bind()
    if not sa.inspect(bind).has_table("trash_receipts"):
        op.create_table(
            "trash_receipts",
            sa.Column("receipt", sa.String(32), primary_key=True),
            sa.Column("kind", sa.String(16), nullable=False),
            sa.Column("owner_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("target_id", sa.Integer(), nullable=False),
            sa.Column("target_generation", sa.String(32), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("retry_at", sa.DateTime(timezone=True)),
        )
        op.create_index("ix_trash_receipts_expires_at", "trash_receipts", ["expires_at"])
    for table in TABLES:
        columns = {column["name"] for column in sa.inspect(bind).get_columns(table)}
        if "trash_receipt" not in columns:
            op.add_column(table, sa.Column("trash_receipt", sa.String(32)))
        if "trash_version" not in columns:
            op.add_column(table, sa.Column("trash_version", sa.Integer(), nullable=False, server_default="0"))
        index = f"ix_{table}_trash_receipt"
        if index not in {item["name"] for item in sa.inspect(bind).get_indexes(table)}:
            op.create_index(index, table, ["trash_receipt"], unique=True)
    if bind.dialect.name == "postgresql":
        schema = bind.scalar(sa.text("SELECT current_schema()"))
        if not isinstance(schema, str) or not sa.inspect(bind).has_table("trash_receipts", schema=schema):
            raise RuntimeError("Trash receipt table could not be verified in the current schema.")
        preparer = bind.dialect.identifier_preparer
        receipt_table = f"{preparer.quote_schema(schema)}.trash_receipts"
        op.execute(f"ALTER TABLE {receipt_table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"REVOKE ALL ON TABLE {receipt_table} FROM PUBLIC")
        for role in ("anon", "authenticated"):
            if bind.scalar(sa.text("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname = :role)"), {"role": role}):
                op.execute(f"REVOKE ALL ON TABLE {receipt_table} FROM {preparer.quote(role)}")


def downgrade() -> None:
    bind = op.get_bind()
    for table in TABLES:
        count = bind.scalar(sa.text(f"SELECT COUNT(*) FROM {table} WHERE trash_receipt IS NOT NULL"))
        if count:
            raise RuntimeError("Restore or purge all Trash items before downgrading.")
    for table in TABLES:
        op.drop_index(f"ix_{table}_trash_receipt", table_name=table)
        op.drop_column(table, "trash_version")
        op.drop_column(table, "trash_receipt")
    op.drop_table("trash_receipts")
