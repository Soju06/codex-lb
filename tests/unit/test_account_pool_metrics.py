from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timezone
from importlib import import_module
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

import app.modules.accounts.pool_metrics_scheduler as pool_metrics
import app.modules.proxy.account_cache as account_cache_module
from app.core.balancer import PERMANENT_FAILURE_CODES
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.metrics.prometheus import make_scrape_registry
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.dependencies import _proxy_repo_context
from app.modules.accounts.pool_metrics_scheduler import (
    AccountPoolMetricsScheduler,
    build_account_pool_metrics_scheduler,
    publish_account_pool_metrics,
)
from app.modules.proxy.account_eligibility import account_is_routing_eligible
from app.modules.proxy.load_balancer import LoadBalancer

pytestmark = pytest.mark.unit

_DAY = 86_400
_REFRESH_WARNING = PERMANENT_FAILURE_CODES["refresh_token_expired"]
_ACCESS_TOKEN_REJECTED = PERMANENT_FAILURE_CODES["token_expired"]


def _jwt(expires_at: float) -> str:
    def encode(payload: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()

    return f"{encode({'alg': 'none'})}.{encode({'exp': int(expires_at)})}."


def _account(account_id: str, status: AccountStatus, *, reason: str | None = None, expires_in: float = _DAY) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        chatgpt_account_id=f"workspace-{account_id}",
        email=f"{account_id}@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt(_jwt(time.time() + expires_in)),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=datetime.now(timezone.utc).replace(tzinfo=None),
        status=status,
        deactivation_reason=reason,
    )


async def _insert(*accounts: Account) -> None:
    async with SessionLocal() as session:
        session.add_all(accounts)
        await session.commit()


class _FakeGauge:
    def __init__(self) -> None:
        self.value: float | None = None
        self.children: dict[str, _FakeGauge] = {}

    def labels(self, *, status: str) -> _FakeGauge:
        return self.children.setdefault(status, _FakeGauge())

    def set(self, value: float) -> None:
        self.value = value


@pytest.fixture
def gauges(monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeGauge, _FakeGauge]:
    total, available = _FakeGauge(), _FakeGauge()
    monkeypatch.setattr(account_cache_module, "PROMETHEUS_AVAILABLE", True)
    monkeypatch.setattr(account_cache_module, "accounts_total", total)
    monkeypatch.setattr(pool_metrics, "accounts_available", available)
    return total, available


@pytest.fixture
async def start_scheduler() -> AsyncIterator[Callable[[], Any]]:
    scheduler = AccountPoolMetricsScheduler(interval_seconds=0.01, enabled=True)
    yield scheduler.start
    await scheduler.stop()


async def _wait_until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("status", "reason", "expires_in", "eligible"),
    [
        (AccountStatus.ACTIVE, None, _DAY, True),
        # Only a re-auth warning is judged by expiry; an active account refreshes its token.
        (AccountStatus.ACTIVE, None, -60, True),
        (AccountStatus.ACTIVE, _ACCESS_TOKEN_REJECTED, _DAY, False),
        (AccountStatus.REAUTH_REQUIRED, _REFRESH_WARNING, _DAY, True),
        (AccountStatus.REAUTH_REQUIRED, _REFRESH_WARNING, -60, False),
        (AccountStatus.REAUTH_REQUIRED, _ACCESS_TOKEN_REJECTED, _DAY, False),
        (AccountStatus.RATE_LIMITED, None, _DAY, False),
        (AccountStatus.QUOTA_EXCEEDED, None, _DAY, False),
        (AccountStatus.PAUSED, None, _DAY, False),
        (AccountStatus.DEACTIVATED, None, _DAY, False),
    ],
)
def test_routing_eligibility_uses_status_reason_and_token_expiry(
    status: AccountStatus, reason: str | None, expires_in: float, eligible: bool
) -> None:
    encryptor = TokenEncryptor()
    now = 1_700_000_000.0

    assert (
        account_is_routing_eligible(status, reason, encryptor.encrypt(_jwt(now + expires_in)), encryptor, now=now)
        is eligible
    )


def test_reauth_account_with_unknown_expiry_stays_eligible() -> None:
    assert account_is_routing_eligible(
        AccountStatus.REAUTH_REQUIRED, _REFRESH_WARNING, b"unreadable", TokenEncryptor(), now=time.time()
    )


async def test_empty_pool_publishes_zero(db_setup, gauges: tuple[_FakeGauge, _FakeGauge]) -> None:
    total, available = gauges

    await publish_account_pool_metrics()

    assert available.value == 0
    assert {status: child.value for status, child in total.children.items()} == {s.value: 0 for s in AccountStatus}


async def test_load_balancer_limit_writes_reach_the_gauges_without_a_routing_bump(
    db_setup, gauges: tuple[_FakeGauge, _FakeGauge], start_scheduler: Callable[[], Any]
) -> None:
    total, available = gauges
    await _insert(*(_account(f"acc-{n}", AccountStatus.ACTIVE) for n in range(3)))
    await start_scheduler()
    assert (available.value, total.children["active"].value) == (3, 3)

    async with SessionLocal() as session:
        accounts = {account.id: account for account in (await session.execute(select(Account))).scalars()}
        session.expunge_all()
    balancer = LoadBalancer(_proxy_repo_context)
    await balancer.mark_rate_limit(accounts["acc-1"], {"message": "limited", "resets_in_seconds": _DAY})
    await balancer.mark_quota_exceeded(accounts["acc-2"], {"message": "quota", "resets_in_seconds": _DAY})

    await _wait_until(lambda: available.value == 1)
    assert total.children["active"].value == 1
    assert total.children["rate_limited"].value == 1
    assert total.children["quota_exceeded"].value == 1


async def test_token_expiry_reaches_the_gauge_without_a_write(
    db_setup, gauges: tuple[_FakeGauge, _FakeGauge], start_scheduler: Callable[[], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    total, available = gauges
    await _insert(_account("acc-reauth", AccountStatus.REAUTH_REQUIRED, reason=_REFRESH_WARNING))
    await start_scheduler()
    assert available.value == 1

    expired_now = time.time() + 2 * _DAY
    monkeypatch.setattr(pool_metrics.time, "time", lambda: expired_now)

    await _wait_until(lambda: available.value == 0)
    assert total.children["reauth_required"].value == 1


async def test_failed_update_keeps_last_values_and_the_loop_recovers(
    db_setup, gauges: tuple[_FakeGauge, _FakeGauge], start_scheduler: Callable[[], Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, available = gauges
    await _insert(_account("acc-1", AccountStatus.ACTIVE))
    await start_scheduler()
    failures = 0

    def _fail() -> Any:
        nonlocal failures
        failures += 1
        raise RuntimeError("database unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(pool_metrics, "get_background_session", _fail)
        await _wait_until(lambda: failures >= 2)
        assert available.value == 1

    await _insert(_account("acc-2", AccountStatus.ACTIVE))
    await _wait_until(lambda: available.value == 2)


async def test_failed_availability_count_changes_neither_gauge(
    db_setup, gauges: tuple[_FakeGauge, _FakeGauge], monkeypatch: pytest.MonkeyPatch
) -> None:
    total, available = gauges
    await _insert(_account("acc-1", AccountStatus.ACTIVE))
    await publish_account_pool_metrics()
    await _insert(_account("acc-2", AccountStatus.ACTIVE))

    def _fail() -> Any:
        raise RuntimeError("key file unreadable")

    monkeypatch.setattr(pool_metrics, "TokenEncryptor", _fail)
    with pytest.raises(RuntimeError, match="key file unreadable"):
        await publish_account_pool_metrics()

    assert (available.value, total.children["active"].value) == (1, 1)


@pytest.mark.parametrize(
    ("metrics_enabled", "client_installed"), [(False, True), (True, False)], ids=["metrics-off", "no-client"]
)
async def test_publisher_does_not_run_when_metrics_are_not_served(
    monkeypatch: pytest.MonkeyPatch, metrics_enabled: bool, client_installed: bool
) -> None:
    monkeypatch.setattr(
        pool_metrics, "get_settings", lambda: get_settings().model_copy(update={"metrics_enabled": metrics_enabled})
    )
    monkeypatch.setattr(pool_metrics, "PROMETHEUS_AVAILABLE", client_installed)
    monkeypatch.setattr(pool_metrics, "get_background_session", lambda: pytest.fail("accounts were read"))
    scheduler = build_account_pool_metrics_scheduler()

    await scheduler.start()
    await scheduler.stop()

    assert not scheduler.enabled


async def test_metrics_scrape_reports_the_pool(db_setup) -> None:
    """Scrape the ASGI app the metrics port serves (skipped without the ``metrics`` extra)."""
    pytest.importorskip("prometheus_client")
    metrics_app = getattr(import_module("prometheus_client"), "make_asgi_app")(registry=make_scrape_registry())

    async def scrape() -> list[str]:
        async with AsyncClient(transport=ASGITransport(app=metrics_app), base_url="http://metrics") as client:
            response = await client.get("/metrics")
        assert response.status_code == 200
        return response.text.splitlines()

    await publish_account_pool_metrics()
    assert "codex_lb_accounts_available 0.0" in await scrape()

    await _insert(
        _account("active", AccountStatus.ACTIVE),
        _account("limited", AccountStatus.RATE_LIMITED),
        _account("reauth-valid", AccountStatus.REAUTH_REQUIRED, reason=_REFRESH_WARNING),
        _account("reauth-expired", AccountStatus.REAUTH_REQUIRED, reason=_REFRESH_WARNING, expires_in=-60),
        _account("reauth-rejected", AccountStatus.REAUTH_REQUIRED, reason=_ACCESS_TOKEN_REJECTED),
    )
    await publish_account_pool_metrics()

    lines = await scrape()
    assert "codex_lb_accounts_available 2.0" in lines
    assert 'codex_lb_accounts_total{status="reauth_required"} 3.0' in lines
