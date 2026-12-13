from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.core.auth.refresh import RefreshError, TokenRefreshResult
from app.core.balancer import PERMANENT_FAILURE_CODES
from app.core.clients.proxy import ProxyResponseError
from app.core.clients.usage import UsageFetchError
from app.core.crypto import TokenEncryptor
from app.core.usage.models import UsagePayload
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus
from app.db.session import SessionLocal
from app.modules.accounts import auth_manager as auth_manager_module
from app.modules.accounts.auth_manager import AuthManager
from app.modules.accounts.repository import AccountsRepository

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def clear_refresh_state() -> None:
    auth_manager_module._clear_refresh_singleflight_state()


@asynccontextmanager
async def _repo_scope() -> AsyncGenerator[AccountsRepository]:
    async with SessionLocal() as session:
        yield AccountsRepository(session)


async def _create_stale_account(
    *,
    access_token: str | None = None,
    account_id: str = "preflight-account",
) -> Account:
    if access_token is None:
        payload = json.dumps({"exp": int(time.time()) + 3600}).encode()
        access_token = f"header.{base64.urlsafe_b64encode(payload).rstrip(b'=').decode()}.sig"
    encryptor = TokenEncryptor()
    async with SessionLocal() as session:
        account = Account(
            id=account_id,
            chatgpt_account_id=f"workspace-{account_id}",
            email=f"{account_id}@example.com",
            plan_type="plus",
            status=AccountStatus.ACTIVE,
            access_token_encrypted=encryptor.encrypt(access_token),
            refresh_token_encrypted=encryptor.encrypt("refresh-old"),
            id_token_encrypted=encryptor.encrypt("id-old"),
            last_refresh=utcnow() - timedelta(days=9),
        )
        session.add(account)
        await session.commit()
        return account


@pytest.mark.asyncio
async def test_stale_preflight_does_not_recover_a_peer_session_invalidation(db_setup):
    snapshot = await _create_stale_account()
    async with _repo_scope() as peer:
        await peer.update_status(
            snapshot.id, AccountStatus.REAUTH_REQUIRED, PERMANENT_FAILURE_CODES["app_session_terminated"]
        )

    async with _repo_scope() as repo:
        manager = AuthManager(repo, refresh_repo_factory=_repo_scope)
        with pytest.raises(RefreshError):
            await manager.ensure_fresh(snapshot)


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_invalidated", [False, True])
async def test_attached_preflight_uses_committed_peer_state(db_setup, monkeypatch, peer_invalidated):
    snapshot = await _create_stale_account()
    failure = RefreshError("refresh_token_invalidated", "Refresh token revoked", True)
    refresh_reason = PERMANENT_FAILURE_CODES[failure.code]
    peer_reason = PERMANENT_FAILURE_CODES["app_session_terminated"] if peer_invalidated else refresh_reason
    rotated = TokenEncryptor().encrypt("refresh-from-peer")

    async def reject_refresh(_manager: AuthManager, _account: Account) -> Account:
        async with _repo_scope() as peer:
            current = await peer.get_by_id(snapshot.id)
            assert current is not None
            current.status = AccountStatus.REAUTH_REQUIRED
            current.deactivation_reason = peer_reason
            current.refresh_token_encrypted = rotated
            await peer.session.commit()
        raise failure

    monkeypatch.setattr(AuthManager, "_run_refresh", reject_refresh)
    async with _repo_scope() as caller:
        account = await caller.get_by_id(snapshot.id)
        assert account is not None
        account.deactivation_reason = refresh_reason
        account.refresh_token_encrypted = TokenEncryptor().encrypt("pending-caller-refresh")
        manager = AuthManager(caller, refresh_repo_factory=_repo_scope)
        if peer_invalidated:
            with pytest.raises(RefreshError) as raised:
                await manager.ensure_fresh(account)
            assert raised.value is failure
        else:
            assert await manager.ensure_fresh(account) is account
            assert account.status is AccountStatus.REAUTH_REQUIRED
        assert account.deactivation_reason == peer_reason
        assert account.refresh_token_encrypted == rotated


@pytest.mark.asyncio
@pytest.mark.parametrize("access_token", ["opaque-token", "header.e30.sig", "header.eyJleHAiOjF9.sig"])
async def test_preflight_does_not_recover_unknown_or_expired_access(db_setup, monkeypatch, access_token):
    snapshot = await _create_stale_account(access_token=access_token)
    failure = RefreshError("refresh_token_invalidated", "Refresh token revoked", True)

    async def reject_refresh(_token: str, **_kwargs: object) -> TokenRefreshResult:
        raise failure

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)
    async with _repo_scope() as repo:
        with pytest.raises(RefreshError) as raised:
            await AuthManager(repo, refresh_repo_factory=_repo_scope).ensure_fresh(snapshot)
        assert raised.value is failure


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "permanent", "recovers"),
    [
        ("refresh_token_expired", True, True),
        ("refresh_token_reused", True, True),
        ("refresh_token_invalidated", True, True),
        ("invalid_refresh_token", True, True),
        ("invalid_grant", True, True),
        ("refresh_token_invalidated", False, False),
        ("transport_error", False, False),
        ("status_downgrade_conflict", False, False),
        ("token_invalidated", True, False),
        ("token_expired", True, False),
        ("app_session_terminated", True, False),
        ("account_session_expired", True, False),
        ("account_auth_invalidated", True, False),
        ("account_deactivated", True, False),
        ("account_suspended", True, False),
        ("account_deleted", True, False),
    ],
)
async def test_preflight_recovers_only_refresh_credential_failures(db_setup, monkeypatch, code, permanent, recovers):
    snapshot = await _create_stale_account()
    failure = RefreshError(code, "Upstream refresh failure", permanent)

    async def reject_refresh(_token: str, **_kwargs: object) -> TokenRefreshResult:
        raise failure

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)
    async with _repo_scope() as repo:
        manager = AuthManager(repo, refresh_repo_factory=_repo_scope)
        if recovers:
            result = await manager.ensure_fresh(snapshot)
            assert result.status == AccountStatus.REAUTH_REQUIRED
            assert result.deactivation_reason == PERMANENT_FAILURE_CODES[code]
        else:
            with pytest.raises(RefreshError) as raised:
                await manager.ensure_fresh(snapshot)
            assert raised.value is failure


@pytest.mark.asyncio
@pytest.mark.parametrize("force_first", [False, True])
async def test_shared_refresh_failure_recovers_only_the_ordinary_caller(db_setup, monkeypatch, force_first):
    snapshot = await _create_stale_account()
    started = asyncio.Event()
    second_entered = asyncio.Event()
    release = asyncio.Event()
    refresh_calls = 0

    async def reject_refresh(_token: str, **_kwargs: object) -> TokenRefreshResult:
        nonlocal refresh_calls
        refresh_calls += 1
        started.set()
        await release.wait()
        raise RefreshError("refresh_token_invalidated", "Refresh token revoked", True)

    async def call(*, force: bool, second: bool) -> Account:
        async with _repo_scope() as repo:
            account = await repo.get_by_id(snapshot.id)
            assert account is not None
            if second:
                second_entered.set()
            return await AuthManager(repo, refresh_repo_factory=_repo_scope).ensure_fresh(account, force=force)

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)
    first = asyncio.create_task(call(force=force_first, second=False))
    second: asyncio.Task[Account] | None = None
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        second = asyncio.create_task(call(force=not force_first, second=True))
        await asyncio.wait_for(second_entered.wait(), timeout=5)
    finally:
        release.set()
        tasks = [first] if second is None else [first, second]
        results = await asyncio.gather(*tasks, return_exceptions=True)

    ordinary, forced = (results[1], results[0]) if force_first else (results[0], results[1])
    assert isinstance(ordinary, Account)
    assert ordinary.status == AccountStatus.REAUTH_REQUIRED
    assert isinstance(forced, RefreshError)
    assert forced.code == "refresh_token_invalidated"
    assert forced.is_permanent
    assert refresh_calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [AccountStatus.PAUSED, AccountStatus.DEACTIVATED])
async def test_non_active_preflight_does_not_recover(db_setup, monkeypatch, status):
    snapshot = await _create_stale_account()
    async with _repo_scope() as repo:
        await repo.update_status(snapshot.id, status)
        snapshot.status = status

        async def reject_refresh(_token: str, **_kwargs: object) -> TokenRefreshResult:
            raise RefreshError("refresh_token_invalidated", "Refresh token revoked", True)

        monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)
        with pytest.raises(RefreshError):
            await AuthManager(repo, refresh_repo_factory=_repo_scope).ensure_fresh(snapshot)


@pytest.mark.asyncio
@pytest.mark.parametrize("accepts_access", [True, False])
async def test_dashboard_reset_credit_preflight_retains_only_accepted_access(async_client, monkeypatch, accepts_access):
    account = await _create_stale_account()
    neighbor = await _create_stale_account(account_id="unused-preflight-account")
    access = TokenEncryptor().decrypt(account.access_token_encrypted)
    refreshes = []
    usage_calls = []

    async def reject_refresh(token: str, **_kwargs: object) -> TokenRefreshResult:
        refreshes.append(token)
        raise RefreshError("refresh_token_invalidated", "Refresh token revoked", True)

    async def fetch_usage(*, access_token: str, account_id: str | None, **_kwargs: object) -> UsagePayload:
        usage_calls.append((access_token, account_id))
        if not accepts_access:
            raise UsageFetchError(401, "Access token rejected")
        return UsagePayload.model_validate({"rate_limit_reset_credits": {"available_count": 3}})

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)
    monkeypatch.setattr("app.modules.accounts.service.fetch_usage", fetch_usage)
    response = await async_client.get(f"/api/accounts/{account.id}/usage-reset-credits")

    assert usage_calls == [(access, account.chatgpt_account_id)]
    assert refreshes == ["refresh-old"]
    if accepts_access:
        assert response.status_code == 200, response.text
        assert response.json() == {"accountId": account.id, "rateLimitResetCredits": {"availableCount": 3}}
    else:
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "account_usage_reset_credits_unavailable"

    async with _repo_scope() as repo:
        current = await repo.get_by_id(account.id)
        assert current is not None
        assert current.status == AccountStatus.REAUTH_REQUIRED
        assert current.deactivation_reason == PERMANENT_FAILURE_CODES["refresh_token_invalidated"]
        assert current.access_token_encrypted == account.access_token_encrypted
        assert current.last_refresh == account.last_refresh
        untouched = await repo.get_by_id(neighbor.id)
        assert untouched is not None
        assert untouched.status == AccountStatus.ACTIVE
        assert untouched.access_token_encrypted == neighbor.access_token_encrypted


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_state", ["none", "invalidated", "rotated"])
async def test_automation_run_now_preflight_respects_committed_account_state(async_client, monkeypatch, peer_state):
    account = await _create_stale_account()
    encryptor = TokenEncryptor()
    old_access = encryptor.decrypt(account.access_token_encrypted)
    peer_access = "synthetic-peer-access"
    peer_refresh = "synthetic-peer-refresh"
    refreshes = []
    compact_calls = []
    code = "refresh_token_invalidated"
    peer_reason = PERMANENT_FAILURE_CODES["app_session_terminated"]

    async def reject_refresh(token: str, **_kwargs: object) -> TokenRefreshResult:
        refreshes.append(token)
        if peer_state != "none":
            async with _repo_scope() as peer:
                row = await peer.get_by_id(account.id)
                assert row is not None
                if peer_state == "invalidated":
                    row.status = AccountStatus.REAUTH_REQUIRED
                    row.deactivation_reason = peer_reason
                else:
                    row.access_token_encrypted = encryptor.encrypt(peer_access)
                    row.refresh_token_encrypted = encryptor.encrypt(peer_refresh)
                    row.last_refresh = utcnow()
                await peer.session.commit()
        raise RefreshError(code, "Refresh token revoked", True)

    async def compact(_request, *, access_token: str, account_id: str | None, **_kwargs: object):
        compact_calls.append((access_token, account_id))
        return SimpleNamespace(id="resp-automation-preflight")

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)
    monkeypatch.setattr("app.modules.automations.service.core_compact_responses", compact)
    created = await async_client.post(
        "/api/automations",
        json={
            "name": "Auth preflight",
            "enabled": False,
            "schedule": {"type": "daily", "time": "05:00", "timezone": "UTC", "days": ["mon"]},
            "model": "gpt-5.3-codex",
            "prompt": "ping",
            "accountIds": [account.id],
        },
    )
    assert created.status_code == 200, created.text
    response = await async_client.post(f"/api/automations/{created.json()['id']}/run-now")
    assert response.status_code == 202, response.text
    run = response.json()
    assert run["accountId"] == account.id
    assert run["attemptCount"] == 1
    assert refreshes == ["refresh-old"]

    if peer_state == "invalidated":
        assert run["status"] == "failed"
        assert run["errorCode"] == "app_session_terminated"
        assert compact_calls == []
    else:
        assert run["status"] == "success", run
        assert compact_calls == [(peer_access if peer_state == "rotated" else old_access, account.chatgpt_account_id)]

    async with _repo_scope() as repo:
        current = await repo.get_by_id(account.id)
        assert current is not None
        if peer_state == "rotated":
            assert current.status == AccountStatus.ACTIVE
            assert current.deactivation_reason is None
            assert encryptor.decrypt(current.access_token_encrypted) == peer_access
            assert encryptor.decrypt(current.refresh_token_encrypted) == peer_refresh
        else:
            assert current.status == AccountStatus.REAUTH_REQUIRED
            assert current.deactivation_reason == (
                peer_reason if peer_state == "invalidated" else PERMANENT_FAILURE_CODES[code]
            )
            assert current.access_token_encrypted == account.access_token_encrypted


@pytest.mark.asyncio
@pytest.mark.parametrize("preflight_refresh_fails", [True, False])
@pytest.mark.parametrize("peer_reauth", [False, True])
async def test_automation_run_now_token_invalidated_guards_against_peer_reauth(
    async_client,
    monkeypatch,
    preflight_refresh_fails: bool,
    peer_reauth: bool,
):
    account = await _create_stale_account()
    encryptor = TokenEncryptor()
    if not preflight_refresh_fails:
        async with _repo_scope() as repo:
            row = await repo.get_by_id(account.id)
            assert row is not None
            row.last_refresh = utcnow()
            await repo.session.commit()

    peer_access = "reauth-peer-access"
    peer_refresh = "reauth-peer-refresh"

    async def reject_refresh(_token: str, **_kwargs: object) -> TokenRefreshResult:
        if not preflight_refresh_fails:
            raise AssertionError("refresh should not run for fresh account")
        raise RefreshError("refresh_token_invalidated", "Refresh token revoked", True)

    async def compact_with_token_invalidated(_request, **_kwargs: object):
        if peer_reauth:
            async with _repo_scope() as peer:
                row = await peer.get_by_id(account.id)
                assert row is not None
                row.status = AccountStatus.ACTIVE
                row.deactivation_reason = None
                row.reset_at = None
                row.blocked_at = None
                row.access_token_encrypted = encryptor.encrypt(peer_access)
                row.refresh_token_encrypted = encryptor.encrypt(peer_refresh)
                row.last_refresh = utcnow()
                await peer.session.commit()
        raise ProxyResponseError(
            401,
            {"error": {"code": "token_invalidated", "message": "Token invalidated"}},
        )

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)
    monkeypatch.setattr("app.modules.automations.service.core_compact_responses", compact_with_token_invalidated)

    created = await async_client.post(
        "/api/automations",
        json={
            "name": "Token invalidated CAS guard",
            "enabled": False,
            "schedule": {"type": "daily", "time": "05:00", "timezone": "UTC", "days": ["mon"]},
            "model": "gpt-5.3-codex",
            "prompt": "ping",
            "accountIds": [account.id],
        },
    )
    assert created.status_code == 200, created.text
    response = await async_client.post(f"/api/automations/{created.json()['id']}/run-now")
    assert response.status_code == 202, response.text
    run = response.json()
    assert run["status"] == "failed"
    assert run["errorCode"] == "token_invalidated"

    async with _repo_scope() as repo:
        current = await repo.get_by_id(account.id)
        assert current is not None
        if peer_reauth:
            assert current.status == AccountStatus.ACTIVE
            assert current.deactivation_reason is None
            assert encryptor.decrypt(current.access_token_encrypted) == peer_access
            assert encryptor.decrypt(current.refresh_token_encrypted) == peer_refresh
        else:
            assert current.status == AccountStatus.REAUTH_REQUIRED
            assert current.deactivation_reason == PERMANENT_FAILURE_CODES["token_invalidated"]
            assert current.access_token_encrypted == account.access_token_encrypted
            assert current.refresh_token_encrypted == account.refresh_token_encrypted


@pytest.mark.asyncio
async def test_dashboard_reset_credit_preflight_preserves_refresh_error_on_overflow_exp(async_client, monkeypatch):
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(b'{"exp":1e309}').rstrip(b"=").decode()
    overflow_access_token = f"{header}.{body}.sig"
    account = await _create_stale_account(access_token=overflow_access_token)
    usage_calls = []

    async def reject_refresh(_token: str, **_kwargs: object) -> TokenRefreshResult:
        raise RefreshError("refresh_token_invalidated", "Refresh token revoked", True)

    async def fetch_usage(**kwargs: object) -> UsagePayload:
        usage_calls.append(kwargs)
        return UsagePayload.model_validate({"rate_limit_reset_credits": {"available_count": 3}})

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)
    monkeypatch.setattr("app.modules.accounts.service.fetch_usage", fetch_usage)

    response = await async_client.get(f"/api/accounts/{account.id}/usage-reset-credits")

    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "account_usage_reset_credits_unavailable"
    assert usage_calls == []
    async with _repo_scope() as repo:
        current = await repo.get_by_id(account.id)
        assert current is not None
        assert current.status == AccountStatus.REAUTH_REQUIRED
        assert current.deactivation_reason == PERMANENT_FAILURE_CODES["refresh_token_invalidated"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error_factory", [OverflowError, ValueError])
async def test_preflight_preserves_refresh_error_when_expiry_lookup_raises(db_setup, monkeypatch, error_factory):
    snapshot = await _create_stale_account()
    failure = RefreshError("refresh_token_invalidated", "Refresh token revoked", True)

    async def reject_refresh(_token: str, **_kwargs: object) -> TokenRefreshResult:
        raise failure

    def fail_expiry(_account: Account, _encryptor: TokenEncryptor) -> float | None:
        raise error_factory("bad numeric expiry")

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)
    monkeypatch.setattr(auth_manager_module, "account_access_token_expires_at", fail_expiry)

    async with _repo_scope() as repo:
        with pytest.raises(RefreshError) as raised:
            await AuthManager(repo, refresh_repo_factory=_repo_scope).ensure_fresh(snapshot)
        assert raised.value is failure


@pytest.mark.asyncio
async def test_paused_account_during_refresh_is_not_downgraded_or_dispatched(async_client, monkeypatch):
    account = await _create_stale_account()
    compact_calls = []

    async def reject_refresh(_token: str, **_kwargs: object) -> TokenRefreshResult:
        async with _repo_scope() as peer:
            assert await peer.update_status(account.id, AccountStatus.PAUSED, None)
        raise RefreshError("refresh_token_invalidated", "Refresh token revoked", True)

    async def compact(_request, *, access_token: str, account_id: str | None, **_kwargs: object):
        compact_calls.append((access_token, account_id))
        return SimpleNamespace(id="resp-should-not-dispatch")

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)
    monkeypatch.setattr("app.modules.automations.service.core_compact_responses", compact)

    created = await async_client.post(
        "/api/automations",
        json={
            "name": "Paused preflight guard",
            "enabled": False,
            "schedule": {"type": "daily", "time": "05:00", "timezone": "UTC", "days": ["mon"]},
            "model": "gpt-5.3-codex",
            "prompt": "ping",
            "accountIds": [account.id],
        },
    )
    assert created.status_code == 200, created.text
    response = await async_client.post(f"/api/automations/{created.json()['id']}/run-now")
    assert response.status_code == 202, response.text
    run = response.json()
    assert run["status"] == "failed"
    assert run["errorCode"] == "refresh_token_invalidated"
    assert compact_calls == []

    async with _repo_scope() as repo:
        current = await repo.get_by_id(account.id)
        assert current is not None
        assert current.status == AccountStatus.PAUSED
        assert current.deactivation_reason is None


@pytest.mark.asyncio
async def test_paused_account_during_cas_retry_is_not_downgraded(db_setup, monkeypatch):
    snapshot = await _create_stale_account()
    failure = RefreshError("refresh_token_invalidated", "Refresh token revoked", True)
    cas_attempts: list[AccountStatus] = []
    original_update = AccountsRepository.update_status_if_current

    async def pause_on_first_cas(
        self: AccountsRepository,
        account_id: str,
        status: AccountStatus,
        deactivation_reason: str | None = None,
        reset_at: int | None = None,
        *,
        blocked_at: int | None = None,
        expected_status: AccountStatus,
        expected_deactivation_reason: str | None = None,
        expected_reset_at: int | None = None,
        expected_blocked_at: int | None = None,
        expected_refresh_token_encrypted: bytes | None = None,
    ) -> bool:
        cas_attempts.append(expected_status)
        if len(cas_attempts) == 1:
            async with _repo_scope() as peer:
                assert await peer.update_status(account_id, AccountStatus.PAUSED, None)
        return await original_update(
            self,
            account_id,
            status,
            deactivation_reason,
            reset_at,
            blocked_at=blocked_at,
            expected_status=expected_status,
            expected_deactivation_reason=expected_deactivation_reason,
            expected_reset_at=expected_reset_at,
            expected_blocked_at=expected_blocked_at,
            expected_refresh_token_encrypted=expected_refresh_token_encrypted,
        )

    async def reject_refresh(_token: str, **_kwargs: object) -> TokenRefreshResult:
        raise failure

    monkeypatch.setattr(AccountsRepository, "update_status_if_current", pause_on_first_cas)
    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)

    async with _repo_scope() as repo:
        with pytest.raises(RefreshError) as raised:
            await AuthManager(repo, refresh_repo_factory=_repo_scope).ensure_fresh(snapshot)
        assert raised.value is failure
        current = await repo.get_by_id_fresh(snapshot.id)
        assert current is not None
        assert current.status == AccountStatus.PAUSED
        assert current.deactivation_reason is None
    assert cas_attempts == [AccountStatus.ACTIVE]


@pytest.mark.asyncio
async def test_ordinary_preflight_rejects_paused_peer_rotation(db_setup, monkeypatch):
    snapshot = await _create_stale_account()
    rotated = TokenEncryptor().encrypt("refresh-from-peer")

    async def reject_with_paused_rotation(_token: str, **_kwargs: object) -> TokenRefreshResult:
        async with _repo_scope() as peer:
            row = await peer.get_by_id(snapshot.id)
            assert row is not None
            row.status = AccountStatus.PAUSED
            row.refresh_token_encrypted = rotated
            await peer.session.commit()
        raise RefreshError("refresh_token_invalidated", "Refresh token revoked", True)

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_with_paused_rotation)

    async with _repo_scope() as repo:
        with pytest.raises(RefreshError):
            await AuthManager(repo, refresh_repo_factory=_repo_scope).ensure_fresh(snapshot)
        current = await repo.get_by_id_fresh(snapshot.id)
        assert current is not None
        assert current.status == AccountStatus.PAUSED
        assert current.refresh_token_encrypted == rotated


@pytest.mark.asyncio
async def test_ordinary_preflight_rejects_pre_exchange_paused_peer_adoption(db_setup, monkeypatch):
    snapshot = await _create_stale_account()
    rotated = TokenEncryptor().encrypt("refresh-from-peer")
    async with _repo_scope() as peer:
        row = await peer.get_by_id(snapshot.id)
        assert row is not None
        row.status = AccountStatus.PAUSED
        row.refresh_token_encrypted = rotated
        await peer.session.commit()

    async def unexpected_refresh(_token: str, **_kwargs: object) -> TokenRefreshResult:
        raise AssertionError("upstream refresh should not run when peer already rotated")

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", unexpected_refresh)

    async with _repo_scope() as repo:
        with pytest.raises(RefreshError) as raised:
            await AuthManager(repo, refresh_repo_factory=_repo_scope).ensure_fresh(snapshot)
        assert raised.value.code == "account_paused"
        assert not raised.value.is_permanent


@pytest.mark.asyncio
async def test_forced_paused_refresh_failure_preserves_paused_status(db_setup, monkeypatch):
    snapshot = await _create_stale_account()
    async with _repo_scope() as peer:
        assert await peer.update_status(snapshot.id, AccountStatus.PAUSED, None)
    snapshot.status = AccountStatus.PAUSED

    async def reject_refresh(_token: str, **_kwargs: object) -> TokenRefreshResult:
        raise RefreshError("refresh_token_invalidated", "Refresh token revoked", True)

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)

    async with _repo_scope() as repo:
        with pytest.raises(RefreshError):
            await AuthManager(repo, refresh_repo_factory=_repo_scope).ensure_fresh(snapshot, force=True)
        current = await repo.get_by_id_fresh(snapshot.id)
        assert current is not None
        assert current.status == AccountStatus.PAUSED
        assert current.deactivation_reason is None
