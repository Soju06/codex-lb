import asyncio
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import app.modules.proxy.account_cache as account_cache_module
from app.db.models import AccountStatus
from app.modules.proxy.account_cache import RoutingAvailabilityCache
from tests.simulation.virtual_time import VirtualClock, VirtualScheduler


@pytest.mark.asyncio
@pytest.mark.parametrize("renew_mark", [False, True], ids=["old-mark-clears", "renewed-mark-survives"])
async def test_refresh_only_clears_the_unavailable_mark_it_observed(monkeypatch, renew_mark: bool) -> None:
    account_id = "account"
    session = Mock(spec=AsyncSession)
    session.in_transaction.return_value = False
    result = Mock()
    result.all.return_value = [(account_id, AccountStatus.ACTIVE)]
    session.execute = AsyncMock(return_value=result)
    cache = RoutingAvailabilityCache(lambda: session)
    monkeypatch.setattr("app.modules.proxy.account_cache.get_cache_invalidation_poller", lambda: None)

    await cache.refresh_from_db()
    cache.mark_unavailable(account_id)
    assert cache.is_unavailable(account_id)

    async def finish_read(_statement):
        if renew_mark:
            cache.mark_unavailable(account_id)
        return result

    session.execute = AsyncMock(side_effect=finish_read)
    await cache.refresh_from_db()
    assert cache.is_unavailable(account_id) is renew_mark

    session.execute = AsyncMock(return_value=result)
    await cache.refresh_from_db()
    assert not cache.is_unavailable(account_id)


@pytest.mark.asyncio
async def test_observe_missing_status_releases_refresh_lock_when_shielded_close_stalls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_id = "account-stalled-close"
    scheduler = VirtualScheduler(VirtualClock())
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    close_completed = asyncio.Event()
    refresh_rows: list[tuple[str, AccountStatus]] = []
    stall_close = False

    class _Session:
        def __init__(self, *, stall_on_close: bool) -> None:
            self._stall_on_close = stall_on_close

        def in_transaction(self) -> bool:
            return False

        def get_bind(self) -> None:
            return None

        async def execute(self, _statement: object) -> object:
            result = Mock()
            result.all.return_value = list(refresh_rows)
            return result

        async def scalar(self, _statement: object) -> AccountStatus:
            return AccountStatus.ACTIVE

        async def close(self) -> None:
            if self._stall_on_close:
                close_started.set()
                await release_close.wait()
                close_completed.set()

    cache = RoutingAvailabilityCache(
        lambda: cast(AsyncSession, _Session(stall_on_close=stall_close)),
        scheduler=scheduler,
    )
    monkeypatch.setattr("app.modules.proxy.account_cache.get_cache_invalidation_poller", lambda: None)

    await cache.refresh_from_db()
    assert cache.is_unavailable(account_id)

    stall_close = True
    observe_task = asyncio.create_task(cache.observe_missing_status(account_id))
    await asyncio.wait_for(close_started.wait(), timeout=1.0)
    stall_close = False
    assert cache._refresh_lock.locked()
    assert len(cache._cleanup_tasks) == 1
    assert not close_completed.is_set()
    assert await cache.drain_cleanup_tasks(timeout_seconds=0.0) is False

    # Advancing past the 1s deadline releases _refresh_lock without waiting for
    # the shielded close_session task to finish, while keeping fail-closed state.
    await scheduler.advance(1.0)
    await asyncio.wait_for(observe_task, timeout=1.0)
    assert not cache._refresh_lock.locked()
    assert cache.is_unavailable(account_id)
    assert cache._snapshot is not None
    assert account_id not in cache._snapshot
    assert not close_completed.is_set()
    assert len(cache._cleanup_tasks) == 1

    # Routing refresh is unblocked immediately even while deferred teardown runs.
    refresh_rows.append((account_id, AccountStatus.ACTIVE))
    await asyncio.wait_for(cache.refresh_from_db(), timeout=1.0)
    assert not cache.is_unavailable(account_id)

    # Unblocking teardown lets the tracked owner finish closing cleanly with no leaked tasks.
    cleanup_task = next(iter(cache._cleanup_tasks))
    release_close.set()
    assert await cache.drain_cleanup_tasks(timeout_seconds=1.0) is True
    await scheduler.drain()
    assert close_completed.is_set()
    assert not cache._cleanup_tasks
    assert not scheduler.owned_tasks
    assert cleanup_task.done() and not cleanup_task.cancelled() and cleanup_task.exception() is None


@pytest.mark.asyncio
async def test_observe_missing_status_tracks_cleanup_when_read_and_close_stall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_id = "account-stalled-read"
    scheduler = VirtualScheduler(VirtualClock())
    read_started = asyncio.Event()
    release_read = asyncio.Event()
    close_started = asyncio.Event()
    release_close = asyncio.Event()
    close_completed = asyncio.Event()
    stall_session = False

    class _Session:
        def __init__(self, *, stall_on_close: bool) -> None:
            self._stall_on_close = stall_on_close

        def in_transaction(self) -> bool:
            return False

        def get_bind(self) -> None:
            return None

        async def execute(self, _statement: object) -> object:
            result = Mock()
            result.all.return_value = []
            return result

        async def scalar(self, _statement: object) -> AccountStatus:
            read_started.set()
            await release_read.wait()
            return AccountStatus.ACTIVE

        async def close(self) -> None:
            if self._stall_on_close:
                close_started.set()
                await release_close.wait()
                close_completed.set()

    cache = RoutingAvailabilityCache(
        lambda: cast(AsyncSession, _Session(stall_on_close=stall_session)),
        scheduler=scheduler,
    )
    monkeypatch.setattr("app.modules.proxy.account_cache.get_cache_invalidation_poller", lambda: None)

    await cache.refresh_from_db()
    stall_session = True
    observe_task = asyncio.create_task(cache.observe_missing_status(account_id))
    await asyncio.wait_for(read_started.wait(), timeout=1.0)
    stall_session = False

    await scheduler.advance(1.0)
    await asyncio.wait_for(observe_task, timeout=1.0)
    await asyncio.wait_for(close_started.wait(), timeout=1.0)
    assert not cache._refresh_lock.locked()
    assert cache.is_unavailable(account_id)
    assert len(cache._cleanup_tasks) == 1
    cleanup_task = next(iter(cache._cleanup_tasks))

    release_close.set()
    assert await cache.drain_cleanup_tasks(timeout_seconds=1.0) is True
    await scheduler.drain()
    assert close_completed.is_set()
    assert not cache._cleanup_tasks
    assert not scheduler.owned_tasks
    assert cleanup_task.done() and not cleanup_task.cancelled() and cleanup_task.exception() is None


class _FakeStatusGauge:
    def __init__(self) -> None:
        self.values: dict[str, float] = {}

    def labels(self, *, status: str) -> "_FakeStatusChild":
        return _FakeStatusChild(self, status)


class _FakeStatusChild:
    def __init__(self, gauge: _FakeStatusGauge, status: str) -> None:
        self._gauge = gauge
        self._status = status

    def set(self, value: float) -> None:
        self._gauge.values[self._status] = value


def _patch_fake_gauge(monkeypatch: pytest.MonkeyPatch) -> _FakeStatusGauge:
    gauge = _FakeStatusGauge()
    monkeypatch.setattr(account_cache_module, "PROMETHEUS_AVAILABLE", True)
    monkeypatch.setattr(account_cache_module, "accounts_total", gauge)
    return gauge


@pytest.mark.asyncio
async def test_observe_missing_status_publishes_account_status_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    gauge = _patch_fake_gauge(monkeypatch)
    monkeypatch.setattr("app.modules.proxy.account_cache.get_cache_invalidation_poller", lambda: None)

    scalar_results: dict[str, AccountStatus | None] = {
        "added-active": AccountStatus.ACTIVE,
        "added-paused": AccountStatus.PAUSED,
        "marked-during-read": AccountStatus.ACTIVE,
    }
    pending_account_id: str | None = None
    mark_on_scalar = False

    class _Session:
        def in_transaction(self) -> bool:
            return False

        def get_bind(self) -> None:
            return None

        async def execute(self, _statement: object) -> object:
            result = Mock()
            result.all.return_value = [("existing-active", AccountStatus.ACTIVE)]
            return result

        async def scalar(self, _statement: object) -> AccountStatus | None:
            assert pending_account_id is not None
            if mark_on_scalar:
                cache.mark_unavailable(pending_account_id)
            return scalar_results[pending_account_id]

        async def close(self) -> None:
            return None

    cache = RoutingAvailabilityCache(lambda: cast(AsyncSession, _Session()))
    await cache.refresh_from_db()
    assert gauge.values["active"] == 1
    assert gauge.values["paused"] == 0

    pending_account_id = "added-active"
    await cache.observe_missing_status("added-active")
    assert not cache.is_unavailable("added-active")
    assert gauge.values["active"] == 2
    assert gauge.values["paused"] == 0

    pending_account_id = "added-paused"
    await cache.observe_missing_status("added-paused")
    assert cache.is_unavailable("added-paused")
    assert gauge.values["active"] == 2
    assert gauge.values["paused"] == 1

    pending_account_id = "marked-during-read"
    mark_on_scalar = True
    await cache.observe_missing_status("marked-during-read")
    assert cache.is_unavailable("marked-during-read")
    assert gauge.values["active"] == 2
    assert gauge.values["paused"] == 1


@pytest.mark.asyncio
async def test_refresh_preserves_local_clear_made_after_refresh_started(monkeypatch: pytest.MonkeyPatch) -> None:
    account_id = "account"
    gauge = _patch_fake_gauge(monkeypatch)
    monkeypatch.setattr("app.modules.proxy.account_cache.get_cache_invalidation_poller", lambda: None)

    clear_during_close = False

    class _Session:
        def in_transaction(self) -> bool:
            return False

        def get_bind(self) -> None:
            return None

        async def execute(self, _statement: object) -> object:
            result = Mock()
            result.all.return_value = [(account_id, AccountStatus.PAUSED)]
            return result

        async def close(self) -> None:
            nonlocal clear_during_close
            if clear_during_close:
                clear_during_close = False
                cache.clear_unavailable(account_id)

    cache = RoutingAvailabilityCache(lambda: cast(AsyncSession, _Session()))
    await cache.refresh_from_db()
    assert cache.is_unavailable(account_id)
    assert gauge.values["paused"] == 1
    assert gauge.values["active"] == 0

    # In-flight refresh reads PAUSED, then local reactivation runs before close finishes.
    clear_during_close = True
    await cache.refresh_from_db()
    assert not cache.is_unavailable(account_id)
    assert cache._snapshot == {account_id: AccountStatus.ACTIVE}
    assert gauge.values["active"] == 1
    assert gauge.values["paused"] == 0

    # A later refresh must still apply a subsequent pause.
    await cache.refresh_from_db()
    assert cache.is_unavailable(account_id)
    assert gauge.values["paused"] == 1
    assert gauge.values["active"] == 0


@pytest.mark.asyncio
async def test_refresh_does_not_preserve_clear_made_before_refresh_started(monkeypatch: pytest.MonkeyPatch) -> None:
    account_id = "account"
    monkeypatch.setattr("app.modules.proxy.account_cache.get_cache_invalidation_poller", lambda: None)
    session = Mock(spec=AsyncSession)
    session.in_transaction.return_value = False
    result = Mock()
    result.all.return_value = [(account_id, AccountStatus.PAUSED)]
    session.execute = AsyncMock(return_value=result)

    cache = RoutingAvailabilityCache(lambda: session)
    await cache.refresh_from_db()
    cache.clear_unavailable(account_id)
    assert not cache.is_unavailable(account_id)

    await cache.refresh_from_db()
    assert cache.is_unavailable(account_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sequence", "expected_unavailable"),
    [("clear_then_mark", True), ("mark_then_clear", False)],
)
async def test_refresh_orders_interleaving_mark_and_clear_during_refresh(
    monkeypatch: pytest.MonkeyPatch,
    sequence: str,
    expected_unavailable: bool,
) -> None:
    account_id = "account"
    monkeypatch.setattr("app.modules.proxy.account_cache.get_cache_invalidation_poller", lambda: None)
    session = Mock(spec=AsyncSession)
    session.in_transaction.return_value = False
    result = Mock()
    result.all.return_value = [(account_id, AccountStatus.PAUSED)]

    async def finish_read(_statement):
        if sequence == "clear_then_mark":
            cache.clear_unavailable(account_id)
            cache.mark_unavailable(account_id)
        else:
            cache.mark_unavailable(account_id)
            cache.clear_unavailable(account_id)
        return result

    session.execute = AsyncMock(side_effect=finish_read)
    cache = RoutingAvailabilityCache(lambda: session)
    await cache.refresh_from_db()
    assert cache.is_unavailable(account_id) is expected_unavailable
