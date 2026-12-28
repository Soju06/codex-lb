from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Collection
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

import app.modules.proxy.load_balancer as load_balancer_module
from app.core.balancer import (
    ERROR_BACKOFF_THRESHOLD,
    HEALTH_TIER_PROBING,
    PERMANENT_FAILURE_CODES,
    AccountState,
    evaluate_routing_pool,
    select_account,
)
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, StickySession, StickySessionKind, UsageHistory
from app.modules.accounts.repository import AccountsRepository
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.proxy._load_balancer.quota_selection import weekly_quota
from app.modules.proxy._load_balancer.sticky_selection import _select_account_preferring_budget_safe
from app.modules.proxy._load_balancer.types import MAX_SELECTION_ATTEMPTS
from app.modules.proxy.account_cache import AccountSelectionCache
from app.modules.proxy.load_balancer import AccountConcurrencyCaps, AccountSelection, LoadBalancer
from app.modules.proxy.repo_bundle import ProxyRepositories
from app.modules.proxy.selection_errors import selection_failure_response
from app.modules.proxy.sticky_repository import StickyOwnerLookup, StickySessionsRepository
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.usage.mappers import usage_history_to_window_row
from app.modules.usage.repository import AccountUsageLimitSnapshot, AdditionalUsageRepository, UsageRepository
from tests.simulation.virtual_time import VirtualClock

pytestmark = pytest.mark.unit

_CONCURRENCY_CAPS = AccountConcurrencyCaps(response_create_limit=1, stream_limit=1)


@pytest.fixture(autouse=True)
def _isolate_runtime_globals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(load_balancer_module, "get_settings", lambda: SimpleNamespace(circuit_breaker_enabled=False))
    monkeypatch.setattr(load_balancer_module, "set_normal", lambda: None)
    monkeypatch.setattr(load_balancer_module, "set_degraded", lambda _reason: None)


@pytest.fixture
def selection_cache() -> AccountSelectionCache:
    return AccountSelectionCache(ttl_seconds=60)


def _account(account_id: str, *, security_work_authorized: bool = False) -> Account:
    return Account(
        id=account_id,
        chatgpt_account_id=f"workspace-{account_id}",
        email=f"{account_id}@example.com",
        plan_type="plus",
        access_token_encrypted=b"access",
        refresh_token_encrypted=b"refresh",
        id_token_encrypted=b"id",
        last_refresh=datetime.now(UTC),
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
        security_work_authorized=security_work_authorized,
    )


def _usage_row(
    row_id: int,
    account_id: str,
    *,
    window: str,
    used_percent: float,
) -> UsageHistory:
    now = datetime.now(UTC)
    window_minutes = {"primary": 300, "secondary": 10_080, "monthly": 43_200}[window]
    return UsageHistory(
        id=row_id,
        account_id=account_id,
        recorded_at=now,
        window=window,
        used_percent=used_percent,
        reset_at=int(now.timestamp()) + window_minutes * 60,
        window_minutes=window_minutes,
    )


class _AccountsRepository:
    def __init__(self, accounts: list[Account]) -> None:
        self.accounts = accounts
        self.list_calls = 0

    async def list_accounts(self) -> list[Account]:
        self.list_calls += 1
        return list(self.accounts)

    async def update_status_if_current(
        self,
        account_id: str,
        status: AccountStatus,
        deactivation_reason: str | None = None,
        reset_at: int | None = None,
        blocked_at: int | None = None,
        **_expected: Any,
    ) -> bool:
        account = next((candidate for candidate in self.accounts if candidate.id == account_id), None)
        if account is None:
            return False
        account.status = status
        account.deactivation_reason = deactivation_reason
        account.reset_at = reset_at
        account.blocked_at = blocked_at
        return True


class _UsageRepository:
    def __init__(
        self,
        *,
        accounts: list[Account],
        primary: dict[str, UsageHistory] | None = None,
        secondary: dict[str, UsageHistory] | None = None,
        monthly: dict[str, UsageHistory] | None = None,
    ) -> None:
        self.accounts = accounts
        self.rows = {
            "primary": primary or {},
            "secondary": secondary or {},
            "monthly": monthly or {},
        }
        self.calls = {"primary": 0, "secondary": 0, "monthly": 0}
        self.snapshot_calls = 0

    async def latest_by_account(
        self,
        window: str | None = None,
        *,
        account_ids: Collection[str] | None = None,
    ) -> dict[str, UsageHistory]:
        del account_ids
        key = window or "primary"
        self.calls[key] += 1
        return dict(self.rows[key])

    async def account_usage_limit_snapshot(self, account_id: str) -> AccountUsageLimitSnapshot | None:
        self.snapshot_calls += 1
        account = next((candidate for candidate in self.accounts if candidate.id == account_id), None)
        if account is None:
            return None
        return AccountUsageLimitSnapshot(
            status=account.status,
            enabled=bool(account.usage_limit_enabled),
            limit_percent=account.usage_limit_percent,
            plan_type=account.plan_type,
            primary=(
                usage_history_to_window_row(self.rows["primary"][account_id])
                if account_id in self.rows["primary"]
                else None
            ),
            secondary=(
                usage_history_to_window_row(self.rows["secondary"][account_id])
                if account_id in self.rows["secondary"]
                else None
            ),
            monthly=(
                usage_history_to_window_row(self.rows["monthly"][account_id])
                if account_id in self.rows["monthly"]
                else None
            ),
        )


class _StickySessionsRepository:
    def __init__(self) -> None:
        self.account_id: str | None = None
        self.updated_at: datetime | None = None
        self.get_calls = 0

    async def get_account_id(self, *args: Any, **kwargs: Any) -> str | None:
        del args, kwargs
        self.get_calls += 1
        return self.account_id

    async def get_account_id_and_abandonment(self, *args: Any, **kwargs: Any) -> StickyOwnerLookup:
        del args, kwargs
        self.get_calls += 1
        return StickyOwnerLookup(
            account_id=self.account_id, continuity_abandoned=False, observed_updated_at=self.updated_at
        )

    async def upsert(
        self,
        key: str,
        account_id: str,
        *,
        kind: StickySessionKind,
    ) -> StickySession:
        self.account_id = account_id
        self.updated_at = utcnow()
        return StickySession(key=key, account_id=account_id, kind=kind)

    async def delete(self, *args: Any, **kwargs: Any) -> bool:
        del args, kwargs
        self.account_id = None
        self.updated_at = None
        return True

    async def write_probe_affinity(
        self,
        key: str,
        account_id: str,
        *,
        kind: StickySessionKind,
        observed: StickyOwnerLookup,
        updated_at: datetime,
    ) -> bool:
        if (self.account_id, self.updated_at) != (observed.account_id, observed.observed_updated_at):
            return False
        await self.upsert(key, account_id, kind=kind)
        self.updated_at = updated_at
        return True

    async def restore_if_current(
        self,
        key: str,
        *,
        kind: StickySessionKind,
        expected_account_id: str,
        expected_updated_at: datetime,
        observed: StickyOwnerLookup,
    ) -> bool:
        del kind
        if not key or self.account_id != expected_account_id or self.updated_at != expected_updated_at:
            return False
        self.account_id = observed.account_id
        self.updated_at = observed.observed_updated_at
        return True


@asynccontextmanager
async def _repositories(
    accounts: _AccountsRepository,
    usage: _UsageRepository,
    sticky_sessions: _StickySessionsRepository,
) -> AsyncGenerator[ProxyRepositories]:
    yield ProxyRepositories(
        accounts=cast(AccountsRepository, accounts),
        usage=cast(UsageRepository, usage),
        request_logs=cast(RequestLogsRepository, object()),
        sticky_sessions=cast(StickySessionsRepository, sticky_sessions),
        api_keys=cast(ApiKeysRepository, object()),
        additional_usage=cast(AdditionalUsageRepository, object()),
    )


def _balancer(
    accounts: list[Account],
    cache: AccountSelectionCache,
    *,
    primary: dict[str, UsageHistory] | None = None,
    secondary: dict[str, UsageHistory] | None = None,
    monthly: dict[str, UsageHistory] | None = None,
) -> tuple[LoadBalancer, _AccountsRepository, _UsageRepository, _StickySessionsRepository]:
    accounts_repo = _AccountsRepository(accounts)
    usage_repo = _UsageRepository(accounts=accounts, primary=primary, secondary=secondary, monthly=monthly)
    sticky_repo = _StickySessionsRepository()
    balancer = LoadBalancer(lambda: _repositories(accounts_repo, usage_repo, sticky_repo))
    balancer._selection_inputs_cache = cache
    return balancer, accounts_repo, usage_repo, sticky_repo


async def _select_with_lease(balancer: LoadBalancer, *, sticky: bool) -> AccountSelection:
    return await balancer.select_account(
        "contract-session" if sticky else None,
        sticky_kind=StickySessionKind.PROMPT_CACHE if sticky else None,
        sticky_max_age_seconds=600 if sticky else None,
        routing_strategy="usage_weighted",
        lease_kind="stream",
        estimated_lease_tokens=42.0,
        concurrency_caps=_CONCURRENCY_CAPS,
    )


@pytest.mark.asyncio
async def test_public_selection_returns_a_detached_success(selection_cache: AccountSelectionCache) -> None:
    persisted = _account("contract-success")
    balancer, _, _, _ = _balancer([persisted], selection_cache)

    selection = await balancer.select_account(routing_strategy="usage_weighted")

    assert selection.account is not None
    assert selection.account.id == persisted.id
    assert selection.account is not persisted
    assert selection.error_message is None
    assert selection.error_code is None
    assert selection.lease is None

    selection.account.email = "mutated@example.com"
    assert persisted.email == "contract-success@example.com"


@pytest.mark.asyncio
async def test_public_selection_surfaces_fair_share_denial_shape(
    selection_cache: AccountSelectionCache,
) -> None:
    account = _account("contract-fair-share-denied")
    balancer, _, _, _ = _balancer([account], selection_cache)
    # Pool capacity is 1 (one account, stream cap 1). A pre-loaded runtime puts
    # the requester at 2 in-flight streams: congested at threshold 100
    # (2 * 100 >= 1 * 100) and over its share of max(2, 1 // 1) = 2.
    balancer._runtime[account.id] = load_balancer_module.RuntimeState(
        inflight_streams=2,
        stream_key_inflight={"k1": 2},
    )

    selection = await balancer.select_account(
        routing_strategy="usage_weighted",
        lease_kind="stream",
        concurrency_caps=_CONCURRENCY_CAPS,
        api_key_id="k1",
        api_key_stream_fair_share_threshold_pct=100,
    )

    assert selection.account is None
    assert selection.lease is None
    assert selection.error_code == "api_key_stream_fair_share"
    assert selection.error_message is not None
    assert "fair share" in selection.error_message


@pytest.mark.asyncio
async def test_soft_sticky_spills_over_when_capped_owner_cooldown_expires_during_draw(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.proxy._load_balancer import sticky_selection

    owner, sibling = _account("capped-soft-owner"), _account("available-sibling")
    balancer, _, _, sticky = _balancer([owner, sibling], selection_cache)
    sticky.account_id = owner.id
    cooldown_end = time.time() + 30
    balancer._runtime[owner.id] = load_balancer_module.RuntimeState(inflight_streams=1, cooldown_until=cooldown_end)

    def draw_after_cooldown(states, *args, **kwargs):
        kwargs["now"] = cooldown_end + 1
        return select_account(states, *args, **kwargs)

    monkeypatch.setattr(sticky_selection, "select_account", draw_after_cooldown)

    selection = await _select_with_lease(balancer, sticky=True)
    try:
        assert selection.account is not None
        assert selection.account.id == sibling.id
        assert sticky.account_id == owner.id
    finally:
        await balancer.release_account_lease(selection.lease)


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "sticky"])
@pytest.mark.parametrize(
    ("candidate_status", "expected_error_code"),
    [
        (AccountStatus.ACTIVE, "api_key_stream_fair_share"),
        (AccountStatus.PAUSED, "account_usage_limit_reached"),
    ],
    ids=["routable", "paused"],
)
async def test_public_fair_share_uses_only_routable_usage_eligible_capacity(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
    sticky: bool,
    candidate_status: AccountStatus,
    expected_error_code: str,
) -> None:
    eligible = _account(f"contract-fair-share-eligible-{sticky}-{candidate_status.value}")
    limited = _account(f"contract-fair-share-limited-{sticky}")
    limited.usage_limit_enabled = True
    limited.usage_limit_percent = 10.0
    balancer, _, _, _ = _balancer(
        [eligible, limited],
        selection_cache,
        primary={
            eligible.id: _usage_row(20, eligible.id, window="primary", used_percent=5.0),
            limited.id: _usage_row(21, limited.id, window="primary", used_percent=10.0),
        },
    )
    selection_inputs = await balancer._load_selection_inputs(model=None)
    # Inject PAUSED after fresh-load prefiltering to exercise selection-path eligibility.
    next(account for account in selection_inputs.accounts if account.id == eligible.id).status = candidate_status
    monkeypatch.setattr(balancer, "_load_selection_inputs", AsyncMock(return_value=selection_inputs))
    balancer._runtime[eligible.id] = load_balancer_module.RuntimeState(
        inflight_streams=3,
        stream_key_inflight={"requester": 2, "other": 1},
    )

    selection = await balancer.select_account(
        "contract-fair-share-sticky" if sticky else None,
        sticky_kind=StickySessionKind.PROMPT_CACHE if sticky else None,
        sticky_max_age_seconds=600 if sticky else None,
        routing_strategy="usage_weighted",
        lease_kind="stream",
        concurrency_caps=AccountConcurrencyCaps(response_create_limit=4, stream_limit=4),
        api_key_id="requester",
        api_key_stream_fair_share_threshold_pct=50,
    )

    assert selection.account is None
    assert selection.error_code == expected_error_code


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "sticky"])
async def test_public_fair_share_counts_backoff_candidates_under_pool_wide_backoff(
    selection_cache: AccountSelectionCache,
    sticky: bool,
) -> None:
    nearer_backoff = _account(f"contract-fair-share-backoff-nearer-{sticky}")
    farther_backoff = _account(f"contract-fair-share-backoff-farther-{sticky}")
    balancer, _, _, _ = _balancer([nearer_backoff, farther_backoff], selection_cache)
    now = datetime.now(UTC).timestamp()
    # Both accounts are in transient error backoff, so no candidate is
    # routable right now, yet selection can still admit through controlled
    # backoff fallback. Pool capacity is 8 (2 accounts x stream cap 4); the
    # pool is congested at threshold 50 (7 x 100 >= 8 x 50) and the requester
    # holds 4 streams against a fair share of max(2, 8 // 2) = 4, so the new
    # stream must be denied by fair share instead of slipping through the
    # backoff fallback.
    balancer._runtime[nearer_backoff.id] = load_balancer_module.RuntimeState(
        error_count=3,
        last_error_at=now - 10,
        inflight_streams=4,
        stream_key_inflight={"other": 3, "requester": 1},
    )
    balancer._runtime[farther_backoff.id] = load_balancer_module.RuntimeState(
        error_count=3,
        last_error_at=now,
        inflight_streams=3,
        stream_key_inflight={"requester": 3},
    )

    selection = await balancer.select_account(
        "contract-fair-share-backoff-sticky" if sticky else None,
        sticky_kind=StickySessionKind.PROMPT_CACHE if sticky else None,
        sticky_max_age_seconds=600 if sticky else None,
        routing_strategy="usage_weighted",
        lease_kind="stream",
        concurrency_caps=AccountConcurrencyCaps(response_create_limit=4, stream_limit=4),
        api_key_id="requester",
        api_key_stream_fair_share_threshold_pct=50,
    )

    assert selection.account is None
    assert selection.error_code == "api_key_stream_fair_share"


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "sticky"])
async def test_public_fair_share_ignores_usage_limited_counters_when_admitting(
    selection_cache: AccountSelectionCache,
    sticky: bool,
) -> None:
    eligible = _account(f"contract-fair-share-admit-eligible-{sticky}")
    limited = _account(f"contract-fair-share-admit-limited-{sticky}")
    limited.usage_limit_enabled = True
    limited.usage_limit_percent = 10.0
    balancer, _, _, _ = _balancer(
        [eligible, limited],
        selection_cache,
        primary={
            eligible.id: _usage_row(30, eligible.id, window="primary", used_percent=5.0),
            limited.id: _usage_row(31, limited.id, window="primary", used_percent=10.0),
        },
    )
    balancer._runtime[limited.id] = load_balancer_module.RuntimeState(
        inflight_streams=6,
        stream_key_inflight={"requester": 3, "other": 3},
    )

    selection = await balancer.select_account(
        "contract-fair-share-admit-sticky" if sticky else None,
        sticky_kind=StickySessionKind.PROMPT_CACHE if sticky else None,
        sticky_max_age_seconds=600 if sticky else None,
        routing_strategy="usage_weighted",
        lease_kind="stream",
        concurrency_caps=AccountConcurrencyCaps(response_create_limit=3, stream_limit=3),
        api_key_id="requester",
        api_key_stream_fair_share_threshold_pct=100,
    )

    assert selection.account is not None
    assert selection.account.id == eligible.id
    assert selection.error_code is None


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "sticky"])
@pytest.mark.parametrize(
    ("candidate_status", "candidate_in_backoff", "expected_error_code"),
    [
        (AccountStatus.ACTIVE, False, "account_stream_cap"),
        (AccountStatus.PAUSED, False, "account_usage_limit_reached"),
        (AccountStatus.ACTIVE, True, "account_stream_cap"),
    ],
    ids=["routable-capped", "paused-capped", "backoff-capped"],
)
async def test_public_account_caps_consider_only_routable_usage_eligible_peers(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
    sticky: bool,
    candidate_status: AccountStatus,
    candidate_in_backoff: bool,
    expected_error_code: str,
) -> None:
    candidate = _account(f"contract-cap-candidate-{sticky}-{candidate_status.value}")
    limited = _account(f"contract-cap-limited-{sticky}-{candidate_status.value}")
    limited.usage_limit_enabled = True
    limited.usage_limit_percent = 10.0
    balancer, _, _, _ = _balancer(
        [candidate, limited],
        selection_cache,
        primary={
            candidate.id: _usage_row(43, candidate.id, window="primary", used_percent=5.0),
            limited.id: _usage_row(44, limited.id, window="primary", used_percent=10.0),
        },
    )
    selection_inputs = await balancer._load_selection_inputs(model=None)
    cached_candidate = next(account for account in selection_inputs.accounts if account.id == candidate.id)
    cached_candidate.status = candidate_status
    monkeypatch.setattr(balancer, "_load_selection_inputs", AsyncMock(return_value=selection_inputs))
    balancer._runtime[candidate.id] = load_balancer_module.RuntimeState(
        inflight_streams=1,
        error_count=3 if candidate_in_backoff else 0,
        last_error_at=datetime.now(UTC).timestamp() if candidate_in_backoff else None,
    )

    selection = await balancer.select_account(
        "contract-cap-sticky" if sticky else None,
        sticky_kind=StickySessionKind.PROMPT_CACHE if sticky else None,
        sticky_max_age_seconds=600 if sticky else None,
        routing_strategy="usage_weighted",
        lease_kind="stream",
        concurrency_caps=_CONCURRENCY_CAPS,
    )

    assert selection.account is None
    assert selection.error_code == expected_error_code
    assert cached_candidate.status is candidate_status
    assert (
        next(account for account in selection_inputs.accounts if account.id == limited.id).status
        is AccountStatus.ACTIVE
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "sticky"])
async def test_public_account_caps_retain_under_cap_backoff_fallback(
    selection_cache: AccountSelectionCache,
    sticky: bool,
) -> None:
    capped = _account(f"contract-cap-healthy-{sticky}")
    nearer_backoff = _account(f"contract-cap-nearer-backoff-{sticky}")
    farther_backoff = _account(f"contract-cap-farther-backoff-{sticky}")
    balancer, _, _, _ = _balancer([capped, nearer_backoff, farther_backoff], selection_cache)
    now = datetime.now(UTC).timestamp()
    balancer._runtime[capped.id] = load_balancer_module.RuntimeState(inflight_streams=1)
    balancer._runtime[nearer_backoff.id] = load_balancer_module.RuntimeState(
        error_count=3,
        last_error_at=now - 10,
    )
    balancer._runtime[farther_backoff.id] = load_balancer_module.RuntimeState(
        error_count=3,
        last_error_at=now - 5,
    )

    selection = await balancer.select_account(
        "contract-cap-backoff-sticky" if sticky else None,
        sticky_kind=StickySessionKind.PROMPT_CACHE if sticky else None,
        sticky_max_age_seconds=600 if sticky else None,
        routing_strategy="usage_weighted",
        lease_kind="stream",
        concurrency_caps=_CONCURRENCY_CAPS,
    )

    assert selection.account is not None
    assert selection.account.id == nearer_backoff.id
    assert selection.error_code is None


@pytest.mark.asyncio
@pytest.mark.parametrize("other_block", ["usage_limit", "paused"])
async def test_public_backoff_fallback_cannot_reintroduce_usage_limited_accounts(
    selection_cache: AccountSelectionCache,
    other_block: str,
) -> None:
    limited = _account(f"contract-backoff-limited-{other_block}")
    limited.usage_limit_enabled = True
    limited.usage_limit_percent = 10.0
    other = _account(f"contract-backoff-other-{other_block}")
    primary = {
        limited.id: _usage_row(41, limited.id, window="primary", used_percent=10.0),
    }
    if other_block == "usage_limit":
        other.usage_limit_enabled = True
        other.usage_limit_percent = 10.0
        primary[other.id] = _usage_row(42, other.id, window="primary", used_percent=10.0)
    else:
        other.status = AccountStatus.PAUSED

    balancer, _, _, _ = _balancer([limited, other], selection_cache, primary=primary)
    now = datetime.now(UTC).timestamp()
    balancer._runtime[limited.id] = load_balancer_module.RuntimeState(error_count=3, last_error_at=now)
    if other_block == "usage_limit":
        balancer._runtime[other.id] = load_balancer_module.RuntimeState(error_count=3, last_error_at=now)

    selection = await balancer.select_account(routing_strategy="usage_weighted")

    assert selection.account is None
    assert selection.error_code == "account_usage_limit_reached"


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky_kind", [None, StickySessionKind.PROMPT_CACHE, StickySessionKind.CODEX_SESSION])
@pytest.mark.parametrize(
    "upstream_status",
    [AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED],
    ids=["rate-limited", "quota-exceeded"],
)
async def test_public_exhaustion_envelope_wins_when_account_also_reaches_local_cap(
    selection_cache: AccountSelectionCache,
    sticky_kind: StickySessionKind | None,
    upstream_status: AccountStatus,
) -> None:
    exhausted = _account(f"contract-upstream-and-local-{upstream_status}-{sticky_kind}")
    exhausted.status = upstream_status
    exhausted.usage_limit_enabled = True
    exhausted.usage_limit_percent = 100.0
    usage = _usage_row(50, exhausted.id, window="primary", used_percent=100.0)
    exhausted.reset_at = usage.reset_at
    balancer, _, _, sticky_repo = _balancer(
        [exhausted],
        selection_cache,
        primary={exhausted.id: usage},
    )
    if sticky_kind is StickySessionKind.CODEX_SESSION:
        sticky_repo.account_id = exhausted.id

    selection = await balancer.select_account(
        "contract-upstream-local-sticky" if sticky_kind is not None else None,
        sticky_kind=sticky_kind,
        sticky_max_age_seconds=600 if sticky_kind is StickySessionKind.PROMPT_CACHE else None,
        routing_strategy="usage_weighted",
    )
    status_code, payload = selection_failure_response(selection)

    assert selection.error_code == "usage_limit_reached"
    assert selection.resets_at == usage.reset_at
    assert status_code == 429
    assert payload["error"] == {
        "message": selection.error_message,
        "type": "usage_limit_reached",
        "code": "usage_limit_reached",
        "resets_at": usage.reset_at,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("lease_kind", [None, "stream"])
@pytest.mark.parametrize("observe_only", [False, True])
async def test_public_opportunistic_selection_preserves_local_usage_limit_code(
    selection_cache: AccountSelectionCache,
    observe_only: bool,
    lease_kind,
) -> None:
    limited = _account("contract-opportunistic-local-limit")
    limited.usage_limit_enabled = True
    limited.usage_limit_percent = 10.0
    balancer, _, _, _ = _balancer(
        [limited],
        selection_cache,
        primary={limited.id: _usage_row(60, limited.id, window="primary", used_percent=10.0)},
    )

    balancer._runtime[limited.id] = load_balancer_module.RuntimeState(inflight_streams=1, inflight_response_creates=1)

    selection = await balancer.check_opportunistic_admission(
        model=None,
        lease_kind=lease_kind,
        concurrency_caps=_CONCURRENCY_CAPS,
        observe_only=observe_only,
        account_ids=None,
        prefer_earlier_reset_accounts=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert selection.account is None
    assert selection.error_code == "account_usage_limit_reached"


@pytest.mark.asyncio
@pytest.mark.parametrize("observe_only", [False, True])
async def test_public_opportunistic_mixed_policy_pool_preserves_local_usage_limit_code(
    selection_cache: AccountSelectionCache,
    observe_only: bool,
) -> None:
    limited = _account("contract-opportunistic-mixed-limited")
    limited.routing_policy = "burn_first"
    limited.usage_limit_enabled = True
    limited.usage_limit_percent = 10.0
    preserve = _account("contract-opportunistic-mixed-preserve")
    preserve.routing_policy = "preserve"
    balancer, _, _, _ = _balancer(
        [limited, preserve],
        selection_cache,
        primary={limited.id: _usage_row(61, limited.id, window="primary", used_percent=10.0)},
        secondary={limited.id: _usage_row(62, limited.id, window="secondary", used_percent=10.0)},
    )

    selection = await balancer.check_opportunistic_admission(
        model=None,
        observe_only=observe_only,
        account_ids=None,
        prefer_earlier_reset_accounts=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert selection.account is None
    assert selection.error_code == "account_usage_limit_reached"


@pytest.mark.asyncio
@pytest.mark.parametrize("observe_only", [False, True])
async def test_public_opportunistic_limit_error_requires_causal_block(
    selection_cache: AccountSelectionCache,
    observe_only: bool,
) -> None:
    limited_preserve = _account("contract-opportunistic-noncausal-limited")
    limited_preserve.routing_policy = "preserve"
    limited_preserve.usage_limit_enabled = True
    limited_preserve.usage_limit_percent = 95.0
    normal = _account("contract-opportunistic-noncausal-normal")
    balancer, _, _, _ = _balancer(
        [limited_preserve, normal],
        selection_cache,
        primary={
            limited_preserve.id: _usage_row(63, limited_preserve.id, window="primary", used_percent=96.0),
            normal.id: _usage_row(64, normal.id, window="primary", used_percent=96.0),
        },
        secondary={
            limited_preserve.id: _usage_row(65, limited_preserve.id, window="secondary", used_percent=96.0),
            normal.id: _usage_row(66, normal.id, window="secondary", used_percent=96.0),
        },
    )

    selection = await balancer.check_opportunistic_admission(
        model=None,
        observe_only=observe_only,
        account_ids=None,
        prefer_earlier_reset_accounts=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert selection.account is None
    assert selection.error_code == "opportunistic_burn_window_closed"
    assert selection.error_message == (
        "opportunistic burn window closed: no expendable account has emergency foreground reserve"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["scope", "exclusion", "security"])
async def test_public_selection_applies_candidate_gates(
    selection_cache: AccountSelectionCache,
    gate: str,
) -> None:
    ordinary = _account("contract-ordinary")
    authorized = _account("contract-authorized", security_work_authorized=True)
    primary = {
        ordinary.id: _usage_row(10, ordinary.id, window="primary", used_percent=5.0),
        authorized.id: _usage_row(11, authorized.id, window="primary", used_percent=60.0),
    }
    secondary = {
        ordinary.id: _usage_row(12, ordinary.id, window="secondary", used_percent=10.0),
        authorized.id: _usage_row(13, authorized.id, window="secondary", used_percent=10.0),
    }
    balancer, _, _, _ = _balancer(
        [ordinary, authorized],
        selection_cache,
        primary=primary,
        secondary=secondary,
    )

    unfiltered = await balancer.select_account(routing_strategy="usage_weighted")
    assert unfiltered.account is not None and unfiltered.account.id == ordinary.id

    if gate == "scope":
        filtered = await balancer.select_account(
            account_ids={authorized.id},
            routing_strategy="usage_weighted",
        )
    elif gate == "exclusion":
        filtered = await balancer.select_account(
            exclude_account_ids={ordinary.id},
            routing_strategy="usage_weighted",
        )
    else:
        filtered = await balancer.select_account(
            require_security_work_authorized=True,
            routing_strategy="usage_weighted",
        )

    assert filtered.account is not None and filtered.account.id == authorized.id


@pytest.mark.asyncio
async def test_owner_usage_authorization_uses_committed_policy_instead_of_cached_inputs(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _account("contract-owner-policy-read-race")
    owner.usage_limit_enabled = True
    owner.usage_limit_percent = 10.0
    balancer, accounts_repo, _, _ = _balancer(
        [owner],
        selection_cache,
        primary={owner.id: _usage_row(1, owner.id, window="primary", used_percent=5.0)},
    )
    await balancer._load_selection_inputs(model=None)
    accounts_repo.accounts[0].usage_limit_percent = 1.0
    selection_cache.invalidate()

    async def fail_cached_read(**_kwargs):
        pytest.fail("Fresh owner authorization must not use cached selection inputs")

    monkeypatch.setattr(balancer, "_load_selection_inputs", fail_cached_read)
    authorization = await balancer.authorize_account_fresh(owner.id)

    assert not authorization.allowed
    assert authorization.usage_limit_state is not None
    assert authorization.usage_limit_state.value == "reached"


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [None, StickySessionKind.PROMPT_CACHE, StickySessionKind.CODEX_SESSION])
@pytest.mark.parametrize(
    ("owner_status", "owner_usage", "peer_usage", "exhausted"),
    [
        (AccountStatus.QUOTA_EXCEEDED, 100.0, 100.0, True),
        (AccountStatus.RATE_LIMITED, 100.0, 100.0, True),
        (AccountStatus.QUOTA_EXCEEDED, 100.0, 10.0, False),
        (AccountStatus.RATE_LIMITED, 10.0, 100.0, False),
        (AccountStatus.PAUSED, 100.0, 100.0, False),
        (AccountStatus.REAUTH_REQUIRED, 100.0, 100.0, False),
    ],
)
async def test_pinned_exhaustion_requires_usage_evidence_for_owner_and_pool(
    selection_cache: AccountSelectionCache,
    sticky: StickySessionKind | None,
    owner_status: AccountStatus,
    owner_usage: float,
    peer_usage: float,
    exhausted: bool,
) -> None:
    owner, peer = _account("owner"), _account("peer")
    owner.status = owner_status
    if owner_status == AccountStatus.REAUTH_REQUIRED:
        owner.deactivation_reason = PERMANENT_FAILURE_CODES["token_revoked"]
    if peer_usage == 100.0:
        peer.status = AccountStatus.QUOTA_EXCEEDED
    first_reset = int(datetime.now(UTC).timestamp()) + 3600
    owner.reset_at = first_reset + 900
    primary = {
        owner.id: _usage_row(1, owner.id, window="primary", used_percent=owner_usage),
        peer.id: _usage_row(2, peer.id, window="primary", used_percent=peer_usage),
    }
    primary[owner.id].reset_at = owner.reset_at
    primary[peer.id].reset_at = first_reset
    balancer, _, _, sticky_repo = _balancer([owner, peer], selection_cache, primary=primary)
    sticky_repo.account_id = owner.id

    selection = await balancer.select_account(
        sticky_key="pinned" if sticky else None,
        sticky_kind=sticky,
        required_account_id=owner.id,
        required_continuity_owner=True,
        lease_kind="stream",
    )

    assert selection.account is None
    assert selection.lease is None
    if sticky == StickySessionKind.CODEX_SESSION:
        assert sticky_repo.account_id == owner.id
    if exhausted:
        assert selection.error_code == "usage_limit_reached"
        assert selection.resets_at == first_reset
    else:
        assert selection.error_code in {"continuity_owner_unavailable", "hard_affinity_saturated"}
        assert selection.resets_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mapped", [False, True])
@pytest.mark.parametrize(
    "peer_quota", ["exhausted", "short", "paid_short", "subscription", "credits", "unknown", "old_weekly"]
)
async def test_weekly_first_pinned_quota_requires_no_remaining_funding(
    selection_cache: AccountSelectionCache, peer_quota: str, mapped: bool
) -> None:
    owner, peer = _account("owner"), _account("peer")
    owner.status = AccountStatus.QUOTA_EXCEEDED
    primary: dict[str, UsageHistory] = {}
    secondary = {owner.id: _usage_row(1, owner.id, window="secondary", used_percent=100.0)}
    if peer_quota != "unknown":
        used = 20.0 if peer_quota in {"subscription", "short", "old_weekly"} else 100.0
        usage = _usage_row(2, peer.id, window="secondary", used_percent=used)
        usage.credits_has = peer_quota in {"credits", "paid_short"}
        usage.credits_balance = 50.0 if usage.credits_has else 0.0
        secondary[peer.id] = usage
    if peer_quota == "exhausted":
        peer.status = AccountStatus.QUOTA_EXCEEDED
    if peer_quota in {"short", "paid_short", "old_weekly"}:
        peer.status = AccountStatus.RATE_LIMITED
        row = _usage_row(3, peer.id, window="primary", used_percent=100.0)
        if peer_quota == "old_weekly":
            row.window_minutes = 10_080
            row.recorded_at -= timedelta(seconds=60)
        primary[peer.id] = row
        peer.reset_at = row.reset_at
    balancer, _, _, sticky_repo = _balancer([owner, peer], selection_cache, primary=primary, secondary=secondary)
    if mapped:
        sticky_repo.account_id = owner.id

    selection = await balancer.select_account(
        routing_strategy="weekly_first",
        sticky_key="pinned" if mapped else None,
        sticky_kind=StickySessionKind.CODEX_SESSION if mapped else None,
        required_account_id=owner.id,
        required_continuity_owner=True,
    )

    assert selection.account is None
    assert selection.lease is None
    if mapped:
        assert sticky_repo.account_id == owner.id
        assert sticky_repo.updated_at is None
    if peer_quota in {"exhausted", "short", "paid_short"}:
        assert selection.error_code == "usage_limit_reached"
        assert selection.exhausted_owner_id == owner.id
        assert selection.resets_at == (secondary[owner.id].reset_at if peer_quota == "exhausted" else peer.reset_at)
    else:
        assert selection.error_code == ("hard_affinity_saturated" if mapped else "continuity_owner_unavailable")
        assert selection.resets_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mapped", [False, True])
@pytest.mark.parametrize("window", ["owner_weekly", "peer_weekly", "peer_short"])
@pytest.mark.parametrize("elapsed", [0.999, 1.0], ids=["before-reset", "at-reset"])
async def test_weekly_first_rechecks_pinned_quota_at_selection(
    selection_cache: AccountSelectionCache, monkeypatch: pytest.MonkeyPatch, mapped: bool, window: str, elapsed: float
) -> None:
    owner, peer = _account("owner"), _account("peer")
    owner.status = peer.status = AccountStatus.QUOTA_EXCEEDED
    owner_weekly = _usage_row(1, owner.id, window="secondary", used_percent=100.0)
    peer_weekly = _usage_row(2, peer.id, window="secondary", used_percent=100.0)
    expiring = owner_weekly if window == "owner_weekly" else peer_weekly
    primary: dict[str, UsageHistory] = {}
    if window == "peer_short":
        peer.status = AccountStatus.RATE_LIMITED
        peer_weekly.used_percent = 20.0
        expiring = _usage_row(3, peer.id, window="primary", used_percent=100.0)
        primary[peer.id] = expiring
    clock = VirtualClock(epoch_value=int(time.time()))
    expiring.reset_at = int(clock.time()) + 1
    owner.reset_at = owner_weekly.reset_at
    peer.reset_at = primary.get(peer.id, peer_weekly).reset_at
    balancer, _, _, sticky_repo = _balancer(
        [owner, peer], selection_cache, primary=primary, secondary={owner.id: owner_weekly, peer.id: peer_weekly}
    )
    balancer._clock = clock
    if mapped:
        sticky_repo.account_id = owner.id
    evaluate = balancer._evaluate_weekly_first_selection_inputs

    async def advance_after_filtering(*args: Any, **kwargs: Any) -> tuple[load_balancer_module.SelectionInputs, bool]:
        snapshot = await evaluate(*args, **kwargs)
        clock.step_to(elapsed)
        return snapshot

    monkeypatch.setattr(balancer, "_evaluate_weekly_first_selection_inputs", advance_after_filtering)
    selection = await balancer.select_account(
        routing_strategy="weekly_first",
        sticky_key="pinned" if mapped else None,
        sticky_kind=StickySessionKind.CODEX_SESSION if mapped else None,
        required_account_id=owner.id,
        required_continuity_owner=True,
    )

    assert selection.account is None and selection.lease is None
    if mapped:
        assert sticky_repo.account_id == owner.id and sticky_repo.updated_at is None
    if elapsed < 1:
        assert selection.error_code == "usage_limit_reached"
        assert selection.resets_at == expiring.reset_at
    else:
        assert selection.error_code == ("hard_affinity_saturated" if mapped else "continuity_owner_unavailable")
        assert selection.resets_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("primary_full", [False, True])
async def test_pinned_quota_credits_cover_only_the_long_window_during_cooldown(
    selection_cache: AccountSelectionCache, primary_full: bool
) -> None:
    owner, peer = _account("owner"), _account("peer")
    owner.status = AccountStatus.QUOTA_EXCEEDED
    peer.status = AccountStatus.RATE_LIMITED
    now = int(datetime.now(UTC).timestamp())
    peer.blocked_at = now - 10
    peer.reset_at = now + 290
    short = _usage_row(1, peer.id, window="primary", used_percent=100.0 if primary_full else 10.0)
    weekly = _usage_row(2, peer.id, window="secondary", used_percent=100.0)
    weekly.credits_has = True
    weekly.credits_balance = 50.0
    balancer, _, _, _ = _balancer(
        [owner, peer],
        selection_cache,
        primary={peer.id: short},
        secondary={owner.id: _usage_row(3, owner.id, window="secondary", used_percent=100.0), peer.id: weekly},
    )

    selection = await balancer.select_account(required_account_id=owner.id, required_continuity_owner=True)

    assert selection.account is None
    assert selection.error_code == ("usage_limit_reached" if primary_full else "continuity_owner_unavailable")
    assert selection.resets_at == (short.reset_at if primary_full else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("known_reset", [False, True])
async def test_pinned_quota_ignores_reset_of_unexhausted_short_window(
    selection_cache: AccountSelectionCache, known_reset: bool
) -> None:
    owner = _account("owner")
    owner.status = AccountStatus.QUOTA_EXCEEDED
    primary = _usage_row(1, owner.id, window="primary", used_percent=10.0)
    weekly = _usage_row(2, owner.id, window="secondary", used_percent=100.0)
    weekly.reset_at = int(datetime.now(UTC).timestamp()) + 3600 if known_reset else None
    owner.reset_at = weekly.reset_at
    balancer, _, _, _ = _balancer([owner], selection_cache, primary={owner.id: primary}, secondary={owner.id: weekly})

    selection = await balancer.select_account(required_account_id=owner.id, required_continuity_owner=True)

    assert selection.account is None
    assert selection.error_code == "usage_limit_reached"
    assert selection.resets_at == weekly.reset_at


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["single_account", "api_key", "blocked_owner", "unknown_reset"])
async def test_pinned_quota_uses_only_eligible_evidence(selection_cache: AccountSelectionCache, scope: str) -> None:
    owner, peer = _account("owner"), _account("peer")
    owner.status = AccountStatus.QUOTA_EXCEEDED
    usage = _usage_row(1, owner.id, window="secondary", used_percent=100.0)
    owner.reset_at = usage.reset_at
    if scope == "blocked_owner":
        owner.deactivation_reason = PERMANENT_FAILURE_CODES["token_revoked"]
    if scope == "unknown_reset":
        usage.reset_at = None
    balancer, _, _, _ = _balancer([owner, peer], selection_cache, secondary={owner.id: usage})

    selection = await balancer.select_account(
        routing_strategy="single_account" if scope == "single_account" else "usage_weighted",
        required_account_id=owner.id,
        required_continuity_owner=scope != "single_account",
        account_ids=None if scope == "single_account" else {owner.id},
    )

    assert selection.account is None
    if scope == "blocked_owner":
        assert selection.error_code == "continuity_owner_unavailable"
        assert selection.resets_at is None
    else:
        assert selection.error_code == "usage_limit_reached"
        assert selection.resets_at == usage.reset_at
        if scope == "unknown_reset":
            assert "resets_at" not in selection_failure_response(selection)[1]["error"]


@pytest.mark.asyncio
async def test_usage_capped_exhausted_continuity_owner_retains_owner_error(
    selection_cache: AccountSelectionCache,
) -> None:
    owner = _account("contract-exhausted-capped-owner")
    owner.status = AccountStatus.QUOTA_EXCEEDED
    owner.reset_at = int(datetime.now(UTC).timestamp()) + 3600
    owner.usage_limit_enabled = True
    owner.usage_limit_percent = 10.0
    peer = _account("contract-healthy-peer")
    balancer, _, _, _ = _balancer(
        [owner, peer],
        selection_cache,
        primary={owner.id: _usage_row(1, owner.id, window="primary", used_percent=100.0)},
    )

    selection = await balancer.select_account(
        required_account_id=owner.id,
        required_continuity_owner=True,
        routing_strategy="capacity_weighted",
        allow_usage_exhaustion_error=False,
    )

    assert selection.account is None
    assert selection.error_code == load_balancer_module.CONTINUITY_OWNER_UNAVAILABLE
    assert selection_failure_response(selection)[0] == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("account_ids", "expected_ids"),
    [(None, ["paused", "unauthorized", "ineligible"]), ([], []), (["ineligible"], ["ineligible"])],
)
async def test_list_continuity_owner_candidates_filters_only_assignment(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
    account_ids: list[str] | None,
    expected_ids: list[str],
) -> None:
    paused = _account("paused", security_work_authorized=True)
    paused.status = AccountStatus.PAUSED
    unauthorized = _account("unauthorized")
    ineligible = _account("ineligible")
    ineligible.plan_type = "free"
    ineligible.status = AccountStatus.QUOTA_EXCEEDED
    balancer, accounts_repo, usage_repo, sticky_repo = _balancer([paused, unauthorized, ineligible], selection_cache)
    load_inputs = AsyncMock(side_effect=AssertionError("Owner lookup must not load routing inputs"))
    monkeypatch.setattr(balancer, "_load_selection_inputs", load_inputs)
    acquire_lease = AsyncMock(side_effect=AssertionError("Owner lookup must not acquire leases"))
    monkeypatch.setattr(balancer, "acquire_account_lease", acquire_lease)

    candidates = await balancer.list_continuity_owner_candidates(account_ids=account_ids)

    assert [account.id for account in candidates] == expected_ids
    assert all(candidate is not original for candidate in candidates for original in accounts_repo.accounts)
    load_inputs.assert_not_awaited()
    acquire_lease.assert_not_awaited()
    assert usage_repo.calls == {"primary": 0, "secondary": 0, "monthly": 0}
    assert sticky_repo.get_calls == 0


@pytest.mark.asyncio
async def test_list_continuity_owner_candidates_returns_fresh_detached_snapshots(
    selection_cache: AccountSelectionCache,
) -> None:
    owner = _account("owner")
    balancer, accounts_repo, _, _ = _balancer([owner], selection_cache)

    first = await balancer.list_continuity_owner_candidates()
    first[0].status = AccountStatus.DEACTIVATED
    assert owner.status == AccountStatus.ACTIVE

    owner.status = AccountStatus.PAUSED
    second_owner = _account("second")
    accounts_repo.accounts.append(second_owner)
    second = await balancer.list_continuity_owner_candidates()

    assert accounts_repo.list_calls == 2
    assert [account.id for account in second] == ["owner", "second"]
    assert second[0].status == AccountStatus.PAUSED
    assert first[0].status == AccountStatus.DEACTIVATED
    assert second[0] is not owner
    assert second[0] is not first[0]


@pytest.mark.asyncio
async def test_required_continuity_owner_miss_does_not_mark_healthy_pool_degraded(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unavailable_owner = _account("contract-required-owner")
    unavailable_owner.status = AccountStatus.QUOTA_EXCEEDED
    available_alternate = _account("contract-available-alternate")
    balancer, _, _, _ = _balancer(
        [unavailable_owner, available_alternate],
        selection_cache,
    )
    degraded_reasons: list[str] = []
    normal_calls: list[bool] = []
    monkeypatch.setattr(load_balancer_module, "set_degraded", degraded_reasons.append)
    monkeypatch.setattr(load_balancer_module, "set_normal", lambda: normal_calls.append(True))

    selection = await balancer.select_account(
        required_account_id=unavailable_owner.id,
        required_continuity_owner=True,
        lease_kind="stream",
    )

    assert selection.account is None
    assert selection.error_message == "No available accounts"
    assert selection.error_code == load_balancer_module.CONTINUITY_OWNER_UNAVAILABLE
    assert degraded_reasons == []
    assert normal_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("required_continuity_owner", [False, True], ids=["ownership-constraint", "continuity-owner"])
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "sticky"])
async def test_required_continuity_owner_in_transient_backoff_is_still_admitted(
    selection_cache: AccountSelectionCache,
    required_continuity_owner: bool,
    sticky: bool,
) -> None:
    """The unbound path narrows to the owner, so its backoff must not kill the turn.

    ``run_unbound_selection_path`` calls ``_prepare_sticky_selection_states``
    with ``required_account_id``, which leaves a pool of exactly one account.
    A bounded transient backoff on that owner then empties the pool and the
    turn dies as ``continuity_owner_unavailable`` even though the account is
    ACTIVE and merely serving a backoff it would leave in seconds.
    """
    owner = _account("contract-backoff-owner")
    available_alternate = _account("contract-backoff-alternate")
    balancer, _, _, _ = _balancer([owner, available_alternate], selection_cache)
    balancer._runtime[owner.id] = load_balancer_module.RuntimeState(
        error_count=5,
        last_error_at=time.time() - 1.0,
    )

    selection = await balancer.select_account(
        "contract-owner-with-soft-key" if sticky else None,
        sticky_kind=StickySessionKind.PROMPT_CACHE if sticky else None,
        required_account_id=owner.id,
        required_account_is_ownership_constraint=not required_continuity_owner,
        required_continuity_owner=required_continuity_owner,
        lease_kind="stream",
    )

    assert selection.account is not None
    assert selection.account.id == owner.id
    assert selection.error_code is None


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "soft-sticky"])
@pytest.mark.parametrize("routing_strategy", ["usage_weighted", "single_account"])
async def test_non_owner_account_restrictions_respect_transient_backoff(
    selection_cache: AccountSelectionCache,
    sticky: bool,
    routing_strategy: load_balancer_module.RoutingStrategy,
) -> None:
    preferred = _account("contract-backed-off-preference")
    alternate = _account("contract-healthy-alternate")
    balancer, _, _, sticky_repo = _balancer([preferred, alternate], selection_cache)
    if sticky:
        sticky_repo.account_id = preferred.id
    balancer._runtime[preferred.id] = load_balancer_module.RuntimeState(
        error_count=5,
        last_error_at=time.time() - 1.0,
    )
    sticky_key = "contract-soft-preference" if sticky else None
    sticky_kind = StickySessionKind.PROMPT_CACHE if sticky else None

    selected = await balancer.select_account(
        sticky_key,
        sticky_kind=sticky_kind,
        required_account_id=preferred.id,
        routing_strategy=routing_strategy,
    )
    assert selected.account is None

    if routing_strategy == "usage_weighted":
        fallback = await balancer.select_account(sticky_key, sticky_kind=sticky_kind, routing_strategy=routing_strategy)
        assert fallback.account is not None and fallback.account.id == alternate.id


@pytest.mark.asyncio
async def test_unbound_sole_account_respects_transient_backoff(selection_cache: AccountSelectionCache) -> None:
    account = _account("contract-only-backed-off-account")
    balancer, _, _, _ = _balancer([account], selection_cache)
    balancer._runtime[account.id] = load_balancer_module.RuntimeState(
        error_count=5,
        last_error_at=time.time() - 1.0,
    )

    selected = await balancer.select_account()
    assert selected.account is None


@pytest.mark.asyncio
async def test_proven_sticky_owner_in_transient_backoff_is_still_admitted(
    selection_cache: AccountSelectionCache,
) -> None:
    owner = _account("contract-backoff-sticky-owner")
    alternate = _account("contract-backoff-sticky-alternate")
    balancer, _, _, sticky_repo = _balancer([owner, alternate], selection_cache)
    sticky_repo.account_id = owner.id
    balancer._runtime[owner.id] = load_balancer_module.RuntimeState(
        error_count=5,
        last_error_at=time.time() - 1.0,
    )

    selected = await balancer.select_account("contract-hard-owner", sticky_kind=StickySessionKind.CODEX_SESSION)
    assert selected.account is not None and selected.account.id == owner.id
    assert sticky_repo.account_id == owner.id


@pytest.mark.asyncio
async def test_required_continuity_owner_paused_still_fails_closed(
    selection_cache: AccountSelectionCache,
) -> None:
    owner = _account("contract-paused-owner")
    owner.status = AccountStatus.PAUSED
    available_alternate = _account("contract-paused-alternate")
    balancer, _, _, _ = _balancer([owner, available_alternate], selection_cache)

    selection = await balancer.select_account(
        required_account_id=owner.id,
        required_continuity_owner=True,
        lease_kind="stream",
    )

    assert selection.account is None
    assert selection.error_code == load_balancer_module.CONTINUITY_OWNER_UNAVAILABLE


@pytest.mark.asyncio
async def test_deleted_required_continuity_owner_returns_typed_miss_without_global_health_change(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    available_alternate = _account("contract-deleted-owner-alternate")
    balancer, _, _, _ = _balancer([available_alternate], selection_cache)
    degraded_reasons: list[str] = []
    normal_calls: list[bool] = []
    monkeypatch.setattr(load_balancer_module, "set_degraded", degraded_reasons.append)
    monkeypatch.setattr(load_balancer_module, "set_normal", lambda: normal_calls.append(True))

    selection = await balancer.select_account(
        required_account_id="contract-deleted-owner",
        required_continuity_owner=True,
        lease_kind="stream",
    )

    assert selection.account is None
    assert selection.error_message == "Required continuity owner account no longer exists"
    assert selection.error_code == load_balancer_module.CONTINUITY_OWNER_UNAVAILABLE
    assert selection.continuity_owner_no_longer_exists is True
    assert degraded_reasons == []
    assert normal_calls == []


@pytest.mark.asyncio
async def test_opportunistic_required_owner_miss_preserves_continuity_classification(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unavailable_owner = _account("contract-opportunistic-required-owner")
    unavailable_owner.status = AccountStatus.QUOTA_EXCEEDED
    available_alternate = _account("contract-opportunistic-available-alternate")
    balancer, _, _, _ = _balancer(
        [unavailable_owner, available_alternate],
        selection_cache,
    )
    degraded_reasons: list[str] = []
    normal_calls: list[bool] = []
    monkeypatch.setattr(load_balancer_module, "set_degraded", degraded_reasons.append)
    monkeypatch.setattr(load_balancer_module, "set_normal", lambda: normal_calls.append(True))

    selection = await balancer.select_account(
        required_account_id=unavailable_owner.id,
        required_continuity_owner=True,
        lease_kind="stream",
        traffic_class=load_balancer_module.TRAFFIC_CLASS_OPPORTUNISTIC,
    )

    assert selection.account is None
    assert selection.error_message == "No available accounts"
    assert selection.error_code == load_balancer_module.CONTINUITY_OWNER_UNAVAILABLE
    assert degraded_reasons == []
    assert normal_calls == []


@pytest.mark.asyncio
async def test_opportunistic_policy_block_is_not_classified_as_owner_unavailable(
    selection_cache: AccountSelectionCache,
) -> None:
    preserve_owner = _account("contract-opportunistic-preserve-owner")
    preserve_owner.routing_policy = "preserve"
    available_alternate = _account("contract-opportunistic-policy-alternate")
    balancer, _, _, _ = _balancer(
        [preserve_owner, available_alternate],
        selection_cache,
        primary={
            preserve_owner.id: _usage_row(100, preserve_owner.id, window="primary", used_percent=92.0),
            available_alternate.id: _usage_row(
                101,
                available_alternate.id,
                window="primary",
                used_percent=10.0,
            ),
        },
        secondary={
            preserve_owner.id: _usage_row(102, preserve_owner.id, window="secondary", used_percent=20.0),
            available_alternate.id: _usage_row(
                103,
                available_alternate.id,
                window="secondary",
                used_percent=10.0,
            ),
        },
    )

    selection = await balancer.select_account(
        required_account_id=preserve_owner.id,
        required_continuity_owner=True,
        routing_strategy="usage_weighted",
        lease_kind="stream",
        traffic_class=load_balancer_module.TRAFFIC_CLASS_OPPORTUNISTIC,
    )

    assert selection.account is None
    assert selection.error_message == (
        "opportunistic burn window closed: preserve floor or stale usage data blocks opportunistic burn"
    )
    assert selection.error_code == load_balancer_module.OPPORTUNISTIC_BURN_WINDOW_CLOSED


@pytest.mark.asyncio
async def test_required_file_owner_miss_does_not_mark_healthy_pool_degraded(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unavailable_owner = _account("contract-file-owner")
    unavailable_owner.status = AccountStatus.QUOTA_EXCEEDED
    available_alternate = _account("contract-file-alternate")
    balancer, _, _, _ = _balancer(
        [unavailable_owner, available_alternate],
        selection_cache,
    )
    degraded_reasons: list[str] = []
    normal_calls: list[bool] = []
    monkeypatch.setattr(load_balancer_module, "set_degraded", degraded_reasons.append)
    monkeypatch.setattr(load_balancer_module, "set_normal", lambda: normal_calls.append(True))

    selection = await balancer.select_account(
        required_account_id=unavailable_owner.id,
        required_account_is_ownership_constraint=True,
        lease_kind="stream",
    )

    assert selection.account is None
    assert selection.error_message == "No available accounts"
    assert degraded_reasons == []
    assert normal_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_gate", ["scope", "security"])
async def test_required_continuity_owner_policy_conflict_does_not_fallback(
    selection_cache: AccountSelectionCache,
    policy_gate: str,
) -> None:
    owner = _account("contract-policy-owner")
    alternate = _account("contract-policy-alternate", security_work_authorized=True)
    balancer, _, _, _ = _balancer([owner, alternate], selection_cache)

    selection = await balancer.select_account(
        account_ids={alternate.id} if policy_gate == "scope" else None,
        required_account_id=owner.id,
        required_account_is_ownership_constraint=True,
        required_continuity_owner=True,
        require_security_work_authorized=policy_gate == "security",
        lease_kind="stream",
    )

    assert selection.account is None
    assert selection.error_code == load_balancer_module.CONTINUITY_OWNER_POLICY_CONFLICT


@pytest.mark.asyncio
async def test_required_continuity_owner_preserves_empty_security_policy_error(
    selection_cache: AccountSelectionCache,
) -> None:
    owner = _account("contract-unauthorized-owner")
    balancer, _, _, _ = _balancer([owner], selection_cache)

    selection = await balancer.select_account(
        required_account_id=owner.id,
        required_account_is_ownership_constraint=True,
        required_continuity_owner=True,
        require_security_work_authorized=True,
    )

    assert selection.account is None
    assert selection.error_code == "no_security_work_authorized_accounts"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("required_account_is_ownership_constraint", "required_continuity_owner"),
    [
        (True, False),
        (False, True),
    ],
)
async def test_required_account_ownership_flags_require_an_account_id(
    selection_cache: AccountSelectionCache,
    required_account_is_ownership_constraint: bool,
    required_continuity_owner: bool,
) -> None:
    balancer, _, _, _ = _balancer([_account("contract-owner")], selection_cache)

    with pytest.raises(ValueError, match="require required_account_id"):
        await balancer.select_account(
            required_account_is_ownership_constraint=required_account_is_ownership_constraint,
            required_continuity_owner=required_continuity_owner,
        )


@pytest.mark.asyncio
async def test_hard_sticky_owner_miss_does_not_mark_healthy_pool_degraded(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unavailable_owner = _account("contract-sticky-owner")
    unavailable_owner.status = AccountStatus.QUOTA_EXCEEDED
    available_alternate = _account("contract-sticky-alternate")
    balancer, _, _, sticky_repo = _balancer(
        [unavailable_owner, available_alternate],
        selection_cache,
    )
    sticky_repo.account_id = unavailable_owner.id
    degraded_reasons: list[str] = []
    normal_calls: list[bool] = []
    monkeypatch.setattr(load_balancer_module, "set_degraded", degraded_reasons.append)
    monkeypatch.setattr(load_balancer_module, "set_normal", lambda: normal_calls.append(True))

    selection = await balancer.select_account(
        sticky_key="hard-owned-turn-state",
        sticky_kind=StickySessionKind.CODEX_SESSION,
        lease_kind="stream",
    )

    assert selection.account is None
    assert selection.error_code == "hard_affinity_saturated"
    assert degraded_reasons == []
    assert normal_calls == []


@pytest.mark.asyncio
async def test_required_continuity_owner_preserves_transient_hard_affinity_saturation(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _account("contract-required-sticky-owner")
    balancer, _, _, sticky_repo = _balancer([owner], selection_cache)
    sticky_repo.account_id = owner.id

    async def saturated_selection(_owner: object, *, request: Any) -> object:
        return SimpleNamespace(
            selection_inputs=request.selection_inputs,
            selected_snapshot=None,
            selected_lease=None,
            error_message="Hard affinity owner account is unavailable",
            error_code="hard_affinity_saturated",
            resets_at=None,
            disposition="shared_result",
            # This caller excluded nothing, so the saturation is a transient
            # owner outage and keeps its recovery wait (#2163).
            hard_affinity_owner_excluded=False,
        )

    monkeypatch.setattr(load_balancer_module, "run_sticky_selection_path", saturated_selection)

    selection = await balancer.select_account(
        sticky_key="hard-required-owned-turn-state",
        sticky_kind=StickySessionKind.CODEX_SESSION,
        required_account_id=owner.id,
        required_continuity_owner=True,
        lease_kind="stream",
    )

    assert selection.account is None
    assert selection.error_message == "Hard affinity owner account is unavailable"
    assert selection.error_code == "hard_affinity_saturated"
    assert selection.hard_affinity_owner_excluded is False


@pytest.mark.asyncio
async def test_hard_sticky_owner_miss_with_optional_preferred_owner_preserves_global_health(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unavailable_owner = _account("contract-sticky-preferred-owner")
    unavailable_owner.status = AccountStatus.QUOTA_EXCEEDED
    available_alternate = _account("contract-sticky-preferred-alternate")
    balancer, _, _, sticky_repo = _balancer(
        [unavailable_owner, available_alternate],
        selection_cache,
    )
    sticky_repo.account_id = unavailable_owner.id
    degraded_reasons: list[str] = []
    normal_calls: list[bool] = []
    monkeypatch.setattr(load_balancer_module, "set_degraded", degraded_reasons.append)
    monkeypatch.setattr(load_balancer_module, "set_normal", lambda: normal_calls.append(True))

    selection = await balancer.select_account(
        sticky_key="hard-owned-preferred-turn-state",
        sticky_kind=StickySessionKind.CODEX_SESSION,
        required_account_id=unavailable_owner.id,
        lease_kind="stream",
    )

    assert selection.account is None
    assert selection.error_code == "hard_affinity_saturated"
    assert degraded_reasons == []
    assert normal_calls == []


@pytest.mark.asyncio
async def test_hard_sticky_owner_miss_under_single_account_routing_preserves_global_health(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unavailable_owner = _account("contract-sticky-single-owner")
    unavailable_owner.status = AccountStatus.QUOTA_EXCEEDED
    available_alternate = _account("contract-sticky-single-alternate")
    balancer, _, _, sticky_repo = _balancer(
        [unavailable_owner, available_alternate],
        selection_cache,
    )
    sticky_repo.account_id = unavailable_owner.id
    degraded_reasons: list[str] = []
    normal_calls: list[bool] = []
    monkeypatch.setattr(load_balancer_module, "set_degraded", degraded_reasons.append)
    monkeypatch.setattr(load_balancer_module, "set_normal", lambda: normal_calls.append(True))

    selection = await balancer.select_account(
        sticky_key="hard-owned-single-turn-state",
        sticky_kind=StickySessionKind.CODEX_SESSION,
        required_account_id=unavailable_owner.id,
        routing_strategy="single_account",
        lease_kind="stream",
    )

    assert selection.account is None
    assert selection.error_code == "hard_affinity_saturated"
    assert degraded_reasons == []
    assert normal_calls == []


@pytest.mark.asyncio
async def test_configured_single_account_miss_marks_service_degraded(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unavailable_account = _account("contract-configured-account")
    unavailable_account.status = AccountStatus.QUOTA_EXCEEDED
    available_alternate = _account("contract-available-alternate")
    balancer, _, _, _ = _balancer(
        [unavailable_account, available_alternate],
        selection_cache,
    )
    degraded_reasons: list[str] = []
    monkeypatch.setattr(load_balancer_module, "set_degraded", degraded_reasons.append)

    selection = await balancer.select_account(
        required_account_id=unavailable_account.id,
        lease_kind="stream",
    )

    assert selection.account is None
    assert selection.error_message is not None
    assert "degraded mode" in selection.error_message
    assert degraded_reasons == ["all upstream accounts are unavailable"]


@pytest.mark.asyncio
async def test_public_selection_reports_an_empty_security_pool(selection_cache: AccountSelectionCache) -> None:
    balancer, _, _, _ = _balancer([_account("contract-unauthorized")], selection_cache)

    selection = await balancer.select_account(require_security_work_authorized=True)

    assert selection.account is None
    assert selection.error_code == "no_security_work_authorized_accounts"
    assert selection.error_message == "No accounts marked as authorized for security work"


@pytest.mark.asyncio
async def test_public_selection_prefers_the_primary_budget_safe_account(
    selection_cache: AccountSelectionCache,
) -> None:
    budget_safe = _account("contract-budget-safe")
    primary_pressured = _account("contract-primary-pressured")
    primary = {
        budget_safe.id: _usage_row(20, budget_safe.id, window="primary", used_percent=10.0),
        primary_pressured.id: _usage_row(21, primary_pressured.id, window="primary", used_percent=60.0),
    }
    secondary = {
        budget_safe.id: _usage_row(22, budget_safe.id, window="secondary", used_percent=80.0),
        primary_pressured.id: _usage_row(23, primary_pressured.id, window="secondary", used_percent=5.0),
    }
    balancer, _, _, _ = _balancer(
        [budget_safe, primary_pressured],
        selection_cache,
        primary=primary,
        secondary=secondary,
    )

    selection = await balancer.select_account(
        routing_strategy="usage_weighted",
        budget_threshold_pct=50.0,
    )

    assert selection.account is not None
    assert selection.account.id == budget_safe.id


@pytest.mark.asyncio
async def test_selection_cache_is_scoped_by_account_ids_and_service_tier(
    selection_cache: AccountSelectionCache,
) -> None:
    account_a = _account("contract-cache-a")
    account_b = _account("contract-cache-b")
    balancer, accounts_repo, _, _ = _balancer([account_a, account_b], selection_cache)

    first_a = await balancer._load_selection_inputs(model=None, account_ids={account_a.id})
    second_a = await balancer._load_selection_inputs(model=None, account_ids={account_a.id})
    only_b = await balancer._load_selection_inputs(model=None, account_ids={account_b.id})
    flex_b = await balancer._load_selection_inputs(
        model=None,
        service_tier="flex",
        account_ids={account_b.id},
    )
    cached_flex_b = await balancer._load_selection_inputs(
        model=None,
        service_tier="flex",
        account_ids={account_b.id},
    )
    priority_b = await balancer._load_selection_inputs(
        model=None,
        service_tier="priority",
        account_ids={account_b.id},
    )
    cached_priority_b = await balancer._load_selection_inputs(
        model=None,
        service_tier="priority",
        account_ids={account_b.id},
    )

    assert [account.id for account in first_a.accounts] == [account_a.id]
    assert [account.id for account in second_a.accounts] == [account_a.id]
    assert [account.id for account in only_b.accounts] == [account_b.id]
    assert [account.id for account in flex_b.accounts] == [account_b.id]
    assert [account.id for account in cached_flex_b.accounts] == [account_b.id]
    assert [account.id for account in priority_b.accounts] == [account_b.id]
    assert [account.id for account in cached_priority_b.accounts] == [account_b.id]
    assert accounts_repo.list_calls == 4


@pytest.mark.asyncio
async def test_cached_selection_inputs_are_mutation_isolated(selection_cache: AccountSelectionCache) -> None:
    account = _account("contract-clone")
    primary = _usage_row(1, account.id, window="primary", used_percent=10.0)
    secondary = _usage_row(2, account.id, window="secondary", used_percent=20.0)
    monthly = _usage_row(3, account.id, window="monthly", used_percent=30.0)
    balancer, _, usage_repo, _ = _balancer(
        [account],
        selection_cache,
        primary={account.id: primary},
        secondary={account.id: secondary},
        monthly={account.id: monthly},
    )

    first = await balancer._load_selection_inputs(model=None)
    first.accounts[0].status = AccountStatus.PAUSED
    first.latest_primary[account.id].used_percent = 91.0
    assert first.runtime_accounts is not None
    first.runtime_accounts[0].status = AccountStatus.DEACTIVATED

    second = await balancer._load_selection_inputs(model=None)
    assert second.accounts[0].status == AccountStatus.ACTIVE
    assert second.latest_primary[account.id].used_percent == 10.0
    assert second.runtime_accounts is not None
    assert second.runtime_accounts[0].status == AccountStatus.ACTIVE

    second.accounts[0].status = AccountStatus.PAUSED
    second.latest_secondary[account.id].used_percent = 92.0
    second.latest_monthly[account.id].used_percent = 93.0

    third = await balancer._load_selection_inputs(model=None)
    assert third.accounts[0].status == AccountStatus.ACTIVE
    assert third.latest_primary[account.id].used_percent == 10.0
    assert third.latest_secondary[account.id].used_percent == 20.0
    assert third.latest_monthly[account.id].used_percent == 30.0
    assert usage_repo.calls == {"primary": 1, "secondary": 1, "monthly": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["non-sticky", "sticky"])
async def test_selection_releases_lease_when_persistence_fails(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
    sticky: bool,
) -> None:
    account = _account(f"contract-failure-{sticky}")
    balancer, _, _, sticky_repo = _balancer([account], selection_cache)
    persist_calls = 0

    async def fail_persist(*_args: Any, **_kwargs: Any) -> set[str]:
        nonlocal persist_calls
        persist_calls += 1
        assert await balancer.account_pressure_snapshot(account.id) == (0, 1, 42.0)
        raise RuntimeError("persistence failed")

    release_spy = AsyncMock(wraps=balancer.release_account_lease)
    monkeypatch.setattr(balancer, "_persist_selection_state", fail_persist)
    monkeypatch.setattr(balancer, "release_account_lease", release_spy)

    with pytest.raises(RuntimeError, match="persistence failed"):
        await _select_with_lease(balancer, sticky=sticky)

    assert persist_calls == 1
    release_spy.assert_awaited_once()
    release_call = release_spy.await_args
    assert release_call is not None
    assert release_call.args[0] is not None
    assert sticky_repo.get_calls == (1 if sticky else 0)
    assert await balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["non-sticky", "sticky"])
async def test_selection_releases_lease_when_persistence_is_cancelled(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
    sticky: bool,
) -> None:
    account = _account(f"contract-cancel-{sticky}")
    balancer, _, _, sticky_repo = _balancer([account], selection_cache)
    persist_started = asyncio.Event()
    persist_blocker = asyncio.Event()

    async def block_persist(*_args: Any, **_kwargs: Any) -> set[str]:
        assert await balancer.account_pressure_snapshot(account.id) == (0, 1, 42.0)
        persist_started.set()
        await persist_blocker.wait()
        return set()

    release_spy = AsyncMock(wraps=balancer.release_account_lease)
    monkeypatch.setattr(balancer, "_persist_selection_state", block_persist)
    monkeypatch.setattr(balancer, "release_account_lease", release_spy)

    selection_task = asyncio.create_task(_select_with_lease(balancer, sticky=sticky))
    await asyncio.wait_for(persist_started.wait(), timeout=2.0)
    assert selection_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await selection_task

    assert selection_task.cancelled()
    release_spy.assert_awaited_once()
    release_call = release_spy.await_args
    assert release_call is not None
    assert release_call.args[0] is not None
    assert sticky_repo.get_calls == (1 if sticky else 0)
    assert await balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["non-sticky", "sticky"])
async def test_stale_selection_retries_do_not_leak_leases(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
    sticky: bool,
) -> None:
    account = _account(f"contract-stale-{sticky}")
    balancer, _, _, sticky_repo = _balancer([account], selection_cache)
    original_load = balancer._load_selection_inputs
    load_spy = AsyncMock(side_effect=original_load)
    monkeypatch.setattr(balancer, "_load_selection_inputs", load_spy)
    persist_calls = 0

    async def always_stale(*_args: Any, **_kwargs: Any) -> set[str]:
        nonlocal persist_calls
        persist_calls += 1
        assert await balancer.account_pressure_snapshot(account.id) == (0, 1, 42.0)
        return {account.id}

    release_spy = AsyncMock(wraps=balancer.release_account_lease)
    monkeypatch.setattr(balancer, "_persist_selection_state", always_stale)
    monkeypatch.setattr(balancer, "release_account_lease", release_spy)

    selection = await _select_with_lease(balancer, sticky=sticky)

    assert persist_calls == 4
    assert load_spy.await_count == 4
    assert selection.account is None
    assert selection.lease is None
    assert release_spy.await_count == persist_calls
    released_leases = [release_call.args[0] for release_call in release_spy.await_args_list]
    assert all(lease is not None for lease in released_leases)
    assert len({lease.lease_id for lease in released_leases if lease is not None}) == persist_calls
    assert sticky_repo.get_calls == (4 if sticky else 0)
    assert await balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)

    replacement = await balancer.acquire_account_lease(
        account.id,
        kind="stream",
        concurrency_caps=_CONCURRENCY_CAPS,
    )
    assert replacement is not None
    await balancer.release_account_lease(replacement)
    assert await balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)


@pytest.mark.asyncio
async def test_non_sticky_cache_generation_change_reselects_and_releases_once(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account("contract-cache-generation")
    balancer, _, _, _ = _balancer([account], selection_cache)
    original_load = balancer._load_selection_inputs
    load_spy = AsyncMock(side_effect=original_load)
    release_spy = AsyncMock(wraps=balancer.release_account_lease)
    persist_calls = 0

    async def invalidate_during_first_persist(*_args: Any, **_kwargs: Any) -> set[str]:
        nonlocal persist_calls
        persist_calls += 1
        assert await balancer.account_pressure_snapshot(account.id) == (0, 1, 42.0)
        if persist_calls == 1:
            selection_cache.invalidate()
        return set()

    monkeypatch.setattr(balancer, "_load_selection_inputs", load_spy)
    monkeypatch.setattr(balancer, "_persist_selection_state", invalidate_during_first_persist)
    monkeypatch.setattr(balancer, "release_account_lease", release_spy)

    selection = await _select_with_lease(balancer, sticky=False)

    assert selection.account is not None
    assert selection.account.id == account.id
    assert selection.lease is not None
    assert persist_calls == 2
    assert load_spy.await_count == 2
    release_spy.assert_awaited_once()
    release_call = release_spy.await_args
    assert release_call is not None
    released_lease = release_call.args[0]
    assert released_lease is not None
    assert released_lease.lease_id != selection.lease.lease_id
    assert await balancer.account_pressure_snapshot(account.id) == (0, 1, 42.0)

    await balancer.release_account_lease(selection.lease)
    assert await balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "sticky"])
@pytest.mark.parametrize("reached_at", [1, 4, None], ids=["first-attempt", "final-attempt", "continuous-churn"])
async def test_public_selection_handles_input_changes_during_persistence(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
    sticky: bool,
    reached_at: int | None,
) -> None:
    account = _account(f"contract-input-generation-{sticky}-{reached_at}")
    account.usage_limit_enabled = reached_at is not None
    account.usage_limit_percent = 10.0 if reached_at is not None else None
    balancer, _, usage_repo, sticky_repo = _balancer(
        [account],
        selection_cache,
        primary={account.id: _usage_row(80, account.id, window="primary", used_percent=5.0)},
    )
    balancer._runtime[account.id] = load_balancer_module.RuntimeState(last_selected_at=123.0)
    load_spy = AsyncMock(side_effect=balancer._load_selection_inputs)
    release_spy = AsyncMock(wraps=balancer.release_account_lease)
    persist_calls = 0

    async def change_inputs(*_args: Any, **_kwargs: Any) -> set[str]:
        nonlocal persist_calls
        persist_calls += 1
        if persist_calls == reached_at:
            usage_repo.rows["primary"][account.id] = _usage_row(
                81,
                account.id,
                window="primary",
                used_percent=10.0,
            )
        selection_cache.invalidate()
        return set()

    monkeypatch.setattr(balancer, "_load_selection_inputs", load_spy)
    monkeypatch.setattr(balancer, "_persist_selection_state", change_inputs)
    monkeypatch.setattr(balancer, "release_account_lease", release_spy)

    selection = await asyncio.wait_for(_select_with_lease(balancer, sticky=sticky), timeout=1.0)

    assert selection.account is None
    assert selection.lease is None
    assert selection.error_code == ("selection_state_changed" if reached_at is None else "account_usage_limit_reached")
    # Deterministic denial stops after one stale admission; ongoing churn uses
    # the bounded retry budget and authorizes the final owner once.
    expected_attempts = 1 if reached_at == 1 else 4
    assert persist_calls == (2 if reached_at == 1 else 4)
    assert load_spy.await_count == (2 if reached_at == 1 else 4)
    assert release_spy.await_count == expected_attempts
    released = [call.args[0] for call in release_spy.await_args_list]
    assert all(lease is not None for lease in released)
    assert len({lease.lease_id for lease in released}) == expected_attempts
    assert usage_repo.snapshot_calls == (0 if reached_at == 1 else 1)
    assert sticky_repo.account_id is None
    assert await balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)
    if reached_at is None:
        assert selection_failure_response(selection)[0] == 503
        # The cursor is local fairness state: superseded admissions still
        # consume a turn so concurrent round-robin requests cannot reuse it.
        last_selected_at = balancer._runtime[account.id].last_selected_at
        assert last_selected_at is not None and last_selected_at > 123.0


@pytest.mark.asyncio
async def test_post_persist_continuous_churn_fails_closed_after_bound_without_leaks(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account("contract-post-persist-churn")
    balancer, _, _, sticky_repo = _balancer([account], selection_cache)
    upsert_calls = 0
    real_upsert = sticky_repo.upsert

    async def bump_always(key: str, account_id: str, *, kind: StickySessionKind) -> StickySession:
        nonlocal upsert_calls
        upsert_calls += 1
        result = await real_upsert(key, account_id, kind=kind)
        selection_cache.invalidate()
        return result

    monkeypatch.setattr(sticky_repo, "upsert", bump_always)
    release_spy = AsyncMock(wraps=balancer.release_account_lease)
    monkeypatch.setattr(balancer, "release_account_lease", release_spy)

    selection = await asyncio.wait_for(_select_with_lease(balancer, sticky=True), timeout=2.0)

    assert selection.account is None
    assert selection.lease is None
    assert selection.error_code == "selection_state_changed"
    assert selection_failure_response(selection)[0] == 503
    # One initial attempt plus one retry per fence budget unit, then fail closed.
    assert upsert_calls == 1 + MAX_SELECTION_ATTEMPTS
    assert release_spy.await_count == upsert_calls
    # The committed affinity is preserved, never deleted or rebound, and no
    # provisional lease pressure escapes.
    assert sticky_repo.account_id == account.id
    assert await balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "sticky"])
@pytest.mark.parametrize(
    ("new_status", "expected_error_code"),
    [
        (AccountStatus.PAUSED, "preferred_account_unavailable"),
        (AccountStatus.REAUTH_REQUIRED, "selection_state_changed"),
        (None, "preferred_account_unavailable"),
    ],
    ids=["paused", "reauth", "deleted"],
)
async def test_final_attempt_changed_owner_never_publishes_affinity_or_leaks_pressure(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
    sticky: bool,
    new_status: AccountStatus | None,
    expected_error_code: str,
) -> None:
    account = _account("final-owner-unavailable")
    accounts = [account]
    balancer, _, usage_repo, sticky_repo = _balancer(accounts, selection_cache)
    persist_calls = 0
    upsert = AsyncMock(wraps=sticky_repo.upsert)
    monkeypatch.setattr(sticky_repo, "upsert", upsert)

    async def mutate_at_final_persist(*_args: Any, **_kwargs: Any) -> set[str]:
        nonlocal persist_calls
        persist_calls += 1
        if persist_calls == 4:
            if new_status is None:
                accounts.clear()
            else:
                account.status = new_status
        selection_cache.invalidate()
        return set()

    monkeypatch.setattr(balancer, "_persist_selection_state", mutate_at_final_persist)
    result = await asyncio.wait_for(_select_with_lease(balancer, sticky=sticky), timeout=2)
    assert persist_calls == 4
    assert usage_repo.snapshot_calls == 1
    assert result.account is None
    assert result.lease is None
    # An unexpired/unknown-expiry reauth warning remains routable, but the
    # superseded selection inputs still cannot be published on retry exhaustion.
    assert result.error_code == expected_error_code
    assert sticky_repo.account_id is None
    upsert.assert_not_awaited()
    assert await balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "sticky"])
async def test_final_authorization_database_failure_is_local_and_releases_pressure(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
    sticky: bool,
) -> None:
    account = _account("final-owner-database-error")
    balancer, _, usage_repo, sticky_repo = _balancer([account], selection_cache)

    async def invalidate(*_args: Any, **_kwargs: Any) -> set[str]:
        selection_cache.invalidate()
        return set()

    monkeypatch.setattr(balancer, "_persist_selection_state", invalidate)
    monkeypatch.setattr(usage_repo, "account_usage_limit_snapshot", AsyncMock(side_effect=RuntimeError("read failed")))
    result = await _select_with_lease(balancer, sticky=sticky)
    assert result.account is None
    assert result.lease is None
    assert result.error_code == "account_usage_limit_authorization_failed"
    status, payload = selection_failure_response(result)
    assert status == 503
    assert payload["error"]["code"] == "account_usage_limit_authorization_failed"
    assert sticky_repo.account_id is None
    assert await balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)


@pytest.mark.parametrize("traffic_class", ["foreground", "opportunistic"])
@pytest.mark.parametrize(
    "peer_status", [AccountStatus.PAUSED, AccountStatus.QUOTA_EXCEEDED, AccountStatus.REAUTH_REQUIRED]
)
def test_disabled_usage_policy_projection_preserves_canonical_fallback_context(traffic_class, peer_status):
    from app.modules.proxy._load_balancer.sticky_selection import _filter_states_for_usage_limit_and_account_caps

    now = time.time()
    states = [
        AccountState(
            account_id="backoff",
            status=AccountStatus.ACTIVE,
            used_percent=5,
            secondary_used_percent=5,
            routing_policy="burn_first",
            error_count=ERROR_BACKOFF_THRESHOLD,
            last_error_at=now,
        ),
        AccountState(
            account_id="peer",
            status=peer_status,
            used_percent=5,
            reset_at=now + 3600,
            cooldown_until=now + 3600,
            inflight_streams=1,
            access_token_expires_at=now - 1,
        ),
    ]
    expected = select_account([replace(state) for state in states], now=now, traffic_class=traffic_class)
    pool = evaluate_routing_pool(states, now=now, traffic_class=traffic_class)
    assert [state.account_id for state in pool.routable_candidates] == ["backoff"]
    assert all(state.account_id != "peer" for state in pool.capacity_candidates)
    filtered, exhausted = _filter_states_for_usage_limit_and_account_caps(
        states,
        lease_kind="stream",
        caps=_CONCURRENCY_CAPS,
        traffic_class=traffic_class,
        pool=pool,
        now=now,
    )
    actual = select_account(filtered, now=now, traffic_class=traffic_class)
    assert not exhausted
    assert actual == expected
    assert [state.account_id for state in filtered] == ["backoff", "peer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "sticky"])
@pytest.mark.parametrize(
    ("peer_status", "admits_backoff"),
    [(AccountStatus.PAUSED, False), (AccountStatus.RATE_LIMITED, True)],
)
async def test_disabled_usage_policy_public_fallback_matches_pre_feature_base(
    selection_cache: AccountSelectionCache,
    sticky: bool,
    peer_status: AccountStatus,
    admits_backoff: bool,
) -> None:
    # Account loading already drops paused peers; rate-limited peers reach
    # canonical selection and keep their hard-block evidence.
    active, peer = _account("baseline-backoff"), _account("baseline-peer")
    peer.status = peer_status
    peer.reset_at = int(time.time()) + 3600
    balancer, _, _, _ = _balancer([active, peer], selection_cache)
    balancer._runtime[active.id] = load_balancer_module.RuntimeState(
        error_count=ERROR_BACKOFF_THRESHOLD,
        last_error_at=time.time(),
    )
    result = await _select_with_lease(balancer, sticky=sticky)
    try:
        assert (result.account is not None) is admits_backoff
        if result.account is not None:
            assert result.account.id == active.id
    finally:
        await balancer.release_account_lease(result.lease)
    assert await balancer.account_pressure_snapshot(active.id) == (0, 0, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "sticky"])
async def test_final_authorization_repeated_cancellation_releases_selection_pressure(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
    sticky: bool,
) -> None:
    account = _account("final-repeated-cancellation")
    balancer, _, _, sticky_repo = _balancer([account], selection_cache)
    authorization_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    original_release = balancer.release_account_lease
    final_lease = None

    async def invalidate(*_args: Any, **_kwargs: Any) -> set[str]:
        selection_cache.invalidate()
        return set()

    async def authorize(_account_id: str):
        authorization_started.set()
        await asyncio.Event().wait()
        raise AssertionError("cancelled authorization must not grant permission")

    async def release(lease):
        nonlocal final_lease
        if authorization_started.is_set():
            final_lease = lease
            cleanup_started.set()
        await original_release(lease)

    monkeypatch.setattr(balancer, "_persist_selection_state", invalidate)
    monkeypatch.setattr(balancer, "authorize_account_fresh", authorize)
    monkeypatch.setattr(balancer, "release_account_lease", release)
    task = asyncio.create_task(_select_with_lease(balancer, sticky=sticky))
    try:
        await asyncio.wait_for(authorization_started.wait(), timeout=2)
        async with balancer._runtime_lock:
            task.cancel()
            await asyncio.wait_for(cleanup_started.wait(), timeout=2)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert sticky_repo.account_id is None
        assert await balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await original_release(final_lease)


@pytest.mark.asyncio
async def test_sticky_persistence_policy_change_releases_admission(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account("contract-sticky-persistence-policy")
    account.usage_limit_enabled = True
    account.usage_limit_percent = 10.0
    balancer, _, usage_repo, sticky_repo = _balancer(
        [account],
        selection_cache,
        primary={account.id: _usage_row(90, account.id, window="primary", used_percent=5.0)},
    )
    original_upsert = sticky_repo.upsert

    async def persist_after_cap_changes(*args: Any, **kwargs: Any) -> StickySession:
        usage_repo.rows["primary"][account.id] = _usage_row(91, account.id, window="primary", used_percent=10.0)
        selection_cache.invalidate()
        return await original_upsert(*args, **kwargs)

    monkeypatch.setattr(sticky_repo, "upsert", persist_after_cap_changes)

    selection = await _select_with_lease(balancer, sticky=True)

    # The post-persistence fence retries from fresh inputs, so the committed
    # owner is re-authorized and reports its policy denial.
    assert selection.account is None
    assert selection.lease is None
    assert selection.error_code == "account_usage_limit_reached"
    assert sticky_repo.account_id == account.id
    assert await balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)


@pytest.mark.asyncio
async def test_late_sticky_invalidation_repeated_cancellation_releases_admission(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account("late-sticky-cancellation")
    account.usage_limit_enabled = True
    account.usage_limit_percent = 10.0
    balancer, _, usage, sticky = _balancer(
        [account],
        selection_cache,
        primary={account.id: _usage_row(1, account.id, window="primary", used_percent=5.0)},
    )
    original_upsert, original_release = sticky.upsert, balancer.release_account_lease
    cleanup_started = asyncio.Event()
    held = False
    released_lease = None

    async def upsert_after_policy_change(*args, **kwargs):
        nonlocal held
        usage.rows["primary"][account.id] = _usage_row(2, account.id, window="primary", used_percent=10.0)
        selection_cache.invalidate()
        await balancer._runtime_lock.acquire()
        held = True
        return await original_upsert(*args, **kwargs)

    async def observe_release(lease):
        nonlocal released_lease
        released_lease = lease
        cleanup_started.set()
        await original_release(lease)

    monkeypatch.setattr(sticky, "upsert", upsert_after_policy_change)
    monkeypatch.setattr(balancer, "release_account_lease", observe_release)
    task = asyncio.create_task(_select_with_lease(balancer, sticky=True))
    try:
        await asyncio.wait_for(cleanup_started.wait(), timeout=2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        balancer._runtime_lock.release()
        held = False
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert sticky.account_id == account.id
        assert await balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)
    finally:
        if held:
            balancer._runtime_lock.release()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await original_release(released_lease)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "boundary", ["rejected", "commit-error", "before-affinity-write", "affinity-write", "affinity-preserved"]
)
@pytest.mark.parametrize("owner_replaced", [False, True], ids=["still-current", "replaced"])
async def test_cancelled_probe_cleanup_releases_lease_and_restores_current_affinity(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    owner_replaced: bool,
) -> None:
    healthy, probing, capped = (
        _account(name) for name in ("healthy-cleanup-peer", "provisional-probe", "capped-owner")
    )
    balancer, _, _, sticky = _balancer([healthy, probing, capped], selection_cache)
    original_owner = capped.id if boundary == "affinity-preserved" else None
    if original_owner is not None:
        sticky.account_id = original_owner
        balancer._runtime[capped.id] = load_balancer_module.RuntimeState(inflight_streams=1)
    runtime = load_balancer_module.RuntimeState(health_tier=HEALTH_TIER_PROBING, last_selected_at=0.0, version=17)
    balancer._runtime[probing.id] = runtime
    cleanup_started, release_lease = asyncio.Event(), asyncio.Event()
    affinity_write_waiting = asyncio.Event()
    resume_affinity_write = asyncio.Event()
    pending_write_time: datetime | None = None
    original_release = balancer.release_account_lease
    original_write = sticky.write_probe_affinity

    def reject_commit(_reservation):
        assert sticky.account_id == (original_owner or probing.id)
        if boundary == "commit-error":
            raise RuntimeError("probe commit failed")
        return False

    async def interrupt_probe_write(*args, **kwargs):
        nonlocal pending_write_time
        pending_write_time = kwargs["updated_at"]
        if boundary == "affinity-write":
            assert await original_write(*args, **kwargs)
        affinity_write_waiting.set()
        await resume_affinity_write.wait()
        if boundary == "before-affinity-write":
            return await original_write(*args, **kwargs)
        return True

    async def block_release(lease):
        cleanup_started.set()
        await release_lease.wait()
        await original_release(lease)

    monkeypatch.setattr(balancer, "_commit_due_probe_reservation_locked", reject_commit)
    monkeypatch.setattr(balancer, "release_account_lease", block_release)
    if boundary in ("before-affinity-write", "affinity-write"):
        monkeypatch.setattr(sticky, "write_probe_affinity", interrupt_probe_write)
    task = asyncio.create_task(_select_with_lease(balancer, sticky=True))
    try:
        expected_owner = original_owner
        if boundary in ("before-affinity-write", "affinity-write"):
            await asyncio.wait_for(affinity_write_waiting.wait(), timeout=2)
            if boundary == "before-affinity-write" and owner_replaced:
                await sticky.upsert("contract-session", probing.id, kind=StickySessionKind.PROMPT_CACHE)
                assert pending_write_time is not None
                sticky.updated_at = pending_write_time
                expected_owner = probing.id
            task.cancel("during-affinity-write")
            resume_affinity_write.set()
        await asyncio.wait_for(cleanup_started.wait(), timeout=2)
        assert sticky.account_id == (original_owner or probing.id)
        if owner_replaced and boundary != "before-affinity-write":
            expected_owner = probing.id if boundary == "affinity-write" else healthy.id
            await sticky.upsert("contract-session", expected_owner, kind=StickySessionKind.PROMPT_CACHE)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        release_lease.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        assert sticky.account_id == expected_owner
        assert runtime.last_selected_at == 0.0
        assert await balancer.account_pressure_snapshot(probing.id) == (0, 0, 0.0)
    finally:
        resume_affinity_write.set()
        release_lease.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_probe_retries_when_affinity_changes_before_its_write(
    selection_cache: AccountSelectionCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    winner, probing = _account("concurrent-sticky-owner"), _account("recovery-probe")
    balancer, _, _, sticky = _balancer([winner, probing], selection_cache)
    runtime = load_balancer_module.RuntimeState(health_tier=HEALTH_TIER_PROBING, last_selected_at=0.0)
    balancer._runtime[probing.id] = runtime
    write = sticky.write_probe_affinity
    wrote_concurrent_binding = False

    async def race_affinity_write(key, account_id, *, kind, **kwargs):
        nonlocal wrote_concurrent_binding
        assert not wrote_concurrent_binding
        assert account_id == probing.id
        await sticky.upsert(key, winner.id, kind=kind)
        wrote_concurrent_binding = True
        return await write(key, account_id, kind=kind, **kwargs)

    monkeypatch.setattr(sticky, "write_probe_affinity", race_affinity_write)
    selection = await _select_with_lease(balancer, sticky=True)
    try:
        assert wrote_concurrent_binding
        assert selection.account is not None and selection.account.id == winner.id
        assert sticky.account_id == winner.id
        assert runtime.last_selected_at == 0.0
        assert await balancer.account_pressure_snapshot(probing.id) == (0, 0, 0.0)
    finally:
        await balancer.release_account_lease(selection.lease)


@pytest.mark.asyncio
async def test_probe_preserves_original_cancellation_when_restore_fails(
    selection_cache: AccountSelectionCache, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    peer, probing = _account("available-peer"), _account("cancelled-probe")
    balancer, _, _, sticky = _balancer([peer, probing], selection_cache)
    runtime = load_balancer_module.RuntimeState(health_tier=HEALTH_TIER_PROBING, last_selected_at=0.0)
    balancer._runtime[probing.id] = runtime
    write = sticky.write_probe_affinity
    affinity_written, resume = asyncio.Event(), asyncio.Event()

    async def cancel_after_write(*args, **kwargs):
        assert await write(*args, **kwargs)
        affinity_written.set()
        await resume.wait()
        return True

    monkeypatch.setattr(sticky, "write_probe_affinity", cancel_after_write)
    monkeypatch.setattr(sticky, "restore_if_current", AsyncMock(side_effect=RuntimeError("rollback failed")))

    task = asyncio.create_task(_select_with_lease(balancer, sticky=True))
    try:
        await asyncio.wait_for(affinity_written.wait(), timeout=2)
        task.cancel("cancelled after affinity write")
        resume.set()
        with pytest.raises(asyncio.CancelledError, match="cancelled after affinity write"):
            await asyncio.wait_for(task, timeout=2)
    finally:
        resume.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert "Selection cleanup failed during cancellation" in caplog.messages
    assert runtime.last_selected_at == 0.0
    assert await balancer.account_pressure_snapshot(probing.id) == (0, 0, 0.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True])
async def test_policy_change_during_probe_commit_preserves_quiet_interval(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
    sticky: bool,
) -> None:
    healthy, probing = _account("probe-policy-healthy"), _account("probe-policy-owner")
    probing.usage_limit_enabled = True
    probing.usage_limit_percent = 20.0
    balancer, _, _, _ = _balancer(
        [healthy, probing],
        selection_cache,
        primary={
            account.id: _usage_row(i, account.id, window="primary", used_percent=10.0)
            for i, account in enumerate((healthy, probing), 1)
        },
    )
    balancer._runtime[probing.id] = load_balancer_module.RuntimeState(
        health_tier=HEALTH_TIER_PROBING,
        last_selected_at=0.0,
        version=17,
    )
    original_persist, lock = balancer._persist_selection_state, balancer._runtime_lock
    waiting, held = asyncio.Event(), False

    class ObservedLock:
        async def __aenter__(self):
            if lock.locked():
                waiting.set()
            await lock.acquire()

        async def __aexit__(self, *_args):
            lock.release()

    async def persist_then_hold(*args, **kwargs):
        nonlocal held
        result = await original_persist(*args, **kwargs)
        if not held and balancer._runtime[probing.id].inflight_streams:
            await lock.acquire()
            held = True
        return result

    monkeypatch.setattr(balancer, "_runtime_lock", ObservedLock())
    monkeypatch.setattr(balancer, "_persist_selection_state", persist_then_hold)
    task = asyncio.create_task(_select_with_lease(balancer, sticky=sticky))
    selected = None
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        probing.usage_limit_percent = 10.0
        selection_cache.invalidate()
        lock.release()
        held = False
        selected = await asyncio.wait_for(task, timeout=2)
        assert selected.account is not None and selected.account.id == healthy.id
        assert balancer._runtime[probing.id].last_selected_at == 0.0
        assert await balancer.account_pressure_snapshot(probing.id) == (0, 0, 0.0)
    finally:
        if held:
            lock.release()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if selected is not None:
            await balancer.release_account_lease(selected.lease)


@pytest.mark.asyncio
async def test_retried_unbound_selection_seeds_current_generation(
    selection_cache: AccountSelectionCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _account("retried-seed-owner")
    balancer, _, _, sticky = _balancer([account], selection_cache)
    original_persist = balancer._persist_selection_state
    persist_calls = 0

    async def invalidate_first_attempt(*args, **kwargs):
        nonlocal persist_calls
        persist_calls += 1
        result = await original_persist(*args, **kwargs)
        if persist_calls == 1:
            selection_cache.invalidate()
        return result

    async def insert_seed(key, account_id, kind):
        return await sticky.upsert(key, account_id, kind=kind)

    monkeypatch.setattr(balancer, "_persist_selection_state", invalidate_first_attempt)
    monkeypatch.setattr(sticky, "insert_if_absent", insert_seed, raising=False)
    selected = await balancer.select_account(
        required_account_id=account.id,
        sticky_seed_key="retried-process",
        sticky_seed_kind=StickySessionKind.CODEX_SESSION,
        routing_strategy="usage_weighted",
        lease_kind="stream",
        concurrency_caps=_CONCURRENCY_CAPS,
    )
    try:
        assert selected.account is not None and selected.account.id == account.id
        assert selected.error_code is None
        assert sticky.account_id == account.id
    finally:
        await balancer.release_account_lease(selected.lease)


@pytest.mark.parametrize(("plan", "full"), [("free", False), ("pro", True)])
def test_weekly_quota_respects_short_window_capacity(plan: str, full: bool) -> None:
    account = Account(id="acct", plan_type=plan, status=AccountStatus.ACTIVE)
    recorded_at = datetime.fromtimestamp(1_000, UTC)
    primary = UsageHistory(
        recorded_at=recorded_at, account_id="acct", window="primary", window_minutes=300, used_percent=100
    )
    weekly = UsageHistory(
        recorded_at=recorded_at, account_id="acct", window="secondary", window_minutes=10080, used_percent=20
    )

    quota = weekly_quota(account, primary, weekly, now_epoch=1_000)

    assert quota.used == 20
    assert quota.short_window_full is full


@pytest.mark.parametrize("slot", ["primary", "secondary"])
@pytest.mark.parametrize(("monthly_delay", "expected_weekly"), [(-30, 100), (5, 100), (6, None)])
def test_weekly_evidence_survives_only_until_a_later_monthly_snapshot(slot, monthly_delay, expected_weekly):
    account = Account(id="team", plan_type="team", status=AccountStatus.ACTIVE)
    recorded_at = datetime.fromtimestamp(1_000, UTC)
    weekly = UsageHistory(
        recorded_at=recorded_at, account_id="team", window=slot, window_minutes=10080, used_percent=100
    )
    monthly = UsageHistory(
        recorded_at=recorded_at + timedelta(seconds=monthly_delay),
        account_id="team",
        window="monthly",
        window_minutes=43200,
        used_percent=10,
    )
    primary, secondary = (weekly, None) if slot == "primary" else (None, weekly)
    quota = weekly_quota(account, primary, secondary, monthly=monthly, now_epoch=1_030)
    assert quota.used == expected_weekly


def test_weekly_first_budget_safe_forwards_virtual_clock_and_hard_owner_pool() -> None:
    virtual_now = 1_700_000_000.0
    state_a = AccountState(
        account_id="a",
        status=AccountStatus.ACTIVE,
        used_percent=0.0,
        weekly_subscription_used=10.0,
        cooldown_until=virtual_now + 30.0,
    )
    state_b = AccountState(
        account_id="b",
        status=AccountStatus.ACTIVE,
        used_percent=0.0,
        weekly_subscription_used=20.0,
    )

    clock_result = _select_account_preferring_budget_safe(
        [state_a, state_b],
        prefer_earlier_reset=False,
        routing_strategy="weekly_first",
        budget_threshold_pct=95.0,
        now=virtual_now,
    )
    assert clock_result.account is not None
    assert clock_result.account.account_id == "b"

    backed_off_owner = AccountState(
        account_id="owner",
        status=AccountStatus.ACTIVE,
        used_percent=0.0,
        weekly_subscription_used=20.0,
        error_count=3,
        last_error_at=virtual_now - 5.0,
    )
    owner_result = _select_account_preferring_budget_safe(
        [backed_off_owner],
        prefer_earlier_reset=False,
        routing_strategy="weekly_first",
        budget_threshold_pct=95.0,
        hard_owner_pool=True,
        now=virtual_now,
    )
    assert owner_result.account is not None
    assert owner_result.account.account_id == "owner"

    paused_owner = AccountState(
        account_id="paused-owner",
        status=AccountStatus.PAUSED,
        used_percent=0.0,
        weekly_subscription_used=20.0,
        error_count=3,
        last_error_at=virtual_now - 5.0,
    )
    paused_result = _select_account_preferring_budget_safe(
        [paused_owner],
        prefer_earlier_reset=False,
        routing_strategy="weekly_first",
        budget_threshold_pct=95.0,
        hard_owner_pool=True,
        now=virtual_now,
    )
    assert paused_result.account is None
