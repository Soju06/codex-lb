from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timezone

import pytest
from sqlalchemy import select

import app.modules.proxy._load_balancer.sticky_selection as sticky_selection_module
import app.modules.proxy.service as proxy_module
from app.core.balancer import (
    HEALTH_TIER_DRAINING,
    HEALTH_TIER_HEALTHY,
    HEALTH_TIER_PROBING,
    AccountState,
)
from app.core.crypto import TokenEncryptor
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, StickySessionKind
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.proxy._load_balancer.types import RuntimeState
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.proxy.load_balancer import LoadBalancer
from app.modules.proxy.repo_bundle import ProxyRepositories
from app.modules.proxy.sticky_repository import StickySessionsRepository
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository

pytestmark = pytest.mark.integration

_WINNER_LOG_PREFIX = "Relative availability winner"


@asynccontextmanager
async def _repo_factory() -> AsyncIterator[ProxyRepositories]:
    async with SessionLocal() as session:
        yield ProxyRepositories(
            accounts=AccountsRepository(session),
            usage=UsageRepository(session),
            request_logs=RequestLogsRepository(session),
            sticky_sessions=StickySessionsRepository(session),
            api_keys=ApiKeysRepository(session),
            additional_usage=AdditionalUsageRepository(session),
        )


async def _seed(*specs: tuple[str, str, float, float]) -> None:
    """Seed ``(account_id, routing_policy, primary_used, secondary_used)`` accounts."""
    get_account_selection_cache().invalidate()
    encryptor = TokenEncryptor()
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        for account_id, routing_policy, primary_used, secondary_used in specs:
            await accounts_repo.upsert(
                Account(
                    id=account_id,
                    email=f"{account_id}@example.com",
                    plan_type="plus",
                    access_token_encrypted=encryptor.encrypt(f"access-{account_id}"),
                    refresh_token_encrypted=encryptor.encrypt(f"refresh-{account_id}"),
                    id_token_encrypted=encryptor.encrypt(f"id-{account_id}"),
                    last_refresh=now,
                    status=AccountStatus.ACTIVE,
                    deactivation_reason=None,
                    routing_policy=routing_policy,
                )
            )
            await usage_repo.add_entry(
                account_id=account_id,
                used_percent=primary_used,
                window="primary",
                reset_at=now_epoch + 3600,
                window_minutes=300,
                recorded_at=now,
            )
            await usage_repo.add_entry(
                account_id=account_id,
                used_percent=secondary_used,
                window="secondary",
                reset_at=now_epoch + 7 * 24 * 3600,
                window_minutes=10080,
                recorded_at=now,
            )


def _seed_errors(balancer: LoadBalancer, account_id: str) -> None:
    balancer._runtime[account_id] = RuntimeState(error_count=2, last_error_at=time.time())


class _SelectAccountSpy:
    """Call-through wrapper counting the deterministic fallback proof passes."""

    def __init__(self, real) -> None:
        self._real = real
        self.single_account_calls = 0

    def __call__(self, *args, **kwargs):
        if kwargs.get("routing_strategy") == "single_account":
            self.single_account_calls += 1
        return self._real(*args, **kwargs)


def _spy_select_account(monkeypatch) -> _SelectAccountSpy:
    spy = _SelectAccountSpy(sticky_selection_module.select_account)
    monkeypatch.setattr(sticky_selection_module, "select_account", spy)
    return spy


def _disable_usage_drain_exception(monkeypatch) -> None:
    monkeypatch.setattr(sticky_selection_module, "_is_usage_only_draining_burn_first", lambda state, *, now: False)


@pytest.mark.asyncio
async def test_fresh_request_selects_usage_draining_burn_first_with_healthy_fallback(db_setup):
    await _seed(("acc_bf", "burn_first", 10.0, 92.0), ("acc_normal", "normal", 5.0, 5.0))
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account()

    assert selection.account is not None
    assert selection.account.id == "acc_bf"
    assert balancer._runtime["acc_bf"].health_tier == HEALTH_TIER_DRAINING
    assert balancer._runtime["acc_normal"].health_tier == HEALTH_TIER_HEALTHY


@pytest.mark.asyncio
async def test_fresh_soft_sticky_key_without_mapping_selects_usage_draining_burn_first(db_setup):
    await _seed(("acc_bf", "burn_first", 10.0, 92.0), ("acc_normal", "normal", 5.0, 5.0))
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account("fresh-key", sticky_kind=StickySessionKind.PROMPT_CACHE)

    assert selection.account is not None
    assert selection.account.id == "acc_bf"


@pytest.mark.asyncio
async def test_error_draining_burn_first_is_excluded(db_setup):
    await _seed(("acc_bf", "burn_first", 10.0, 92.0), ("acc_normal", "normal", 5.0, 5.0))
    balancer = LoadBalancer(_repo_factory)
    _seed_errors(balancer, "acc_bf")

    selection = await balancer.select_account()

    assert selection.account is not None
    assert selection.account.id == "acc_normal"


@pytest.mark.asyncio
async def test_error_only_draining_burn_first_is_excluded(db_setup):
    await _seed(("acc_bf", "burn_first", 10.0, 10.0), ("acc_normal", "normal", 5.0, 5.0))
    balancer = LoadBalancer(_repo_factory)
    _seed_errors(balancer, "acc_bf")

    selection = await balancer.select_account()

    assert selection.account is not None
    assert selection.account.id == "acc_normal"


@pytest.mark.asyncio
async def test_burn_first_at_full_usage_is_excluded(db_setup):
    await _seed(("acc_bf", "burn_first", 100.0, 92.0), ("acc_normal", "normal", 5.0, 5.0))
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account()

    assert selection.account is not None
    assert selection.account.id == "acc_normal"


@pytest.mark.asyncio
async def test_burn_first_at_full_secondary_usage_is_excluded(db_setup):
    await _seed(("acc_bf", "burn_first", 10.0, 100.0), ("acc_normal", "normal", 5.0, 5.0))
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account()

    assert selection.account is not None
    assert selection.account.id == "acc_normal"


@pytest.mark.asyncio
async def test_sole_usage_draining_burn_first_routes_like_baseline(db_setup, monkeypatch):
    await _seed(("acc_bf", "burn_first", 10.0, 92.0))
    spy = _spy_select_account(monkeypatch)
    balancer = LoadBalancer(_repo_factory)

    with_exception = await balancer.select_account()
    assert spy.single_account_calls == 1  # fallback probe ran and found nothing

    _disable_usage_drain_exception(monkeypatch)
    baseline = await LoadBalancer(_repo_factory).select_account()

    assert with_exception.account is not None and baseline.account is not None
    assert with_exception.account.id == baseline.account.id == "acc_bf"


@pytest.mark.asyncio
async def test_filtered_fallback_does_not_change_candidate_pool(db_setup, monkeypatch):
    # Every normal account is draining, so no healthy fallback exists. Routing
    # must equal the same pool routed without the exception.
    await _seed(
        ("acc_bf", "burn_first", 10.0, 92.0),
        ("acc_normal_a", "normal", 5.0, 91.0),
        ("acc_normal_b", "normal", 92.0, 5.0),
    )
    results = []
    for disabled in (False, True):
        if disabled:
            _disable_usage_drain_exception(monkeypatch)
        selection = await LoadBalancer(_repo_factory).select_account()
        assert selection.account is not None
        results.append(selection.account.id)

    assert results[0] == results[1] == "acc_bf"


@pytest.mark.asyncio
async def test_excluded_fallback_leaves_pool_unchanged_after_failed_probe(db_setup, monkeypatch):
    await _seed(("acc_bf", "burn_first", 10.0, 92.0), ("acc_normal", "normal", 5.0, 5.0))
    spy = _spy_select_account(monkeypatch)

    selection = await LoadBalancer(_repo_factory).select_account(exclude_account_ids={"acc_normal"})

    assert selection.account is not None
    assert selection.account.id == "acc_bf"
    # The probe ran because a qualifying candidate exists, found no fallback,
    # and left the pool alone.
    assert spy.single_account_calls == 1


@pytest.mark.asyncio
async def test_no_qualifying_candidate_adds_no_fallback_probe(db_setup, monkeypatch):
    await _seed(
        ("acc_bf", "burn_first", 10.0, 10.0),
        ("acc_normal", "normal", 5.0, 5.0),
    )
    spy = _spy_select_account(monkeypatch)
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account()

    assert selection.account is not None
    assert selection.account.id == "acc_bf"
    assert spy.single_account_calls == 0


@pytest.mark.asyncio
async def test_qualifying_candidate_runs_exactly_one_fallback_probe(db_setup, monkeypatch):
    await _seed(("acc_bf", "burn_first", 10.0, 92.0), ("acc_normal", "normal", 5.0, 5.0))
    spy = _spy_select_account(monkeypatch)

    selection = await LoadBalancer(_repo_factory).select_account()

    assert selection.account is not None
    assert selection.account.id == "acc_bf"
    assert spy.single_account_calls == 1


@pytest.mark.asyncio
async def test_error_draining_burn_first_adds_no_fallback_probe(db_setup, monkeypatch):
    await _seed(("acc_bf", "burn_first", 10.0, 92.0), ("acc_normal", "normal", 5.0, 5.0))
    spy = _spy_select_account(monkeypatch)
    balancer = LoadBalancer(_repo_factory)
    _seed_errors(balancer, "acc_bf")

    await balancer.select_account()

    assert spy.single_account_calls == 0


@pytest.mark.asyncio
async def test_existing_soft_sticky_owner_is_not_rebound(db_setup):
    await _seed(("acc_bf", "burn_first", 10.0, 92.0), ("acc_normal", "normal", 5.0, 5.0))
    async with SessionLocal() as session:
        await StickySessionsRepository(session).upsert("owned-key", "acc_normal", kind=StickySessionKind.PROMPT_CACHE)
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account("owned-key", sticky_kind=StickySessionKind.PROMPT_CACHE)

    assert selection.account is not None
    assert selection.account.id == "acc_normal"
    async with SessionLocal() as session:
        owner = await StickySessionsRepository(session).get_account_id("owned-key", kind=StickySessionKind.PROMPT_CACHE)
    assert owner == "acc_normal"


@pytest.mark.asyncio
async def test_hard_continuity_owner_remains_the_only_eligible_account(db_setup, monkeypatch):
    await _seed(("acc_bf", "burn_first", 10.0, 92.0), ("acc_normal", "normal", 5.0, 5.0))
    spy = _spy_select_account(monkeypatch)
    balancer = LoadBalancer(_repo_factory)

    selection = await balancer.select_account(
        required_account_id="acc_normal",
        required_account_is_ownership_constraint=True,
        required_continuity_owner=True,
    )

    assert selection.account is not None
    assert selection.account.id == "acc_normal"
    assert spy.single_account_calls == 0


@pytest.mark.asyncio
async def test_required_account_request_does_not_apply_exception(db_setup, monkeypatch):
    await _seed(("acc_bf", "burn_first", 10.0, 92.0), ("acc_normal", "normal", 5.0, 5.0))
    spy = _spy_select_account(monkeypatch)

    selection = await LoadBalancer(_repo_factory).select_account(required_account_id="acc_normal")

    assert selection.account is not None
    assert selection.account.id == "acc_normal"
    assert spy.single_account_calls == 0


@pytest.mark.asyncio
async def test_unresolved_owner_request_is_not_fresh_unbound_routing(db_setup):
    await _seed(("acc_bf", "burn_first", 10.0, 92.0), ("acc_normal", "normal", 5.0, 5.0))

    selection = await LoadBalancer(_repo_factory).select_account(require_unambiguous_account=True)

    # Two candidate owners cannot be disambiguated: no account is picked at all.
    assert selection.account is None
    assert selection.error_code is not None


def _usage_draining_burn_first_state() -> AccountState:
    return AccountState(
        "acc_bf",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=92.0,
        health_tier=HEALTH_TIER_DRAINING,
        routing_policy="burn_first",
    )


def _healthy_normal_state() -> AccountState:
    return AccountState(
        "acc_normal",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        secondary_used_percent=5.0,
        routing_policy="normal",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky_key", [None, "fresh-key"])
async def test_fresh_soft_sticky_selection_honours_require_unambiguous_account(db_setup, sticky_key):
    # An unresolved ownership requirement with a multi-account pool only reaches
    # selection for tombstoned or abandoned continuity, so drive the sticky
    # selector directly with real states and a real sticky repository.
    balancer = LoadBalancer(_repo_factory)
    picks: dict[bool, str] = {}
    for require_unambiguous_account in (False, True):
        async with SessionLocal() as session:
            outcome = await balancer._select_with_stickiness(
                states=[_usage_draining_burn_first_state(), _healthy_normal_state()],
                account_map={},
                sticky_key=sticky_key,
                sticky_kind=StickySessionKind.PROMPT_CACHE if sticky_key else None,
                reallocate_sticky=False,
                require_unambiguous_account=require_unambiguous_account,
                sticky_max_age_seconds=None,
                prefer_earlier_reset_accounts=False,
                prefer_earlier_reset_window="secondary",
                routing_strategy="capacity_weighted",
                sticky_repo=StickySessionsRepository(session),
            )
        assert outcome.selection.account is not None
        picks[require_unambiguous_account] = outcome.selection.account.account_id

    assert picks == {False: "acc_bf", True: "acc_normal"}


@pytest.mark.asyncio
async def test_due_recovery_probe_keeps_precedence(db_setup):
    await _seed(
        ("acc_bf", "burn_first", 10.0, 92.0),
        ("acc_normal", "normal", 5.0, 5.0),
        ("acc_probe", "normal", 5.0, 5.0),
    )
    balancer = LoadBalancer(_repo_factory)
    balancer._runtime["acc_probe"] = RuntimeState(
        health_tier=HEALTH_TIER_PROBING,
        drain_entered_at=time.time() - 3600,
        last_selected_at=time.time() - 3600,
    )

    selection = await balancer.select_account()

    assert selection.account is not None
    assert selection.account.id == "acc_probe"


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["relative_availability", "usage_weighted", "capacity_weighted", "round_robin"])
async def test_weighted_strategies_return_the_single_drawn_winner(db_setup, caplog, strategy):
    await _seed(
        ("acc_bf", "burn_first", 10.0, 92.0),
        ("acc_normal_a", "normal", 5.0, 5.0),
        ("acc_normal_b", "normal", 6.0, 6.0),
    )
    balancer = LoadBalancer(_repo_factory)

    with caplog.at_level(logging.INFO, logger="app.core.balancer.logic"):
        selection = await balancer.select_account(routing_strategy=strategy)

    assert selection.account is not None
    assert selection.account.id == "acc_bf"
    winners = [r.getMessage() for r in caplog.records if r.getMessage().startswith(_WINNER_LOG_PREFIX)]
    if strategy == "relative_availability":
        assert len(winners) == 1
        assert "account=acc_bf " in winners[0]
    else:
        assert winners == []


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["sequential_drain", "reset_drain", "single_account"])
async def test_drain_strategies_never_consult_the_usage_drain_exception(db_setup, monkeypatch, strategy):
    await _seed(("acc_bf", "burn_first", 10.0, 92.0), ("acc_normal", "normal", 5.0, 5.0))
    consulted = 0
    real = sticky_selection_module._is_usage_only_draining_burn_first

    def spy(state, *, now):
        nonlocal consulted
        consulted += 1
        return real(state, now=now)

    monkeypatch.setattr(sticky_selection_module, "_is_usage_only_draining_burn_first", spy)
    with_exception = await LoadBalancer(_repo_factory).select_account(routing_strategy=strategy)
    _disable_usage_drain_exception(monkeypatch)
    baseline = await LoadBalancer(_repo_factory).select_account(routing_strategy=strategy)

    assert consulted == 0
    assert with_exception.account is not None and baseline.account is not None
    assert with_exception.account.id == baseline.account.id


def _import_payload(raw_account_id: str, email: str) -> dict[str, str]:
    import base64

    claims = {
        "email": email,
        "chatgpt_account_id": raw_account_id,
        "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"},
    }
    body = base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":")).encode()).rstrip(b"=").decode()
    auth = {
        "tokens": {
            "idToken": f"header.{body}.sig",
            "accessToken": "access-token",
            "refreshToken": "refresh-token",
            "accountId": raw_account_id,
        }
    }
    return {"auth_json": json.dumps(auth)}


async def _proxy_selected_raw_account(async_client, monkeypatch) -> str:
    for raw_id in ("raw_bf_drain", "raw_normal_ok"):
        files = {
            "auth_json": (
                "auth.json",
                _import_payload(raw_id, f"{raw_id}@example.com")["auth_json"],
                "application/json",
            )
        }
        response = await async_client.post("/api/accounts/import", files=files)
        assert response.status_code == 200

    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    async with SessionLocal() as session:
        accounts = {a.email: a for a in (await session.execute(select(Account))).scalars()}
        burn_first = accounts["raw_bf_drain@example.com"]
        normal = accounts["raw_normal_ok@example.com"]
        burn_first.routing_policy = "burn_first"
        await session.commit()
        usage_repo = UsageRepository(session)
        for account, secondary in ((burn_first, 92.0), (normal, 5.0)):
            for window, minutes, used, reset in (
                ("primary", 300, 10.0, now_epoch + 3600),
                ("secondary", 10080, secondary, now_epoch + 7 * 24 * 3600),
            ):
                await usage_repo.add_entry(
                    account_id=account.id,
                    used_percent=used,
                    window=window,
                    reset_at=reset,
                    window_minutes=minutes,
                    recorded_at=now,
                )
    get_account_selection_cache().invalidate()

    seen: list[str] = []

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, base_url, raise_for_status, kwargs
        seen.append(account_id)
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_burn_first_drain",'
            '"object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={"model": "gpt-5.5", "instructions": "", "input": [], "stream": True},
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    assert len(seen) == 1
    return seen[0]


@pytest.mark.asyncio
async def test_proxy_route_spends_usage_draining_burn_first_account(async_client, monkeypatch):
    assert await _proxy_selected_raw_account(async_client, monkeypatch) == "raw_bf_drain"
