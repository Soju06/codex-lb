from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261127_052000_add_accounts_sequential_drain_priority"
down_revision = "20260918_000000_merge_scim_and_overflow_heads"
branch_labels = None
depends_on = None


def _columns(table_name: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    return {column["name"] for column in inspector.get_columns(table_name)}


def upgrade() -> None:
    if "sequential_drain_priority" in _columns("accounts"):
        return

    with op.batch_alter_table("accounts") as batch_op:
        batch_op.add_column(
            sa.Column(
                "sequential_drain_priority",
                sa.Integer(),
                nullable=True,
            )
        )


def downgrade() -> None:
    if "sequential_drain_priority" not in _columns("accounts"):
        return

    with op.batch_alter_table("accounts") as batch_op:
        batch_op.drop_column("sequential_drain_priority")
