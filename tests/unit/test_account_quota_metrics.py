from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import datetime, timezone

import pytest
from sqlalchemy import update

import app.modules.accounts.pool_metrics_scheduler as pool_metrics
import app.modules.accounts.quota_metrics as quota_metrics
from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.modules.accounts.pool_metrics_scheduler import AccountPoolMetricsScheduler
from app.modules.accounts.quota_metrics import publish_account_quota_metrics
from app.modules.usage.repository import UsageRepository

pytestmark = pytest.mark.unit

_HOUR = 3_600


class _FakeGauge:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], float] = {}

    def labels(self, *, account_id: str, window: str) -> _FakeChild:
        return _FakeChild(self, (account_id, window))

    def remove(self, account_id: str, window: str) -> None:
        del self.values[(account_id, window)]


class _FakeChild:
    def __init__(self, gauge: _FakeGauge, key: tuple[str, str]) -> None:
        self._gauge = gauge
        self._key = key

    def set(self, value: float) -> None:
        self._gauge.values[self._key] = value


@pytest.fixture
def gauges(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[_FakeGauge, _FakeGauge]]:
    remaining, resets = _FakeGauge(), _FakeGauge()
    monkeypatch.setattr(quota_metrics, "account_quota_remaining_percent", remaining)
    monkeypatch.setattr(quota_metrics, "account_quota_reset_timestamp_seconds", resets)
    monkeypatch.setattr(quota_metrics, "_published_remaining", set())
    monkeypatch.setattr(quota_metrics, "_published_resets", set())
    yield remaining, resets


async def _add_account(account_id: str, *, status: AccountStatus = AccountStatus.ACTIVE, plan: str = "plus") -> None:
    encryptor = TokenEncryptor()
    async with SessionLocal() as session:
        session.add(
            Account(
                id=account_id,
                chatgpt_account_id=f"workspace-{account_id}",
                email=f"{account_id}@example.com",
                plan_type=plan,
                access_token_encrypted=encryptor.encrypt("access"),
                refresh_token_encrypted=encryptor.encrypt("refresh"),
                id_token_encrypted=encryptor.encrypt("id"),
                last_refresh=datetime.now(timezone.utc).replace(tzinfo=None),
                status=status,
            )
        )
        await session.commit()


async def _add_usage(account_id: str, window: str, used: float, *, minutes: int, reset_at: int) -> None:
    async with SessionLocal() as session:
        await UsageRepository(session).add_entry(
            account_id, used, window=window, window_minutes=minutes, reset_at=reset_at, recorded_at=utcnow()
        )


async def test_reports_remaining_percent_and_reset_time_per_window(
    db_setup, gauges: tuple[_FakeGauge, _FakeGauge]
) -> None:
    remaining, resets = gauges
    now = int(time.time())
    await _add_account("acc")
    await _add_usage("acc", "primary", 30.0, minutes=300, reset_at=now + _HOUR)
    await _add_usage("acc", "secondary", 85.0, minutes=10_080, reset_at=now + 48 * _HOUR)

    await publish_account_quota_metrics()

    assert remaining.values == {("acc", "primary"): 70.0, ("acc", "secondary"): 15.0}
    assert resets.values == {("acc", "primary"): now + _HOUR, ("acc", "secondary"): now + 48 * _HOUR}


async def test_weekly_only_plan_reports_its_window_as_secondary(
    db_setup, gauges: tuple[_FakeGauge, _FakeGauge]
) -> None:
    remaining, _ = gauges
    await _add_account("acc")
    await _add_usage("acc", "primary", 40.0, minutes=10_080, reset_at=int(time.time()) + _HOUR)

    await publish_account_quota_metrics()

    assert remaining.values == {("acc", "secondary"): 60.0}


async def test_elapsed_windows_have_no_series(db_setup, gauges: tuple[_FakeGauge, _FakeGauge]) -> None:
    remaining, resets = gauges
    await _add_account("acc")
    await _add_usage("acc", "primary", 100.0, minutes=300, reset_at=int(time.time()) - 60)
    await _add_usage("acc", "secondary", 100.0, minutes=10_080, reset_at=int(time.time()) - 60)

    await publish_account_quota_metrics()

    assert remaining.values == {}
    assert resets.values == {}


async def test_series_disappear_when_an_account_is_no_longer_refreshed(
    db_setup, gauges: tuple[_FakeGauge, _FakeGauge]
) -> None:
    remaining, resets = gauges
    await _add_account("acc")
    await _add_usage("acc", "primary", 30.0, minutes=300, reset_at=int(time.time()) + _HOUR)
    await publish_account_quota_metrics()
    assert remaining.values and resets.values

    async with SessionLocal() as session:
        await session.execute(update(Account).values(status=AccountStatus.PAUSED))
        await session.commit()
    await publish_account_quota_metrics()

    assert remaining.values == {}
    assert resets.values == {}


async def test_account_without_usage_has_no_series(db_setup, gauges: tuple[_FakeGauge, _FakeGauge]) -> None:
    await _add_account("acc")

    await publish_account_quota_metrics()

    assert gauges[0].values == {}


async def test_quota_update_runs_when_the_pool_update_fails(
    db_setup, gauges: tuple[_FakeGauge, _FakeGauge], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fail() -> None:
        raise RuntimeError("pool update failed")

    monkeypatch.setattr(pool_metrics, "publish_account_pool_metrics", _fail)
    await _add_account("acc")
    await _add_usage("acc", "primary", 30.0, minutes=300, reset_at=int(time.time()) + _HOUR)
    scheduler = AccountPoolMetricsScheduler(interval_seconds=60, enabled=True)

    await scheduler.start()
    await scheduler.stop()

    assert gauges[0].values == {("acc", "primary"): 70.0}
