from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from app.core.auth.refresh import RefreshError
from app.core.balancer import (
    PERMANENT_FAILURE_CODES,
    account_status_for_permanent_failure,
    reauth_reason_blocks_routing,
)
from app.core.clients import usage as usage_client_module
from app.core.crypto import TokenEncryptor
from app.core.upstream_proxy import ResolvedProxyEndpoint, ResolvedUpstreamRoute
from app.core.usage import refresh_scheduler as refresh_scheduler_module
from app.core.usage.account_limits import AccountUsageLimitState
from app.core.usage.models import RateLimitPayload, UsagePayload, UsageWindow
from app.core.usage.refresh_scheduler import _select_long_window_entries
from app.core.utils.shared_future import _WAITERS_ATTR, wait_on_shared_future
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, UsageHistory
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.usage import updater as usage_updater_module
from app.modules.usage.additional_quota_keys import canonicalize_additional_quota_key
from app.modules.usage.mappers import evaluate_account_usage_limit
from app.modules.usage.repository import UsageWindowWrite
from app.modules.usage.updater import UsageUpdater

pytestmark = [pytest.mark.unit, pytest.mark.usage_refresh_request_path]


@pytest.fixture(autouse=True)
def _clear_refresh_cache():
    """Clear the module-level freshness cache between tests."""
    usage_updater_module._clear_usage_refresh_state()
    yield
    usage_updater_module._clear_usage_refresh_state()


@pytest.mark.asyncio
async def test_clear_usage_refresh_state_clears_singleflight_cache() -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def factory():
        started.set()
        await release.wait()
        return usage_updater_module.AccountRefreshResult(usage_written=False)

    first = asyncio.create_task(usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT.run("acc_singleflight_clear", factory))
    await started.wait()
    usage_updater_module._clear_usage_refresh_state()
    assert usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT._inflight == {}
    release.set()
    await first


@pytest.mark.asyncio
async def test_usage_refresh_singleflight_cancel_all_cancels_inflight_task() -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def factory():
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT.run("acc_cancel", factory))
    await started.wait()

    await usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT.cancel_all()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()
    assert usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT._inflight == {}


@pytest.mark.asyncio
async def test_usage_refresh_singleflight_concurrent_waiters_share_result() -> None:
    singleflight = usage_updater_module._UsageRefreshSingleflight()
    started = asyncio.Event()
    release = asyncio.Event()
    result = usage_updater_module.AccountRefreshResult(usage_written=True)
    factory_calls = 0

    async def factory() -> usage_updater_module.AccountRefreshResult:
        nonlocal factory_calls
        factory_calls += 1
        started.set()
        await release.wait()
        return result

    waiters = [asyncio.create_task(singleflight.run("acc_shared_result", factory)) for _ in range(50)]
    await asyncio.wait_for(started.wait(), timeout=1)
    release.set()

    results = await asyncio.gather(*waiters)

    assert factory_calls == 1
    assert all(item is result for item in results)


@pytest.mark.asyncio
async def test_usage_refresh_singleflight_waiter_cancellation_leaves_factory_running() -> None:
    singleflight = usage_updater_module._UsageRefreshSingleflight()
    started = asyncio.Event()
    release = asyncio.Event()
    factory_cancelled = asyncio.Event()
    result = usage_updater_module.AccountRefreshResult(usage_written=True)

    async def factory() -> usage_updater_module.AccountRefreshResult:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            factory_cancelled.set()
            raise
        return result

    waiters = [asyncio.create_task(singleflight.run("acc_cancel_waiters", factory)) for _ in range(20)]
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.sleep(0)
    inflight = singleflight._inflight["acc_cancel_waiters"]

    for waiter in waiters[:-1]:
        waiter.cancel()
    cancelled = await asyncio.gather(*waiters[:-1], return_exceptions=True)

    assert all(isinstance(item, asyncio.CancelledError) for item in cancelled)
    assert not inflight.done()
    assert not factory_cancelled.is_set()

    release.set()
    assert await waiters[-1] is result
    assert not factory_cancelled.is_set()


@pytest.mark.asyncio
async def test_usage_refresh_singleflight_cancelled_waiters_keep_callback_fanout_bounded() -> None:
    singleflight = usage_updater_module._UsageRefreshSingleflight()
    started = asyncio.Event()
    release = asyncio.Event()
    result = usage_updater_module.AccountRefreshResult(usage_written=False)

    async def factory() -> usage_updater_module.AccountRefreshResult:
        started.set()
        await release.wait()
        return result

    waiters = [asyncio.create_task(singleflight.run("acc_callback_fanout", factory)) for _ in range(100)]
    await asyncio.wait_for(started.wait(), timeout=1)
    inflight = singleflight._inflight["acc_callback_fanout"]
    for _ in range(10):
        if len(getattr(inflight, _WAITERS_ATTR, set())) == len(waiters):
            break
        await asyncio.sleep(0)

    callbacks = getattr(inflight, "_callbacks", None)
    assert callbacks is not None and len(callbacks) == 2, (
        "usage-refresh waiters must share one fan-out callback in addition to "
        f"singleflight cleanup; found {None if callbacks is None else len(callbacks)} callbacks"
    )
    assert len(getattr(inflight, _WAITERS_ATTR)) == len(waiters)

    for waiter in waiters:
        waiter.cancel()
    cancelled = await asyncio.gather(*waiters, return_exceptions=True)
    await asyncio.sleep(0)

    assert all(isinstance(item, asyncio.CancelledError) for item in cancelled)
    assert not inflight.done()
    callbacks = getattr(inflight, "_callbacks", None)
    assert callbacks is not None and len(callbacks) == 2
    assert getattr(inflight, _WAITERS_ATTR) == set()

    release.set()
    assert await inflight is result


@pytest.mark.asyncio
async def test_usage_refresh_singleflight_non_joiner_waits_then_starts_successor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    singleflight = usage_updater_module._UsageRefreshSingleflight()
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    successor_started = asyncio.Event()
    release_successor = asyncio.Event()
    first_result = usage_updater_module.AccountRefreshResult(usage_written=False)
    successor_result = usage_updater_module.AccountRefreshResult(usage_written=True)
    shared_waits: list[asyncio.Future[usage_updater_module.AccountRefreshResult]] = []

    async def recording_wait(
        shared: asyncio.Future[usage_updater_module.AccountRefreshResult],
        *,
        timeout: float | None = None,
    ) -> usage_updater_module.AccountRefreshResult:
        shared_waits.append(shared)
        return await wait_on_shared_future(shared, timeout=timeout)

    async def first_factory() -> usage_updater_module.AccountRefreshResult:
        first_started.set()
        await release_first.wait()
        return first_result

    async def successor_factory() -> usage_updater_module.AccountRefreshResult:
        successor_started.set()
        await release_successor.wait()
        return successor_result

    monkeypatch.setattr(usage_updater_module, "wait_on_shared_future", recording_wait)
    first_waiter = asyncio.create_task(singleflight.run("acc_non_joiner", first_factory))
    await asyncio.wait_for(first_started.wait(), timeout=1)
    first_task = singleflight._inflight["acc_non_joiner"]
    non_joiner = asyncio.create_task(
        singleflight.run("acc_non_joiner", successor_factory, join_existing=False),
    )
    await asyncio.sleep(0)

    assert not successor_started.is_set()
    assert shared_waits.count(first_task) == 2

    release_first.set()
    assert await first_waiter is first_result
    await asyncio.wait_for(successor_started.wait(), timeout=1)
    successor_task = singleflight._inflight["acc_non_joiner"]
    assert successor_task is not first_task

    release_successor.set()
    assert await non_joiner is successor_result
    assert successor_task in shared_waits


@pytest.mark.asyncio
async def test_refresh_accounts_owned_singleflight_session_outlives_caller_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _make_account("acc_owned_session", "workspace_owned")
    stored_account = _make_account("acc_owned_session", "workspace_owned")
    stored_account.status = AccountStatus.PAUSED
    refresh_started = asyncio.Event()
    allow_refresh_finish = asyncio.Event()
    non_owned_started = asyncio.Event()
    prefixed_non_owned_started = asyncio.Event()
    allow_non_owned_finish = asyncio.Event()
    inner_session_closed = asyncio.Event()
    session_was_open_during_refresh: list[bool] = []

    class OuterUsageRepository:
        async def latest_entry_for_account(self, account_id: str, *, window: str | None = None):
            return None

        async def add_entry(
            self,
            account_id: str,
            used_percent: float,
            input_tokens: int | None = None,
            output_tokens: int | None = None,
            recorded_at: datetime | None = None,
            window: str | None = None,
            reset_at: int | None = None,
            window_minutes: int | None = None,
            credits_has: bool | None = None,
            credits_unlimited: bool | None = None,
            credits_balance: float | None = None,
        ) -> UsageHistory | None:
            return None

        async def add_account_snapshot(
            self,
            account_id: str,
            windows: Collection[UsageWindowWrite],
            *,
            recorded_at: datetime | None = None,
        ) -> list[UsageHistory]:
            return []

    class InnerUsageRepository(OuterUsageRepository):
        pass

    class InnerAdditionalUsageRepository:
        pass

    @asynccontextmanager
    async def owned_session_scope():
        try:
            yield
        finally:
            inner_session_closed.set()

    class InnerAccountsRepository:
        async def get_by_id(self, account_id: str):
            async with owned_session_scope():
                return account if account_id == account.id else None

        async def get_by_id_fresh(self, account_id: str):
            return stored_account if account_id == account.id else None

    async def fake_refresh_account_if_stale(
        self,
        account_arg: Account,
        *,
        usage_account_id: str | None,
        interval_seconds: int,
    ) -> usage_updater_module.AccountRefreshResult:
        refresh_started.set()
        await allow_refresh_finish.wait()
        session_was_open_during_refresh.append(not inner_session_closed.is_set())
        return usage_updater_module.AccountRefreshResult(usage_written=True)

    monkeypatch.setattr(usage_updater_module, "BackgroundAccountsRepository", InnerAccountsRepository)
    monkeypatch.setattr(usage_updater_module, "BackgroundUsageRepository", InnerUsageRepository)
    monkeypatch.setattr(usage_updater_module, "BackgroundAdditionalUsageRepository", InnerAdditionalUsageRepository)
    monkeypatch.setattr(UsageUpdater, "_refresh_account_if_stale", fake_refresh_account_if_stale)
    monkeypatch.setattr(usage_updater_module, "USAGE_REFRESH_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(usage_updater_module, "_USAGE_REFRESH_AUTH_FAILURE_COOLDOWN_SECONDS", 0.0)

    def non_owned_refresh_factory(started: asyncio.Event):
        async def factory() -> usage_updater_module.AccountRefreshResult:
            started.set()
            await allow_non_owned_finish.wait()
            return usage_updater_module.AccountRefreshResult(usage_written=False)

        return factory

    non_owned_task = asyncio.create_task(
        usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT.run(account.id, non_owned_refresh_factory(non_owned_started))
    )
    prefixed_non_owned_task = asyncio.create_task(
        usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT.run(
            f"owned-session:{account.id}",
            non_owned_refresh_factory(prefixed_non_owned_started),
        )
    )
    await asyncio.wait_for(non_owned_started.wait(), timeout=1)
    await asyncio.wait_for(prefixed_non_owned_started.wait(), timeout=1)

    task = asyncio.create_task(
        UsageUpdater(OuterUsageRepository()).refresh_accounts(
            [account],
            {},
            own_singleflight_sessions=True,
            join_existing=True,
        )
    )
    await asyncio.wait_for(refresh_started.wait(), timeout=1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)

    assert inner_session_closed.is_set()
    allow_refresh_finish.set()
    await asyncio.sleep(0)
    assert session_was_open_during_refresh == [False]
    allow_non_owned_finish.set()
    await non_owned_task
    await prefixed_non_owned_task
    assert session_was_open_during_refresh == [False]


@pytest.mark.parametrize(
    ("join_existing", "expected_calls"),
    [(True, 1), (False, 2)],
)
@pytest.mark.asyncio
async def test_refresh_accounts_owned_session_join_policy(
    monkeypatch: pytest.MonkeyPatch,
    join_existing: bool,
    expected_calls: int,
) -> None:
    account = _make_account("acc_owned_join_policy", "workspace_owned_join_policy")
    stored_account = _make_account("acc_owned_join_policy", "workspace_owned_join_policy")
    stored_account.status = AccountStatus.PAUSED
    started = asyncio.Event()
    release = asyncio.Event()
    refresh_calls = 0

    class AccountsRepo:
        async def get_by_id(self, account_id: str):
            return account if account_id == account.id else None

        async def get_by_id_fresh(self, account_id: str):
            return stored_account if account_id == account.id else None

    async def fake_owned_refresh(
        self: UsageUpdater,
        account_id: str,
        *,
        interval_seconds: int,
    ) -> usage_updater_module.AccountRefreshResult:
        nonlocal refresh_calls
        assert self is not None
        assert account_id == account.id
        assert interval_seconds == 0
        refresh_calls += 1
        started.set()
        await release.wait()
        return usage_updater_module.AccountRefreshResult(usage_written=False)

    monkeypatch.setattr(usage_updater_module, "USAGE_REFRESH_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(usage_updater_module, "_USAGE_REFRESH_AUTH_FAILURE_COOLDOWN_SECONDS", 0.0)
    monkeypatch.setattr(UsageUpdater, "_refresh_account_if_stale_with_owned_session", fake_owned_refresh)

    updater = UsageUpdater(
        StubUsageRepository(),
        cast(usage_updater_module.AccountsRepositoryPort, AccountsRepo()),
    )
    first = asyncio.create_task(
        updater.refresh_accounts(
            [account],
            {},
            own_singleflight_sessions=True,
            join_existing=join_existing,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1)
    second = asyncio.create_task(
        updater.refresh_accounts(
            [account],
            {},
            own_singleflight_sessions=True,
            join_existing=join_existing,
        )
    )

    release.set()
    await asyncio.gather(first, second)

    assert refresh_calls == expected_calls
    if join_existing:
        assert account.status == AccountStatus.PAUSED


@pytest.mark.asyncio
async def test_owned_singleflight_reload_skips_account_that_became_ineligible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _make_account("acc_owned_session_paused", "workspace_owned_paused")
    account.status = AccountStatus.PAUSED
    refresh_called = False

    class OuterUsageRepository:
        async def latest_entry_for_account(self, account_id: str, *, window: str | None = None):
            return None

        async def add_entry(
            self,
            account_id: str,
            used_percent: float,
            input_tokens: int | None = None,
            output_tokens: int | None = None,
            recorded_at: datetime | None = None,
            window: str | None = None,
            reset_at: int | None = None,
            window_minutes: int | None = None,
            credits_has: bool | None = None,
            credits_unlimited: bool | None = None,
            credits_balance: float | None = None,
        ) -> UsageHistory | None:
            return None

        async def add_account_snapshot(
            self,
            account_id: str,
            windows: Collection[UsageWindowWrite],
            *,
            recorded_at: datetime | None = None,
        ) -> list[UsageHistory]:
            return []

    class InnerUsageRepository(OuterUsageRepository):
        pass

    class InnerAdditionalUsageRepository:
        pass

    class InnerAccountsRepository:
        async def get_by_id(self, account_id: str):
            return account if account_id == account.id else None

        async def get_by_id_fresh(self, account_id: str):
            return account if account_id == account.id else None

    async def fail_if_refreshed(
        self,
        account_arg: Account,
        *,
        usage_account_id: str | None,
        interval_seconds: int,
    ) -> usage_updater_module.AccountRefreshResult:
        nonlocal refresh_called
        refresh_called = True
        return usage_updater_module.AccountRefreshResult(usage_written=True)

    monkeypatch.setattr(usage_updater_module, "BackgroundAccountsRepository", InnerAccountsRepository)
    monkeypatch.setattr(usage_updater_module, "BackgroundUsageRepository", InnerUsageRepository)
    monkeypatch.setattr(usage_updater_module, "BackgroundAdditionalUsageRepository", InnerAdditionalUsageRepository)
    monkeypatch.setattr(UsageUpdater, "_refresh_account_if_stale", fail_if_refreshed)
    monkeypatch.setattr(usage_updater_module, "USAGE_REFRESH_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(usage_updater_module, "_USAGE_REFRESH_AUTH_FAILURE_COOLDOWN_SECONDS", 0.0)

    initial_snapshot = _make_account("acc_owned_session_paused", "workspace_owned_paused")

    refreshed = await UsageUpdater(OuterUsageRepository()).refresh_accounts(
        [initial_snapshot],
        {},
        own_singleflight_sessions=True,
    )

    assert refreshed.usage_written is False
    assert refreshed.fetch_succeeded is False  # ineligible account: no upstream fetch was attempted
    assert refresh_called is False


@pytest.mark.asyncio
async def test_usage_refresh_scheduler_stop_cancels_inflight_singleflight(monkeypatch: pytest.MonkeyPatch) -> None:
    scheduler = refresh_scheduler_module.UsageRefreshScheduler(interval_seconds=60, enabled=True)
    run_loop_task = asyncio.create_task(asyncio.sleep(3600))
    scheduler._task = run_loop_task
    cancel_all = asyncio.Event()

    async def _cancel_all() -> None:
        cancel_all.set()

    monkeypatch.setattr(
        refresh_scheduler_module.usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT,
        "cancel_all",
        _cancel_all,
    )

    await scheduler.stop()

    assert cancel_all.is_set()
    assert scheduler._task is None


@pytest.mark.asyncio
async def test_usage_refresh_scheduler_stop_cancels_inflight_singleflight_without_scheduler_task() -> None:
    scheduler = refresh_scheduler_module.UsageRefreshScheduler(interval_seconds=60, enabled=True)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def factory():
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT.run("acc_stop_no_task", factory))
    await started.wait()

    await scheduler.stop()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()
    assert usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT._inflight == {}


def test_usage_refresh_scheduler_orders_accounts_and_skips_unrefreshable_statuses() -> None:
    active_b = _make_account("acc_b", "workspace_b")
    paused = _make_account("acc_paused", "workspace_paused")
    paused.status = AccountStatus.PAUSED
    deactivated = _make_account("acc_deactivated", "workspace_deactivated")
    deactivated.status = AccountStatus.DEACTIVATED
    reauth_required = _make_account("acc_reauth", "workspace_reauth")
    reauth_required.status = AccountStatus.REAUTH_REQUIRED
    active_a = _make_account("acc_a", "workspace_a")

    ordered = refresh_scheduler_module._ordered_usage_refresh_accounts(
        [active_b, paused, deactivated, reauth_required, active_a]
    )

    assert [account.id for account in ordered] == ["acc_a", "acc_b"]


def test_usage_refresh_scheduler_splits_interval_across_accounts() -> None:
    assert refresh_scheduler_module._usage_refresh_slice_seconds(120, 4) == 30.0
    assert refresh_scheduler_module._usage_refresh_slice_seconds(120, 240) == 0.5
    assert refresh_scheduler_module._usage_refresh_slice_seconds(120, 0) == 120.0


def test_usage_refresh_scheduler_selects_monthly_long_window_for_free_accounts() -> None:
    free_account = _make_account("acc_free", "workspace_free")
    free_account.plan_type = "free"
    plus_account = _make_account("acc_plus", "workspace_plus")

    monthly = UsageHistory(
        account_id=free_account.id,
        used_percent=100,
        reset_at=2000,
        window="monthly",
        window_minutes=43_200,
        recorded_at=datetime.now(tz=timezone.utc),
    )
    free_secondary = UsageHistory(
        account_id=free_account.id,
        used_percent=25,
        reset_at=1500,
        window="secondary",
        window_minutes=10_080,
        recorded_at=datetime.now(tz=timezone.utc),
    )
    plus_secondary = UsageHistory(
        account_id=plus_account.id,
        used_percent=50,
        reset_at=1600,
        window="secondary",
        window_minutes=10_080,
        recorded_at=datetime.now(tz=timezone.utc),
    )

    selected = _select_long_window_entries(
        accounts=[free_account, plus_account],
        monthly_entries={free_account.id: monthly},
        secondary_entries={free_account.id: free_secondary, plus_account.id: plus_secondary},
    )

    assert selected.get(free_account.id) is monthly
    assert selected.get(plus_account.id) is plus_secondary


def test_usage_refresh_scheduler_rotates_one_account_per_slice() -> None:
    scheduler = refresh_scheduler_module.UsageRefreshScheduler(interval_seconds=120, enabled=True)
    accounts = [_make_account("acc_a", "workspace_a"), _make_account("acc_b", "workspace_b")]

    first, first_cycle_complete = scheduler._select_next_account(accounts)
    second, second_cycle_complete = scheduler._select_next_account(accounts)
    third, third_cycle_complete = scheduler._select_next_account(accounts)

    assert first is accounts[0]
    assert first_cycle_complete is False
    assert second is accounts[1]
    assert second_cycle_complete is True
    assert third is accounts[0]
    assert third_cycle_complete is False


@dataclass(frozen=True, slots=True)
class UsageEntry:
    account_id: str
    used_percent: float
    input_tokens: int | None
    output_tokens: int | None
    recorded_at: datetime | None
    window: str | None
    reset_at: int | None
    window_minutes: int | None
    credits_has: bool | None
    credits_unlimited: bool | None
    credits_balance: float | None


@dataclass(frozen=True, slots=True)
class UsageSnapshotCall:
    account_id: str
    windows: tuple[UsageWindowWrite, ...]
    recorded_at: datetime


class StubUsageRepository:
    def __init__(self, *, return_rows: bool = False) -> None:
        self.entries: list[UsageEntry] = []
        self.snapshot_calls: list[UsageSnapshotCall] = []
        self._return_rows = return_rows
        self._next_id = 1

    async def latest_entry_for_account(
        self,
        account_id: str,
        *,
        window: str | None = None,
    ) -> UsageHistory | None:
        for entry in reversed(self.entries):
            normalized_window = entry.window or "primary"
            expected_window = window or "primary"
            if entry.account_id == account_id and normalized_window == expected_window:
                return UsageHistory(
                    id=self._next_id,
                    account_id=entry.account_id,
                    used_percent=entry.used_percent,
                    input_tokens=entry.input_tokens,
                    output_tokens=entry.output_tokens,
                    # Production stores UTC-naive timestamps (``utcnow()``), and
                    # the freshness check subtracts this value from one. A
                    # tz-aware fallback here would raise TypeError as soon as a
                    # test writes a row and then refreshes the same account
                    # again, so keep the stub on the production contract.
                    recorded_at=entry.recorded_at or utcnow(),
                    window=entry.window,
                    reset_at=entry.reset_at,
                    window_minutes=entry.window_minutes,
                    credits_has=entry.credits_has,
                    credits_unlimited=entry.credits_unlimited,
                    credits_balance=entry.credits_balance,
                )
        return None

    async def add_entry(
        self,
        account_id: str,
        used_percent: float,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        recorded_at: datetime | None = None,
        window: str | None = None,
        reset_at: int | None = None,
        window_minutes: int | None = None,
        credits_has: bool | None = None,
        credits_unlimited: bool | None = None,
        credits_balance: float | None = None,
    ) -> UsageHistory | None:
        self.entries.append(
            UsageEntry(
                account_id=account_id,
                used_percent=used_percent,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                recorded_at=recorded_at,
                window=window,
                reset_at=reset_at,
                window_minutes=window_minutes,
                credits_has=credits_has,
                credits_unlimited=credits_unlimited,
                credits_balance=credits_balance,
            )
        )
        if not self._return_rows:
            return None
        entry = UsageHistory(
            id=self._next_id,
            account_id=account_id,
            used_percent=used_percent,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            recorded_at=recorded_at or utcnow(),
            window=window,
            reset_at=reset_at,
            window_minutes=window_minutes,
            credits_has=credits_has,
            credits_unlimited=credits_unlimited,
            credits_balance=credits_balance,
        )
        self._next_id += 1
        return entry

    async def add_account_snapshot(
        self,
        account_id: str,
        windows: Collection[UsageWindowWrite],
        *,
        recorded_at: datetime | None = None,
    ) -> list[UsageHistory]:
        captured_at = recorded_at or utcnow()
        snapshot_windows = tuple(windows)
        self.snapshot_calls.append(
            UsageSnapshotCall(
                account_id=account_id,
                windows=snapshot_windows,
                recorded_at=captured_at,
            )
        )
        rows: list[UsageHistory] = []
        for window in snapshot_windows:
            entry = await self.add_entry(
                account_id,
                window.used_percent,
                recorded_at=captured_at,
                window=window.window,
                reset_at=window.reset_at,
                window_minutes=window.window_minutes,
                credits_has=window.credits_has,
                credits_unlimited=window.credits_unlimited,
                credits_balance=window.credits_balance,
            )
            if entry is not None:
                rows.append(entry)
        return rows


@dataclass(frozen=True, slots=True)
class AdditionalUsageEntry:
    account_id: str
    limit_name: str
    metered_feature: str
    window: str
    used_percent: float
    reset_at: int | None
    window_minutes: int | None
    quota_key: str | None = None


class StubAdditionalUsageRepository:
    def __init__(self) -> None:
        self.entries: list[AdditionalUsageEntry] = []
        self.deleted_account_ids: list[str] = []
        self.deleted_account_limit_pairs: list[tuple[str, str]] = []
        self.deleted_account_limit_windows: list[tuple[str, str, str]] = []
        self._written_accounts: set[str] = set()

    async def add_entry(
        self,
        account_id: str,
        limit_name: str,
        metered_feature: str,
        window: str,
        used_percent: float,
        reset_at: int | None = None,
        window_minutes: int | None = None,
        recorded_at: datetime | None = None,
        quota_key: str | None = None,
    ) -> None:
        self._written_accounts.add(account_id)
        self.entries.append(
            AdditionalUsageEntry(
                account_id=account_id,
                quota_key=quota_key
                or canonicalize_additional_quota_key(
                    limit_name=limit_name,
                    metered_feature=metered_feature,
                ),
                limit_name=limit_name,
                metered_feature=metered_feature,
                window=window,
                used_percent=used_percent,
                reset_at=reset_at,
                window_minutes=window_minutes,
            )
        )

    async def delete_for_account(self, account_id: str) -> None:
        self.deleted_account_ids.append(account_id)

    async def delete_for_account_and_limit(self, account_id: str, limit_name: str) -> None:
        self.deleted_account_limit_pairs.append((account_id, limit_name))

    async def delete_for_account_and_quota_key(self, account_id: str, quota_key: str) -> None:
        self.deleted_account_limit_pairs.append((account_id, quota_key))

    async def delete_for_account_limit_window(self, account_id: str, limit_name: str, window: str) -> None:
        self.deleted_account_limit_windows.append((account_id, limit_name, window))

    async def delete_for_account_quota_key_window(self, account_id: str, quota_key: str, window: str) -> None:
        self.deleted_account_limit_windows.append((account_id, quota_key, window))

    async def latest_recorded_at_for_account(self, account_id: str):
        from app.core.utils.time import utcnow

        return utcnow() if account_id in self._written_accounts else None

    async def list_limit_names(
        self,
        *,
        account_ids: Collection[str] | None = None,
        since: datetime | None = None,
    ) -> list[str]:
        if account_ids is None:
            return sorted({entry.limit_name for entry in self.entries})
        return sorted({entry.limit_name for entry in self.entries if entry.account_id in account_ids})

    async def list_quota_keys(
        self,
        *,
        account_ids: Collection[str] | None = None,
        since: datetime | None = None,
    ) -> list[str]:
        if account_ids is None:
            return sorted(
                {
                    entry.quota_key
                    or canonicalize_additional_quota_key(
                        limit_name=entry.limit_name,
                        metered_feature=entry.metered_feature,
                    )
                    or entry.limit_name
                    for entry in self.entries
                }
            )
        return sorted(
            {
                entry.quota_key
                or canonicalize_additional_quota_key(
                    limit_name=entry.limit_name,
                    metered_feature=entry.metered_feature,
                )
                or entry.limit_name
                for entry in self.entries
                if entry.account_id in account_ids
            }
        )


def _make_account(account_id: str, chatgpt_account_id: str, email: str = "a@example.com") -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        chatgpt_account_id=chatgpt_account_id,
        email=email,
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=datetime.now(tz=timezone.utc),
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("usage_limit_enabled", [True, False])
async def test_committed_snapshot_invalidates_selection_cache_only_for_enabled_usage_limit(
    monkeypatch: pytest.MonkeyPatch,
    usage_limit_enabled: bool,
) -> None:
    account = _make_account("acc_limit_cache_bump", "workspace_limit_cache_bump")
    account.usage_limit_enabled = usage_limit_enabled
    account.usage_limit_percent = 50.0
    repo = StubUsageRepository(return_rows=True)
    updater = UsageUpdater(repo)
    invalidations: list[bool] = []
    monkeypatch.setattr(
        get_account_selection_cache(),
        "invalidate",
        lambda *, propagate=True: invalidations.append(propagate),
    )

    async def _fetch_usage(**kwargs: object) -> UsagePayload:
        return UsagePayload(
            plan_type="plus",
            rate_limit=RateLimitPayload(
                primary_window=UsageWindow(
                    used_percent=10.0, reset_at=int(time.time()) + 3600, limit_window_seconds=300
                )
            ),
        )

    monkeypatch.setattr(usage_updater_module, "fetch_usage", _fetch_usage)

    result = await updater._refresh_account(account, usage_account_id=account.chatgpt_account_id)

    assert result.usage_written is True
    assert invalidations == [usage_limit_enabled]


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["recovery_error", "policy_cancel"])
async def test_committed_limit_snapshot_invalidates_when_post_commit_work_is_interrupted(
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    account = _make_account("acc_limit_recovery_failure", "workspace_limit_recovery_failure")
    account.usage_limit_enabled = True
    account.usage_limit_percent = 50.0
    repo = StubUsageRepository(return_rows=True)
    updater = UsageUpdater(repo)
    invalidations: list[bool] = []
    monkeypatch.setattr(
        get_account_selection_cache(),
        "invalidate",
        lambda *, propagate=True: invalidations.append(propagate),
    )
    if interruption == "recovery_error":
        monkeypatch.setattr(
            updater,
            "_recover_quota_status_from_usage",
            AsyncMock(side_effect=RuntimeError("status recovery failed")),
        )
    else:
        monkeypatch.setattr(
            updater,
            "_usage_limit_enabled_now",
            AsyncMock(side_effect=asyncio.CancelledError()),
        )

    async def _fetch_usage(**kwargs: object) -> UsagePayload:
        del kwargs
        return UsagePayload(
            plan_type="plus",
            rate_limit=RateLimitPayload(
                primary_window=UsageWindow(
                    used_percent=80.0,
                    reset_at=int(time.time()) + 3600,
                    limit_window_seconds=300,
                )
            ),
        )

    monkeypatch.setattr(usage_updater_module, "fetch_usage", _fetch_usage)

    expected_error = RuntimeError if interruption == "recovery_error" else asyncio.CancelledError
    with pytest.raises(expected_error):
        await updater._refresh_account(account, usage_account_id=account.chatgpt_account_id)

    assert repo.snapshot_calls
    assert invalidations == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("observation", ["measured", "null", "absent-window"])
async def test_enable_during_refresh_persists_authoritative_observation_and_reinvalidates_selection(
    monkeypatch: pytest.MonkeyPatch,
    observation: str,
) -> None:
    refresh_account = _make_account("acc_limit_enable_race", "workspace_limit_enable_race")
    enabled_account = _make_account("acc_limit_enable_race", "workspace_limit_enable_race")
    enabled_account.usage_limit_enabled = True
    enabled_account.usage_limit_percent = 50.0
    usage_repo = StubUsageRepository(return_rows=True)
    await usage_repo.add_entry(
        refresh_account.id,
        10.0,
        window="primary",
        reset_at=int(time.time()) + 3600,
        window_minutes=300,
    )
    accounts_repo = StubAccountsRepository()
    accounts_repo.accounts_by_id[refresh_account.id] = refresh_account
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    fetch_started = asyncio.Event()
    finish_fetch = asyncio.Event()
    invalidations: list[str] = []
    monkeypatch.setattr(
        get_account_selection_cache(),
        "invalidate",
        lambda *args, **kwargs: invalidations.append("invalidated"),
    )

    async def _fetch_usage(**kwargs: object) -> UsagePayload:
        del kwargs
        fetch_started.set()
        await finish_fetch.wait()
        if observation == "measured":
            rate_limit = RateLimitPayload(
                primary_window=UsageWindow(
                    used_percent=80.0,
                    reset_at=int(time.time()) + 3600,
                    limit_window_seconds=300,
                )
            )
        elif observation == "null":
            rate_limit = RateLimitPayload(primary_window=UsageWindow(used_percent=None))
        else:
            rate_limit = RateLimitPayload()
        return UsagePayload(plan_type="plus", rate_limit=rate_limit)

    monkeypatch.setattr(usage_updater_module, "fetch_usage", _fetch_usage)

    refresh = asyncio.create_task(
        updater._refresh_account(refresh_account, usage_account_id=refresh_account.chatgpt_account_id)
    )
    await fetch_started.wait()
    accounts_repo.accounts_by_id[refresh_account.id] = enabled_account
    get_account_selection_cache().invalidate()
    finish_fetch.set()
    result = await refresh

    assert result.usage_written is True
    assert invalidations == ["invalidated", "invalidated"]
    written = usage_repo.snapshot_calls[-1].windows
    assert len(written) == (3 if observation == "absent-window" else 1)
    assert written[0].window == "primary"
    if observation == "measured":
        assert written[0].used_percent == pytest.approx(80.0)
        assert written[0].window_minutes == 5
    else:
        assert written[0] == UsageWindowWrite(window="primary", used_percent=0.0)


@pytest.mark.asyncio
async def test_present_window_without_used_percent_persists_no_data_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _make_account("acc_limit_no_data", "workspace_limit_no_data")
    account.usage_limit_enabled = True
    account.usage_limit_percent = 50.0
    repo = StubUsageRepository(return_rows=True)
    updater = UsageUpdater(repo)

    async def _fetch_usage(**kwargs: object) -> UsagePayload:
        del kwargs
        return UsagePayload(
            plan_type="plus",
            rate_limit=RateLimitPayload(
                primary_window=UsageWindow(
                    used_percent=None,
                    reset_at=int(time.time()) + 3600,
                    limit_window_seconds=300,
                )
            ),
        )

    monkeypatch.setattr(usage_updater_module, "fetch_usage", _fetch_usage)

    result = await updater._refresh_account(account, usage_account_id=account.chatgpt_account_id)

    assert result.usage_written is True
    assert len(repo.snapshot_calls) == 1
    assert repo.snapshot_calls[0].windows == (
        UsageWindowWrite(
            window="primary",
            used_percent=0.0,
            reset_at=None,
            window_minutes=None,
        ),
    )


def _route() -> ResolvedUpstreamRoute:
    return ResolvedUpstreamRoute(
        mode="account_bound",
        pool_id="pool_1",
        endpoint=ResolvedProxyEndpoint("ep_1", "http", "proxy.test", 8080),
    )


@pytest.mark.asyncio
async def test_usage_updater_passes_resolved_route_to_fetch_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    account = _make_account("acc_route", "chatgpt_acc_route")
    repo = StubUsageRepository()
    updater = UsageUpdater(repo)
    route = _route()
    calls: list[dict[str, object]] = []

    async def _fetch_usage(**kwargs: object) -> UsagePayload:
        calls.append(kwargs)
        return UsagePayload(plan_type="plus")

    resolve_upstream_route = AsyncMock(return_value=route)

    monkeypatch.setattr(usage_updater_module, "fetch_usage", _fetch_usage)
    monkeypatch.setattr(usage_updater_module, "resolve_upstream_route", resolve_upstream_route)

    result = await updater._refresh_account(account, usage_account_id=account.chatgpt_account_id)

    assert result.fetch_succeeded is True
    assert calls[0]["route"] is route
    assert calls[0]["account_id"] == "chatgpt_acc_route"
    assert resolve_upstream_route.await_args is not None
    assert resolve_upstream_route.await_args.kwargs["account_id"] == "acc_route"


@pytest.mark.asyncio
async def test_force_refresh_usage_recovers_rate_limited_account_when_primary_quota_returns() -> None:
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(StubUsageRepository(), accounts_repo)
    account = _make_account("acc_force_probe_recovered", "workspace_force_probe_recovered")
    account.status = AccountStatus.RATE_LIMITED
    account.deactivation_reason = None
    account.reset_at = 12345
    account.blocked_at = None
    accounts_repo.accounts_by_id[account.id] = account

    await updater._recover_quota_status_from_usage(
        account,
        primary=usage_updater_module.UsageWindow(used_percent=0.0),
        secondary=usage_updater_module.UsageWindow(used_percent=80.0),
    )

    assert accounts_repo.status_updates == [
        {
            "account_id": account.id,
            "status": AccountStatus.ACTIVE,
            "deactivation_reason": None,
            "reset_at": None,
            "blocked_at": None,
        },
    ]
    assert account.status == AccountStatus.ACTIVE
    assert account.reset_at is None


@pytest.mark.asyncio
async def test_force_refresh_usage_recovers_rate_limited_monthly_only_account() -> None:
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(StubUsageRepository(), accounts_repo)
    account = _make_account("acc_force_monthly_recovered", "workspace_force_monthly_recovered")
    account.status = AccountStatus.RATE_LIMITED
    account.deactivation_reason = None
    account.reset_at = 12345
    account.blocked_at = None
    account.plan_type = "free"
    accounts_repo.accounts_by_id[account.id] = account

    await updater._recover_quota_status_from_usage(
        account,
        primary=None,
        secondary=None,
        monthly=usage_updater_module.UsageWindow(used_percent=80.0),
    )

    assert accounts_repo.status_updates == [
        {
            "account_id": account.id,
            "status": AccountStatus.ACTIVE,
            "deactivation_reason": None,
            "reset_at": None,
            "blocked_at": None,
        },
    ]
    assert account.status == AccountStatus.ACTIVE
    assert account.reset_at is None


@pytest.mark.asyncio
async def test_force_refresh_usage_keeps_rate_limited_account_without_primary_or_monthly_quota() -> None:
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(StubUsageRepository(), accounts_repo)
    account = _make_account("acc_force_secondary_only", "workspace_force_secondary_only")
    account.status = AccountStatus.RATE_LIMITED
    account.deactivation_reason = None
    account.reset_at = 12345
    account.blocked_at = None
    account.plan_type = "plus"
    accounts_repo.accounts_by_id[account.id] = account

    await updater._recover_quota_status_from_usage(
        account,
        primary=None,
        secondary=usage_updater_module.UsageWindow(used_percent=80.0),
        monthly=None,
    )

    assert accounts_repo.status_updates == []
    assert account.status == AccountStatus.RATE_LIMITED
    assert account.reset_at == 12345


@pytest.mark.asyncio
async def test_recover_keeps_rate_limited_account_during_persisted_retry_after_cooldown() -> None:
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(StubUsageRepository(), accounts_repo)
    account = _make_account("acc_retry_after_cooldown", "workspace_retry_after_cooldown")
    account.status = AccountStatus.RATE_LIMITED
    account.deactivation_reason = None
    now = int(time.time())
    # A 429 with a 20-minute Retry-After persisted blocked_at + reset_at.
    account.blocked_at = now - 60
    account.reset_at = now + 1140
    accounts_repo.accounts_by_id[account.id] = account

    await updater._recover_quota_status_from_usage(
        account,
        primary=usage_updater_module.UsageWindow(used_percent=0.0),
        secondary=usage_updater_module.UsageWindow(used_percent=10.0),
    )

    assert accounts_repo.status_updates == []
    assert account.status == AccountStatus.RATE_LIMITED
    assert account.reset_at == now + 1140
    assert account.blocked_at == now - 60


@pytest.mark.asyncio
async def test_recover_restores_rate_limited_account_with_implausible_deadline() -> None:
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(StubUsageRepository(), accounts_repo)
    account = _make_account("acc_implausible_deadline", "workspace_implausible_deadline")
    account.status = AccountStatus.RATE_LIMITED
    account.deactivation_reason = None
    now = int(time.time())
    account.blocked_at = now - 60
    account.reset_at = 15_023_672_358
    accounts_repo.accounts_by_id[account.id] = account

    await updater._recover_quota_status_from_usage(
        account,
        primary=usage_updater_module.UsageWindow(used_percent=0.0),
        secondary=usage_updater_module.UsageWindow(used_percent=10.0),
    )

    assert accounts_repo.status_updates == [
        {
            "account_id": account.id,
            "status": AccountStatus.ACTIVE,
            "deactivation_reason": None,
            "reset_at": None,
            "blocked_at": None,
        },
    ]
    assert account.status == AccountStatus.ACTIVE
    assert account.reset_at is None
    assert account.blocked_at is None


@pytest.mark.asyncio
async def test_recover_keeps_rate_limited_account_during_legacy_blocked_at_floor() -> None:
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(StubUsageRepository(), accounts_repo)
    account = _make_account("acc_legacy_floor", "workspace_legacy_floor")
    account.status = AccountStatus.RATE_LIMITED
    account.deactivation_reason = None
    now = int(time.time())
    # Legacy 429 row written before cooldown persistence: blocked_at only.
    account.blocked_at = now - 5
    account.reset_at = None
    accounts_repo.accounts_by_id[account.id] = account

    await updater._recover_quota_status_from_usage(
        account,
        primary=usage_updater_module.UsageWindow(used_percent=0.0),
        secondary=usage_updater_module.UsageWindow(used_percent=10.0),
    )

    assert accounts_repo.status_updates == []
    assert account.status == AccountStatus.RATE_LIMITED
    assert account.blocked_at == now - 5


@pytest.mark.asyncio
async def test_recover_restores_rate_limited_account_after_persisted_cooldown_elapses() -> None:
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(StubUsageRepository(), accounts_repo)
    account = _make_account("acc_cooldown_elapsed", "workspace_cooldown_elapsed")
    account.status = AccountStatus.RATE_LIMITED
    account.deactivation_reason = None
    now = int(time.time())
    account.blocked_at = now - 1300
    account.reset_at = now - 10
    accounts_repo.accounts_by_id[account.id] = account

    await updater._recover_quota_status_from_usage(
        account,
        primary=usage_updater_module.UsageWindow(used_percent=0.0),
        secondary=usage_updater_module.UsageWindow(used_percent=10.0),
    )

    assert accounts_repo.status_updates == [
        {
            "account_id": account.id,
            "status": AccountStatus.ACTIVE,
            "deactivation_reason": None,
            "reset_at": None,
            "blocked_at": None,
        },
    ]
    assert account.status == AccountStatus.ACTIVE
    assert account.reset_at is None
    assert account.blocked_at is None


@pytest.mark.asyncio
async def test_usage_refresh_keeps_rate_limited_retry_after_cooldown(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 0.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                    "secondary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)
    # 60s after the 429, well before the 20-minute Retry-After deadline.
    monkeypatch.setattr("app.modules.usage.updater.time.time", lambda: 1735600060.0)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_rate_limited_retry_after", "workspace_shared")
    account.status = AccountStatus.RATE_LIMITED
    account.reset_at = 1735601200
    account.blocked_at = 1735600000
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert usage_repo.entries, "expected the refresh to fetch and store fresh usage"
    assert account.status == AccountStatus.RATE_LIMITED
    assert account.reset_at == 1735601200
    assert account.blocked_at == 1735600000
    assert accounts_repo.status_updates == []


@pytest.mark.asyncio
async def test_force_refresh_bypasses_fresh_usage_cache(monkeypatch: pytest.MonkeyPatch) -> None:

    usage_repo = StubUsageRepository()
    updater = UsageUpdater(usage_repo)
    account = _make_account("acc_force_probe", "workspace_force_probe")
    usage_updater_module._last_successful_refresh[account.id] = datetime.now(tz=timezone.utc)

    refresh_account = AsyncMock(
        return_value=usage_updater_module.AccountRefreshResult(usage_written=True),
    )
    monkeypatch.setattr(updater, "_refresh_account", refresh_account)
    sync_account = AsyncMock()
    monkeypatch.setattr(updater, "_sync_account_from_repo", sync_account)

    refreshed = await updater.force_refresh(account)

    assert refreshed is True
    refresh_account.assert_awaited_once_with(
        account,
        usage_account_id=account.chatgpt_account_id,
        access_token_override=None,
        reset_credit_redemption=None,
    )
    sync_account.assert_awaited_once_with(account)


@pytest.mark.asyncio
async def test_force_refresh_does_not_join_stale_refresh_singleflight(monkeypatch: pytest.MonkeyPatch) -> None:

    usage_repo = StubUsageRepository()
    updater = UsageUpdater(usage_repo)
    account = _make_account("acc_force_probe_singleflight", "workspace_force_probe_singleflight")
    stale_started = asyncio.Event()
    release_stale = asyncio.Event()

    async def stale_refresh(
        refresh_account: Account,
        *,
        usage_account_id: str | None,
        interval_seconds: int,
    ) -> usage_updater_module.AccountRefreshResult:
        assert refresh_account is account
        assert usage_account_id == account.chatgpt_account_id
        assert interval_seconds > 0
        stale_started.set()
        await release_stale.wait()
        return usage_updater_module.AccountRefreshResult(usage_written=False)

    force_refresh_account = AsyncMock(
        return_value=usage_updater_module.AccountRefreshResult(usage_written=True),
    )
    sync_account = AsyncMock()
    monkeypatch.setattr(updater, "_refresh_account_if_stale", stale_refresh)
    monkeypatch.setattr(updater, "_refresh_account", force_refresh_account)
    monkeypatch.setattr(updater, "_sync_account_from_repo", sync_account)

    stale_task = asyncio.create_task(updater.refresh_accounts([account], latest_usage={}))
    await stale_started.wait()

    force_task = asyncio.create_task(updater.force_refresh(account))
    await asyncio.sleep(0)

    force_refresh_account.assert_not_awaited()
    release_stale.set()
    assert (await stale_task).usage_written is False
    refreshed = await force_task

    assert refreshed is True
    force_refresh_account.assert_awaited_once_with(
        account,
        usage_account_id=account.chatgpt_account_id,
        access_token_override=None,
        reset_credit_redemption=None,
    )
    assert sync_account.await_count == 2
    sync_account.assert_awaited_with(account)


@pytest.mark.asyncio
async def test_force_refresh_preserves_cancellation_while_waiting_on_stale_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    usage_repo = StubUsageRepository()
    updater = UsageUpdater(usage_repo)
    account = _make_account("acc_force_probe_cancel", "workspace_force_probe_cancel")
    stale_started = asyncio.Event()
    release_stale = asyncio.Event()

    async def stale_refresh(
        refresh_account: Account,
        *,
        usage_account_id: str | None,
        interval_seconds: int,
    ) -> usage_updater_module.AccountRefreshResult:
        del refresh_account, usage_account_id, interval_seconds
        stale_started.set()
        await release_stale.wait()
        return usage_updater_module.AccountRefreshResult(usage_written=False)

    force_refresh_account = AsyncMock(
        return_value=usage_updater_module.AccountRefreshResult(usage_written=True),
    )
    monkeypatch.setattr(updater, "_refresh_account_if_stale", stale_refresh)
    monkeypatch.setattr(updater, "_refresh_account", force_refresh_account)
    monkeypatch.setattr(updater, "_sync_account_from_repo", AsyncMock())

    stale_task = asyncio.create_task(updater.refresh_accounts([account], latest_usage={}))
    await stale_started.wait()
    force_task = asyncio.create_task(updater.force_refresh(account))
    await asyncio.sleep(0)

    force_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await force_task

    release_stale.set()
    assert (await stale_task).usage_written is False
    force_refresh_account.assert_not_awaited()


@pytest.mark.asyncio
async def test_force_refresh_bypasses_auth_failure_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:

    usage_repo = StubUsageRepository()
    updater = UsageUpdater(usage_repo)
    account = _make_account("acc_force_probe_cooldown", "workspace_force_probe_cooldown")
    refresh_account = AsyncMock(
        return_value=usage_updater_module.AccountRefreshResult(usage_written=True),
    )
    sync_account = AsyncMock()
    monkeypatch.setattr(updater, "_refresh_account", refresh_account)
    monkeypatch.setattr(updater, "_sync_account_from_repo", sync_account)

    usage_updater_module._mark_usage_refresh_auth_cooldown(account.id, 403)

    refreshed = await updater.force_refresh(account)

    assert refreshed is True
    refresh_account.assert_awaited_once_with(
        account,
        usage_account_id=account.chatgpt_account_id,
        access_token_override=None,
        reset_credit_redemption=None,
    )
    sync_account.assert_awaited_once_with(account)
    assert usage_updater_module._is_usage_refresh_in_cooldown(account.id) is False


@pytest.mark.asyncio
async def test_usage_updater_includes_chatgpt_account_id_even_when_shared(monkeypatch) -> None:

    calls: list[dict[str, Any]] = []

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        calls.append({"access_token": access_token, "account_id": account_id})
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                    "secondary_window": {
                        "used_percent": 20.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None)

    shared = "workspace_shared"
    acc_a = _make_account("acc_a", shared, email="a@example.com")
    acc_b = _make_account("acc_b", shared, email="b@example.com")
    acc_c = _make_account("acc_c", "workspace_unique", email="c@example.com")

    await updater.refresh_accounts([acc_a, acc_b, acc_c], latest_usage={})

    assert [call["account_id"] for call in calls] == [shared, shared, "workspace_unique"]


@pytest.mark.asyncio
async def test_force_refresh_uses_access_token_override(monkeypatch: pytest.MonkeyPatch) -> None:

    calls: list[dict[str, Any]] = []

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        calls.append({"access_token": access_token, "account_id": account_id})
        return UsagePayload.model_validate({"plan_type": "plus"})

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None)
    account = _make_account("acc_override", "workspace_override")

    refreshed = await updater.force_refresh(account, access_token_override="caller-token")

    assert refreshed is False
    assert calls == [{"access_token": "caller-token", "account_id": "workspace_override"}]


@pytest.mark.asyncio
async def test_usage_refresh_recovers_quota_exceeded_account_when_usage_is_available(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 0.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                    "secondary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_quota_recovered", "workspace_shared")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.reset_at = 1735689600
    account.blocked_at = 1735600000
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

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
async def test_usage_refresh_keeps_recent_quota_exceeded_cooldown(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 0.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                    "secondary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)
    monkeypatch.setattr("app.modules.usage.updater.time.time", lambda: 1735600060.0)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_quota_recent_cooldown", "workspace_shared")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.reset_at = 1735689600
    account.blocked_at = 1735600000
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert account.status == AccountStatus.QUOTA_EXCEEDED
    assert account.reset_at == 1735689600
    assert account.blocked_at == 1735600000
    assert accounts_repo.status_updates == []


@pytest.mark.asyncio
async def test_usage_refresh_bypasses_freshness_after_quota_cooldown(monkeypatch) -> None:
    monkeypatch.setattr(usage_updater_module, "USAGE_REFRESH_INTERVAL_SECONDS", 3600)

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 0.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                    "secondary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)
    monkeypatch.setattr("app.modules.usage.updater.time.time", lambda: 1735601000.0)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_quota_fresh_after_cooldown", "workspace_shared")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.reset_at = 1735689600
    account.blocked_at = 1735600000
    accounts_repo.accounts_by_id[account.id] = account
    fresh_usage = UsageHistory(
        id=1,
        account_id=account.id,
        used_percent=100.0,
        input_tokens=None,
        output_tokens=None,
        recorded_at=datetime.fromtimestamp(1735600500),
        window="primary",
    )

    await updater.refresh_accounts([account], latest_usage={account.id: fresh_usage})

    assert account.status == AccountStatus.ACTIVE
    assert account.blocked_at is None
    assert len(usage_repo.entries) == 2


@pytest.mark.asyncio
async def test_usage_refresh_preserves_freshness_after_failed_quota_recovery_probe(monkeypatch) -> None:
    monkeypatch.setattr(usage_updater_module, "USAGE_REFRESH_INTERVAL_SECONDS", 3600)

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        raise AssertionError("fresh post-cooldown quota probe should not refetch")

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)
    monkeypatch.setattr("app.modules.usage.updater.time.time", lambda: 1735601000.0)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_quota_fresh_probe", "workspace_shared")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.reset_at = 1735689600
    account.blocked_at = 1735600000
    accounts_repo.accounts_by_id[account.id] = account
    fresh_usage = UsageHistory(
        id=1,
        account_id=account.id,
        used_percent=100.0,
        input_tokens=None,
        output_tokens=None,
        recorded_at=datetime.fromtimestamp(1735600950),
        window="primary",
    )

    await updater.refresh_accounts([account], latest_usage={account.id: fresh_usage})

    assert usage_repo.entries == []
    assert account.status == AccountStatus.QUOTA_EXCEEDED


@pytest.mark.asyncio
async def test_usage_refresh_does_not_overwrite_newer_status_change(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 0.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                    "secondary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_quota_paused_during_refresh", "workspace_shared")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.reset_at = 1735689600
    account.blocked_at = 1735600000
    accounts_repo.accounts_by_id[account.id] = account

    async def pause_before_compare(*args: Any, **kwargs: Any) -> bool:
        account.status = AccountStatus.PAUSED
        return False

    monkeypatch.setattr(accounts_repo, "update_status_if_current", pause_before_compare)

    await updater.refresh_accounts([account], latest_usage={})

    assert account.status == AccountStatus.PAUSED
    assert account.reset_at == 1735689600
    assert account.blocked_at == 1735600000
    assert accounts_repo.status_updates == []


@pytest.mark.asyncio
async def test_usage_refresh_syncs_blocked_at_after_compare_failure(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 0.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                    "secondary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_quota_blocked_at_changed", "workspace_shared")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.reset_at = 1735689600
    account.blocked_at = 1735600000
    accounts_repo.accounts_by_id[account.id] = account

    async def change_blocked_at_before_compare(*args: Any, **kwargs: Any) -> bool:
        account.blocked_at = 1735601234
        return False

    monkeypatch.setattr(accounts_repo, "update_status_if_current", change_blocked_at_before_compare)

    await updater.refresh_accounts([account], latest_usage={})

    assert account.status == AccountStatus.QUOTA_EXCEEDED
    assert account.reset_at == 1735689600
    assert account.blocked_at == 1735601234
    assert accounts_repo.status_updates == []


@pytest.mark.asyncio
async def test_usage_refresh_does_not_recover_when_secondary_quota_is_missing(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 5.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 300 * 60,
                    },
                    "secondary_window": {
                        "used_percent": None,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_quota_unknown_secondary", "workspace_shared")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.reset_at = 1736208000
    account.blocked_at = 1735600000
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert account.status == AccountStatus.QUOTA_EXCEEDED
    assert account.reset_at == 1736208000
    assert account.blocked_at == 1735600000
    assert accounts_repo.status_updates == []


@pytest.mark.asyncio
async def test_usage_refresh_does_not_recover_when_secondary_quota_is_still_exhausted(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 5.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 300 * 60,
                    },
                    "secondary_window": {
                        "used_percent": 100.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_quota_still_exhausted", "workspace_shared")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.reset_at = 1736208000
    account.blocked_at = 1735600000
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert account.status == AccountStatus.QUOTA_EXCEEDED
    assert account.reset_at == 1736208000
    assert account.blocked_at == 1735600000
    assert accounts_repo.status_updates == []


@pytest.mark.asyncio
async def test_usage_refresh_demotes_quota_exceeded_to_rate_limited_when_primary_is_exhausted(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 100.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 300 * 60,
                    },
                    "secondary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_quota_primary_still_limited", "workspace_shared")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.reset_at = 1736208000
    account.blocked_at = 1735600000
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert account.status == AccountStatus.RATE_LIMITED
    assert account.reset_at == 1735689600
    assert account.blocked_at is None
    assert accounts_repo.status_updates[-1] == {
        "account_id": account.id,
        "status": AccountStatus.RATE_LIMITED,
        "deactivation_reason": None,
        "reset_at": 1735689600,
        "blocked_at": None,
    }


@pytest.mark.asyncio
async def test_usage_refresh_recovers_quota_exceeded_free_weekly_account(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 0.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 604800,
                    },
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_free_weekly_recovered", "workspace_shared")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.plan_type = "free"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert account.status == AccountStatus.QUOTA_EXCEEDED
    assert usage_repo.entries[-1].window == "primary"


@pytest.mark.asyncio
@pytest.mark.parametrize("plan_type, minutes", [("free", 43200), ("team", 43800)])
async def test_usage_refresh_stores_free_monthly_window_without_secondary_remap(
    monkeypatch, plan_type, minutes
) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 24.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": minutes * 60,
                    },
                    "secondary_window": None,
                },
                "credits": {"has_credits": True, "unlimited": False, "balance": "17.25"},
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_free_monthly", "workspace_shared")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.plan_type = plan_type
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert [entry.window for entry in usage_repo.entries] == ["monthly"]
    monthly_entry = usage_repo.entries[0]
    assert monthly_entry.credits_has is True
    assert monthly_entry.credits_unlimited is False
    assert monthly_entry.credits_balance == 17.25
    assert account.status == AccountStatus.ACTIVE


@pytest.mark.asyncio
async def test_usage_refresh_uses_fresh_monthly_row_for_quota_freshness(monkeypatch) -> None:

    fetch_usage_mock = AsyncMock()
    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", fetch_usage_mock)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_free_monthly_fresh", "workspace_shared")
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.plan_type = "free"
    accounts_repo.accounts_by_id[account.id] = account
    await usage_repo.add_entry(
        account.id,
        100.0,
        window="monthly",
        recorded_at=usage_updater_module.utcnow(),
        reset_at=int(time.time()) + 3600,
        window_minutes=43_200,
    )

    refreshed = await updater.refresh_accounts([account], latest_usage={})

    assert refreshed.usage_written is False
    fetch_usage_mock.assert_not_called()


@pytest.mark.asyncio
async def test_usage_refresh_skips_mismatched_workspace_payload(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "workspace_id": "ws_other",
                "plan_type": "free",
                "rate_limit": {
                    "secondary_window": {
                        "used_percent": 100.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                },
                "additional_rate_limits": [],
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    additional_repo = StubAdditionalUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo, additional_usage_repo=additional_repo)
    account = _make_account("acc_team_ws", "upstream_user", email="same@example.com")
    account.workspace_id = "ws_team"
    account.plan_type = "business"
    accounts_repo.accounts_by_id[account.id] = account

    result = await updater.refresh_accounts([account], latest_usage={})

    assert result.usage_written is False
    assert usage_repo.entries == []
    assert additional_repo.deleted_account_ids == []
    assert accounts_repo.status_updates == []
    assert accounts_repo.metadata_updates == []
    assert account.status == AccountStatus.ACTIVE
    assert account.plan_type == "business"
    assert account.workspace_id == "ws_team"


@pytest.mark.asyncio
async def test_usage_refresh_skips_taken_workspace_slot_payload(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "workspace_id": "ws_taken",
                "workspace_label": "Taken Workspace",
                "seat_type": "business",
                "plan_type": "team",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 12.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 5 * 60 * 60,
                    },
                },
                "additional_rate_limits": [],
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    additional_repo = StubAdditionalUsageRepository()
    accounts_repo = StubAccountsRepository()
    account = _make_account("acc_unknown_taken", "chatgpt_shared", email="shared@example.com")
    account.workspace_id = None
    account.workspace_label = None
    account.seat_type = None
    original_plan_type = account.plan_type
    accounts_repo.accounts_by_id[account.id] = account
    accounts_repo.taken_workspace_slots.add(("shared@example.com", "chatgpt_shared", "ws_taken"))
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo, additional_usage_repo=additional_repo)

    result = await updater.refresh_accounts([account], latest_usage={})

    assert result.usage_written is False
    assert usage_repo.entries == []
    assert additional_repo.entries == []
    assert account.workspace_id is None
    assert account.workspace_label is None
    assert account.seat_type is None
    assert account.plan_type == original_plan_type
    assert accounts_repo.metadata_updates == []


@pytest.mark.asyncio
async def test_usage_refresh_skips_unknown_workspace_plan_mismatch(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "plan_type": "free",
                "rate_limit": {
                    "secondary_window": {
                        "used_percent": 100.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_unknown_team", "upstream_user", email="same@example.com")
    account.plan_type = "team"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert usage_repo.entries == []
    assert accounts_repo.status_updates == []
    assert account.plan_type == "team"


@pytest.mark.asyncio
async def test_usage_refresh_skips_workspace_account_when_payload_omits_workspace_and_plan_conflicts(
    monkeypatch,
) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "plan_type": "free",
                "rate_limit": {
                    "secondary_window": {
                        "used_percent": 100.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_workspace_missing_payload", "upstream_user", email="same@example.com")
    account.workspace_id = "ws_team"
    account.plan_type = "business"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert usage_repo.entries == []
    assert accounts_repo.status_updates == []
    assert accounts_repo.metadata_updates == []
    assert account.workspace_id == "ws_team"
    assert account.plan_type == "business"


@pytest.mark.asyncio
async def test_usage_refresh_skips_workspace_account_when_payload_omits_workspace_and_paid_plan_differs(
    monkeypatch,
) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "plan_type": "team",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 5 * 60 * 60,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_workspace_paid_payload", "upstream_user", email="same@example.com")
    account.workspace_id = "ws_team"
    account.plan_type = "business"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert usage_repo.entries == []
    assert accounts_repo.status_updates == []
    assert accounts_repo.metadata_updates == []
    assert account.workspace_id == "ws_team"
    assert account.plan_type == "business"


@pytest.mark.asyncio
async def test_usage_refresh_applies_paid_plan_upgrade_without_workspace(monkeypatch) -> None:
    """Regression for #1086: a Plus -> Pro upgrade on a workspace-less account
    must be persisted instead of being skipped as an identity mismatch."""

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "plan_type": "pro",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 5 * 60 * 60,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_personal_upgrade", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "plus"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert usage_repo.entries != []
    assert account.plan_type == "pro"
    assert account.workspace_id is None


@pytest.mark.asyncio
async def test_usage_refresh_recognizes_business_prolite_without_workspace(monkeypatch) -> None:
    """The Business Pro Lite slug survives a workspace-less paid-plan update."""

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "plan_type": "self_serve_business_prolite",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 7 * 24 * 60 * 60,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_business_prolite_alias", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "team"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert usage_repo.entries != []
    assert account.plan_type == "self_serve_business_prolite"
    assert accounts_repo.metadata_updates[0]["plan_type"] == "self_serve_business_prolite"
    assert account.workspace_id is None


@pytest.mark.asyncio
async def test_usage_refresh_hydrates_unknown_plan_without_workspace(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "plan_type": "pro",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 5 * 60 * 60,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_unknown_personal_upgrade", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "unknown"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert usage_repo.entries != []
    assert account.plan_type == "pro"
    assert account.workspace_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("payload_plan_type", ["free", "mystery"])
async def test_usage_refresh_skips_unknown_plan_degrade_without_workspace(
    monkeypatch,
    payload_plan_type: str,
) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "plan_type": payload_plan_type,
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 5 * 60 * 60,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_unknown_personal_degrade", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "unknown"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    assert usage_repo.entries == []
    assert accounts_repo.metadata_updates == []
    assert account.plan_type == "unknown"
    assert account.workspace_id is None


async def _pending_observations(account_id: str) -> int | None:
    """Pending workspace-less downgrade observations for ``account_id``.

    Reads through the observation-store abstraction the guard itself uses, so the
    assertions stay valid whether the active store is the in-memory one installed
    for unit tests or the database-backed default.
    """
    store = usage_updater_module._plan_downgrade_observation_store()
    record = await store.get(account_id)
    return None if record is None else record.observations


def _free_downgrade_payload_factory(plan_types: list[str]):
    """Return a stub fetch_usage that walks ``plan_types`` one call at a time."""
    calls = {"index": 0}

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        index = min(calls["index"], len(plan_types) - 1)
        calls["index"] += 1
        return UsagePayload.model_validate(
            {
                "plan_type": plan_types[index],
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 5 * 60 * 60,
                    },
                },
            }
        )

    return stub_fetch_usage


@pytest.mark.asyncio
async def test_usage_refresh_confirms_free_downgrade_without_workspace_on_second_observation(
    monkeypatch,
) -> None:
    """Regression for #1456: an expired paid subscription on a workspace-less
    account must converge to ``free`` once a second consecutive refresh agrees,
    instead of being discarded forever as an identity mismatch."""

    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory(["free", "free"]),
    )

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_personal_expired", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "plus"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.refresh_accounts([account], latest_usage={})

    # First observation is recorded but never mutates the stored entitlement.
    assert usage_repo.entries == []
    assert account.plan_type == "plus"

    await updater.refresh_accounts([account], latest_usage={})

    # The confirming observation persists the downgrade and writes the sample.
    assert usage_repo.entries != []
    assert account.plan_type == "free"
    assert account.workspace_id is None


@pytest.mark.asyncio
async def test_usage_refresh_paid_payload_clears_pending_free_downgrade(monkeypatch) -> None:
    """A transient ``free`` blip must not accumulate toward a downgrade once the
    account reports a recognized paid plan again."""

    fetch = _free_downgrade_payload_factory(["free", "plus", "free"])
    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", fetch)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_personal_blip", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "plus"
    accounts_repo.accounts_by_id[account.id] = account

    # Force refresh, not the scheduled path: a scheduled refresh skips accounts
    # whose usage is still fresh, so the third payload would never be fetched and
    # the trailing observation would go unexercised.
    await updater.force_refresh(account)
    assert await _pending_observations(account.id) == 1
    assert account.plan_type == "plus"

    await updater.force_refresh(account)
    # The recognized paid payload must discard the pending downgrade outright.
    assert await _pending_observations(account.id) is None
    assert account.plan_type == "plus"

    await updater.force_refresh(account)
    # Back to a single unconfirmed observation, so no downgrade is applied.
    assert await _pending_observations(account.id) == 1
    assert account.plan_type == "plus"


@pytest.mark.asyncio
async def test_usage_refresh_never_confirms_unrecognized_plan_without_workspace(monkeypatch) -> None:
    """Confirmation applies to ``free`` only: an unrecognized plan value stays
    rejected no matter how many times it repeats."""

    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory(["mystery", "mystery", "mystery"]),
    )

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_personal_mystery", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "business"
    accounts_repo.accounts_by_id[account.id] = account

    for _ in range(3):
        await updater.refresh_accounts([account], latest_usage={})

    assert usage_repo.entries == []
    assert accounts_repo.metadata_updates == []
    assert account.plan_type == "business"


@pytest.mark.asyncio
async def test_usage_refresh_free_downgrade_confirmation_is_per_account(monkeypatch) -> None:
    """One ``free`` observation on two different accounts must not combine into
    a confirmation for either of them."""

    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory(["free"]),
    )

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    first = _make_account("acc_personal_first", "upstream_user", email="first@example.com")
    first.workspace_id = None
    first.plan_type = "plus"
    second = _make_account("acc_personal_second", "upstream_other", email="second@example.com")
    second.workspace_id = None
    second.plan_type = "plus"
    accounts_repo.accounts_by_id[first.id] = first
    accounts_repo.accounts_by_id[second.id] = second

    await updater.refresh_accounts([first, second], latest_usage={})

    assert first.plan_type == "plus"
    assert second.plan_type == "plus"


@pytest.mark.asyncio
async def test_shared_test_isolation_clears_pending_downgrade_state() -> None:
    """The shared `_reset_global_state` helper must clear pending-downgrade state.

    The fallback store is process-global, so without this a suite that leaves an
    observation behind would hand the next test a head start toward a downgrade.
    Only this module's own autouse fixture used to clear it, which left every
    other suite (notably the Force probe integration tests) exposed. Asserting it
    here keeps the shared reset from being silently dropped.
    """
    from tests.conftest import _reset_global_state

    fallback = usage_updater_module._FALLBACK_PLAN_DOWNGRADE_OBSERVATIONS
    await fallback.record(
        "leaked_account",
        observations=1,
        credential_fingerprint="deadbeef",
        observed_plan_type="free",
    )
    try:
        _reset_global_state()
        assert await fallback.get("leaked_account") is None
    finally:
        fallback.clear_all()


@pytest.mark.asyncio
async def test_free_downgrade_reset_only_clears_the_reporting_account(monkeypatch) -> None:
    """Clearing one account's pending downgrade must not discard another's.

    Two accounts each hold a pending observation; only the one that reports a
    recognized paid plan may be reset, so the other still confirms on its own
    next ``free`` observation."""

    plans_by_account: dict[str, list[str]] = {
        "acc_reset_self": ["free", "plus"],
        "acc_reset_other": ["free", "free"],
    }
    calls: dict[str, int] = {}

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token
        key = str(account_id)
        index = min(calls.get(key, 0), len(plans_by_account[key]) - 1)
        calls[key] = index + 1
        return UsagePayload.model_validate(
            {
                "plan_type": plans_by_account[key][index],
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 5 * 60 * 60,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    resetting = _make_account("acc_reset_self", "acc_reset_self", email="self@example.com")
    resetting.workspace_id = None
    resetting.plan_type = "plus"
    other = _make_account("acc_reset_other", "acc_reset_other", email="other@example.com")
    other.workspace_id = None
    other.plan_type = "plus"
    accounts_repo.accounts_by_id[resetting.id] = resetting
    accounts_repo.accounts_by_id[other.id] = other

    # Both accounts record one pending free observation.
    await updater.force_refresh(resetting)
    await updater.force_refresh(other)
    assert await _pending_observations(resetting.id) == 1
    assert await _pending_observations(other.id) == 1

    # A paid payload for the first account must clear only its own entry.
    await updater.force_refresh(resetting)
    assert await _pending_observations(resetting.id) is None
    assert await _pending_observations(other.id) == 1

    # The untouched account therefore still confirms on its own second sighting.
    await updater.force_refresh(other)
    assert other.plan_type == "free"
    assert resetting.plan_type == "plus"


@pytest.mark.asyncio
async def test_force_refresh_confirms_free_downgrade_on_second_probe(monkeypatch) -> None:
    """Force probe shares the confirmation path: two probes reporting ``free``
    persist the downgrade without reauthentication."""

    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory(["free", "free"]),
    )

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_personal_force_probe", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "pro"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.force_refresh(account)
    assert account.plan_type == "pro"

    await updater.force_refresh(account)
    assert account.plan_type == "free"
    # The counter must not leak after a confirmed downgrade, or a later
    # unrelated observation would inherit a head start toward another mutation.
    assert await _pending_observations(account.id) is None


@pytest.mark.asyncio
async def test_force_refresh_confirms_free_downgrade_with_access_token_override(monkeypatch) -> None:
    """The Codex usage-identity path refreshes with an explicit access token
    override. Confirmation must apply there too, otherwise that caller can never
    converge an expired account."""

    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory(["free", "free"]),
    )

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_personal_token_override", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "plus"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.force_refresh(account, access_token_override="override-token")
    assert account.plan_type == "plus"

    await updater.force_refresh(account, access_token_override="override-token")
    assert account.plan_type == "free"


@pytest.mark.asyncio
async def test_free_downgrade_confirms_across_an_intervening_degraded_payload(monkeypatch) -> None:
    """An unrecognized plan value is *absence* of evidence, not evidence that the
    account is still paid, so it must not discard a pending downgrade. Otherwise a
    flapping upstream could block a real expiry from ever converging. Only a
    recognized paid plan resets the pending state."""

    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory(["free", "mystery", "free"]),
    )

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_degraded_between", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "plus"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.force_refresh(account)
    assert await _pending_observations(account.id) == 1

    # The degraded payload neither confirms nor clears the pending observation.
    await updater.force_refresh(account)
    assert account.plan_type == "plus"
    assert await _pending_observations(account.id) == 1

    # The second real free observation therefore still confirms.
    await updater.force_refresh(account)
    assert account.plan_type == "free"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload_plan_type", ["free", " free ", "FREE", "  FrEe\t"])
async def test_free_downgrade_confirmation_normalizes_plan_casing_and_whitespace(
    monkeypatch,
    payload_plan_type: str,
) -> None:
    """Upstream casing/whitespace must not change the outcome: each variant needs
    the same two observations, and none of them may confirm on the first."""

    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory([payload_plan_type, payload_plan_type]),
    )

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_case_variant", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "plus"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.force_refresh(account)
    assert account.plan_type == "plus"

    await updater.force_refresh(account)
    assert account.plan_type == "free"


@pytest.mark.asyncio
async def test_usage_refresh_never_confirms_free_downgrade_for_workspace_bound_account(monkeypatch) -> None:
    """Confirmation is scoped to workspace-less accounts. A workspace-bound seat
    must not be demoted to free by a payload that never names its workspace,
    however many times that payload repeats: the payload cannot establish that it
    describes this account's slot."""

    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory(["free", "free", "free"]),
    )

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_workspace_bound_free", "upstream_user", email="same@example.com")
    account.workspace_id = "ws_team"
    account.plan_type = "business"
    accounts_repo.accounts_by_id[account.id] = account

    for _ in range(3):
        await updater.force_refresh(account)

    assert account.plan_type == "business"
    assert account.workspace_id == "ws_team"
    assert usage_repo.entries == []
    assert accounts_repo.metadata_updates == []


@pytest.mark.asyncio
async def test_usage_refresh_never_confirms_conflicting_workspace_identity(monkeypatch) -> None:
    """A payload reporting another workspace's slot stays rejected regardless of
    repetition; confirmation must not weaken the workspace-conflict guard."""

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        del access_token, account_id
        return UsagePayload.model_validate(
            {
                "plan_type": "free",
                "workspace_id": "ws_other",
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1736208000,
                        "limit_window_seconds": 5 * 60 * 60,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    account = _make_account("acc_workspace_conflict_repeat", "upstream_user", email="same@example.com")
    account.workspace_id = "ws_team"
    account.plan_type = "business"
    accounts_repo.accounts_by_id[account.id] = account

    for _ in range(3):
        await updater.refresh_accounts([account], latest_usage={})

    assert usage_repo.entries == []
    assert accounts_repo.metadata_updates == []
    assert account.plan_type == "business"
    assert account.workspace_id == "ws_team"


def _replica_module() -> Any:
    """Import the updater a second time to stand in for another replica.

    A separate module instance gives the guard its own module globals, so any
    coherence these tests observe comes from the shared observation store rather
    than from either module's memory. Be precise about what that proves: in the
    unit harness the shared store is a single in-process
    ``InMemoryPlanDowngradeObservationStore`` (installed by the autouse conftest
    fixture), so these tests demonstrate that the guard reads and advances one
    shared sequence — the observation-ordering logic — not that the state is
    durable across processes. The durable, database-backed half of the claim is
    exercised in ``tests/integration/test_plan_downgrade_observation_store.py``
    and asserted through the product path in
    ``tests/integration/test_accounts_api_probe.py``.
    """
    import importlib.util

    spec = importlib.util.find_spec("app.modules.usage.updater")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_free_downgrade_evidence_is_shared_across_replicas(monkeypatch) -> None:
    """Two `free` observations split across replicas must still converge.

    Regression for the cross-replica half of the review on #1456: while the
    pending count lived in process memory, each replica stalled at one
    observation and a genuinely expired account never downgraded.
    """

    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory(["free"]),
    )

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    first_replica = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    peer_module = _replica_module()
    monkeypatch.setattr(peer_module, "fetch_usage", _free_downgrade_payload_factory(["free"]))
    second_replica = peer_module.UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    account = _make_account("acc_multi_replica", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "plus"
    accounts_repo.accounts_by_id[account.id] = account

    await first_replica.force_refresh(account)
    assert account.plan_type == "plus"
    assert await _pending_observations(account.id) == 1

    # The confirming observation lands on the OTHER replica.
    await second_replica.force_refresh(account)
    assert account.plan_type == "free"
    assert await _pending_observations(account.id) is None


@pytest.mark.asyncio
async def test_paid_payload_on_another_replica_clears_pending_downgrade(monkeypatch) -> None:
    """Paid evidence seen by any replica must discard the pending downgrade.

    Regression for the other cross-replica failure mode: with process-local
    state, replica A could confirm a downgrade even though replica B had already
    observed the account reporting a paid plan in between.
    """

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    first_replica = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    peer_module = _replica_module()
    second_replica = peer_module.UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    account = _make_account("acc_replica_reset", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "plus"
    accounts_repo.accounts_by_id[account.id] = account

    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory(["free"]),
    )
    await first_replica.force_refresh(account)
    assert await _pending_observations(account.id) == 1

    # The peer replica observes a recognized paid plan, which is positive
    # evidence the account is still paid.
    monkeypatch.setattr(peer_module, "fetch_usage", _free_downgrade_payload_factory(["plus"]))
    await second_replica.force_refresh(account)
    assert await _pending_observations(account.id) is None

    # The first replica's next `free` sighting is therefore observation one
    # again, not a confirmation.
    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory(["free"]),
    )
    await first_replica.force_refresh(account)
    assert account.plan_type == "plus"
    assert await _pending_observations(account.id) == 1


@pytest.mark.asyncio
async def test_token_rotation_between_observations_still_confirms_downgrade(monkeypatch) -> None:
    """Routine token rotation must not restart the confirmation count.

    Refresh tokens rotate on every successful token refresh, so an account whose
    token-refresh cadence interleaves with usage refresh rotates between the two
    required `free` observations as a matter of course. If rotation read as a
    credential replacement, such an account would restart at one forever and the
    #1456 downgrade would be postponed indefinitely. Rotation extends the same
    credential lineage; the second observation must confirm.
    """

    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory(["free", "free"]),
    )

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    account = _make_account("acc_rotated", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "plus"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.force_refresh(account)
    assert await _pending_observations(account.id) == 1
    assert account.plan_type == "plus"

    # Same seat, routinely rotated material: every token ciphertext changes.
    encryptor = TokenEncryptor()
    account.access_token_encrypted = encryptor.encrypt("access-rotated")
    account.refresh_token_encrypted = encryptor.encrypt("refresh-rotated")
    account.id_token_encrypted = encryptor.encrypt("id-rotated")

    await updater.force_refresh(account)
    assert account.plan_type == "free", "rotation must not restart the confirmation count"


@pytest.mark.asyncio
async def test_rebound_seat_identity_restarts_free_downgrade_confirmation(monkeypatch) -> None:
    """Evidence must not carry across a change of the account's seat identity.

    The fingerprint digests the seat identity, so this is the store-level
    defense in depth for any path that rebinds a row to a different upstream
    seat without deleting it. The ordinary replacement events reset pending
    evidence at their own seams and are covered where they live: re-import and
    in-place reauthentication discard evidence in the accounts repository
    transaction (`tests/integration/test_repositories.py`,
    `tests/integration/test_accounts_api_probe.py`), and account deletion drops
    the row through `ondelete="CASCADE"`.
    """

    monkeypatch.setattr(
        "app.modules.usage.updater.fetch_usage",
        _free_downgrade_payload_factory(["free", "free", "free"]),
    )

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    account = _make_account("acc_rebound", "upstream_user", email="same@example.com")
    account.workspace_id = None
    account.plan_type = "plus"
    accounts_repo.accounts_by_id[account.id] = account

    await updater.force_refresh(account)
    assert await _pending_observations(account.id) == 1
    assert account.plan_type == "plus"

    # The same row now reports a different upstream seat.
    account.chatgpt_account_id = "another_upstream_seat"

    await updater.force_refresh(account)
    assert account.plan_type == "plus", "a rebound seat must not inherit pending evidence"
    assert await _pending_observations(account.id) == 1

    # The rebound seat converges on its own second observation.
    await updater.force_refresh(account)
    assert account.plan_type == "free"


class StubAccountsRepository:
    def __init__(self) -> None:
        self.status_updates: list[dict[str, Any]] = []
        self.metadata_updates: list[dict[str, Any]] = []
        self.accounts_by_id: dict[str, Account] = {}
        self.taken_workspace_slots: set[tuple[str, str | None, str]] = set()

    async def get_by_id(self, account_id: str) -> Account | None:
        return self.accounts_by_id.get(account_id)

    async def get_by_id_fresh(self, account_id: str) -> Account | None:
        return self.accounts_by_id.get(account_id)

    async def update_status(
        self,
        account_id: str,
        status: AccountStatus,
        deactivation_reason: str | None = None,
        reset_at: int | None = None,
        blocked_at: int | None = None,
    ) -> bool:
        account = self.accounts_by_id.get(account_id)
        if account is not None:
            account.status = status
            account.deactivation_reason = deactivation_reason
            account.reset_at = reset_at
            account.blocked_at = blocked_at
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

    async def update_status_if_current(
        self,
        account_id: str,
        status: AccountStatus,
        deactivation_reason: str | None = None,
        reset_at: int | None = None,
        blocked_at: int | None = None,
        *,
        expected_status: AccountStatus,
        expected_deactivation_reason: str | None = None,
        expected_reset_at: int | None = None,
        expected_blocked_at: int | None = None,
        expected_refresh_token_encrypted: bytes | None = None,
        expected_usage_snapshot: tuple[datetime, tuple[int, ...]] | None = None,
    ) -> bool:
        account = self.accounts_by_id.get(account_id)
        if (
            account is None
            or account.status != expected_status
            or account.deactivation_reason != expected_deactivation_reason
            or account.reset_at != expected_reset_at
            or account.blocked_at != expected_blocked_at
        ):
            return False
        return await self.update_status(account_id, status, deactivation_reason, reset_at, blocked_at)

    async def rotate_tokens(
        self,
        account_id: str,
        access_token_encrypted: bytes,
        refresh_token_encrypted: bytes,
        id_token_encrypted: bytes,
        last_refresh: datetime,
        *,
        expected_refresh_token_encrypted: bytes,
        plan_type: str | None = None,
        email: str | None = None,
        chatgpt_account_id: str | None = None,
        chatgpt_user_id: str | None = None,
        workspace_id: str | None = None,
        workspace_label: str | None = None,
        seat_type: str | None = None,
    ) -> bool:
        # The usage updater never rotates token material through its accounts
        # repo (that path lives in AuthManager). Present only to satisfy the
        # AccountsRepositoryPort protocol.
        return True

    async def update_account_metadata(self, *args: Any, **kwargs: Any) -> bool:
        account_id = args[0] if args else kwargs.get("account_id")
        if not isinstance(account_id, str):
            return True
        account = self.accounts_by_id.get(account_id)
        if account is not None:
            plan_type = kwargs.get("plan_type")
            email = kwargs.get("email")
            chatgpt_account_id = kwargs.get("chatgpt_account_id")
            workspace_id = kwargs.get("workspace_id")
            workspace_label = kwargs.get("workspace_label")
            seat_type = kwargs.get("seat_type")
            if isinstance(plan_type, str):
                account.plan_type = plan_type
            if isinstance(email, str):
                account.email = email
            if isinstance(chatgpt_account_id, str):
                account.chatgpt_account_id = chatgpt_account_id
            if isinstance(workspace_id, str):
                account.workspace_id = workspace_id
            if isinstance(workspace_label, str):
                account.workspace_label = workspace_label
            if isinstance(seat_type, str):
                account.seat_type = seat_type
        self.metadata_updates.append({"account_id": account_id, **kwargs})
        return True

    async def workspace_slot_taken(
        self,
        *,
        account_id: str,
        email: str,
        chatgpt_account_id: str | None,
        workspace_id: str,
    ) -> bool:
        del account_id
        return (email, chatgpt_account_id, workspace_id) in self.taken_workspace_slots


@pytest.mark.parametrize(
    ("status_code", "error_payload", "expected_message"),
    [
        (402, {"message": "Payment Required"}, "Payment Required"),
        (404, {}, "Usage fetch failed (404)"),
    ],
)
@pytest.mark.asyncio
async def test_usage_updater_keeps_account_active_on_bare_402_or_404(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status_code: int,
    error_payload: dict[str, Any],
    expected_message: str,
) -> None:

    fetch_calls = 0

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        return usage_client_module._usage_payload_or_raise(error_payload, status_code)

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)
    routing_unavailable_calls: list[str] = []
    monkeypatch.setattr(
        usage_updater_module,
        "mark_account_routing_unavailable",
        routing_unavailable_calls.append,
    )

    usage_repo = StubUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    acc = _make_account(
        f"acc_{status_code}",
        f"workspace_{status_code}",
        email=f"status-{status_code}@example.com",
    )
    accounts_repo.accounts_by_id[acc.id] = acc

    with caplog.at_level(logging.WARNING, logger="app.core.clients.usage"):
        refresh_results = [
            await updater.refresh_accounts([acc], latest_usage={}),
            await updater.refresh_accounts([acc], latest_usage={}),
        ]

    assert [result.usage_written for result in refresh_results] == [False, False]
    assert fetch_calls == 2
    assert acc.status == AccountStatus.ACTIVE
    assert accounts_repo.status_updates == []
    assert routing_unavailable_calls == []
    assert expected_message in caplog.text


@pytest.mark.asyncio
async def test_usage_updater_deactivated_workspace_excludes_only_its_record(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return usage_client_module._usage_payload_or_raise(
            {"error": {"code": "deactivated_workspace", "message": "Workspace has been deactivated"}},
            402,
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)
    routing_unavailable_calls: list[str] = []
    monkeypatch.setattr(usage_updater_module, "mark_account_routing_unavailable", routing_unavailable_calls.append)
    unavailable = _make_account("workspace_a", "workspace_a", email="shared@example.test")
    healthy = _make_account("workspace_b", "workspace_b", email="shared@example.test")
    unavailable.chatgpt_user_id = healthy.chatgpt_user_id = "shared_user"
    accounts_repo = StubAccountsRepository()
    accounts_repo.accounts_by_id.update({unavailable.id: unavailable, healthy.id: healthy})
    updater = UsageUpdater(StubUsageRepository(), accounts_repo=accounts_repo)

    result = await updater.refresh_accounts([unavailable], latest_usage={})
    assert result.usage_written is False
    assert result.fetch_succeeded is False
    assert unavailable.status == AccountStatus.DEACTIVATED
    assert unavailable.deactivation_reason == PERMANENT_FAILURE_CODES["deactivated_workspace"]
    assert healthy.status == AccountStatus.ACTIVE
    assert healthy.deactivation_reason is None
    assert routing_unavailable_calls == [unavailable.id]
    assert [update["account_id"] for update in accounts_repo.status_updates] == [unavailable.id]


@pytest.mark.asyncio
async def test_usage_updater_does_not_deactivate_on_403(monkeypatch) -> None:
    from app.core.clients.usage import UsageFetchError

    async def stub_fetch_usage_403(**_: Any) -> UsagePayload:
        raise UsageFetchError(403, "Forbidden")

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage_403)

    usage_repo = StubUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    acc = _make_account("acc_403", "workspace_403", email="forbidden@example.com")
    accounts_repo.accounts_by_id[acc.id] = acc

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(accounts_repo.status_updates) == 0


@pytest.mark.asyncio
async def test_usage_updater_does_not_deactivate_on_transient_4xx(monkeypatch) -> None:
    from app.core.clients.usage import UsageFetchError

    async def stub_fetch_usage_429(**_: Any) -> UsagePayload:
        raise UsageFetchError(429, "Too Many Requests")

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage_429)

    usage_repo = StubUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    acc = _make_account("acc_429", "workspace_429", email="rate@example.com")
    accounts_repo.accounts_by_id[acc.id] = acc

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(accounts_repo.status_updates) == 0


@pytest.mark.asyncio
async def test_usage_updater_does_not_deactivate_on_401(monkeypatch) -> None:
    from app.core.clients.usage import UsageFetchError

    async def stub_fetch_usage_401(**_: Any) -> UsagePayload:
        raise UsageFetchError(401, "Unauthorized")

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage_401)

    usage_repo = StubUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    acc = _make_account("acc_401", "workspace_401", email="auth@example.com")
    accounts_repo.accounts_by_id[acc.id] = acc

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(accounts_repo.status_updates) == 0


@pytest.mark.parametrize(
    ("error_code", "message", "blocks_routing"),
    [
        (
            "token_invalidated",
            "Your authentication token has been invalidated. Please try signing in again.",
            True,
        ),
        (
            "token_revoked",
            "Encountered invalidated oauth token for user, failing request",
            True,
        ),
        (
            "app_session_terminated",
            "Your session has been terminated. Please sign in again.",
            False,
        ),
    ],
)
@pytest.mark.asyncio
async def test_usage_updater_marks_session_failures_as_reauth_required(
    monkeypatch: pytest.MonkeyPatch,
    error_code: str,
    message: str,
    blocks_routing: bool,
) -> None:
    from app.core.clients.usage import UsageFetchError

    async def stub_fetch_usage_401_session_failure(**_: Any) -> UsagePayload:
        raise UsageFetchError(401, message, code=error_code)

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage_401_session_failure)
    routing_unavailable_calls: list[str] = []
    monkeypatch.setattr(
        usage_updater_module,
        "mark_account_routing_unavailable",
        routing_unavailable_calls.append,
    )

    usage_repo = StubUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    acc = _make_account(f"acc_401_{error_code}", f"workspace_{error_code}", email="reauth@example.com")
    accounts_repo.accounts_by_id[acc.id] = acc

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(accounts_repo.status_updates) == 1
    update = accounts_repo.status_updates[0]
    assert update["account_id"] == f"acc_401_{error_code}"
    assert update["status"] == account_status_for_permanent_failure(error_code)
    assert update["deactivation_reason"] == PERMANENT_FAILURE_CODES[error_code]
    assert reauth_reason_blocks_routing(update["deactivation_reason"]) is blocks_routing
    assert routing_unavailable_calls == ([acc.id] if blocks_routing else [])
    assert acc.status == AccountStatus.REAUTH_REQUIRED


@pytest.mark.asyncio
async def test_usage_updater_deactivates_on_401_account_deactivated_code(monkeypatch) -> None:
    from app.core.clients.usage import UsageFetchError

    async def stub_fetch_usage_401_deactivated(**_: Any) -> UsagePayload:
        raise UsageFetchError(
            401,
            "Your OpenAI account has been deactivated, please check your email for more information.",
            code="account_deactivated",
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage_401_deactivated)

    usage_repo = StubUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    acc = _make_account("acc_401_deactivated", "workspace_401_deactivated", email="dead@example.com")
    accounts_repo.accounts_by_id[acc.id] = acc

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(accounts_repo.status_updates) == 1
    update = accounts_repo.status_updates[0]
    assert update["status"] == AccountStatus.DEACTIVATED
    assert update["deactivation_reason"] == PERMANENT_FAILURE_CODES["account_deactivated"]


@pytest.mark.asyncio
async def test_usage_updater_deactivates_on_401_deactivated_message_without_code(monkeypatch) -> None:
    from app.core.clients.usage import UsageFetchError

    async def stub_fetch_usage_401_deactivated_message(**_: Any) -> UsagePayload:
        raise UsageFetchError(
            401,
            "Your OpenAI account has been deactivated, please check your email for more information.",
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage_401_deactivated_message)
    routing_unavailable_calls: list[str] = []
    monkeypatch.setattr(
        usage_updater_module,
        "mark_account_routing_unavailable",
        routing_unavailable_calls.append,
    )

    usage_repo = StubUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    acc = _make_account("acc_401_message", "workspace_401_message", email="message@example.com")
    accounts_repo.accounts_by_id[acc.id] = acc

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(accounts_repo.status_updates) == 1
    assert accounts_repo.status_updates[0]["status"] == AccountStatus.DEACTIVATED
    assert routing_unavailable_calls == [acc.id]


@pytest.mark.asyncio
async def test_usage_updater_retry_keeps_account_active_on_bare_404(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from app.core.clients.usage import UsageFetchError

    fetch_calls = 0

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        if fetch_calls == 1:
            raise UsageFetchError(401, "Unauthorized")
        return usage_client_module._usage_payload_or_raise({}, 404)

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)
    routing_unavailable_calls: list[str] = []
    monkeypatch.setattr(
        usage_updater_module,
        "mark_account_routing_unavailable",
        routing_unavailable_calls.append,
    )

    usage_repo = StubUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    assert updater._auth_manager is not None

    acc = _make_account("acc_retry_404", "workspace_retry_404", email="retry-404@example.com")
    accounts_repo.accounts_by_id[acc.id] = acc
    ensure_fresh = AsyncMock(return_value=acc)
    monkeypatch.setattr(updater._auth_manager, "ensure_fresh", ensure_fresh)

    with caplog.at_level(logging.WARNING, logger="app.core.clients.usage"):
        refreshed = await updater.refresh_accounts([acc], latest_usage={})

    assert refreshed.usage_written is False
    assert fetch_calls == 2
    ensure_fresh.assert_awaited_once_with(acc, force=True)
    assert acc.status == AccountStatus.ACTIVE
    assert accounts_repo.status_updates == []
    assert routing_unavailable_calls == []
    assert "Usage fetch failed (404)" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("http_retries", [False, True])
async def test_successful_401_retry_records_its_own_fetch_start(monkeypatch, http_retries) -> None:
    from app.core.clients.usage import UsageFetchError

    initial_start = datetime(2026, 11, 30, 12)
    retry_start = initial_start + timedelta(seconds=2)
    request_started_at = retry_start + timedelta(seconds=1) if http_retries else None
    now = initial_start
    account = _make_account("acc_retry_timestamp", "workspace_retry_timestamp")
    usage_repo = StubUsageRepository(return_rows=True)
    updater = UsageUpdater(usage_repo, accounts_repo=StubAccountsRepository())
    assert updater._auth_manager is not None
    first = True

    async def fetch(**_kwargs):
        nonlocal first
        if first:
            first = False
            raise UsageFetchError(401, "Unauthorized")
        return usage_client_module._usage_payload_or_raise(
            {"rate_limit": {"primary_window": {"used_percent": 1}}}, 200, request_started_at=request_started_at
        )

    async def refresh_token(*_args, **_kwargs):
        nonlocal now
        now = retry_start
        return account

    persist = AsyncMock(wraps=usage_repo.add_account_snapshot)
    monkeypatch.setattr(usage_repo, "add_account_snapshot", persist)
    monkeypatch.setattr(updater._auth_manager, "ensure_fresh", refresh_token)
    monkeypatch.setattr(usage_updater_module, "utcnow", lambda: now)
    monkeypatch.setattr(usage_updater_module, "fetch_usage", fetch)
    assert await updater.force_refresh(account)
    assert persist.await_args is not None
    assert persist.await_args.kwargs["recorded_at"] == (request_started_at or retry_start)


@pytest.mark.asyncio
async def test_usage_updater_cools_down_repeated_403_failures(monkeypatch) -> None:
    from app.core.clients.usage import UsageFetchError

    fetch_calls = 0

    async def stub_fetch_usage_403(**_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        raise UsageFetchError(403, "Forbidden")

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage_403)

    usage_repo = StubUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    acc = _make_account("acc_403_cooldown", "workspace_403_cooldown", email="forbidden@example.com")
    accounts_repo.accounts_by_id[acc.id] = acc

    await updater.refresh_accounts([acc], latest_usage={})
    await updater.refresh_accounts([acc], latest_usage={})

    assert fetch_calls == 1
    assert len(accounts_repo.status_updates) == 0


@pytest.mark.asyncio
async def test_usage_updater_subset_refresh_does_not_clear_other_account_cooldowns(monkeypatch) -> None:
    from app.core.clients.usage import UsageFetchError

    fetch_calls = 0

    async def stub_fetch_usage(*, account_id: str | None, **_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        if account_id == "workspace_cooled":
            raise UsageFetchError(403, "Forbidden")
        return UsagePayload.model_validate({})

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    cooled = _make_account("acc_cooldown_kept", "workspace_cooled", email="cooled@example.com")
    imported = _make_account("acc_imported", "workspace_imported", email="imported@example.com")
    accounts_repo.accounts_by_id[cooled.id] = cooled
    accounts_repo.accounts_by_id[imported.id] = imported

    await updater.refresh_accounts([cooled], latest_usage={})
    await updater.refresh_accounts([imported], latest_usage={})
    await updater.refresh_accounts([cooled], latest_usage={})

    assert fetch_calls == 2


def test_mark_usage_refresh_auth_cooldown_ignores_non_auth_status(monkeypatch) -> None:
    monkeypatch.setattr(usage_updater_module, "_USAGE_REFRESH_AUTH_FAILURE_COOLDOWN_SECONDS", 300.0)

    usage_updater_module._mark_usage_refresh_auth_cooldown("acc_non_auth", 500)

    assert usage_updater_module._is_usage_refresh_in_cooldown("acc_non_auth") is False


@pytest.mark.asyncio
async def test_usage_updater_does_not_deactivate_on_5xx(monkeypatch) -> None:
    from app.core.clients.usage import UsageFetchError

    async def stub_fetch_usage_500(**_: Any) -> UsagePayload:
        raise UsageFetchError(500, "Internal Server Error")

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage_500)

    usage_repo = StubUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    acc = _make_account("acc_500", "workspace_500", email="server@example.com")
    accounts_repo.accounts_by_id[acc.id] = acc

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(accounts_repo.status_updates) == 0


@pytest.mark.asyncio
async def test_usage_updater_persists_primary_and_secondary_usage(monkeypatch) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        assert access_token
        assert account_id == "workspace_123"
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 12.5,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 300,
                    },
                    "secondary_window": {
                        "used_percent": 55.0,
                        "reset_at": 1735693200,
                        "limit_window_seconds": 60,
                    },
                },
                "credits": {"has_credits": True, "unlimited": False, "balance": "42.5"},
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None)
    acc = _make_account("acc_test", "workspace_123", email="persist@example.com")

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(usage_repo.snapshot_calls) == 1
    snapshot_call = usage_repo.snapshot_calls[0]
    assert snapshot_call.account_id == "acc_test"
    assert [window.window for window in snapshot_call.windows] == ["primary", "secondary"]
    assert len(usage_repo.entries) == 2
    assert {entry.recorded_at for entry in usage_repo.entries} == {snapshot_call.recorded_at}
    by_window = {entry.window: entry for entry in usage_repo.entries}

    primary = by_window["primary"]
    assert primary.account_id == "acc_test"
    assert primary.used_percent == 12.5
    assert primary.reset_at == 1735689600
    assert primary.window_minutes == 5
    assert primary.credits_has is True
    assert primary.credits_unlimited is False
    assert primary.credits_balance == 42.5

    secondary = by_window["secondary"]
    assert secondary.account_id == "acc_test"
    assert secondary.used_percent == 55.0
    assert secondary.reset_at == 1735693200
    assert secondary.window_minutes == 1
    assert secondary.credits_has is None
    assert secondary.credits_unlimited is None
    assert secondary.credits_balance is None


@pytest.mark.asyncio
async def test_forced_usage_refresh_syncs_free_to_plus_upgrade_without_workspace(monkeypatch) -> None:

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate({"plan_type": "plus"})

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    acc = _make_account("acc_plan_sync", "workspace_plan_sync", email="plan@example.com")
    accounts_repo.accounts_by_id[acc.id] = acc
    acc.plan_type = "free"

    usage_written = await updater.force_refresh(acc)

    assert usage_written is False
    assert acc.plan_type == "plus"
    assert accounts_repo.metadata_updates[0]["plan_type"] == "plus"
    assert usage_repo.entries == []


@pytest.mark.asyncio
async def test_usage_updater_computes_reset_at_from_reset_after_seconds(monkeypatch) -> None:

    monkeypatch.setattr("app.modules.usage.updater._now_epoch", lambda: 1000)

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 1.0,
                        "reset_after_seconds": 120,
                        "limit_window_seconds": 60,
                    }
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None)
    acc = _make_account("acc_reset", "workspace_reset", email="reset@example.com")

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(usage_repo.entries) == 1
    entry = usage_repo.entries[0]
    assert entry.window == "primary"
    assert entry.reset_at == 1120


@pytest.mark.asyncio
async def test_usage_updater_refresh_accounts_returns_false_when_rate_limit_missing(monkeypatch) -> None:

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate({})

    monkeypatch.setattr(usage_updater_module, "fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    updater = UsageUpdater(usage_repo, accounts_repo=None)
    acc = _make_account("acc_no_rate", "workspace_no_rate", email="no-rate@example.com")

    refreshed = await updater.refresh_accounts([acc], latest_usage={})

    assert refreshed.usage_written is False
    assert len(usage_repo.entries) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("plan_type", ["plus", "free"])
async def test_usage_updater_persists_unavailable_placeholder_when_rate_limit_missing(monkeypatch, plan_type) -> None:

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate({})

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    updater = UsageUpdater(usage_repo, accounts_repo=None)
    acc = _make_account("acc_no_rate", "workspace_no_rate", email="no-rate@example.com")

    acc.plan_type = plan_type
    acc.usage_limit_enabled = True
    acc.usage_limit_weekly_percent = 90
    for window, minutes in [("primary", 10080 if plan_type == "free" else 300), ("secondary", 10080)]:
        await usage_repo.add_entry(acc.id, 5, window=window, window_minutes=minutes, reset_at=int(time.time()) + 3600)
    refreshed = await updater._refresh_account(acc, usage_account_id=acc.chatgpt_account_id)

    assert refreshed.usage_written is True
    state = evaluate_account_usage_limit(
        acc,
        primary=await usage_repo.latest_entry_for_account(acc.id, window="primary"),
        secondary=await usage_repo.latest_entry_for_account(acc.id, window="secondary"),
        monthly=await usage_repo.latest_entry_for_account(acc.id, window="monthly"),
        refresh_interval_seconds=60,
    )
    assert state is AccountUsageLimitState.DATA_UNAVAILABLE


@pytest.mark.asyncio
async def test_usage_updater_refresh_accounts_returns_false_on_401_retry_failure(monkeypatch) -> None:
    from app.core.clients.usage import UsageFetchError

    async def stub_fetch_usage_401(**_: Any) -> UsagePayload:
        raise UsageFetchError(401, "Unauthorized")

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage_401)

    usage_repo = StubUsageRepository(return_rows=True)
    accounts_repo = StubAccountsRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)
    assert updater._auth_manager is not None

    async def stub_ensure_fresh(account: Account, *, force: bool = False) -> Account:
        raise RefreshError(code="invalid_grant", message="refresh failed", is_permanent=False)

    monkeypatch.setattr(updater._auth_manager, "ensure_fresh", stub_ensure_fresh)

    acc = _make_account("acc_401_retry", "workspace_401_retry", email="auth-retry@example.com")
    accounts_repo.accounts_by_id[acc.id] = acc
    refreshed = await updater.refresh_accounts([acc], latest_usage={})

    assert refreshed.usage_written is False
    assert len(usage_repo.entries) == 0


@pytest.mark.parametrize(
    ("primary_used", "secondary_used"),
    [
        (10.0, None),
        (None, 20.0),
    ],
)
@pytest.mark.asyncio
async def test_usage_updater_refresh_accounts_returns_true_when_any_window_written(
    monkeypatch,
    primary_used: float | None,
    secondary_used: float | None,
) -> None:

    async def stub_fetch_usage(*, access_token: str, account_id: str | None, **_: Any) -> UsagePayload:
        assert access_token
        assert account_id == "workspace_written"
        rate_limit: dict[str, Any] = {}
        if primary_used is not None:
            rate_limit["primary_window"] = {
                "used_percent": primary_used,
                "reset_at": 1735689600,
                "limit_window_seconds": 60,
            }
        if secondary_used is not None:
            rate_limit["secondary_window"] = {
                "used_percent": secondary_used,
                "reset_at": 1735689600,
                "limit_window_seconds": 60,
            }
        return UsagePayload.model_validate({"rate_limit": rate_limit})

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    updater = UsageUpdater(usage_repo, accounts_repo=None)
    acc = _make_account("acc_written", "workspace_written", email="written@example.com")

    refreshed = await updater.refresh_accounts([acc], latest_usage={})

    assert refreshed.usage_written is True
    assert len(usage_repo.entries) == 1


@pytest.mark.asyncio
async def test_usage_updater_refresh_accounts_returns_true_when_partial_write(monkeypatch) -> None:

    async def stub_fetch_usage(*, account_id: str | None, **_: Any) -> UsagePayload:
        if account_id == "workspace_skip":
            return UsagePayload.model_validate({})
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    }
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    updater = UsageUpdater(usage_repo, accounts_repo=None)
    acc_skip = _make_account("acc_skip", "workspace_skip", email="skip@example.com")
    acc_write = _make_account("acc_write", "workspace_write", email="write@example.com")

    refreshed = await updater.refresh_accounts([acc_skip, acc_write], latest_usage={})

    assert refreshed.usage_written is True
    assert len(usage_repo.entries) == 1


@pytest.mark.asyncio
async def test_usage_updater_singleflights_concurrent_refreshes(monkeypatch) -> None:

    fetch_calls = 0
    fetch_started = asyncio.Event()
    release_fetch = asyncio.Event()

    async def stub_fetch_usage(*, account_id: str | None, **_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        assert account_id == "workspace_shared_refresh"
        fetch_started.set()
        await release_fetch.wait()
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    }
                }
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository(return_rows=True)
    updater_a = UsageUpdater(usage_repo, accounts_repo=None)
    updater_b = UsageUpdater(usage_repo, accounts_repo=None)
    acc_a = _make_account("acc_singleflight", "workspace_shared_refresh", email="a@example.com")
    acc_b = _make_account("acc_singleflight", "workspace_shared_refresh", email="b@example.com")

    first = asyncio.create_task(updater_a.refresh_accounts([acc_a], latest_usage={}))
    await fetch_started.wait()
    second = asyncio.create_task(updater_b.refresh_accounts([acc_b], latest_usage={}))
    await asyncio.sleep(0.01)

    assert not second.done()

    release_fetch.set()
    first_refreshed, second_refreshed = await asyncio.gather(first, second)

    assert fetch_calls == 1
    assert first_refreshed.usage_written is True
    assert second_refreshed.usage_written is True
    assert len(usage_repo.entries) == 1


# --- Additional rate limits tests ---


@pytest.mark.asyncio
async def test_additional_rate_limits_written_to_additional_repo(monkeypatch) -> None:
    """Additional rate limits from payload are persisted via additional_usage_repo."""

    monkeypatch.setattr("app.modules.usage.updater._now_epoch", lambda: 2000)

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                },
                "additional_rate_limits": [
                    {
                        "limit_name": "o-pro",
                        "metered_feature": "o_pro",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 50.0,
                                "reset_at": 1735689600,
                                "limit_window_seconds": 300,
                            },
                            "secondary_window": {
                                "used_percent": 75.0,
                                "reset_after_seconds": 120,
                                "limit_window_seconds": 3600,
                            },
                        },
                    }
                ],
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    acc = _make_account("acc_add", "workspace_add", email="add@example.com")

    await updater.refresh_accounts([acc], latest_usage={})

    # Primary usage entry written
    assert len(usage_repo.entries) == 1

    # Two additional entries: primary + secondary window
    assert len(additional_repo.entries) == 2
    by_window = {e.window: e for e in additional_repo.entries}

    primary = by_window["primary"]
    assert primary.account_id == "acc_add"
    assert primary.limit_name == "o-pro"
    assert primary.metered_feature == "o_pro"
    assert primary.used_percent == 50.0
    assert primary.reset_at == 1735689600
    assert primary.window_minutes == 5

    secondary = by_window["secondary"]
    assert secondary.account_id == "acc_add"
    assert secondary.limit_name == "o-pro"
    assert secondary.metered_feature == "o_pro"
    assert secondary.used_percent == 75.0
    assert secondary.reset_at == 2120  # now_epoch(2000) + 120
    assert secondary.window_minutes == 60


@pytest.mark.asyncio
async def test_additional_rate_limits_normalize_known_alias_to_canonical_quota_key(monkeypatch) -> None:

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                },
                "additional_rate_limits": [
                    {
                        "limit_name": "GPT-5.3-Codex-Spark",
                        "metered_feature": "codex_bengalfox",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 12.0,
                                "reset_at": 1735689600,
                                "limit_window_seconds": 300,
                            }
                        },
                    }
                ],
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)

    await updater.refresh_accounts([_make_account("acc_alias", "workspace_alias")], latest_usage={})

    assert len(additional_repo.entries) == 1
    entry = additional_repo.entries[0]
    assert entry.quota_key == "codex_spark"
    assert entry.limit_name == "GPT-5.3-Codex-Spark"
    assert entry.metered_feature == "codex_bengalfox"


@pytest.mark.asyncio
async def test_additional_rate_limits_merge_aliases_before_pruning_quota(monkeypatch) -> None:

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                },
                "additional_rate_limits": [
                    {
                        "limit_name": "GPT-5.3-Codex-Spark",
                        "metered_feature": "codex_bengalfox",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 12.0,
                                "reset_at": 1735689600,
                                "limit_window_seconds": 300,
                            }
                        },
                    },
                    {
                        "limit_name": "codex_other",
                        "metered_feature": "codex_bengalfox",
                        "rate_limit": None,
                    },
                ],
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)

    await updater.refresh_accounts([_make_account("acc_alias_merge", "workspace_alias_merge")], latest_usage={})

    assert len(additional_repo.entries) == 1
    entry = additional_repo.entries[0]
    assert entry.quota_key == "codex_spark"
    assert entry.limit_name == "GPT-5.3-Codex-Spark"
    assert additional_repo.deleted_account_limit_pairs == []


@pytest.mark.asyncio
async def test_additional_rate_limits_merge_windows_across_aliases(monkeypatch) -> None:

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                },
                "additional_rate_limits": [
                    {
                        "limit_name": "GPT-5.3-Codex-Spark",
                        "metered_feature": "codex_bengalfox",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 12.0,
                                "reset_at": 1735689600,
                                "limit_window_seconds": 300,
                            }
                        },
                    },
                    {
                        "limit_name": "codex_other",
                        "metered_feature": "codex_bengalfox",
                        "rate_limit": {
                            "secondary_window": {
                                "used_percent": 33.0,
                                "reset_at": 1735689700,
                                "limit_window_seconds": 1800,
                            }
                        },
                    },
                ],
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)

    await updater.refresh_accounts([_make_account("acc_alias_windows", "workspace_alias_windows")], latest_usage={})

    assert len(additional_repo.entries) == 2
    by_window = {entry.window: entry for entry in additional_repo.entries}
    assert by_window["primary"].quota_key == "codex_spark"
    assert by_window["secondary"].quota_key == "codex_spark"
    assert additional_repo.deleted_account_limit_pairs == []


@pytest.mark.asyncio
async def test_additional_rate_limits_null_writes_nothing(monkeypatch) -> None:
    """When additional_rate_limits is null, no additional entries are written."""

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    acc = _make_account("acc_null", "workspace_null", email="null@example.com")

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(additional_repo.entries) == 0


@pytest.mark.asyncio
async def test_additional_rate_limits_sync_even_when_main_rate_limit_missing(monkeypatch) -> None:

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "additional_rate_limits": [
                    {
                        "limit_name": "o-pro",
                        "metered_feature": "o_pro",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 25.0,
                                "reset_at": 1735689600,
                                "limit_window_seconds": 60,
                            }
                        },
                    }
                ]
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    acc = _make_account("acc_add_only", "workspace_add_only", email="add-only@example.com")

    refreshed = await updater.refresh_accounts([acc], latest_usage={})

    # Additional-only accounts write additional data and mark themselves as fresh
    # to prevent tight re-polling (R6-F1).
    assert refreshed.usage_written is True
    assert usage_repo.entries == []
    assert len(additional_repo.entries) == 1
    assert additional_repo.entries[0].limit_name == "o-pro"


@pytest.mark.asyncio
async def test_additional_only_account_not_repolled_within_interval(monkeypatch) -> None:
    """R6-F1: Additional-only accounts must not cause tight re-polling."""

    call_count = 0

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        nonlocal call_count
        call_count += 1
        return UsagePayload.model_validate(
            {
                "additional_rate_limits": [
                    {
                        "limit_name": "o-pro",
                        "metered_feature": "o_pro",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 25.0,
                                "reset_at": 1735689600,
                                "limit_window_seconds": 60,
                            }
                        },
                    }
                ]
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    acc = _make_account("acc_add_only2", "workspace_add_only2", email="add-only2@example.com")

    # First call fetches usage.
    await updater.refresh_accounts([acc], latest_usage={})
    assert call_count == 1

    # Second call immediately should be skipped due to freshness cache.
    await updater.refresh_accounts([acc], latest_usage={})
    assert call_count == 1


@pytest.mark.asyncio
async def test_additional_rate_limits_empty_list_writes_nothing(monkeypatch) -> None:

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                },
                "additional_rate_limits": [],
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    acc = _make_account("acc_empty", "workspace_empty", email="empty@example.com")

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(additional_repo.entries) == 0
    assert additional_repo.deleted_account_ids == ["acc_empty"]


@pytest.mark.asyncio
async def test_additional_rate_limits_none_does_not_prune_existing_rows(monkeypatch) -> None:

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    acc = _make_account("acc_none_preserve", "workspace_none_preserve", email="preserve@example.com")

    await updater.refresh_accounts([acc], latest_usage={})

    assert additional_repo.deleted_account_ids == []


@pytest.mark.asyncio
async def test_additional_rate_limits_multiple_limits(monkeypatch) -> None:
    """Multiple additional limits produce one entry per limit per window."""

    monkeypatch.setattr("app.modules.usage.updater._now_epoch", lambda: 5000)

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 5.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                },
                "additional_rate_limits": [
                    {
                        "limit_name": "o-pro",
                        "metered_feature": "o_pro",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 30.0,
                                "reset_at": 9999,
                                "limit_window_seconds": 600,
                            },
                        },
                    },
                    {
                        "limit_name": "deep-research",
                        "metered_feature": "deep_research",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 80.0,
                                "reset_at": 8888,
                                "limit_window_seconds": 120,
                            },
                            "secondary_window": {
                                "used_percent": 40.0,
                                "reset_at": 7777,
                                "limit_window_seconds": 1800,
                            },
                        },
                    },
                ],
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    acc = _make_account("acc_multi", "workspace_multi", email="multi@example.com")

    await updater.refresh_accounts([acc], latest_usage={})

    # o-pro: 1 primary; deep-research: 1 primary + 1 secondary = 3 total
    assert len(additional_repo.entries) == 3
    names = [(e.limit_name, e.window) for e in additional_repo.entries]
    assert ("o-pro", "primary") in names
    assert ("deep-research", "primary") in names
    assert ("deep-research", "secondary") in names


@pytest.mark.asyncio
async def test_additional_rate_limits_secondary_none_only_primary(monkeypatch) -> None:
    """When secondary_window is None, only primary entry is written."""

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                },
                "additional_rate_limits": [
                    {
                        "limit_name": "sora",
                        "metered_feature": "sora_video",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 60.0,
                                "reset_at": 4444,
                                "limit_window_seconds": 180,
                            },
                        },
                    }
                ],
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    acc = _make_account("acc_sec_none", "workspace_sec_none", email="sec-none@example.com")

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(additional_repo.entries) == 1
    entry = additional_repo.entries[0]
    assert entry.window == "primary"
    assert entry.limit_name == "sora"
    assert entry.metered_feature == "sora_video"
    assert entry.used_percent == 60.0


@pytest.mark.asyncio
async def test_additional_rate_limits_prune_stale_limit_names(monkeypatch) -> None:

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                },
                "additional_rate_limits": [
                    {
                        "limit_name": "o-pro",
                        "metered_feature": "o_pro",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 25.0,
                                "reset_at": 5555,
                                "limit_window_seconds": 60,
                            },
                        },
                    }
                ],
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    additional_repo.entries.extend(
        [
            AdditionalUsageEntry(
                account_id="acc_prune",
                limit_name="o-pro",
                metered_feature="o_pro",
                window="primary",
                used_percent=10.0,
                reset_at=1111,
                window_minutes=1,
            ),
            AdditionalUsageEntry(
                account_id="acc_prune",
                limit_name="legacy-limit",
                metered_feature="legacy_feature",
                window="primary",
                used_percent=90.0,
                reset_at=2222,
                window_minutes=5,
            ),
        ]
    )
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    acc = _make_account("acc_prune", "workspace_prune", email="prune@example.com")

    await updater.refresh_accounts([acc], latest_usage={})

    assert additional_repo.deleted_account_limit_pairs == [("acc_prune", "legacy_limit")]


@pytest.mark.asyncio
async def test_additional_rate_limits_prune_stale_secondary_window(monkeypatch) -> None:

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                },
                "additional_rate_limits": [
                    {
                        "limit_name": "o-pro",
                        "metered_feature": "o_pro",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 25.0,
                                "reset_at": 5555,
                                "limit_window_seconds": 60,
                            },
                        },
                    }
                ],
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    additional_repo.entries.extend(
        [
            AdditionalUsageEntry(
                account_id="acc_secondary_prune",
                limit_name="o-pro",
                metered_feature="o_pro",
                window="primary",
                used_percent=10.0,
                reset_at=1111,
                window_minutes=1,
            ),
            AdditionalUsageEntry(
                account_id="acc_secondary_prune",
                limit_name="o-pro",
                metered_feature="o_pro",
                window="secondary",
                used_percent=80.0,
                reset_at=2222,
                window_minutes=60,
            ),
        ]
    )
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    acc = _make_account("acc_secondary_prune", "workspace_secondary_prune", email="secondary-prune@example.com")

    await updater.refresh_accounts([acc], latest_usage={})

    assert additional_repo.deleted_account_limit_pairs == []
    assert additional_repo.deleted_account_limit_windows == [("acc_secondary_prune", "o_pro", "secondary")]


@pytest.mark.asyncio
async def test_additional_rate_limits_no_credits_passed(monkeypatch) -> None:
    """Credits data is NOT passed to additional limit entries (no credits_* fields)."""

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": 1735689600,
                        "limit_window_seconds": 60,
                    },
                },
                "credits": {"has_credits": True, "unlimited": False, "balance": "100.0"},
                "additional_rate_limits": [
                    {
                        "limit_name": "o-pro",
                        "metered_feature": "o_pro",
                        "rate_limit": {
                            "primary_window": {
                                "used_percent": 25.0,
                                "reset_at": 5555,
                                "limit_window_seconds": 60,
                            },
                        },
                    }
                ],
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    additional_repo = StubAdditionalUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    acc = _make_account("acc_no_cred", "workspace_no_cred", email="no-cred@example.com")

    await updater.refresh_accounts([acc], latest_usage={})

    # Primary usage entry should have credits
    assert len(usage_repo.entries) == 1
    assert usage_repo.entries[0].credits_has is True

    # Additional entry should NOT have credits fields (not part of the protocol)
    assert len(additional_repo.entries) == 1
    entry = additional_repo.entries[0]
    assert not hasattr(entry, "credits_has")
    assert not hasattr(entry, "credits_unlimited")
    assert not hasattr(entry, "credits_balance")


def test_latest_usage_is_fresh_returns_false_when_reset_at_has_passed() -> None:
    now = datetime(2024, 6, 1, 12, 0, 30)
    reset_epoch = int(datetime(2024, 6, 1, 12, 0, 25, tzinfo=timezone.utc).timestamp())
    entry = UsageHistory(
        id=1,
        account_id="a",
        used_percent=100.0,
        recorded_at=datetime(2024, 6, 1, 12, 0, 20),
        window="primary",
        reset_at=reset_epoch,
        window_minutes=300,
    )

    assert usage_updater_module._latest_usage_is_fresh(entry, now=now, interval_seconds=60) is False


@pytest.mark.asyncio
async def test_refresh_accounts_fetches_when_additional_usage_ages_despite_fresh_main_rows(monkeypatch) -> None:
    from app.core.utils.time import utcnow

    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    fetch_calls = 0

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        return UsagePayload.model_validate({"rate_limit": {}})

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    # Live traffic keeps the main rows fresh...
    await usage_repo.add_entry(
        "acc_gated",
        30.0,
        recorded_at=now - timedelta(seconds=5),
        window="primary",
        reset_at=now_epoch + 300,
        window_minutes=300,
    )
    latest = await usage_repo.latest_entry_for_account("acc_gated", window="primary")
    assert latest is not None

    # ...but the additional (per-model) rows have aged past the interval:
    # only the upstream fetch syncs them, so the fetch must still happen.
    additional_repo = StubAdditionalUsageRepository()
    await additional_repo.add_entry(
        "acc_gated",
        limit_name="codex_other",
        metered_feature="gpt-gated",
        window="primary",
        used_percent=10.0,
        recorded_at=now - timedelta(minutes=10),
    )
    stale_recorded_at = now - timedelta(minutes=10)

    async def aged_latest_recorded_at(account_id: str):
        return stale_recorded_at if account_id == "acc_gated" else None

    monkeypatch.setattr(additional_repo, "latest_recorded_at_for_account", aged_latest_recorded_at)

    acc = _make_account("acc_gated", "workspace_gated", email="gated@example.com")

    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    await updater.refresh_accounts([acc], latest_usage={"acc_gated": latest})

    assert fetch_calls == 1


@pytest.mark.asyncio
async def test_refresh_accounts_fetches_when_no_additional_rows_were_ever_synced(monkeypatch) -> None:
    from app.core.utils.time import utcnow

    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    fetch_calls = 0

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        return UsagePayload.model_validate({"rate_limit": {}})

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    await usage_repo.add_entry(
        "acc_undiscovered",
        30.0,
        recorded_at=now - timedelta(seconds=5),
        window="primary",
        reset_at=now_epoch + 300,
        window_minutes=300,
    )
    latest = await usage_repo.latest_entry_for_account("acc_undiscovered", window="primary")
    assert latest is not None

    # An additional-usage repo is configured but no rows were ever synced:
    # live rows alone must not suppress the discovery fetch.
    additional_repo = StubAdditionalUsageRepository()

    acc = _make_account("acc_undiscovered", "workspace_undiscovered", email="undiscovered@example.com")

    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    await updater.refresh_accounts([acc], latest_usage={"acc_undiscovered": latest})

    assert fetch_calls == 1


@pytest.mark.asyncio
async def test_refresh_accounts_skips_fetch_when_additional_usage_is_fresh(monkeypatch) -> None:
    from app.core.utils.time import utcnow

    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    fetch_calls = 0

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        return UsagePayload.model_validate({"rate_limit": {}})

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    await usage_repo.add_entry(
        "acc_gated_fresh",
        30.0,
        recorded_at=now - timedelta(seconds=5),
        window="primary",
        reset_at=now_epoch + 300,
        window_minutes=300,
    )
    latest = await usage_repo.latest_entry_for_account("acc_gated_fresh", window="primary")
    assert latest is not None

    additional_repo = StubAdditionalUsageRepository()
    await additional_repo.add_entry(
        "acc_gated_fresh",
        limit_name="codex_other",
        metered_feature="gpt-gated",
        window="primary",
        used_percent=10.0,
        recorded_at=now - timedelta(seconds=5),
    )

    acc = _make_account("acc_gated_fresh", "workspace_gated_fresh", email="gated-fresh@example.com")

    updater = UsageUpdater(usage_repo, accounts_repo=None, additional_usage_repo=additional_repo)
    await updater.refresh_accounts([acc], latest_usage={"acc_gated_fresh": latest})

    assert fetch_calls == 0


@pytest.mark.asyncio
async def test_refresh_accounts_skips_fetch_when_newer_sibling_row_supersedes_elapsed_primary(monkeypatch) -> None:
    from app.core.utils.time import utcnow

    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    fetch_calls = 0

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        return UsagePayload.model_validate({"rate_limit": {}})

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    # Upstream stopped reporting the primary window: the primary row keeps
    # its elapsed reset while a later fetch wrote only a secondary row.
    await usage_repo.add_entry(
        "acc_sibling",
        87.0,
        recorded_at=now - timedelta(hours=3),
        window="primary",
        reset_at=now_epoch - 7200,
        window_minutes=300,
    )
    await usage_repo.add_entry(
        "acc_sibling",
        40.0,
        recorded_at=now - timedelta(seconds=10),
        window="secondary",
        reset_at=now_epoch + 5 * 24 * 3600,
        window_minutes=10080,
    )
    latest = await usage_repo.latest_entry_for_account("acc_sibling", window="primary")
    assert latest is not None

    acc = _make_account("acc_sibling", "workspace_sibling", email="sibling@example.com")

    updater = UsageUpdater(usage_repo, accounts_repo=None)
    await updater.refresh_accounts([acc], latest_usage={"acc_sibling": latest})

    assert fetch_calls == 0


@pytest.mark.asyncio
async def test_refresh_accounts_skips_fetch_when_only_fresh_secondary_row_exists(monkeypatch) -> None:
    from app.core.utils.time import utcnow

    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    fetch_calls = 0

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        return UsagePayload.model_validate({"rate_limit": {}})

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    # Upstream omitted the short window from the very first fetch: the
    # account has only a fresh secondary row and no primary row at all.
    await usage_repo.add_entry(
        "acc_secondary_only",
        40.0,
        recorded_at=now - timedelta(seconds=10),
        window="secondary",
        reset_at=now_epoch + 5 * 24 * 3600,
        window_minutes=10080,
    )

    acc = _make_account("acc_secondary_only", "workspace_secondary_only", email="secondary-only@example.com")

    updater = UsageUpdater(usage_repo, accounts_repo=None)
    await updater.refresh_accounts([acc], latest_usage={})

    assert fetch_calls == 0


@pytest.mark.asyncio
async def test_refresh_accounts_ignores_lingering_monthly_rows_for_paid_plans(monkeypatch) -> None:
    from app.core.utils.time import utcnow

    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    fetch_calls = 0

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        return UsagePayload.model_validate({"rate_limit": {}})

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    # A stale primary row plus a lingering monthly row from a former free
    # plan: the monthly row is not applicable to a plus account and must
    # not suppress the refresh.
    await usage_repo.add_entry(
        "acc_upgraded",
        87.0,
        recorded_at=now - timedelta(hours=3),
        window="primary",
        reset_at=now_epoch - 7200,
        window_minutes=300,
    )
    await usage_repo.add_entry(
        "acc_upgraded",
        40.0,
        recorded_at=now - timedelta(seconds=10),
        window="monthly",
        reset_at=now_epoch + 30 * 24 * 3600,
        window_minutes=43200,
    )
    latest = await usage_repo.latest_entry_for_account("acc_upgraded", window="primary")
    assert latest is not None

    acc = _make_account("acc_upgraded", "workspace_upgraded", email="upgraded@example.com")
    acc.plan_type = "plus"

    updater = UsageUpdater(usage_repo, accounts_repo=None)
    await updater.refresh_accounts([acc], latest_usage={"acc_upgraded": latest})

    assert fetch_calls == 1


@pytest.mark.asyncio
async def test_refresh_accounts_still_fetches_when_elapsed_primary_has_no_newer_sibling(monkeypatch) -> None:
    from app.core.utils.time import utcnow

    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    fetch_calls = 0

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        return UsagePayload.model_validate({"rate_limit": {}})

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    # Both rows came from the same fetch (sub-second apart): the elapsed
    # primary reset must still force an upstream fetch.
    await usage_repo.add_entry(
        "acc_same_fetch",
        87.0,
        recorded_at=now - timedelta(seconds=10),
        window="primary",
        reset_at=now_epoch - 5,
        window_minutes=300,
    )
    await usage_repo.add_entry(
        "acc_same_fetch",
        40.0,
        recorded_at=now - timedelta(seconds=9),
        window="secondary",
        reset_at=now_epoch + 5 * 24 * 3600,
        window_minutes=10080,
    )
    latest = await usage_repo.latest_entry_for_account("acc_same_fetch", window="primary")
    assert latest is not None

    acc = _make_account("acc_same_fetch", "workspace_same_fetch", email="same-fetch@example.com")

    updater = UsageUpdater(usage_repo, accounts_repo=None)
    await updater.refresh_accounts([acc], latest_usage={"acc_same_fetch": latest})

    assert fetch_calls == 1


@pytest.mark.asyncio
async def test_refresh_accounts_forces_fetch_after_rate_limit_reset_despite_fresh_usage(monkeypatch) -> None:
    from app.core.utils.time import utcnow

    now_epoch = 1_700_000_000
    monkeypatch.setattr("app.modules.usage.updater.time.time", lambda: now_epoch)

    fetch_calls = 0

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 5.0,
                        "reset_at": now_epoch + 3600,
                        "limit_window_seconds": 3600,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    await usage_repo.add_entry(
        "acc_reset",
        100.0,
        recorded_at=utcnow(),
        window="primary",
        reset_at=now_epoch - 1,
        window_minutes=60,
    )
    latest = await usage_repo.latest_entry_for_account("acc_reset", window="primary")
    assert latest is not None

    acc = _make_account("acc_reset", "workspace_reset", email="reset@example.com")
    acc.status = AccountStatus.RATE_LIMITED
    acc.reset_at = now_epoch - 1

    updater = UsageUpdater(usage_repo, accounts_repo=None)
    await updater.refresh_accounts([acc], latest_usage={"acc_reset": latest})

    assert fetch_calls == 1
    assert usage_repo.entries[-1].used_percent == 5.0


@pytest.mark.asyncio
async def test_refresh_accounts_does_not_repeat_post_reset_rate_limit_probe(monkeypatch) -> None:
    monkeypatch.setattr(usage_updater_module, "USAGE_REFRESH_INTERVAL_SECONDS", 3600)
    from app.core.utils.time import utcnow

    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr("app.modules.usage.updater.time.time", lambda: now_epoch)

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        raise AssertionError("post-reset rate-limit probe should not repeat while usage is fresh")

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    latest = UsageHistory(
        id=1,
        account_id="acc_rate_limited_post_reset",
        used_percent=5.0,
        recorded_at=now,
        window="primary",
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )
    acc = _make_account("acc_rate_limited_post_reset", "workspace_rate_limited_post_reset")
    acc.status = AccountStatus.RATE_LIMITED
    acc.reset_at = now_epoch - 1

    updater = UsageUpdater(StubUsageRepository(), accounts_repo=None)
    await updater.refresh_accounts([acc], latest_usage={acc.id: latest})


@pytest.mark.asyncio
async def test_refresh_accounts_forces_fetch_after_quota_reset_despite_fresh_primary_usage(monkeypatch) -> None:
    from app.core.utils.time import utcnow

    now_epoch = 1_700_000_000
    monkeypatch.setattr("app.modules.usage.updater.time.time", lambda: now_epoch)

    fetch_calls = 0

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        nonlocal fetch_calls
        fetch_calls += 1
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "reset_at": now_epoch + 3600,
                        "limit_window_seconds": 3600,
                    },
                    "secondary_window": {
                        "used_percent": 15.0,
                        "reset_at": now_epoch + 7 * 24 * 3600,
                        "limit_window_seconds": 7 * 24 * 3600,
                    },
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    await usage_repo.add_entry(
        "acc_quota_reset",
        50.0,
        recorded_at=utcnow(),
        window="primary",
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )
    latest = await usage_repo.latest_entry_for_account("acc_quota_reset", window="primary")
    assert latest is not None

    acc = _make_account("acc_quota_reset", "workspace_quota_reset", email="quota-reset@example.com")
    acc.status = AccountStatus.QUOTA_EXCEEDED
    acc.reset_at = now_epoch - 1

    updater = UsageUpdater(usage_repo, accounts_repo=None)
    await updater.refresh_accounts([acc], latest_usage={"acc_quota_reset": latest})

    assert fetch_calls == 1
    assert usage_repo.entries[-2].used_percent == 10.0
    assert usage_repo.entries[-1].used_percent == 15.0


@pytest.mark.asyncio
async def test_refresh_accounts_does_not_repeat_post_reset_quota_probe(monkeypatch) -> None:
    monkeypatch.setattr(usage_updater_module, "USAGE_REFRESH_INTERVAL_SECONDS", 3600)
    from app.core.utils.time import utcnow

    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    monkeypatch.setattr("app.modules.usage.updater.time.time", lambda: now_epoch)

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        raise AssertionError("post-reset quota probe should not repeat while usage is fresh")

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    latest = UsageHistory(
        id=1,
        account_id="acc_quota_post_reset",
        used_percent=10.0,
        recorded_at=now,
        window="primary",
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )
    acc = _make_account("acc_quota_post_reset", "workspace_quota_post_reset")
    acc.status = AccountStatus.QUOTA_EXCEEDED
    acc.reset_at = now_epoch - 1

    updater = UsageUpdater(StubUsageRepository(), accounts_repo=None)
    await updater.refresh_accounts([acc], latest_usage={acc.id: latest})


# ---------------------------------------------------------------------------
# UsageUpdater.request_refresh: request-triggered coalesced background refresh
# ---------------------------------------------------------------------------


def _install_owned_session_row(
    monkeypatch: pytest.MonkeyPatch,
    stored_account: Account | None,
    *,
    lookups: list[str],
) -> None:
    class AccountsRepo:
        async def get_by_id(self, account_id: str):
            lookups.append(account_id)
            if stored_account is not None and account_id == stored_account.id:
                return stored_account
            return None

        async def get_by_id_fresh(self, account_id: str):
            return await self.get_by_id(account_id)

    class AdditionalUsageRepo:
        pass

    monkeypatch.setattr(usage_updater_module, "_USAGE_REFRESH_AUTH_FAILURE_COOLDOWN_SECONDS", 0.0)
    monkeypatch.setattr(usage_updater_module, "BackgroundAccountsRepository", AccountsRepo)
    monkeypatch.setattr(usage_updater_module, "BackgroundUsageRepository", StubUsageRepository)
    monkeypatch.setattr(usage_updater_module, "BackgroundAdditionalUsageRepository", AdditionalUsageRepo)


def test_request_refresh_returns_none_during_auth_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_updater_module, "_USAGE_REFRESH_AUTH_FAILURE_COOLDOWN_SECONDS", 0.0)
    usage_updater_module._usage_refresh_auth_cooldowns["acc_request_cooldown"] = time.monotonic() + 60

    assert UsageUpdater.request_refresh("acc_request_cooldown") is None
    assert "acc_request_cooldown" not in usage_updater_module._usage_request_refresh_deadlines


def test_request_refresh_debounces_repeats_until_window_elapses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_updater_module, "_USAGE_REFRESH_AUTH_FAILURE_COOLDOWN_SECONDS", 0.0)
    account_id = "acc_request_debounce"

    first = UsageUpdater.request_refresh(account_id)
    assert first is not None
    first.close()
    deadline = usage_updater_module._usage_request_refresh_deadlines[account_id]
    assert deadline - time.monotonic() <= usage_updater_module._REQUEST_REFRESH_DEBOUNCE_SECONDS

    assert UsageUpdater.request_refresh(account_id) is None
    assert usage_updater_module._usage_request_refresh_deadlines[account_id] == deadline

    # Elapsed window: the next request refreshes again and re-arms the debounce.
    usage_updater_module._usage_request_refresh_deadlines[account_id] = time.monotonic() - 1
    again = UsageUpdater.request_refresh(account_id)
    assert again is not None
    again.close()
    assert usage_updater_module._usage_request_refresh_deadlines[account_id] > time.monotonic()

    # Test isolation hook resets the debounce alongside the other refresh state.
    usage_updater_module._clear_usage_refresh_state()
    assert usage_updater_module._usage_request_refresh_deadlines == {}
    reset = UsageUpdater.request_refresh(account_id)
    assert reset is not None
    reset.close()


def test_request_refresh_debounce_is_per_account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_updater_module, "_USAGE_REFRESH_AUTH_FAILURE_COOLDOWN_SECONDS", 0.0)

    first = UsageUpdater.request_refresh("acc_request_a")
    other = UsageUpdater.request_refresh("acc_request_b")
    assert first is not None and other is not None
    first.close()
    other.close()


@pytest.mark.asyncio
async def test_request_refresh_storm_yields_single_upstream_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """20 concurrent usage_limit_reached failures on one account fetch upstream once."""
    stored_account = _make_account("acc_request_storm", "workspace_request_storm")
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)
    fetches = 0

    async def fake_refresh_account(
        self: UsageUpdater,
        account: Account,
        *,
        usage_account_id: str | None,
        access_token_override: str | None = None,
    ) -> usage_updater_module.AccountRefreshResult:
        nonlocal fetches
        fetches += 1
        await asyncio.sleep(0)
        return usage_updater_module.AccountRefreshResult(usage_written=True)

    monkeypatch.setattr(UsageUpdater, "_refresh_account", fake_refresh_account)

    requested = [UsageUpdater.request_refresh(stored_account.id) for _ in range(20)]
    coroutines = [item for item in requested if item is not None]
    assert len(coroutines) == 1

    await asyncio.gather(*coroutines)

    assert fetches == 1
    assert lookups == [stored_account.id]


@pytest.mark.asyncio
async def test_requested_refresh_coalesces_concurrent_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent refresh runs for one account join a single in-flight fetch."""
    stored_account = _make_account("acc_request_coalesce", "workspace_request_coalesce")
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)
    started = asyncio.Event()
    release = asyncio.Event()
    fetches = 0

    async def fake_refresh_account(
        self: UsageUpdater,
        account: Account,
        *,
        usage_account_id: str | None,
        access_token_override: str | None = None,
    ) -> usage_updater_module.AccountRefreshResult:
        nonlocal fetches
        fetches += 1
        started.set()
        await release.wait()
        return usage_updater_module.AccountRefreshResult(usage_written=True)

    monkeypatch.setattr(UsageUpdater, "_refresh_account", fake_refresh_account)

    runs = [asyncio.create_task(usage_updater_module._run_requested_refresh(stored_account.id)) for _ in range(20)]
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*runs)

    assert fetches == 1
    assert lookups == [stored_account.id]
    assert usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT._inflight == {}


@pytest.mark.asyncio
async def test_requested_refresh_joins_inflight_scheduler_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """A requested refresh joins the scheduler's in-flight refresh instead of fetching again.

    ``UsageRefreshScheduler`` calls ``refresh_accounts([account], ...)`` with the default
    ``own_singleflight_sessions=False``, so its singleflight key is the bare account id --
    not the owned-session key the request lane runs on.
    """
    stored_account = _make_account("acc_request_join", "workspace_request_join")
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)
    monkeypatch.setattr(
        UsageUpdater,
        "_refresh_account",
        lambda *args, **kwargs: pytest.fail("joined refresh must not start its own fetch"),
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def scheduler_factory() -> usage_updater_module.AccountRefreshResult:
        started.set()
        await release.wait()
        return usage_updater_module.AccountRefreshResult(usage_written=True)

    scheduler_key = usage_updater_module._usage_refresh_singleflight_key(stored_account.id)
    assert scheduler_key == stored_account.id
    scheduler_run = asyncio.create_task(
        usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT.run(scheduler_key, scheduler_factory, join_existing=True)
    )
    await asyncio.wait_for(started.wait(), timeout=1)

    requested = asyncio.create_task(usage_updater_module._run_requested_refresh(stored_account.id))
    await asyncio.sleep(0)
    assert not requested.done()
    assert list(usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT._inflight) == [scheduler_key]

    release.set()
    await asyncio.gather(scheduler_run, requested)

    assert lookups == []
    assert stored_account.id in usage_updater_module._last_successful_refresh
    assert usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT._inflight == {}


@pytest.mark.asyncio
async def test_requested_refresh_joins_inflight_owned_session_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """The rate-limit payload and fleet lanes refresh on the owned-session key; a request joins them too."""
    stored_account = _make_account("acc_request_join_owned", "workspace_request_join_owned")
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)
    monkeypatch.setattr(
        UsageUpdater,
        "_refresh_account",
        lambda *args, **kwargs: pytest.fail("joined refresh must not start its own fetch"),
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def owned_session_factory() -> usage_updater_module.AccountRefreshResult:
        started.set()
        await release.wait()
        return usage_updater_module.AccountRefreshResult(usage_written=True)

    owned_run = asyncio.create_task(
        usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT.run(
            usage_updater_module._usage_refresh_singleflight_key(stored_account.id, own_singleflight_session=True),
            owned_session_factory,
            join_existing=True,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1)

    requested = asyncio.create_task(usage_updater_module._run_requested_refresh(stored_account.id))
    await asyncio.sleep(0)
    assert not requested.done()

    release.set()
    await asyncio.gather(owned_run, requested)

    assert lookups == []
    assert stored_account.id in usage_updater_module._last_successful_refresh


@pytest.mark.asyncio
async def test_requested_refresh_ignores_completed_scheduler_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """A finished scheduler task lingering in the singleflight map is not joined; the request fetches."""
    stored_account = _make_account("acc_request_join_done", "workspace_request_join_done")
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)
    fetches = 0

    async def fake_refresh_account(
        self: UsageUpdater,
        account: Account,
        *,
        usage_account_id: str | None,
        access_token_override: str | None = None,
    ) -> usage_updater_module.AccountRefreshResult:
        nonlocal fetches
        fetches += 1
        return usage_updater_module.AccountRefreshResult(usage_written=True)

    monkeypatch.setattr(UsageUpdater, "_refresh_account", fake_refresh_account)

    async def finished_factory() -> usage_updater_module.AccountRefreshResult:
        return usage_updater_module.AccountRefreshResult(usage_written=False, fetch_succeeded=False)

    done_task = asyncio.create_task(finished_factory())
    await done_task
    usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT._inflight[stored_account.id] = done_task

    await usage_updater_module._run_requested_refresh(stored_account.id)

    assert fetches == 1
    assert lookups == [stored_account.id]


@pytest.mark.asyncio
async def test_requested_refresh_logs_joined_scheduler_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failing scheduler refresh that the request joined is logged and swallowed, not re-fetched."""
    stored_account = _make_account("acc_request_join_fail", "workspace_request_join_fail")
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)
    monkeypatch.setattr(
        UsageUpdater,
        "_refresh_account",
        lambda *args, **kwargs: pytest.fail("joined refresh must not start its own fetch"),
    )
    release = asyncio.Event()

    async def failing_scheduler_factory() -> usage_updater_module.AccountRefreshResult:
        await release.wait()
        raise RuntimeError("upstream usage fetch exploded")

    scheduler_run = asyncio.create_task(
        usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT.run(
            usage_updater_module._usage_refresh_singleflight_key(stored_account.id),
            failing_scheduler_factory,
            join_existing=True,
        )
    )
    await asyncio.sleep(0)
    requested = asyncio.create_task(usage_updater_module._run_requested_refresh(stored_account.id))
    await asyncio.sleep(0)
    release.set()

    with caplog.at_level(logging.WARNING, logger=usage_updater_module.logger.name):
        await requested
    with pytest.raises(RuntimeError):
        await scheduler_run

    assert lookups == []
    assert stored_account.id not in usage_updater_module._last_successful_refresh
    assert any("Requested usage refresh failed" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    ("usage_written", "fetch_succeeded", "expected_invalidations"),
    [
        (True, True, 1),
        (False, True, 0),
        (False, False, 0),
    ],
)
@pytest.mark.asyncio
async def test_requested_refresh_invalidates_selection_cache_only_when_usage_written(
    monkeypatch: pytest.MonkeyPatch,
    usage_written: bool,
    fetch_succeeded: bool,
    expected_invalidations: int,
) -> None:
    """The written >= 100 % row must be visible to the next selection without waiting out the cache TTL."""
    stored_account = _make_account("acc_request_cache", "workspace_request_cache")
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)
    invalidations: list[bool] = []

    class SelectionCache:
        def invalidate(self, *, propagate: bool = True) -> None:
            invalidations.append(propagate)

    monkeypatch.setattr(usage_updater_module, "get_account_selection_cache", SelectionCache)

    async def fake_refresh_account(
        self: UsageUpdater,
        account: Account,
        *,
        usage_account_id: str | None,
        access_token_override: str | None = None,
    ) -> usage_updater_module.AccountRefreshResult:
        return usage_updater_module.AccountRefreshResult(
            usage_written=usage_written,
            fetch_succeeded=fetch_succeeded,
        )

    monkeypatch.setattr(UsageUpdater, "_refresh_account", fake_refresh_account)

    await usage_updater_module._run_requested_refresh(stored_account.id)

    assert invalidations == [True] * expected_invalidations


@pytest.mark.asyncio
async def test_requested_refresh_invalidates_selection_cache_after_joined_scheduler_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scheduler only invalidates at cycle end; a joined per-account write is surfaced immediately."""
    stored_account = _make_account("acc_request_cache_join", "workspace_request_cache_join")
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)
    invalidations = 0

    class SelectionCache:
        def invalidate(self, *, propagate: bool = True) -> None:
            nonlocal invalidations
            invalidations += 1

    monkeypatch.setattr(usage_updater_module, "get_account_selection_cache", SelectionCache)
    release = asyncio.Event()

    async def scheduler_factory() -> usage_updater_module.AccountRefreshResult:
        await release.wait()
        return usage_updater_module.AccountRefreshResult(usage_written=True)

    scheduler_run = asyncio.create_task(
        usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT.run(
            usage_updater_module._usage_refresh_singleflight_key(stored_account.id),
            scheduler_factory,
            join_existing=True,
        )
    )
    await asyncio.sleep(0)
    requested = asyncio.create_task(usage_updater_module._run_requested_refresh(stored_account.id))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(scheduler_run, requested)

    assert lookups == []
    assert invalidations == 1


@pytest.mark.asyncio
async def test_requested_refresh_uses_fresh_row_and_bypasses_freshness(monkeypatch: pytest.MonkeyPatch) -> None:
    caller_account = _make_account("acc_request_fresh", "workspace_request_fresh")
    stored_account = _make_account("acc_request_fresh", "workspace_request_fresh_stored")
    stored_account.status = AccountStatus.RATE_LIMITED
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)
    refreshed: list[tuple[Account, str | None]] = []

    async def fake_refresh_account(
        self: UsageUpdater,
        account: Account,
        *,
        usage_account_id: str | None,
        access_token_override: str | None = None,
    ) -> usage_updater_module.AccountRefreshResult:
        refreshed.append((account, usage_account_id))
        return usage_updater_module.AccountRefreshResult(usage_written=True)

    monkeypatch.setattr(UsageUpdater, "_refresh_account", fake_refresh_account)
    monkeypatch.setattr(
        UsageUpdater,
        "_refresh_account_if_stale",
        lambda *args, **kwargs: pytest.fail("requested refresh must bypass the freshness gate"),
    )
    usage_updater_module._usage_refresh_auth_cooldowns[stored_account.id] = time.monotonic() + 60

    await usage_updater_module._run_requested_refresh(caller_account.id)

    assert lookups == [caller_account.id]
    assert len(refreshed) == 1
    account, usage_account_id = refreshed[0]
    assert account is stored_account
    assert account is not caller_account
    assert usage_account_id == "workspace_request_fresh_stored"
    # The caller's row is never read or written; only the fresh background row is.
    assert caller_account.status == AccountStatus.ACTIVE
    assert stored_account.id in usage_updater_module._last_successful_refresh
    assert stored_account.id not in usage_updater_module._usage_refresh_auth_cooldowns


@pytest.mark.parametrize(
    "stored_status",
    [None, AccountStatus.PAUSED, AccountStatus.REAUTH_REQUIRED, AccountStatus.DEACTIVATED],
)
@pytest.mark.asyncio
async def test_requested_refresh_skips_missing_or_ineligible_rows(
    monkeypatch: pytest.MonkeyPatch,
    stored_status: AccountStatus | None,
) -> None:
    stored_account = None
    if stored_status is not None:
        stored_account = _make_account("acc_request_ineligible", "workspace_request_ineligible")
        stored_account.status = stored_status
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)
    monkeypatch.setattr(
        UsageUpdater,
        "_refresh_account",
        lambda *args, **kwargs: pytest.fail("ineligible rows must not be fetched"),
    )

    await usage_updater_module._run_requested_refresh("acc_request_ineligible")

    assert lookups == ["acc_request_ineligible"]
    assert "acc_request_ineligible" not in usage_updater_module._last_successful_refresh


@pytest.mark.asyncio
async def test_requested_refresh_failed_fetch_does_not_record_success(monkeypatch: pytest.MonkeyPatch) -> None:
    stored_account = _make_account("acc_request_failed_fetch", "workspace_request_failed_fetch")
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)

    async def fake_refresh_account(
        self: UsageUpdater,
        account: Account,
        *,
        usage_account_id: str | None,
        access_token_override: str | None = None,
    ) -> usage_updater_module.AccountRefreshResult:
        return usage_updater_module.AccountRefreshResult(usage_written=False, fetch_succeeded=False)

    monkeypatch.setattr(UsageUpdater, "_refresh_account", fake_refresh_account)
    usage_updater_module._usage_refresh_auth_cooldowns[stored_account.id] = time.monotonic() + 60

    await usage_updater_module._run_requested_refresh(stored_account.id)

    assert stored_account.id not in usage_updater_module._last_successful_refresh
    assert stored_account.id in usage_updater_module._usage_refresh_auth_cooldowns


@pytest.mark.asyncio
async def test_requested_refresh_logs_refresh_exception(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    stored_account = _make_account("acc_request_error", "workspace_request_error")
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)

    async def failing_refresh_account(
        self: UsageUpdater,
        account: Account,
        *,
        usage_account_id: str | None,
        access_token_override: str | None = None,
    ) -> usage_updater_module.AccountRefreshResult:
        raise RuntimeError("usage endpoint exploded")

    monkeypatch.setattr(UsageUpdater, "_refresh_account", failing_refresh_account)

    with caplog.at_level(logging.WARNING, logger=usage_updater_module.logger.name):
        await usage_updater_module._run_requested_refresh(stored_account.id)

    assert any("Requested usage refresh failed" in record.getMessage() for record in caplog.records)
    assert stored_account.id not in usage_updater_module._last_successful_refresh


@pytest.mark.asyncio
async def test_requested_refresh_cancellation_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling the tracked task raises CancelledError out of the refresh; it is never swallowed."""
    stored_account = _make_account("acc_request_cancel", "workspace_request_cancel")
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)
    started = asyncio.Event()
    release = asyncio.Event()
    factory_cancelled = asyncio.Event()

    async def blocking_refresh_account(
        self: UsageUpdater,
        account: Account,
        *,
        usage_account_id: str | None,
        access_token_override: str | None = None,
    ) -> usage_updater_module.AccountRefreshResult:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            factory_cancelled.set()
            raise
        return usage_updater_module.AccountRefreshResult(usage_written=True)

    monkeypatch.setattr(UsageUpdater, "_refresh_account", blocking_refresh_account)

    task = asyncio.create_task(usage_updater_module._run_requested_refresh(stored_account.id))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The waiter is cancelled; the owned singleflight fetch keeps running to completion.
    key = usage_updater_module._usage_refresh_singleflight_key(stored_account.id, own_singleflight_session=True)
    inflight = usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT._inflight[key]
    assert not inflight.done()
    assert not factory_cancelled.is_set()
    release.set()
    await inflight
    assert stored_account.id not in usage_updater_module._last_successful_refresh


@pytest.mark.asyncio
async def test_requested_refresh_registers_owned_lane_before_first_suspension(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bare-lane check and the owned-lane registration are one synchronous step.

    ``_UsageRefreshSingleflight.run`` never awaits while holding its lock, so the
    uncontended ``asyncio.Lock`` fast path registers the factory task before the
    request's first suspension. Nothing can run between ``inflight(bare key)``
    returning ``None`` and the owned-session task appearing in the map, so a
    scheduler refresh cannot slip into that window and leave the request on a
    third lane.
    """
    stored_account = _make_account("acc_request_atomic", "workspace_request_atomic")
    lookups: list[str] = []
    _install_owned_session_row(monkeypatch, stored_account, lookups=lookups)
    release = asyncio.Event()

    async def held_refresh_account(
        self: UsageUpdater,
        account: Account,
        *,
        usage_account_id: str | None,
        access_token_override: str | None = None,
    ) -> usage_updater_module.AccountRefreshResult:
        await release.wait()
        return usage_updater_module.AccountRefreshResult(usage_written=True)

    monkeypatch.setattr(UsageUpdater, "_refresh_account", held_refresh_account)
    owned_key = usage_updater_module._usage_refresh_singleflight_key(stored_account.id, own_singleflight_session=True)

    requested = asyncio.create_task(usage_updater_module._run_requested_refresh(stored_account.id))
    assert usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT.inflight(owned_key) is None

    # Exactly one loop iteration: the request's first step runs to its first suspension.
    await asyncio.sleep(0)
    assert not requested.done()
    assert usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT.inflight(owned_key) is not None
    assert list(usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT._inflight) == [owned_key]

    release.set()
    await requested
    assert lookups == [stored_account.id]
    assert usage_updater_module._USAGE_REFRESH_SINGLEFLIGHT._inflight == {}


@pytest.mark.parametrize("with_reset_credit", [True, False])
@pytest.mark.asyncio
async def test_expired_cooldown_reset_poll_retains_snapshot_fence(
    monkeypatch: pytest.MonkeyPatch,
    with_reset_credit: bool,
) -> None:
    from app.core.usage.models import RateLimitPayload, UsageWindow
    from app.modules.usage.updater import ResetCreditRedemption

    now = int(time.time())
    old_deadline = now - 60
    acc = _make_account("acc_expired_fence", "workspace_expired_fence")
    acc.plan_type = "pro"
    acc.status = AccountStatus.RATE_LIMITED
    acc.reset_at = old_deadline
    acc.blocked_at = now - 3600

    recorded_snapshots: list[tuple[datetime, tuple[int, ...]] | None] = []

    class RecordingAccountsRepository(StubAccountsRepository):
        async def update_status_if_current(
            self,
            account_id: str,
            status: AccountStatus,
            deactivation_reason: str | None = None,
            reset_at: int | None = None,
            blocked_at: int | None = None,
            *,
            expected_status: AccountStatus,
            expected_deactivation_reason: str | None = None,
            expected_reset_at: int | None = None,
            expected_blocked_at: int | None = None,
            expected_refresh_token_encrypted: bytes | None = None,
            expected_usage_snapshot: tuple[datetime, tuple[int, ...]] | None = None,
        ) -> bool:
            recorded_snapshots.append(expected_usage_snapshot)
            return await super().update_status_if_current(
                account_id,
                status,
                deactivation_reason,
                reset_at,
                blocked_at,
                expected_status=expected_status,
                expected_deactivation_reason=expected_deactivation_reason,
                expected_reset_at=expected_reset_at,
                expected_blocked_at=expected_blocked_at,
                expected_refresh_token_encrypted=expected_refresh_token_encrypted,
                expected_usage_snapshot=expected_usage_snapshot,
            )

    accounts_repo = RecordingAccountsRepository()
    accounts_repo.accounts_by_id[acc.id] = acc
    usage_repo = StubUsageRepository(return_rows=True)
    updater = UsageUpdater(usage_repo, accounts_repo=accounts_repo)

    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload(
            plan_type="pro",
            rate_limit=RateLimitPayload(
                primary_window=UsageWindow(
                    used_percent=0.0,
                    reset_at=now + 7 * 24 * 3600,
                    limit_window_seconds=604_800,
                )
            ),
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    redemption = (
        ResetCreditRedemption(
            started_at=float(now - 5),
            baseline_reset_at=(
                UsageHistory(
                    account_id=acc.id,
                    window="primary",
                    used_percent=100.0,
                    reset_at=old_deadline,
                    reset_at_is_absolute=True,
                    window_minutes=10_080,
                ),
            ),
        )
        if with_reset_credit
        else None
    )

    refreshed = await updater.force_refresh(acc, reset_credit_redemption=redemption)

    assert refreshed is True
    assert acc.status == AccountStatus.ACTIVE
    assert len(recorded_snapshots) == 1
    if with_reset_credit:
        assert recorded_snapshots[0] is not None
    else:
        assert recorded_snapshots[0] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("has_credits", "unlimited", "balance_str", "expected_balance"),
    [
        (False, False, "0", 0.0),
        (True, False, "15.5", 15.5),
    ],
)
async def test_secondary_only_poller_snapshot_persists_credit_status(
    monkeypatch,
    has_credits: bool,
    unlimited: bool,
    balance_str: str,
    expected_balance: float,
) -> None:
    async def stub_fetch_usage(**_: Any) -> UsagePayload:
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": None,
                    "secondary_window": {
                        "used_percent": 100.0,
                        "reset_at": 1735693200,
                        "limit_window_seconds": 604800,
                    },
                },
                "credits": {
                    "has_credits": has_credits,
                    "unlimited": unlimited,
                    "balance": balance_str,
                },
            }
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", stub_fetch_usage)

    usage_repo = StubUsageRepository()
    updater = UsageUpdater(usage_repo, accounts_repo=None)
    acc = _make_account("acc_sec_credits", "workspace_sec_credits", email="sec@example.com")

    await updater.refresh_accounts([acc], latest_usage={})

    assert len(usage_repo.entries) == 1
    secondary = usage_repo.entries[0]
    assert secondary.window == "secondary"
    assert secondary.credits_has is has_credits
    assert secondary.credits_unlimited is unlimited
    assert secondary.credits_balance == expected_balance
