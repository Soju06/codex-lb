"""Merge the MariaDB compatibility and main migration histories."""

from __future__ import annotations

from collections.abc import Sequence

revision = "20261217_020000_merge_mariadb_and_main_heads"
down_revision: str | Sequence[str] | None = (
    "20260926_010000_widen_account_status_enum",
    "20261214_010000_add_account_subscription_info",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
