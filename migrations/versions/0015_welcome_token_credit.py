"""Give the one-time welcome credit a true non-expiring ledger entry."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015_welcome_token_credit"
down_revision = "0014_billing_spend_privacy"
branch_labels = None
depends_on = None

_CONSTRAINT = "ck_billing_welcome_credit"
_RULE = (
    "(campaign IS NOT NULL AND campaign = 'WelcomeCredit' AND kind = 'gift' "
    "AND tokens = 20 AND expires_at IS NULL) OR "
    "((campaign IS NULL OR campaign <> 'WelcomeCredit') AND expires_at IS NOT NULL)"
)


def upgrade() -> None:
    with op.batch_alter_table("billing_entries") as batch:
        batch.alter_column("expires_at", existing_type=sa.DateTime(timezone=True), nullable=True)
        batch.create_check_constraint(_CONSTRAINT, _RULE)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("LOCK TABLE billing_entries IN ACCESS EXCLUSIVE MODE")
    elif bind.dialect.name == "sqlite":
        op.execute("UPDATE billing_entries SET tokens = tokens WHERE 0")
    if bind.scalar(sa.text("SELECT 1 FROM billing_entries WHERE campaign = 'WelcomeCredit' LIMIT 1")):
        raise RuntimeError("Cannot remove the welcome credit schema after credits have been issued.")
    with op.batch_alter_table("billing_entries") as batch:
        batch.drop_constraint(_CONSTRAINT, type_="check")
        batch.alter_column("expires_at", existing_type=sa.DateTime(timezone=True), nullable=False)
