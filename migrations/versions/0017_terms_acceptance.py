"""Record the version and time of signup Terms acceptance."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017_terms_acceptance"
down_revision = "0016_auto_welcome_credit"
branch_labels = None
depends_on = None

_CONSTRAINT = "ck_users_terms_acceptance_pair"


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("accepted_terms_version", sa.String(64), nullable=True))
        batch.add_column(sa.Column("terms_accepted_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_check_constraint(
            _CONSTRAINT,
            "(accepted_terms_version IS NULL) = (terms_accepted_at IS NULL)",
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("LOCK TABLE users IN ACCESS EXCLUSIVE MODE")
    elif bind.dialect.name == "sqlite":
        op.execute("UPDATE users SET accepted_terms_version = accepted_terms_version WHERE 0")
    if bind.scalar(sa.text(
        "SELECT 1 FROM users WHERE accepted_terms_version IS NOT NULL OR terms_accepted_at IS NOT NULL LIMIT 1"
    )):
        raise RuntimeError("Cannot discard recorded Terms acceptance.")
    with op.batch_alter_table("users") as batch:
        batch.drop_constraint(_CONSTRAINT, type_="check")
        batch.drop_column("terms_accepted_at")
        batch.drop_column("accepted_terms_version")
