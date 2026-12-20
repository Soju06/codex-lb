from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager

import sqlalchemy as sa
from sqlalchemy.engine import Connection


@contextmanager
def preserve_sqlite_table_indexes(connection: Connection, table_name: str) -> Generator[None]:
    """Re-create SQLite indexes (such as expression indexes) dropped by batch table recreation."""
    if connection.dialect.name != "sqlite":
        yield
        return

    preserved = [
        (str(name), str(sql))
        for name, sql in connection.execute(
            sa.text(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'index' AND tbl_name = :table_name AND sql IS NOT NULL"
            ),
            {"table_name": table_name},
        ).all()
    ]
    yield
    if not preserved:
        return

    remaining = {
        str(name)
        for (name,) in connection.execute(
            sa.text("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = :table_name"),
            {"table_name": table_name},
        ).all()
    }
    for name, sql in preserved:
        if name not in remaining:
            connection.execute(sa.text(sql))
