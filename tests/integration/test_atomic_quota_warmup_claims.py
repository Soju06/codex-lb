"""Multi-replica regression tests for atomic quota/warmup budget claims.

Each test simulates two replicas (or two processes sharing one SQLite file) as
two independent sessions over the shared test database. The process-local
``sqlite_writer_section`` lock is patched to a no-op where the scenario models
separate processes, because separate processes never share that lock.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text, update

from app.core.config.dashboard_overrides import with_dashboard_overrides
from app.core.config.settings import get_settings
from app.core.config.settings_cache import get_settings_cache
from app.core.crypto import TokenEncryptor
from app.core.utils.time import naive_utc_to_epoch, utcnow
from app.db.models import (
    Account,
    AccountLimitWarmup,
    AccountStatus,
    DashboardSettings,
    QuotaPlannerDecision,
    RequestLog,
    UsageHistory,
)
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.limit_warmup import repository as limit_warmup_repository_module
from app.modules.limit_warmup import service as limit_warmup_service_module
from app.modules.limit_warmup.repository import LimitWarmupRepository
from app.modules.limit_warmup.service import LimitWarmupService, StreamingLimitWarmupSender
from app.modules.quota_planner import repository as quota_planner_repository_module
from app.modules.quota_planner.logic import PlannerSettings
from app.modules.quota_planner.repository import QuotaPlannerRepository
from app.modules.quota_planner.scheduler import QuotaPlannerScheduler
from app.modules.quota_planner.warmup import QuotaWarmupService, WarmupUsage, _warmup_request_id
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.settings.repository import SettingsRepository
from app.modules.usage.repository import UsageRepository

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _noop_writer_section() -> AsyncGenerator[None]:
    yield


def _simulate_separate_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the process-local SQLite writer lock shared by both replicas.

    Two real processes each have their own lock, so it provides no cross-process
    serialization; removing it in-test reproduces that topology.
    """
    monkeypatch.setattr(limit_warmup_repository_module, "sqlite_writer_section", _noop_writer_section)
    monkeypatch.setattr(quota_planner_repository_module, "sqlite_writer_section", _noop_writer_section)


def _account(account_id: str) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        email=f"{account_id}@example.test",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=utcnow(),
        status=AccountStatus.ACTIVE,
    )


def _midnight():
    return utcnow().replace(hour=0, minute=0, second=0, microsecond=0)


@pytest.mark.asyncio
async def test_reset_warmup_settlement_preserves_newer_operator_policy(async_client, monkeypatch, db_setup):
    del db_setup
    account_id = "reset-warmup-observational-authorization"
    now = utcnow()
    reset_at = naive_utc_to_epoch(now) + 18_000
    async with SessionLocal() as session:
        account = _account(account_id)
        account.limit_warmup_enabled = True
        account.usage_limit_enabled = True
        account.usage_limit_percent = 10
        after = UsageHistory(
            account_id=account_id,
            used_percent=0,
            reset_at=reset_at,
            window="primary",
            window_minutes=300,
            recorded_at=now,
        )
        session.add_all([account, after])
        dashboard_settings = await SettingsRepository(session).get_or_create()
        dashboard_settings.limit_warmup_enabled = True
        dashboard_settings.limit_warmup_windows = "primary"
        dashboard_settings.limit_warmup_model = "gpt-5.1-codex-mini"
        await session.commit()

    async def save_policy(percent: float) -> None:
        response = await async_client.put(
            f"/api/accounts/{account_id}/usage-limit", json={"enabled": True, "percent": percent}
        )
        assert response.status_code == 200

    original_snapshot = UsageRepository.account_usage_limit_snapshot

    async def authorize_after_edit(self, owner_id: str):
        # The sender's session still owns the account loaded at 10%.
        await save_policy(20)
        return await original_snapshot(self, owner_id)

    async def ensure_fresh(target: Account) -> Account:
        return target

    async def send_probe(*args, **kwargs):
        await save_policy(30)
        yield 'data: {"type":"response.completed","response":{"id":"reset-warmup-completed"}}\n\n'

    monkeypatch.setattr(UsageRepository, "account_usage_limit_snapshot", authorize_after_edit)
    monkeypatch.setattr(limit_warmup_service_module, "stream_responses", send_probe)
    async with SessionLocal() as session:
        saved = await session.get(Account, account_id)
        assert saved is not None
        sender = StreamingLimitWarmupSender(AccountsRepository(session))
        monkeypatch.setattr(sender._auth_manager, "ensure_fresh", ensure_fresh)
        service = LimitWarmupService(LimitWarmupRepository(session), RequestLogsRepository(session), sender=sender)
        await service.run_after_usage_refresh(
            accounts=[saved],
            settings=dashboard_settings,
            before_primary={
                account_id: UsageHistory(
                    account_id=account_id,
                    used_percent=100,
                    reset_at=reset_at - 18_000,
                    window="primary",
                    window_minutes=300,
                    recorded_at=now - timedelta(minutes=1),
                )
            },
            before_secondary={},
            after_primary={account_id: after},
            after_secondary={},
            usage_limit_secondary={},
            usage_limit_monthly={},
        )

    async with SessionLocal() as session:
        saved = await session.get(Account, account_id)
        attempt = await session.scalar(select(AccountLimitWarmup).where(AccountLimitWarmup.account_id == account_id))
        assert attempt is not None and attempt.status == "succeeded"
        assert saved is not None and saved.usage_limit_percent == 30


async def _seed_planner(*accounts: Account, max_warmups_per_day: int = 1) -> None:
    async with SessionLocal() as session:
        for account in accounts:
            session.add(account)
        await QuotaPlannerRepository(session).upsert_settings(
            PlannerSettings(
                mode="auto",
                allow_synthetic_traffic=True,
                dry_run=False,
                max_warmups_per_day=max_warmups_per_day,
                max_warmup_credits_per_day=1.0,
                warmup_model_preference="gpt-5.4-mini",
            )
        )


@pytest.mark.asyncio
async def test_concurrent_warm_now_sends_at_most_one_probe_within_count_budget(monkeypatch, db_setup):
    """Two replicas run warm-now with one warmup left in the daily budget.

    Before this change both replicas' gates read the executed-only count (0),
    both unguarded planned->executing transitions succeeded, and both probes
    were sent, double-spending the budget.
    """
    del db_setup
    await _seed_planner(_account("acc-claim-a"), _account("acc-claim-b"), max_warmups_per_day=1)

    probes: list[str] = []

    async def fake_send(self, *, account, model, request_id, route_trace=None):
        del self, model, request_id
        probes.append(account.id)
        return WarmupUsage(input_tokens=3, output_tokens=1, cached_input_tokens=0, reasoning_tokens=None)

    async def noop_record_effect(self, account, model, *, source, confidence):
        del self, account, model, source, confidence

    monkeypatch.setattr(QuotaWarmupService, "_send_warmup_probe", fake_send)
    monkeypatch.setattr(QuotaWarmupService, "_record_warmup_effect", noop_record_effect)

    async def replica_warm_now(account_id: str):
        async with SessionLocal() as session:
            return await QuotaWarmupService(session).warm_now(
                account_id=account_id,
                model="gpt-5.4-mini",
                force_probe=True,
            )

    results = await asyncio.gather(replica_warm_now("acc-claim-a"), replica_warm_now("acc-claim-b"))

    assert len(probes) == 1
    statuses = sorted(result.status for result in results)
    assert statuses == ["executed", "skipped"]
    refused = next(result for result in results if result.status == "skipped")
    assert refused.reason == "daily_warmup_count_budget_exhausted"
    async with SessionLocal() as session:
        executed = await session.scalar(
            select(func.count(QuotaPlannerDecision.id)).where(QuotaPlannerDecision.status == "executed")
        )
        executing = await session.scalar(
            select(func.count(QuotaPlannerDecision.id)).where(QuotaPlannerDecision.status == "executing")
        )
    assert (executed, executing) == (1, 0)


@pytest.mark.asyncio
async def test_claim_counts_in_flight_executing_decisions(db_setup):
    """An in-flight executing probe reserves count budget at claim time.

    Before this change budget checks counted only ``status='executed'`` rows,
    so a probe that another replica had claimed but not yet finished was
    invisible and a second probe was admitted past the budget.
    """
    del db_setup
    await _seed_planner(_account("acc-inflight"), max_warmups_per_day=1)
    async with SessionLocal() as session:
        repo = QuotaPlannerRepository(session)
        await repo.log_decision(
            mode="auto",
            action="warmup",
            idempotency_key="inflight-executing",
            account_id="acc-inflight",
            status="executing",
        )
        planned = await repo.log_decision(
            mode="auto",
            action="warmup",
            idempotency_key="inflight-planned",
            account_id="acc-inflight",
            status="planned",
        )
        assert await repo.count_active_warmups_since(_midnight()) == 1
        assert await repo.count_executed_warmups_since(_midnight()) == 0

    async with SessionLocal() as replica_session:
        replica_repo = QuotaPlannerRepository(replica_session)
        claimed = await replica_repo.claim_warmup_decision(
            planned.id,
            since=_midnight(),
            max_warmups=1,
            max_credits=1.0,
        )

    assert claimed is None
    async with SessionLocal() as session:
        status = await session.scalar(select(QuotaPlannerDecision.status).where(QuotaPlannerDecision.id == planned.id))
    assert status == "planned"


@pytest.mark.asyncio
async def test_claim_counts_cross_midnight_claim_against_claim_day(db_setup):
    """A decision planned yesterday but claimed today consumes today's budget.

    ``QuotaPlannerScheduler.run_once`` persists future-scheduled decisions, so
    ``created_at`` can precede the daily boundary. Before this fix the
    executing-row budget guard filtered by ``created_at >= since``: a row
    claimed today from a yesterday-created decision escaped today's count and
    a second same-day claim was admitted past ``max_warmups_per_day=1``.
    """
    del db_setup
    await _seed_planner(_account("acc-cross-midnight"), max_warmups_per_day=1)
    midnight = _midnight()
    async with SessionLocal() as session:
        repo = QuotaPlannerRepository(session)
        planned_yesterday = await repo.log_decision(
            mode="auto",
            action="warmup",
            idempotency_key="cross-midnight-yesterday",
            account_id="acc-cross-midnight",
            scheduled_at=midnight + timedelta(minutes=5),
            status="planned",
        )
        planned_today = await repo.log_decision(
            mode="auto",
            action="warmup",
            idempotency_key="cross-midnight-today",
            account_id="acc-cross-midnight",
            status="planned",
        )
        await session.execute(
            update(QuotaPlannerDecision)
            .where(QuotaPlannerDecision.id == planned_yesterday.id)
            .values(created_at=midnight - timedelta(hours=1))
        )
        await session.commit()

    async with SessionLocal() as session:
        repo = QuotaPlannerRepository(session)
        claimed = await repo.claim_warmup_decision(
            planned_yesterday.id,
            since=midnight,
            max_warmups=1,
            max_credits=1.0,
        )
        assert claimed is not None
        assert claimed.status == "executing"
        assert claimed.executed_at is not None
        assert claimed.executed_at >= midnight
        assert await repo.count_active_warmups_since(midnight) == 1

    async with SessionLocal() as replica_session:
        replica_repo = QuotaPlannerRepository(replica_session)
        refused = await replica_repo.claim_warmup_decision(
            planned_today.id,
            since=midnight,
            max_warmups=1,
            max_credits=1.0,
        )

    assert refused is None
    async with SessionLocal() as session:
        status = await session.scalar(
            select(QuotaPlannerDecision.status).where(QuotaPlannerDecision.id == planned_today.id)
        )
    assert status == "planned"


@pytest.mark.asyncio
async def test_claim_refuses_spent_credit_budget_after_stale_gate_read(monkeypatch, db_setup):
    """The claim itself refuses a spent credit budget even if the gate passed.

    The gate is patched to always allow, simulating a replica whose budget
    pre-check read stale state. Before this change the planned->executing
    transition had no budget guard, so the probe was sent anyway.
    """
    del db_setup
    await _seed_planner(_account("acc-credits"), max_warmups_per_day=5)
    async with SessionLocal() as session:
        session.add(
            RequestLog(
                account_id="acc-credits",
                request_id="warmup-cost-today",
                model="gpt-5.4-mini",
                status="success",
                request_kind="warmup",
                requested_at=utcnow(),
                cost_usd=2.0,
            )
        )
        await session.commit()
        decision = await QuotaPlannerRepository(session).log_decision(
            mode="auto",
            action="warmup",
            idempotency_key="credit-budget-claim",
            account_id="acc-credits",
            status="planned",
        )

    async def gate_always_allows(self, *, settings, account, model, force_probe):
        del self, settings, account, model, force_probe
        return True, "ready"

    async def fail_send(self, *, account, model, request_id, route_trace=None):
        del self, account, model, request_id
        raise AssertionError("claim must refuse the spent credit budget before any probe is sent")

    monkeypatch.setattr(QuotaWarmupService, "_execution_gate", gate_always_allows)
    monkeypatch.setattr(QuotaWarmupService, "_send_warmup_probe", fail_send)

    async with SessionLocal() as session:
        result = await QuotaWarmupService(session).warm_now(
            account_id="acc-credits",
            model="gpt-5.4-mini",
            decision_id=decision.id,
        )

    assert result.status == "skipped"
    assert result.reason == "daily_warmup_credit_budget_exhausted"
    async with SessionLocal() as session:
        status = await session.scalar(select(QuotaPlannerDecision.status).where(QuotaPlannerDecision.id == decision.id))
    assert status == "skipped"


@pytest.mark.asyncio
async def test_warm_now_claim_ttl_covers_stream_budget(monkeypatch, db_setup):
    del db_setup
    await _seed_planner(_account("acc-long-ttl"), max_warmups_per_day=5)
    settings = get_settings()
    original_budget = settings.http_responses_stream_request_budget_seconds
    settings.http_responses_stream_request_budget_seconds = 1234.0
    decision_id: str | None = None

    async def fake_send(self, *, account, model, request_id, route_trace=None):
        del self, account, model, request_id
        assert decision_id is not None
        async with SessionLocal() as verification_session:
            claimed = await verification_session.get(QuotaPlannerDecision, decision_id)
            assert claimed is not None
            assert claimed.executed_at is not None
            assert claimed.lease_expires_at is not None
            ttl_seconds = (claimed.lease_expires_at - claimed.executed_at).total_seconds()
            assert ttl_seconds >= 1234.0
        return WarmupUsage(input_tokens=1, output_tokens=1, cached_input_tokens=0, reasoning_tokens=None)

    async def noop_record_effect(self, account, model, *, source, confidence):
        del self, account, model, source, confidence

    monkeypatch.setattr(QuotaWarmupService, "_send_warmup_probe", fake_send)
    monkeypatch.setattr(QuotaWarmupService, "_record_warmup_effect", noop_record_effect)

    try:
        async with SessionLocal() as session:
            repo = QuotaPlannerRepository(session)
            await repo.add_window_observation(
                account_id="acc-long-ttl",
                model="gpt-5.4-mini",
                source="warmup_probe",
                confidence="observed",
            )
            decision = await repo.log_decision(
                mode="auto",
                action="warmup",
                idempotency_key="long-ttl",
                account_id="acc-long-ttl",
                status="planned",
            )
            decision_id = decision.id
            result = await QuotaWarmupService(session).warm_now(
                account_id="acc-long-ttl",
                model="gpt-5.4-mini",
                force_probe=True,
                decision_id=decision.id,
            )
        assert result.status == "executed"
    finally:
        settings.http_responses_stream_request_budget_seconds = original_budget


@pytest.mark.asyncio
async def test_warm_now_claim_ttl_honours_dashboard_stream_budget_over_environment(monkeypatch, db_setup):
    """M1: a dashboard stream budget (3000 s) sets the claim lease, not the 7200 s environment value.

    ``warm_now`` resolves the effective budget from the dashboard snapshot the
    scheduler tick (or, here, the call itself) holds, so the operator's change
    applies to the next probe without a restart.
    """
    del db_setup
    await _seed_planner(_account("acc-dashboard-ttl"), max_warmups_per_day=5)
    assert get_settings().http_responses_stream_request_budget_seconds == 7200.0
    async with SessionLocal() as session:
        row = await SettingsRepository(session).get_or_create()
        row.http_responses_stream_request_budget_seconds = 3000.0
        await session.commit()
    await get_settings_cache().invalidate(propagate=False)
    decision_id: str | None = None

    async def fake_send(self, *, account, model, request_id, route_trace=None):
        del self, account, model, request_id
        assert decision_id is not None
        async with SessionLocal() as verification_session:
            claimed = await verification_session.get(QuotaPlannerDecision, decision_id)
            assert claimed is not None
            assert claimed.executed_at is not None
            assert claimed.lease_expires_at is not None
            ttl_seconds = (claimed.lease_expires_at - claimed.executed_at).total_seconds()
            # The dashboard value, not the 7200 s environment value and not the 300 s floor.
            assert 2999.0 <= ttl_seconds <= 3001.0
        # The probe itself runs under the same effective budget the lease floors
        # at, so a healthy probe provably outlives its claim.
        assert with_dashboard_overrides(get_settings()).http_responses_stream_request_budget_seconds == 3000.0
        return WarmupUsage(input_tokens=1, output_tokens=1, cached_input_tokens=0, reasoning_tokens=None)

    async def noop_record_effect(self, account, model, *, source, confidence):
        del self, account, model, source, confidence

    monkeypatch.setattr(QuotaWarmupService, "_send_warmup_probe", fake_send)
    monkeypatch.setattr(QuotaWarmupService, "_record_warmup_effect", noop_record_effect)

    try:
        async with SessionLocal() as session:
            repo = QuotaPlannerRepository(session)
            await repo.add_window_observation(
                account_id="acc-dashboard-ttl",
                model="gpt-5.4-mini",
                source="warmup_probe",
                confidence="observed",
            )
            decision = await repo.log_decision(
                mode="auto",
                action="warmup",
                idempotency_key="dashboard-ttl",
                account_id="acc-dashboard-ttl",
                status="planned",
            )
            decision_id = decision.id
            result = await QuotaWarmupService(session).warm_now(
                account_id="acc-dashboard-ttl",
                model="gpt-5.4-mini",
                force_probe=True,
                decision_id=decision.id,
            )
        assert result.status == "executed"
    finally:
        # The process-wide SettingsCache outlives the per-test database.
        async with SessionLocal() as session:
            row = await SettingsRepository(session).get_or_create()
            row.http_responses_stream_request_budget_seconds = None
            await session.commit()
        await get_settings_cache().invalidate(propagate=False)


@pytest.mark.asyncio
async def test_scheduler_reconciles_expired_warmup_claim_without_current_action(monkeypatch, db_setup):
    del db_setup
    await _seed_planner(_account("acc-expired-claim"), max_warmups_per_day=3)
    now = utcnow()

    async with SessionLocal() as session:
        repo = QuotaPlannerRepository(session)
        await repo.add_window_observation(
            account_id="acc-expired-claim",
            model="gpt-5.4-mini",
            source="warmup_probe",
            confidence="observed",
        )
        decision = await repo.log_decision(
            mode="auto",
            action="warmup",
            idempotency_key="expired-claim-sweep",
            account_id="acc-expired-claim",
            status="executing",
            executed_at=now - timedelta(hours=2),
            reason="warmup_executing",
        )
        decision.executed_at = now - timedelta(hours=2)
        decision.lease_expires_at = now - timedelta(hours=1)
        await session.commit()

    forecast = type("Forecast", (), {"peak_slot_start": None, "peak_demand_units": 0.0})()
    simulation = type("Simulation", (), {"loss": 0.0, "unmet_demand": 0.0})()
    calls: list[str] = []

    async def fake_send(self, *, account, model, request_id, route_trace=None):
        del self, model, request_id
        calls.append(account.id)
        return WarmupUsage(input_tokens=2, output_tokens=1, cached_input_tokens=0, reasoning_tokens=None)

    async def noop_record_effect(self, account, model, *, source, confidence):
        del self, account, model, source, confidence

    monkeypatch.setattr("app.modules.quota_planner.scheduler._build_states", lambda **kwargs: ([], {}))
    monkeypatch.setattr("app.modules.quota_planner.scheduler.build_demand_forecast", lambda **kwargs: forecast)
    monkeypatch.setattr("app.modules.quota_planner.scheduler.simulate_pool", lambda **kwargs: simulation)
    monkeypatch.setattr("app.modules.quota_planner.scheduler.plan_shadow_actions", lambda **kwargs: [])
    monkeypatch.setattr(QuotaWarmupService, "_send_warmup_probe", fake_send)
    monkeypatch.setattr(QuotaWarmupService, "_record_warmup_effect", noop_record_effect)

    await QuotaPlannerScheduler()._run_once_as_leader()

    assert calls == ["acc-expired-claim"]
    async with SessionLocal() as session:
        refreshed = await session.get(QuotaPlannerDecision, decision.id)
        assert refreshed is not None
        assert refreshed.status == "executed"
        assert refreshed.reason == "warmup_executed"


@pytest.mark.asyncio
async def test_scheduler_reconciles_existing_success_log_without_resending_probe(monkeypatch, db_setup):
    del db_setup
    await _seed_planner(_account("acc-replay-claim"), max_warmups_per_day=3)
    now = utcnow()

    async with SessionLocal() as session:
        repo = QuotaPlannerRepository(session)
        await repo.add_window_observation(
            account_id="acc-replay-claim",
            model="gpt-5.4-mini",
            source="warmup_probe",
            confidence="observed",
        )
        decision = await repo.log_decision(
            mode="auto",
            action="warmup",
            idempotency_key="expired-claim-replay",
            account_id="acc-replay-claim",
            status="executing",
            executed_at=now - timedelta(hours=2),
            reason="warmup_executing",
        )
        decision.executed_at = now - timedelta(hours=2)
        decision.lease_expires_at = now - timedelta(hours=1)
        await session.commit()
        await RequestLogsRepository(session).add_log(
            account_id="acc-replay-claim",
            request_id=_warmup_request_id(decision.id),
            model="gpt-5.4-mini",
            input_tokens=3,
            output_tokens=1,
            cached_input_tokens=0,
            latency_ms=10,
            status="success",
            error_code=None,
            request_kind="warmup",
            transport="quota_planner",
            requested_at=now - timedelta(minutes=30),
        )

    forecast = type("Forecast", (), {"peak_slot_start": None, "peak_demand_units": 0.0})()
    simulation = type("Simulation", (), {"loss": 0.0, "unmet_demand": 0.0})()

    async def fail_send(self, *, account, model, request_id, route_trace=None):
        del self, account, model, request_id
        raise AssertionError("reconciled warmup log should prevent a second probe")

    monkeypatch.setattr("app.modules.quota_planner.scheduler._build_states", lambda **kwargs: ([], {}))
    monkeypatch.setattr("app.modules.quota_planner.scheduler.build_demand_forecast", lambda **kwargs: forecast)
    monkeypatch.setattr("app.modules.quota_planner.scheduler.simulate_pool", lambda **kwargs: simulation)
    monkeypatch.setattr("app.modules.quota_planner.scheduler.plan_shadow_actions", lambda **kwargs: [])
    monkeypatch.setattr(QuotaWarmupService, "_send_warmup_probe", fail_send)

    await QuotaPlannerScheduler()._run_once_as_leader()

    async with SessionLocal() as session:
        refreshed = await session.get(QuotaPlannerDecision, decision.id)
        assert refreshed is not None
        assert refreshed.status == "executed"
        assert refreshed.reason == "warmup_executed"
        logs = await session.execute(select(RequestLog).where(RequestLog.request_id == _warmup_request_id(decision.id)))
        assert len(logs.scalars().all()) == 1


@pytest.mark.asyncio
async def test_scheduler_reconciles_success_log_shadowed_by_a_later_error_row(monkeypatch, db_setup):
    """A probe that succeeded upstream and then failed while recording its
    effect leaves a success row *and* a later error row under the same stable
    request id. Reconciliation must still see the success, or the expired
    claim is re-probed and the account is charged twice."""

    del db_setup
    await _seed_planner(_account("acc-shadowed-claim"), max_warmups_per_day=3)
    now = utcnow()

    async with SessionLocal() as session:
        repo = QuotaPlannerRepository(session)
        await repo.add_window_observation(
            account_id="acc-shadowed-claim",
            model="gpt-5.4-mini",
            source="warmup_probe",
            confidence="observed",
        )
        decision = await repo.log_decision(
            mode="auto",
            action="warmup",
            idempotency_key="expired-claim-shadowed",
            account_id="acc-shadowed-claim",
            status="executing",
            executed_at=now - timedelta(hours=2),
            reason="warmup_executing",
        )
        decision.executed_at = now - timedelta(hours=2)
        decision.lease_expires_at = now - timedelta(hours=1)
        await session.commit()
        logs_repo = RequestLogsRepository(session)
        await logs_repo.add_log(
            account_id="acc-shadowed-claim",
            request_id=_warmup_request_id(decision.id),
            model="gpt-5.4-mini",
            input_tokens=3,
            output_tokens=1,
            cached_input_tokens=0,
            latency_ms=10,
            status="success",
            error_code=None,
            request_kind="warmup",
            transport="quota_planner",
            requested_at=now - timedelta(minutes=30),
        )
        await logs_repo.add_log(
            account_id="acc-shadowed-claim",
            request_id=_warmup_request_id(decision.id),
            model="gpt-5.4-mini",
            input_tokens=0,
            output_tokens=0,
            latency_ms=11,
            status="error",
            error_code="warmup_failed",
            error_message="recording the warmup effect failed after the probe",
            request_kind="warmup",
            transport="quota_planner",
            requested_at=now - timedelta(minutes=29),
        )

    forecast = type("Forecast", (), {"peak_slot_start": None, "peak_demand_units": 0.0})()
    simulation = type("Simulation", (), {"loss": 0.0, "unmet_demand": 0.0})()

    async def fail_send(self, *, account, model, request_id, route_trace=None):
        del self, account, model, request_id
        raise AssertionError("a shadowed success log must still prevent a second probe")

    monkeypatch.setattr("app.modules.quota_planner.scheduler._build_states", lambda **kwargs: ([], {}))
    monkeypatch.setattr("app.modules.quota_planner.scheduler.build_demand_forecast", lambda **kwargs: forecast)
    monkeypatch.setattr("app.modules.quota_planner.scheduler.simulate_pool", lambda **kwargs: simulation)
    monkeypatch.setattr("app.modules.quota_planner.scheduler.plan_shadow_actions", lambda **kwargs: [])
    monkeypatch.setattr(QuotaWarmupService, "_send_warmup_probe", fail_send)

    await QuotaPlannerScheduler()._run_once_as_leader()

    async with SessionLocal() as session:
        refreshed = await session.get(QuotaPlannerDecision, decision.id)
        assert refreshed is not None
        assert refreshed.status == "executed"
        assert refreshed.reason == "warmup_executed"
        logs = await session.execute(select(RequestLog).where(RequestLog.request_id == _warmup_request_id(decision.id)))
        assert len(logs.scalars().all()) == 2


@pytest.mark.asyncio
async def test_concurrent_log_decision_converges_on_idempotency_key(monkeypatch, db_setup):
    """Two replicas logging one idempotency key converge on a single row.

    Before this change ``log_decision`` was SELECT-then-INSERT on the unique
    key: when both replicas passed the SELECT before either inserted, the
    second INSERT raised an unhandled IntegrityError that aborted its
    planning tick.
    """
    del db_setup
    _simulate_separate_processes(monkeypatch)

    async def replica_log():
        async with SessionLocal() as session:
            decision = await QuotaPlannerRepository(session).log_decision(
                mode="auto",
                action="warmup",
                idempotency_key="converging-key",
                status="planned",
                reason="tick",
            )
            return decision.id

    first_id, second_id = await asyncio.gather(replica_log(), replica_log())

    assert first_id == second_id
    async with SessionLocal() as session:
        row_count = await session.scalar(
            select(func.count(QuotaPlannerDecision.id)).where(QuotaPlannerDecision.idempotency_key == "converging-key")
        )
    assert row_count == 1


@pytest.mark.asyncio
async def test_limit_warmup_attempts_dedup_within_tolerance_across_processes(monkeypatch, db_setup):
    """Two processes recording near-duplicate reset candidates keep one attempt.

    Before this change the dedup was SELECT .. FOR UPDATE (a no-op on SQLite)
    plus a per-process lock: two processes sharing one SQLite file could both
    pass the tolerant existence check and insert two near-duplicate attempts
    whose ``reset_at`` drifted within the tolerance window, sending two real
    probes.
    """
    del db_setup
    _simulate_separate_processes(monkeypatch)
    async with SessionLocal() as session:
        session.add(_account("acc-limit-warm"))
        await session.commit()

    reset_at = int(utcnow().timestamp()) + 600

    async def replica_attempt(observed_reset_at: int):
        async with SessionLocal() as session:
            return await LimitWarmupRepository(session).try_create_attempt(
                account_id="acc-limit-warm",
                window="primary",
                reset_at=observed_reset_at,
                model="gpt-5.4-mini",
                attempted_at=utcnow(),
                reset_at_tolerance_seconds=60,
            )

    results = await asyncio.gather(replica_attempt(reset_at), replica_attempt(reset_at + 2))

    winners = [attempt for attempt in results if attempt is not None]
    assert len(winners) == 1
    assert winners[0].account_id == "acc-limit-warm"
    assert winners[0].status == "pending"
    async with SessionLocal() as session:
        row_count = await session.scalar(
            select(func.count(AccountLimitWarmup.id)).where(AccountLimitWarmup.account_id == "acc-limit-warm")
        )
    assert row_count == 1


@pytest.mark.asyncio
async def test_limit_warmup_attempt_outside_tolerance_still_inserts(db_setup):
    """The atomic guard only blocks near-duplicates inside the tolerance."""
    del db_setup
    async with SessionLocal() as session:
        session.add(_account("acc-limit-far"))
        await session.commit()

    reset_at = int(utcnow().timestamp()) + 600
    async with SessionLocal() as session:
        repo = LimitWarmupRepository(session)
        first = await repo.try_create_attempt(
            account_id="acc-limit-far",
            window="primary",
            reset_at=reset_at,
            model="gpt-5.4-mini",
            attempted_at=utcnow(),
            reset_at_tolerance_seconds=60,
        )
        duplicate = await repo.try_create_attempt(
            account_id="acc-limit-far",
            window="primary",
            reset_at=reset_at + 30,
            model="gpt-5.4-mini",
            attempted_at=utcnow(),
            reset_at_tolerance_seconds=60,
        )
        far = await repo.try_create_attempt(
            account_id="acc-limit-far",
            window="primary",
            reset_at=reset_at + 3600,
            model="gpt-5.4-mini",
            attempted_at=utcnow(),
            reset_at_tolerance_seconds=60,
        )

    assert first is not None
    assert duplicate is None
    assert far is not None
    assert far.id != first.id


@pytest.mark.asyncio
@pytest.mark.parametrize("old_window", ["monthly", "primary", "primary_idle", "secondary"])
@pytest.mark.parametrize("initial", [True, False])
async def test_postgres_warmup_claim_waits_for_older_replica(
    monkeypatch: pytest.MonkeyPatch, db_setup, old_window: str, initial: bool
) -> None:
    """A committed older-replica attempt must be visible to the new claim guard."""
    del db_setup
    async with SessionLocal() as session:
        if session.get_bind().dialect.name != "postgresql":
            pytest.skip("requires PostgreSQL advisory locks")
        session.add(_account("acc-rolling-warmup"))
        await session.commit()
    _simulate_separate_processes(monkeypatch)
    reset_at = 2_000_000_000

    async with SessionLocal() as older, SessionLocal() as newer, SessionLocal() as observer:
        # Model the released protocol, with an attempt not yet visible to others.
        await older.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"limit_warmup:acc-rolling-warmup:{old_window}"},
        )
        older.add(
            AccountLimitWarmup(
                account_id="acc-rolling-warmup",
                window=old_window,
                reset_at=reset_at,
                status="pending",
                model="gpt-5.4-mini",
                attempted_at=utcnow(),
            )
        )
        await older.flush()
        newer_pid = await newer.scalar(text("SELECT pg_backend_pid()"))
        claim = asyncio.create_task(
            LimitWarmupRepository(newer).try_create_attempt(
                account_id="acc-rolling-warmup",
                window="monthly" if initial else old_window,
                reset_at=reset_at + (3600 if initial else 2),
                model="gpt-5.4-mini",
                attempted_at=utcnow(),
                reset_at_tolerance_seconds=60,
                require_no_prior_attempt=initial,
            )
        )
        try:
            # Release the old transaction only once the claim blocks (fixed)
            # or finishes prematurely (the regression), not after a fixed delay.
            async with asyncio.timeout(10):
                while not claim.done():
                    blocked = await observer.scalar(
                        text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"),
                        {"pid": newer_pid},
                    )
                    if blocked:
                        break
                    await asyncio.sleep(0)
            await older.commit()
            assert await asyncio.wait_for(claim, timeout=10) is None
        finally:
            if not claim.done():
                claim.cancel()
            await asyncio.gather(claim, return_exceptions=True)

    async with SessionLocal() as session:
        count = await session.scalar(
            select(func.count(AccountLimitWarmup.id)).where(AccountLimitWarmup.account_id == "acc-rolling-warmup")
        )
    assert count == 1


@pytest.mark.asyncio
async def test_concurrent_initial_free_quota_claims_allow_one_sliding_deadline(
    monkeypatch: pytest.MonkeyPatch,
    db_setup,
) -> None:
    del db_setup
    _simulate_separate_processes(monkeypatch)
    async with SessionLocal() as session:
        account = _account("acc-initial-free-warmup")
        account.plan_type = "free"
        account.limit_warmup_enabled = True
        session.add(account)
        await session.commit()

    barrier = asyncio.Barrier(2)
    sends: list[str] = []
    refresh_started_at = utcnow()
    first_reset_at = int(refresh_started_at.timestamp()) + 43_200 * 60
    settings = DashboardSettings(
        id=1,
        limit_warmup_enabled=True,
        limit_warmup_windows="secondary",
        limit_warmup_model="gpt-5.1-codex-mini",
        limit_warmup_prompt="Say OK.",
        limit_warmup_cooldown_seconds=3600,
        limit_warmup_exhausted_threshold_percent=99.0,
        limit_warmup_idle_threshold_percent=1.0,
        limit_warmup_min_available_percent=100.0,
        limit_warmup_staggered_idle_enabled=False,
    )

    class BarrierWarmupRepository(LimitWarmupRepository):
        async def latest_by_account(self, account_ids: list[str]) -> dict[str, AccountLimitWarmup]:
            attempts = await super().latest_by_account(account_ids)
            await self._session.rollback()
            await barrier.wait()
            return attempts

    class FailingSender:
        async def send(self, account: Account, *, model: str, prompt: str):
            del model, prompt
            sends.append(account.id)
            raise RuntimeError("stop after claim")

    class UnusedRequestLogsRepository:
        async def add_log(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("failed sends must not be logged")

    async def replica(observed_reset_at: int) -> None:
        candidate = _account("acc-initial-free-warmup")
        candidate.plan_type = "free"
        candidate.limit_warmup_enabled = True
        monthly = UsageHistory(
            account_id=candidate.id,
            used_percent=0.0,
            reset_at=observed_reset_at,
            window="monthly",
            window_minutes=43_200,
            recorded_at=refresh_started_at,
        )
        async with SessionLocal() as session:
            service = LimitWarmupService(
                BarrierWarmupRepository(session),
                UnusedRequestLogsRepository(),
                sender=FailingSender(),
            )
            await service.run_after_usage_refresh(
                accounts=[candidate],
                settings=settings,
                before_primary={},
                before_secondary={},
                after_primary={},
                after_secondary={candidate.id: monthly},
                previous_plan_types={candidate.id: "free"},
                refresh_started_at=refresh_started_at,
                usage_limit_secondary={},
                usage_limit_monthly={},
            )

    await asyncio.gather(replica(first_reset_at), replica(first_reset_at + 60))

    assert sends == ["acc-initial-free-warmup"]
    async with SessionLocal() as session:
        row_count = await session.scalar(
            select(func.count(AccountLimitWarmup.id)).where(AccountLimitWarmup.account_id == "acc-initial-free-warmup")
        )
    assert row_count == 1
