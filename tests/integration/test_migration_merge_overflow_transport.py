"""Exercise the overflow/transport merge from each populated branch state."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Connection, Engine

from app.db.migrate import MigrationBootstrapError, _build_alembic_config, check_schema_drift, run_upgrade

pytestmark = pytest.mark.integration

_COMMON_PARENT = "20260830_000000_add_quota_warmup_claim_expiry"
_OVERFLOW = "20260908_000000_add_subscription_overflow"
_TRANSPORT = "20260908_000000_replace_upstream_stream_transport_default_sentinel"
_PARENTS = (_OVERFLOW, _TRANSPORT)
_MERGE = "20260908_020000_merge_overflow_transport_heads"
_BUNDLE_MERGE = "20260908_010000_merge_account_bundle_and_subscription_overflow_heads"
_BUNDLE_PARENT = "20260830_010000_merge_accounts_email_index_and_quota_warmup_heads"


@dataclass
class _MigrationDatabase:
    url: str
    engine: Engine
    starting_revisions: tuple[str, ...]


def _seed_settings_and_retry(connection: Connection) -> None:
    connection.execute(
        text(
            "UPDATE dashboard_settings SET upstream_stream_transport = 'default', "
            "sticky_threads_enabled = 0 WHERE id = 1"
        )
    )
    seeded = dict(connection.execute(text("SELECT * FROM dashboard_settings WHERE id = 1")).mappings().one())
    columns = ", ".join(seeded)
    parameters = ", ".join(f":{column}" for column in seeded)
    for row_id, transport in enumerate(("http", "websocket", "auto"), start=2):
        connection.execute(
            text(f"INSERT INTO dashboard_settings ({columns}) VALUES ({parameters})"),
            {**seeded, "id": row_id, "upstream_stream_transport": transport},
        )
    connection.execute(
        text(
            """
            INSERT INTO http_bridge_retry_circuits (
                session_key_kind, session_key_hash, api_key_scope, consecutive_failures,
                cooldown_until_epoch, last_detail, updated_at_epoch, admission_generation
            ) VALUES ('session_header', 'retained-retry', '__anonymous__', 2,
                      1300.0, 'stream_incomplete', 1200.0, 7)
            """
        )
    )


def _seed_overflow(connection: Connection) -> None:
    connection.execute(
        text(
            "UPDATE dashboard_settings SET subscription_overflow_source_id = 'retained-source', "
            "subscription_overflow_drain_until = '2026-09-09 12:00:00' WHERE id = 1"
        )
    )
    connection.execute(
        text(
            """
            INSERT INTO model_source_pins (
                pin_key, kind, source_id, api_key_id, created_at, last_seen_at, expires_at, purge_at
            ) VALUES (:pin_key, :kind, 'retained-source', :api_key_id,
                      '2026-09-08 10:00:00', '2026-09-08 10:30:00',
                      '2026-09-09 10:00:00', '2026-09-10 10:00:00')
            """
        ),
        [
            {"pin_key": "retained-thread", "kind": "thread", "api_key_id": None},
            {"pin_key": "retained-anchor", "kind": "anchor", "api_key_id": "retained-api-key"},
        ],
    )


def _revisions(engine: Engine) -> tuple[str, ...]:
    with engine.connect() as connection:
        return tuple(connection.execute(text("SELECT version_num FROM alembic_version ORDER BY version_num")).scalars())


def _state(engine: Engine) -> dict[str, Any]:
    with engine.connect() as connection:
        inspector = inspect(connection)
        has_pins = inspector.has_table("model_source_pins")
        tables = ("dashboard_settings", "model_source_pins") if has_pins else ("dashboard_settings",)
        return {
            "settings": [
                dict(row) for row in connection.execute(text("SELECT * FROM dashboard_settings ORDER BY id")).mappings()
            ],
            "pins": (
                [
                    dict(row)
                    for row in connection.execute(text("SELECT * FROM model_source_pins ORDER BY pin_key")).mappings()
                ]
                if has_pins
                else None
            ),
            "retry": tuple(
                connection.execute(
                    text("SELECT * FROM http_bridge_retry_circuits WHERE session_key_hash = 'retained-retry'")
                ).one()
            ),
            "schema": {
                table: {
                    "columns": [
                        (column["name"], str(column["type"]), column["nullable"], column["default"])
                        for column in inspector.get_columns(table)
                    ],
                    "primary_key": inspector.get_pk_constraint(table),
                    "foreign_keys": inspector.get_foreign_keys(table),
                    "indexes": inspector.get_indexes(table),
                }
                for table in tables
            },
        }


@pytest.fixture(
    params=[(_OVERFLOW,), (_TRANSPORT,), _PARENTS],
    ids=["overflow-parent", "transport-parent", "both-parents"],
)
def branch_database(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_MigrationDatabase]:
    database_path = tmp_path / "merge-parents.sqlite"
    url = f"sqlite+aiosqlite:///{database_path}"
    engine = create_engine(f"sqlite:///{database_path}")
    try:
        run_upgrade(url, _COMMON_PARENT, bootstrap_legacy=False)
        with engine.begin() as connection:
            _seed_settings_and_retry(connection)
        starting_revisions = request.param
        for revision in starting_revisions:
            run_upgrade(url, revision, bootstrap_legacy=False)
            if revision == _OVERFLOW:
                with engine.begin() as connection:
                    _seed_overflow(connection)
        assert _revisions(engine) == tuple(sorted(starting_revisions))
        yield _MigrationDatabase(url, engine, starting_revisions)
    finally:
        engine.dispose()


def test_overflow_transport_merge_is_on_single_head_path_with_both_original_parents(tmp_path: Path) -> None:
    config = _build_alembic_config(f"sqlite+aiosqlite:///{tmp_path / 'graph.sqlite'}")
    script = ScriptDirectory.from_config(config)
    # Later revisions build on the merge; the graph must still have one head
    # and the merge must be on its ancestry.
    heads = script.get_heads()
    assert len(heads) == 1
    assert _MERGE in {revision.revision for revision in script.iterate_revisions(heads[0], "base")}
    merge = script.get_revision(_MERGE)
    assert merge is not None and merge.down_revision == _PARENTS
    for revision in _PARENTS:
        parent = script.get_revision(revision)
        assert parent is not None and parent.down_revision == _COMMON_PARENT


def test_populated_parent_upgrade_and_direct_downgrades_preserve_both_branches(
    branch_database: _MigrationDatabase,
) -> None:
    database = branch_database
    before = _state(database.engine)
    expected_settings = [dict(row) for row in before["settings"]]
    for row in expected_settings:
        if _TRANSPORT not in database.starting_revisions and row["upstream_stream_transport"] == "default":
            row["upstream_stream_transport"] = "auto"
        if _OVERFLOW not in database.starting_revisions:
            row["subscription_overflow_source_id"] = None
            row["subscription_overflow_drain_until"] = None

    result = run_upgrade(database.url, "head", bootstrap_legacy=False)
    (head,) = ScriptDirectory.from_config(_build_alembic_config(database.url)).get_heads()
    assert result.current_revision == head
    assert _revisions(database.engine) == (head,)
    merged = _state(database.engine)
    # Revisions after the merge add dashboard_settings columns (the resilience
    # toggles, the guest session counter, ...). Whether nullable or NOT NULL
    # with a server default, each is backfilled uniformly, so it carries no
    # per-row state: assert one value across rows and compare the rest
    # separately, so this test keeps covering the two original branches.
    merged_settings = [dict(row) for row in merged["settings"]]
    added_columns = set(merged_settings[0]) - set(expected_settings[0])
    for column in added_columns:
        backfilled = {row.pop(column) for row in merged_settings}
        assert len(backfilled) == 1, (column, backfilled)
        # The restored reset warm-up threshold is this branch's own addition: it
        # must land on the requested 0.0 default instead of merely being uniform.
        if column == "limit_warmup_reset_threshold_percent":
            assert backfilled == {0.0}, (column, backfilled)
    # Revisions after the merge also *retire* dashboard_settings columns (the
    # legacy credential trio, once `dashboard_users` became the only authority).
    # A column that no longer exists carries no per-row state either, and it is
    # not a fact about the two branches this test covers.
    for column in set(expected_settings[0]) - set(merged_settings[0]):
        for row in expected_settings:
            row.pop(column)
    assert merged_settings == expected_settings
    assert [row["upstream_stream_transport"] for row in merged["settings"]] == ["auto", "http", "websocket", "auto"]
    assert merged["retry"] == before["retry"]
    # The overflow branch's schema does not reach head: the feature was
    # withdrawn (#2123) and 20260914_000000_drop_subscription_overflow_schema
    # removes the pin table and both settings columns. The transport branch is
    # untouched, which is what makes this a fact about the merge and not about
    # the withdrawal.
    assert merged["pins"] is None
    assert "subscription_overflow_source_id" not in merged["settings"][0]
    assert check_schema_drift(database.url) == ()

    # Everything below is asserted at the merge, the last revision where both
    # branches' schema coexists. Stepping back there re-creates the overflow
    # schema empty, so seed it in every starting state and the direct-downgrade
    # cases all run with retained settings and non-empty pins.
    # The 20261002 merges descend from both the usage-limit branch and _MERGE,
    # so downgrading to _MERGE rewinds them and the usage-limit revision too.
    command.downgrade(_build_alembic_config(database.url), _MERGE)
    at_merge_revisions = _revisions(database.engine)
    assert _MERGE in at_merge_revisions
    # Later merge revisions can join independent branches. Downgrading this
    # branch must preserve those unrelated heads and their schema, while
    # returning to either parent unwinds the no-op bundle join onto _BUNDLE_PARENT.
    other_heads = set(at_merge_revisions) - {_MERGE}
    expected_other = (other_heads - {_BUNDLE_MERGE}) | {_BUNDLE_PARENT}
    with database.engine.begin() as connection:
        _seed_overflow(connection)
    at_merge = _state(database.engine)
    merge_drift = check_schema_drift(database.url)
    assert len(at_merge["pins"]) == 2
    assert at_merge["settings"][0]["subscription_overflow_source_id"] == "retained-source"

    for parent in _PARENTS:
        command.downgrade(_build_alembic_config(database.url), parent)
        # A direct downgrade to either immediate parent executes only the
        # no-op merge downgrade. Alembic records both unmerged parent heads;
        # it does not execute either parent's schema-removing downgrade.
        assert set(_revisions(database.engine)) == set(_PARENTS) | expected_other
        assert _state(database.engine) == at_merge
        assert check_schema_drift(database.url) == merge_drift

        command.upgrade(_build_alembic_config(database.url), _MERGE)
        assert set(_revisions(database.engine)) == {_MERGE} | expected_other
        assert _state(database.engine) == at_merge
        assert check_schema_drift(database.url) == merge_drift

    # Walking the seeded merge state on to head runs the withdrawal: the pins
    # and the designation go, the transport branch's rows stay.
    result = run_upgrade(database.url, "head", bootstrap_legacy=False)
    assert result.current_revision == head
    assert _revisions(database.engine) == (head,)
    final = _state(database.engine)
    assert final["pins"] is None
    assert "subscription_overflow_source_id" not in final["settings"][0]
    assert [row["upstream_stream_transport"] for row in final["settings"]] == ["auto", "http", "websocket", "auto"]
    assert final["retry"] == before["retry"]
    assert check_schema_drift(database.url) == ()


@pytest.mark.parametrize(
    "historical_revision",
    [
        _BUNDLE_PARENT,
        _BUNDLE_MERGE,
        "20260912_020000_merge_account_bundle_and_dashboard_credentials_heads",
        "20260914_010000_merge_account_bundle_and_oidc_heads",
    ],
)
def test_original_bundle_stamp_upgrades_through_main_without_losing_settings(
    tmp_path: Path, historical_revision: str
) -> None:
    url = f"sqlite:///{tmp_path / 'bundle.sqlite'}"
    config = _build_alembic_config(url)
    original = ScriptDirectory.from_config(config).get_revision(_BUNDLE_PARENT)
    assert original is not None
    assert original.down_revision == ("20260828_010000_add_accounts_email_lower_index", _COMMON_PARENT)
    run_upgrade(url, historical_revision, bootstrap_legacy=False)
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            assert not inspect(connection).has_table("dashboard_scim_tokens")
            connection.execute(text("UPDATE dashboard_settings SET sticky_threads_enabled = 0 WHERE id = 1"))
        for _ in range(2):
            run_upgrade(url, "head", bootstrap_legacy=False)
            with engine.connect() as connection:
                assert inspect(connection).has_table("dashboard_scim_tokens")
                setting = connection.scalar(text("SELECT sticky_threads_enabled FROM dashboard_settings WHERE id = 1"))
                assert setting == 0
            assert check_schema_drift(url) == ()
    finally:
        engine.dispose()


def test_incomplete_bundle_stamp_requires_pre_upgrade_backup(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'mistaken-stamp.sqlite'}"
    run_upgrade(url, _BUNDLE_PARENT, bootstrap_legacy=False)
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text("UPDATE alembic_version SET version_num = :stamp"), {"stamp": _BUNDLE_MERGE})
        before = check_schema_drift(url)
        with pytest.raises(MigrationBootstrapError, match="Restore the backup"):
            run_upgrade(url, "head", bootstrap_legacy=False)
        assert _revisions(engine) == (_BUNDLE_MERGE,)
        assert check_schema_drift(url) == before
    finally:
        engine.dispose()
