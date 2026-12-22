"""Merge the account usage-limits and main migration heads."""

from __future__ import annotations

revision = "20261220_000000_merge_usage_limits_and_main_heads"
down_revision = (
    "20261212_000000_merge_usage_limits_and_main_heads",
    "20261219_010000_merge_portable_bundle_and_main_heads",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
