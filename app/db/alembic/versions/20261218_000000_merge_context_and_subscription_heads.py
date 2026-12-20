"""Merge the Codex context/notes branch with the account subscription info head."""

revision = "20261218_000000_merge_context_and_subscription_heads"
down_revision = (
    "20261213_000000_merge_context_and_telemetry_heads",
    "20261214_010000_add_account_subscription_info",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
