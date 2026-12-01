"""Add the local owner billing ledger without touching workspace records."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0013_local_billing"
down_revision = "0012_trash_purge"
branch_labels = None
depends_on = None

_TABLES = ("billing_entries", "billing_grants", "billing_requests", "billing_spends")


def upgrade() -> None:
    op.create_table(
        "billing_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("tokens", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("pack_id", sa.String(24)),
        sa.Column("campaign", sa.String(100)),
        sa.Column("related_entry_id", sa.Integer(), sa.ForeignKey("billing_entries.id")),
        sa.Column("provider", sa.String(24)),
        sa.Column("provider_environment", sa.String(24)),
        sa.Column("payment_reference", sa.String(96)),
        sa.Column("amount_centavos", sa.Integer()),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.Column("reason", sa.String(500)),
        sa.Column("action", sa.String(24)),
        sa.UniqueConstraint("provider", "provider_environment", "payment_reference", name="uq_billing_payment"),
        sa.UniqueConstraint("account_id", "campaign", name="uq_billing_campaign_account"),
        sa.UniqueConstraint("related_entry_id", name="uq_billing_entry_resolution"),
        sa.CheckConstraint(
            "kind IN ('top_up', 'gift', 'reversal', 'reassigned_out', 'reassigned_in', 'usage')",
            name="ck_billing_entry_kind",
        ),
        sa.CheckConstraint(
            "((kind = 'top_up' AND provider IS NOT NULL AND provider_environment IS NOT NULL "
            "AND payment_reference IS NOT NULL AND amount_centavos IS NOT NULL AND amount_centavos > 0 AND paid_at IS NOT NULL "
            "AND pack_id IS NOT NULL) OR (kind <> 'top_up' AND provider IS NULL AND provider_environment IS NULL "
            "AND payment_reference IS NULL AND amount_centavos IS NULL AND paid_at IS NULL))",
            name="ck_billing_payment_fields",
        ),
        sa.CheckConstraint("(kind = 'gift') = (campaign IS NOT NULL)", name="ck_billing_campaign"),
        sa.CheckConstraint("(kind = 'usage') = (action IS NOT NULL)", name="ck_billing_usage_action"),
    )
    op.create_index("ix_billing_entries_account_id", "billing_entries", ["account_id"])
    op.create_table(
        "billing_grants",
        sa.Column("entry_id", sa.Integer(), sa.ForeignKey("billing_entries.id"), primary_key=True),
        sa.Column("issued", sa.Integer(), nullable=False),
        sa.Column("remaining", sa.Integer(), nullable=False),
        sa.CheckConstraint("issued > 0 AND remaining BETWEEN 0 AND issued", name="ck_billing_grant_balance"),
    )
    op.create_table(
        "billing_requests",
        sa.Column("request_id", sa.String(36), primary_key=True),
        sa.Column("actor_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("response", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
    )
    op.create_table(
        "billing_spends",
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("request_id", sa.String(36), primary_key=True),
        sa.Column("entry_id", sa.Integer(), sa.ForeignKey("billing_entries.id"), nullable=False, unique=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("allocation", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("response_zlib", sa.LargeBinary(), nullable=False),
    )
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        schema = bind.scalar(sa.text("SELECT current_schema()"))
        if not isinstance(schema, str):
            raise RuntimeError("Could not identify the billing ledger schema.")
        preparer = bind.dialect.identifier_preparer
        for table in _TABLES:
            target = f"{preparer.quote_schema(schema)}.{preparer.quote(table)}"
            op.execute(f"ALTER TABLE {target} ENABLE ROW LEVEL SECURITY")
            op.execute(f"REVOKE ALL ON TABLE {target} FROM PUBLIC")
            for role in ("anon", "authenticated", "service_role"):
                if bind.scalar(sa.text("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname = :role)"), {"role": role}):
                    op.execute(f"REVOKE ALL ON TABLE {target} FROM {preparer.quote(role)}")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(f"LOCK TABLE {', '.join(_TABLES)} IN ACCESS EXCLUSIVE MODE")
    elif bind.dialect.name == "sqlite":
        # Start the database's write transaction before checking whether the ledger is empty.
        op.execute("UPDATE billing_entries SET tokens = tokens WHERE 0")
    for table in _TABLES:
        if bind.scalar(sa.text(f"SELECT 1 FROM {table} LIMIT 1")):
            raise RuntimeError("Cannot remove local billing tables containing ledger records.")
    for table in reversed(_TABLES):
        op.drop_table(table)
