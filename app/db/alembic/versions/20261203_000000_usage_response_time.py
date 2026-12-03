"""Keep the end of a usage poll separately from its request ordering timestamp."""

import sqlalchemy as sa
from alembic import op

revision = "20261203_000000_usage_response_time"
down_revision = "20261130_000000_usage_reset_provenance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not any(column["name"] == "response_received_at" for column in inspector.get_columns("usage_history")):
        op.add_column("usage_history", sa.Column("response_received_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("usage_history", "response_received_at")
