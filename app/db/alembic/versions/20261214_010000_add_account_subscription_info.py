"""Add optional, informational subscription metadata to accounts."""

import sqlalchemy as sa
from alembic import op

revision = "20261214_010000_add_account_subscription_info"
down_revision = "20260909_070000_expand_telemetry_v2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("accounts", sa.Column("subscription_expires_on", sa.Date(), nullable=True))
    op.add_column("accounts", sa.Column("seller_url", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("accounts", "seller_url")
    op.drop_column("accounts", "subscription_expires_on")
