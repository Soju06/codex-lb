"""Merge the Codex context/notes history with telemetry v2 head."""

revision = "20261213_000000_merge_context_and_telemetry_heads"
down_revision = (
    "20260909_070000_expand_telemetry_v2",
    "20260924_000000_merge_astra_notes_and_scim_overflow_heads",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
