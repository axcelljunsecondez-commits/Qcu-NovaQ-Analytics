"""Limit each NovaQ installation to one administrator."""

import sqlalchemy as sa
from alembic import op

revision = "0010_single_admin"
down_revision = "0009_analysis_generation"
branch_labels = None
depends_on = None

INDEX = "uq_users_single_admin"


def upgrade() -> None:
    bind = op.get_bind()
    if INDEX in {index["name"] for index in sa.inspect(bind).get_indexes("users")}:
        return
    count = bind.scalar(sa.text("SELECT COUNT(*) FROM users WHERE role = 'admin'"))
    if count is not None and count > 1:
        raise RuntimeError("Multiple admin accounts exist. Confirm the owner account before continuing.")
    admin_only = sa.text("role = 'admin'")
    op.create_index(INDEX, "users", ["role"], unique=True, postgresql_where=admin_only, sqlite_where=admin_only)


def downgrade() -> None:
    op.drop_index(INDEX, table_name="users")
