from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.exc import OperationalError

from app.core.crypto import TokenEncryptor
from app.core.upstream_proxy.types import ResolvedProxyEndpoint, ResolvedUpstreamRoute
from app.db.models import Account, AccountStatus, UsageHistory
from app.modules.accounts.repository import AccountsRepository
from app.modules.accounts.service import AccountNotProbableError, AccountsService
from app.modules.usage.updater import AccountRefreshResult

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("cancel_during", ["request", "response_release", "client_close"])
async def test_routed_probe_finishes_cleanup_before_propagating_cancellation(monkeypatch, cancel_during):
    service = _build_service(_make_account())
    entered = asyncio.Event()
    finish_cleanup = asyncio.Event()
    released = []
    closed = []

    async def release_response():
        if cancel_during == "response_release":
            entered.set()
            await finish_cleanup.wait()
        released.append(True)

    async def request(*args, **kwargs):
        if cancel_during == "request":
            entered.set()
            await asyncio.Event().wait()
        return SimpleNamespace(status=200, aclose=release_response)

    async def close_client():
        if cancel_during == "client_close":
            entered.set()
            await finish_cleanup.wait()
        closed.append(True)

    client = SimpleNamespace(request=request, close=close_client)
    monkeypatch.setattr("app.modules.accounts.service.CodexClient", lambda session: client)
    monkeypatch.setattr("app.modules.accounts.service.create_codex_session", lambda: object())
    route = ResolvedUpstreamRoute(
        mode="account_bound",
        pool_id="test-pool",
        endpoint=ResolvedProxyEndpoint(
            id="test-endpoint", scheme="http", host="proxy.example.test", port=8080, username=None, password=None
        ),
    )
    task = asyncio.create_task(
        service._send_probe_request(
            access_token="synthetic-access", chatgpt_account_id="test-workspace", model="gpt-5.4-mini", route=route
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    if cancel_during != "request":
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finish_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)

    assert closed == [True]
    assert released == ([] if cancel_during == "request" else [True])


_ACCOUNT_ID = "acc_test"
_CHATGPT_ACCOUNT_ID = "chatgpt-acc-1"
_PROBE_TOKEN_PLAINTEXT = "test-access-token-not-a-real-secret"


def _make_account(status: AccountStatus = AccountStatus.ACTIVE) -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=_ACCOUNT_ID,
        chatgpt_account_id=_CHATGPT_ACCOUNT_ID,
        email="probe@example.com",
        plan_type="pro",
        access_token_encrypted=encryptor.encrypt(_PROBE_TOKEN_PLAINTEXT),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=datetime(2026, 5, 17),
        status=status,
        deactivation_reason=None,
    )


def _make_usage_row(used_percent: float, *, window: str, account_id: str = _ACCOUNT_ID) -> UsageHistory:
    return UsageHistory(
        account_id=account_id,
        recorded_at=datetime(2026, 5, 17),
        window=window,
        used_percent=used_percent,
        reset_at=1_800_000_000,
        window_minutes=300 if window == "primary" else 10_080,
    )


def _build_service(
    account: Account | None,
    *,
    primary_pct: float | None = None,
    secondary_pct: float | None = None,
    auth_manager: Any | None = None,
) -> AccountsService:
    repo = AsyncMock()
    repo.get_by_id.return_value = account

    usage_repo = AsyncMock()
    primary_entry = _make_usage_row(primary_pct, window="primary") if primary_pct is not None else None
    secondary_entry = _make_usage_row(secondary_pct, window="secondary") if secondary_pct is not None else None

    async def _latest_entry_for_account(requested_account_id: str, *, window: str) -> Any:
        if requested_account_id != _ACCOUNT_ID:
            return None
        return primary_entry if window == "primary" else secondary_entry

    usage_repo.latest_entry_for_account.side_effect = _latest_entry_for_account

    service = AccountsService(repo=repo, usage_repo=usage_repo, auth_manager=auth_manager)
    # Stop the real UsageUpdater from running — the unit test asserts the
    # service-level orchestration, not the refresh internals.
    usage_updater = AsyncMock()
    usage_updater.force_refresh_result = AsyncMock(
        return_value=AccountRefreshResult(usage_written=True, fetch_succeeded=True)
    )
    service._usage_updater = usage_updater
    return service


@pytest.mark.asyncio
async def test_probe_account_returns_none_for_missing_account():
    service = _build_service(account=None)
    result = await service.probe_account("missing")
    assert result is None


@pytest.mark.asyncio
async def test_probe_account_rejects_paused_account():
    account = _make_account(status=AccountStatus.PAUSED)
    service = _build_service(account=account)
    with pytest.raises(AccountNotProbableError):
        await service.probe_account(_ACCOUNT_ID)


@pytest.mark.asyncio
async def test_probe_account_rejects_deactivated_account():
    account = _make_account(status=AccountStatus.DEACTIVATED)
    service = _build_service(account=account)
    with pytest.raises(AccountNotProbableError):
        await service.probe_account(_ACCOUNT_ID)


@pytest.mark.asyncio
async def test_probe_account_allows_reauth_required_account(monkeypatch):
    account = _make_account(status=AccountStatus.REAUTH_REQUIRED)
    service = _build_service(account=account)
    captured_kwargs: dict[str, object] = {}

    async def _fake_probe(**kwargs: object) -> int:
        captured_kwargs.update(kwargs)
        return 200

    monkeypatch.setattr(service, "_send_probe_request", _fake_probe)

    result = await service.probe_account(_ACCOUNT_ID)

    assert result is not None
    assert result.probe_status_code == 200
    assert result.account_status_before == AccountStatus.REAUTH_REQUIRED.value
    assert result.account_status_after == AccountStatus.REAUTH_REQUIRED.value
    assert captured_kwargs["access_token"] == _PROBE_TOKEN_PLAINTEXT


@pytest.mark.asyncio
async def test_probe_account_captures_before_after_snapshot(monkeypatch):
    account = _make_account(status=AccountStatus.RATE_LIMITED)
    service = _build_service(account=account, primary_pct=100.0, secondary_pct=80.0)

    captured_kwargs: dict[str, Any] = {}

    async def _fake_probe(**kwargs):
        captured_kwargs.update(kwargs)
        return 200

    monkeypatch.setattr(service, "_send_probe_request", _fake_probe)

    result = await service.probe_account(_ACCOUNT_ID, model="gpt-5.5-test")

    assert result is not None
    assert result.status == "probed"
    assert result.account_id == _ACCOUNT_ID
    assert result.probe_status_code == 200
    assert result.usage_refresh_ready_for_probe_settlement()
    assert result.primary_used_percent_before == 100.0
    assert result.primary_used_percent_after == 100.0
    assert result.secondary_used_percent_before == 80.0
    assert result.secondary_used_percent_after == 80.0
    assert result.account_status_before == "rate_limited"
    assert result.account_status_after == "rate_limited"

    assert captured_kwargs["access_token"] == _PROBE_TOKEN_PLAINTEXT
    assert captured_kwargs["chatgpt_account_id"] == _CHATGPT_ACCOUNT_ID
    assert captured_kwargs["model"] == "gpt-5.5-test"

    assert service._usage_updater is not None
    force_refresh_mock = service._usage_updater.force_refresh_result
    assert isinstance(force_refresh_mock, AsyncMock)
    force_refresh_mock.assert_awaited_once_with(account)


@pytest.mark.asyncio
async def test_probe_account_reports_failed_usage_refresh(monkeypatch):
    account = _make_account(status=AccountStatus.RATE_LIMITED)
    service = _build_service(account=account, primary_pct=100.0, secondary_pct=80.0)
    assert service._usage_updater is not None
    force_refresh_mock = service._usage_updater.force_refresh_result
    assert isinstance(force_refresh_mock, AsyncMock)
    force_refresh_mock.return_value = AccountRefreshResult(usage_written=False, fetch_succeeded=False)

    async def _fake_probe(**kwargs):
        del kwargs
        return 200

    monkeypatch.setattr(service, "_send_probe_request", _fake_probe)

    result = await service.probe_account(_ACCOUNT_ID)

    assert result is not None
    assert result.probe_status_code == 200
    assert not result.usage_refresh_ready_for_probe_settlement()


@pytest.mark.asyncio
async def test_probe_account_invalidates_selection_cache_after_failed_refresh_attempt(monkeypatch):
    account = _make_account(status=AccountStatus.RATE_LIMITED)
    service = _build_service(account=account, primary_pct=100.0, secondary_pct=80.0)
    assert service._usage_updater is not None
    force_refresh_mock = service._usage_updater.force_refresh_result
    assert isinstance(force_refresh_mock, AsyncMock)
    force_refresh_mock.return_value = AccountRefreshResult(usage_written=False, fetch_succeeded=False)
    cache = SimpleNamespace(invalidate=Mock())
    monkeypatch.setattr("app.modules.accounts.service.get_account_selection_cache", lambda: cache)

    async def _fake_probe(**kwargs):
        del kwargs
        return 200

    monkeypatch.setattr(service, "_send_probe_request", _fake_probe)

    result = await service.probe_account(_ACCOUNT_ID)

    assert result is not None
    assert not result.usage_refresh_ready_for_probe_settlement()
    cache.invalidate.assert_called_once_with()


@pytest.mark.asyncio
async def test_probe_account_refreshes_token_before_sending_probe(monkeypatch):
    stale_account = _make_account(status=AccountStatus.ACTIVE)
    fresh_account = _make_account(status=AccountStatus.ACTIVE)
    encryptor = TokenEncryptor()
    fresh_account.access_token_encrypted = encryptor.encrypt("fresh-access-token")
    auth_manager = SimpleNamespace(ensure_fresh=AsyncMock(return_value=fresh_account))
    service = _build_service(
        account=stale_account,
        primary_pct=95.0,
        secondary_pct=80.0,
        auth_manager=auth_manager,
    )

    captured_kwargs: dict[str, Any] = {}

    async def _fake_probe(**kwargs):
        captured_kwargs.update(kwargs)
        return 200

    monkeypatch.setattr(service, "_send_probe_request", _fake_probe)

    await service.probe_account(_ACCOUNT_ID)

    auth_manager.ensure_fresh.assert_awaited_once_with(stale_account, force=False)
    assert captured_kwargs["access_token"] == "fresh-access-token"


@pytest.mark.asyncio
async def test_probe_rejects_a_different_account_after_token_refresh(monkeypatch):
    refreshed = _make_account()
    refreshed.id = "other-account"
    auth_manager = SimpleNamespace(ensure_fresh=AsyncMock(return_value=refreshed))
    service = _build_service(_make_account(), auth_manager=auth_manager)
    refresh_usage = AsyncMock()
    monkeypatch.setattr(service, "_usage_updater", SimpleNamespace(force_refresh_result=refresh_usage))
    resolve_route = AsyncMock()
    send_probe = AsyncMock(return_value=200)
    monkeypatch.setattr(service, "_resolve_account_route", resolve_route)
    monkeypatch.setattr(service, "_send_probe_request", send_probe)

    with pytest.raises(AccountNotProbableError, match="selected account"):
        await service.probe_account(_ACCOUNT_ID)

    resolve_route.assert_not_awaited()
    send_probe.assert_not_awaited()
    refresh_usage.assert_not_awaited()


@pytest.mark.asyncio
async def test_probe_account_uses_default_model_when_omitted(monkeypatch):
    account = _make_account()
    service = _build_service(account=account, primary_pct=10.0, secondary_pct=20.0)

    captured_kwargs: dict[str, Any] = {}

    async def _fake_probe(**kwargs):
        captured_kwargs.update(kwargs)
        return 200

    monkeypatch.setattr(service, "_send_probe_request", _fake_probe)

    await service.probe_account(_ACCOUNT_ID)

    assert captured_kwargs["model"] == "gpt-5.6-luna"


@pytest.mark.asyncio
async def test_probe_account_never_logs_access_token(monkeypatch, caplog):
    account = _make_account()
    service = _build_service(account=account, primary_pct=5.0, secondary_pct=5.0)

    async def _fake_probe(**kwargs):
        # Simulate an upstream-side success without revealing the token.
        return 200

    monkeypatch.setattr(service, "_send_probe_request", _fake_probe)

    caplog.set_level("DEBUG")
    await service.probe_account(_ACCOUNT_ID)
    joined_log_output = "\n".join(record.getMessage() for record in caplog.records)
    assert _PROBE_TOKEN_PLAINTEXT not in joined_log_output


@pytest.mark.asyncio
async def test_probe_account_surfaces_network_failure_status(monkeypatch):
    account = _make_account()
    service = _build_service(account=account, primary_pct=0.0, secondary_pct=0.0)

    async def _fake_probe(**kwargs):
        return 0  # PROBE_NETWORK_FAILURE_STATUS sentinel

    monkeypatch.setattr(service, "_send_probe_request", _fake_probe)

    result = await service.probe_account(_ACCOUNT_ID)
    assert result is not None
    assert result.probe_status_code == 0


@pytest.mark.asyncio
async def test_import_usage_refresh_allowed_tolerates_missing_upstream_proxy_settings_schema(monkeypatch):
    account = _make_account()

    async def _resolve_upstream_route(*_args: Any, **_kwargs: Any):
        return None

    class _Session:
        async def get(self, *_args: Any, **_kwargs: Any) -> None:
            raise OperationalError(
                "select dashboard_settings",
                {},
                Exception("column dashboard_settings.upstream_proxy_routing_enabled does not exist"),
            )

    monkeypatch.setattr("app.modules.accounts.service.resolve_upstream_route", _resolve_upstream_route)
    repo = cast(AccountsRepository, SimpleNamespace(session=_Session()))
    service = AccountsService(repo=repo)

    assert await service._import_usage_refresh_allowed(account) is True


@pytest.mark.asyncio
async def test_send_probe_request_uses_shared_http_client(monkeypatch):
    account = _make_account()
    service = _build_service(account=account)
    captured: dict[str, Any] = {}

    class _Response:
        status = 204

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    class _Session:
        def post(self, url: str, **kwargs: Any):
            captured["url"] = url
            captured.update(kwargs)
            return _Response()

    class _Lease:
        async def __aenter__(self):
            captured["leased"] = True
            return _Session()

        async def __aexit__(self, exc_type, exc, tb):
            captured["released"] = True
            return False

    monkeypatch.setattr("app.modules.accounts.service.lease_http_session", lambda: _Lease())

    status = await service._send_probe_request(
        access_token=_PROBE_TOKEN_PLAINTEXT,
        chatgpt_account_id=_CHATGPT_ACCOUNT_ID,
        model="gpt-5.5-test",
    )

    assert status == 204
    assert captured["leased"] is True
    assert captured["released"] is True
    assert captured["url"].endswith("/backend-api/codex/responses")
    assert captured["headers"]["Authorization"] == f"Bearer {_PROBE_TOKEN_PLAINTEXT}"
    assert captured["headers"]["chatgpt-account-id"] == _CHATGPT_ACCOUNT_ID
    assert captured["json"]["model"] == "gpt-5.5-test"
    assert "max_output_tokens" not in captured["json"]
    assert captured["json"]["stream"] is True
    assert captured["json"]["store"] is False
    assert captured["timeout"].total == 30.0
    assert captured["timeout"].connect is None
    assert captured["timeout"].sock_connect == 10.0
