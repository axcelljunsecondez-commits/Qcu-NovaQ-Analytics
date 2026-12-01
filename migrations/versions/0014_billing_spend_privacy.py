"""Discard duplicate workflow response payloads and retain debit identities."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014_billing_spend_privacy"
down_revision = "0013_local_billing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("billing_spends", "response_zlib")
    op.drop_column("billing_spends", "status_code")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("LOCK TABLE billing_spends IN ACCESS EXCLUSIVE MODE")
    elif bind.dialect.name == "sqlite":
        op.execute("UPDATE billing_spends SET entry_id = entry_id WHERE 0")
    if bind.scalar(sa.text("SELECT 1 FROM billing_spends LIMIT 1")):
        raise RuntimeError("Cannot restore the old replay schema with settled billing requests.")
    op.add_column("billing_spends", sa.Column("status_code", sa.Integer(), nullable=False))
    op.add_column("billing_spends", sa.Column("response_zlib", sa.LargeBinary(), nullable=False))
