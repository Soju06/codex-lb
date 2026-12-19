from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text

from app.db.session import SessionLocal
from tests.integration.test_affinity_identity_migration import migration_url  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("model", ["m" * 64, "m" * 65, "m" * 255, "\U0001f9ea" * 255])
async def test_accepted_model_names_enter_and_settle_limited_requests(db_setup, model: str) -> None:
    from app.db.models import ApiKeyUsageReservation
    from app.modules.api_keys.repository import ApiKeysRepository
    from app.modules.api_keys.service import ApiKeyCreateData, ApiKeysService, LimitRuleInput

    async with SessionLocal() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        key = await service.create_key(
            ApiKeyCreateData(
                name="long-model-admission",
                allowed_models=None,
                expires_at=None,
                limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=50_000)],
            )
        )
        reservation = await service.enforce_limits_for_request(key.id, request_model=model)
        assert reservation is not None
        await service.finalize_usage_reservation(
            reservation.reservation_id, model=model, input_tokens=13, output_tokens=7
        )
        stored = await session.get(ApiKeyUsageReservation, reservation.reservation_id, populate_existing=True)
        assert stored is not None and stored.model == model and stored.status == "finalized"


async def test_report_model_upgrade_preserves_pruned_legacy_history(db_setup) -> None:
    from importlib import import_module

    from alembic import command
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine

    from app.db.migrate import _build_alembic_config, check_schema_drift, run_upgrade, stamp_revision
    from app.db.migration_url import to_sync_database_url

    async with SessionLocal() as session:
        url = session.get_bind().engine.url.render_as_string(hide_password=False)

    def existing_upgrade() -> None:
        engine = create_engine(to_sync_database_url(url))
        try:
            with engine.begin() as connection:
                connection.execute(text("DROP TABLE request_report_hourly_rollups"))
                connection.execute(text("DROP TABLE request_report_models"))
                # Use the released schema creator, not current ORM metadata or
                # a reverse migration that might repeat the same mistake.
                original = import_module("app.db.alembic.versions.20260909_060000_add_report_rollup")
                with Operations.context(MigrationContext.configure(connection)):
                    original.upgrade()
                if connection.dialect.name in ("mysql", "mariadb"):
                    # Historical deployments may inherit a case-insensitive
                    # default even though model identities are distinct.
                    connection.execute(
                        text(
                            "ALTER TABLE request_report_hourly_rollups MODIFY COLUMN model "
                            "VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci NOT NULL"
                        )
                    )
                connection.execute(
                    text(
                        "INSERT INTO request_report_hourly_rollups "
                        "(bucket_epoch, account_id, api_key_id, model, useragent_group, conversation_id, "
                        "first_requested_at, request_count, error_count, input_tokens, output_tokens, cost_usd) "
                        "VALUES (3600, :account_id, 'old-key', :model, 'CLI', 'old-conversation', "
                        "'2026-03-01 00:00:00', 7, 2, 11, 13, 1.25)"
                    ),
                    [
                        {"account_id": "old-account-a", "model": "Model"},
                        {"account_id": "old-account-b", "model": "model"},
                    ],
                )
                assert connection.scalar(text("SELECT COUNT(*) FROM request_logs")) == 0
            stamp_revision(url, "20261219_010000_merge_mysql_credit_heads")
            run_upgrade(url, revision="head", bootstrap_legacy=False)
            assert check_schema_drift(url) == ()
            with engine.connect() as connection:
                rows = connection.execute(
                    text(
                        "SELECT m.model, r.account_id, r.api_key_id, r.useragent_group, r.conversation_id, "
                        "r.request_count, r.error_count, r.input_tokens, r.output_tokens, r.cost_usd "
                        "FROM request_report_hourly_rollups r JOIN request_report_models m ON m.id=r.model_id "
                        "ORDER BY r.account_id"
                    )
                ).all()
                binary = connection.dialect.name in ("mysql", "mariadb")
                assert [tuple(row) for row in rows] == [
                    (
                        model.encode() if binary else model,
                        account,
                        "old-key",
                        "CLI",
                        "old-conversation",
                        7,
                        2,
                        11,
                        13,
                        1.25,
                    )
                    for model, account in [("Model", "old-account-a"), ("model", "old-account-b")]
                ]
            config = _build_alembic_config(url)
            parent = "20261219_010000_merge_mysql_credit_heads"
            if engine.dialect.name in ("mysql", "mariadb"):
                with pytest.raises(RuntimeError, match="Populated MySQL model storage is forward-only"):
                    command.downgrade(config, parent)
            else:
                command.downgrade(config, parent)
                with engine.connect() as connection:
                    assert connection.execute(
                        text(
                            "SELECT model, request_count, error_count, cost_usd "
                            "FROM request_report_hourly_rollups ORDER BY account_id"
                        )
                    ).all() == [("Model", 7, 2, 1.25), ("model", 7, 2, 1.25)]
                run_upgrade(url, revision="head", bootstrap_legacy=False)
            assert check_schema_drift(url) == ()
        finally:
            engine.dispose()

    await asyncio.to_thread(existing_upgrade)


def test_empty_report_model_schema_round_trip(migration_url):  # noqa: F811
    from alembic import command

    from app.db.migrate import _build_alembic_config, check_schema_drift, run_upgrade

    run_upgrade(migration_url, revision="head", bootstrap_legacy=False)
    command.downgrade(_build_alembic_config(migration_url), "20261219_010000_merge_mysql_credit_heads")
    run_upgrade(migration_url, revision="head", bootstrap_legacy=False)
    assert check_schema_drift(migration_url) == ()
