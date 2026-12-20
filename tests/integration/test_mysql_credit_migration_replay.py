"""Exercise the MariaDB DDL commit boundary without production rows or faults."""

from __future__ import annotations

from importlib import import_module

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from app.db.migration_url import to_sync_database_url
from tests.integration.test_affinity_identity_migration import migration_url  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
def test_mysql_retries_conversion_after_implicit_commit(migration_url, monkeypatch, direction):  # noqa: F811
    if not migration_url.startswith(("mysql", "mariadb")):
        pytest.skip("requires a real MySQL or MariaDB DDL transaction boundary")
    migration = import_module("app.db.alembic.versions.20261219_000000_scale_api_key_credit_counters")
    engine = create_engine(to_sync_database_url(migration_url))
    try:
        with engine.begin() as connection:
            connection.execute(
                text("CREATE TABLE api_key_limits (limit_type VARCHAR(32), max_value BIGINT, current_value BIGINT)")
            )
            connection.execute(
                text(
                    "CREATE TABLE api_key_usage_reservation_items ("
                    "limit_type VARCHAR(32), reserved_delta BIGINT, actual_delta BIGINT, reservation_id VARCHAR(32))"
                )
            )
            connection.execute(text("CREATE TABLE api_key_usage_reservations (id VARCHAR(32), status VARCHAR(32))"))
            connection.execute(text("INSERT INTO api_key_limits VALUES ('credits', 60, 2), ('total_tokens', 100, 7)"))
            connection.execute(text("INSERT INTO api_key_usage_reservations VALUES ('sample', 'released')"))
            connection.execute(
                text("INSERT INTO api_key_usage_reservation_items VALUES ('credits', 1, NULL, 'sample')")
            )
            if direction == "downgrade":
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
                migration.upgrade()
                connection.execute(
                    text("UPDATE api_key_limits SET current_value = 299999999 WHERE limit_type='credits'")
                )

        def lose_after_implicit_commit(*_args, **_kwargs):
            # A different DDL statement produces the same database-side commit
            # but leaves the reservation column in its pre-ALTER state.
            connection.execute(text("CREATE TABLE migration_boundary_probe (id INTEGER PRIMARY KEY)"))
            raise RuntimeError("DDL attempt interrupted")

        with engine.connect() as connection:
            operations = Operations(MigrationContext.configure(connection))
            monkeypatch.setattr(migration, "op", operations)
            monkeypatch.setattr(
                operations, "add_column" if direction == "upgrade" else "drop_column", lose_after_implicit_commit
            )
            with pytest.raises(RuntimeError, match="DDL attempt interrupted"):
                getattr(migration, direction)()

        with engine.begin() as connection:
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            assert inspect(connection).has_table(migration._MYSQL_JOURNAL)
            getattr(migration, direction)()
            assert not inspect(connection).has_table(migration._MYSQL_JOURNAL)
            credit_values = (6_000_000_000, 200_000_000) if direction == "upgrade" else (60, 2)
            assert connection.execute(
                text("SELECT max_value, current_value FROM api_key_limits ORDER BY limit_type")
            ).all() == [credit_values, (100, 7)]
            reserved = 100_000_000 if direction == "upgrade" else 1
            assert connection.execute(
                text("SELECT reserved_delta, actual_delta FROM api_key_usage_reservation_items")
            ).one() == (reserved, None)
    finally:
        engine.dispose()
