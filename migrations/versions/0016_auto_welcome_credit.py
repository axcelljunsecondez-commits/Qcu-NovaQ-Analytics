"""Track signup eligibility and IP-bound automatic welcome-credit decisions."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0016_auto_welcome_credit"
down_revision = "0015_welcome_token_credit"
branch_labels = None
depends_on = None

_TABLE = "welcome_credit_decisions"


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("welcome_credit_unsettled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        _TABLE,
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("ip_key", sa.String(64)),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "(status = 'awaiting_verification' AND ip_key IS NULL AND decided_at IS NULL) OR "
            "(status IN ('pending', 'manual_granted') AND ip_key IS NULL AND decided_at IS NOT NULL) OR "
            "(status = 'auto_granted' AND decided_at IS NOT NULL)",
            name="ck_welcome_credit_decision",
        ),
    )
    op.create_index("ix_welcome_credit_ip_window", _TABLE, ["ip_key", "decided_at"])
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        schema = bind.scalar(sa.text("SELECT current_schema()"))
        if not isinstance(schema, str):
            raise RuntimeError("Could not identify the welcome credit schema.")
        preparer = bind.dialect.identifier_preparer
        target = f"{preparer.quote_schema(schema)}.{preparer.quote(_TABLE)}"
        op.execute(f"ALTER TABLE {target} ENABLE ROW LEVEL SECURITY")
        op.execute(f"REVOKE ALL ON TABLE {target} FROM PUBLIC")
        for role in ("anon", "authenticated", "service_role"):
            if bind.scalar(sa.text("SELECT EXISTS(SELECT 1 FROM pg_roles WHERE rolname = :role)"), {"role": role}):
                op.execute(f"REVOKE ALL ON TABLE {target} FROM {preparer.quote(role)}")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("LOCK TABLE users IN ACCESS EXCLUSIVE MODE")
        op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")
    elif bind.dialect.name == "sqlite":
        op.execute("UPDATE users SET welcome_credit_unsettled = welcome_credit_unsettled WHERE 0")
    if bind.scalar(sa.text("SELECT 1 FROM users WHERE welcome_credit_unsettled LIMIT 1")):
        raise RuntimeError("Cannot discard unsettled welcome-credit eligibility.")
    if bind.scalar(sa.text(f"SELECT 1 FROM {_TABLE} LIMIT 1")):
        raise RuntimeError("Cannot discard the automatic welcome-credit decisions.")
    op.drop_table(_TABLE)
    op.drop_column("users", "welcome_credit_unsettled")
