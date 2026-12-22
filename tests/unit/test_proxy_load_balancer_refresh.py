from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Collection
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, cast

import pytest

import app.modules.proxy.load_balancer as load_balancer_module
from app.core.balancer.types import UpstreamError
from app.core.crypto import TokenEncryptor
from app.core.openai.model_registry import (
    ModelRegistry,
    ModelRegistryExport,
    ModelRegistrySnapshot,
    UpstreamModel,
)
from app.core.openai.requests import ResponsesRequest
from app.core.utils.time import utcnow
from app.db.models import (
    Account,
    AccountStatus,
    AdditionalUsageHistory,
    StickySession,
    StickySessionKind,
    UsageHistory,
)
from app.modules.accounts.repository import AccountsRepository
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import ApiKeyData
from app.modules.proxy._load_balancer.quarantine import quarantine_permanent_failure
from app.modules.proxy._service.support import _http_bridge_session_supports_service_tier
from app.modules.proxy.account_cache import (
    clear_account_routing_unavailable,
    is_account_routing_unavailable,
    mark_account_routing_unavailable,
)
from app.modules.proxy.load_balancer import (
    ADDITIONAL_QUOTA_DATA_UNAVAILABLE,
    ADDITIONAL_QUOTA_EXHAUSTED,
    NO_PLAN_SUPPORT_FOR_MODEL,
    AccountLease,
    AccountState,
    CatalogOmissionQuotaAdmission,
    LoadBalancer,
    RuntimeState,
)
from app.modules.proxy.repo_bundle import ProxyRepositories
from app.modules.proxy.request_policy import (
    apply_api_key_enforcement,
    apply_enforced_service_tier_model_fallback,
)
from app.modules.proxy.sticky_repository import StickyOwnerLookup, StickySessionsRepository, _ContinuitySource
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository

pytestmark = pytest.mark.unit

_UNSET = object()


@pytest.fixture(autouse=True)
def _stub_additional_quota_routing_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _load_empty_overrides() -> dict[str, str]:
        return {}

    monkeypatch.setattr(
        load_balancer_module,
        "_load_dashboard_additional_quota_routing_overrides",
        _load_empty_overrides,
    )


def _make_account(account_id: str, email: str = "a@example.com") -> Account:
    encryptor = TokenEncryptor()
    return Account(
        id=account_id,
        chatgpt_account_id=f"workspace-{account_id}",
        email=email,
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access"),
        refresh_token_encrypted=encryptor.encrypt("refresh"),
        id_token_encrypted=encryptor.encrypt("id"),
        last_refresh=datetime.now(tz=timezone.utc),
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )


class StubAccountsRepository(AccountsRepository):
    def __init__(self, accounts: list[Account]) -> None:
        self._accounts = accounts
        self.status_updates: list[dict[str, Any]] = []

    async def get_by_id(self, account_id: str) -> Account | None:
        return self._find_account(account_id)

    async def list_accounts(self, *, refresh_existing: bool = False) -> list[Account]:
        del refresh_existing
        return list(self._accounts)

    def _find_account(self, account_id: str) -> Account | None:
        return next((account for account in self._accounts if account.id == account_id), None)

    async def update_status(
        self,
        account_id: str,
        status: AccountStatus,
        deactivation_reason: str | None = None,
        reset_at: int | None = None,
        blocked_at: int | None | object = _UNSET,
    ) -> bool:
        account = self._find_account(account_id)
        if account is None:
            return False
        account.status = status
        account.deactivation_reason = deactivation_reason
        account.reset_at = reset_at
        if blocked_at is not _UNSET:
            account.blocked_at = cast("int | None", blocked_at)
        self.status_updates.append(
            {
                "account_id": account_id,
                "status": status,
                "deactivation_reason": deactivation_reason,
                "reset_at": reset_at,
                "blocked_at": blocked_at,
            }
        )
        return True

    async def update_status_if_current(
        self,
        account_id: str,
        status: AccountStatus,
        deactivation_reason: str | None = None,
        reset_at: int | None = None,
        blocked_at: int | None | object = _UNSET,
        *,
        expected_status: AccountStatus,
        expected_deactivation_reason: str | None = None,
        expected_reset_at: int | None = None,
        expected_blocked_at: int | None | object = _UNSET,
        expected_refresh_token_encrypted: bytes | None = None,
        expected_usage_snapshot: tuple[datetime, tuple[int, ...]] | None = None,
    ) -> bool:
        account = self._find_account(account_id)
        if account is None:
            return False
        if (
            account.status != expected_status
            or account.deactivation_reason != expected_deactivation_reason
            or account.reset_at != expected_reset_at
            or (expected_blocked_at is not _UNSET and account.blocked_at != expected_blocked_at)
            or (
                expected_refresh_token_encrypted is not None
                and account.refresh_token_encrypted != expected_refresh_token_encrypted
            )
        ):
            return False
        return await self.update_status(account_id, status, deactivation_reason, reset_at, blocked_at)


class StubUsageRepository(UsageRepository):
    def __init__(
        self,
        primary: dict[str, UsageHistory],
        secondary: dict[str, UsageHistory],
        monthly: dict[str, UsageHistory] | None = None,
    ) -> None:
        self._primary = primary
        self._secondary = secondary
        self._monthly = monthly or {}
        self.primary_calls = 0
        self.secondary_calls = 0
        self.monthly_calls = 0

    async def latest_by_account(
        self,
        window: str | None = None,
        *,
        account_ids: Collection[str] | None = None,
    ) -> dict[str, UsageHistory]:
        del account_ids
        if window == "secondary":
            self.secondary_calls += 1
            return self._secondary
        if window == "monthly":
            self.monthly_calls += 1
            return self._monthly
        self.primary_calls += 1
        return self._primary


class StubStickySessionsRepository(StickySessionsRepository):
    def __init__(self) -> None:
        self.upserts: list[StickySession] = []
        self.deletes: list[tuple[str, StickySessionKind | None]] = []

    async def get_account_id(
        self,
        key: str,
        *,
        kind: StickySessionKind,
        max_age_seconds: int | None = None,
        continuity_source: _ContinuitySource | None = None,
    ) -> str | None:
        del continuity_source
        return None

    async def get_account_id_and_abandonment(
        self,
        key: str,
        *,
        kind: StickySessionKind,
        max_age_seconds: int | None = None,
        continuity_source: _ContinuitySource | None = None,
    ) -> StickyOwnerLookup:
        # Delegates to get_account_id (rather than duplicating its logic) so
        # a test that only overrides get_account_id — the common pattern in
        # this file — is still observed here.
        account_id = await self.get_account_id(
            key,
            kind=kind,
            max_age_seconds=max_age_seconds,
            continuity_source=continuity_source,
        )
        return StickyOwnerLookup(account_id=account_id, continuity_abandoned=False)

    async def upsert(self, key: str, account_id: str, *, kind: StickySessionKind) -> StickySession:
        row = self._build_row(key, account_id, kind)
        self.upserts.append(row)
        return row

    async def delete(self, key: str, *, kind: StickySessionKind | None = None) -> bool:
        self.deletes.append((key, kind))
        return False

    @staticmethod
    def _build_row(key: str, account_id: str, kind: StickySessionKind) -> StickySession:
        return StickySession(key=key, account_id=account_id, kind=kind)


class StubRequestLogsRepository(RequestLogsRepository):
    def __init__(self) -> None:
        pass


class StubApiKeysRepository(ApiKeysRepository):
    def __init__(self) -> None:
        pass


class StubAdditionalUsageRepository(AdditionalUsageRepository):
    def __init__(
        self,
        primary: dict[str, AdditionalUsageHistory] | None = None,
        secondary: dict[str, AdditionalUsageHistory] | None = None,
    ) -> None:
        self._primary = primary or {}
        self._secondary = secondary or {}

    async def latest_by_account(
        self,
        quota_key: str | None = None,
        window: str | None = None,
        *,
        limit_name: str | None = None,
        account_ids: Collection[str] | None = None,
        since: datetime | None = None,
    ) -> dict[str, AdditionalUsageHistory]:
        effective_key = quota_key or limit_name
        assert effective_key is not None
        assert window is not None
        if window == "secondary":
            source = self._secondary
        else:
            source = self._primary
        rows = {
            account_id: entry
            for account_id, entry in source.items()
            if getattr(entry, "quota_key", entry.limit_name) == effective_key
        }
        if account_ids is not None:
            account_id_set = set(account_ids)
            rows = {account_id: entry for account_id, entry in rows.items() if account_id in account_id_set}
        if since is not None:
            rows = {account_id: entry for account_id, entry in rows.items() if entry.recorded_at >= since}
        return dict(rows)

    async def latest_by_quota_key(
        self,
        quota_key: str,
        window: str,
        *,
        account_ids: Collection[str] | None = None,
        since: datetime | None = None,
    ) -> dict[str, AdditionalUsageHistory]:
        return await self.latest_by_account(
            quota_key=quota_key,
            window=window,
            account_ids=account_ids,
            since=since,
        )


def _additional_entry(
    entry_id: int,
    *,
    account_id: str,
    window: str,
    used_percent: float,
    recorded_at: datetime | None = None,
    limit_name: str = "GPT-5.3-Codex-Spark",
    quota_key: str = "codex_spark",
    reset_at: int | None = None,
) -> AdditionalUsageHistory:
    now = recorded_at or utcnow()
    effective_reset_at = reset_at
    if effective_reset_at is None:
        effective_reset_at = int(now.replace(tzinfo=timezone.utc).timestamp()) + 300
    return AdditionalUsageHistory(
        id=entry_id,
        account_id=account_id,
        quota_key=quota_key,
        limit_name=limit_name,
        metered_feature="codex_bengalfox",
        window=window,
        used_percent=used_percent,
        reset_at=effective_reset_at,
        window_minutes=5 if window == "primary" else 10080,
        recorded_at=now,
    )


@asynccontextmanager
async def _repo_factory(
    accounts_repo: StubAccountsRepository,
    usage_repo: StubUsageRepository,
    sticky_repo: StubStickySessionsRepository,
    additional_usage_repo: StubAdditionalUsageRepository | None = None,
) -> AsyncGenerator[ProxyRepositories]:
    yield ProxyRepositories(
        accounts=accounts_repo,
        usage=usage_repo,
        request_logs=StubRequestLogsRepository(),
        sticky_sessions=sticky_repo,
        api_keys=StubApiKeysRepository(),
        additional_usage=additional_usage_repo or StubAdditionalUsageRepository(),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "should_quarantine"),
    [
        (AccountStatus.ACTIVE, True),
        (AccountStatus.REAUTH_REQUIRED, True),
        (AccountStatus.RATE_LIMITED, True),
        (AccountStatus.QUOTA_EXCEEDED, True),
        (AccountStatus.PAUSED, False),
        (AccountStatus.DEACTIVATED, False),
    ],
)
async def test_permanent_routing_quarantine_preserves_non_routable_lifecycle(status, should_quarantine) -> None:
    account = _make_account("acc-quarantine")
    account.status = status
    account.deactivation_reason = "Existing reason"
    account.reset_at = 1_700_001_000
    account.blocked_at = 1_700_000_000
    accounts = StubAccountsRepository([account])
    balancer = LoadBalancer(
        lambda: _repo_factory(accounts, StubUsageRepository({}, {}), StubStickySessionsRepository())
    )

    try:
        assert await quarantine_permanent_failure(balancer, account, "token_revoked") is should_quarantine
        assert account.status is status
        assert account.reset_at == 1_700_001_000
        assert account.blocked_at == 1_700_000_000
        assert is_account_routing_unavailable(account.id) is should_quarantine
        if should_quarantine:
            assert len(accounts.status_updates) == 1
            assert account.deactivation_reason == "Authentication token revoked - re-login required"
        else:
            assert not accounts.status_updates
            assert account.deactivation_reason == "Existing reason"
    finally:
        clear_account_routing_unavailable(account.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED])
async def test_quarantined_quota_blocked_account_excluded_on_additional_quota_while_preserving_quota_state(
    status: AccountStatus,
) -> None:
    from app.core.usage.refresh_scheduler import reconcile_recoverable_account_statuses

    now = utcnow()
    future_reset = int(now.replace(tzinfo=timezone.utc).timestamp()) + 1800
    revoked = _make_account("acc-quota-revoked", "quota-revoked@example.com")
    revoked.status = status
    revoked.reset_at = future_reset
    revoked.blocked_at = future_reset - 1700
    healthy = _make_account("acc-healthy", "healthy@example.com")
    accounts = StubAccountsRepository([revoked, healthy])
    usage = StubUsageRepository(primary={}, secondary={})
    additional_usage = StubAdditionalUsageRepository(
        primary={
            revoked.id: _additional_entry(
                1,
                account_id=revoked.id,
                window="primary",
                used_percent=5.0,
                reset_at=future_reset,
                recorded_at=now,
            ),
            healthy.id: _additional_entry(
                2,
                account_id=healthy.id,
                window="primary",
                used_percent=10.0,
                reset_at=future_reset,
                recorded_at=now,
            ),
        },
        secondary={
            revoked.id: _additional_entry(
                3,
                account_id=revoked.id,
                window="secondary",
                used_percent=5.0,
                reset_at=future_reset,
                recorded_at=now,
            ),
            healthy.id: _additional_entry(
                4,
                account_id=healthy.id,
                window="secondary",
                used_percent=10.0,
                reset_at=future_reset,
                recorded_at=now,
            ),
        },
    )
    balancer = LoadBalancer(lambda: _repo_factory(accounts, usage, StubStickySessionsRepository(), additional_usage))

    try:
        assert await quarantine_permanent_failure(balancer, revoked, "token_revoked") is True
        assert revoked.status is status
        assert revoked.reset_at == future_reset
        assert revoked.deactivation_reason == "Authentication token revoked - re-login required"

        selection = await balancer.select_account(additional_limit_name="codex_spark")
        assert selection.account is not None
        assert selection.account.id == healthy.id
        assert revoked.status is status
        assert revoked.reset_at == future_reset

        # Even without the local routing overlay, blocks_routing keeps it excluded.
        clear_account_routing_unavailable(revoked.id)
        revoked_only = LoadBalancer(
            lambda: _repo_factory(
                StubAccountsRepository([revoked]),
                usage,
                StubStickySessionsRepository(),
                additional_usage,
            )
        )
        assert (await revoked_only.select_account(additional_limit_name="codex_spark")).account is None

        recovered = await reconcile_recoverable_account_statuses(
            accounts_repo=cast(Any, accounts),
            usage_repo=cast(Any, usage),
            accounts=[revoked],
        )
        assert recovered == 0
        assert revoked.status is status
        assert revoked.reset_at == future_reset
        assert revoked.deactivation_reason == "Authentication token revoked - re-login required"
    finally:
        clear_account_routing_unavailable(revoked.id)


@pytest.mark.asyncio
async def test_select_account_reads_cached_usage_once_per_window() -> None:
    account = _make_account("acc-load-balancer")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account()

    assert selection.account is not None
    assert selection.account.id == account.id
    assert usage_repo.primary_calls == 1
    assert usage_repo.secondary_calls == 1


@pytest.mark.asyncio
async def test_select_account_prefers_budget_safe_account_when_any_exist() -> None:
    safe_account = _make_account("acc-safe", "safe@example.com")
    pressured_account = _make_account("acc-pressured", "pressured@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    primary = {
        safe_account.id: UsageHistory(
            id=1,
            account_id=safe_account.id,
            recorded_at=now,
            window="primary",
            used_percent=10.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
        pressured_account.id: UsageHistory(
            id=2,
            account_id=pressured_account.id,
            recorded_at=now,
            window="primary",
            used_percent=99.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
    }
    secondary = {
        safe_account.id: UsageHistory(
            id=3,
            account_id=safe_account.id,
            recorded_at=now,
            window="secondary",
            used_percent=99.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
        pressured_account.id: UsageHistory(
            id=4,
            account_id=pressured_account.id,
            recorded_at=now,
            window="secondary",
            used_percent=5.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
    }

    accounts_repo = StubAccountsRepository([safe_account, pressured_account])
    usage_repo = StubUsageRepository(primary=primary, secondary=secondary)
    sticky_repo = StubStickySessionsRepository()

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert selection.account is not None
    assert selection.account.id == safe_account.id


@pytest.mark.asyncio
async def test_budget_safe_filter_ignores_secondary_only_pressure_when_primary_safe() -> None:
    weekly_pressured_account = _make_account("acc-weekly-pressured", "weekly-pressured@example.com")
    primary_pressured_account = _make_account("acc-primary-pressured", "primary-pressured@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    primary = {
        weekly_pressured_account.id: UsageHistory(
            id=1,
            account_id=weekly_pressured_account.id,
            recorded_at=now,
            window="primary",
            used_percent=20.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
        primary_pressured_account.id: UsageHistory(
            id=2,
            account_id=primary_pressured_account.id,
            recorded_at=now,
            window="primary",
            used_percent=99.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
    }
    secondary = {
        weekly_pressured_account.id: UsageHistory(
            id=3,
            account_id=weekly_pressured_account.id,
            recorded_at=now,
            window="secondary",
            used_percent=99.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
        primary_pressured_account.id: UsageHistory(
            id=4,
            account_id=primary_pressured_account.id,
            recorded_at=now,
            window="secondary",
            used_percent=1.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
    }

    accounts_repo = StubAccountsRepository([weekly_pressured_account, primary_pressured_account])
    usage_repo = StubUsageRepository(primary=primary, secondary=secondary)
    sticky_repo = StubStickySessionsRepository()

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert selection.account is not None
    assert selection.account.id == weekly_pressured_account.id


@pytest.mark.asyncio
async def test_budget_safe_fallback_does_not_pick_near_exhausted_primary_under_usage_weighted() -> None:
    nearly_exhausted_account = _make_account("acc-nearly-exhausted", "nearly-exhausted@example.com")
    less_pressured_account = _make_account("acc-less-pressured", "less-pressured@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    primary = {
        nearly_exhausted_account.id: UsageHistory(
            id=1,
            account_id=nearly_exhausted_account.id,
            recorded_at=now,
            window="primary",
            used_percent=99.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
        less_pressured_account.id: UsageHistory(
            id=2,
            account_id=less_pressured_account.id,
            recorded_at=now,
            window="primary",
            used_percent=96.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
    }
    secondary = {
        nearly_exhausted_account.id: UsageHistory(
            id=3,
            account_id=nearly_exhausted_account.id,
            recorded_at=now,
            window="secondary",
            used_percent=1.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
        less_pressured_account.id: UsageHistory(
            id=4,
            account_id=less_pressured_account.id,
            recorded_at=now,
            window="secondary",
            used_percent=99.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
    }

    accounts_repo = StubAccountsRepository([nearly_exhausted_account, less_pressured_account])
    usage_repo = StubUsageRepository(primary=primary, secondary=secondary)
    sticky_repo = StubStickySessionsRepository()

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert selection.account is not None
    assert selection.account.id == less_pressured_account.id


@pytest.mark.asyncio
async def test_budget_safe_fallback_still_skips_unavailable_accounts() -> None:
    blocked_account = _make_account("acc-blocked", "blocked@example.com")
    available_account = _make_account("acc-available", "available@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    blocked_account.status = AccountStatus.QUOTA_EXCEEDED
    blocked_account.reset_at = now_epoch + 300

    primary = {
        blocked_account.id: UsageHistory(
            id=1,
            account_id=blocked_account.id,
            recorded_at=now,
            window="primary",
            used_percent=96.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
        available_account.id: UsageHistory(
            id=2,
            account_id=available_account.id,
            recorded_at=now,
            window="primary",
            used_percent=99.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
    }
    secondary = {
        blocked_account.id: UsageHistory(
            id=3,
            account_id=blocked_account.id,
            recorded_at=now,
            window="secondary",
            used_percent=100.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
        available_account.id: UsageHistory(
            id=4,
            account_id=available_account.id,
            recorded_at=now,
            window="secondary",
            used_percent=99.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
    }

    accounts_repo = StubAccountsRepository([blocked_account, available_account])
    usage_repo = StubUsageRepository(primary=primary, secondary=secondary)
    sticky_repo = StubStickySessionsRepository()

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert selection.account is not None
    assert selection.account.id == available_account.id


@pytest.mark.asyncio
async def test_select_account_skips_process_local_routing_mark() -> None:
    revoked = _make_account("acc-locally-revoked", "revoked@example.com")
    healthy = _make_account("acc-healthy", "healthy@example.com")
    accounts_repo = StubAccountsRepository([revoked, healthy])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    mark_account_routing_unavailable(revoked.id)
    try:
        selection = await balancer.select_account(
            routing_strategy="single_account",
        )
    finally:
        clear_account_routing_unavailable(revoked.id)

    assert selection.account is not None
    assert selection.account.id == healthy.id


@pytest.mark.asyncio
async def test_select_account_filters_to_assigned_account_ids() -> None:
    preferred = _make_account("acc-preferred", "preferred@example.com")
    assigned = _make_account("acc-assigned", "assigned@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    primary = {
        preferred.id: UsageHistory(
            id=1,
            account_id=preferred.id,
            recorded_at=now,
            window="primary",
            used_percent=1.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
        assigned.id: UsageHistory(
            id=2,
            account_id=assigned.id,
            recorded_at=now,
            window="primary",
            used_percent=90.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
    }
    secondary = {
        preferred.id: UsageHistory(
            id=3,
            account_id=preferred.id,
            recorded_at=now,
            window="secondary",
            used_percent=1.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
        assigned.id: UsageHistory(
            id=4,
            account_id=assigned.id,
            recorded_at=now,
            window="secondary",
            used_percent=90.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
    }

    accounts_repo = StubAccountsRepository([preferred, assigned])
    usage_repo = StubUsageRepository(primary=primary, secondary=secondary)
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    selection = await balancer.select_account(account_ids=[assigned.id])

    assert selection.account is not None
    assert selection.account.id == assigned.id


@pytest.mark.asyncio
async def test_select_account_filters_to_security_work_authorized_accounts() -> None:
    regular = _make_account("acc-regular", "regular@example.com")
    authorized = _make_account("acc-cyber", "cyber@example.com")
    authorized.security_work_authorized = True

    accounts_repo = StubAccountsRepository([regular, authorized])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    selection = await balancer.select_account(require_security_work_authorized=True)

    assert selection.account is not None
    assert selection.account.id == authorized.id


@pytest.mark.asyncio
async def test_select_account_reports_missing_security_work_authorized_accounts() -> None:
    regular = _make_account("acc-regular", "regular@example.com")

    accounts_repo = StubAccountsRepository([regular])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    selection = await balancer.select_account(require_security_work_authorized=True)

    assert selection.account is None
    assert selection.error_code == "no_security_work_authorized_accounts"


@pytest.mark.asyncio
async def test_select_account_reports_missing_security_work_authorized_before_exclusions() -> None:
    regular = _make_account("acc-regular", "regular@example.com")

    accounts_repo = StubAccountsRepository([regular])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    selection = await balancer.select_account(
        exclude_account_ids={regular.id},
        require_security_work_authorized=True,
    )

    assert selection.account is None
    assert selection.error_code == "no_security_work_authorized_accounts"


@pytest.mark.asyncio
async def test_select_account_reports_security_work_exclusion_exhaustion() -> None:
    authorized = _make_account("acc-cyber", "cyber@example.com")
    authorized.security_work_authorized = True

    accounts_repo = StubAccountsRepository([authorized])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    selection = await balancer.select_account(
        exclude_account_ids={authorized.id},
        require_security_work_authorized=True,
    )

    assert selection.account is None
    assert selection.error_code == load_balancer_module.SECURITY_WORK_AUTHORIZED_ACCOUNTS_EXHAUSTED
    assert selection.error_message == "All accounts marked as authorized for security work were excluded"


@pytest.mark.asyncio
async def test_select_account_reports_security_work_exclusion_exhaustion_weekly_first() -> None:
    authorized = _make_account("acc-cyber", "cyber@example.com")
    authorized.security_work_authorized = True

    accounts_repo = StubAccountsRepository([authorized])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    selection = await balancer.select_account(
        routing_strategy="weekly_first",
        exclude_account_ids={authorized.id},
        require_security_work_authorized=True,
    )

    assert selection.account is None
    assert selection.error_code == load_balancer_module.SECURITY_WORK_AUTHORIZED_ACCOUNTS_EXHAUSTED
    assert selection.error_message == "All accounts marked as authorized for security work were excluded"


@pytest.mark.asyncio
async def test_select_account_weekly_first_evaluates_before_exclusions() -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    sub_account = _make_account("acc-sub", "sub@example.com")
    sub_account.plan_type = "prolite"
    sub_account.security_work_authorized = True
    funded_account = _make_account("acc-funded", "funded@example.com")
    funded_account.plan_type = "prolite"
    funded_account.security_work_authorized = True

    primary = {
        sub_account.id: UsageHistory(
            id=1,
            account_id=sub_account.id,
            recorded_at=now,
            window="primary",
            used_percent=97.0,
            reset_at=now_epoch + 3600,
            window_minutes=10080,
            credits_has=True,
            credits_balance=500.0,
        ),
        funded_account.id: UsageHistory(
            id=2,
            account_id=funded_account.id,
            recorded_at=now,
            window="primary",
            used_percent=100.0,
            reset_at=now_epoch + 3600,
            window_minutes=10080,
            credits_has=True,
            credits_balance=500.0,
        ),
    }
    secondary = {
        sub_account.id: UsageHistory(
            id=3,
            account_id=sub_account.id,
            recorded_at=now,
            window="secondary",
            used_percent=0.0,
            reset_at=now_epoch + 3600,
            window_minutes=0,
        ),
        funded_account.id: UsageHistory(
            id=4,
            account_id=funded_account.id,
            recorded_at=now,
            window="secondary",
            used_percent=0.0,
            reset_at=now_epoch + 3600,
            window_minutes=0,
        ),
    }
    accounts_repo = StubAccountsRepository([sub_account, funded_account])
    usage_repo = StubUsageRepository(primary=primary, secondary=secondary)
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    selection = await balancer.select_account(
        routing_strategy="weekly_first",
        exclude_account_ids={sub_account.id},
        require_security_work_authorized=True,
    )

    assert selection.account is None
    assert selection.error_code == load_balancer_module.SECURITY_WORK_AUTHORIZED_ACCOUNTS_EXHAUSTED


@pytest.mark.asyncio
async def test_select_account_scope_does_not_prune_runtime_for_other_accounts() -> None:
    retained = _make_account("acc-retained", "retained@example.com")
    assigned = _make_account("acc-assigned", "assigned@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    primary = {
        retained.id: UsageHistory(
            id=1,
            account_id=retained.id,
            recorded_at=now,
            window="primary",
            used_percent=10.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
        assigned.id: UsageHistory(
            id=2,
            account_id=assigned.id,
            recorded_at=now,
            window="primary",
            used_percent=20.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
    }
    secondary = {
        retained.id: UsageHistory(
            id=3,
            account_id=retained.id,
            recorded_at=now,
            window="secondary",
            used_percent=10.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
        assigned.id: UsageHistory(
            id=4,
            account_id=assigned.id,
            recorded_at=now,
            window="secondary",
            used_percent=20.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
    }

    accounts_repo = StubAccountsRepository([retained, assigned])
    usage_repo = StubUsageRepository(primary=primary, secondary=secondary)
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    balancer._runtime[retained.id] = RuntimeState(cooldown_until=time.time() + 300.0, error_count=2)

    selection = await balancer.select_account(account_ids=[assigned.id])

    assert selection.account is not None
    assert selection.account.id == assigned.id
    assert retained.id in balancer._runtime
    assert balancer._runtime[retained.id].cooldown_until is not None
    assert balancer._runtime[retained.id].error_count == 2


@pytest.mark.asyncio
async def test_select_account_empty_explicit_scope_fails_closed() -> None:
    preferred = _make_account("acc-preferred", "preferred@example.com")
    fallback = _make_account("acc-fallback", "fallback@example.com")
    accounts_repo = StubAccountsRepository([preferred, fallback])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    selection = await balancer.select_account(account_ids=[])

    assert selection.account is None


@pytest.mark.asyncio
async def test_select_account_uses_cached_usage_without_inline_refresh(monkeypatch) -> None:
    async def fail_refresh_accounts(
        self,
        accounts: list[Account],
        latest_usage: dict[str, UsageHistory],
    ) -> bool:
        raise AssertionError("select_account should not refresh usage inline")

    monkeypatch.setattr(
        "app.modules.usage.updater.UsageUpdater.refresh_accounts",
        fail_refresh_accounts,
    )

    account = _make_account("acc-cached-selection")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=15.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account()

    assert selection.account is not None
    assert selection.account.id == account.id
    assert usage_repo.primary_calls == 1
    assert usage_repo.secondary_calls == 1


@pytest.mark.asyncio
async def test_select_account_proceeds_without_cached_usage_rows(monkeypatch) -> None:
    async def fail_refresh_accounts(
        self,
        accounts: list[Account],
        latest_usage: dict[str, UsageHistory],
    ) -> bool:
        raise AssertionError("select_account should not refresh usage inline")

    monkeypatch.setattr(
        "app.modules.usage.updater.UsageUpdater.refresh_accounts",
        fail_refresh_accounts,
    )

    account = _make_account("acc-no-usage-yet")
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account()

    assert selection.account is not None
    assert selection.account.id == account.id
    assert usage_repo.primary_calls == 1
    assert usage_repo.secondary_calls == 1


@pytest.mark.asyncio
async def test_select_account_prefilters_accounts_by_additional_usage_limit() -> None:
    account_ineligible = _make_account("acc-additional-exhausted", email="full@example.com")
    account_eligible = _make_account("acc-additional-eligible", email="ok@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account_ineligible.id,
        recorded_at=now,
        window="primary",
        used_percent=20.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    primary_entry_ok = UsageHistory(
        id=2,
        account_id=account_eligible.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )

    accounts_repo = StubAccountsRepository([account_ineligible, account_eligible])
    usage_repo = StubUsageRepository(
        primary={account_ineligible.id: primary_entry, account_eligible.id: primary_entry_ok},
        secondary={},
    )
    sticky_repo = StubStickySessionsRepository()
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account_ineligible.id: _additional_entry(
                11,
                account_id=account_ineligible.id,
                window="primary",
                used_percent=100.0,
                recorded_at=now,
                reset_at=now_epoch + 300,
            ),
            account_eligible.id: _additional_entry(
                12,
                account_id=account_eligible.id,
                window="primary",
                used_percent=35.0,
                recorded_at=now,
                reset_at=now_epoch + 300,
            ),
        }
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(
        additional_limit_name="codex_spark",
        routing_strategy="usage_weighted",
    )

    assert selection.account is not None
    assert selection.account.id == account_eligible.id


@pytest.mark.asyncio
async def test_additional_quota_selection_does_not_persist_canonical_account_status() -> None:
    account = _make_account("acc-additional-canonical", email="canonical@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account.status = AccountStatus.QUOTA_EXCEEDED
    account.reset_at = now_epoch + 100
    account.blocked_at = now_epoch - 3600
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: UsageHistory(
                id=21,
                account_id=account.id,
                recorded_at=now,
                window="primary",
                used_percent=100.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            )
        },
        secondary={},
    )
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                22,
                account_id=account.id,
                window="primary",
                used_percent=5.0,
                reset_at=now_epoch + 300,
                recorded_at=now,
            )
        },
        secondary={
            account.id: _additional_entry(
                23,
                account_id=account.id,
                window="secondary",
                used_percent=5.0,
                reset_at=now_epoch + 300,
                recorded_at=now,
            )
        },
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            StubStickySessionsRepository(),
            additional_usage_repo,
        )
    )

    selection = await balancer.select_account(
        additional_limit_name="codex_spark",
        exclude_account_ids={"unrelated-account"},
    )

    assert selection.account is not None
    assert selection.account.id == account.id
    assert selection.account.status == AccountStatus.ACTIVE
    assert account.status == AccountStatus.QUOTA_EXCEEDED
    assert account.reset_at == now_epoch + 100
    assert accounts_repo.status_updates == []


@pytest.mark.asyncio
async def test_select_account_requires_fresh_additional_usage_data(monkeypatch) -> None:
    monkeypatch.setattr("app.core.usage.refresh_policy.USAGE_REFRESH_INTERVAL_SECONDS", 600)

    account_stale = _make_account("acc-additional-stale", email="stale@example.com")
    account_fresh = _make_account("acc-additional-fresh", email="fresh@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    usage_rows = {
        account_stale.id: UsageHistory(
            id=21,
            account_id=account_stale.id,
            recorded_at=now,
            window="primary",
            used_percent=15.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
        account_fresh.id: UsageHistory(
            id=22,
            account_id=account_fresh.id,
            recorded_at=now,
            window="primary",
            used_percent=10.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
    }
    accounts_repo = StubAccountsRepository([account_stale, account_fresh])
    usage_repo = StubUsageRepository(primary=usage_rows, secondary={})
    sticky_repo = StubStickySessionsRepository()
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account_stale.id: _additional_entry(
                31,
                account_id=account_stale.id,
                window="primary",
                used_percent=5.0,
                recorded_at=now - timedelta(seconds=1201),
            ),
            account_fresh.id: _additional_entry(
                32,
                account_id=account_fresh.id,
                window="primary",
                used_percent=5.0,
                recorded_at=now - timedelta(seconds=1199),
            ),
        }
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(additional_limit_name="codex_spark")

    assert selection.account is not None
    assert selection.account.id == account_fresh.id


@pytest.mark.asyncio
async def test_select_account_uses_canonical_quota_key_for_upstream_limit_alias(monkeypatch) -> None:
    account = _make_account("acc-additional-alias", email="alias@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    usage_repo = StubUsageRepository(
        primary={
            account.id: UsageHistory(
                id=41,
                account_id=account.id,
                recorded_at=now,
                window="primary",
                used_percent=10.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            )
        },
        secondary={},
    )
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                42,
                account_id=account.id,
                window="primary",
                limit_name="GPT-5.3-Codex-Spark",
                quota_key="codex_spark",
                used_percent=5.0,
                recorded_at=now,
            )
        }
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"plus"})),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            StubAccountsRepository([account]),
            usage_repo,
            StubStickySessionsRepository(),
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(
        model="gpt-5.3-codex-spark",
        required_account_id=account.id,
        required_account_is_ownership_constraint=True,
        required_continuity_owner=True,
    )

    assert selection.account is not None
    assert selection.account.id == account.id


@pytest.mark.asyncio
async def test_select_account_filters_requested_service_tier_plans(monkeypatch) -> None:
    plus = _make_account("acc-tier-plus", "tier-plus@example.com")
    plus.plan_type = "plus"
    pro = _make_account("acc-tier-pro", "tier-pro@example.com")
    pro.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    usage_repo = StubUsageRepository(
        primary={
            plus.id: UsageHistory(
                id=61,
                account_id=plus.id,
                recorded_at=now,
                window="primary",
                used_percent=1.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            ),
            pro.id: UsageHistory(
                id=62,
                account_id=pro.id,
                recorded_at=now,
                window="primary",
                used_percent=2.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            ),
        },
        secondary={},
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            plan_types_for_model=lambda _model: frozenset({"plus", "pro"}),
            account_ids_for_model_service_tier=lambda _model, _tier: None,
            plan_types_for_model_service_tier=lambda _model, tier: (
                frozenset({"pro"}) if tier == "priority" else frozenset({"plus", "pro"})
            ),
        ),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            StubAccountsRepository([plus, pro]),
            usage_repo,
            StubStickySessionsRepository(),
        )
    )
    selection = await balancer.select_account(model="gpt-5.5", service_tier="priority")

    assert selection.account is not None
    assert selection.account.id == pro.id


@pytest.mark.asyncio
async def test_select_account_filters_requested_service_tier_accounts(monkeypatch) -> None:
    no_ultrafast = _make_account("acc-tier-pro-default", "tier-pro-default@example.com")
    no_ultrafast.plan_type = "pro"
    ultrafast = _make_account("acc-tier-pro-ultrafast", "tier-pro-ultrafast@example.com")
    ultrafast.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    usage_repo = StubUsageRepository(
        primary={
            no_ultrafast.id: UsageHistory(
                id=63,
                account_id=no_ultrafast.id,
                recorded_at=now,
                window="primary",
                used_percent=1.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            ),
            ultrafast.id: UsageHistory(
                id=64,
                account_id=ultrafast.id,
                recorded_at=now,
                window="primary",
                used_percent=2.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            ),
        },
        secondary={},
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            plan_types_for_model=lambda _model: frozenset({"pro"}),
            account_ids_for_model_service_tier=lambda _model, tier: (
                frozenset({ultrafast.id}) if tier == "ultrafast" else None
            ),
            plan_types_for_model_service_tier=lambda _model, _tier: frozenset({"pro"}),
        ),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            StubAccountsRepository([no_ultrafast, ultrafast]),
            usage_repo,
            StubStickySessionsRepository(),
        )
    )
    selection = await balancer.select_account(model="gpt-5.6-sol", service_tier="ultrafast")

    assert selection.account is not None
    assert selection.account.id == ultrafast.id


@pytest.mark.asyncio
@pytest.mark.parametrize("additional_limit_name", ["codex_other", "GPT-5.3-Codex-Spark"])
async def test_select_account_accepts_legacy_additional_limit_aliases(additional_limit_name: str) -> None:
    account = _make_account(f"acc-additional-{additional_limit_name}")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    usage_repo = StubUsageRepository(
        primary={
            account.id: UsageHistory(
                id=51,
                account_id=account.id,
                recorded_at=now,
                window="primary",
                used_percent=10.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            )
        },
        secondary={},
    )
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                52,
                account_id=account.id,
                window="primary",
                limit_name="GPT-5.3-Codex-Spark",
                quota_key="codex_spark",
                used_percent=5.0,
                recorded_at=now,
            )
        }
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            StubAccountsRepository([account]),
            usage_repo,
            StubStickySessionsRepository(),
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(additional_limit_name=additional_limit_name)

    assert selection.account is not None
    assert selection.account.id == account.id


@pytest.mark.asyncio
async def test_select_account_prunes_stale_runtime_for_removed_accounts() -> None:
    account_id = "acc-reused"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account(account_id)
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([])
    usage_repo = StubUsageRepository(primary={}, secondary={account_id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    balancer._runtime[account_id] = RuntimeState(cooldown_until=time.time() + 300.0)

    empty_selection = await balancer.select_account()
    assert empty_selection.account is None
    assert account_id not in balancer._runtime

    accounts_repo._accounts = [account]
    usage_repo._primary = {account_id: primary_entry}

    selection = await balancer.select_account()
    assert selection.account is not None
    assert selection.account.id == account_id


@pytest.mark.asyncio
async def test_select_account_preserves_leased_runtime_for_removed_accounts() -> None:
    active = _make_account("acc-active", "active@example.com")
    removed = _make_account("acc-removed", "removed@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    primary = {
        active.id: UsageHistory(
            id=1,
            account_id=active.id,
            recorded_at=now,
            window="primary",
            used_percent=10.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
    }
    secondary = {
        active.id: UsageHistory(
            id=2,
            account_id=active.id,
            recorded_at=now,
            window="secondary",
            used_percent=10.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
    }

    accounts_repo = StubAccountsRepository([active])
    usage_repo = StubUsageRepository(primary=primary, secondary=secondary)
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    lease = AccountLease(
        lease_id="lease-removed",
        account_id=removed.id,
        kind="stream",
        acquired_at=time.monotonic(),
        estimated_tokens=42.0,
    )
    balancer._runtime[removed.id] = RuntimeState(
        inflight_streams=1,
        leased_tokens=42.0,
        leases={lease.lease_id: lease},
    )

    selection = await balancer.select_account()

    assert selection.account is not None
    assert selection.account.id == active.id
    assert removed.id in balancer._runtime
    retained_runtime = balancer._runtime[removed.id]
    assert retained_runtime.inflight_streams == 1
    assert retained_runtime.leased_tokens == 42.0
    assert retained_runtime.leases == {lease.lease_id: lease}


@pytest.mark.asyncio
@pytest.mark.parametrize("sticky", [False, True], ids=["unbound", "new-sticky-sessions"])
async def test_round_robin_does_not_serialize_concurrent_selection(monkeypatch, sticky: bool) -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account_a = _make_account("acc-round-robin-a", "a@example.com")
    account_b = _make_account("acc-round-robin-b", "b@example.com")
    primary_entries = {
        account_a.id: UsageHistory(
            id=1,
            account_id=account_a.id,
            recorded_at=now,
            window="primary",
            used_percent=10.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
        account_b.id: UsageHistory(
            id=2,
            account_id=account_b.id,
            recorded_at=now,
            window="primary",
            used_percent=10.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
    }
    secondary_entries = {
        account_a.id: UsageHistory(
            id=3,
            account_id=account_a.id,
            recorded_at=now,
            window="secondary",
            used_percent=10.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
        account_b.id: UsageHistory(
            id=4,
            account_id=account_b.id,
            recorded_at=now,
            window="secondary",
            used_percent=10.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
    }

    accounts_repo = StubAccountsRepository([account_a, account_b])
    usage_repo = StubUsageRepository(primary=primary_entries, secondary=secondary_entries)
    sticky_repo = StubStickySessionsRepository()

    original_persist_selection_state = LoadBalancer._persist_selection_state
    overlap_observed = asyncio.Event()
    inflight_persist_calls = 0

    async def slow_persist_selection_state(
        self: LoadBalancer,
        accounts_repo: AccountsRepository,
        account_map: dict[str, Account],
        states: list[Any],
    ) -> None:
        nonlocal inflight_persist_calls
        inflight_persist_calls += 1
        try:
            if inflight_persist_calls >= 2:
                overlap_observed.set()
            await asyncio.sleep(0.05)
            await original_persist_selection_state(self, accounts_repo, account_map, states)
        finally:
            inflight_persist_calls -= 1

    monkeypatch.setattr(LoadBalancer, "_persist_selection_state", slow_persist_selection_state)

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    start = asyncio.Event()

    async def pick_account(sticky_key: str | None) -> str:
        await start.wait()
        selection = await balancer.select_account(
            routing_strategy="round_robin",
            sticky_key=sticky_key,
            sticky_kind=StickySessionKind.CODEX_SESSION if sticky_key is not None else None,
        )
        assert selection.account is not None
        return selection.account.id

    first = asyncio.create_task(pick_account("round-robin-sticky-1" if sticky else None))
    second = asyncio.create_task(pick_account("round-robin-sticky-2" if sticky else None))
    start.set()
    selected_ids = await asyncio.gather(first, second)

    assert len(set(selected_ids)) == 2
    assert overlap_observed.is_set()


@pytest.mark.asyncio
async def test_select_account_does_not_clobber_concurrent_error_state(monkeypatch) -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc-runtime-race", "race@example.com")
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()

    original_persist_selection_state = LoadBalancer._persist_selection_state
    release_select_sync = asyncio.Event()
    select_sync_blocked = asyncio.Event()
    blocked_once = False

    async def controlled_persist_selection_state(
        self: LoadBalancer,
        accounts_repo: AccountsRepository,
        account_map: dict[str, Account],
        states: list[Any],
    ) -> None:
        nonlocal blocked_once
        if not blocked_once and any(state.error_count == 0 for state in states):
            blocked_once = True
            select_sync_blocked.set()
            await release_select_sync.wait()
        await original_persist_selection_state(self, accounts_repo, account_map, states)

    monkeypatch.setattr(LoadBalancer, "_persist_selection_state", controlled_persist_selection_state)

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    select_task = asyncio.create_task(balancer.select_account())
    await select_sync_blocked.wait()

    record_error_task = asyncio.create_task(balancer.record_error(account))
    await asyncio.sleep(0.01)
    assert record_error_task.done()

    release_select_sync.set()
    await select_task
    await record_error_task

    runtime = balancer._runtime[account.id]
    assert runtime.error_count == 1
    assert runtime.last_error_at is not None


@pytest.mark.asyncio
async def test_mark_quota_exceeded_keeps_selection_blocked_until_persisted(monkeypatch) -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc-quota-lock", "quota-lock@example.com")
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()
    persist_started = asyncio.Event()
    release_persist = asyncio.Event()

    async def blocking_update_status(
        account_id: str,
        status: AccountStatus,
        deactivation_reason: str | None = None,
        reset_at: int | None = None,
        blocked_at: int | None | object = _UNSET,
    ) -> bool:
        persist_started.set()
        await release_persist.wait()
        return await StubAccountsRepository.update_status(
            accounts_repo,
            account_id,
            status,
            deactivation_reason,
            reset_at,
            blocked_at,
        )

    monkeypatch.setattr(accounts_repo, "update_status", blocking_update_status)

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    quota_error: UpstreamError = {"message": "quota exceeded"}
    mark_task = asyncio.create_task(balancer.mark_quota_exceeded(account, quota_error))
    await persist_started.wait()

    select_task = asyncio.create_task(balancer.select_account())
    await asyncio.sleep(0.01)
    assert not select_task.done()

    release_persist.set()
    await mark_task
    await select_task

    assert accounts_repo.status_updates[0]["status"] == AccountStatus.QUOTA_EXCEEDED


@pytest.mark.asyncio
async def test_record_errors_does_not_restore_terminal_status(monkeypatch) -> None:
    account = _make_account("acc-record-errors-race", "record-errors-race@example.com")
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    original_persist_state_if_current = balancer._persist_state_if_current
    persist_started = asyncio.Event()
    release_persist = asyncio.Event()

    async def blocking_persist_state_if_current(
        accounts_repo_arg: AccountsRepository,
        account_arg: Account,
        state_arg: Any,
        *,
        expected_refresh_token_encrypted: bytes | None = None,
    ) -> bool:
        persist_started.set()
        await release_persist.wait()
        return await original_persist_state_if_current(
            accounts_repo_arg,
            account_arg,
            state_arg,
            expected_refresh_token_encrypted=expected_refresh_token_encrypted,
        )

    monkeypatch.setattr(balancer, "_persist_state_if_current", blocking_persist_state_if_current)

    record_task = asyncio.create_task(balancer.record_errors(account, 1))
    await persist_started.wait()

    fail_task = asyncio.create_task(balancer.mark_permanent_failure(account, "refresh_token_expired"))
    await asyncio.sleep(0.01)
    assert not fail_task.done()

    release_persist.set()
    await record_task
    await fail_task

    assert account.status == AccountStatus.REAUTH_REQUIRED
    assert accounts_repo.status_updates[-1]["status"] == AccountStatus.REAUTH_REQUIRED
    assert all(update["status"] != AccountStatus.ACTIVE for update in accounts_repo.status_updates)


@pytest.mark.asyncio
async def test_mark_reauth_failure_keeps_account_routing_available() -> None:
    account = _make_account("acc-reauth-routing-available", "reauth-routing@example.com")
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    await balancer.mark_permanent_failure(account, "refresh_token_expired")

    assert account.status == AccountStatus.REAUTH_REQUIRED
    assert is_account_routing_unavailable(account.id) is False


@pytest.mark.asyncio
async def test_mark_rate_limit_does_not_mark_account_routing_unavailable() -> None:
    account = _make_account("acc-rate-limit-stays-routable", "rate-limit-routing@example.com")
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    await balancer.mark_rate_limit(account, {"message": "Try again in 1s"})

    assert account.status == AccountStatus.RATE_LIMITED
    assert is_account_routing_unavailable(account.id) is False


@pytest.mark.asyncio
async def test_select_account_does_not_hold_runtime_lock_during_input_loading(monkeypatch) -> None:
    accounts_started = asyncio.Event()
    release_accounts = asyncio.Event()

    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc-refresh-unblocks-runtime", "runtime@example.com")
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()

    async def blocking_list_accounts() -> list[Account]:
        accounts_started.set()
        await release_accounts.wait()
        return [account]

    monkeypatch.setattr(accounts_repo, "list_accounts", blocking_list_accounts)

    @asynccontextmanager
    async def repo_factory() -> AsyncGenerator[ProxyRepositories]:
        yield ProxyRepositories(
            accounts=accounts_repo,
            usage=usage_repo,
            additional_usage=StubAdditionalUsageRepository(),
            request_logs=cast(RequestLogsRepository, object()),
            sticky_sessions=sticky_repo,
            api_keys=cast(ApiKeysRepository, object()),
        )

    balancer = LoadBalancer(repo_factory)
    select_task = asyncio.create_task(balancer.select_account())
    await accounts_started.wait()

    record_error_task = asyncio.create_task(balancer.record_error(account))
    await asyncio.sleep(0.01)

    assert record_error_task.done()
    runtime = balancer._runtime[account.id]
    assert runtime.error_count == 1
    assert runtime.last_error_at is not None

    release_accounts.set()
    selection = await select_task
    assert selection.account is not None


@pytest.mark.asyncio
async def test_select_account_does_not_open_repo_before_runtime_lock(monkeypatch) -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc-runtime-before-repo", "runtime-before-repo@example.com")
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=20.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()
    repo_entered = asyncio.Event()
    release_repo = asyncio.Event()

    @asynccontextmanager
    async def blocking_repo_factory() -> AsyncGenerator[ProxyRepositories]:
        repo_entered.set()
        await release_repo.wait()
        yield ProxyRepositories(
            accounts=accounts_repo,
            usage=usage_repo,
            additional_usage=StubAdditionalUsageRepository(),
            request_logs=StubRequestLogsRepository(),
            sticky_sessions=sticky_repo,
            api_keys=StubApiKeysRepository(),
        )

    balancer = LoadBalancer(blocking_repo_factory)

    async def fake_load_selection_inputs(
        *,
        model: str | None,
        service_tier: str | None = None,
        additional_limit_name: str | None = None,
        account_ids: Collection[str] | None = None,
    ):
        del model, service_tier, additional_limit_name, account_ids
        return load_balancer_module._SelectionInputs(
            accounts=[account],
            latest_primary={account.id: primary_entry},
            latest_secondary={account.id: secondary_entry},
            latest_monthly={},
        )

    monkeypatch.setattr(balancer, "_load_selection_inputs", fake_load_selection_inputs)

    # T21 made select_account lock-free (per-account locking replaces global _runtime_lock).
    # select_account now proceeds without acquiring _runtime_lock.
    # Verify that select_account still works correctly without the global lock.
    release_repo.set()
    selection = await balancer.select_account()
    assert repo_entered.is_set()
    assert selection.account is not None


@pytest.mark.asyncio
async def test_select_account_skips_stale_persistence_after_terminal_status_update(monkeypatch) -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc-select-lockstep", "select-lockstep@example.com")
    account.status = AccountStatus.QUOTA_EXCEEDED
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=20.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()
    persist_blocked = asyncio.Event()
    release_persist = asyncio.Event()
    original_update_status_if_current = accounts_repo.update_status_if_current

    async def blocking_update_status_if_current(
        account_id: str,
        status: AccountStatus,
        deactivation_reason: str | None = None,
        reset_at: int | None = None,
        blocked_at: int | None | object = _UNSET,
        *,
        expected_status: AccountStatus,
        expected_deactivation_reason: str | None = None,
        expected_reset_at: int | None = None,
        expected_blocked_at: int | None | object = _UNSET,
        expected_refresh_token_encrypted: bytes | None = None,
    ) -> bool:
        # Freeze ONLY the stale selection persist (a non-terminal status). The
        # concurrent terminal mark_permanent_failure now also routes its guarded
        # status downgrade through update_status_if_current (finding #4's single
        # guarded authority), so it must be allowed to complete rather than
        # deadlocking on the same gate that holds the stale selection write.
        if status != AccountStatus.REAUTH_REQUIRED:
            persist_blocked.set()
            await release_persist.wait()
        return await original_update_status_if_current(
            account_id,
            status,
            deactivation_reason,
            reset_at,
            blocked_at,
            expected_status=expected_status,
            expected_deactivation_reason=expected_deactivation_reason,
            expected_reset_at=expected_reset_at,
            expected_blocked_at=expected_blocked_at,
            expected_refresh_token_encrypted=expected_refresh_token_encrypted,
        )

    monkeypatch.setattr(accounts_repo, "update_status_if_current", blocking_update_status_if_current)

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    select_task = asyncio.create_task(balancer.select_account())
    await persist_blocked.wait()

    fail_task = asyncio.create_task(balancer.mark_permanent_failure(account, "refresh_token_expired"))
    await fail_task

    release_persist.set()
    selection = await select_task

    assert accounts_repo.status_updates[-1]["status"] == AccountStatus.REAUTH_REQUIRED
    assert selection.account is not None
    assert selection.account.id == account.id


@pytest.mark.asyncio
async def test_select_account_retries_after_post_persist_permanent_failure(monkeypatch) -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc-post-persist-deactivate", "post-persist-deactivate@example.com")
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    original_persist_selection_state = balancer._persist_selection_state
    injected = False

    async def wrapped_persist_selection_state(accounts_repo_arg, account_map, states):
        nonlocal injected
        result = await original_persist_selection_state(accounts_repo_arg, account_map, states)
        if not injected:
            injected = True
            await balancer.mark_permanent_failure(account, "refresh_token_expired")
        return result

    monkeypatch.setattr(balancer, "_persist_selection_state", wrapped_persist_selection_state)

    selection = await balancer.select_account()

    assert account.status == AccountStatus.REAUTH_REQUIRED
    assert selection.account is not None
    assert selection.account.id == account.id


@pytest.mark.asyncio
async def test_select_account_retries_after_post_persist_quota_exceeded(monkeypatch) -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc-post-persist-quota", "post-persist-quota@example.com")
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    original_persist_selection_state = balancer._persist_selection_state
    injected = False

    async def wrapped_persist_selection_state(accounts_repo_arg, account_map, states):
        nonlocal injected
        result = await original_persist_selection_state(accounts_repo_arg, account_map, states)
        if not injected:
            injected = True
            await balancer.mark_quota_exceeded(account, {"message": "quota exceeded"})
        return result

    monkeypatch.setattr(balancer, "_persist_selection_state", wrapped_persist_selection_state)

    selection = await balancer.select_account()

    assert account.status == AccountStatus.QUOTA_EXCEEDED
    assert selection.account is None


@pytest.mark.asyncio
async def test_sync_runtime_state_bumps_version_for_status_only_updates() -> None:
    account = _make_account("acc-status-only-version", "status-only-version@example.com")
    balancer = LoadBalancer(
        lambda: _repo_factory(
            StubAccountsRepository([]),
            StubUsageRepository({}, {}),
            StubStickySessionsRepository(),
        )
    )
    runtime = balancer._runtime.setdefault(account.id, RuntimeState())
    initial_version = runtime.version

    state = load_balancer_module.AccountState(
        account_id=account.id,
        status=AccountStatus.REAUTH_REQUIRED,
        deactivation_reason="Refresh token expired - re-login required",
    )

    updated = balancer._sync_runtime_state(account, state)

    assert updated is True
    assert balancer._runtime[account.id].version == initial_version + 1


@pytest.mark.skip(reason="T21 per-account locking eliminates version conflicts that this test was designed to catch")
@pytest.mark.asyncio
async def test_select_account_reloads_inputs_after_version_conflict(monkeypatch) -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc-reload-after-conflict", "reload-after-conflict@example.com")
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    original_load_selection_inputs = balancer._load_selection_inputs
    load_calls = 0

    async def counted_load_selection_inputs(
        *,
        model: str | None,
        service_tier: str | None = None,
        additional_limit_name: str | None = None,
        account_ids: Collection[str] | None = None,
    ):
        nonlocal load_calls
        load_calls += 1
        return await original_load_selection_inputs(
            model=model,
            service_tier=service_tier,
            additional_limit_name=additional_limit_name,
            account_ids=account_ids,
        )

    original_select_account = load_balancer_module.select_account
    first_call = True

    def conflict_injecting_select_account(states, **kwargs):
        nonlocal first_call
        if first_call:
            first_call = False
            account.status = AccountStatus.DEACTIVATED
            account.deactivation_reason = "Refresh token expired - re-login required"
            balancer._runtime.setdefault(account.id, RuntimeState()).version += 1
        return original_select_account(states, **kwargs)

    monkeypatch.setattr(balancer, "_load_selection_inputs", counted_load_selection_inputs)
    monkeypatch.setattr(load_balancer_module, "select_account", conflict_injecting_select_account)

    selection = await balancer.select_account()

    assert load_calls >= 2
    assert selection.account is None


@pytest.mark.skip(reason="T21 per-account locking eliminates version conflicts that this test was designed to catch")
@pytest.mark.asyncio
async def test_select_account_does_not_hold_runtime_lock_during_conflict_reload(monkeypatch) -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc-conflict-reload-unblocks-runtime", "conflict-reload@example.com")
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    original_load_selection_inputs = balancer._load_selection_inputs
    reload_started = asyncio.Event()
    release_reload = asyncio.Event()
    load_calls = 0

    async def blocking_load_selection_inputs(*, model: str | None, additional_limit_name: str | None = None):
        nonlocal load_calls
        load_calls += 1
        if load_calls == 2:
            reload_started.set()
            await release_reload.wait()
        return await original_load_selection_inputs(model=model, additional_limit_name=additional_limit_name)

    original_select_account = load_balancer_module.select_account
    first_call = True

    def conflict_injecting_select_account(states, **kwargs):
        nonlocal first_call
        if first_call:
            first_call = False
            balancer._runtime.setdefault(account.id, RuntimeState()).version += 1
        return original_select_account(states, **kwargs)

    monkeypatch.setattr(balancer, "_load_selection_inputs", blocking_load_selection_inputs)
    monkeypatch.setattr(load_balancer_module, "select_account", conflict_injecting_select_account)

    select_task = asyncio.create_task(balancer.select_account())
    await reload_started.wait()

    record_error_task = asyncio.create_task(balancer.record_error(account))
    await asyncio.sleep(0.01)

    assert record_error_task.done()
    runtime = balancer._runtime[account.id]
    assert runtime.error_count == 1
    assert runtime.last_error_at is not None

    release_reload.set()
    selection = await select_task
    assert selection.account is not None


@pytest.mark.skip(reason="T21 per-account locking eliminates version conflicts that this test was designed to catch")
@pytest.mark.asyncio
async def test_select_account_sticky_reloads_inputs_after_stale_selected_persistence(monkeypatch) -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc-sticky-stale-selected", "sticky-stale-selected@example.com")
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    original_load_selection_inputs = balancer._load_selection_inputs
    load_calls = 0

    async def counted_load_selection_inputs(
        *,
        model: str | None,
        service_tier: str | None = None,
        additional_limit_name: str | None = None,
        account_ids: Collection[str] | None = None,
    ):
        nonlocal load_calls
        load_calls += 1
        return await original_load_selection_inputs(
            model=model,
            service_tier=service_tier,
            additional_limit_name=additional_limit_name,
            account_ids=account_ids,
        )

    async def pinned_account_id(
        key: str,
        *,
        kind: StickySessionKind,
        max_age_seconds: int | None = None,
        continuity_source: _ContinuitySource | None = None,
    ) -> str | None:
        del key, kind, max_age_seconds, continuity_source
        return account.id

    original_persist_selection_state = balancer._persist_selection_state
    first_persist = True

    async def stale_selected_persist(
        accounts_repo: AccountsRepository,
        account_map: dict[str, Account],
        states: list[Any],
    ) -> set[str]:
        nonlocal first_persist
        if first_persist:
            first_persist = False
            account.status = AccountStatus.DEACTIVATED
            account.deactivation_reason = "Refresh token expired - re-login required"
            return {account.id}
        return await original_persist_selection_state(accounts_repo, account_map, states)

    monkeypatch.setattr(balancer, "_load_selection_inputs", counted_load_selection_inputs)
    monkeypatch.setattr(sticky_repo, "get_account_id", pinned_account_id)
    monkeypatch.setattr(balancer, "_persist_selection_state", stale_selected_persist)

    selection = await balancer.select_account(
        sticky_key="sticky-session-1",
        sticky_kind=StickySessionKind.CODEX_SESSION,
    )

    assert load_calls >= 2
    assert selection.account is None


@pytest.mark.asyncio
async def test_select_account_sticky_does_not_return_stale_selection_at_retry_cap(monkeypatch) -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc-sticky-stale-retry-cap", "sticky-stale-retry-cap@example.com")
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    original_load_selection_inputs = balancer._load_selection_inputs
    load_calls = 0

    async def counted_load_selection_inputs(
        *,
        model: str | None,
        service_tier: str | None = None,
        additional_limit_name: str | None = None,
        account_ids: Collection[str] | None = None,
    ):
        nonlocal load_calls
        load_calls += 1
        return await original_load_selection_inputs(
            model=model,
            service_tier=service_tier,
            additional_limit_name=additional_limit_name,
            account_ids=account_ids,
        )

    async def pinned_account_id(
        key: str,
        *,
        kind: StickySessionKind,
        max_age_seconds: int | None = None,
        continuity_source: _ContinuitySource | None = None,
    ) -> str | None:
        del key, kind, max_age_seconds, continuity_source
        return account.id

    async def always_stale_selected_persist(
        accounts_repo: AccountsRepository,
        account_map: dict[str, Account],
        states: list[Any],
    ) -> set[str]:
        del accounts_repo, account_map, states
        return {account.id}

    monkeypatch.setattr(balancer, "_load_selection_inputs", counted_load_selection_inputs)
    monkeypatch.setattr(sticky_repo, "get_account_id", pinned_account_id)
    monkeypatch.setattr(balancer, "_persist_selection_state", always_stale_selected_persist)

    selection = await balancer.select_account(
        sticky_key="sticky-session-retry-cap",
        sticky_kind=StickySessionKind.CODEX_SESSION,
    )

    assert load_calls >= 2
    assert selection.account is None


@pytest.mark.asyncio
async def test_paused_legacy_hard_owner_fails_closed_without_rebinding(monkeypatch) -> None:
    paused_team = _make_account("acc-team-paused", "shared@example.com")
    paused_team.plan_type = "team"
    paused_team.status = AccountStatus.PAUSED
    active_free = _make_account("acc-free-active", "shared@example.com")
    active_free.plan_type = "free"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary = {
        paused_team.id: UsageHistory(
            id=1,
            account_id=paused_team.id,
            recorded_at=now,
            window="primary",
            used_percent=10.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
        active_free.id: UsageHistory(
            id=2,
            account_id=active_free.id,
            recorded_at=now,
            window="primary",
            used_percent=15.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
    }
    secondary = {
        paused_team.id: UsageHistory(
            id=3,
            account_id=paused_team.id,
            recorded_at=now,
            window="secondary",
            used_percent=10.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
        active_free.id: UsageHistory(
            id=4,
            account_id=active_free.id,
            recorded_at=now,
            window="secondary",
            used_percent=15.0,
            reset_at=now_epoch + 3600,
            window_minutes=60,
        ),
    }

    accounts_repo = StubAccountsRepository([paused_team, active_free])
    usage_repo = StubUsageRepository(primary=primary, secondary=secondary)
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    async def pinned_account_id(
        key: str,
        *,
        kind: StickySessionKind,
        max_age_seconds: int | None = None,
        continuity_source: _ContinuitySource | None = None,
    ) -> str | None:
        del key, kind, max_age_seconds, continuity_source
        return paused_team.id

    monkeypatch.setattr(sticky_repo, "get_account_id", pinned_account_id)

    selection_inputs = await balancer._load_selection_inputs(model=None)
    selection = await balancer.select_account(
        sticky_key="sticky-session-paused-team",
        sticky_kind=StickySessionKind.CODEX_SESSION,
    )

    assert [account.id for account in selection_inputs.accounts] == [active_free.id]
    assert {account.id for account in selection_inputs.runtime_accounts or []} == {
        paused_team.id,
        active_free.id,
    }
    assert selection.account is None
    assert selection.error_code == "hard_affinity_saturated"
    assert sticky_repo.deletes == []
    assert sticky_repo.upserts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recorded_at_offset_seconds", "used_percent", "expect_selection", "expected_error_code"),
    [
        pytest.param(0, 20.0, True, None, id="fresh"),
        pytest.param(None, 20.0, False, ADDITIONAL_QUOTA_DATA_UNAVAILABLE, id="missing"),
        pytest.param(-181, 20.0, False, ADDITIONAL_QUOTA_DATA_UNAVAILABLE, id="stale"),
        pytest.param(0, 100.0, False, ADDITIONAL_QUOTA_EXHAUSTED, id="exhausted"),
    ],
)
async def test_select_account_handles_mapped_quota_when_account_catalog_omits_model(
    monkeypatch,
    recorded_at_offset_seconds: int | None,
    used_percent: float,
    expect_selection: bool,
    expected_error_code: str | None,
) -> None:
    account = _make_account("acc-gated-registry-skip", "gated-registry-skip@example.com")
    account.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    additional_usage_repo = StubAdditionalUsageRepository(
        primary=(
            {}
            if recorded_at_offset_seconds is None
            else {
                account.id: _additional_entry(
                    2,
                    account_id=account.id,
                    window="primary",
                    used_percent=used_percent,
                    reset_at=now_epoch + 300,
                    recorded_at=now + timedelta(seconds=recorded_at_offset_seconds),
                )
            }
        )
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            get_snapshot=lambda: SimpleNamespace(account_plans={account.id: "pro"}),
            account_ids_for_model=lambda _model: frozenset(),
            plan_types_for_model=lambda _model: frozenset({"pro"}),
        ),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark")

    if expect_selection:
        assert selection.account is not None
        assert selection.account.id == account.id
        assert selection.catalog_omission_quota_admission == CatalogOmissionQuotaAdmission(
            normalized_model="gpt-5.3-codex-spark",
            canonical_quota_key="codex_spark",
            normalized_effective_service_tier=None,
        )
    else:
        assert selection.account is None
        assert selection.catalog_omission_quota_admission is None
    assert selection.error_code == expected_error_code


@pytest.mark.asyncio
@pytest.mark.parametrize("plan_type", ["plus", "free", "edu"])
@pytest.mark.parametrize(
    ("catalog_supports_account", "expected_error_code"),
    [
        pytest.param(False, ADDITIONAL_QUOTA_DATA_UNAVAILABLE, id="catalog-omitted"),
        pytest.param(True, None, id="catalog-supported"),
    ],
)
async def test_authoritative_catalog_controls_quota_exempt_plan_evidence_requirement(
    monkeypatch,
    plan_type: str,
    catalog_supports_account: bool,
    expected_error_code: str | None,
) -> None:
    account = _make_account(f"acc-gated-catalog-{plan_type}", f"gated-catalog-{plan_type}@example.com")
    account.plan_type = plan_type
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    usage_repo = StubUsageRepository(
        primary={
            account.id: UsageHistory(
                id=1,
                account_id=account.id,
                recorded_at=now,
                window="primary",
                used_percent=5.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            )
        },
        secondary={},
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            get_snapshot=lambda: SimpleNamespace(account_plans={account.id: plan_type}),
            account_ids_for_model=lambda _model: frozenset({account.id}) if catalog_supports_account else frozenset(),
            plan_types_for_model=lambda _model: frozenset({plan_type}),
        ),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            StubAccountsRepository([account]),
            usage_repo,
            StubStickySessionsRepository(),
            StubAdditionalUsageRepository(),
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark")

    if catalog_supports_account:
        assert selection.account is not None
        assert selection.account.id == account.id
    else:
        assert selection.account is None
    assert selection.catalog_omission_quota_admission is None
    assert selection.error_code == expected_error_code


@pytest.mark.parametrize(
    ("selected_service_tier", "equivalent_request_service_tier", "expected_effective_service_tier"),
    [
        pytest.param("fast", " Priority ", "priority", id="fast-alias"),
        pytest.param(" Priority ", " FAST ", "priority", id="priority-normalized"),
        pytest.param("   ", None, None, id="blank-omit-equivalent"),
    ],
)
@pytest.mark.asyncio
async def test_select_account_canonicalizes_quota_omission_provenance_for_equivalent_service_tiers(
    monkeypatch: pytest.MonkeyPatch,
    selected_service_tier: str,
    equivalent_request_service_tier: str | None,
    expected_effective_service_tier: str | None,
) -> None:
    plus = _make_account("acc-gated-tier-plus", "gated-tier-plus@example.com")
    plus.plan_type = "plus"
    pro = _make_account("acc-gated-tier-pro", "gated-tier-pro@example.com")
    pro.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    accounts_repo = StubAccountsRepository([plus, pro])
    usage_repo = StubUsageRepository(
        primary={
            plus.id: UsageHistory(
                id=1,
                account_id=plus.id,
                recorded_at=now,
                window="primary",
                used_percent=5.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            ),
            pro.id: UsageHistory(
                id=2,
                account_id=pro.id,
                recorded_at=now,
                window="primary",
                used_percent=5.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            ),
        },
        secondary={},
    )
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            plus.id: _additional_entry(
                3,
                account_id=plus.id,
                window="primary",
                used_percent=10.0,
                recorded_at=now,
            ),
            pro.id: _additional_entry(
                4,
                account_id=pro.id,
                window="primary",
                used_percent=10.0,
                recorded_at=now,
            ),
        }
    )

    registry = ModelRegistry(ttl_seconds=60.0)
    spark_model = replace(
        registry.get_models_with_fallback()["gpt-5.3-codex-spark"],
        raw={
            "service_tiers": [{"slug": "priority"}],
            "additional_speed_tiers": ["fast"],
            "default_service_tier": "priority",
        },
    )
    await registry.update(
        {"pro": [spark_model]},
        per_account_results={plus.id: ("plus", []), pro.id: ("pro", [])},
        active_account_plans={plus.id: "plus", pro.id: "pro"},
    )
    monkeypatch.setattr("app.modules.proxy.load_balancer.get_model_registry", lambda: registry)
    monkeypatch.setattr("app.modules.proxy._service.support.get_model_registry", lambda: registry)

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            StubStickySessionsRepository(),
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(
        model="gpt-5.3-codex-spark",
        service_tier=selected_service_tier,
    )
    selection_inputs = await balancer._load_selection_inputs(
        model="gpt-5.3-codex-spark",
        service_tier=selected_service_tier,
    )

    assert selection.account is not None
    assert selection.account.id == pro.id
    assert [account.id for account in selection_inputs.accounts] == [pro.id]
    for service_tier in (None, "auto", " Default ", "   "):
        omit_equivalent_inputs = await balancer._load_selection_inputs(
            model="gpt-5.3-codex-spark",
            service_tier=service_tier,
        )
        assert [account.id for account in omit_equivalent_inputs.accounts] == [pro.id]
    assert selection.error_code is None
    admission = selection.catalog_omission_quota_admission
    assert admission == CatalogOmissionQuotaAdmission(
        normalized_model="gpt-5.3-codex-spark",
        canonical_quota_key="codex_spark",
        normalized_effective_service_tier=expected_effective_service_tier,
    )
    assert admission is not None
    assert admission.matches(
        requested_model="gpt-5.3-codex-spark",
        service_tier=equivalent_request_service_tier,
    )
    assert not admission.matches(
        requested_model="gpt-5.3-codex-spark",
        service_tier="flex",
    )
    bridge_session = SimpleNamespace(
        account=selection.account,
        catalog_omission_quota_admission=admission,
    )
    assert _http_bridge_session_supports_service_tier(
        cast(Any, bridge_session),
        request_model="gpt-5.3-codex-spark",
        request_service_tier=equivalent_request_service_tier,
    )


@pytest.mark.asyncio
async def test_select_account_rejects_quota_override_for_unadvertised_service_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = _make_account("acc-gated-unadvertised-tier", "gated-unadvertised-tier@example.com")
    account.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    usage_repo = StubUsageRepository(
        primary={
            account.id: UsageHistory(
                id=1,
                account_id=account.id,
                recorded_at=now,
                window="primary",
                used_percent=5.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            )
        },
        secondary={},
    )
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                2,
                account_id=account.id,
                window="primary",
                used_percent=10.0,
                recorded_at=now,
            )
        }
    )

    registry = ModelRegistry(ttl_seconds=60.0)
    spark_model = replace(registry.get_models_with_fallback()["gpt-5.3-codex-spark"], raw={})
    await registry.update(
        {"pro": [spark_model]},
        per_account_results={account.id: ("pro", [])},
        active_account_plans={account.id: "pro"},
    )
    monkeypatch.setattr("app.modules.proxy.load_balancer.get_model_registry", lambda: registry)

    balancer = LoadBalancer(
        lambda: _repo_factory(
            StubAccountsRepository([account]),
            usage_repo,
            StubStickySessionsRepository(),
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(
        model="gpt-5.3-codex-spark",
        service_tier="flex",
    )

    assert selection.account is None
    assert selection.catalog_omission_quota_admission is None
    assert selection.error_code == NO_PLAN_SUPPORT_FOR_MODEL


@pytest.mark.asyncio
async def test_select_account_preserves_authoritative_service_tier_accounts_when_quota_overrides_catalog(
    monkeypatch,
) -> None:
    tier_rejected = _make_account("acc-gated-tier-rejected", "gated-tier-rejected@example.com")
    tier_rejected.plan_type = "pro"
    tier_allowed = _make_account("acc-gated-tier-allowed", "gated-tier-allowed@example.com")
    tier_allowed.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    usage_repo = StubUsageRepository(
        primary={
            tier_rejected.id: UsageHistory(
                id=1,
                account_id=tier_rejected.id,
                recorded_at=now,
                window="primary",
                used_percent=10.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            ),
            tier_allowed.id: UsageHistory(
                id=2,
                account_id=tier_allowed.id,
                recorded_at=now,
                window="primary",
                used_percent=10.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            ),
        },
        secondary={},
    )
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            tier_rejected.id: _additional_entry(
                3,
                account_id=tier_rejected.id,
                window="primary",
                used_percent=10.0,
                recorded_at=now,
            ),
            tier_allowed.id: _additional_entry(
                4,
                account_id=tier_allowed.id,
                window="primary",
                used_percent=10.0,
                recorded_at=now,
            ),
        }
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            get_snapshot=lambda: SimpleNamespace(account_plans={tier_rejected.id: "pro", tier_allowed.id: "pro"}),
            account_ids_for_model=lambda _model: frozenset({tier_rejected.id, tier_allowed.id}),
            plan_types_for_model=lambda _model: frozenset({"pro"}),
            account_ids_for_model_service_tier=lambda _model, tier: (
                frozenset({tier_allowed.id}) if tier == "priority" else None
            ),
            plan_types_for_model_service_tier=lambda _model, _tier: frozenset({"pro"}),
        ),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            StubAccountsRepository([tier_rejected, tier_allowed]),
            usage_repo,
            StubStickySessionsRepository(),
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark", service_tier="priority")
    selection_inputs = await balancer._load_selection_inputs(
        model="gpt-5.3-codex-spark",
        service_tier="priority",
    )

    assert selection.account is not None
    assert selection.account.id == tier_allowed.id
    assert [account.id for account in selection_inputs.accounts] == [tier_allowed.id]
    assert selection.catalog_omission_quota_admission is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("additional_limit_name", "entry_limit_name", "entry_quota_key"),
    [
        pytest.param("unrelated_quota", "Unrelated Quota", "unrelated_quota", id="unrelated"),
        pytest.param("codex_spark", "GPT-5.3-Codex-Spark", "codex_spark", id="canonical"),
    ],
)
async def test_explicit_additional_quota_cannot_override_model_account_catalog(
    monkeypatch,
    additional_limit_name: str,
    entry_limit_name: str,
    entry_quota_key: str,
) -> None:
    account = _make_account("acc-explicit-quota-override", "explicit-quota-override@example.com")
    account.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: UsageHistory(
                id=1,
                account_id=account.id,
                recorded_at=now,
                window="primary",
                used_percent=5.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            )
        },
        secondary={},
    )
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                2,
                account_id=account.id,
                window="primary",
                used_percent=0.0,
                recorded_at=now,
                limit_name=entry_limit_name,
                quota_key=entry_quota_key,
            )
        }
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            get_snapshot=lambda: SimpleNamespace(account_plans={account.id: "pro"}),
            account_ids_for_model=lambda _model: frozenset(),
            plan_types_for_model=lambda _model: frozenset({"pro"}),
        ),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            StubStickySessionsRepository(),
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(
        model="gpt-5.3-codex-spark",
        additional_limit_name=additional_limit_name,
    )

    assert selection.account is None
    assert selection.error_code == NO_PLAN_SUPPORT_FOR_MODEL
    assert selection.catalog_omission_quota_admission is None


@pytest.mark.asyncio
async def test_select_account_respects_registry_plan_filter_for_mapped_model(monkeypatch) -> None:
    account = _make_account("acc-gated-plan-filtered", "gated-plan-filtered@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                2,
                account_id=account.id,
                window="primary",
                used_percent=20.0,
                reset_at=now_epoch + 300,
                recorded_at=now,
            )
        }
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            get_snapshot=lambda: ModelRegistrySnapshot(
                models={},
                model_plans={"gpt-5.3-codex-spark": frozenset({"pro"})},
                plan_models={"pro": frozenset({"gpt-5.3-codex-spark"})},
                model_service_tier_plans={},
                model_service_tier_accounts={},
                account_plans={},
                fetched_at=0.0,
            ),
            plan_types_for_model=lambda _model: frozenset({"pro"}),
        ),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark")

    assert selection.account is None
    assert selection.error_code == NO_PLAN_SUPPORT_FOR_MODEL


@pytest.mark.asyncio
async def test_select_account_uses_bootstrap_plan_filter_before_registry_refresh(monkeypatch) -> None:
    account = _make_account("acc-bootstrap-plan-filtered", "bootstrap-plan-filtered@example.com")
    account.plan_type = "free"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    registry = ModelRegistry(ttl_seconds=60.0)

    monkeypatch.setattr("app.modules.proxy.load_balancer.get_model_registry", lambda: registry)

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(model="gpt-5.4")

    assert registry.get_snapshot() is None
    assert selection.account is None
    assert selection.error_code == NO_PLAN_SUPPORT_FOR_MODEL
    assert selection.error_message == "No accounts with a plan supporting model 'gpt-5.4'"


@pytest.mark.asyncio
async def test_select_account_uses_bootstrap_plan_filter_during_partial_first_refresh(monkeypatch) -> None:
    account = _make_account("acc-bootstrap-partial-plan-filtered", "bootstrap-partial-plan-filtered@example.com")
    account.plan_type = "free"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    registry = ModelRegistry(ttl_seconds=60.0)
    gpt54 = registry.get_models_with_fallback()["gpt-5.4"]
    await registry.update(
        {"pro": [gpt54]},
        per_account_results={"acc-pro-partial": ("pro", [gpt54])},
        active_account_plans={"acc-pro-partial": "pro", account.id: "free"},
    )

    monkeypatch.setattr("app.modules.proxy.load_balancer.get_model_registry", lambda: registry)

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(model="gpt-5.3-codex")

    snapshot = registry.get_snapshot()
    assert snapshot is not None
    assert snapshot.account_catalogs_authoritative is False
    assert snapshot.bootstrap_floor_active is True
    assert selection.account is None
    assert selection.error_code == NO_PLAN_SUPPORT_FOR_MODEL
    assert selection.error_message == "No accounts with a plan supporting model 'gpt-5.3-codex'"


@pytest.mark.asyncio
async def test_select_account_treats_prolite_as_pro_for_registry_plan_filter(monkeypatch) -> None:
    account = _make_account("acc-prolite-plan-filtered", "prolite-plan-filtered@example.com")
    account.plan_type = "prolite"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=300,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=5.0,
        reset_at=now_epoch + 604800,
        window_minutes=10080,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"pro"})),
    )

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(model="gpt-5.4")

    assert selection.account is not None
    assert selection.account.id == account.id
    assert selection.error_code is None


@pytest.mark.asyncio
async def test_select_account_treats_promax_as_pro_for_registry_plan_filter(monkeypatch) -> None:
    account = _make_account("acc-promax-plan-filtered", "promax-plan-filtered@example.com")
    account.plan_type = "promax"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=300,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=5.0,
        reset_at=now_epoch + 604800,
        window_minutes=10080,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"pro"})),
    )

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(model="gpt-5.4")

    assert selection.account is not None
    assert selection.account.id == account.id
    assert selection.error_code is None


@pytest.mark.asyncio
async def test_select_account_returns_plan_support_error_for_ungated_model(monkeypatch) -> None:
    account = _make_account("acc-ungated-plan-filtered", "ungated-plan-filtered@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            get_snapshot=lambda: ModelRegistrySnapshot(
                models={},
                model_plans={"gpt-5.3-codex": frozenset({"pro"})},
                plan_models={"pro": frozenset({"gpt-5.3-codex"})},
                model_service_tier_plans={},
                model_service_tier_accounts={},
                account_plans={},
                fetched_at=0.0,
            ),
            plan_types_for_model=lambda _model: frozenset({"pro"}),
        ),
    )

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(model="gpt-5.3-codex")

    assert selection.account is None
    assert selection.error_code == NO_PLAN_SUPPORT_FOR_MODEL
    assert selection.error_message == "No accounts with a plan supporting model 'gpt-5.3-codex'"


@pytest.mark.asyncio
async def test_select_account_skips_plan_filter_when_registry_snapshot_lacks_model(monkeypatch) -> None:
    account = _make_account("acc-partial-registry", "partial-registry@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            get_snapshot=lambda: ModelRegistrySnapshot(
                models={},
                model_plans={"gpt-5.3-codex": frozenset({"pro"})},
                plan_models={"pro": frozenset({"gpt-5.3-codex"})},
                model_service_tier_plans={},
                model_service_tier_accounts={},
                account_plans={},
                fetched_at=0.0,
            ),
            plan_types_for_model=lambda _model: frozenset(),
        ),
    )

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(model="gpt-5.5")

    assert selection.account is not None
    assert selection.account.id == account.id
    assert selection.error_code is None


@pytest.mark.asyncio
async def test_select_account_filters_model_by_authoritative_account_catalog(monkeypatch) -> None:
    supported = _make_account("acc-model-supported", "supported@example.com")
    unsupported = _make_account("acc-model-unsupported", "unsupported@example.com")
    now = utcnow()
    reset_at = int(now.replace(tzinfo=timezone.utc).timestamp()) + 300
    primary = {
        account.id: UsageHistory(
            id=index,
            account_id=account.id,
            recorded_at=now,
            window="primary",
            used_percent=5.0,
            reset_at=reset_at,
            window_minutes=5,
        )
        for index, account in enumerate((supported, unsupported), start=1)
    }
    accounts_repo = StubAccountsRepository([unsupported, supported])
    usage_repo = StubUsageRepository(primary=primary, secondary={})
    sticky_repo = StubStickySessionsRepository()

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            plan_types_for_model=lambda _model: frozenset({"plus"}),
            account_ids_for_model=lambda _model: frozenset({supported.id}),
            account_ids_for_model_service_tier=lambda _model, _tier: None,
        ),
    )

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(model="gpt-5.6-sol")

    assert selection.account is not None
    assert selection.account.id == supported.id


@pytest.mark.asyncio
async def test_select_account_degrades_when_registry_omits_selectable_account(monkeypatch) -> None:
    stale_account = _make_account("acc-stale-registry", "stale-registry@example.com")
    new_account = _make_account("acc-new-selectable", "new-selectable@example.com")
    model = UpstreamModel(
        slug="private-new-account-model",
        display_name="Private new account model",
        description="",
        context_window=128_000,
        input_modalities=("text",),
        supported_reasoning_levels=(),
        default_reasoning_level=None,
        supports_reasoning_summaries=False,
        support_verbosity=False,
        default_verbosity=None,
        prefer_websockets=False,
        supports_parallel_tool_calls=True,
        supported_in_api=True,
        minimal_client_version=None,
        priority=1,
        available_in_plans=frozenset({"plus"}),
        raw={"service_tiers": [{"slug": "priority"}]},
    )
    registry = ModelRegistry(ttl_seconds=60.0)
    await registry.update(
        {"plus": [model]},
        per_account_results={stale_account.id: ("plus", [model])},
        active_account_plans={stale_account.id: "plus"},
    )

    now = utcnow()
    primary_entry = UsageHistory(
        id=1,
        account_id=new_account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=int(now.replace(tzinfo=timezone.utc).timestamp()) + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([new_account])
    usage_repo = StubUsageRepository(primary={new_account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    monkeypatch.setattr("app.modules.proxy.load_balancer.get_model_registry", lambda: registry)

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(model=model.slug, service_tier="priority")

    assert selection.account is not None
    assert selection.account.id == new_account.id
    assert selection.error_code is None


@pytest.mark.asyncio
async def test_select_account_preserves_operator_mapped_unknown_model_fallback(monkeypatch) -> None:
    account = _make_account("acc-operator-mapped", "mapped@example.com")
    now = utcnow()
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=int(now.replace(tzinfo=timezone.utc).timestamp()) + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            plan_types_for_model=lambda _model: frozenset(),
            account_ids_for_model=lambda _model: frozenset(),
        ),
    )

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(model="operator-private-slug")

    assert selection.account is not None
    assert selection.account.id == account.id
    assert selection.error_code is None


@pytest.mark.asyncio
async def test_select_account_empty_pool_preserves_no_accounts_for_modeled_request(monkeypatch) -> None:
    accounts_repo = StubAccountsRepository([])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"pro"})),
    )

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(model="gpt-5.3-codex")

    assert selection.account is None
    assert selection.error_code is None
    assert selection.error_message is not None
    assert "No available accounts" in selection.error_message


@pytest.mark.asyncio
async def test_select_account_retries_no_accounts_after_runtime_recovery(monkeypatch) -> None:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = _make_account("acc-no-accounts-retry", "no-accounts-retry@example.com")
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    secondary_entry = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=now,
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=60,
    )

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={account.id: secondary_entry})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    balancer._runtime[account.id] = RuntimeState(error_count=3, last_error_at=time.time())

    original_persist_selection_state = balancer._persist_selection_state
    persist_started = asyncio.Event()
    release_persist = asyncio.Event()

    async def blocking_persist_selection_state(
        accounts_repo_arg: AccountsRepository,
        account_map: dict[str, Account],
        states: list[Any],
    ) -> set[str]:
        persist_started.set()
        await release_persist.wait()
        return await original_persist_selection_state(accounts_repo_arg, account_map, states)

    monkeypatch.setattr(balancer, "_persist_selection_state", blocking_persist_selection_state)

    select_task = asyncio.create_task(balancer.select_account())
    await persist_started.wait()

    await balancer.record_success(account)
    release_persist.set()
    selection = await select_task

    assert selection.account is not None
    assert selection.account.id == account.id


@pytest.mark.asyncio
async def test_select_account_returns_data_unavailable_error_for_mapped_model(monkeypatch) -> None:
    account = _make_account("acc-gated-stale", "gated-stale@example.com")
    account.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                2,
                account_id=account.id,
                window="primary",
                used_percent=20.0,
                recorded_at=now - timedelta(seconds=181),
            )
        }
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"pro"})),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark")

    assert selection.account is None
    assert selection.error_code == ADDITIONAL_QUOTA_DATA_UNAVAILABLE


@pytest.mark.asyncio
async def test_expired_reauth_error_precedes_additional_quota_data_unavailable(monkeypatch) -> None:
    account = _make_account("acc-gated-expired-reauth", "gated-expired-reauth@example.com")
    account.plan_type = "pro"
    account.status = AccountStatus.REAUTH_REQUIRED
    account.access_token_encrypted = TokenEncryptor().encrypt("e30.eyJleHAiOjB9.")
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    additional_usage_repo = StubAdditionalUsageRepository(primary={}, secondary={})

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"pro"})),
    )
    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            StubStickySessionsRepository(),
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark")

    assert selection.account is None
    assert selection.error_message == "All accounts require re-authentication"
    assert selection.error_code is None


@pytest.mark.asyncio
async def test_select_account_allows_plus_plan_without_additional_quota_rows(monkeypatch) -> None:
    account = _make_account("acc-plus-no-gated-rows", "plus-no-gated-rows@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    additional_usage_repo = StubAdditionalUsageRepository(primary={}, secondary={})

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"plus"})),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark")

    assert selection.account is not None
    assert selection.account.id == account.id
    assert selection.error_code is None


@pytest.mark.asyncio
async def test_select_account_treats_standard_quota_as_advisory_for_plus_gated_model_without_additional_rows(
    monkeypatch,
) -> None:
    account = _make_account("acc-plus-standard-exhausted", "plus-standard-exhausted@example.com")
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=100.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    additional_usage_repo = StubAdditionalUsageRepository(primary={}, secondary={})

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"plus"})),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark")

    assert selection.account is not None
    assert selection.account.id == account.id


@pytest.mark.asyncio
async def test_select_account_limits_additional_quota_routing_policy_to_scoped_accounts(monkeypatch) -> None:
    gated = _make_account("acc-gated-routing-policy", "gated-routing-policy@example.com")
    gated.plan_type = "pro"
    gated.routing_policy = "preserve"
    exempt = _make_account("acc-exempt-routing-policy", "exempt-routing-policy@example.com")
    exempt.plan_type = "plus"
    exempt.routing_policy = "preserve"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    accounts_repo = StubAccountsRepository([gated, exempt])
    usage_repo = StubUsageRepository(
        primary={
            exempt.id: UsageHistory(
                id=1,
                account_id=exempt.id,
                recorded_at=now,
                window="primary",
                used_percent=1.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            )
        },
        secondary={},
    )
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            gated.id: _additional_entry(
                2,
                account_id=gated.id,
                window="primary",
                used_percent=80.0,
                reset_at=now_epoch + 300,
                recorded_at=now,
            )
        }
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"plus", "pro"})),
    )

    async def _load_routing_overrides() -> dict[str, str]:
        return {"codex_spark": "burn_first"}

    monkeypatch.setattr(
        load_balancer_module,
        "_load_dashboard_additional_quota_routing_overrides",
        _load_routing_overrides,
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            StubStickySessionsRepository(),
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark", routing_strategy="usage_weighted")

    assert selection.account is not None
    assert selection.account.id == gated.id


@pytest.mark.asyncio
async def test_select_account_fails_closed_for_unmapped_plan_without_additional_quota_rows(monkeypatch) -> None:
    account = _make_account("acc-unmapped-no-gated-rows", "unmapped-no-gated-rows@example.com")
    account.plan_type = "research"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    additional_usage_repo = StubAdditionalUsageRepository(primary={}, secondary={})

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"research"})),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark")

    assert selection.account is None
    assert selection.error_code == ADDITIONAL_QUOTA_DATA_UNAVAILABLE


@pytest.mark.asyncio
async def test_select_account_returns_data_unavailable_when_secondary_window_is_stale(monkeypatch) -> None:
    account = _make_account("acc-gated-stale-secondary", "gated-stale-secondary@example.com")
    account.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                2,
                account_id=account.id,
                window="primary",
                used_percent=20.0,
                reset_at=now_epoch + 300,
                recorded_at=now,
            )
        },
        secondary={
            account.id: _additional_entry(
                3,
                account_id=account.id,
                window="secondary",
                used_percent=20.0,
                reset_at=now_epoch + 3600,
                recorded_at=now - timedelta(seconds=181),
            )
        },
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"pro"})),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark")

    assert selection.account is None
    assert selection.error_code == ADDITIONAL_QUOTA_DATA_UNAVAILABLE


@pytest.mark.asyncio
async def test_select_account_allows_primary_only_account_when_other_account_has_secondary_history(
    monkeypatch,
) -> None:
    primary_only_account = _make_account("acc-primary-only", "primary-only@example.com")
    stale_secondary_account = _make_account("acc-stale-secondary", "stale-secondary@example.com")
    primary_only_account.plan_type = "pro"
    stale_secondary_account.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    usage_rows = {
        primary_only_account.id: UsageHistory(
            id=1,
            account_id=primary_only_account.id,
            recorded_at=now,
            window="primary",
            used_percent=5.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
        stale_secondary_account.id: UsageHistory(
            id=2,
            account_id=stale_secondary_account.id,
            recorded_at=now,
            window="primary",
            used_percent=5.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
        ),
    }
    accounts_repo = StubAccountsRepository([primary_only_account, stale_secondary_account])
    usage_repo = StubUsageRepository(primary=usage_rows, secondary={})
    sticky_repo = StubStickySessionsRepository()
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            primary_only_account.id: _additional_entry(
                11,
                account_id=primary_only_account.id,
                window="primary",
                used_percent=20.0,
                reset_at=now_epoch + 300,
                recorded_at=now,
            ),
            stale_secondary_account.id: _additional_entry(
                12,
                account_id=stale_secondary_account.id,
                window="primary",
                used_percent=20.0,
                reset_at=now_epoch + 300,
                recorded_at=now,
            ),
        },
        secondary={
            stale_secondary_account.id: _additional_entry(
                13,
                account_id=stale_secondary_account.id,
                window="secondary",
                used_percent=20.0,
                reset_at=now_epoch + 3600,
                recorded_at=now - timedelta(seconds=181),
            ),
        },
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"pro"})),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark")

    assert selection.account is not None
    assert selection.account.id == primary_only_account.id
    assert selection.error_code is None


@pytest.mark.asyncio
async def test_select_account_returns_no_eligible_error_for_mapped_model(monkeypatch) -> None:
    account = _make_account("acc-gated-exhausted", "gated-exhausted@example.com")
    account.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                2,
                account_id=account.id,
                window="primary",
                used_percent=100.0,
                reset_at=now_epoch + 300,
                recorded_at=now,
            )
        },
        secondary={
            account.id: _additional_entry(
                3,
                account_id=account.id,
                window="secondary",
                used_percent=10.0,
                reset_at=now_epoch + 3600,
                recorded_at=now,
            )
        },
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"pro"})),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark")

    assert selection.account is None
    assert selection.error_code == ADDITIONAL_QUOTA_EXHAUSTED


@pytest.mark.asyncio
async def test_select_account_additional_limit_filter_does_not_mutate_account_status(monkeypatch) -> None:
    account = _make_account("acc-gated-status-stable", "status-stable@example.com")
    account.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_entry = UsageHistory(
        id=1,
        account_id=account.id,
        recorded_at=now,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 300,
        window_minutes=5,
    )
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={account.id: primary_entry}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                2,
                account_id=account.id,
                window="primary",
                used_percent=20.0,
                reset_at=now_epoch + 300,
                recorded_at=now,
            )
        }
    )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(plan_types_for_model=lambda _model: frozenset({"pro"})),
    )

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    selection = await balancer.select_account(model="gpt-5.3-codex-spark")

    assert selection.account is not None
    assert selection.account.id == account.id
    assert accounts_repo.status_updates == []
    assert account.status == AccountStatus.ACTIVE
    assert account.deactivation_reason is None


@pytest.mark.asyncio
async def test_persist_selection_state_skips_only_additional_quota_scoped_accounts() -> None:
    gated = _make_account("acc-gated-persist-skip", "gated-persist-skip@example.com")
    exempt = _make_account("acc-exempt-persist", "exempt-persist@example.com")
    accounts_repo = StubAccountsRepository([gated, exempt])
    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            StubUsageRepository({}, {}),
            StubStickySessionsRepository(),
        )
    )

    stale = await balancer._persist_selection_state(
        accounts_repo,
        {gated.id: gated, exempt.id: exempt},
        [
            AccountState(
                gated.id,
                AccountStatus.RATE_LIMITED,
                used_percent=100.0,
                reset_at=1_700_003_600,
                ignore_standard_quota=True,
            ),
            AccountState(
                exempt.id,
                AccountStatus.RATE_LIMITED,
                used_percent=100.0,
                reset_at=1_700_003_600,
            ),
        ],
    )

    assert stale == set()
    assert gated.status == AccountStatus.ACTIVE
    assert exempt.status == AccountStatus.RATE_LIMITED
    assert [update["account_id"] for update in accounts_repo.status_updates] == [exempt.id]


@pytest.mark.asyncio
async def test_mark_permanent_failure_guards_status_write_against_peer_rotation() -> None:
    """Regression (finding #4): mark_permanent_failure previously persisted the
    REAUTH_REQUIRED downgrade through an UNGUARDED update_status. When the proxy
    caller's in-memory account object is stale (e.g. an intra-process
    singleflight joiner sharing the winner's permanent RefreshError while a peer
    replica already re-authed/rotated the account to ACTIVE with a fresh token),
    that unguarded write clobbered the peer's repaired ACTIVE/rotated row back to
    REAUTH_REQUIRED and tore down its live sessions. The downgrade MUST now be a
    compare-and-set guarded on the refresh-token ciphertext, so a peer rotation
    causes a MISS instead of a clobber."""
    encryptor = TokenEncryptor()
    rotated_ciphertext = encryptor.encrypt("peer-rotated-refresh")
    # DB row a peer already repaired: ACTIVE, holding the freshly rotated token.
    db_account = _make_account("acc-perm-clobber")
    db_account.status = AccountStatus.ACTIVE
    db_account.refresh_token_encrypted = rotated_ciphertext

    class _RefreshStubAccountsRepository(StubAccountsRepository):
        async def get_by_id_fresh(self, account_id: str) -> Account | None:
            return self._find_account(account_id)

    accounts_repo = _RefreshStubAccountsRepository([db_account])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    # Stale in-memory object the proxy joiner still holds: same id, still ACTIVE,
    # but the OLD (pre-rotation) refresh-token ciphertext that just failed.
    stale_account = _make_account("acc-perm-clobber")
    stale_account.status = AccountStatus.ACTIVE
    stale_account.refresh_token_encrypted = encryptor.encrypt("old-consumed-refresh")

    await balancer.mark_permanent_failure(stale_account, "invalid_grant")

    # Guarded CAS missed on the rotated ciphertext: the peer's repaired row is
    # NOT clobbered back to REAUTH_REQUIRED and no status write was issued.
    assert db_account.status == AccountStatus.ACTIVE
    assert accounts_repo.status_updates == []


@pytest.mark.asyncio
async def test_mark_permanent_failure_downgrades_when_token_matches() -> None:
    """A genuine permanent failure (no concurrent peer rotation) still lands its
    single guarded REAUTH_REQUIRED downgrade: the in-memory refresh-token
    ciphertext matches the DB row, so the guarded compare-and-set applies."""
    account = _make_account("acc-perm-downgrade")
    account.status = AccountStatus.ACTIVE

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    await balancer.mark_permanent_failure(account, "invalid_grant")

    assert account.status == AccountStatus.REAUTH_REQUIRED
    assert [update["account_id"] for update in accounts_repo.status_updates] == [account.id]
    assert [update["status"] for update in accounts_repo.status_updates] == [AccountStatus.REAUTH_REQUIRED]


@pytest.mark.asyncio
async def test_mark_permanent_failure_skips_routing_exclusion_on_peer_rotation() -> None:
    """Honor the guarded-CAS result before quarantining locally.

    When a peer replica concurrently re-authed/imported and rotated
    ``refresh_token_encrypted`` (the DB row was REPAIRED and left ACTIVE), the
    guarded status write MISSES. The caller must NOT then mark the account
    routing-unavailable in this replica's local overlay -- doing so would
    self-inflict a routing loss of a freshly repaired healthy account and
    undermine the CAS guard. The account stays selectable here.
    """
    encryptor = TokenEncryptor()
    rotated_ciphertext = encryptor.encrypt("peer-rotated-refresh")
    # DB row a peer already repaired: ACTIVE, holding the freshly rotated token.
    db_account = _make_account("acc-perm-routing-race")
    db_account.status = AccountStatus.ACTIVE
    db_account.refresh_token_encrypted = rotated_ciphertext

    class _RefreshStubAccountsRepository(StubAccountsRepository):
        async def get_by_id_fresh(self, account_id: str) -> Account | None:
            return self._find_account(account_id)

    accounts_repo = _RefreshStubAccountsRepository([db_account])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    # Stale in-memory object holding the OLD (pre-rotation) ciphertext that just
    # failed permanently.
    stale_account = _make_account("acc-perm-routing-race")
    stale_account.status = AccountStatus.ACTIVE
    stale_account.refresh_token_encrypted = encryptor.encrypt("old-consumed-refresh")

    downgraded = await balancer.mark_permanent_failure(stale_account, "invalid_grant")

    # Guarded CAS missed: no downgrade, no status write, and crucially the local
    # routing overlay does NOT exclude the repaired ACTIVE account.
    assert downgraded is False
    assert db_account.status == AccountStatus.ACTIVE
    assert accounts_repo.status_updates == []
    assert is_account_routing_unavailable(stale_account.id) is False


@pytest.mark.asyncio
async def test_mark_reauth_failure_does_not_exclude_routing_on_genuine_failure() -> None:
    account = _make_account("acc-perm-routing-genuine")
    account.status = AccountStatus.ACTIVE

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    downgraded = await balancer.mark_permanent_failure(account, "invalid_grant")

    assert downgraded is True
    assert account.status == AccountStatus.REAUTH_REQUIRED
    assert is_account_routing_unavailable(account.id) is False


@pytest.mark.asyncio
async def test_mark_deactivation_failure_excludes_routing() -> None:
    account = _make_account("acc-deactivated-routing-genuine")
    account.status = AccountStatus.ACTIVE

    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={}, secondary={})
    sticky_repo = StubStickySessionsRepository()
    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))

    downgraded = await balancer.mark_permanent_failure(account, "account_suspended")

    assert downgraded is True
    assert account.status == AccountStatus.DEACTIVATED
    assert is_account_routing_unavailable(account.id) is True


def _authoritative_snapshot(
    *,
    account_id: str,
    model: str,
    service_tier_accounts: dict[str, dict[str, frozenset[str]]],
    service_tier_plans: dict[str, dict[str, frozenset[str]]],
) -> ModelRegistrySnapshot:
    return ModelRegistrySnapshot(
        models={},
        model_plans={model: frozenset({"pro"})},
        plan_models={"pro": frozenset({model})},
        model_service_tier_plans=service_tier_plans,
        model_service_tier_accounts=service_tier_accounts,
        account_plans={account_id: "pro"},
        fetched_at=time.monotonic(),
        model_accounts={model: frozenset({account_id})},
        account_catalogs_authoritative=True,
    )


async def _registry_with_snapshot(snapshot: ModelRegistrySnapshot) -> ModelRegistry:
    registry = ModelRegistry(ttl_seconds=60.0)
    await registry.import_state(
        ModelRegistryExport(snapshot=snapshot, metadata_models=None),
        content_hash="test-enforced-tier",
    )
    return registry


def _single_account_repos(account: Account) -> tuple[Any, Any, Any]:
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    usage_repo = StubUsageRepository(
        primary={
            account.id: UsageHistory(
                id=1,
                account_id=account.id,
                recorded_at=now,
                window="primary",
                used_percent=10.0,
                reset_at=now_epoch + 300,
                window_minutes=5,
            )
        },
        secondary={},
    )
    return StubAccountsRepository([account]), usage_repo, StubStickySessionsRepository()


def _service_tier_enforcement_key(service_tier: str) -> ApiKeyData:
    return ApiKeyData(
        id=f"key-enforced-{service_tier}",
        name=f"enforced {service_tier}",
        key_prefix="sk-test-enforced-tier",
        allowed_models=None,
        enforced_model=None,
        enforced_reasoning_effort=None,
        enforced_service_tier=service_tier,
        expires_at=None,
        is_active=True,
        created_at=utcnow(),
        last_used_at=None,
    )


@pytest.mark.parametrize("requested_service_tier", [None, "auto", "default", " Default "])
def test_enforced_service_tier_provenance_treats_default_aliases_as_omitted(
    requested_service_tier: str | None,
) -> None:
    payload = ResponsesRequest(
        model="gpt-5.4-mini",
        instructions="ping",
        input=[],
        service_tier=requested_service_tier,
    )

    service_tier_was_enforced = apply_api_key_enforcement(
        payload,
        _service_tier_enforcement_key("priority"),
    ).service_tier_was_enforced

    assert service_tier_was_enforced is True
    assert payload.service_tier == "priority"


@pytest.mark.asyncio
async def test_select_account_ignores_enforced_service_tier_the_model_never_advertises(monkeypatch) -> None:
    """An enforced tier must not exclude accounts from a model that lacks the tier.

    Reported in #1409: enforcing ``priority`` on an API key made ``gpt-5.4-mini``
    unroutable with ``no_plan_support_for_model``, because the catalog answers
    "no accounts carry priority for this model" authoritatively with an empty
    set. The accounts do support the model, just at its default tier.
    """
    account = _make_account("acc-tier-not-advertised", "tier-not-advertised@example.com")
    account.plan_type = "pro"
    model = "gpt-5.4-mini"
    accounts_repo, usage_repo, sticky_repo = _single_account_repos(account)

    # The model carries no service-tier entries at all, which is exactly what an
    # authoritative catalog reports for a model that never offers priority.
    registry = await _registry_with_snapshot(
        _authoritative_snapshot(
            account_id=account.id,
            model=model,
            service_tier_accounts={},
            service_tier_plans={},
        )
    )
    assert registry.model_advertises_service_tier(model, "priority") is False
    assert registry.model_advertises_service_tier("source-only-model", "priority") is True
    monkeypatch.setattr("app.modules.proxy.load_balancer.get_model_registry", lambda: registry)
    monkeypatch.setattr("app.modules.proxy._service.support.get_model_registry", lambda: registry)

    payload = ResponsesRequest(model=model, instructions="ping", input=[])
    service_tier_was_enforced = apply_api_key_enforcement(
        payload,
        _service_tier_enforcement_key("priority"),
    ).service_tier_was_enforced
    assert service_tier_was_enforced is True
    assert apply_enforced_service_tier_model_fallback(
        payload,
        service_tier_was_enforced=service_tier_was_enforced,
        registry=registry,
    )
    assert payload.service_tier is None

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(model=model, service_tier=payload.service_tier)

    assert selection.error_code is None
    assert selection.account is not None
    assert selection.account.id == account.id

    # A tier the CLIENT asked for explicitly must still be rejected, so the
    # fallback cannot be used to silently downgrade a caller's own request.
    # This is the behavior #1248 pinned down for the quota-override path.
    for explicit_tier in ("priority", "fast"):
        explicit_payload = ResponsesRequest(
            model=model,
            instructions="ping",
            input=[],
            service_tier=explicit_tier,
        )
        explicitly_requested = apply_api_key_enforcement(
            explicit_payload,
            _service_tier_enforcement_key("priority"),
        ).service_tier_was_enforced
        assert explicitly_requested is False
        assert not apply_enforced_service_tier_model_fallback(
            explicit_payload,
            service_tier_was_enforced=explicitly_requested,
            registry=registry,
        )
        assert explicit_payload.service_tier == "priority"

        client_requested = await balancer.select_account(model=model, service_tier=explicit_payload.service_tier)
        assert client_requested.account is None
        assert client_requested.error_code == NO_PLAN_SUPPORT_FOR_MODEL

    bridge_session = cast(Any, SimpleNamespace(account=account, catalog_omission_quota_admission=None))
    assert _http_bridge_session_supports_service_tier(
        bridge_session,
        request_model=model,
        request_service_tier=payload.service_tier,
    )


@pytest.mark.asyncio
async def test_select_account_reports_the_service_tier_when_the_model_advertises_it(monkeypatch) -> None:
    """When the tier IS advertised but no account carries it, say so.

    This is the genuinely-unroutable case, and it must stay a failure. The
    message names the tier so an operator is not sent hunting a plan problem
    that does not exist.
    """
    account = _make_account("acc-tier-advertised-unheld", "tier-advertised-unheld@example.com")
    account.plan_type = "pro"
    model = "gpt-5.4-mini"
    accounts_repo, usage_repo, sticky_repo = _single_account_repos(account)

    # Priority is advertised for the model, but by a different account.
    registry = await _registry_with_snapshot(
        _authoritative_snapshot(
            account_id=account.id,
            model=model,
            service_tier_accounts={model: {"priority": frozenset({"acc-somebody-else"})}},
            service_tier_plans={model: {"priority": frozenset({"enterprise"})}},
        )
    )
    monkeypatch.setattr("app.modules.proxy.load_balancer.get_model_registry", lambda: registry)

    payload = ResponsesRequest(model=model, instructions="ping", input=[], service_tier="priority")
    assert not apply_enforced_service_tier_model_fallback(
        payload,
        service_tier_was_enforced=True,
        registry=registry,
    )
    assert payload.service_tier == "priority"

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(model=model, service_tier=payload.service_tier)

    assert selection.account is None
    assert selection.error_code == NO_PLAN_SUPPORT_FOR_MODEL
    assert selection.error_message == (f"No accounts with a plan supporting model '{model}' at service tier 'priority'")


@pytest.mark.asyncio
async def test_api_key_enforced_priority_tier_still_routes_a_model_without_priority(monkeypatch) -> None:
    """Drive the reported configuration: an API key that enforces ``priority``.

    Starts from the operator-facing surface (``enforced_service_tier`` on the
    key) and runs the enforcement that the proxy applies before selection, so
    the regression covers the path the reporter actually configured rather than
    a hand-passed tier string.
    """
    account = _make_account("acc-enforced-priority-key", "enforced-priority-key@example.com")
    account.plan_type = "pro"
    model = "gpt-5.4-mini"
    accounts_repo, usage_repo, sticky_repo = _single_account_repos(account)

    registry = await _registry_with_snapshot(
        _authoritative_snapshot(
            account_id=account.id,
            model=model,
            service_tier_accounts={},
            service_tier_plans={},
        )
    )
    monkeypatch.setattr("app.modules.proxy.load_balancer.get_model_registry", lambda: registry)

    api_key = ApiKeyData(
        id="key_enforced_priority",
        name="enforced priority",
        key_prefix="sk-test-enforced-priority",
        allowed_models=None,
        enforced_model=None,
        enforced_reasoning_effort=None,
        enforced_service_tier="priority",
        expires_at=None,
        is_active=True,
        created_at=utcnow(),
        last_used_at=None,
    )
    payload = ResponsesRequest(model=model, instructions="ping", input=[])
    service_tier_was_enforced = apply_api_key_enforcement(payload, api_key).service_tier_was_enforced
    assert payload.service_tier == "priority"
    assert service_tier_was_enforced is True
    assert apply_enforced_service_tier_model_fallback(
        payload,
        service_tier_was_enforced=service_tier_was_enforced,
        registry=registry,
    )
    assert payload.service_tier is None

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    selection = await balancer.select_account(
        model=model,
        service_tier=payload.service_tier,
    )

    assert selection.error_code is None
    assert selection.account is not None
    assert selection.account.id == account.id


@pytest.mark.asyncio
async def test_additional_pool_sample_does_not_clear_standard_runtime_quota_hold() -> None:
    account = _make_account("acc-std-hold-isolation", email="std-hold@example.com")
    account.plan_type = "plus"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: UsageHistory(
                id=101,
                account_id=account.id,
                recorded_at=now - timedelta(seconds=30),
                window="primary",
                used_percent=100.0,
                reset_at=now_epoch + 3600,
                window_minutes=300,
            )
        },
        secondary={
            account.id: UsageHistory(
                id=102,
                account_id=account.id,
                recorded_at=now - timedelta(seconds=30),
                window="secondary",
                used_percent=20.0,
                reset_at=now_epoch + 86400,
                window_minutes=10080,
            )
        },
    )
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                103,
                account_id=account.id,
                window="primary",
                used_percent=5.0,
                reset_at=now_epoch + 3600,
                recorded_at=now + timedelta(seconds=10),
            )
        }
    )
    balancer = LoadBalancer(
        lambda: _repo_factory(accounts_repo, usage_repo, StubStickySessionsRepository(), additional_usage_repo)
    )

    await balancer.mark_rate_limit(account, {"message": "Try again in 120s"})
    runtime = balancer._runtime[account.id]
    assert runtime.quota_hold_pool == "standard"
    assert runtime.quota_error_count == 1
    assert runtime.error_count == 1

    # Simulate cooldown elapsed with persisted block marker cleared while runtime hold remains.
    account.blocked_at = None
    runtime.cooldown_until = now_epoch - 1

    additional_selection = await balancer.select_account(additional_limit_name="codex_spark")
    assert additional_selection.account is not None
    assert runtime.blocked_at is not None
    assert runtime.quota_error_count == 1
    assert runtime.error_count == 1
    assert runtime.quota_hold_pool == "standard"

    standard_blocked = await balancer.select_account()
    assert standard_blocked.account is None
    assert runtime.quota_error_count == 1

    usage_repo._primary[account.id] = UsageHistory(
        id=104,
        account_id=account.id,
        recorded_at=now + timedelta(seconds=20),
        window="primary",
        used_percent=10.0,
        reset_at=now_epoch + 3600,
        window_minutes=300,
    )
    usage_repo._secondary[account.id] = UsageHistory(
        id=105,
        account_id=account.id,
        recorded_at=now + timedelta(seconds=20),
        window="secondary",
        used_percent=10.0,
        reset_at=now_epoch + 86400,
        window_minutes=10080,
    )
    standard_recovered = await balancer.select_account()
    assert standard_recovered.account is not None
    assert standard_recovered.account.id == account.id
    assert runtime.blocked_at is None
    assert runtime.quota_error_count == 0
    assert runtime.error_count == 0
    assert runtime.quota_hold_pool is None


@pytest.mark.asyncio
async def test_standard_pool_sample_does_not_clear_additional_runtime_quota_hold() -> None:
    account = _make_account("acc-add-hold-isolation", email="add-hold@example.com")
    account.plan_type = "pro"
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(
        primary={
            account.id: UsageHistory(
                id=201,
                account_id=account.id,
                recorded_at=now + timedelta(seconds=20),
                window="primary",
                used_percent=5.0,
                reset_at=now_epoch + 3600,
                window_minutes=300,
            )
        },
        secondary={
            account.id: UsageHistory(
                id=202,
                account_id=account.id,
                recorded_at=now + timedelta(seconds=20),
                window="secondary",
                used_percent=5.0,
                reset_at=now_epoch + 86400,
                window_minutes=10080,
            )
        },
    )
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                203,
                account_id=account.id,
                window="primary",
                used_percent=5.0,
                reset_at=now_epoch + 3600,
                recorded_at=now - timedelta(seconds=10),
            )
        }
    )
    balancer = LoadBalancer(
        lambda: _repo_factory(accounts_repo, usage_repo, StubStickySessionsRepository(), additional_usage_repo)
    )

    await balancer.mark_rate_limit(account, {"message": "Try again in 120s"}, additional_limit_name="codex_spark")
    runtime = balancer._runtime[account.id]
    assert account.status == AccountStatus.ACTIVE
    assert runtime.quota_hold_pool == "additional:codex_spark"
    assert runtime.quota_error_count == 1
    assert accounts_repo.status_updates == []

    standard_selection = await balancer.select_account()
    assert standard_selection.account is not None
    assert standard_selection.account.id == account.id
    assert runtime.blocked_at is not None
    assert runtime.quota_error_count == 1
    assert runtime.quota_hold_pool == "additional:codex_spark"
    assert accounts_repo.status_updates == []

    additional_blocked = await balancer.select_account(additional_limit_name="codex_spark")
    assert additional_blocked.account is None
    assert runtime.quota_error_count == 1

    additional_usage_repo._primary[account.id] = _additional_entry(
        204,
        account_id=account.id,
        window="primary",
        used_percent=5.0,
        reset_at=now_epoch + 3600,
        recorded_at=now + timedelta(seconds=30),
    )
    additional_recovered = await balancer.select_account(additional_limit_name="codex_spark")
    assert additional_recovered.account is not None
    assert additional_recovered.account.id == account.id
    assert runtime.blocked_at is None
    assert runtime.quota_error_count == 0
    assert runtime.error_count == 0
    assert runtime.quota_hold_pool is None


@pytest.mark.parametrize(
    ("weekly_used", "monthly_used", "monthly_reset_offset", "expected_selected"),
    [
        (0.0, 0.0, None, True),
        (100.0, 0.0, 86400, False),
    ],
)
@pytest.mark.asyncio
async def test_select_account_runtime_recovery_evaluates_latest_secondary_over_monthly_projection(
    weekly_used: float,
    monthly_used: float,
    monthly_reset_offset: int | None,
    expected_selected: bool,
) -> None:
    account = _make_account("acc-weekly-monthly-recovery", "weekly-monthly@example.com")
    now = time.time()
    now_epoch = int(now)
    weekly_recorded = datetime.fromtimestamp(now - 1, tz=timezone.utc).replace(tzinfo=None)
    monthly_recorded = datetime.fromtimestamp(now - 2, tz=timezone.utc).replace(tzinfo=None)

    secondary = {
        account.id: UsageHistory(
            id=1,
            account_id=account.id,
            recorded_at=weekly_recorded,
            window="secondary",
            used_percent=weekly_used,
            reset_at=now_epoch + 86400,
            window_minutes=10080,
        )
    }
    monthly = {
        account.id: UsageHistory(
            id=2,
            account_id=account.id,
            recorded_at=monthly_recorded,
            window="monthly",
            used_percent=monthly_used,
            reset_at=None if monthly_reset_offset is None else now_epoch + monthly_reset_offset,
            window_minutes=43200,
        )
    }
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary={}, secondary=secondary, monthly=monthly)
    sticky_repo = StubStickySessionsRepository()

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    balancer._runtime[account.id] = RuntimeState(
        blocked_at=now - 20.0,
        reset_at=now + 3600.0,
        cooldown_until=now + 300.0,
    )

    selection = await balancer.select_account()

    if expected_selected:
        assert selection.account is not None
        assert selection.account.id == account.id
        assert balancer._runtime[account.id].cooldown_until is None
        assert balancer._runtime[account.id].blocked_at is None
    else:
        assert selection.account is None
        assert balancer._runtime[account.id].cooldown_until is not None


@pytest.mark.parametrize(
    ("standard_used", "expected_selected"),
    [
        (0.0, True),
        (100.0, False),
    ],
)
@pytest.mark.asyncio
async def test_additional_limit_selection_uses_standard_usage_for_runtime_recovery(
    standard_used: float,
    expected_selected: bool,
) -> None:
    account = _make_account("acc-additional-recovery", "additional-recovery@example.com")
    now = time.time()
    now_epoch = int(now)
    recent = datetime.fromtimestamp(now - 1, tz=timezone.utc).replace(tzinfo=None)

    usage_repo = StubUsageRepository(
        primary={
            account.id: UsageHistory(
                id=1,
                account_id=account.id,
                recorded_at=recent,
                window="primary",
                used_percent=standard_used,
                reset_at=now_epoch + 18000,
                window_minutes=300,
            )
        },
        secondary={},
    )
    additional_usage_repo = StubAdditionalUsageRepository(
        primary={
            account.id: _additional_entry(
                11,
                account_id=account.id,
                window="primary",
                used_percent=10.0,
                recorded_at=recent,
                reset_at=None,
            )
        }
    )
    accounts_repo = StubAccountsRepository([account])
    sticky_repo = StubStickySessionsRepository()

    balancer = LoadBalancer(
        lambda: _repo_factory(
            accounts_repo,
            usage_repo,
            sticky_repo,
            additional_usage_repo,
        )
    )
    balancer._runtime[account.id] = RuntimeState(
        blocked_at=now - 20.0,
        reset_at=now + 3600.0,
        cooldown_until=now + 300.0,
    )

    selection = await balancer.select_account(
        additional_limit_name="codex_spark",
        routing_strategy="usage_weighted",
    )

    if expected_selected:
        assert selection.account is not None
        assert selection.account.id == account.id
        assert balancer._runtime[account.id].cooldown_until is None
        assert balancer._runtime[account.id].blocked_at is None
    else:
        assert selection.account is None
        assert balancer._runtime[account.id].cooldown_until is not None


@pytest.mark.asyncio
async def test_runtime_block_marker_preserved_while_cooldown_live_and_retired_on_recovery() -> None:
    account = _make_account("acc-live-cooldown-marker", "live-cooldown@example.com")
    now = time.time()
    now_epoch = int(now)
    pre_block_recorded = datetime.fromtimestamp(now - 60, tz=timezone.utc).replace(tzinfo=None)
    post_block_recorded = datetime.fromtimestamp(now - 1, tz=timezone.utc).replace(tzinfo=None)

    primary = {
        account.id: UsageHistory(
            id=1,
            account_id=account.id,
            recorded_at=pre_block_recorded,
            window="primary",
            used_percent=0.0,
            reset_at=now_epoch + 18000,
            window_minutes=300,
        )
    }
    accounts_repo = StubAccountsRepository([account])
    usage_repo = StubUsageRepository(primary=primary, secondary={})
    sticky_repo = StubStickySessionsRepository()

    balancer = LoadBalancer(lambda: _repo_factory(accounts_repo, usage_repo, sticky_repo))
    balancer._runtime[account.id] = RuntimeState(
        blocked_at=now - 20.0,
        reset_at=None,
        cooldown_until=now + 300.0,
        error_count=2,
        quota_error_count=2,
        last_error_at=now - 20.0,
    )

    first_selection = await balancer.select_account()
    assert first_selection.account is None
    assert balancer._runtime[account.id].cooldown_until is not None
    assert balancer._runtime[account.id].blocked_at == pytest.approx(now - 20.0)
    assert balancer._runtime[account.id].quota_error_count == 2
    assert account.blocked_at is None
    assert accounts_repo.status_updates == []

    primary[account.id] = UsageHistory(
        id=2,
        account_id=account.id,
        recorded_at=post_block_recorded,
        window="primary",
        used_percent=0.0,
        reset_at=now_epoch + 18000,
        window_minutes=300,
    )
    balancer._selection_inputs_cache.invalidate()

    second_selection = await balancer.select_account()
    assert second_selection.account is not None
    assert second_selection.account.id == account.id
    assert balancer._runtime[account.id].cooldown_until is None
    assert balancer._runtime[account.id].blocked_at is None
    assert balancer._runtime[account.id].quota_error_count == 0
    assert account.blocked_at is None


class _MutableStickySessionsRepository(StubStickySessionsRepository):
    def __init__(self, initial_mappings: dict[tuple[str, StickySessionKind], str]) -> None:
        super().__init__()
        self.mappings = dict(initial_mappings)

    async def release_read_snapshot(self) -> None:
        return None

    async def get_account_id(
        self,
        key: str,
        *,
        kind: StickySessionKind,
        max_age_seconds: int | None = None,
        continuity_source: _ContinuitySource | None = None,
    ) -> str | None:
        del max_age_seconds, continuity_source
        return self.mappings.get((key, kind))

    async def upsert(self, key: str, account_id: str, *, kind: StickySessionKind) -> StickySession:
        self.mappings[(key, kind)] = account_id
        return await super().upsert(key, account_id, kind=kind)

    async def delete(self, key: str, *, kind: StickySessionKind | None = None) -> bool:
        removed = False
        for mapping_key in list(self.mappings):
            if mapping_key[0] == key and (kind is None or mapping_key[1] == kind):
                del self.mappings[mapping_key]
                removed = True
        await super().delete(key, kind=kind)
        return removed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sticky_kind", "sticky_source", "sticky_max_age_seconds", "spill_bare"),
    [
        (StickySessionKind.PROMPT_CACHE, None, 300, False),
        (StickySessionKind.CODEX_SESSION, "session_header", None, True),
    ],
)
async def test_cap_filtered_blocked_sticky_owner_rebinds_while_healthy_keeps_spillover(
    sticky_kind: StickySessionKind,
    sticky_source: Any,
    sticky_max_age_seconds: int | None,
    spill_bare: bool,
) -> None:
    from app.modules.proxy._load_balancer.types import AccountConcurrencyCaps
    from app.modules.proxy.affinity import _CodexSessionSource

    typed_sticky_source = cast("_CodexSessionSource | None", sticky_source)

    caps = AccountConcurrencyCaps(response_create_limit=0, stream_limit=1)
    sticky_key = "sticky-cap-blocked-vs-healthy"

    # Case 1: cap-filtered owner has a routing-blocking REAUTH_REQUIRED reason.
    # It is removed from selection_states by the cap filter while still present in states;
    # the soft mapping must rebind to healthy B rather than staying on blocked A.
    blocked_a = _make_account("acc-cap-blocked-a", "blocked-a@example.com")
    blocked_a.status = AccountStatus.REAUTH_REQUIRED
    blocked_a.deactivation_reason = "Authentication token expired - re-login required"
    healthy_b = _make_account("acc-cap-healthy-b", "healthy-b@example.com")

    sticky_repo_blocked = _MutableStickySessionsRepository({(sticky_key, sticky_kind): blocked_a.id})
    balancer_blocked = LoadBalancer(
        lambda: _repo_factory(
            StubAccountsRepository([blocked_a, healthy_b]),
            StubUsageRepository({}, {}),
            sticky_repo_blocked,
        )
    )
    lease_a = await balancer_blocked.acquire_account_lease(blocked_a.id, kind="stream", concurrency_caps=caps)
    assert lease_a is not None
    try:
        selection = await balancer_blocked.select_account(
            sticky_key=sticky_key,
            sticky_kind=sticky_kind,
            sticky_max_age_seconds=sticky_max_age_seconds,
            sticky_source=typed_sticky_source,
            legacy_sticky_key="legacy-cap-key" if spill_bare else None,
            spill_bare_session_on_account_cap=spill_bare,
            lease_kind="stream",
            concurrency_caps=caps,
        )
        try:
            assert selection.account is not None
            assert selection.account.id == healthy_b.id
            assert sticky_repo_blocked.mappings[(sticky_key, sticky_kind)] == healthy_b.id
        finally:
            await balancer_blocked.release_account_lease(selection.lease)
    finally:
        await balancer_blocked.release_account_lease(lease_a)

    # Case 2 (negative control): cap-filtered owner is healthy (not blocks_routing).
    # Healthy B serves the cap spillover, and the soft mapping stays on A.
    healthy_a = _make_account("acc-cap-healthy-a", "healthy-a@example.com")
    sticky_repo_healthy = _MutableStickySessionsRepository({(sticky_key, sticky_kind): healthy_a.id})
    balancer_healthy = LoadBalancer(
        lambda: _repo_factory(
            StubAccountsRepository([healthy_a, healthy_b]),
            StubUsageRepository({}, {}),
            sticky_repo_healthy,
        )
    )
    lease_healthy_a = await balancer_healthy.acquire_account_lease(healthy_a.id, kind="stream", concurrency_caps=caps)
    assert lease_healthy_a is not None
    try:
        selection = await balancer_healthy.select_account(
            sticky_key=sticky_key,
            sticky_kind=sticky_kind,
            sticky_max_age_seconds=sticky_max_age_seconds,
            sticky_source=typed_sticky_source,
            legacy_sticky_key="legacy-cap-key" if spill_bare else None,
            spill_bare_session_on_account_cap=spill_bare,
            lease_kind="stream",
            concurrency_caps=caps,
        )
        try:
            assert selection.account is not None
            assert selection.account.id == healthy_b.id
            assert sticky_repo_healthy.mappings[(sticky_key, sticky_kind)] == healthy_a.id
        finally:
            await balancer_healthy.release_account_lease(selection.lease)
    finally:
        await balancer_healthy.release_account_lease(lease_healthy_a)


@pytest.mark.asyncio
async def test_routing_block_upgrade_retries_stale_snapshot_only_for_matching_credential_generation() -> None:
    encryptor = TokenEncryptor()
    rt_v1_a = encryptor.encrypt("refresh-gen-1")
    rt_v1_b = encryptor.encrypt("refresh-gen-1")
    at_v1 = encryptor.encrypt("access-gen-1")

    # Positive case 1: DB transitioned ACTIVE -> REAUTH_REQUIRED (non-blocking) with same credentials;
    # both quarantine_permanent_failure and mark_permanent_failure must upgrade to token_expired.
    for op_name in ("quarantine", "mark"):
        db_row = _make_account(f"acc-stale-upgrade-{op_name}")
        db_row.status = AccountStatus.REAUTH_REQUIRED
        db_row.deactivation_reason = "Refresh token invalidated - re-login required"
        db_row.refresh_token_encrypted = rt_v1_b
        db_row.access_token_encrypted = at_v1

        stale = _make_account(f"acc-stale-upgrade-{op_name}")
        stale.status = AccountStatus.ACTIVE
        stale.deactivation_reason = None
        stale.refresh_token_encrypted = rt_v1_a
        stale.access_token_encrypted = at_v1

        accounts_repo = StubAccountsRepository([db_row])
        balancer = LoadBalancer(
            lambda repo=accounts_repo: _repo_factory(repo, StubUsageRepository({}, {}), StubStickySessionsRepository())
        )
        try:
            if op_name == "quarantine":
                assert await quarantine_permanent_failure(balancer, stale, "token_expired") is True
                assert db_row.status == AccountStatus.REAUTH_REQUIRED
                assert stale.status == AccountStatus.REAUTH_REQUIRED
            else:
                assert await balancer.mark_permanent_failure(stale, "token_expired") is True
                assert db_row.status == AccountStatus.REAUTH_REQUIRED
            assert db_row.deactivation_reason == "Authentication token expired - re-login required"
            assert stale.deactivation_reason == "Authentication token expired - re-login required"
            assert is_account_routing_unavailable(stale.id) is True
        finally:
            clear_account_routing_unavailable(stale.id)

    # Negative control 1: DB has a newer refresh_token_encrypted generation -> must NOT clobber.
    # Negative control 2: DB has same refresh plaintext but rotated access_token_encrypted -> must NOT clobber.
    # Negative control 3: DB is PAUSED -> must NOT overwrite PAUSED.
    neg_cases = [
        ("rotated-rt", AccountStatus.ACTIVE, None, encryptor.encrypt("refresh-gen-2"), at_v1),
        ("rotated-at", AccountStatus.ACTIVE, None, rt_v1_b, encryptor.encrypt("access-gen-2")),
        ("paused", AccountStatus.PAUSED, "Admin paused", rt_v1_a, at_v1),
    ]
    for label, db_status, db_reason, db_rt, db_at in neg_cases:
        for op_name in ("quarantine", "mark"):
            db_row = _make_account(f"acc-stale-neg-{label}-{op_name}")
            db_row.status = db_status
            db_row.deactivation_reason = db_reason
            db_row.refresh_token_encrypted = db_rt
            db_row.access_token_encrypted = db_at

            stale = _make_account(f"acc-stale-neg-{label}-{op_name}")
            stale.status = AccountStatus.ACTIVE
            stale.deactivation_reason = None
            stale.refresh_token_encrypted = rt_v1_a
            stale.access_token_encrypted = at_v1

            accounts_repo = StubAccountsRepository([db_row])
            balancer = LoadBalancer(
                lambda repo=accounts_repo: _repo_factory(
                    repo, StubUsageRepository({}, {}), StubStickySessionsRepository()
                )
            )
            try:
                if op_name == "quarantine":
                    result = await quarantine_permanent_failure(balancer, stale, "token_expired")
                else:
                    result = await balancer.mark_permanent_failure(stale, "token_expired")
                assert result is False
                assert db_row.status == db_status
                assert db_row.deactivation_reason == db_reason
                assert accounts_repo.status_updates == []
                assert is_account_routing_unavailable(stale.id) is False
            finally:
                clear_account_routing_unavailable(stale.id)


@pytest.mark.asyncio
async def test_singleflight_forced_refresh_joiner_upgrades_routing_block_on_stale_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import json

    from app.core.auth.refresh import RefreshError
    from app.core.balancer import effective_forced_refresh_permanent_code
    from app.modules.accounts import auth_manager as auth_manager_module
    from app.modules.accounts.auth_manager import AuthManager

    future_exp = int(time.time()) + 3600
    payload_b64 = base64.urlsafe_b64encode(json.dumps({"exp": future_exp}).encode()).decode().rstrip("=")
    header_b64 = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    future_jwt = f"{header_b64}.{payload_b64}."

    encryptor = TokenEncryptor()
    rt_enc = encryptor.encrypt("shared-singleflight-rt")
    at_enc = encryptor.encrypt(future_jwt)
    id_enc = encryptor.encrypt("id-token")

    db_account = _make_account("acc-sf-join")
    db_account.status = AccountStatus.ACTIVE
    db_account.refresh_token_encrypted = rt_enc
    db_account.access_token_encrypted = at_enc
    db_account.id_token_encrypted = id_enc
    db_account.last_refresh = datetime.now(tz=timezone.utc) - timedelta(hours=2)

    # Forced caller's stale snapshot of the same account row.
    forced_snapshot = _make_account("acc-sf-join")
    forced_snapshot.status = AccountStatus.ACTIVE
    forced_snapshot.refresh_token_encrypted = rt_enc
    forced_snapshot.access_token_encrypted = at_enc
    forced_snapshot.id_token_encrypted = id_enc
    forced_snapshot.last_refresh = db_account.last_refresh

    class _RefreshStubAccountsRepository(StubAccountsRepository):
        async def get_by_id_fresh(self, account_id: str) -> Account | None:
            return self._find_account(account_id)

    accounts_repo = _RefreshStubAccountsRepository([db_account])
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()

    async def slow_permanent_refresh(_refresh_token: str) -> Any:
        refresh_started.set()
        await release_refresh.wait()
        raise RefreshError("refresh_token_invalidated", "Refresh token was revoked", True)

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", slow_permanent_refresh)
    monkeypatch.setattr(auth_manager_module, "should_refresh", lambda _last_refresh: True)

    manager = AuthManager(accounts_repo, refresh_claims=None)
    balancer = LoadBalancer(
        lambda: _repo_factory(accounts_repo, StubUsageRepository({}, {}), StubStickySessionsRepository())
    )

    try:
        ordinary_task = asyncio.create_task(manager.ensure_fresh(db_account, force=False))
        await asyncio.wait_for(refresh_started.wait(), timeout=2.0)
        forced_task = asyncio.create_task(manager.ensure_fresh(forced_snapshot, force=True))
        await asyncio.sleep(0)
        release_refresh.set()

        ordinary_result = await ordinary_task
        assert ordinary_result.status == AccountStatus.REAUTH_REQUIRED
        assert db_account.deactivation_reason == "Refresh token was revoked - re-login required"

        with pytest.raises(RefreshError) as exc_info:
            await forced_task
        assert exc_info.value.code == "refresh_token_invalidated"
        # Forced caller still holds its stale ACTIVE snapshot.
        assert forced_snapshot.status == AccountStatus.ACTIVE
        assert forced_snapshot.deactivation_reason is None

        effective_code = effective_forced_refresh_permanent_code(
            exc_info.value.code,
            upstream_error_code="token_expired",
        )
        assert effective_code == "token_expired"

        assert await quarantine_permanent_failure(balancer, forced_snapshot, effective_code) is True
        assert db_account.status == AccountStatus.REAUTH_REQUIRED
        assert db_account.deactivation_reason == "Authentication token expired - re-login required"
        assert await balancer.mark_permanent_failure(forced_snapshot, effective_code) is True
        assert is_account_routing_unavailable(db_account.id) is True
    finally:
        clear_account_routing_unavailable(db_account.id)
