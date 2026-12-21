"""Merge the API key pool share and main migration heads."""

from __future__ import annotations

revision = "20261221_000000_merge_pool_share_and_main_heads"
down_revision = (
    "20261217_020000_add_pool_share",
    "20261219_010000_merge_portable_bundle_and_main_heads",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
