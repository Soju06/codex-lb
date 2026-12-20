"""Join the MySQL schema extensions to the upstream credit-counter revision."""

revision = "20261219_010000_merge_mysql_credit_heads"
down_revision = (
    "20261218_020000_widen_account_status_enum",
    "20261219_000000_scale_api_key_credit_counters",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
