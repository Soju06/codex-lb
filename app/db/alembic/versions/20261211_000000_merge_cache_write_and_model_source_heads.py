"""Merge the cache-write usage and model-source decisions migration histories."""

revision = "20261211_000000_merge_cache_write_and_model_source_heads"
down_revision = (
    "20260927_190000_add_cache_write_usage",
    "20261014_000000_add_model_source_decisions",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
