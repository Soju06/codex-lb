"""Merge the portable account bundle and main migration heads."""

from __future__ import annotations

revision = "20261217_010000_merge_portable_bundle_and_main_heads"
down_revision = (
    "20261203_000000_join_portable_bundle_and_scim",
    "20261214_010000_add_account_subscription_info",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
