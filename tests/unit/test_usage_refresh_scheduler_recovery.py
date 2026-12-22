from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.core.resilience.toggles import resolve_resilience_toggles
from app.core.usage import refresh_scheduler as refresh_scheduler_module
from app.db.models import Account, AccountStatus, DashboardSettings, UsageHistory
from app.modules.proxy.load_balancer import effective_routing_tunables
from app.modules.usage.updater import AccountRefreshResult

pytestmark = pytest.mark.unit

_UNSET = object()


def _make_account(
    account_id: str,
    *,
    status: AccountStatus,
    plan_type: str = "plus",
    reset_at: int | None = None,
    blocked_at: int | None = None,
    deactivation_reason: str | None = None,
) -> Account:
    return Account(
        id=account_id,
        chatgpt_account_id=f"workspace-{account_id}",
        email=f"{account_id}@example.com",
        plan_type=plan_type,
        access_token_encrypted=b"access",
        refresh_token_encrypted=b"refresh",
        id_token_encrypted=b"id",
        last_refresh=datetime(2025, 1, 1),
        status=status,
        reset_at=reset_at,
        blocked_at=blocked_at,
        deactivation_reason=deactivation_reason,
    )


def _make_usage(
    account_id: str,
    *,
    window: str,
    used_percent: float,
    reset_at: int,
    recorded_at: datetime,
    window_minutes: int,
) -> UsageHistory:
    return UsageHistory(
        id=1,
        account_id=account_id,
        recorded_at=recorded_at,
        window=window,
        used_percent=used_percent,
        reset_at=reset_at,
        window_minutes=window_minutes,
    )


def _make_placeholder(account_id: str, *, window: str, recorded_at: datetime) -> UsageHistory:
    return UsageHistory(
        id=1,
        account_id=account_id,
        recorded_at=recorded_at,
        window=window,
        used_percent=0.0,
        reset_at=None,
        window_minutes=None,
    )


def _epoch_to_naive_utc(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, timezone.utc).replace(tzinfo=None)


def _reset_evidence(
    before: UsageHistory,
    after: UsageHistory,
    *,
    baseline: UsageHistory | None = None,
):
    return refresh_scheduler_module._ResetEvidence(
        baseline=baseline or before,
        before=before,
        after=after,
    )


def test_short_window_guard_preserves_unknown_alias_capacity() -> None:
    now = 1_700_000_000.0
    account = _make_account(
        "acc_go_short_window",
        status=AccountStatus.RATE_LIMITED,
        plan_type="go",
    )
    exhausted_primary = _make_usage(
        account.id,
        window="primary",
        used_percent=100.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=300,
    )

    assert refresh_scheduler_module._short_window_blocks_recovery(
        exhausted_primary,
        account=account,
        now=now,
    )


def test_historical_reset_recovery_scans_adjacent_sliding_samples() -> None:
    now = 1_700_000_000
    legacy_reset_at = now + 7 * 24 * 60 * 60
    transition_recorded_at = now - 120
    history = [
        _make_usage(
            "acc_free_history",
            window="monthly",
            used_percent=used_percent,
            reset_at=reset_at,
            recorded_at=_epoch_to_naive_utc(recorded_at),
            window_minutes=43_200,
        )
        for used_percent, reset_at, recorded_at in (
            (100.0, legacy_reset_at, now - 300),
            (100.0, legacy_reset_at + 60, now - 240),
            (100.0, legacy_reset_at + 120, now - 180),
            (0.0, transition_recorded_at + 43_200 * 60, transition_recorded_at),
            (0.0, now - 60 + 43_200 * 60, now - 60),
        )
    ]

    evidence = refresh_scheduler_module._latest_confirmed_reset_transition_after_baseline(
        history,
        expected_reset_at=legacy_reset_at,
        reset_at_tolerance_seconds=5,
    )

    assert evidence is not None
    assert evidence.baseline is history[0]
    assert (evidence.before, evidence.after) == (history[2], history[3])


def test_historical_reset_recovery_fails_closed_without_matching_baseline() -> None:
    now = 1_700_000_000
    history = [
        _make_usage(
            "acc_free_no_baseline",
            window="monthly",
            used_percent=100.0,
            reset_at=now + 60,
            recorded_at=_epoch_to_naive_utc(now - 60),
            window_minutes=43_200,
        ),
        _make_usage(
            "acc_free_no_baseline",
            window="monthly",
            used_percent=0.0,
            reset_at=now + 43_200 * 60,
            recorded_at=_epoch_to_naive_utc(now),
            window_minutes=43_200,
        ),
    ]

    evidence = refresh_scheduler_module._latest_confirmed_reset_transition_after_baseline(
        history,
        expected_reset_at=now + 7 * 24 * 60 * 60,
        reset_at_tolerance_seconds=5,
    )

    assert evidence is None


def test_historical_reset_recovery_never_skips_an_exhausted_successor() -> None:
    now = 1_700_000_000
    legacy_reset_at = now + 7 * 24 * 60 * 60
    next_reset_at = now + 30 * 24 * 60 * 60
    history = [
        _make_usage(
            "acc_free_exhausted_successor",
            window="monthly",
            used_percent=used_percent,
            reset_at=reset_at,
            recorded_at=_epoch_to_naive_utc(now + offset),
            window_minutes=43_200,
        )
        for offset, used_percent, reset_at in (
            (0, 100.0, legacy_reset_at),
            (60, 100.0, next_reset_at),
            (120, 0.0, next_reset_at),
        )
    ]

    evidence = refresh_scheduler_module._latest_confirmed_reset_transition_after_baseline(
        history,
        expected_reset_at=legacy_reset_at,
        reset_at_tolerance_seconds=5,
    )

    assert evidence is None


class StubAccountsRepository:
    def __init__(self, accounts: list[Account]) -> None:
        self._accounts = {account.id: account for account in accounts}
        self.status_updates: list[dict[str, Any]] = []

    async def update_status_if_current(
        self,
        account_id: str,
        status: AccountStatus,
        deactivation_reason: str | None = None,
        reset_at: int | None = None,
        blocked_at: int | None | object = _UNSET,
        *,
        expected_status: AccountStatus,
        expected_deactivation_reason: str | None = None,
        expected_reset_at: int | None = None,
        expected_blocked_at: int | None | object = _UNSET,
    ) -> bool:
        account = self._accounts.get(account_id)
        if account is None:
            return False
        if account.status != expected_status or account.deactivation_reason != expected_deactivation_reason:
            return False
        if account.reset_at != expected_reset_at:
            return False
        if expected_blocked_at is not _UNSET and account.blocked_at != expected_blocked_at:
            return False
        account.status = status
        account.deactivation_reason = deactivation_reason
        account.reset_at = reset_at
        if blocked_at is not _UNSET:
            account.blocked_at = cast("int | None", blocked_at)
        self.status_updates.append(
            {
                "account_id": account_id,
                "status": status,
                "deactivation_reason": deactivation_reason,
                "reset_at": reset_at,
                "blocked_at": blocked_at,
            }
        )
        return True


class StubUsageRepository:
    def __init__(
        self,
        *,
        primary: dict[str, UsageHistory] | None = None,
        secondary: dict[str, UsageHistory] | None = None,
        monthly: dict[str, UsageHistory] | None = None,
        history: dict[str, list[UsageHistory]] | None = None,
    ) -> None:
        self._primary = primary or {}
        self._secondary = secondary or {}
        self._monthly = monthly or {}
        self._history = history or {}
        self.queries: list[tuple[str | None, tuple[str, ...] | None]] = []

    async def latest_by_account(
        self,
        window: str | None = None,
        *,
        account_ids: Collection[str] | None = None,
    ) -> dict[str, UsageHistory]:
        normalized_account_ids = tuple(account_ids) if account_ids is not None else None
        self.queries.append((window, normalized_account_ids))
        if window == "secondary":
            rows = self._secondary
        elif window == "monthly":
            rows = self._monthly
        else:
            rows = self._primary
        if normalized_account_ids is None:
            return rows
        allowed = set(normalized_account_ids)
        return {account_id: entry for account_id, entry in rows.items() if account_id in allowed}

    async def history_since(self, account_id: str, window: str, since: datetime) -> list[UsageHistory]:
        return [
            entry
            for entry in self._history.get(account_id, [])
            if entry.window == window and entry.recorded_at >= since
        ]


class MutatingAccountsRepository(StubAccountsRepository):
    async def update_status_if_current(self, *args: Any, **kwargs: Any) -> bool:
        account = next(iter(self._accounts.values()))
        account.reset_at = 42
        return await super().update_status_if_current(*args, **kwargs)


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_scopes_latest_usage_to_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    selected = _make_account(
        "acc_selected",
        status=AccountStatus.RATE_LIMITED,
        reset_at=future_reset,
        blocked_at=int(now - 30),
    )
    unrelated = _make_account("acc_unrelated", status=AccountStatus.ACTIVE)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=10.0,
                reset_at=future_reset,
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=300,
            )
            for account in (selected, unrelated)
        }
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([selected, unrelated]),
        usage_repo=usage_repo,
        accounts=[selected, unrelated],
    )

    assert recovered == 0
    assert usage_repo.queries == [
        ("primary", (selected.id,)),
        ("secondary", (selected.id,)),
        ("monthly", (selected.id,)),
    ]


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_keeps_rate_limited_until_reset_elapses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    blocked_at = int(now - 130)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_rate_limited",
        status=AccountStatus.RATE_LIMITED,
        reset_at=future_reset,
        blocked_at=blocked_at,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=10.0,
                reset_at=future_reset,
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=300,
            )
        },
        secondary={
            account.id: _make_usage(
                account.id,
                window="secondary",
                used_percent=20.0,
                reset_at=int(now + 7200),
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=10080,
            )
        },
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 0
    assert account.status == AccountStatus.RATE_LIMITED
    assert account.reset_at == future_reset
    assert account.blocked_at == blocked_at
    assert accounts_repo.status_updates == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("monthly_age", "expected_recovered"), [(1, 0), (120, 1)])
async def test_paid_recovery_uses_observed_monthly_only_while_current(
    monkeypatch: pytest.MonkeyPatch, monthly_age: int, expected_recovered: int
) -> None:
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))
    account = _make_account(
        "acc_paid_monthly",
        status=AccountStatus.RATE_LIMITED,
        plan_type="team",
        reset_at=int(now - 120),
        blocked_at=int(now - 3600),
    )
    primary = _make_usage(
        account.id,
        window="primary",
        used_percent=5.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=300,
    )
    monthly = _make_usage(
        account.id,
        window="monthly",
        used_percent=100.0,
        reset_at=int(now + 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - monthly_age),
        window_minutes=43800,
    )
    accounts = StubAccountsRepository([account])
    usage = StubUsageRepository(primary={account.id: primary}, monthly={account.id: monthly})

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts,
        usage_repo=usage,
        accounts=[account],
    )

    assert recovered == expected_recovered
    assert account.status == (AccountStatus.ACTIVE if expected_recovered else AccountStatus.RATE_LIMITED)


@pytest.mark.asyncio
async def test_reconcile_recovers_free_after_confirmed_monthly_reset_before_legacy_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    blocked_at = int(now - 3600)
    legacy_reset_at = int(now + 7 * 24 * 3600)
    previous_monthly_reset = legacy_reset_at
    next_monthly_reset = int(now - 60 + 30 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_free_confirmed_reset",
        status=AccountStatus.RATE_LIMITED,
        plan_type="free",
        reset_at=legacy_reset_at,
        blocked_at=blocked_at,
    )
    before = _make_usage(
        account.id,
        window="monthly",
        used_percent=100.0,
        reset_at=previous_monthly_reset,
        recorded_at=_epoch_to_naive_utc(now - 120),
        window_minutes=43200,
    )
    after = _make_usage(
        account.id,
        window="monthly",
        used_percent=0.0,
        reset_at=next_monthly_reset,
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=43200,
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(
            primary={
                account.id: _make_usage(
                    account.id,
                    window="primary",
                    used_percent=100.0,
                    reset_at=legacy_reset_at,
                    recorded_at=_epoch_to_naive_utc(now - 1),
                    window_minutes=300,
                )
            },
            monthly={account.id: after},
        ),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 1
    assert (account.status, account.reset_at, account.blocked_at) == (AccountStatus.ACTIVE, None, None)


@pytest.mark.asyncio
async def test_confirmed_monthly_reset_recovery_loses_cas_to_newer_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    blocked_at = int(now - 3600)
    legacy_reset_at = int(now + 7 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_free_confirmed_reset_cas",
        status=AccountStatus.RATE_LIMITED,
        plan_type="free",
        reset_at=legacy_reset_at,
        blocked_at=blocked_at,
    )
    before = _make_usage(
        account.id,
        window="monthly",
        used_percent=100.0,
        reset_at=legacy_reset_at,
        recorded_at=_epoch_to_naive_utc(now - 120),
        window_minutes=43200,
    )
    after = _make_usage(
        account.id,
        window="monthly",
        used_percent=0.0,
        reset_at=int(now - 60 + 30 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=43200,
    )
    repo = MutatingAccountsRepository([account])

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=repo,
        usage_repo=StubUsageRepository(monthly={account.id: after}),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 0
    assert repo.status_updates == []
    assert account.status == AccountStatus.RATE_LIMITED
    assert account.reset_at == 42


@pytest.mark.asyncio
async def test_confirmed_monthly_reset_recovery_honors_post_429_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    blocked_at = int(now - 10)
    legacy_reset_at = int(now + 7 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_free_confirmed_reset_floor",
        status=AccountStatus.RATE_LIMITED,
        plan_type="free",
        reset_at=legacy_reset_at,
        blocked_at=blocked_at,
    )
    before = _make_usage(
        account.id,
        window="monthly",
        used_percent=100.0,
        reset_at=legacy_reset_at,
        recorded_at=_epoch_to_naive_utc(now - 9),
        window_minutes=43200,
    )
    after = _make_usage(
        account.id,
        window="monthly",
        used_percent=0.0,
        reset_at=int(now - 1 + 30 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 1),
        window_minutes=43200,
    )
    repo = StubAccountsRepository([account])

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=repo,
        usage_repo=StubUsageRepository(monthly={account.id: after}),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 0
    assert account.status == AccountStatus.RATE_LIMITED
    assert repo.status_updates == []


@pytest.mark.asyncio
async def test_reconcile_keeps_free_blocked_without_confirmed_monthly_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    blocked_at = int(now - 3600)
    legacy_reset_at = int(now + 7 * 24 * 3600)
    monthly_reset_at = legacy_reset_at
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_free_no_reset",
        status=AccountStatus.RATE_LIMITED,
        plan_type="free",
        reset_at=legacy_reset_at,
        blocked_at=blocked_at,
    )
    before = _make_usage(
        account.id,
        window="monthly",
        used_percent=0.0,
        reset_at=monthly_reset_at,
        recorded_at=_epoch_to_naive_utc(now - 120),
        window_minutes=43200,
    )
    after = _make_usage(
        account.id,
        window="monthly",
        used_percent=0.0,
        reset_at=monthly_reset_at + 60,
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=43200,
    )
    repo = StubAccountsRepository([account])

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=repo,
        usage_repo=StubUsageRepository(monthly={account.id: after}),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 0
    assert (account.status, account.reset_at, account.blocked_at) == (
        AccountStatus.RATE_LIMITED,
        legacy_reset_at,
        blocked_at,
    )
    assert repo.status_updates == []


@pytest.mark.asyncio
async def test_reconcile_keeps_free_blocked_when_current_monthly_quota_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    blocked_at = int(now - 3600)
    legacy_reset_at = int(now + 7 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_free_current_exhausted",
        status=AccountStatus.RATE_LIMITED,
        plan_type="free",
        reset_at=legacy_reset_at,
        blocked_at=blocked_at,
    )
    before = _make_usage(
        account.id,
        window="monthly",
        used_percent=100.0,
        reset_at=legacy_reset_at,
        recorded_at=_epoch_to_naive_utc(now - 120),
        window_minutes=43200,
    )
    reset_sample = _make_usage(
        account.id,
        window="monthly",
        used_percent=0.0,
        reset_at=int(now - 60 + 30 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=43200,
    )
    current = _make_usage(
        account.id,
        window="monthly",
        used_percent=100.0,
        reset_at=reset_sample.reset_at or 0,
        recorded_at=_epoch_to_naive_utc(now - 1),
        window_minutes=43200,
    )
    repo = StubAccountsRepository([account])

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=repo,
        usage_repo=StubUsageRepository(monthly={account.id: current}),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, reset_sample)},
    )

    assert recovered == 0
    assert account.status == AccountStatus.RATE_LIMITED
    assert repo.status_updates == []


@pytest.mark.asyncio
async def test_reconcile_keeps_free_blocked_when_matching_baseline_predates_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    blocked_at = int(now - 90)
    legacy_reset_at = int(now + 7 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_free_pre_block_baseline",
        status=AccountStatus.RATE_LIMITED,
        plan_type="free",
        reset_at=legacy_reset_at,
        blocked_at=blocked_at,
    )
    baseline = _make_usage(
        account.id,
        window="monthly",
        used_percent=100.0,
        reset_at=legacy_reset_at,
        recorded_at=_epoch_to_naive_utc(blocked_at - 1),
        window_minutes=43_200,
    )
    after = _make_usage(
        account.id,
        window="monthly",
        used_percent=0.0,
        reset_at=int(now - 60 + 43_200 * 60),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=43_200,
    )
    repo = StubAccountsRepository([account])

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=repo,
        usage_repo=StubUsageRepository(monthly={account.id: after}),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(baseline, after)},
    )

    assert recovered == 0
    assert (account.status, account.reset_at, account.blocked_at) == (
        AccountStatus.RATE_LIMITED,
        legacy_reset_at,
        blocked_at,
    )
    assert repo.status_updates == []


@pytest.mark.asyncio
async def test_reconcile_keeps_plus_blocked_when_its_short_window_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    blocked_at = int(now - 3600)
    legacy_reset_at = int(now + 7 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_plus_monthly_reset",
        status=AccountStatus.RATE_LIMITED,
        plan_type="plus",
        reset_at=legacy_reset_at,
        blocked_at=blocked_at,
    )
    before = _make_usage(
        account.id,
        window="monthly",
        used_percent=100.0,
        reset_at=legacy_reset_at,
        recorded_at=_epoch_to_naive_utc(now - 120),
        window_minutes=43200,
    )
    after = _make_usage(
        account.id,
        window="monthly",
        used_percent=0.0,
        reset_at=int(now - 60 + 30 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=43200,
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(
            primary={
                account.id: _make_usage(
                    account.id,
                    window="primary",
                    used_percent=100.0,
                    reset_at=legacy_reset_at,
                    recorded_at=_epoch_to_naive_utc(now - 1),
                    window_minutes=300,
                )
            },
            monthly={account.id: after},
        ),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 0
    assert (account.status, account.reset_at, account.blocked_at) == (
        AccountStatus.RATE_LIMITED,
        legacy_reset_at,
        blocked_at,
    )


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_restores_rate_limited_after_reset_elapses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    past_reset = int(now - 300)
    blocked_at = int(now - 7200)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_rate_limited_recovered",
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=blocked_at,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=10.0,
                reset_at=past_reset,
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=300,
            )
        }
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 1
    assert account.status == AccountStatus.ACTIVE
    assert account.reset_at is None
    assert account.blocked_at is None
    assert accounts_repo.status_updates == [
        {
            "account_id": account.id,
            "status": AccountStatus.ACTIVE,
            "deactivation_reason": None,
            "reset_at": None,
            "blocked_at": None,
        }
    ]


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_keeps_elapsed_reset_until_block_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    past_reset = int(now - 1)
    blocked_at = int(now - 10)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_rate_limited_floor",
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=blocked_at,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=10.0,
                reset_at=past_reset,
                recorded_at=_epoch_to_naive_utc(now - 5),
                window_minutes=300,
            )
        }
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 0
    assert account.status == AccountStatus.RATE_LIMITED
    assert account.reset_at == past_reset
    assert account.blocked_at == blocked_at
    assert accounts_repo.status_updates == []


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_keeps_legacy_rate_limited_when_primary_is_not_recent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_legacy_rate_limited_stale_usage",
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=None,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=10.0,
                reset_at=past_reset,
                recorded_at=_epoch_to_naive_utc(now - 1000),
                window_minutes=300,
            )
        }
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 0
    assert account.status == AccountStatus.RATE_LIMITED
    assert account.reset_at == past_reset
    assert account.blocked_at is None
    assert accounts_repo.status_updates == []


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_restores_legacy_rate_limited_from_recent_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_legacy_rate_limited_recent_usage",
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=None,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=10.0,
                reset_at=past_reset,
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=300,
            )
        }
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 1
    assert account.status == AccountStatus.ACTIVE
    assert account.reset_at is None
    assert account.blocked_at is None


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_clears_deactivation_reason_on_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    past_reset = int(now - 300)
    blocked_at = int(now - 7200)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_rate_limited_stale_reason",
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=blocked_at,
        deactivation_reason="stale reason",
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=10.0,
                reset_at=past_reset,
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=300,
            )
        }
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 1
    assert account.status == AccountStatus.ACTIVE
    assert account.deactivation_reason is None
    assert account.reset_at is None
    assert account.blocked_at is None


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_skips_concurrent_marker_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    past_reset = int(now - 300)
    blocked_at = int(now - 7200)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_rate_limited_concurrent_change",
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=blocked_at,
    )
    accounts_repo = MutatingAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=10.0,
                reset_at=past_reset,
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=300,
            )
        }
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 0
    assert accounts_repo.status_updates == []
    assert account.status == AccountStatus.RATE_LIMITED
    assert account.reset_at == 42


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_keeps_rate_limited_without_persisted_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    blocked_at = int(now - 7200)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_rate_limited_no_reset_recovered",
        status=AccountStatus.RATE_LIMITED,
        reset_at=None,
        blocked_at=blocked_at,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=10.0,
                reset_at=int(now + 300),
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=300,
            )
        }
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 0
    assert account.status == AccountStatus.RATE_LIMITED
    assert account.reset_at is None
    assert account.blocked_at == blocked_at
    assert accounts_repo.status_updates == []


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_restores_quota_exceeded_from_fresh_secondary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    blocked_at = int(now - 130)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_quota_exceeded",
        status=AccountStatus.QUOTA_EXCEEDED,
        reset_at=future_reset,
        blocked_at=blocked_at,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=5.0,
                reset_at=int(now + 300),
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=300,
            )
        },
        secondary={
            account.id: _make_usage(
                account.id,
                window="secondary",
                used_percent=10.0,
                reset_at=future_reset,
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=10080,
            )
        },
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 1
    assert account.status == AccountStatus.ACTIVE
    assert account.reset_at is None
    assert account.blocked_at is None


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_restores_quota_exceeded_from_fresh_monthly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    future_reset = int(now + 30 * 24 * 3600)
    blocked_at = int(now - 130)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_quota_exceeded_monthly",
        status=AccountStatus.QUOTA_EXCEEDED,
        plan_type="free",
        reset_at=future_reset,
        blocked_at=blocked_at,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=5.0,
                reset_at=int(now + 300),
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=300,
            )
        },
        monthly={
            account.id: _make_usage(
                account.id,
                window="monthly",
                used_percent=10.0,
                reset_at=future_reset,
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=43200,
            )
        },
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 1
    assert account.status == AccountStatus.ACTIVE
    assert account.reset_at is None
    assert account.blocked_at is None


@pytest.mark.asyncio
async def test_reconcile_keeps_elapsed_reset_when_secondary_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    blocked_at = int(now - 7200)
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_scheduler_exhausted_secondary",
        status=AccountStatus.RATE_LIMITED,
        plan_type="plus",
        reset_at=past_reset,
        blocked_at=blocked_at,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=10.0,
                reset_at=int(now + 3600),
                recorded_at=_epoch_to_naive_utc(now - 30),
                window_minutes=300,
            )
        },
        secondary={
            account.id: _make_usage(
                account.id,
                window="secondary",
                used_percent=100.0,
                reset_at=int(now + 5 * 24 * 3600),
                recorded_at=_epoch_to_naive_utc(now - 30),
                window_minutes=10080,
            )
        },
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 0
    assert account.status == AccountStatus.RATE_LIMITED
    assert account.reset_at == past_reset
    assert account.blocked_at == blocked_at


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_recovers_quota_exceeded_and_clears_advisory_primary_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    primary_reset = int(now + 300)
    secondary_reset = int(now + 7200)
    blocked_at = int(now - 7200)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_quota_exceeded_demoted",
        status=AccountStatus.QUOTA_EXCEEDED,
        reset_at=secondary_reset,
        blocked_at=blocked_at,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=100.0,
                reset_at=primary_reset,
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=300,
            )
        },
        secondary={
            account.id: _make_usage(
                account.id,
                window="secondary",
                used_percent=10.0,
                reset_at=secondary_reset,
                recorded_at=_epoch_to_naive_utc(now - 10),
                window_minutes=10080,
            )
        },
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 1
    assert account.status == AccountStatus.ACTIVE
    assert account.reset_at is None
    assert account.blocked_at is None
    assert len(accounts_repo.status_updates) == 1


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_ignores_active_accounts() -> None:
    account = _make_account("acc_active", status=AccountStatus.ACTIVE)
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository()

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 0
    assert accounts_repo.status_updates == []
    assert account.status == AccountStatus.ACTIVE


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_keeps_rate_limited_when_primary_is_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    blocked_at = int(now - 130)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_rate_limited_stale",
        status=AccountStatus.RATE_LIMITED,
        reset_at=future_reset,
        blocked_at=blocked_at,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=10.0,
                reset_at=future_reset,
                recorded_at=_epoch_to_naive_utc(blocked_at - 30),
                window_minutes=300,
            )
        }
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 0
    assert accounts_repo.status_updates == []
    assert account.status == AccountStatus.RATE_LIMITED


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_keeps_rate_limited_when_reset_elapsed_but_primary_predates_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    past_reset = int(now - 300)
    blocked_at = int(now - 7200)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_account(
        "acc_rate_limited_stale_pre_block",
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=blocked_at,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: _make_usage(
                account.id,
                window="primary",
                used_percent=10.0,
                reset_at=past_reset,
                recorded_at=_epoch_to_naive_utc(blocked_at - 30),
                window_minutes=300,
            )
        }
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
    )

    assert recovered == 0
    assert accounts_repo.status_updates == []
    assert account.status == AccountStatus.RATE_LIMITED
    assert account.reset_at == past_reset
    assert account.blocked_at == blocked_at


@pytest.mark.asyncio
async def test_refresh_once_closes_read_session_before_usage_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _make_account("acc_scheduler", status=AccountStatus.ACTIVE)
    session_closed = False
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()

    class _Leader:
        async def run_if_leader(self, fn: Callable[[], Awaitable[object]]) -> object:
            return await fn()

    class _UsageRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def latest_by_account(
            self,
            window: str | None = None,
            *,
            account_ids: Collection[str] | None = None,
        ) -> dict[str, UsageHistory]:
            assert account_ids == [account.id]
            return {}

    class _AccountsRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def list_accounts(self, *, refresh_existing: bool = False) -> list[Account]:
            return [account]

    class _Updater:
        async def refresh_accounts(
            self,
            accounts: list[Account],
            latest_usage: dict[str, UsageHistory],
        ) -> AccountRefreshResult:
            assert accounts == [account]
            assert latest_usage == {}
            assert session_closed is True
            fetch_started.set()
            await release_fetch.wait()
            return AccountRefreshResult(usage_written=False, fetch_succeeded=True)

    class _Session:
        def expunge_all(self) -> None:
            return None

    @asynccontextmanager
    async def _background_session():
        nonlocal session_closed
        session_closed = False
        try:
            yield _Session()
        finally:
            session_closed = True

    monkeypatch.setattr(refresh_scheduler_module, "_get_leader_election", lambda: _Leader())
    monkeypatch.setattr(refresh_scheduler_module, "get_background_session", _background_session)
    monkeypatch.setattr(refresh_scheduler_module, "UsageRepository", _UsageRepo)
    monkeypatch.setattr(refresh_scheduler_module, "AccountsRepository", _AccountsRepo)
    monkeypatch.setattr(refresh_scheduler_module, "build_background_usage_updater", lambda: _Updater())

    scheduler = refresh_scheduler_module.UsageRefreshScheduler(interval_seconds=60, enabled=True)
    refresh_task = asyncio.create_task(scheduler._refresh_once())
    await fetch_started.wait()

    assert session_closed is True
    release_fetch.set()
    assert await refresh_task == 60.0


@pytest.mark.asyncio
async def test_refresh_once_cancellation_closes_read_session(monkeypatch: pytest.MonkeyPatch) -> None:
    session_closed = asyncio.Event()
    listed_accounts = asyncio.Event()
    release_list_accounts = asyncio.Event()

    class _Leader:
        async def run_if_leader(self, fn: Callable[[], Awaitable[object]]) -> object:
            return await fn()

    class _UsageRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def latest_by_account(
            self,
            window: str | None = None,
            *,
            account_ids: Collection[str] | None = None,
        ) -> dict[str, UsageHistory]:
            return {}

    class _AccountsRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def list_accounts(self, *, refresh_existing: bool = False) -> list[Account]:
            listed_accounts.set()
            await release_list_accounts.wait()
            return []

    class _Session:
        def expunge_all(self) -> None:
            return None

    @asynccontextmanager
    async def _background_session():
        try:
            yield _Session()
        finally:
            session_closed.set()

    monkeypatch.setattr(refresh_scheduler_module, "_get_leader_election", lambda: _Leader())
    monkeypatch.setattr(refresh_scheduler_module, "get_background_session", _background_session)
    monkeypatch.setattr(refresh_scheduler_module, "UsageRepository", _UsageRepo)
    monkeypatch.setattr(refresh_scheduler_module, "AccountsRepository", _AccountsRepo)

    scheduler = refresh_scheduler_module.UsageRefreshScheduler(interval_seconds=60, enabled=True)
    task = asyncio.create_task(scheduler._refresh_once())
    await listed_accounts.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.wait_for(session_closed.wait(), timeout=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("warmup_enabled,stagger_enabled", [(False, False), (True, False), (True, True)])
async def test_refresh_slices_scope_queries_and_followups_to_selected_account(
    monkeypatch: pytest.MonkeyPatch,
    warmup_enabled: bool,
    stagger_enabled: bool,
) -> None:
    accounts = [
        _make_account("acc_a", status=AccountStatus.ACTIVE),
        _make_account("acc_b", status=AccountStatus.ACTIVE),
    ]
    usage = {
        (account.id, window): _make_usage(
            account.id,
            window=window,
            used_percent=10.0,
            reset_at=1_800_000_000,
            recorded_at=datetime(2026, 1, 1),
            window_minutes=300 if window == "primary" else 10_080,
        )
        for account in accounts
        for window in ("primary", "secondary")
    }
    open_sessions = 0
    query_scopes: list[tuple[str | None, tuple[str, ...]]] = []
    roster_reads: list[tuple[str, ...]] = []
    updater_calls: list[str] = []
    warmup_calls: list[dict[str, object]] = []
    invalidations = 0

    class _Leader:
        async def run_if_leader(self, fn: Callable[[], Awaitable[object]]) -> object:
            return await fn()

    class _UsageRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def latest_by_account(
            self,
            window: str | None = None,
            *,
            account_ids: Collection[str] | None = None,
        ) -> dict[str, UsageHistory]:
            assert account_ids is not None
            normalized_ids = tuple(account_ids)
            query_scopes.append((window, normalized_ids))
            return {
                account_id: usage[(account_id, window or "primary")]
                for account_id in normalized_ids
                if (account_id, window or "primary") in usage
            }

    class _AccountsRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def list_accounts(self, *, refresh_existing: bool = False) -> list[Account]:
            roster_reads.append(tuple(account.id for account in accounts))
            return accounts

        async def list_accounts_by_ids(
            self, account_ids: list[str], *, refresh_existing: bool = False
        ) -> list[Account]:
            assert refresh_existing
            roster_reads.append(tuple(account_ids))
            return [account for account in accounts if account.id in account_ids]

    class _SettingsRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def get_or_create(self) -> DashboardSettings:
            return DashboardSettings(
                limit_warmup_enabled=warmup_enabled, limit_warmup_staggered_idle_enabled=stagger_enabled
            )

    class _Updater:
        async def refresh_accounts(
            self,
            selected_accounts: list[Account],
            latest_usage: dict[str, UsageHistory],
        ) -> AccountRefreshResult:
            assert open_sessions == 0
            assert len(selected_accounts) == 1
            selected = selected_accounts[0]
            assert set(latest_usage) == {selected.id}
            updater_calls.append(selected.id)
            return AccountRefreshResult(usage_written=len(updater_calls) == 2, fetch_succeeded=True)

    class _WarmupService:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        async def run_after_usage_refresh(self, **kwargs: object) -> None:
            assert open_sessions == 0
            warmup_calls.append(kwargs)

    class _Session:
        def expunge_all(self) -> None:
            return None

    @asynccontextmanager
    async def _background_session():
        nonlocal open_sessions
        open_sessions += 1
        try:
            yield _Session()
        finally:
            open_sessions -= 1

    async def _invalidate() -> None:
        nonlocal invalidations
        invalidations += 1

    monkeypatch.setattr(refresh_scheduler_module, "_get_leader_election", lambda: _Leader())
    monkeypatch.setattr(refresh_scheduler_module, "get_background_session", _background_session)
    monkeypatch.setattr(refresh_scheduler_module, "UsageRepository", _UsageRepo)
    monkeypatch.setattr(refresh_scheduler_module, "AccountsRepository", _AccountsRepo)
    monkeypatch.setattr(refresh_scheduler_module, "SettingsRepository", _SettingsRepo)
    monkeypatch.setattr(refresh_scheduler_module, "build_background_usage_updater", lambda: _Updater())
    monkeypatch.setattr(refresh_scheduler_module, "LimitWarmupService", _WarmupService)
    monkeypatch.setattr(refresh_scheduler_module, "_invalidate_usage_refresh_caches", _invalidate)

    scheduler = refresh_scheduler_module.UsageRefreshScheduler(interval_seconds=60, enabled=True)

    assert await scheduler._refresh_once() == 30.0
    assert updater_calls == ["acc_a"]
    selected_a_queries = [("primary", ("acc_a",)), ("secondary", ("acc_a",)), ("monthly", ("acc_a",))]
    assert query_scopes == selected_a_queries * (2 if warmup_enabled else 1)
    assert roster_reads == ([("acc_a", "acc_b"), ("acc_a",)] if warmup_enabled else [("acc_a", "acc_b")])
    assert len(warmup_calls) == int(warmup_enabled)
    if warmup_enabled:
        assert warmup_calls[0]["stagger_accounts"] is None
    assert invalidations == 0

    assert await scheduler._refresh_once() == 30.0
    assert updater_calls == ["acc_a", "acc_b"]
    assert query_scopes[-6:] == [
        ("primary", ("acc_b",)),
        ("secondary", ("acc_b",)),
        ("monthly", ("acc_b",)),
        ("primary", ("acc_b",)),
        ("secondary", ("acc_b",)),
        ("monthly", ("acc_b",)),
    ]
    assert roster_reads[-2:] == [("acc_a", "acc_b"), ("acc_a", "acc_b") if stagger_enabled else ("acc_b",)]
    assert len(warmup_calls) == 1 + int(warmup_enabled)
    warmup_call = warmup_calls[-1]
    assert [account.id for account in cast("list[Account]", warmup_call["accounts"])] == ["acc_b"]
    assert warmup_call["stagger_accounts"] == (accounts if stagger_enabled else None)
    assert set(cast("dict[str, UsageHistory]", warmup_call["before_primary"])) == {"acc_b"}
    assert set(cast("dict[str, UsageHistory]", warmup_call["after_primary"])) == {"acc_b"}
    assert invalidations == 1
    assert open_sessions == 0


@pytest.mark.asyncio
async def test_reconcile_recoverable_account_statuses_builds_states_from_the_dashboard_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recovery state build resolves soft drain and the routing tunables from the cycle's dashboard row."""
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))
    candidate = _make_account(
        "acc_rate_limited",
        status=AccountStatus.RATE_LIMITED,
        reset_at=int(now + 3600),
        blocked_at=int(now - 30),
    )
    captured: list[dict[str, Any]] = []
    original_state_from_account = refresh_scheduler_module.background_recovery_state_from_account

    def recording_state_from_account(**kwargs: Any):
        captured.append(kwargs)
        return original_state_from_account(**kwargs)

    monkeypatch.setattr(
        refresh_scheduler_module, "background_recovery_state_from_account", recording_state_from_account
    )
    environment_soft_drain = resolve_resilience_toggles(None).soft_drain_enabled
    environment_penalty = effective_routing_tunables(None).inflight_penalty_pct
    dashboard_row = SimpleNamespace(
        soft_drain_enabled=not environment_soft_drain,
        proxy_account_inflight_penalty_pct=environment_penalty + 35.0,
    )

    async def reconcile(dashboard_settings: object | None) -> int:
        return await refresh_scheduler_module.reconcile_recoverable_account_statuses(
            accounts_repo=StubAccountsRepository([candidate]),
            usage_repo=StubUsageRepository(),
            accounts=[candidate],
            dashboard_settings=dashboard_settings,
        )

    assert await reconcile(dashboard_row) == 0
    assert captured[-1]["soft_drain_enabled"] is (not environment_soft_drain)
    assert captured[-1]["routing_tunables"].inflight_penalty_pct == environment_penalty + 35.0

    # Without a row (callers outside the refresh cycle) the environment layer still applies.
    assert await reconcile(None) == 0
    assert captured[-1]["soft_drain_enabled"] is environment_soft_drain
    assert captured[-1]["routing_tunables"].inflight_penalty_pct == environment_penalty


class StubHistoryUsageRepository(StubUsageRepository):
    """Stub that also serves per-window history for the anchored-evidence lookup."""

    def __init__(
        self,
        *,
        history: dict[str, list[UsageHistory]] | None = None,
        primary: dict[str, UsageHistory] | None = None,
        secondary: dict[str, UsageHistory] | None = None,
        monthly: dict[str, UsageHistory] | None = None,
    ) -> None:
        super().__init__(primary=primary, secondary=secondary, monthly=monthly)
        self._history = history or {}
        self.history_windows: list[str] = []

    async def history_since(
        self,
        account_id: str,
        window: str,
        since: datetime,
    ) -> list[UsageHistory]:
        self.history_windows.append(window)
        return [
            entry
            for entry in self._history.get(window, [])
            if entry.account_id == account_id and entry.recorded_at >= since
        ]


def _weekly_block(
    account_id: str,
    *,
    now: float,
    weekly_reset_at: int,
) -> tuple[UsageHistory, UsageHistory]:
    """Build the production-shaped weekly transition: 100% -> 0% with a re-anchored window."""

    before = _make_usage(
        account_id,
        window="primary",
        used_percent=100.0,
        reset_at=weekly_reset_at,
        recorded_at=_epoch_to_naive_utc(now - 120),
        window_minutes=10_080,
    )
    after = _make_usage(
        account_id,
        window="primary",
        used_percent=0.0,
        reset_at=int(now - 60 + 10_080 * 60),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=10_080,
    )
    return before, after


@pytest.mark.asyncio
async def test_reconcile_recovers_paid_account_after_confirmed_weekly_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Upstream rolled the weekly window early; the stale deadline must not bench the account.

    Reproduces the production signature: a Pro account 429s on its exhausted 7d
    window, upstream re-anchors that window days before the persisted deadline,
    and usage history records the 100% -> 0% transition in the primary slot.
    """

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    weekly_reset_at = int(now + 3 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_pro_weekly_reset",
        status=AccountStatus.RATE_LIMITED,
        plan_type="pro",
        reset_at=weekly_reset_at,
        blocked_at=blocked_at,
    )
    before, after = _weekly_block(account.id, now=now, weekly_reset_at=weekly_reset_at)

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(primary={account.id: after}),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 1
    assert (account.status, account.reset_at, account.blocked_at) == (AccountStatus.ACTIVE, None, None)


@pytest.mark.asyncio
async def test_reconcile_ignores_reset_evidence_from_an_unanchored_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reset in a window the block did not come from must not release the account."""

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    weekly_reset_at = int(now + 3 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_pro_unanchored",
        status=AccountStatus.RATE_LIMITED,
        plan_type="pro",
        reset_at=weekly_reset_at,
        blocked_at=blocked_at,
    )
    # A monthly transition whose baseline deadline belongs to a different window
    # than the one that produced this block.
    before = _make_usage(
        account.id,
        window="monthly",
        used_percent=100.0,
        reset_at=weekly_reset_at + 9_999,
        recorded_at=_epoch_to_naive_utc(now - 120),
        window_minutes=43_200,
    )
    after = _make_usage(
        account.id,
        window="monthly",
        used_percent=0.0,
        reset_at=int(now - 60 + 43_200 * 60),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=43_200,
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(monthly={account.id: after}),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 0
    assert (account.status, account.reset_at, account.blocked_at) == (
        AccountStatus.RATE_LIMITED,
        weekly_reset_at,
        blocked_at,
    )


@pytest.mark.asyncio
async def test_resolve_reset_evidence_anchors_a_paid_block_to_its_primary_window() -> None:
    """The anchored lookup searches every quota slot, not just the monthly one.

    Every slot is searched rather than stopping at the first hit, because a
    second matching slot would make the anchor ambiguous.
    """

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    weekly_reset_at = int(now + 3 * 24 * 3600)
    account = _make_account(
        "acc_pro_history",
        status=AccountStatus.RATE_LIMITED,
        plan_type="pro",
        reset_at=weekly_reset_at,
        blocked_at=blocked_at,
    )
    before, after = _weekly_block(account.id, now=now, weekly_reset_at=weekly_reset_at)
    usage_repo = StubHistoryUsageRepository(history={"primary": [before, after]})

    evidence = await refresh_scheduler_module._resolve_reset_evidence(
        accounts=[account],
        usage_repo=cast(Any, usage_repo),
        before_monthly={},
        after_monthly={},
    )

    assert usage_repo.history_windows == ["primary", "secondary", "monthly"]
    assert account.id not in evidence.warmup
    resolved = evidence.recovery[account.id]
    assert resolved.window == "primary"
    assert (resolved.baseline.reset_at, resolved.after.used_percent) == (weekly_reset_at, 0.0)


@pytest.mark.asyncio
async def test_reconcile_recovers_downgraded_free_despite_an_obsolete_paid_secondary_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An append-only paid `secondary` row must not veto Free monthly recovery.

    Usage history is append-only, so an account downgraded from a paid plan
    keeps its last paid 7d sample as the newest row in that slot indefinitely.
    Only the short window can withhold recovery, so a leftover long-window
    sample from a previous plan is never read as current quota state.
    """

    now = 1_700_000_000.0
    blocked_at = int(now - 3600)
    monthly_reset_at = int(now + 7 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_downgraded_free",
        status=AccountStatus.RATE_LIMITED,
        plan_type="free",
        reset_at=monthly_reset_at,
        blocked_at=blocked_at,
    )
    before = _make_usage(
        account.id,
        window="monthly",
        used_percent=100.0,
        reset_at=monthly_reset_at,
        recorded_at=_epoch_to_naive_utc(now - 120),
        window_minutes=43_200,
    )
    after = _make_usage(
        account.id,
        window="monthly",
        used_percent=0.0,
        reset_at=int(now - 60 + 43_200 * 60),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=43_200,
    )
    # Left over from the paid era: exhausted, unelapsed, and never refreshed
    # again because upstream now reports a monthly-only payload.
    obsolete_paid_secondary = _make_usage(
        account.id,
        window="secondary",
        used_percent=100.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 30 * 24 * 3600),
        window_minutes=10_080,
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(
            primary={account.id: _make_placeholder(account.id, window="primary", recorded_at=after.recorded_at)},
            monthly={account.id: after},
            secondary={account.id: obsolete_paid_secondary},
        ),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 1
    assert (account.status, account.reset_at, account.blocked_at) == (AccountStatus.ACTIVE, None, None)


@pytest.mark.asyncio
async def test_reconcile_recovers_free_weekly_shape_despite_a_stale_monthly_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Free account whose live quota is not in the monthly slot still recovers.

    A leftover monthly sample from an earlier quota shape is a long-window row,
    so it can never withhold an anchored recovery in the slot that actually
    carries this account's quota.
    """

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    weekly_reset_at = int(now + 3 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_free_weekly_shape",
        status=AccountStatus.RATE_LIMITED,
        plan_type="free",
        reset_at=weekly_reset_at,
        blocked_at=blocked_at,
    )
    before, after = _weekly_block(account.id, now=now, weekly_reset_at=weekly_reset_at)
    stale_monthly = _make_usage(
        account.id,
        window="monthly",
        used_percent=100.0,
        reset_at=int(now + 10 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 20 * 24 * 3600),
        window_minutes=43_200,
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(
            primary={account.id: after},
            monthly={account.id: stale_monthly},
        ),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 1
    assert (account.status, account.reset_at, account.blocked_at) == (AccountStatus.ACTIVE, None, None)


def _long_window_block(
    account_id: str,
    *,
    now: float,
    long_reset_at: int,
) -> tuple[UsageHistory, UsageHistory]:
    """A confirmed reset in the long (secondary) window."""

    before = _make_usage(
        account_id,
        window="secondary",
        used_percent=100.0,
        reset_at=long_reset_at,
        recorded_at=_epoch_to_naive_utc(now - 120),
        window_minutes=10_080,
    )
    after = _make_usage(
        account_id,
        window="secondary",
        used_percent=0.0,
        reset_at=int(now - 60 + 10_080 * 60),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=10_080,
    )
    return before, after


@pytest.mark.asyncio
async def test_reconcile_keeps_account_blocked_when_its_short_window_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long-window reset must not release an account whose 5h window is spent.

    This is the risk the exception was originally scoped away from by
    restricting it to Free accounts. Anchoring keeps an unrelated window's reset
    from matching this block; this keeps the account's own exhausted short
    window from being ignored.
    """

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    long_reset_at = int(now + 3 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_plus_short_window_spent",
        status=AccountStatus.RATE_LIMITED,
        plan_type="plus",
        reset_at=long_reset_at,
        blocked_at=blocked_at,
    )
    before, after = _long_window_block(account.id, now=now, long_reset_at=long_reset_at)
    exhausted_short_window = _make_usage(
        account.id,
        window="primary",
        used_percent=100.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=300,
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(
            primary={account.id: exhausted_short_window},
            secondary={account.id: after},
        ),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 0
    assert (account.status, account.reset_at, account.blocked_at) == (
        AccountStatus.RATE_LIMITED,
        long_reset_at,
        blocked_at,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("short_window_measured", [False, True])
async def test_reconcile_requires_a_real_short_window_sample_after_long_window_reset(
    monkeypatch: pytest.MonkeyPatch,
    short_window_measured: bool,
) -> None:
    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    long_reset_at = int(now + 3 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_plus_short_window_unknown",
        status=AccountStatus.RATE_LIMITED,
        plan_type="plus",
        reset_at=long_reset_at,
        blocked_at=blocked_at,
    )
    before, after = _long_window_block(account.id, now=now, long_reset_at=long_reset_at)
    observed_at = _epoch_to_naive_utc(now - 60)
    primary = (
        _make_usage(
            account.id,
            window="primary",
            used_percent=0.0,
            reset_at=int(now + 300 * 60),
            recorded_at=observed_at,
            window_minutes=300,
        )
        if short_window_measured
        else _make_placeholder(account.id, window="primary", recorded_at=observed_at)
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(primary={account.id: primary}, secondary={account.id: after}),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == int(short_window_measured)
    assert account.status is (AccountStatus.ACTIVE if short_window_measured else AccountStatus.RATE_LIMITED)


@pytest.mark.asyncio
async def test_reconcile_does_not_recover_from_a_superseded_long_window_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    long_reset_at = int(now + 3 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_plus_long_window_unknown",
        status=AccountStatus.RATE_LIMITED,
        plan_type="plus",
        reset_at=long_reset_at,
        blocked_at=blocked_at,
    )
    before, after = _long_window_block(account.id, now=now, long_reset_at=long_reset_at)
    latest_placeholder = _make_placeholder(account.id, window="secondary", recorded_at=_epoch_to_naive_utc(now - 30))
    primary = _make_usage(
        account.id,
        window="primary",
        used_percent=0.0,
        reset_at=int(now + 300 * 60),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=300,
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(primary={account.id: primary}, secondary={account.id: latest_placeholder}),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 0
    assert (account.status, account.reset_at) == (AccountStatus.RATE_LIMITED, long_reset_at)


@pytest.mark.asyncio
async def test_reconcile_keeps_unknown_plan_blocked_when_its_short_window_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unknown plan capacity is not evidence that the short window does not exist.

    `coerce_account_plan_type` preserves an unrecognized stored plan and
    `capacity_for_plan` then returns `None` for every slot. Reading that as "no
    such window" would clear the cooldown despite a reported exhausted 5h window.
    """

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    long_reset_at = int(now + 3 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_unknown_plan_short_window",
        status=AccountStatus.RATE_LIMITED,
        plan_type="some-new-plan",
        reset_at=long_reset_at,
        blocked_at=blocked_at,
    )
    before, after = _long_window_block(account.id, now=now, long_reset_at=long_reset_at)
    exhausted_short_window = _make_usage(
        account.id,
        window="primary",
        used_percent=100.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=300,
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(
            primary={account.id: exhausted_short_window},
            secondary={account.id: after},
        ),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 0
    assert (account.status, account.reset_at, account.blocked_at) == (
        AccountStatus.RATE_LIMITED,
        long_reset_at,
        blocked_at,
    )


@pytest.mark.asyncio
async def test_reconcile_recovers_when_the_exhausted_short_window_has_elapsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A short-window row stuck at 100% past its own reset is stale, not a live block."""

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    long_reset_at = int(now + 3 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_plus_elapsed_short_window",
        status=AccountStatus.RATE_LIMITED,
        plan_type="plus",
        reset_at=long_reset_at,
        blocked_at=blocked_at,
    )
    before, after = _long_window_block(account.id, now=now, long_reset_at=long_reset_at)
    elapsed_short_window = _make_usage(
        account.id,
        window="primary",
        used_percent=100.0,
        reset_at=int(now - 3600),
        recorded_at=_epoch_to_naive_utc(now - 90),
        window_minutes=300,
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(
            primary={account.id: elapsed_short_window},
            secondary={account.id: after},
        ),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 1
    assert (account.status, account.reset_at, account.blocked_at) == (AccountStatus.ACTIVE, None, None)


@pytest.mark.asyncio
async def test_reconcile_recovers_a_short_window_reset_while_the_long_window_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard is deliberately only the short window.

    Whether a long window at `100%` still permits traffic depends on credit-backed
    quota and weekly-shape normalization, which `apply_usage_quota` owns. Rather
    than duplicate that here, a long window is never a reason to withhold an
    anchored short-window recovery: if it truly is spent, upstream re-blocks the
    account with a fresh deadline instead of a stale one.
    """

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    weekly_reset_at = int(now + 3 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_pro_long_window_spent",
        status=AccountStatus.RATE_LIMITED,
        plan_type="pro",
        reset_at=weekly_reset_at,
        blocked_at=blocked_at,
    )
    before, after = _weekly_block(account.id, now=now, weekly_reset_at=weekly_reset_at)
    spent_long_window = _make_usage(
        account.id,
        window="secondary",
        used_percent=100.0,
        reset_at=int(now + 2 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=10_080,
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(
            primary={account.id: after},
            secondary={account.id: spent_long_window},
        ),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 1
    assert (account.status, account.reset_at, account.blocked_at) == (AccountStatus.ACTIVE, None, None)


@pytest.mark.asyncio
async def test_reconcile_recovers_when_the_primary_slot_carries_a_weekly_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A weekly row in the primary slot is a long window, not the short window.

    Upstream delivers a weekly quota through the primary slot for some accounts
    (`should_use_weekly_primary`). Reading that row as the 5h short window would
    let a spent weekly window withhold a long-window recovery, which is exactly
    the case this guard is scoped to stay out of.
    """

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    long_reset_at = int(now + 3 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_pro_weekly_primary_slot",
        status=AccountStatus.RATE_LIMITED,
        plan_type="pro",
        reset_at=long_reset_at,
        blocked_at=blocked_at,
    )
    before, after = _long_window_block(account.id, now=now, long_reset_at=long_reset_at)
    weekly_row_in_primary_slot = _make_usage(
        account.id,
        window="primary",
        used_percent=100.0,
        reset_at=int(now + 2 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=10_080,
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(
            primary={account.id: weekly_row_in_primary_slot},
            secondary={account.id: after},
        ),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 1
    assert (account.status, account.reset_at, account.blocked_at) == (AccountStatus.ACTIVE, None, None)


@pytest.mark.asyncio
async def test_resolve_reset_evidence_rejects_an_ambiguous_anchor() -> None:
    """Two slots matching the same deadline anchor nothing.

    The deadline match is what identifies which window the 429 came from. If two
    windows reset within the match tolerance of the persisted marker, picking
    either one guesses, and guessing "short window" skips the guard that keeps a
    spent short window from being released. Ambiguity means no exception.
    """

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    shared_reset_at = int(now + 3 * 24 * 3600)
    account = _make_account(
        "acc_ambiguous_anchor",
        status=AccountStatus.RATE_LIMITED,
        plan_type="pro",
        reset_at=shared_reset_at,
        blocked_at=blocked_at,
    )
    primary_before, primary_after = _weekly_block(account.id, now=now, weekly_reset_at=shared_reset_at)
    # The long window's deadline lands inside the five-second match tolerance.
    secondary_before, secondary_after = _long_window_block(account.id, now=now, long_reset_at=shared_reset_at + 2)
    usage_repo = StubHistoryUsageRepository(
        history={
            "primary": [primary_before, primary_after],
            "secondary": [secondary_before, secondary_after],
        }
    )

    evidence = await refresh_scheduler_module._resolve_reset_evidence(
        accounts=[account],
        usage_repo=cast(Any, usage_repo),
        before_monthly={},
        after_monthly={},
    )

    assert account.id not in evidence.recovery


@pytest.mark.asyncio
async def test_reconcile_keeps_account_blocked_for_an_unfamiliar_short_window_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only recognized long durations are excluded from the short-window guard.

    If upstream changes the short window's length, an unfamiliar duration must
    keep withholding recovery rather than silently disabling the guard.
    """

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    long_reset_at = int(now + 3 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)

    account = _make_account(
        "acc_plus_unfamiliar_short_window",
        status=AccountStatus.RATE_LIMITED,
        plan_type="plus",
        reset_at=long_reset_at,
        blocked_at=blocked_at,
    )
    before, after = _long_window_block(account.id, now=now, long_reset_at=long_reset_at)
    exhausted_60_minute_window = _make_usage(
        account.id,
        window="primary",
        used_percent=100.0,
        reset_at=int(now + 1800),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=60,
    )

    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=StubAccountsRepository([account]),
        usage_repo=StubUsageRepository(
            primary={account.id: exhausted_60_minute_window},
            secondary={account.id: after},
        ),
        accounts=[account],
        reset_evidence={account.id: _reset_evidence(before, after)},
    )

    assert recovered == 0
    assert (account.status, account.reset_at, account.blocked_at) == (
        AccountStatus.RATE_LIMITED,
        long_reset_at,
        blocked_at,
    )


@pytest.mark.asyncio
async def test_resolve_reset_evidence_rejects_an_anchor_shared_with_an_unreset_slot() -> None:
    """A matching baseline counts even when its own window never reset.

    Uniqueness has to be decided from the matching baselines, not from the
    transitions. If the second slot carries this deadline and is still
    exhausted, it is the likelier source of the 429, and treating the slot that
    did reset as the anchor would clear a block that window never lifted.
    """

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    shared_reset_at = int(now + 3 * 24 * 3600)
    account = _make_account(
        "acc_anchor_shared_with_unreset",
        status=AccountStatus.RATE_LIMITED,
        plan_type="pro",
        reset_at=shared_reset_at,
        blocked_at=blocked_at,
    )
    primary_before, primary_after = _weekly_block(account.id, now=now, weekly_reset_at=shared_reset_at)
    # Same deadline, still exhausted, never reset: no transition, but it does
    # carry the block's deadline.
    unreset_secondary = [
        _make_usage(
            account.id,
            window="secondary",
            used_percent=100.0,
            reset_at=shared_reset_at,
            recorded_at=_epoch_to_naive_utc(now - offset),
            window_minutes=10_080,
        )
        for offset in (180, 120, 60)
    ]
    usage_repo = StubHistoryUsageRepository(
        history={"primary": [primary_before, primary_after], "secondary": unreset_secondary}
    )

    evidence = await refresh_scheduler_module._resolve_reset_evidence(
        accounts=[account],
        usage_repo=cast(Any, usage_repo),
        before_monthly={},
        after_monthly={},
    )

    assert account.id not in evidence.recovery


@pytest.mark.asyncio
async def test_resolve_reset_evidence_keeps_warmup_evidence_out_of_recovery() -> None:
    """An in-cycle monthly pair feeds warm-up but can never override a cooldown.

    Warm-up evidence carries no proof about which window produced the block, so
    promoting it into the recovery map would let an unvalidated transition clear
    a persisted deadline.
    """

    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    unrelated_reset_at = int(now + 5 * 24 * 3600)
    account = _make_account(
        "acc_warmup_only_evidence",
        status=AccountStatus.RATE_LIMITED,
        plan_type="free",
        reset_at=unrelated_reset_at,
        blocked_at=blocked_at,
    )
    before = _make_usage(
        account.id,
        window="monthly",
        used_percent=100.0,
        # Deliberately not the account's persisted deadline.
        reset_at=unrelated_reset_at + 10_000,
        recorded_at=_epoch_to_naive_utc(now - 120),
        window_minutes=43_200,
    )
    after = _make_usage(
        account.id,
        window="monthly",
        used_percent=0.0,
        reset_at=int(now - 60 + 43_200 * 60),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=43_200,
    )
    usage_repo = StubHistoryUsageRepository()

    evidence = await refresh_scheduler_module._resolve_reset_evidence(
        accounts=[account],
        usage_repo=cast(Any, usage_repo),
        before_monthly={account.id: before},
        after_monthly={account.id: after},
    )

    assert account.id in evidence.warmup
    assert account.id not in evidence.recovery


@pytest.mark.asyncio
async def test_refresh_once_skips_followup_reads_when_warmup_disabled_and_no_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2: a freshness skip with warm-up disabled must not reopen session-2 reads."""
    account = _make_account("acc_fast_path", status=AccountStatus.ACTIVE)
    open_sessions = 0
    query_scopes: list[tuple[str | None, tuple[str, ...]]] = []
    warmup_calls: list[dict[str, object]] = []
    invalidations = 0

    class _Leader:
        async def run_if_leader(self, fn):
            return await fn()

    class _UsageRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def latest_by_account(
            self,
            window: str | None = None,
            *,
            account_ids: Collection[str] | None = None,
        ) -> dict[str, UsageHistory]:
            query_scopes.append((window, tuple(account_ids or ())))
            return {}

    class _AccountsRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def list_accounts(self, *, refresh_existing: bool = False) -> list[Account]:
            return [account]

    class _SettingsRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def get_or_create(self) -> DashboardSettings:
            return DashboardSettings(limit_warmup_enabled=False)

    class _Updater:
        async def refresh_accounts(
            self,
            selected_accounts: list[Account],
            latest_usage: dict[str, UsageHistory],
        ) -> AccountRefreshResult:
            assert len(selected_accounts) == 1
            return AccountRefreshResult(usage_written=False, fetch_succeeded=True)

    class _WarmupService:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        async def run_after_usage_refresh(self, **kwargs: object) -> None:
            warmup_calls.append(kwargs)

    class _Session:
        def expunge_all(self) -> None:
            return None

    @asynccontextmanager
    async def _background_session():
        nonlocal open_sessions
        open_sessions += 1
        try:
            yield _Session()
        finally:
            open_sessions -= 1

    async def _invalidate() -> None:
        nonlocal invalidations
        invalidations += 1

    monkeypatch.setattr(refresh_scheduler_module, "_get_leader_election", lambda: _Leader())
    monkeypatch.setattr(refresh_scheduler_module, "get_background_session", _background_session)
    monkeypatch.setattr(refresh_scheduler_module, "UsageRepository", _UsageRepo)
    monkeypatch.setattr(refresh_scheduler_module, "AccountsRepository", _AccountsRepo)
    monkeypatch.setattr(refresh_scheduler_module, "SettingsRepository", _SettingsRepo)
    monkeypatch.setattr(refresh_scheduler_module, "build_background_usage_updater", lambda: _Updater())
    monkeypatch.setattr(refresh_scheduler_module, "LimitWarmupService", _WarmupService)
    monkeypatch.setattr(refresh_scheduler_module, "_invalidate_usage_refresh_caches", _invalidate)

    scheduler = refresh_scheduler_module.UsageRefreshScheduler(interval_seconds=60, enabled=True)
    assert await scheduler._refresh_once() == 60.0
    assert query_scopes == [
        ("primary", ("acc_fast_path",)),
        ("secondary", ("acc_fast_path",)),
        ("monthly", ("acc_fast_path",)),
    ]
    assert warmup_calls == []
    assert invalidations == 1
    assert open_sessions == 0


@pytest.mark.asyncio
async def test_refresh_once_skips_reset_recovery_after_failed_fetch(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P1: a failed fetch must not create/consume a warm-up attempt from stale usage."""
    account = _make_account("acc_failed_fetch", status=AccountStatus.ACTIVE)
    open_sessions = 0
    recover_calls: list[dict[str, object]] = []
    warmup_calls: list[dict[str, object]] = []

    class _Leader:
        async def run_if_leader(self, fn):
            return await fn()

    class _UsageRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def latest_by_account(
            self,
            window: str | None = None,
            *,
            account_ids: Collection[str] | None = None,
        ) -> dict[str, UsageHistory]:
            return {}

    class _AccountsRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def list_accounts(self, *, refresh_existing: bool = False) -> list[Account]:
            return [account]

        async def list_accounts_by_ids(
            self,
            account_ids: Collection[str],
            *,
            refresh_existing: bool = False,
        ) -> list[Account]:
            del refresh_existing
            return [account] if account.id in set(account_ids) else []

    class _SettingsRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def get_or_create(self) -> DashboardSettings:
            return DashboardSettings(limit_warmup_enabled=True)

    class _Updater:
        async def refresh_accounts(
            self,
            selected_accounts: list[Account],
            latest_usage: dict[str, UsageHistory],
        ) -> AccountRefreshResult:
            assert len(selected_accounts) == 1
            return AccountRefreshResult(usage_written=False, fetch_succeeded=False)

    async def _fake_recover(**kwargs: object) -> dict[str, object]:
        recover_calls.append(kwargs)
        return {}

    class _WarmupService:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        async def run_after_usage_refresh(self, **kwargs: object) -> None:
            assert open_sessions == 0
            warmup_calls.append(kwargs)

    class _Session:
        def expunge_all(self) -> None:
            return None

    @asynccontextmanager
    async def _background_session():
        nonlocal open_sessions
        open_sessions += 1
        try:
            yield _Session()
        finally:
            open_sessions -= 1

    monkeypatch.setattr(refresh_scheduler_module, "_get_leader_election", lambda: _Leader())
    monkeypatch.setattr(refresh_scheduler_module, "get_background_session", _background_session)
    monkeypatch.setattr(refresh_scheduler_module, "UsageRepository", _UsageRepo)
    monkeypatch.setattr(refresh_scheduler_module, "AccountsRepository", _AccountsRepo)
    monkeypatch.setattr(refresh_scheduler_module, "SettingsRepository", _SettingsRepo)
    monkeypatch.setattr(refresh_scheduler_module, "build_background_usage_updater", lambda: _Updater())
    monkeypatch.setattr(refresh_scheduler_module, "recover_current_reset_evidence", _fake_recover)
    monkeypatch.setattr(refresh_scheduler_module, "LimitWarmupService", _WarmupService)

    scheduler = refresh_scheduler_module.UsageRefreshScheduler(interval_seconds=60, enabled=True)
    assert await scheduler._refresh_once() == 60.0
    assert "Usage refresh loop failed" not in caplog.text
    assert recover_calls == []
    assert warmup_calls == []
    assert open_sessions == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("baseline_fraction", [0.0, 0.000001, 0.266599, 0.999999])
@pytest.mark.parametrize("has_later_baseline", [False, True])
async def test_reset_evidence_ignores_same_second_baselines(
    monkeypatch: pytest.MonkeyPatch,
    baseline_fraction: float,
    has_later_baseline: bool,
) -> None:
    """Ambiguous block-second samples cannot shadow a later valid reset anchor."""
    now = 1_700_000_000.0
    blocked_at = int(now - 2 * 24 * 3600)
    weekly_reset_at = int(now + 3 * 24 * 3600)
    monkeypatch.setattr(refresh_scheduler_module.time, "time", lambda: now)
    account = _make_account(
        "acc_same_second_baseline",
        status=AccountStatus.RATE_LIMITED,
        plan_type="pro",
        reset_at=weekly_reset_at,
        blocked_at=blocked_at,
    )
    early = _make_usage(
        account.id,
        window="primary",
        used_percent=100.0,
        reset_at=weekly_reset_at,
        recorded_at=_epoch_to_naive_utc(blocked_at + baseline_fraction),
        window_minutes=10_080,
    )
    before, after = _weekly_block(account.id, now=now, weekly_reset_at=weekly_reset_at)
    history = [early, before, after] if has_later_baseline else [early, after]
    usage_repo = StubHistoryUsageRepository(
        history={"primary": history},
        primary={account.id: after},
    )
    accounts_repo = StubAccountsRepository([account])

    evidence = await refresh_scheduler_module._resolve_reset_evidence(
        accounts=[account],
        usage_repo=cast(Any, usage_repo),
        before_monthly={},
        after_monthly={},
    )
    if has_later_baseline:
        assert evidence.recovery[account.id].baseline is before
    else:
        assert account.id not in evidence.recovery
    recovered = await refresh_scheduler_module.reconcile_recoverable_account_statuses(
        accounts_repo=accounts_repo,
        usage_repo=usage_repo,
        accounts=[account],
        reset_evidence=evidence.recovery,
    )

    assert recovered == int(has_later_baseline)
    assert len(accounts_repo.status_updates) == int(has_later_baseline)
    expected = (
        (AccountStatus.ACTIVE, None, None)
        if has_later_baseline
        else (AccountStatus.RATE_LIMITED, weekly_reset_at, blocked_at)
    )
    assert (account.status, account.reset_at, account.blocked_at) == expected
