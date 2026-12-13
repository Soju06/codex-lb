from __future__ import annotations

import base64
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.core.clients.rate_limit_reset_credits import (
    ConsumeResetCreditResponse,
    RateLimitResetCreditsSnapshot,
    ResetCreditItem,
    ResetCreditsResponse,
)
from app.core.clients.usage import ConsumeRateLimitResetCreditResponse
from app.core.crypto import TokenEncryptor
from app.core.usage import reset_credits_refresh_scheduler as reset_credits_scheduler
from app.core.usage.models import RateLimitPayload, UsagePayload, UsageWindow
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, UsageHistory
from app.db.session import SessionLocal
from app.modules.proxy import api as proxy_api
from app.modules.rate_limit_reset_credits import api as reset_credits_api
from app.modules.rate_limit_reset_credits.store import get_rate_limit_reset_credits_store
from app.modules.usage.background_repository import BackgroundUsageRepository

pytestmark = pytest.mark.integration


def _jwt(payload: dict[str, object]) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"header.{encoded}.sig"


async def _blocked_account(
    async_client,
    name: str,
    *,
    window_reset_offset: int = 0,
    extra_windows: tuple[str, ...] = (),
    plan_type: str = "pro",
    primary_minutes: int = 10_080,
) -> str:
    """Import an account and persist a primary-window 429 block.

    ``window_reset_offset`` shifts the usage row's ``reset_at`` away from the
    account's persisted deadline (a block not derived from that window);
    ``extra_windows`` adds rows in other slots carrying the same deadline.
    """
    upstream_id = f"weekly-{name}"
    email = f"{name}@example.com"
    payload: dict[str, object] = {
        "email": email,
        "chatgpt_account_id": upstream_id,
        "https://api.openai.com/auth": {"chatgpt_plan_type": plan_type},
    }
    auth = {
        "tokens": {
            "idToken": _jwt(payload),
            "accessToken": "access-token",
            "refreshToken": "refresh-token",
            "accountId": upstream_id,
        }
    }
    imported = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth), "application/json")},
    )
    assert imported.status_code == 200, imported.text
    account_id = imported.json()["accountId"]
    now = int(utcnow().replace(tzinfo=timezone.utc).timestamp())
    old_deadline = now + 3 * 24 * 3600
    blocked_at = now - 3600
    async with SessionLocal() as session:
        await session.execute(
            update(Account)
            .where(Account.id == account_id)
            .values(status=AccountStatus.RATE_LIMITED, reset_at=old_deadline, blocked_at=blocked_at)
        )
        session.add(
            UsageHistory(
                account_id=account_id,
                recorded_at=datetime.fromtimestamp(blocked_at + 30, timezone.utc).replace(tzinfo=None),
                window="primary",
                used_percent=100.0,
                reset_at=old_deadline + window_reset_offset,
                reset_at_is_absolute=True,
                window_minutes=primary_minutes,
            )
        )
        for window in extra_windows:
            session.add(
                UsageHistory(
                    account_id=account_id,
                    recorded_at=datetime.fromtimestamp(blocked_at + 30, timezone.utc).replace(tzinfo=None),
                    window=window,
                    used_percent=100.0,
                    reset_at=old_deadline,
                    reset_at_is_absolute=True,
                    window_minutes=43_200,
                )
            )
        await session.commit()
    return account_id


async def _fresh_weekly_usage(
    *, used_percent: float = 0.0, reset_at: int | None = None, plan_type: str = "pro"
) -> UsagePayload:
    return UsagePayload(
        plan_type=plan_type,
        rate_limit=RateLimitPayload(
            primary_window=UsageWindow(
                used_percent=used_percent,
                reset_at=reset_at or int(utcnow().replace(tzinfo=timezone.utc).timestamp()) + 7 * 24 * 3600,
                limit_window_seconds=604_800,
            ),
            secondary_window=None,
        ),
    )


async def _assert_rate_limited(account_id: str, *, expected_blocked_at: int | None = None) -> None:
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        assert account.status == AccountStatus.RATE_LIMITED
        assert account.reset_at is not None
        assert account.blocked_at is not None
        if expected_blocked_at is not None:
            assert account.blocked_at == expected_blocked_at


async def _assert_active(account_id: str) -> None:
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        assert account.status == AccountStatus.ACTIVE
        assert account.reset_at is None
        assert account.blocked_at is None


async def _patch_usage_fetch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    used_percent: float = 0.0,
    reset_at_from_account: str | None = None,
    plan_type: str = "pro",
) -> None:
    async def _fetch_usage(**_kwargs):
        reset_at = None
        if reset_at_from_account is not None:
            async with SessionLocal() as session:
                account = await session.get(Account, reset_at_from_account)
                assert account is not None
                reset_at = account.reset_at
        return await _fresh_weekly_usage(used_percent=used_percent, reset_at=reset_at, plan_type=plan_type)

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", _fetch_usage)


async def _patch_dashboard_redeem(
    monkeypatch: pytest.MonkeyPatch, *, code: str, windows_reset: int, api=reset_credits_api
) -> None:
    async def _fetch_credits(*_args, **_kwargs):
        return ResetCreditsResponse(
            credits=[ResetCreditItem(id="credit-weekly", status="available", expires_at="2030-01-01T00:00:00Z")],
            available_count=1,
        )

    async def _consume(_access_token, _account_id, _credit_id, **_kwargs):
        return ConsumeResetCreditResponse.model_validate(
            {"code": code, "windows_reset": windows_reset, "credit": {"id": "credit-weekly", "status": "redeemed"}}
        )

    monkeypatch.setattr(api, "fetch_reset_credits", _fetch_credits)
    monkeypatch.setattr(api, "consume_reset_credit", _consume)


async def _prime_dashboard_credit(account_id: str) -> None:
    await get_rate_limit_reset_credits_store().set(
        account_id,
        RateLimitResetCreditsSnapshot(
            available_count=1,
            nearest_expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc),
            credits=[ResetCreditItem(id="credit-weekly", status="available", expires_at="2030-01-01T00:00:00Z")],
        ),
    )


@pytest.mark.parametrize("path", ["service", "reset_credits_api"])
@pytest.mark.asyncio
async def test_confirmed_reset_credit_releases_weekly_primary_account(async_client, monkeypatch, path: str) -> None:
    account_id = await _blocked_account(async_client, f"release-{path}")
    await _patch_usage_fetch(monkeypatch)
    if path == "service":
        from app.modules.accounts import service as accounts_service_module

        async def _consume(*_args, **_kwargs):
            return ConsumeRateLimitResetCreditResponse(code="reset", windows_reset=1)

        monkeypatch.setattr(accounts_service_module, "consume_rate_limit_reset_credit", _consume)
        response = await async_client.post(f"/api/accounts/{account_id}/usage-reset-credits/consume")
    else:
        await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
        await _prime_dashboard_credit(account_id)
        response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_active(account_id)


@pytest.mark.parametrize("windows_reset", [0, 1])
@pytest.mark.asyncio
async def test_v1_reset_credit_releases_only_confirmed_weekly_reset(async_client, monkeypatch, windows_reset) -> None:
    account_id = await _blocked_account(async_client, f"release-v1-{windows_reset}")
    await _patch_usage_fetch(monkeypatch)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=windows_reset, api=proxy_api)
    settings = await async_client.put(
        "/api/settings",
        json={"stickyThreadsEnabled": False, "preferEarlierResetAccounts": False, "apiKeyAuthEnabled": True},
    )
    assert settings.status_code == 200, settings.text
    key = await async_client.post("/api/api-keys/", json={"name": "reset-credit-release"})
    assert key.status_code == 200, key.text

    response = await async_client.post(
        "/v1/reset-credit",
        headers={"Authorization": f"Bearer {key.json()['key']}"},
        json={"account_id": account_id, "redeem_id": "credit-weekly"},
    )

    assert response.status_code == 200, response.text
    if windows_reset:
        await _assert_active(account_id)
    else:
        await _assert_rate_limited(account_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("initially_stale", [False, True])
async def test_scheduler_auto_redeem_releases_weekly_primary_account(
    async_client, monkeypatch, initially_stale
) -> None:
    account_id = await _blocked_account(async_client, "release-auto-redeem")
    events: list[str] = []

    async def fetch_usage(**_kwargs):
        events.append("fetch")
        return await _fresh_weekly_usage(used_percent=100.0 if initially_stale and len(events) == 1 else 0.0)

    async def wake(*, chatgpt_account_id, **_kwargs):
        assert chatgpt_account_id == "weekly-release-auto-redeem"
        events.append("wake")
        return 200

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", fetch_usage)
    monkeypatch.setattr("app.modules.usage.updater.send_usage_probe", wake)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=240)).isoformat().replace("+00:00", "Z")

    async def _fetch_expiring_credit(*_args, **_kwargs):
        return ResetCreditsResponse(
            credits=[ResetCreditItem(id="credit-weekly", status="available", expires_at=expires_at)],
            available_count=1,
        )

    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
    await reset_credits_scheduler.refresh_reset_credits_for_accounts(
        accounts=[account],
        encryptor=TokenEncryptor(),
        store=get_rate_limit_reset_credits_store(),
        fetch_fn=_fetch_expiring_credit,
        auto_redeem_before_expiry=True,
        auto_redeem_window_seconds=300,
    )
    assert events == (["fetch", "wake", "fetch"] if initially_stale else ["fetch"])
    await _assert_active(account_id)


@pytest.mark.parametrize("code,windows_reset", [("nothing_to_reset", 0), ("reset", 0)])
@pytest.mark.asyncio
async def test_unconfirmed_reset_credit_does_not_release_account(
    async_client, monkeypatch, code, windows_reset
) -> None:
    account_id = await _blocked_account(async_client, f"no-confirm-{code}-{windows_reset}")
    await _patch_usage_fetch(monkeypatch)
    await _patch_dashboard_redeem(monkeypatch, code=code, windows_reset=windows_reset)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_rate_limited(account_id)


@pytest.mark.asyncio
async def test_confirmed_reset_with_exhausted_usage_keeps_account_rate_limited(async_client, monkeypatch) -> None:
    account_id = await _blocked_account(async_client, "still-exhausted")
    await _patch_usage_fetch(monkeypatch, used_percent=100.0)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_rate_limited(account_id)


@pytest.mark.parametrize(
    "case,block_kwargs",
    [
        ("unanchored-deadline", {"window_reset_offset": 60}),
        ("ambiguous-deadline", {"extra_windows": ("monthly",)}),
    ],
)
@pytest.mark.asyncio
async def test_confirmed_reset_does_not_release_block_not_bound_to_one_window(
    async_client, monkeypatch, case, block_kwargs
) -> None:
    # A deadline that matches no quota window (Retry-After, model-scoped
    # throttle) or more than one does not identify the window the credit reset.
    account_id = await _blocked_account(async_client, f"unbound-{case}", **block_kwargs)
    await _patch_usage_fetch(monkeypatch)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_rate_limited(account_id)


@pytest.mark.asyncio
async def test_confirmed_reset_does_not_release_when_blocked_window_did_not_move(async_client, monkeypatch) -> None:
    # Upstream reset some window, but the blocked window still reports the
    # persisted deadline, so its 429 is not shown to have ended.
    account_id = await _blocked_account(async_client, "window-unmoved")
    await _patch_usage_fetch(monkeypatch, reset_at_from_account=account_id)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_rate_limited(account_id)


@pytest.mark.asyncio
async def test_429_recorded_during_redemption_is_not_released(async_client, monkeypatch) -> None:
    # A newer 429 lands while the consume request is in flight; the redemption
    # started before it, so it cannot prove that block ended.
    account_id = await _blocked_account(async_client, "crossing-429")
    await _patch_usage_fetch(monkeypatch)
    await _prime_dashboard_credit(account_id)

    async def _fetch_credits(*_args, **_kwargs):
        return ResetCreditsResponse(
            credits=[ResetCreditItem(id="credit-weekly", status="available", expires_at="2030-01-01T00:00:00Z")],
            available_count=1,
        )

    new_block_marker: int | None = None

    async def _consume_with_crossing_429(*_args, **_kwargs):
        nonlocal new_block_marker
        new_block_marker = int(time.time())
        async with SessionLocal() as session:
            await session.execute(update(Account).where(Account.id == account_id).values(blocked_at=new_block_marker))
            await session.commit()
        return ConsumeResetCreditResponse.model_validate(
            {"code": "reset", "windows_reset": 1, "credit": {"id": "credit-weekly", "status": "redeemed"}}
        )

    monkeypatch.setattr(reset_credits_api, "fetch_reset_credits", _fetch_credits)
    monkeypatch.setattr(reset_credits_api, "consume_reset_credit", _consume_with_crossing_429)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    assert new_block_marker is not None
    await _assert_rate_limited(account_id, expected_blocked_at=new_block_marker)


@pytest.mark.asyncio
async def test_429_recorded_during_scheduler_auto_redeem_is_not_released(async_client, monkeypatch) -> None:
    # The scheduler's refresh reloads the account, so it sees the newer 429.
    # Only the pre-consume fence keeps that block from being lifted.
    account_id = await _blocked_account(async_client, "crossing-429-auto")
    await _patch_usage_fetch(monkeypatch)
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=240)).isoformat().replace("+00:00", "Z")

    async def _fetch_expiring_credit(*_args, **_kwargs):
        return ResetCreditsResponse(
            credits=[ResetCreditItem(id="credit-weekly", status="available", expires_at=expires_at)],
            available_count=1,
        )

    new_block_marker: int | None = None

    async def _consume_with_crossing_429(*_args, **_kwargs):
        nonlocal new_block_marker
        new_block_marker = int(time.time())
        async with SessionLocal() as session:
            await session.execute(update(Account).where(Account.id == account_id).values(blocked_at=new_block_marker))
            await session.commit()
        return ConsumeResetCreditResponse.model_validate(
            {"code": "reset", "windows_reset": 1, "credit": {"id": "credit-weekly", "status": "redeemed"}}
        )

    monkeypatch.setattr(reset_credits_api, "consume_reset_credit", _consume_with_crossing_429)
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
    await reset_credits_scheduler.refresh_reset_credits_for_accounts(
        accounts=[account],
        encryptor=TokenEncryptor(),
        store=get_rate_limit_reset_credits_store(),
        fetch_fn=_fetch_expiring_credit,
        auto_redeem_before_expiry=True,
        auto_redeem_window_seconds=300,
    )
    assert new_block_marker is not None
    await _assert_rate_limited(account_id, expected_blocked_at=new_block_marker)


@pytest.mark.asyncio
async def test_refresh_recorded_during_redemption_does_not_hide_blocked_window(async_client, monkeypatch) -> None:
    # An ordinary refresh lands while the consume request is in flight and
    # records the post-reset deadline first. The blocked window is still
    # identified from rows recorded before the redemption started.
    account_id = await _blocked_account(async_client, "intervening-refresh")
    await _patch_usage_fetch(monkeypatch)
    await _prime_dashboard_credit(account_id)

    async def _fetch_credits(*_args, **_kwargs):
        return ResetCreditsResponse(
            credits=[ResetCreditItem(id="credit-weekly", status="available", expires_at="2030-01-01T00:00:00Z")],
            available_count=1,
        )

    async def _consume_with_intervening_refresh(*_args, **_kwargs):
        async with SessionLocal() as session:
            session.add(
                UsageHistory(
                    account_id=account_id,
                    recorded_at=utcnow(),
                    window="primary",
                    used_percent=0.0,
                    reset_at=int(time.time()) + 7 * 24 * 3600,
                    window_minutes=10_080,
                )
            )
            await session.commit()
        return ConsumeResetCreditResponse.model_validate(
            {"code": "reset", "windows_reset": 1, "credit": {"id": "credit-weekly", "status": "redeemed"}}
        )

    monkeypatch.setattr(reset_credits_api, "fetch_reset_credits", _fetch_credits)
    monkeypatch.setattr(reset_credits_api, "consume_reset_credit", _consume_with_intervening_refresh)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_active(account_id)


@pytest.mark.asyncio
async def test_backdated_refresh_recorded_during_redemption_does_not_hide_blocked_window(
    async_client, monkeypatch
) -> None:
    # A replica with a slow clock records the post-reset deadline during the
    # consume call, with a recorded_at earlier than the redemption start. The
    # baseline is captured before the consume, so it is unaffected.
    account_id = await _blocked_account(async_client, "backdated-refresh")
    await _patch_usage_fetch(monkeypatch)
    await _prime_dashboard_credit(account_id)

    async def _fetch_credits(*_args, **_kwargs):
        return ResetCreditsResponse(
            credits=[ResetCreditItem(id="credit-weekly", status="available", expires_at="2030-01-01T00:00:00Z")],
            available_count=1,
        )

    async def _consume_with_backdated_refresh(*_args, **_kwargs):
        async with SessionLocal() as session:
            session.add(
                UsageHistory(
                    account_id=account_id,
                    recorded_at=utcnow() - timedelta(seconds=30),
                    window="primary",
                    used_percent=0.0,
                    reset_at=int(time.time()) + 7 * 24 * 3600,
                    window_minutes=10_080,
                )
            )
            await session.commit()
        return ConsumeResetCreditResponse.model_validate(
            {"code": "reset", "windows_reset": 1, "credit": {"id": "credit-weekly", "status": "redeemed"}}
        )

    monkeypatch.setattr(reset_credits_api, "fetch_reset_credits", _fetch_credits)
    monkeypatch.setattr(reset_credits_api, "consume_reset_credit", _consume_with_backdated_refresh)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_active(account_id)


@pytest.mark.asyncio
async def test_stale_row_from_an_older_fetch_does_not_make_the_block_ambiguous(async_client, monkeypatch) -> None:
    # Before upstream moved the weekly window into the primary slot it reported
    # it as secondary, with the same deadline. That older row is not part of
    # the newest fetch, so it does not count as a second matching window.
    account_id = await _blocked_account(async_client, "stale-secondary")
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None and account.blocked_at is not None
        session.add(
            UsageHistory(
                account_id=account_id,
                recorded_at=datetime.fromtimestamp(account.blocked_at + 27, timezone.utc).replace(tzinfo=None),
                window="secondary",
                used_percent=80.0,
                reset_at=account.reset_at,
                window_minutes=10_080,
            )
        )
        await session.commit()
    await _patch_usage_fetch(monkeypatch)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_active(account_id)


@pytest.mark.parametrize("code,windows_reset", [("already_redeemed", 1), ("reset", 0)])
@pytest.mark.asyncio
async def test_unconfirmed_accounts_api_redemption_does_not_release_account(
    async_client, monkeypatch, code, windows_reset
) -> None:
    from app.modules.accounts import service as accounts_service_module

    account_id = await _blocked_account(async_client, f"svc-no-confirm-{code}-{windows_reset}")
    await _patch_usage_fetch(monkeypatch)

    async def _consume(*_args, **_kwargs):
        return ConsumeRateLimitResetCreditResponse(code=code, windows_reset=windows_reset)

    monkeypatch.setattr(accounts_service_module, "consume_rate_limit_reset_credit", _consume)
    response = await async_client.post(f"/api/accounts/{account_id}/usage-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_rate_limited(account_id)


@pytest.mark.parametrize("path", ["service", "reset_credits_api"])
@pytest.mark.asyncio
async def test_failed_baseline_read_still_redeems_but_keeps_account_rate_limited(
    async_client, monkeypatch, path: str
) -> None:
    # The baseline read runs in its own session on both paths, so a failed
    # read cannot abort the request transaction the consume still uses.
    account_id = await _blocked_account(async_client, f"baseline-read-failed-{path}")
    await _patch_usage_fetch(monkeypatch)
    consumed: list[str] = []

    async def _fetch_credits(*_args, **_kwargs):
        return ResetCreditsResponse(
            credits=[ResetCreditItem(id="credit-weekly", status="available", expires_at="2030-01-01T00:00:00Z")],
            available_count=1,
        )

    async def _consume(_access_token, _account_id, credit_id, **_kwargs):
        consumed.append(credit_id)
        return ConsumeResetCreditResponse.model_validate(
            {"code": "reset", "windows_reset": 1, "credit": {"id": "credit-weekly", "status": "redeemed"}}
        )

    real_latest = BackgroundUsageRepository.latest_account_snapshot
    failures = {"left": 1}

    async def _latest_failing_once(self, *args, **kwargs):
        if failures["left"]:
            failures["left"] -= 1
            raise OperationalError("SELECT usage_history", {}, Exception("database is locked"))
        return await real_latest(self, *args, **kwargs)

    monkeypatch.setattr(BackgroundUsageRepository, "latest_account_snapshot", _latest_failing_once)
    if path == "service":
        from app.modules.accounts import service as accounts_service_module

        async def _consume_account_reset(*_args, **_kwargs):
            consumed.append("credit-weekly")
            return ConsumeRateLimitResetCreditResponse(code="reset", windows_reset=1)

        monkeypatch.setattr(accounts_service_module, "consume_rate_limit_reset_credit", _consume_account_reset)
        response = await async_client.post(f"/api/accounts/{account_id}/usage-reset-credits/consume")
    else:
        monkeypatch.setattr(reset_credits_api, "fetch_reset_credits", _fetch_credits)
        monkeypatch.setattr(reset_credits_api, "consume_reset_credit", _consume)
        await _prime_dashboard_credit(account_id)
        response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    assert failures["left"] == 0
    assert consumed == ["credit-weekly"]
    await _assert_rate_limited(account_id)


@pytest.mark.asyncio
async def test_confirmed_reset_credit_releases_account_with_reported_raw_plan_type(async_client, monkeypatch) -> None:
    # The #2602 report's seat: raw plan type, weekly window in the primary
    # slot, no secondary window. Plan normalization itself is #2511 / #2512.
    raw_plan = "self_serve_business_prolite"
    account_id = await _blocked_account(async_client, "raw-plan", plan_type=raw_plan)
    await _patch_usage_fetch(monkeypatch, plan_type=raw_plan)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_active(account_id)


@pytest.mark.parametrize("scenario", ["weekly", "older-secondary", "no-short-deadline"])
@pytest.mark.asyncio
async def test_confirmed_reset_credit_restores_same_live_balancer(async_client, monkeypatch, scenario: str) -> None:
    """A successful dashboard reset must recover the existing router, not only its DB row."""
    older_secondary = scenario == "older-secondary"
    from collections.abc import AsyncGenerator
    from contextlib import asynccontextmanager

    from app.modules.accounts.repository import AccountsRepository
    from app.modules.api_keys.repository import ApiKeysRepository
    from app.modules.proxy.load_balancer import LoadBalancer
    from app.modules.proxy.repo_bundle import ProxyRepositories
    from app.modules.proxy.sticky_repository import StickySessionsRepository
    from app.modules.request_logs.repository import RequestLogsRepository
    from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository

    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[ProxyRepositories]:
        async with SessionLocal() as session:
            yield ProxyRepositories(
                accounts=AccountsRepository(session),
                usage=UsageRepository(session),
                request_logs=RequestLogsRepository(session),
                sticky_sessions=StickySessionsRepository(session),
                api_keys=ApiKeysRepository(session),
                additional_usage=AdditionalUsageRepository(session),
            )

    account_id = await _blocked_account(
        async_client, "same-live-balancer", primary_minutes=300 if older_secondary else 10_080
    )
    balancer = LoadBalancer(repo_factory)
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        old_deadline = account.reset_at
    assert old_deadline is not None

    # Exercise the real 429 path so the same router retains its local cooldown.
    # Backdate only the event clock, avoiding sleeps while satisfying the
    # redemption fence that deliberately rejects a block in the consume second.
    refresh_started = utcnow()
    event_time = refresh_started.replace(tzinfo=timezone.utc).timestamp() - (2 if older_secondary else 10)
    with monkeypatch.context() as clock:
        clock.setattr("time.time", lambda: event_time)
        await balancer.mark_rate_limit(
            account, {"message": "Rate limit exceeded. Try again in 20m.", "resets_at": old_deadline}
        )
    blocked = await balancer.select_account(account_ids={account_id})
    assert blocked.account is None

    if older_secondary:

        async def fetch_primary_only(**_kwargs):
            # An older fetch can settle after the pre-consume baseline was read.
            async with SessionLocal() as session:
                session.add(
                    UsageHistory(
                        account_id=account_id,
                        window="secondary",
                        recorded_at=refresh_started - timedelta(seconds=3),
                        used_percent=10.0,
                        reset_at=old_deadline + 3600,
                        window_minutes=10_080,
                    )
                )
                await session.commit()
            payload = await _fresh_weekly_usage()
            assert payload.rate_limit and payload.rate_limit.primary_window
            payload.rate_limit.primary_window.limit_window_seconds = 18_000
            return payload

        monkeypatch.setattr("app.modules.usage.updater.utcnow", lambda: refresh_started)
        monkeypatch.setattr("app.modules.usage.updater.fetch_usage", fetch_primary_only)
    elif scenario == "no-short-deadline":

        async def fetch_without_short_deadline(**_kwargs):
            payload = await _fresh_weekly_usage()
            assert payload.rate_limit and payload.rate_limit.primary_window
            payload.rate_limit.secondary_window = payload.rate_limit.primary_window
            payload.rate_limit.primary_window = UsageWindow(used_percent=0, limit_window_seconds=18_000)
            return payload

        monkeypatch.setattr("app.modules.usage.updater.fetch_usage", fetch_without_short_deadline)
    else:
        await _patch_usage_fetch(monkeypatch)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_active(account_id)

    recovered = await balancer.select_account(account_ids={account_id})
    assert recovered.account is not None, recovered.error_message
    assert recovered.account.id == account_id
    await _assert_active(account_id)


@pytest.mark.parametrize(
    "protected_status", [AccountStatus.PAUSED, AccountStatus.REAUTH_REQUIRED, AccountStatus.DEACTIVATED]
)
@pytest.mark.asyncio
async def test_confirmed_reset_credit_preserves_concurrent_hard_block(
    async_client, monkeypatch, protected_status: AccountStatus
) -> None:
    account_id = await _blocked_account(async_client, f"protected-{protected_status.value}")
    await _patch_usage_fetch(monkeypatch)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)

    async def consume_with_concurrent_block(*_args, **_kwargs):
        async with SessionLocal() as session:
            await session.execute(
                update(Account)
                .where(Account.id == account_id)
                .values(status=protected_status, deactivation_reason="protected concurrent transition")
            )
            await session.commit()
        return ConsumeResetCreditResponse.model_validate(
            {"code": "reset", "windows_reset": 1, "credit": {"id": "credit-weekly", "status": "redeemed"}}
        )

    monkeypatch.setattr(reset_credits_api, "consume_reset_credit", consume_with_concurrent_block)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        assert account.status == protected_status
        assert account.deactivation_reason == "protected concurrent transition"


@pytest.mark.asyncio
async def test_failed_reset_credit_preserves_original_quota_block(async_client, monkeypatch) -> None:
    from app.core.clients.rate_limit_reset_credits import ConsumeResetCreditError

    account_id = await _blocked_account(async_client, "consume-failure")
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        before = (account.status, account.reset_at, account.blocked_at, account.deactivation_reason)

    async def fail_consume(*_args, **_kwargs):
        raise ConsumeResetCreditError(503, "Synthetic upstream consume failure")

    async def unexpected_refresh(**_kwargs):
        pytest.fail("Failed consume must not fetch a recovery snapshot")

    monkeypatch.setattr(reset_credits_api, "consume_reset_credit", fail_consume)
    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", unexpected_refresh)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code >= 400, response.text
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None
        assert (account.status, account.reset_at, account.blocked_at, account.deactivation_reason) == before


@pytest.mark.asyncio
async def test_relative_deadline_processing_delay_does_not_release_unrelated_429(async_client, monkeypatch) -> None:
    from app.modules.usage import updater

    account_id = await _blocked_account(async_client, "relative-deadline-delay")
    now = updater._now_epoch()
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None and account.reset_at is not None
        remaining = account.reset_at - now

    async def fetch_relative(**_kwargs):
        return UsagePayload(
            plan_type="pro",
            rate_limit=RateLimitPayload(
                primary_window=UsageWindow(
                    used_percent=0,
                    reset_after_seconds=remaining,
                    limit_window_seconds=604_800,
                )
            ),
        )

    monkeypatch.setattr(updater, "fetch_usage", fetch_relative)
    # Only the derived deadline moves: simulate processing after network receipt.
    monkeypatch.setattr(updater, "_now_epoch", lambda: now + 60)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_rate_limited(account_id)


@pytest.mark.parametrize("weekly_changed", [False, True])
@pytest.mark.asyncio
async def test_reset_matches_weekly_window_after_slot_moves(async_client, monkeypatch, weekly_changed: bool) -> None:
    account_id = await _blocked_account(async_client, "window-slot-move")
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None and account.reset_at is not None
        old_deadline = account.reset_at

    async def fetch(**_kwargs):
        return UsagePayload(
            plan_type="pro",
            rate_limit=RateLimitPayload(
                primary_window=UsageWindow(used_percent=0, reset_at=old_deadline - 3600, limit_window_seconds=18_000),
                secondary_window=UsageWindow(
                    used_percent=0,
                    reset_at=old_deadline + (3600 if weekly_changed else 0),
                    limit_window_seconds=604_800,
                ),
            ),
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", fetch)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    if weekly_changed:
        await _assert_active(account_id)
    else:
        await _assert_rate_limited(account_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("minutes", "omitted_window", "recovers"),
    [(10_080, False, True), (10_080, True, False), (300, False, False)],
    ids=["single-weekly", "missing-known-window", "single-short-window"],
)
async def test_reset_returned_only_in_secondary_slot(
    async_client, monkeypatch, minutes: int, omitted_window: bool, recovers: bool
) -> None:
    account_id = await _blocked_account(async_client, "secondary-only-credit", primary_minutes=minutes)
    async with SessionLocal() as session:
        baseline = (
            await session.execute(select(UsageHistory).where(UsageHistory.account_id == account_id))
        ).scalar_one()
        assert baseline.reset_at is not None
        old_deadline = baseline.reset_at
        if omitted_window:
            session.add(
                UsageHistory(
                    account_id=account_id,
                    recorded_at=baseline.recorded_at,
                    window="secondary",
                    used_percent=100,
                    reset_at=old_deadline + 600,
                    reset_at_is_absolute=True,
                    window_minutes=300,
                )
            )
            await session.commit()

    async def fetch(**_kwargs):
        return UsagePayload(
            plan_type="pro",
            rate_limit=RateLimitPayload(
                secondary_window=UsageWindow(
                    used_percent=0, reset_at=old_deadline + 3600, limit_window_seconds=minutes * 60
                ),
            ),
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", fetch)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    if recovers:
        await _assert_active(account_id)
    else:
        await _assert_rate_limited(account_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("secondary_deadline", [None, "future", "elapsed"])
async def test_omitted_exhausted_secondary_after_credit(async_client, monkeypatch, secondary_deadline) -> None:
    account_id = await _blocked_account(async_client, "omitted-secondary", primary_minutes=300)
    now = int(time.time())
    async with SessionLocal() as session:
        primary = (await session.scalars(select(UsageHistory).where(UsageHistory.account_id == account_id))).one()
        session.add(
            UsageHistory(
                account_id=account_id,
                window="secondary",
                used_percent=100,
                reset_at={"future": now + 600, "elapsed": now - 600}.get(secondary_deadline),
                window_minutes=10_080,
                recorded_at=primary.recorded_at,
            )
        )
        await session.commit()

    async def fetch(**_kwargs):
        return UsagePayload(
            plan_type="pro",
            rate_limit=RateLimitPayload(
                primary_window=UsageWindow(used_percent=0, reset_at=now + 4 * 86_400, limit_window_seconds=300 * 60)
            ),
        )

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", fetch)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    if secondary_deadline == "elapsed":
        await _assert_active(account_id)
    else:
        await _assert_rate_limited(account_id)


@pytest.mark.parametrize("cooldown_expired", [False, True], ids=["active-cooldown", "expired-cooldown"])
@pytest.mark.asyncio
async def test_newer_exhausted_live_usage_blocks_older_reset_poll(
    async_client, monkeypatch, cooldown_expired: bool
) -> None:
    from app.modules.usage.repository import UsageRepository, UsageWindowWrite

    account_id = await _blocked_account(async_client, f"newer-live-usage-{cooldown_expired}")
    fetch_started = utcnow() - timedelta(seconds=2)
    if cooldown_expired:
        expired_now = int(utcnow().replace(tzinfo=timezone.utc).timestamp())
        async with SessionLocal() as session:
            await session.execute(
                update(Account)
                .where(Account.id == account_id)
                .values(reset_at=expired_now - 60, blocked_at=expired_now - 3600)
            )
            await session.execute(
                update(UsageHistory).where(UsageHistory.account_id == account_id).values(reset_at=expired_now - 60)
            )
            await session.commit()

    async def fetch(**_kwargs):
        async with SessionLocal() as session:
            await UsageRepository(session).add_account_snapshot(
                account_id,
                [UsageWindowWrite(window="primary", used_percent=100, window_minutes=10_080)],
                recorded_at=fetch_started + timedelta(seconds=1),
            )
        return await _fresh_weekly_usage()

    monkeypatch.setattr("app.modules.usage.updater.utcnow", lambda: fetch_started)
    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", fetch)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    async with SessionLocal() as session:
        latest = await UsageRepository(session).latest_entry_for_account(account_id, window="primary")
        assert latest is not None and latest.used_percent == 100
    await _assert_rate_limited(account_id)


@pytest.mark.asyncio
async def test_identical_live_exhaustion_during_poll_keeps_reset_block(async_client, monkeypatch) -> None:
    from app.core.usage.live_snapshots import LiveRateLimitSnapshot, LiveUsageWindow
    from app.modules.usage import live_ingest
    from app.modules.usage.repository import UsageRepository

    account_id = await _blocked_account(async_client, "duplicate-exhaustion")
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None and account.reset_at is not None
        deadline = account.reset_at

    poll_started = utcnow() - timedelta(seconds=2)
    latest_live_at = poll_started + timedelta(seconds=1)
    observed_at = poll_started - timedelta(seconds=1)
    monkeypatch.setattr(live_ingest, "utcnow", lambda: observed_at)
    monkeypatch.setattr("app.modules.usage.updater.utcnow", lambda: poll_started)
    ingestor = live_ingest.LiveUsageIngestor(queue_size=8, write_min_interval_seconds=5.0)
    exhausted = LiveRateLimitSnapshot(LiveUsageWindow(100.0, 10_080, deadline), None, None, None, None)

    async def observe():
        ingestor.publish(exhausted, account_id=account_id)
        await ingestor._ingest(ingestor._queue.get_nowait())

    async def fetch(**_kwargs):
        nonlocal observed_at
        observed_at = latest_live_at
        await observe()
        return await _fresh_weekly_usage()

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", fetch)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    try:
        await observe()
        response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
        assert response.status_code == 200, response.text
        await _assert_rate_limited(account_id)
        async with SessionLocal() as session:
            latest = await UsageRepository(session).latest_entry_for_account(account_id, window="primary")
        assert latest is not None and latest.used_percent == 100 and latest.recorded_at == latest_live_at
    finally:
        await ingestor.stop()


@pytest.mark.parametrize("reset_offset", [-60, 60])
@pytest.mark.asyncio
async def test_relative_baseline_cannot_prove_reset_of_blocked_window(
    async_client, monkeypatch, reset_offset: int
) -> None:
    from app.modules.usage.updater import UsageUpdater

    account_id = await _blocked_account(async_client, f"relative-baseline-{reset_offset}")
    async with SessionLocal() as session:
        account = await session.get(Account, account_id)
        assert account is not None and account.reset_at is not None
        deadline = account.reset_at

    now = int(utcnow().replace(tzinfo=timezone.utc).timestamp())

    async def fetch_relative(**_kwargs):
        return UsagePayload(
            plan_type="pro",
            rate_limit=RateLimitPayload(
                primary_window=UsageWindow(
                    used_percent=1, reset_after_seconds=deadline - now, limit_window_seconds=604_800
                )
            ),
        )

    with monkeypatch.context() as clock:
        clock.setattr("app.modules.usage.updater._now_epoch", lambda: now)
        clock.setattr("app.modules.usage.updater.fetch_usage", fetch_relative)
        assert await UsageUpdater(BackgroundUsageRepository()).force_refresh(account)

    async def fetch_absolute(**_kwargs):
        return await _fresh_weekly_usage(reset_at=deadline + reset_offset)

    monkeypatch.setattr("app.modules.usage.updater.fetch_usage", fetch_absolute)
    await _patch_dashboard_redeem(monkeypatch, code="reset", windows_reset=1)
    await _prime_dashboard_credit(account_id)
    response = await async_client.post(f"/api/accounts/{account_id}/rate-limit-reset-credits/consume")
    assert response.status_code == 200, response.text
    await _assert_rate_limited(account_id)


@pytest.mark.asyncio
async def test_failed_recovery_status_update_leaves_dashboard_usage_reads_usable(async_client, monkeypatch) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.modules.accounts import service as accounts_service_module
    from app.modules.accounts.repository import AccountsRepository

    account_id = await _blocked_account(async_client, "recovery-update-failed")
    await _patch_usage_fetch(monkeypatch)

    async def _consume(*_args, **_kwargs):
        return ConsumeRateLimitResetCreditResponse(code="reset", windows_reset=1)

    monkeypatch.setattr(accounts_service_module, "consume_rate_limit_reset_credit", _consume)

    real_execute = AsyncSession.execute
    failed_sessions: set[int] = set()
    update_sessions: list[AsyncSession] = []

    async def _guard_execute(self: AsyncSession, *args, **kwargs):
        if id(self) in failed_sessions:
            raise OperationalError("SELECT", {}, Exception("current transaction is aborted"))
        return await real_execute(self, *args, **kwargs)

    async def _failing_update(self: AccountsRepository, *args, **kwargs):
        update_sessions.append(self.session)
        failed_sessions.add(id(self.session))
        raise OperationalError("UPDATE accounts", {}, Exception("canceling statement due to statement timeout"))

    monkeypatch.setattr(AsyncSession, "execute", _guard_execute)
    monkeypatch.setattr(AccountsRepository, "update_status_if_current", _failing_update)

    response = await async_client.post(f"/api/accounts/{account_id}/usage-reset-credits/consume")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["code"] == "reset"
    assert body["usageWritten"] is False
    assert body["accountStatusAfter"] == "rate_limited"
    assert body["primaryUsedPercentAfter"] == 0.0
    assert len(update_sessions) == 1
