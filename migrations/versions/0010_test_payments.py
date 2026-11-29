"""Add isolated test payment orders and verified-event identities.

Revision ID: 0010
Revises: 0009
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "payment_orders",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("reference", sa.String(36), unique=True, nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("amount_minor", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("credits", sa.Integer(), nullable=False),
        sa.Column("provider_session_id", sa.String(128)),
        sa.Column("provider_payment_id", sa.String(128)),
        sa.Column("checkout_url", sa.String(2048)),
        sa.Column("grant_id", sa.Integer(), sa.ForeignKey("credit_grants.id"), unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("mode", "provider_session_id", name="uq_payment_order_session"),
        sa.UniqueConstraint("mode", "provider_payment_id", name="uq_payment_order_payment"),
        sa.CheckConstraint("mode IN ('simulator', 'paymongo_test')", name="ck_payment_order_mode"),
        sa.CheckConstraint(
            "status IN ('pending','paid','failed','expired','cancelled')", name="ck_payment_order_status",
        ),
        sa.CheckConstraint("amount_minor = 4900 AND currency = 'PHP' AND credits = 50", name="ck_payment_order_package"),
        sa.CheckConstraint(
            "(status = 'paid') = (provider_payment_id IS NOT NULL AND paid_at IS NOT NULL AND grant_id IS NOT NULL)",
            name="ck_payment_order_settlement",
        ),
    )
    op.create_index("ix_payment_order_account_created", "payment_orders", ["user_id", "created_at", "id"])
    op.create_table(
        "payment_order_keys",
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("mode", sa.String(16), primary_key=True),
        sa.Column("idempotency_key", sa.String(36), primary_key=True),
        sa.Column("order_id", sa.String(36), sa.ForeignKey("payment_orders.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index("ix_payment_order_keys_order_id", "payment_order_keys", ["order_id"])
    op.create_table(
        "payment_events",
        sa.Column("mode", sa.String(16), primary_key=True),
        sa.Column("event_id", sa.String(128), primary_key=True),
        sa.Column("order_id", sa.String(36), sa.ForeignKey("payment_orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_payment_events_order_id", "payment_events", ["order_id"])
    if op.get_context().dialect.name == "postgresql":
        for table in ("payment_orders", "payment_order_keys", "payment_events"):
            op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            op.execute(f"REVOKE ALL ON {table} FROM PUBLIC")
            for role in ("anon", "authenticated"):
                op.execute(
                    f"DO $$ BEGIN IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{role}') THEN "
                    f"REVOKE ALL ON {table} FROM {role}; END IF; END $$"
                )


def downgrade() -> None:
    op.drop_table("payment_events")
    op.drop_table("payment_order_keys")
    op.drop_table("payment_orders")
