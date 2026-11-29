"""Save local credit grants and idempotent action settlements.

Revision ID: 0009
Revises: 0008
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "credit_grants",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("remaining", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("kind IN ('trial', 'top_up', 'monthly')", name="ck_credit_grant_kind"),
        sa.CheckConstraint("amount > 0 AND remaining BETWEEN 0 AND amount", name="ck_credit_grant_balance"),
        sa.CheckConstraint(
            "(kind = 'trial' AND expires_at IS NULL) OR (kind <> 'trial' AND expires_at IS NOT NULL)",
            name="ck_credit_grant_expiration",
        ),
    )
    op.create_index("ix_credit_grant_account_expiration", "credit_grants", ["user_id", "expires_at"])
    trial = sa.text("kind = 'trial'")
    op.create_index(
        "uq_credit_grant_trial", "credit_grants", ["user_id"], unique=True,
        sqlite_where=trial, postgresql_where=trial,
    )
    op.create_table(
        "credit_actions",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("idempotency_key", sa.String(36), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("action", sa.String(24), nullable=False),
        sa.Column("charged", sa.Integer(), nullable=False),
        sa.Column("allocation", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("response_zlib", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("charged >= 0", name="ck_credit_action_charged"),
    )
    if op.get_context().dialect.name == "postgresql":
        for table in ("credit_grants", "credit_actions"):
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"REVOKE ALL ON {table} FROM PUBLIC")
            for role in ("anon", "authenticated"):
                op.execute(
                    f"DO $$ BEGIN IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{role}') THEN "
                    f"REVOKE ALL ON {table} FROM {role}; END IF; END $$"
                )


def downgrade() -> None:
    op.drop_table("credit_actions")
    op.drop_table("credit_grants")
