"""Add composite model_source_id + deleted_at index on request_logs.

Bounding the subscription-pool probe (``model_source_id IS NULL`` and
``deleted_at IS NULL``) requires excluding soft-deleted NULL-source rows before
checking row visibility. ``idx_logs_model_source_time`` omits ``deleted_at`` so
a large soft-deleted subscription-pool cohort would be walked linearly.

Revision ID: 20261212_060000_add_request_logs_model_source_deleted_index
Revises: 20261212_050000_usage_response_time
Create Date: 2026-12-12 06:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from app.db.migration_indexes import create_mysql_index, is_mysql

revision = "20261212_060000_add_request_logs_model_source_deleted_index"
down_revision = "20261212_050000_usage_response_time"
branch_labels = None
depends_on = None

_TABLE_NAME = "request_logs"
_INDEX_NAME = "idx_logs_model_source_deleted"


def _drop_invalid_postgres_index(index_name: str) -> None:
    bind = op.get_bind()
    invalid = bind.execute(
        sa.text(
            "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = :name AND NOT i.indisvalid"
        ),
        {"name": index_name},
    ).scalar()
    if invalid:
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}"))


def upgrade() -> None:
    bind = op.get_bind()
    if is_mysql(bind):
        create_mysql_index(
            bind,
            index_name=_INDEX_NAME,
            table_name=_TABLE_NAME,
            columns_sql="`model_source_id`, `deleted_at`",
        )
        return
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            _drop_invalid_postgres_index(_INDEX_NAME)
            op.execute(
                sa.text(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX_NAME} "
                    f"ON {_TABLE_NAME} (model_source_id, deleted_at)"
                )
            )
        return

    op.execute(sa.text(f"CREATE INDEX IF NOT EXISTS {_INDEX_NAME} ON {_TABLE_NAME} (model_source_id, deleted_at)"))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX_NAME}"))
        return

    op.drop_index(_INDEX_NAME, table_name=_TABLE_NAME, if_exists=True)
