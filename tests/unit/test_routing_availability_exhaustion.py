"""Unit tests for the far-exhaustion rule in RoutingAvailabilityCache.

Covers the distinction the cache now draws: a short cooldown (reset at most
_EXHAUSTED_FAR_RESET_SECONDS away) keeps its warm bridge session, while a far
window reset (or an unknown one) releases it so the next turn re-enters
selection instead of failing until the window resets.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from app.db.models import AccountStatus
from app.modules.proxy.account_cache import (
    _EXHAUSTED_FAR_RESET_SECONDS,
    _routing_availability_cache,
    clear_account_routing_unavailable,
    clear_all_account_routing_unavailable,
    is_account_routing_unavailable,
    mark_account_routing_unavailable,
)

pytestmark = pytest.mark.unit


def _seed_snapshot(rows: dict[str, tuple[AccountStatus, float | None]]) -> None:
    _routing_availability_cache._snapshot = dict(rows)


@pytest.fixture(autouse=True)
def _clean_routing_cache():
    clear_all_account_routing_unavailable()
    yield
    clear_all_account_routing_unavailable()


def test_rate_limited_with_far_reset_is_unavailable() -> None:
    now = time.time()
    _seed_snapshot({"a": (AccountStatus.RATE_LIMITED, now + 3600)})

    assert is_account_routing_unavailable("a") is True


def test_quota_exceeded_with_far_reset_is_unavailable() -> None:
    now = time.time()
    _seed_snapshot({"a": (AccountStatus.QUOTA_EXCEEDED, now + 7200)})

    assert is_account_routing_unavailable("a") is True


def test_exhausted_without_reset_is_unavailable() -> None:
    _seed_snapshot({"a": (AccountStatus.RATE_LIMITED, None)})

    assert is_account_routing_unavailable("a") is True


def test_rate_limited_with_near_reset_stays_reusable() -> None:
    now = time.time()
    _seed_snapshot({"a": (AccountStatus.RATE_LIMITED, now + _EXHAUSTED_FAR_RESET_SECONDS - 5)})

    assert is_account_routing_unavailable("a") is False


def test_quota_exceeded_with_near_reset_stays_reusable() -> None:
    now = time.time()
    _seed_snapshot({"a": (AccountStatus.QUOTA_EXCEEDED, now + 30)})

    assert is_account_routing_unavailable("a") is False


def test_active_account_stays_reusable_with_reset_set() -> None:
    now = time.time()
    _seed_snapshot({"a": (AccountStatus.ACTIVE, now + 3600)})

    assert is_account_routing_unavailable("a") is False


def test_permanent_statuses_stay_unavailable() -> None:
    _seed_snapshot(
        {
            "paused": (AccountStatus.PAUSED, None),
            "deactivated": (AccountStatus.DEACTIVATED, None),
        }
    )

    assert is_account_routing_unavailable("paused") is True
    assert is_account_routing_unavailable("deactivated") is True


def test_missing_account_is_unavailable() -> None:
    _seed_snapshot({})

    assert is_account_routing_unavailable("gone") is True


def test_unseeded_snapshot_keeps_mark_only_semantics() -> None:
    # No snapshot seeded: only local marks decide, exactly as before.
    assert is_account_routing_unavailable("a") is False
    mark_account_routing_unavailable("a")
    assert is_account_routing_unavailable("a") is True


def test_clear_unavailable_restores_reusability() -> None:
    now = time.time()
    _seed_snapshot({"a": (AccountStatus.RATE_LIMITED, now + 3600)})

    assert is_account_routing_unavailable("a") is True
    clear_account_routing_unavailable("a")

    assert is_account_routing_unavailable("a") is False


class _StubResult:
    def __init__(self, rows: list[tuple[str, AccountStatus, float | None]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, AccountStatus, float | None]]:
        return self._rows


class _StubSession:
    def __init__(self, rows: list[tuple[str, AccountStatus, float | None]]) -> None:
        self._rows = rows
        self.executed: list[Any] = []

    async def execute(self, statement: Any) -> _StubResult:
        self.executed.append(statement)
        return _StubResult(self._rows)


@pytest.mark.asyncio
async def test_refresh_drops_mark_on_recovery_and_keeps_it_while_far_exhausted(monkeypatch) -> None:
    import app.modules.proxy.account_cache as account_cache_module

    now = time.time()
    rows = [
        ("recovered", AccountStatus.ACTIVE, None),
        ("still-exhausted", AccountStatus.RATE_LIMITED, now + 3600),
        ("cooldown", AccountStatus.RATE_LIMITED, now + 30),
    ]
    stub = _StubSession(rows)
    factory_calls: list[Any] = []

    def _factory() -> _StubSession:
        factory_calls.append(stub)
        return stub

    async def _close(session: Any) -> None:
        return None

    monkeypatch.setattr(account_cache_module, "SessionLocal", _factory)
    monkeypatch.setattr(account_cache_module, "close_session", _close)

    cache = account_cache_module.RoutingAvailabilityCache(session_factory=_factory)
    cache._local_marks = {"recovered", "still-exhausted", "cooldown", "brand-new"}

    await cache.refresh_from_db()

    # The snapshot carries the reset horizon next to the status.
    assert cache._snapshot is not None
    assert cache._snapshot["still-exhausted"] == (AccountStatus.RATE_LIMITED, rows[1][2])
    # A mark survives while the committed row is still unavailable — including a
    # far window reset — and a brand-new mark is never filtered away.
    assert cache._local_marks == {"still-exhausted", "brand-new"}
    assert cache.is_unavailable("still-exhausted") is True
    assert cache.is_unavailable("cooldown") is False
    assert cache.is_unavailable("recovered") is False
