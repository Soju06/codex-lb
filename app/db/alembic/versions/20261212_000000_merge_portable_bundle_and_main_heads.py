"""Merge the portable account bundle and main migration heads."""

from __future__ import annotations

revision = "20261212_000000_merge_portable_bundle_and_main_heads"
down_revision = (
    "20261203_000000_join_portable_bundle_and_scim",
    "20261211_000000_merge_cache_write_and_model_source_heads",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
