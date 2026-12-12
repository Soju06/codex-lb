import asyncio
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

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
