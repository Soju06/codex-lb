"""add the HTTP bridge complete-transcript recovery rebind claim token

Revision ID: 20261226_000000_add_http_bridge_rebind_claim_id
Revises: 20261221_000000_merge_pool_share_and_main_heads
Create Date: 2026-12-26

The generation-count CAS on ``recovery_dispatch_count`` fences which
generation a pre-dispatch compensation may refund, but it cannot prove which
recovery attempt committed that generation: a losing caller whose rebind
raised before reading the row still observes the winner's advanced count and
would refund it. This expand-only revision adds the durable claim token the
rebind writes and the compensation must present.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection

revision = "20261226_000000_add_http_bridge_rebind_claim_id"
down_revision = "20261221_000000_merge_pool_share_and_main_heads"
branch_labels = None
depends_on = None

_TABLE = "http_bridge_operations"
_COLUMN = "rebind_claim_id"


def _has_table(connection: Connection) -> bool:
    return sa.inspect(connection).has_table(_TABLE)


def _has_column(connection: Connection) -> bool:
    return any(item["name"] == _COLUMN for item in sa.inspect(connection).get_columns(_TABLE))


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_table(bind) or _has_column(bind):
        return
    op.add_column(
        _TABLE,
        sa.Column(_COLUMN, sa.String(length=36), nullable=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if _has_table(bind) and _has_column(bind):
        op.drop_column(_TABLE, _COLUMN)
