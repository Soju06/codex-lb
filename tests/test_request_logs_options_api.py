from __future__ import annotations

import json
from datetime import timedelta

import pytest
from sqlalchemy import text

from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, ApiKey, ModelSource
from app.db.session import SessionLocal, engine
from app.modules.accounts.repository import AccountsRepository
from app.modules.request_logs.repository import RequestLogsRepository

pytestmark = pytest.mark.integration


def _make_account(account_id: str, email: str) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        email=email,
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=utcnow(),
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )


@pytest.mark.asyncio
async def test_request_logs_options_include_cancelled_status(async_client, db_setup):
    now = utcnow()
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_opt_cancelled", "cancelled@example.com"))
        await logs_repo.add_log(
            account_id="acc_opt_cancelled",
            request_id="req_opt_cancelled",
            model="gpt-5.1",
            input_tokens=1,
            output_tokens=0,
            latency_ms=10,
            status="cancelled",
            error_code="client_disconnected",
            requested_at=now,
        )

    response = await async_client.get("/api/request-logs/options")

    assert response.status_code == 200
    assert response.json()["statuses"] == ["cancelled"]


@pytest.mark.asyncio
async def test_request_logs_options_returns_distinct_accounts_and_models(async_client, db_setup):
    now = utcnow()
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_opt_a", "a@example.com"))
        await accounts_repo.upsert(_make_account("acc_opt_b", "b@example.com"))

        await logs_repo.add_log(
            account_id="acc_opt_a",
            request_id="req_opt_1",
            model="gpt-5.1",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="success",
            error_code=None,
            requested_at=now - timedelta(minutes=1),
        )
        await logs_repo.add_log(
            account_id="acc_opt_b",
            request_id="req_opt_2",
            model="gpt-4o",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="error",
            error_code="rate_limit_exceeded",
            error_message="Rate limit reached",
            requested_at=now,
        )

    response = await async_client.get("/api/request-logs/options")
    assert response.status_code == 200
    payload = response.json()
    assert payload["accountIds"] == ["acc_opt_a", "acc_opt_b"]
    assert payload["apiKeys"] == []
    assert payload["modelOptions"] == [
        {"model": "gpt-4o", "reasoningEffort": None},
        {"model": "gpt-5.1", "reasoningEffort": None},
    ]
    assert payload["statuses"] == ["ok", "rate_limit"]


@pytest.mark.asyncio
async def test_request_logs_options_ignores_status_self_filter(async_client, db_setup):
    now = utcnow()
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_opt_ok", "ok@example.com"))
        await accounts_repo.upsert(_make_account("acc_opt_err", "err@example.com"))

        await logs_repo.add_log(
            account_id="acc_opt_ok",
            request_id="req_opt_ok",
            model="gpt-5.1",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="success",
            error_code=None,
            requested_at=now,
        )
        await logs_repo.add_log(
            account_id="acc_opt_err",
            request_id="req_opt_err",
            model="gpt-4o",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="error",
            error_code="rate_limit_exceeded",
            requested_at=now,
        )

    response = await async_client.get("/api/request-logs/options?status=ok")
    assert response.status_code == 200
    payload = response.json()
    assert payload["accountIds"] == ["acc_opt_err", "acc_opt_ok"]
    assert payload["apiKeys"] == []
    assert payload["modelOptions"] == [
        {"model": "gpt-4o", "reasoningEffort": None},
        {"model": "gpt-5.1", "reasoningEffort": None},
    ]
    assert payload["statuses"] == ["ok", "rate_limit"]


@pytest.mark.asyncio
async def test_request_logs_options_ignore_status_matches_unfiltered_response(async_client, db_setup):
    now = utcnow()
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_opt_ok_2", "ok2@example.com"))
        await accounts_repo.upsert(_make_account("acc_opt_quota", "quota@example.com"))

        await logs_repo.add_log(
            account_id="acc_opt_ok_2",
            request_id="req_opt_ok_2",
            model="gpt-5.1",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="success",
            error_code=None,
            requested_at=now,
        )
        await logs_repo.add_log(
            account_id="acc_opt_quota",
            request_id="req_opt_quota",
            model="gpt-5.2",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="error",
            error_code="insufficient_quota",
            requested_at=now,
        )

    base = await async_client.get("/api/request-logs/options")
    with_status = await async_client.get("/api/request-logs/options?status=ok&status=quota")

    assert base.status_code == 200
    assert with_status.status_code == 200
    assert with_status.json() == base.json()


@pytest.mark.asyncio
async def test_request_logs_options_respects_non_status_filters(async_client, db_setup):
    now = utcnow()
    old = now - timedelta(days=10)
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_scope_a", "scope-a@example.com"))
        await accounts_repo.upsert(_make_account("acc_scope_b", "scope-b@example.com"))

        await logs_repo.add_log(
            account_id="acc_scope_a",
            request_id="req_scope_1",
            model="gpt-5.1",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="success",
            error_code=None,
            requested_at=now,
        )
        await logs_repo.add_log(
            account_id="acc_scope_a",
            request_id="req_scope_2",
            model="gpt-5.1",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="error",
            error_code="rate_limit_exceeded",
            requested_at=now,
        )
        await logs_repo.add_log(
            account_id="acc_scope_b",
            request_id="req_scope_3",
            model="gpt-5.2",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="error",
            error_code="insufficient_quota",
            requested_at=old,
        )

    scoped = await async_client.get(
        "/api/request-logs/options"
        "?accountId=acc_scope_a"
        "&modelOption=gpt-5.1:::"
        f"&since={(now - timedelta(hours=1)).isoformat()}"
    )

    assert scoped.status_code == 200
    payload = scoped.json()
    assert payload["accountIds"] == ["acc_scope_a"]
    assert payload["apiKeys"] == []
    assert payload["modelOptions"] == [{"model": "gpt-5.1", "reasoningEffort": None}]
    assert payload["statuses"] == ["ok", "rate_limit"]


@pytest.mark.asyncio
async def test_request_logs_options_return_api_keys_and_ignore_api_key_self_filter(async_client, db_setup):
    now = utcnow()
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_key_opt", "key-opt@example.com"))
        session.add_all(
            [
                ApiKey(
                    id="key_opt_a",
                    name="Alpha Key",
                    key_hash="hash_key_opt_a",
                    key_prefix="sk-alpha",
                ),
                ApiKey(
                    id="key_opt_b",
                    name="Beta Key",
                    key_hash="hash_key_opt_b",
                    key_prefix="sk-beta",
                ),
            ]
        )
        await session.commit()

        await logs_repo.add_log(
            account_id="acc_key_opt",
            request_id="req_key_opt_1",
            model="gpt-5.1",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="success",
            error_code=None,
            requested_at=now - timedelta(minutes=1),
            api_key_id="key_opt_a",
        )
        await logs_repo.add_log(
            account_id="acc_key_opt",
            request_id="req_key_opt_2",
            model="gpt-5.2",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="error",
            error_code="rate_limit_exceeded",
            requested_at=now,
            api_key_id="key_opt_b",
        )

    response = await async_client.get("/api/request-logs/options?apiKeyId=key_opt_a")
    assert response.status_code == 200
    payload = response.json()
    assert payload["accountIds"] == ["acc_key_opt"]
    assert payload["modelOptions"] == [{"model": "gpt-5.1", "reasoningEffort": None}]
    assert payload["statuses"] == ["ok"]
    assert payload["apiKeys"] == [
        {"id": "key_opt_a", "name": "Alpha Key", "keyPrefix": "sk-alpha"},
        {"id": "key_opt_b", "name": "Beta Key", "keyPrefix": "sk-beta"},
    ]


@pytest.mark.asyncio
async def test_request_logs_options_unfiltered_skip_scan_covers_pair_facets(async_client, db_setup):
    """Unfiltered options use the skip-scan path; pair facets must include
    NULL and non-NULL second columns for the same leading value, in order."""
    now = utcnow()
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_pair", "pair@example.com"))

        for request_id, model, effort, status, error_code in (
            ("req_pair_1", "gpt-5.1", None, "success", None),
            ("req_pair_2", "gpt-5.1", "high", "error", "rate_limit_exceeded"),
            ("req_pair_3", "gpt-5.1", "low", "error", "insufficient_quota"),
            ("req_pair_4", "gpt-4o", "medium", "success", None),
        ):
            await logs_repo.add_log(
                account_id="acc_pair",
                request_id=request_id,
                model=model,
                reasoning_effort=effort,
                input_tokens=10,
                output_tokens=10,
                latency_ms=100,
                status=status,
                error_code=error_code,
                requested_at=now,
            )

    response = await async_client.get("/api/request-logs/options")
    assert response.status_code == 200
    payload = response.json()
    assert payload["accountIds"] == ["acc_pair"]
    # NULL pair placement follows the backend's ASC NULL ordering, matching
    # the legacy DISTINCT path (SQLite and MySQL/MariaDB: first, PostgreSQL:
    # last).
    null_pair = {"model": "gpt-5.1", "reasoningEffort": None}
    non_null_pairs = [
        {"model": "gpt-5.1", "reasoningEffort": "high"},
        {"model": "gpt-5.1", "reasoningEffort": "low"},
    ]
    nulls_first = engine.dialect.name in ("sqlite", "mysql", "mariadb")
    gpt51_pairs = [null_pair, *non_null_pairs] if nulls_first else [*non_null_pairs, null_pair]
    assert payload["modelOptions"] == [{"model": "gpt-4o", "reasoningEffort": "medium"}, *gpt51_pairs]
    assert payload["statuses"] == ["ok", "rate_limit", "quota"]


@pytest.mark.asyncio
async def test_request_logs_options_unfiltered_excludes_soft_deleted(async_client, db_setup):
    now = utcnow()
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_live", "live@example.com"))
        await logs_repo.add_log(
            account_id="acc_live",
            request_id="req_live",
            model="gpt-5.1",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="success",
            error_code=None,
            requested_at=now,
        )
        deleted = await logs_repo.add_log(
            account_id="acc_live",
            request_id="req_deleted",
            model="gpt-ghost",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="error",
            error_code="ghost_error",
            requested_at=now,
        )
        deleted.deleted_at = utcnow()
        await session.commit()

    response = await async_client.get("/api/request-logs/options")
    assert response.status_code == 200
    payload = response.json()
    assert payload["modelOptions"] == [{"model": "gpt-5.1", "reasoningEffort": None}]
    assert payload["statuses"] == ["ok"]


@pytest.mark.asyncio
async def test_request_logs_options_empty_table(async_client, db_setup):
    response = await async_client.get("/api/request-logs/options")
    assert response.status_code == 200
    payload = response.json()
    assert payload["accountIds"] == []
    assert payload["modelOptions"] == []
    assert payload["apiKeys"] == []
    assert payload["statuses"] == []


@pytest.mark.asyncio
async def test_request_logs_options_unfiltered_matches_wide_since_filter(async_client, db_setup):
    """Parity oracle: the unfiltered (skip-scan) response must equal a
    since-filtered (legacy DISTINCT) response covering all rows."""
    now = utcnow()
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_par_a", "par-a@example.com"))
        await accounts_repo.upsert(_make_account("acc_par_b", "par-b@example.com"))
        for index, (account_id, model, effort, status, error_code) in enumerate(
            (
                ("acc_par_a", "gpt-5.1", "high", "success", None),
                ("acc_par_a", "gpt-5.1", None, "error", "rate_limit_exceeded"),
                ("acc_par_b", "gpt-4o", "low", "error", "insufficient_quota"),
                ("acc_par_b", "o4-mini", None, "success", None),
            )
        ):
            await logs_repo.add_log(
                account_id=account_id,
                request_id=f"req_par_{index}",
                model=model,
                reasoning_effort=effort,
                input_tokens=10,
                output_tokens=10,
                latency_ms=100,
                status=status,
                error_code=error_code,
                requested_at=now - timedelta(minutes=index),
            )

    unfiltered = await async_client.get("/api/request-logs/options")
    filtered = await async_client.get(f"/api/request-logs/options?since={(now - timedelta(days=1)).isoformat()}")
    assert unfiltered.status_code == 200
    assert filtered.status_code == 200
    assert unfiltered.json() == filtered.json()


@pytest.mark.asyncio
async def test_request_logs_options_unfiltered_preserves_empty_string_second_column(async_client, db_setup):
    """Legacy DISTINCT drops falsy leading values but preserves empty-string
    second columns; the skip-scan path must match."""
    now = utcnow()
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_empty", "empty@example.com"))
        await logs_repo.add_log(
            account_id="acc_empty",
            request_id="req_empty_effort",
            model="gpt-5.1",
            reasoning_effort="",
            input_tokens=10,
            output_tokens=10,
            latency_ms=100,
            status="success",
            error_code=None,
            requested_at=now,
        )

    unfiltered = await async_client.get("/api/request-logs/options")
    filtered = await async_client.get(f"/api/request-logs/options?since={(now - timedelta(days=1)).isoformat()}")
    assert unfiltered.status_code == 200
    assert unfiltered.json() == filtered.json()
    assert unfiltered.json()["modelOptions"] == [{"model": "gpt-5.1", "reasoningEffort": ""}]


@pytest.mark.asyncio
async def test_request_logs_options_unfiltered_returns_api_key_facet(async_client, db_setup):
    now = utcnow()
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_key_skip", "key-skip@example.com"))
        session.add_all(
            [
                ApiKey(id="key_skip_a", name="Alpha", key_hash="hash_skip_a", key_prefix="sk-a"),
                ApiKey(id="key_skip_b", name="Beta", key_hash="hash_skip_b", key_prefix="sk-b"),
            ]
        )
        await session.commit()
        for index, key_id in enumerate(("key_skip_a", "key_skip_b", None)):
            await logs_repo.add_log(
                account_id="acc_key_skip",
                request_id=f"req_key_skip_{index}",
                model="gpt-5.1",
                input_tokens=10,
                output_tokens=10,
                latency_ms=100,
                status="success",
                error_code=None,
                requested_at=now,
                api_key_id=key_id,
            )

    response = await async_client.get("/api/request-logs/options")
    assert response.status_code == 200
    assert [key["id"] for key in response.json()["apiKeys"]] == ["key_skip_a", "key_skip_b"]


@pytest.mark.asyncio
async def test_request_logs_options_unfiltered_issues_no_distinct_statements(async_client, db_setup):
    """The spec requires bounded probes for unfiltered facets: no facet may
    run a DISTINCT pass over request_logs."""
    import re

    from sqlalchemy import event

    now = utcnow()
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        logs_repo = RequestLogsRepository(session)
        await accounts_repo.upsert(_make_account("acc_shape", "shape@example.com"))
        for index, model in enumerate(("gpt-4o", "gpt-5.1", "o4-mini")):
            await logs_repo.add_log(
                account_id="acc_shape",
                request_id=f"req_shape_{index}",
                model=model,
                input_tokens=10,
                output_tokens=10,
                latency_ms=100,
                status="success",
                error_code=None,
                requested_at=now,
            )

    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _capture)
    try:
        response = await async_client.get("/api/request-logs/options")
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _capture)

    assert response.status_code == 200
    assert len(response.json()["modelOptions"]) == 3
    options_statements = [stmt for stmt in statements if "request_logs" in stmt]
    assert options_statements, "expected captured facet statements"
    assert not any(re.search(r"SELECT\s+DISTINCT\b", stmt, re.IGNORECASE) for stmt in options_statements)
    assert any("facet_skip" in stmt for stmt in options_statements)


# PostgreSQL plan pin for the live-row partial facet indexes. Seed shape
# mirrors production: thousands of live rows spread over several models, api
# keys and statuses (so a full pass over any live-row index, including the
# partial ``idx_logs_dash_usage_covering``, is materially costlier than a
# probe), soft-deleted rows sharing the live values, and a large soft-deleted
# cohort on values no live row carries, sorting before or between the live
# values (``key_ghost`` < ``key_live_*``, ``gpt-5.1`` < ``gpt-ghost`` <
# ``o4-mini``, ``ghost_error`` < ``rate_limit_exceeded``) so a non-partial
# facet index walks the whole cohort before reaching the next live value
# (measured: 20k ``Rows Removed by Filter`` on ``idx_logs_model_effort_time``
# without the live index versus one index step with it).
_LIVE_FACET_SEED_ROWS = 3_000
_DEAD_SHARED_SEED_ROWS = 3_000
_DEAD_COHORT_SEED_ROWS = 20_000
# Each probe is a single btree step (``LIMIT 1`` MinMax form) on the live-row
# index; the bound is a constant, never the soft-deleted cohort size.
_PROBE_ROW_BOUND = 1
# Statement -> live-row index it must be served by. Every facet statement
# carries the status clause, so the status/error-code pair is matched last;
# account probes have no live index (soft deletion detaches account_id).
_LIVE_FACET_INDEX_BY_COLUMN: tuple[tuple[str, str | None], ...] = (
    # The upstream facet uses a regular source index, not a live-row index.
    ("request_logs.model_source_id", None),
    ("request_logs.api_key_id", "idx_logs_live_api_key"),
    ("request_logs.model", "idx_logs_live_model_effort"),
    ("request_logs.account_id", None),
    ("request_logs.status", "idx_logs_live_status_error"),
)


_LIVE_FACET_INDEX_NAMES = tuple(name for _column, name in _LIVE_FACET_INDEX_BY_COLUMN if name is not None)


def _expected_live_index(sql: str) -> str | None:
    for column, index_name in _LIVE_FACET_INDEX_BY_COLUMN:
        if column in sql:
            return index_name
    raise AssertionError(f"unrecognised facet statement: {sql}")


async def _seed_live_facet_corpus() -> None:
    """Bulk-seed the plan-pin corpus with PostgreSQL ``generate_series``."""
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        await accounts_repo.upsert(_make_account("acc_facets", "facets@example.com"))
        session.add(ApiKey(id="key_live_a", name="Live A", key_hash="hash_live_a", key_prefix="sk-la"))
        session.add(ApiKey(id="key_live_b", name="Live B", key_hash="hash_live_b", key_prefix="sk-lb"))
        await session.commit()
        live_values = (
            "(ARRAY['key_live_a', 'key_live_b'])[1 + n % 2], "
            "(ARRAY['gpt-4o', 'gpt-5.1', 'o4-mini'])[1 + n % 3], "
            "CASE WHEN (n / 3) % 2 = 0 THEN 'high' END, "
            "(ARRAY['success', 'error', 'cancelled'])[1 + (n / 6) % 3], "
            "CASE WHEN (n / 6) % 3 = 1 AND n % 2 = 0 THEN 'rate_limit_exceeded' END"
        )
        columns = (
            "(account_id, api_key_id, request_id, requested_at, deleted_at, "
            "model, reasoning_effort, status, error_code)"
        )
        await session.execute(
            text(
                f"INSERT INTO request_logs {columns} "
                "SELECT 'acc_facets', k, 'req_live_' || n, now() - n * interval '1 second', NULL, m, e, s, c "
                f"FROM generate_series(1, :rows) AS n, LATERAL (SELECT {live_values}) AS v(k, m, e, s, c)"
            ),
            {"rows": _LIVE_FACET_SEED_ROWS},
        )
        # Soft-deleted rows sharing the live values, older than the live rows.
        await session.execute(
            text(
                f"INSERT INTO request_logs {columns} "
                "SELECT NULL, k, 'req_dead_shared_' || n, now() - interval '30 days' - n * interval '1 second', "
                "now(), m, e, s, c "
                f"FROM generate_series(1, :rows) AS n, LATERAL (SELECT {live_values}) AS v(k, m, e, s, c)"
            ),
            {"rows": _DEAD_SHARED_SEED_ROWS},
        )
        # Soft-deleted cohort on values no live row carries.
        await session.execute(
            text(
                f"INSERT INTO request_logs {columns} "
                "SELECT NULL, 'key_ghost', 'req_dead_cohort_' || n, "
                "now() - interval '30 days' - n * interval '1 second', now(), "
                "'gpt-ghost', 'high', 'error', 'ghost_error' FROM generate_series(1, :rows) AS n"
            ),
            {"rows": _DEAD_COHORT_SEED_ROWS},
        )
        await session.commit()
    autocommit_engine = engine.execution_options(isolation_level="AUTOCOMMIT")
    async with autocommit_engine.connect() as conn:
        await conn.execute(text("VACUUM (ANALYZE) request_logs"))


def _plan_nodes(plan: dict) -> list[dict]:
    nodes = [plan]
    for child in plan.get("Plans", ()):
        nodes.extend(_plan_nodes(child))
    return nodes


@pytest.mark.asyncio
@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="PostgreSQL-only query plan test")
async def test_request_logs_options_facet_probes_use_live_row_indexes_postgresql(async_client, db_setup):
    """Every production ``facet_skip`` statement (leading skip scan, per-value
    second-column skip scan and ``(value, NULL)`` probe) for the model, api-key
    and status facets is served by its live-row partial index: no rows removed
    by filter and a constant number of index entries per probe, independent of
    the soft-deleted cohort. The statements are captured from the real options
    call and re-run under EXPLAIN ANALYZE rather than hand-written."""
    from sqlalchemy import event
    from sqlalchemy.sql import Select

    await _seed_live_facet_corpus()

    captured: list[str] = []

    def _capture(conn, clauseelement, multiparams, params, execution_options):
        if isinstance(clauseelement, Select):
            compiled = clauseelement.compile(dialect=engine.dialect, compile_kwargs={"literal_binds": True})
            captured.append(str(compiled))

    event.listen(engine.sync_engine, "before_execute", _capture)
    try:
        response = await async_client.get("/api/request-logs/options")
    finally:
        event.remove(engine.sync_engine, "before_execute", _capture)

    assert response.status_code == 200
    payload = response.json()
    assert payload["accountIds"] == ["acc_facets"]
    assert sorted({option["model"] for option in payload["modelOptions"]}) == ["gpt-4o", "gpt-5.1", "o4-mini"]
    assert [key["id"] for key in payload["apiKeys"]] == ["key_live_a", "key_live_b"]
    assert payload["statuses"] == ["ok", "cancelled", "rate_limit", "error"]

    facet_statements = [sql for sql in captured if "FROM request_logs" in sql]
    assert any("facet_skip" in sql for sql in facet_statements)
    # Leading skip scans, second-column skip scans and (value, NULL) probes.
    assert any("request_logs.reasoning_effort IS NULL" in sql for sql in facet_statements)
    assert any("min(request_logs.reasoning_effort)" in sql for sql in facet_statements)
    assert any("min(request_logs.error_code)" in sql for sql in facet_statements)

    async with SessionLocal() as session:
        live_row_indexes = {
            str(name)
            for (name,) in (
                await session.execute(
                    text(
                        "SELECT indexname FROM pg_indexes WHERE tablename = 'request_logs' "
                        "AND indexdef LIKE '%WHERE (deleted_at IS NULL)'"
                    )
                )
            ).all()
        }
        assert set(_LIVE_FACET_INDEX_NAMES) <= live_row_indexes
        for sql in facet_statements:
            expected_index = _expected_live_index(sql)
            plan_rows = await session.execute(
                text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql.replace(":", r"\:"))
            )
            plan_document = plan_rows.scalar_one()
            if isinstance(plan_document, str):
                plan_document = json.loads(plan_document)
            scans = [
                node for node in _plan_nodes(plan_document[0]["Plan"]) if node.get("Relation Name") == "request_logs"
            ]
            assert scans, f"no request_logs scan in plan for {sql}"
            if expected_index is None:
                continue
            index_names = {node.get("Index Name") for node in scans}
            if "min(" not in sql:
                # ``(value, NULL)`` existence probe: LIMIT-1 costed, so the
                # planner may take any index whose predicate excludes the
                # soft-deleted rows (the facet index or the partial covering
                # index); either way the cohort is never walked.
                assert index_names <= live_row_indexes, f"{sql}: {scans}"
                assert all(int(node.get("Actual Rows", 0)) <= _PROBE_ROW_BOUND for node in scans), f"{sql}: {scans}"
                continue
            assert index_names == {expected_index}, f"{sql}: {scans}"
            assert sum(int(node.get("Rows Removed by Filter", 0)) for node in scans) == 0, f"{sql}: {scans}"
            assert all(int(node.get("Actual Rows", 0)) <= _PROBE_ROW_BOUND for node in scans), f"{sql}: {scans}"


# --- Upstream facet (issue #1870) -------------------------------------------


async def _add_upstream_log(
    logs_repo: RequestLogsRepository,
    request_id: str,
    *,
    source_id: str | None,
    kind: str | None = "openai_compatible",
    model: str = "gpt-5.1",
    requested_at=None,
    status: str = "success",
):
    return await logs_repo.add_log(
        account_id=None,
        request_id=request_id,
        model=model,
        input_tokens=1,
        output_tokens=1,
        latency_ms=10,
        status=status,
        error_code=None,
        requested_at=requested_at or utcnow(),
        model_source_id=source_id,
        model_source_kind=kind if source_id else None,
        source="model_source" if source_id else None,
    )


def _model_source(source_id: str, name: str, kind: str = "openai_compatible") -> ModelSource:
    return ModelSource(id=source_id, name=name, kind=kind, base_url=f"https://{source_id}.example.invalid/v1")


@pytest.mark.asyncio
async def test_request_logs_options_return_upstream_facet(async_client, db_setup):
    async with SessionLocal() as session:
        session.add(_model_source("src_vllm", "Local vLLM"))
        await session.commit()
        logs_repo = RequestLogsRepository(session)
        await _add_upstream_log(logs_repo, "req_up_pool", source_id=None)
        await _add_upstream_log(logs_repo, "req_up_vllm", source_id="src_vllm")

    response = await async_client.get("/api/request-logs/options")

    assert response.status_code == 200
    assert response.json()["upstreams"] == [
        {
            "id": "subscription_pool",
            "type": "subscription_pool",
            "displayName": None,
            "modelSourceKind": None,
            "isDeleted": False,
        },
        {
            "id": "src_vllm",
            "type": "model_source",
            "displayName": "Local vLLM",
            "modelSourceKind": "openai_compatible",
            "isDeleted": False,
        },
    ]
    assert "example.invalid" not in response.text


@pytest.mark.asyncio
async def test_request_logs_options_upstream_facet_is_empty_without_logs(async_client, db_setup):
    async with SessionLocal() as session:
        session.add(_model_source("src_idle", "Idle source"))
        await session.commit()

    response = await async_client.get("/api/request-logs/options")

    assert response.json()["upstreams"] == []


@pytest.mark.asyncio
async def test_request_logs_options_upstream_rename_keeps_id(async_client, db_setup):
    async with SessionLocal() as session:
        session.add(_model_source("src_rename", "Before"))
        await session.commit()
        logs_repo = RequestLogsRepository(session)
        await _add_upstream_log(logs_repo, "req_rename", source_id="src_rename")
        source = await session.get(ModelSource, "src_rename")
        assert source is not None
        source.name = "After"
        await session.commit()

    response = await async_client.get("/api/request-logs/options")

    upstreams = response.json()["upstreams"]
    assert [(option["id"], option["displayName"]) for option in upstreams] == [("src_rename", "After")]


@pytest.mark.asyncio
async def test_request_logs_options_deleted_source_keeps_option_and_filter(async_client, db_setup):
    async with SessionLocal() as session:
        session.add(_model_source("src_gone", "Gone soon", kind="anthropic_compatible"))
        await session.commit()
        logs_repo = RequestLogsRepository(session)
        await _add_upstream_log(logs_repo, "req_gone", source_id="src_gone", kind="anthropic_compatible")
        await _add_upstream_log(logs_repo, "req_gone_pool", source_id=None)
        source = await session.get(ModelSource, "src_gone")
        assert source is not None
        await session.delete(source)
        await session.commit()

    options = await async_client.get("/api/request-logs/options")
    listing = await async_client.get("/api/request-logs", params={"upstream": "src_gone"})

    assert options.json()["upstreams"][1] == {
        "id": "src_gone",
        "type": "model_source",
        "displayName": None,
        "modelSourceKind": "anthropic_compatible",
        "isDeleted": True,
    }
    assert [row["requestId"] for row in listing.json()["requests"]] == ["req_gone"]


@pytest.mark.asyncio
async def test_request_logs_options_upstream_ignores_self_filter(async_client, db_setup):
    async with SessionLocal() as session:
        logs_repo = RequestLogsRepository(session)
        await _add_upstream_log(logs_repo, "req_self_pool", source_id=None, model="pool-model")
        await _add_upstream_log(logs_repo, "req_self_a", source_id="src_self_a", model="source-model")

    selected = await async_client.get("/api/request-logs/options", params={"upstream": "src_self_a"})

    payload = selected.json()
    assert [option["id"] for option in payload["upstreams"]] == ["subscription_pool", "src_self_a"]
    # Every other facet applies the upstream selection.
    assert payload["modelOptions"] == [{"model": "source-model", "reasoningEffort": None}]


@pytest.mark.asyncio
async def test_request_logs_options_upstream_narrowed_by_other_facets(async_client, db_setup):
    async with SessionLocal() as session:
        logs_repo = RequestLogsRepository(session)
        await _add_upstream_log(logs_repo, "req_cross_pool", source_id=None, model="pool-model")
        await _add_upstream_log(logs_repo, "req_cross_a", source_id="src_cross_a", model="source-model")

    response = await async_client.get("/api/request-logs/options", params={"modelOption": "source-model"})

    assert [option["id"] for option in response.json()["upstreams"]] == ["src_cross_a"]


@pytest.mark.asyncio
async def test_request_logs_options_status_narrows_upstreams_without_self_filtering(async_client, db_setup):
    async with SessionLocal() as session:
        logs_repo = RequestLogsRepository(session)
        await _add_upstream_log(logs_repo, "req_status_pool", source_id=None)
        await _add_upstream_log(logs_repo, "req_status_source", source_id="src_status", status="error")

    response = await async_client.get("/api/request-logs/options", params={"status": "error"})

    assert response.status_code == 200
    payload = response.json()
    assert [option["id"] for option in payload["upstreams"]] == ["src_status"]
    assert payload["statuses"] == ["ok", "error"]

    combined = await async_client.get(
        "/api/request-logs/options", params=[("status", "error"), ("upstream", "subscription_pool")]
    )
    assert combined.status_code == 200
    assert [option["id"] for option in combined.json()["upstreams"]] == ["src_status"]


@pytest.mark.asyncio
@pytest.mark.skipif(engine.dialect.name != "postgresql", reason="PostgreSQL upstream probe selection")
async def test_request_logs_options_success_only_upstreams_use_index_probes(async_client, db_setup, record_property):
    from sqlalchemy import event

    async with SessionLocal() as session:
        logs_repo = RequestLogsRepository(session)
        await _add_upstream_log(logs_repo, "req_success_pool", source_id=None)
        await _add_upstream_log(logs_repo, "req_visible_success", source_id="src_success")
        await _add_upstream_log(logs_repo, "req_failed_source", source_id="src_failed", status="error")
        hidden = await _add_upstream_log(logs_repo, "req_deleted_success", source_id="src_failed")
        hidden.deleted_at = utcnow()
        await session.commit()

    statements: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "request_logs.model_source_id" in statement:
            statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        response = await async_client.get("/api/request-logs/options", params={"status": "ok"})
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)

    assert response.status_code == 200
    assert [option["id"] for option in response.json()["upstreams"]] == ["subscription_pool", "src_success"]
    assert any("min(request_logs.model_source_id)" in statement for statement in statements)
    assert all("SELECT DISTINCT" not in statement for statement in statements)
    record_property("upstream_facet_queries", len(statements))


@pytest.mark.asyncio
async def test_request_logs_options_upstream_excludes_soft_deleted(async_client, db_setup):
    async with SessionLocal() as session:
        logs_repo = RequestLogsRepository(session)
        await _add_upstream_log(logs_repo, "req_soft_pool", source_id=None)
        deleted = await _add_upstream_log(logs_repo, "req_soft_src", source_id="src_soft_only")
        deleted.deleted_at = utcnow()
        await session.commit()

    response = await async_client.get("/api/request-logs/options")

    assert [option["id"] for option in response.json()["upstreams"]] == ["subscription_pool"]


@pytest.mark.asyncio
async def test_request_logs_options_unfiltered_upstream_matches_distinct_path(async_client, db_setup):
    """Parity oracle for the upstream skip-scan: the unfiltered response must
    equal a since-filtered (DISTINCT) response covering every row, and the
    unfiltered call must not run a DISTINCT pass."""
    import re

    from sqlalchemy import event

    now = utcnow()
    async with SessionLocal() as session:
        session.add_all([_model_source("src_par_b", "Beta"), _model_source("src_par_a", "Alpha")])
        await session.commit()
        logs_repo = RequestLogsRepository(session)
        for index, source_id in enumerate((None, "src_par_b", "src_par_a", "src_par_b", None, "src_par_gone")):
            await _add_upstream_log(
                logs_repo,
                f"req_par_up_{index}",
                source_id=source_id,
                requested_at=now - timedelta(minutes=index),
            )
        hidden = await _add_upstream_log(logs_repo, "req_par_up_hidden", source_id="src_par_hidden")
        hidden.deleted_at = utcnow()
        await session.commit()

    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _capture)
    try:
        unfiltered = await async_client.get("/api/request-logs/options")
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", _capture)
    filtered = await async_client.get(
        "/api/request-logs/options", params={"since": (now - timedelta(days=1)).isoformat()}
    )

    assert unfiltered.json()["upstreams"] == filtered.json()["upstreams"]
    assert [option["id"] for option in unfiltered.json()["upstreams"]] == [
        "subscription_pool",
        "src_par_a",
        "src_par_b",
        "src_par_gone",
    ]
    request_log_statements = [stmt for stmt in statements if "request_logs" in stmt]
    assert not any(re.search(r"SELECT\s+DISTINCT\b", stmt, re.IGNORECASE) for stmt in request_log_statements)


@pytest.mark.asyncio
async def test_request_logs_options_subscription_pool_probe_uses_source_index_sqlite(async_client, db_setup):
    """With planner statistics and no NULL-source rows, the subscription-pool
    probe must still walk idx_logs_model_source_deleted instead of every live row."""
    from sqlalchemy import event, insert

    from app.db.models import RequestLog

    if engine.sync_engine.dialect.name != "sqlite":
        pytest.skip("SQLite-only query plan test")

    now = utcnow()
    async with SessionLocal() as session:
        await session.execute(
            insert(RequestLog),
            [
                {
                    "request_id": f"req_plan_{index}",
                    "model": "gpt-5.1",
                    "status": "success",
                    "requested_at": now - timedelta(seconds=index),
                    "model_source_id": f"src_plan_{index % 3}",
                    "model_source_kind": "openai_compatible",
                }
                for index in range(5000)
            ],
        )
        await session.commit()
    async with engine.begin() as conn:
        await conn.execute(text("ANALYZE"))
    try:
        captured: list[tuple[str, tuple[object, ...]]] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):
            if "model_source_id IS NULL" in statement:
                captured.append((statement, parameters))

        event.listen(engine.sync_engine, "before_cursor_execute", _capture)
        try:
            response = await async_client.get("/api/request-logs/options")
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _capture)

        assert response.status_code == 200
        assert [option["id"] for option in response.json()["upstreams"]] == ["src_plan_0", "src_plan_1", "src_plan_2"]
        assert len(captured) == 1
        statement, parameters = captured[0]
        async with engine.connect() as conn:
            plan_rows = (await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)).fetchall()
        details = " | ".join(str(row[-1]) for row in plan_rows)
        assert "idx_logs_model_source_deleted" in details, details
        assert "idx_logs_deleted_at_requested_at_id" not in details, details
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS sqlite_stat1"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("live_pool_row", "expected_upstreams"),
    [
        (False, ["src_deleted_cohort"]),
        (True, ["subscription_pool", "src_deleted_cohort"]),
    ],
    ids=["no-live-pool-row", "live-pool-row-behind-deleted-cohort"],
)
async def test_request_logs_options_subscription_pool_probe_bounded_under_deleted_cohort_sqlite(
    async_client, db_setup, live_pool_row, expected_upstreams
):
    """Probe work stays O(1) as soft-deleted NULL-source history grows."""
    from sqlalchemy import event, insert

    from app.db.models import RequestLog

    if engine.sync_engine.dialect.name != "sqlite":
        pytest.skip("SQLite-only query work-bound test")

    now = utcnow()
    deleted_count = 20_000
    async with SessionLocal() as session:
        await session.execute(
            insert(RequestLog),
            [
                {
                    "request_id": f"req_cohort_src_{index}",
                    "model": "gpt-5.1",
                    "status": "success",
                    "requested_at": now - timedelta(seconds=index),
                    "model_source_id": "src_deleted_cohort",
                    "model_source_kind": "openai_compatible",
                }
                for index in range(100)
            ],
        )
        await session.execute(
            insert(RequestLog),
            [
                {
                    "request_id": f"req_cohort_del_{index}",
                    "model": "gpt-5.1",
                    "status": "success",
                    "requested_at": now - timedelta(hours=2, seconds=index),
                    "deleted_at": now,
                    "model_source_id": None,
                }
                for index in range(deleted_count)
            ],
        )
        if live_pool_row:
            await _add_upstream_log(
                RequestLogsRepository(session),
                "req_cohort_live_pool",
                source_id=None,
                requested_at=now - timedelta(minutes=5),
            )
        await session.commit()
    async with engine.begin() as conn:
        await conn.execute(text("ANALYZE"))
    try:
        captured: list[tuple[str, tuple[object, ...]]] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):
            if "model_source_id IS NULL" in statement:
                captured.append((statement, parameters))

        event.listen(engine.sync_engine, "before_cursor_execute", _capture)
        try:
            response = await async_client.get("/api/request-logs/options")
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _capture)

        assert response.status_code == 200
        assert [option["id"] for option in response.json()["upstreams"]] == expected_upstreams
        assert len(captured) == 1
        statement, parameters = captured[0]

        steps = 0

        def _count_step() -> int:
            nonlocal steps
            steps += 1
            return 0

        async with engine.connect() as conn:
            raw_conn = await conn.get_raw_connection()
            driver_conn = raw_conn.driver_connection
            assert driver_conn is not None
            await driver_conn.set_progress_handler(_count_step, 1)
            try:
                rows = (await conn.exec_driver_sql(statement, parameters)).fetchall()
            finally:
                await driver_conn.set_progress_handler(None, 0)
            plan_rows = (await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)).fetchall()

        assert (len(rows) == 1) is live_pool_row
        details = " | ".join(str(row[-1]) for row in plan_rows)
        assert "idx_logs_model_source_deleted" in details, details
        assert 0 < steps < 1000, (
            f"Probe executed {steps:,} SQLite VM steps for {deleted_count:,} deleted rows ({details})"
        )
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS sqlite_stat1"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("live_pool_row", "expected_upstreams"),
    [
        (True, ["subscription_pool", "src_deleted_pool_case"]),
        (False, ["src_deleted_pool_case"]),
    ],
    ids=["deleted-pool-row-before-live-one", "only-deleted-pool-rows"],
)
async def test_request_logs_options_subscription_pool_skips_soft_deleted_rows(
    async_client, db_setup, live_pool_row, expected_upstreams
):
    """The subscription-pool probe must ignore soft-deleted NULL-source rows,
    including one that sorts ahead of a live row in idx_logs_model_source_time."""
    now = utcnow()
    async with SessionLocal() as session:
        logs_repo = RequestLogsRepository(session)
        await _add_upstream_log(logs_repo, "req_pool_source_row", source_id="src_deleted_pool_case", requested_at=now)
        for index in range(2):
            deleted = await _add_upstream_log(
                logs_repo,
                f"req_pool_deleted_{index}",
                source_id=None,
                requested_at=now - timedelta(hours=2, minutes=index),
            )
            deleted.deleted_at = utcnow()
        if live_pool_row:
            await _add_upstream_log(logs_repo, "req_pool_live", source_id=None, requested_at=now - timedelta(hours=1))
        await session.commit()

    unfiltered = await async_client.get("/api/request-logs/options")
    filtered = await async_client.get(
        "/api/request-logs/options", params={"since": (now - timedelta(days=1)).isoformat()}
    )

    assert [option["id"] for option in unfiltered.json()["upstreams"]] == expected_upstreams
    assert [option["id"] for option in filtered.json()["upstreams"]] == expected_upstreams
