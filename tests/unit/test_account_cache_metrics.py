from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, cast

import pytest
from sqlalchemy import update

import app.modules.proxy.account_cache as account_cache_module
from app.core.metrics import prometheus
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.modules.proxy.account_cache import RoutingAvailabilityCache

pytestmark = pytest.mark.unit


class _FakeStatusGauge:
    def __init__(self) -> None:
        self.values: dict[str, float] = {}

    def labels(self, *, status: str) -> _FakeStatusChild:
        return _FakeStatusChild(self, status)


class _FakeStatusChild:
    def __init__(self, gauge: _FakeStatusGauge, status: str) -> None:
        self._gauge = gauge
        self._status = status

    def set(self, value: float) -> None:
        self._gauge.values[self._status] = value


def _make_account(account_id: str, status: AccountStatus) -> Account:
    return Account(
        id=account_id,
        chatgpt_account_id=f"workspace-{account_id}",
        email=f"{account_id}@example.com",
        plan_type="plus",
        access_token_encrypted=b"access",
        refresh_token_encrypted=b"refresh",
        id_token_encrypted=b"id",
        last_refresh=datetime.now(timezone.utc).replace(tzinfo=None),
        status=status,
        deactivation_reason=None,
    )


async def _insert_accounts(*accounts: tuple[str, AccountStatus]) -> None:
    async with SessionLocal() as session:
        for account_id, status in accounts:
            session.add(_make_account(account_id, status))
        await session.commit()


# The pool from the issue's reproduction: five accounts in four statuses.
_REPRO_POOL = (
    ("acc-active-1", AccountStatus.ACTIVE),
    ("acc-active-2", AccountStatus.ACTIVE),
    ("acc-rate-limited", AccountStatus.RATE_LIMITED),
    ("acc-paused", AccountStatus.PAUSED),
    ("acc-deactivated", AccountStatus.DEACTIVATED),
)


@pytest.fixture
def fake_gauge(monkeypatch: pytest.MonkeyPatch) -> _FakeStatusGauge:
    gauge = _FakeStatusGauge()
    monkeypatch.setattr(account_cache_module, "PROMETHEUS_AVAILABLE", True)
    monkeypatch.setattr(account_cache_module, "accounts_total", gauge)
    return gauge


async def test_refresh_sets_a_count_for_every_status(db_setup, fake_gauge: _FakeStatusGauge) -> None:
    await _insert_accounts(*_REPRO_POOL)

    await RoutingAvailabilityCache().refresh_from_db()

    assert fake_gauge.values == {
        "active": 2,
        "rate_limited": 1,
        "quota_exceeded": 0,
        "paused": 1,
        "reauth_required": 0,
        "deactivated": 1,
    }


async def test_refresh_with_empty_pool_reports_zero_for_every_status(db_setup, fake_gauge: _FakeStatusGauge) -> None:
    await RoutingAvailabilityCache().refresh_from_db()

    assert fake_gauge.values == {status.value: 0 for status in AccountStatus}


async def test_status_that_empties_drops_to_zero_on_next_refresh(db_setup, fake_gauge: _FakeStatusGauge) -> None:
    await _insert_accounts(("acc-1", AccountStatus.ACTIVE), ("acc-2", AccountStatus.PAUSED))
    cache = RoutingAvailabilityCache()
    await cache.refresh_from_db()
    assert fake_gauge.values["paused"] == 1

    async with SessionLocal() as session:
        await session.execute(update(Account).where(Account.id == "acc-2").values(status=AccountStatus.ACTIVE))
        await session.commit()
    await cache.refresh_from_db()

    assert fake_gauge.values["paused"] == 0
    assert fake_gauge.values["active"] == 2


async def test_refresh_without_prometheus_client_still_refreshes(db_setup, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(account_cache_module, "PROMETHEUS_AVAILABLE", False)
    monkeypatch.setattr(account_cache_module, "accounts_total", None)
    await _insert_accounts(("acc-paused", AccountStatus.PAUSED))
    cache = RoutingAvailabilityCache()

    await cache.refresh_from_db()

    assert cache.seeded
    assert cache.is_unavailable("acc-paused")


async def test_refresh_updates_the_scraped_prometheus_gauge(db_setup) -> None:
    """Read the value the /metrics scrape serves, from the real registry (skipped without the extra)."""
    pytest.importorskip("prometheus_client")
    assert prometheus.PROMETHEUS_AVAILABLE and prometheus.accounts_total is not None
    await _insert_accounts(*_REPRO_POOL)

    await RoutingAvailabilityCache().refresh_from_db()

    registry = cast(Any, prometheus.REGISTRY)
    expected = {
        "active": 2.0,
        "rate_limited": 1.0,
        "quota_exceeded": 0.0,
        "paused": 1.0,
        "reauth_required": 0.0,
        "deactivated": 1.0,
    }
    for status, value in expected.items():
        assert registry.get_sample_value("codex_lb_accounts_total", {"status": status}) == value
