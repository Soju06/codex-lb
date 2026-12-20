from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

import app.modules.accounts.service as accounts_service_module
from app.core.usage.models import UsagePayload
from app.db.models import AccountStatus
from app.modules.accounts.repository import AccountUsageLimitConfiguration
from app.modules.accounts.service import AccountsService, AccountStateTransitionError
from app.modules.rate_limit_reset_credits.store import RateLimitResetCreditsStore

pytestmark = pytest.mark.unit

_ACCOUNT_ID = "acc_state_transition"


def _account(
    status: AccountStatus,
    *,
    deactivation_reason: str | None = None,
    reset_at: int | None = None,
    blocked_at: int | None = None,
) -> Any:
    return SimpleNamespace(
        status=status,
        deactivation_reason=deactivation_reason,
        reset_at=reset_at,
        blocked_at=blocked_at,
        delete_requested_at=None,
    )


@pytest.mark.asyncio
async def test_pause_account_uses_conditional_status_update() -> None:
    account = _account(AccountStatus.ACTIVE)
    repo = AsyncMock()
    repo.get_by_id.return_value = account
    repo.update_status_if_current.return_value = True
    service = AccountsService(repo=repo)

    result = await service.pause_account(_ACCOUNT_ID)

    assert result is True
    repo.update_status_if_current.assert_awaited_once_with(
        _ACCOUNT_ID,
        AccountStatus.PAUSED,
        None,
        None,
        blocked_at=None,
        expected_status=AccountStatus.ACTIVE,
        expected_deactivation_reason=None,
        expected_reset_at=None,
        expected_blocked_at=None,
    )
    repo.update_status.assert_not_called()


@pytest.mark.asyncio
async def test_pause_account_raises_when_conditional_update_misses() -> None:
    repo = AsyncMock()
    repo.get_by_id.return_value = _account(AccountStatus.ACTIVE)
    repo.update_status_if_current.return_value = False
    service = AccountsService(repo=repo)

    with pytest.raises(AccountStateTransitionError, match="state changed"):
        await service.pause_account(_ACCOUNT_ID)


@pytest.mark.asyncio
async def test_reactivate_account_rejects_reauth_required_account() -> None:
    repo = AsyncMock()
    repo.get_by_id.return_value = _account(
        AccountStatus.REAUTH_REQUIRED,
        deactivation_reason="Authentication token invalidated - re-login required",
    )
    service = AccountsService(repo=repo)

    with pytest.raises(AccountStateTransitionError, match="requires re-authentication"):
        await service.reactivate_account(_ACCOUNT_ID)

    repo.update_status_if_current.assert_not_called()


@pytest.mark.asyncio
async def test_set_usage_limit_invalidates_local_and_peer_selection_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = AsyncMock()
    configuration = AccountUsageLimitConfiguration(enabled=True, percent=10.0, percent_5h=70.0)
    repo.update_usage_limit.return_value = configuration
    cache = Mock()
    bump = AsyncMock()
    monkeypatch.setattr("app.modules.accounts.service.get_account_selection_cache", lambda: cache)
    monkeypatch.setattr("app.modules.accounts.service.bump_cache_invalidation_local", bump)
    service = AccountsService(repo=repo)

    thresholds = {"percent": 10.0, "percent_5h": 70.0}
    result = await service.set_usage_limit(_ACCOUNT_ID, enabled=True, thresholds=thresholds)

    assert result == configuration
    repo.update_usage_limit.assert_awaited_once_with(_ACCOUNT_ID, enabled=True, thresholds=thresholds)
    cache.invalidate.assert_called_once_with(propagate=False)
    bump.assert_awaited_once_with("account_selection")


@pytest.mark.asyncio
async def test_get_usage_reset_credits_validates_workspace_and_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = RateLimitResetCreditsStore()
    monkeypatch.setattr(accounts_service_module, "get_rate_limit_reset_credits_store", lambda: store)

    account = SimpleNamespace(
        id="acc_ws_check",
        status=AccountStatus.ACTIVE,
        chatgpt_account_id="ws-a",
        workspace_id="ws-a",
        delete_requested_at=None,
    )
    repo = AsyncMock()
    repo.get_by_id.return_value = account
    service = AccountsService(repo=repo)

    # 1. Mismatched workspace does not seed the store.
    monkeypatch.setattr(
        service,
        "_fetch_usage_payload_for_reset_credits",
        AsyncMock(
            return_value=UsagePayload.model_validate(
                {"workspace_id": "ws-b", "rate_limit_reset_credits": {"available_count": 5}}
            )
        ),
    )
    resp = await service.get_usage_reset_credits("acc_ws_check")
    assert resp is not None
    assert resp.rate_limit_reset_credits.available_count == 5
    assert store.get("acc_ws_check") is None

    # 2. Matching workspace with stale generation (invalidated mid-fetch) skips seeding.
    async def fetch_matching_after_invalidation(_acc: Any) -> UsagePayload:
        await store.invalidate("acc_ws_check")
        return UsagePayload.model_validate({"workspace_id": "ws-a", "rate_limit_reset_credits": {"available_count": 3}})

    monkeypatch.setattr(service, "_fetch_usage_payload_for_reset_credits", fetch_matching_after_invalidation)
    resp2 = await service.get_usage_reset_credits("acc_ws_check")
    assert resp2 is not None
    assert resp2.rate_limit_reset_credits.available_count == 3
    assert store.get("acc_ws_check") is None

    # 3. Matching workspace with unchanged generation seeds the store.
    monkeypatch.setattr(
        service,
        "_fetch_usage_payload_for_reset_credits",
        AsyncMock(
            return_value=UsagePayload.model_validate(
                {"workspace_id": "ws-a", "rate_limit_reset_credits": {"available_count": 2}}
            )
        ),
    )
    resp3 = await service.get_usage_reset_credits("acc_ws_check")
    assert resp3 is not None
    assert resp3.rate_limit_reset_credits.available_count == 2
    cached = store.get("acc_ws_check")
    assert cached is not None
    assert cached.available_count == 2

    # 4. Legacy account without workspace_id skips seeding if another account owns the slot.
    legacy_account = SimpleNamespace(
        id="acc_legacy",
        email="legacy@example.com",
        status=AccountStatus.ACTIVE,
        chatgpt_account_id="cgpt-1",
        workspace_id=None,
        delete_requested_at=None,
    )
    repo.get_by_id.return_value = legacy_account
    repo.workspace_slot_taken = AsyncMock(return_value=True)
    monkeypatch.setattr(
        service,
        "_fetch_usage_payload_for_reset_credits",
        AsyncMock(
            return_value=UsagePayload.model_validate(
                {"workspace_id": "ws-taken", "rate_limit_reset_credits": {"available_count": 4}}
            )
        ),
    )
    resp4 = await service.get_usage_reset_credits("acc_legacy")
    assert resp4 is not None
    assert resp4.rate_limit_reset_credits.available_count == 4
    assert store.get("acc_legacy") is None

    # 5. Legacy account without workspace_id seeds when slot is unclaimed.
    repo.workspace_slot_taken = AsyncMock(return_value=False)
    resp5 = await service.get_usage_reset_credits("acc_legacy")
    assert resp5 is not None
    assert resp5.rate_limit_reset_credits.available_count == 4
    legacy_cached = store.get("acc_legacy")
    assert legacy_cached is not None
    assert legacy_cached.available_count == 4
