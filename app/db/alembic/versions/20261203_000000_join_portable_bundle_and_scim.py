"""Join the original bundle history and the current main history."""

revision = "20261203_000000_join_portable_bundle_and_scim"
down_revision = (
    "20260914_010000_merge_account_bundle_and_oidc_heads",
    "20260918_000000_merge_scim_and_overflow_heads",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
