"""Record whether upstream supplied an absolute usage reset deadline."""

import sqlalchemy as sa
from alembic import op

revision = "20261212_040000_usage_reset_provenance"
down_revision = "20261212_030000_add_subagent_account_preference"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if any(column["name"] == "reset_at_is_absolute" for column in inspector.get_columns("usage_history")):
        return
    op.add_column("usage_history", sa.Column("reset_at_is_absolute", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("usage_history", "reset_at_is_absolute")
