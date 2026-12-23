"""Existing counters and fixed caps survive both migration directions."""

import pytest
from alembic import command
from sqlalchemy import create_engine, inspect, text

from app.db.migrate import _build_alembic_config, check_schema_drift, run_upgrade
from app.db.migration_url import to_sync_database_url
from tests.integration.test_affinity_identity_migration import migration_url  # noqa: F401

pytestmark = pytest.mark.integration
_PARENT = "20261214_010000_add_account_subscription_info"
_REVISION = "20261217_020000_add_pool_share"


def test_pool_share_migration(migration_url):  # noqa: F811
    run_upgrade(migration_url, _PARENT, bootstrap_legacy=False)
    engine = create_engine(to_sync_database_url(migration_url))
    try:
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO api_keys (id, name, key_hash, key_prefix, is_active) VALUES ('k','k','h','p',true)")
            )
            conn.execute(
                text(
                    "INSERT INTO api_key_limits (api_key_id, limit_type, limit_window, max_value, "
                    "current_value, reset_at) VALUES ('k','total_tokens','5h',100,42,'2027-01-01 00:00:00')"
                )
            )
        run_upgrade(migration_url, _REVISION, bootstrap_legacy=False)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT max_value, current_value, pool_share FROM api_key_limits")).one() == (
                100,
                42,
                None,
            )
        command.downgrade(_build_alembic_config(migration_url), _PARENT)
        with engine.connect() as conn:
            assert "pool_share" not in {c["name"] for c in inspect(conn).get_columns("api_key_limits")}
            assert conn.execute(text("SELECT max_value, current_value FROM api_key_limits")).one() == (100, 42)
        run_upgrade(migration_url, "head", bootstrap_legacy=False)
        assert not check_schema_drift(migration_url)
    finally:
        engine.dispose()
