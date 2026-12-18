from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest

from app.core.balancer import HEALTH_TIER_DRAINING
from app.core.clients.usage import UsageFetchError
from app.core.crypto import TokenEncryptor
from app.core.usage.models import UsagePayload
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, StickySessionKind
from app.db.session import SessionLocal
from app.modules.accounts.repository import AccountsRepository
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.proxy import load_balancer as load_balancer_module
from app.modules.proxy._load_balancer import quota_selection
from app.modules.proxy._load_balancer.opportunistic_admission import OPPORTUNISTIC_BURN_WINDOW_CLOSED
from app.modules.proxy._load_balancer.types import RuntimeState
from app.modules.proxy.account_cache import AccountSelectionCache, get_account_selection_cache
from app.modules.proxy.load_balancer import AccountConcurrencyCaps, LoadBalancer
from app.modules.proxy.repo_bundle import ProxyRepositories
from app.modules.proxy.sticky_repository import StickySessionsRepository
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.usage import updater as usage_updater_module
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository
from app.modules.usage.updater import UsageUpdater

pytestmark = pytest.mark.integration


@asynccontextmanager
async def _repo_factory() -> AsyncGenerator[ProxyRepositories]:
    async with SessionLocal() as session:
        yield ProxyRepositories(
            accounts=AccountsRepository(session),
            usage=UsageRepository(session),
            request_logs=RequestLogsRepository(session),
            sticky_sessions=StickySessionsRepository(session),
            api_keys=ApiKeysRepository(session),
            additional_usage=AdditionalUsageRepository(session),
        )


@pytest.mark.asyncio
async def test_load_balancer_deprioritizes_secondary_usage_without_persisting_quota_exceeded(db_setup):
    encryptor = TokenEncryptor()
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_reset = now_epoch + 3600
    secondary_reset = now_epoch + 7200

    account_a = Account(
        id="acc_secondary_full",
        email="secondary_full@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access-a"),
        refresh_token_encrypted=encryptor.encrypt("refresh-a"),
        id_token_encrypted=encryptor.encrypt("id-a"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )
    account_b = Account(
        id="acc_secondary_ok",
        email="secondary_ok@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access-b"),
        refresh_token_encrypted=encryptor.encrypt("refresh-b"),
        id_token_encrypted=encryptor.encrypt("id-b"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        await accounts_repo.upsert(account_a)
        await accounts_repo.upsert(account_b)

        await usage_repo.add_entry(
            account_id=account_a.id,
            used_percent=10.0,
            window="primary",
            reset_at=primary_reset,
            window_minutes=300,
        )
        await usage_repo.add_entry(
            account_id=account_a.id,
            used_percent=100.0,
            window="secondary",
            reset_at=secondary_reset,
            window_minutes=10080,
        )
        await usage_repo.add_entry(
            account_id=account_b.id,
            used_percent=20.0,
            window="primary",
            reset_at=primary_reset,
            window_minutes=300,
        )
        await usage_repo.add_entry(
            account_id=account_b.id,
            used_percent=50.0,
            window="secondary",
            reset_at=secondary_reset,
            window_minutes=10080,
        )

        balancer = LoadBalancer(_repo_factory)
        selection = await balancer.select_account()

        assert selection.account is not None
        assert selection.account.id == account_b.id

        refreshed = await session.get(Account, account_a.id)
        assert refreshed is not None
        await session.refresh(refreshed)
        assert refreshed.status == AccountStatus.ACTIVE


@pytest.mark.asyncio
async def test_load_balancer_reactivates_after_secondary_reset(db_setup):
    encryptor = TokenEncryptor()
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_reset = now_epoch + 3600
    secondary_reset = now_epoch + 7200

    account = Account(
        id="acc_secondary_reset",
        email="secondary_reset@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access-reset"),
        refresh_token_encrypted=encryptor.encrypt("refresh-reset"),
        id_token_encrypted=encryptor.encrypt("id-reset"),
        last_refresh=now,
        status=AccountStatus.QUOTA_EXCEEDED,
        deactivation_reason=None,
    )

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        await accounts_repo.upsert(account)

        await usage_repo.add_entry(
            account_id=account.id,
            used_percent=5.0,
            window="primary",
            reset_at=primary_reset,
            window_minutes=300,
        )
        await usage_repo.add_entry(
            account_id=account.id,
            used_percent=0.0,
            window="secondary",
            reset_at=secondary_reset,
            window_minutes=10080,
        )

        balancer = LoadBalancer(_repo_factory)
        selection = await balancer.select_account()

        assert selection.account is not None
        assert selection.account.id == account.id

        refreshed = await session.get(Account, account.id)
        assert refreshed is not None
        await session.refresh(refreshed)
        assert refreshed.status == AccountStatus.ACTIVE


@pytest.mark.asyncio
@pytest.mark.parametrize("has_reset_metadata", [True, False])
@pytest.mark.parametrize("has_block_marker", [True, False])
async def test_load_balancer_does_not_reactivate_explicit_quota_from_fresh_exhausted_secondary_usage(
    db_setup, has_reset_metadata, has_block_marker
):
    encryptor = TokenEncryptor()
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    fallback_reset = now_epoch - 1
    secondary_reset = now_epoch + 5 * 24 * 3600 if has_reset_metadata else None

    exhausted = Account(
        id="acc_explicit_quota_still_full",
        email="explicit_quota_still_full@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access-full"),
        refresh_token_encrypted=encryptor.encrypt("refresh-full"),
        id_token_encrypted=encryptor.encrypt("id-full"),
        last_refresh=now,
        status=AccountStatus.QUOTA_EXCEEDED,
        deactivation_reason=None,
        reset_at=fallback_reset,
        blocked_at=now_epoch - 3601 if has_block_marker else None,
    )
    available = Account(
        id="acc_explicit_quota_replacement",
        email="explicit_quota_replacement@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access-ok"),
        refresh_token_encrypted=encryptor.encrypt("refresh-ok"),
        id_token_encrypted=encryptor.encrypt("id-ok"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        await accounts_repo.upsert(exhausted)
        await accounts_repo.upsert(available)

        for account, primary_used, secondary_used in (
            (exhausted, 15.0, 100.0),
            (available, 20.0, 50.0),
        ):
            await usage_repo.add_entry(
                account_id=account.id,
                used_percent=primary_used,
                window="primary",
                reset_at=now_epoch + 300,
                window_minutes=300,
                recorded_at=now,
                credits_has=False,
                credits_unlimited=False,
                credits_balance=0.0,
            )
            await usage_repo.add_entry(
                account_id=account.id,
                used_percent=secondary_used,
                window="secondary",
                reset_at=secondary_reset,
                window_minutes=10080,
                recorded_at=now,
            )

        for _ in range(2):
            selection = await LoadBalancer(_repo_factory).select_account()
            assert selection.account is not None
            assert selection.account.id == available.id

        refreshed = await session.get(Account, exhausted.id)
        assert refreshed is not None
        await session.refresh(refreshed)
        assert refreshed.status == AccountStatus.QUOTA_EXCEEDED
        assert refreshed.reset_at == secondary_reset

        await usage_repo.add_entry(
            account_id=exhausted.id,
            used_percent=25.0,
            window="secondary",
            reset_at=secondary_reset + 1 if secondary_reset is not None else None,
            window_minutes=10080,
            recorded_at=utcnow(),
        )
        recovered = await LoadBalancer(_repo_factory).select_account(account_ids={exhausted.id})
        assert recovered.account is not None
        assert recovered.account.id == exhausted.id
        await session.refresh(refreshed)
        assert refreshed.status == AccountStatus.ACTIVE
        assert refreshed.blocked_at is None


@pytest.mark.asyncio
async def test_load_balancer_treats_weekly_only_primary_as_advisory_quota_window(db_setup):
    encryptor = TokenEncryptor()
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    weekly_reset = now_epoch + 7200
    plus_primary_reset = now_epoch + 3600
    plus_secondary_reset = now_epoch + 7200

    free_account = Account(
        id="acc_free_weekly_full",
        email="free_weekly_full@example.com",
        plan_type="free",
        access_token_encrypted=encryptor.encrypt("free-access"),
        refresh_token_encrypted=encryptor.encrypt("free-refresh"),
        id_token_encrypted=encryptor.encrypt("free-id"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )
    plus_account = Account(
        id="acc_plus_available",
        email="plus_available@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("plus-access"),
        refresh_token_encrypted=encryptor.encrypt("plus-refresh"),
        id_token_encrypted=encryptor.encrypt("plus-id"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        await accounts_repo.upsert(free_account)
        await accounts_repo.upsert(plus_account)

        await usage_repo.add_entry(
            account_id=free_account.id,
            used_percent=100.0,
            window="primary",
            reset_at=weekly_reset,
            window_minutes=10080,
        )
        await usage_repo.add_entry(
            account_id=plus_account.id,
            used_percent=20.0,
            window="primary",
            reset_at=plus_primary_reset,
            window_minutes=300,
        )
        await usage_repo.add_entry(
            account_id=plus_account.id,
            used_percent=20.0,
            window="secondary",
            reset_at=plus_secondary_reset,
            window_minutes=10080,
        )

        balancer = LoadBalancer(_repo_factory)
        selection = await balancer.select_account()

        assert selection.account is not None
        assert selection.account.id == plus_account.id

        refreshed_free = await session.get(Account, free_account.id)
        assert refreshed_free is not None
        await session.refresh(refreshed_free)
        assert refreshed_free.status == AccountStatus.ACTIVE


@pytest.mark.asyncio
async def test_load_balancer_select_account_uses_cached_rows_for_detached_accounts(db_setup):
    encryptor = TokenEncryptor()
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    account = Account(
        id="acc_detached_refresh",
        email="detached-refresh@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access-detached"),
        refresh_token_encrypted=encryptor.encrypt("refresh-detached"),
        id_token_encrypted=encryptor.encrypt("id-detached"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        await accounts_repo.upsert(account)
        await usage_repo.add_entry(
            account_id=account.id,
            used_percent=10.0,
            window="primary",
            reset_at=now_epoch + 300,
            window_minutes=5,
        )

    balancer = LoadBalancer(_repo_factory)
    selection = await balancer.select_account()

    assert selection.account is not None
    assert selection.account.id == account.id
    assert selection.account.plan_type == "plus"


@pytest.mark.asyncio
async def test_load_balancer_prefers_newer_weekly_primary_over_stale_secondary(db_setup):
    encryptor = TokenEncryptor()
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    stale_reset = now_epoch + 1800
    weekly_reset = now_epoch + 7200
    plus_primary_reset = now_epoch + 3600
    plus_secondary_reset = now_epoch + 7200

    free_account = Account(
        id="acc_free_weekly_stale_secondary",
        email="free_weekly_stale_secondary@example.com",
        plan_type="free",
        access_token_encrypted=encryptor.encrypt("free-stale-access"),
        refresh_token_encrypted=encryptor.encrypt("free-stale-refresh"),
        id_token_encrypted=encryptor.encrypt("free-stale-id"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )
    plus_account = Account(
        id="acc_plus_weekly_control",
        email="plus_weekly_control@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("plus-control-access"),
        refresh_token_encrypted=encryptor.encrypt("plus-control-refresh"),
        id_token_encrypted=encryptor.encrypt("plus-control-id"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        await accounts_repo.upsert(free_account)
        await accounts_repo.upsert(plus_account)

        await usage_repo.add_entry(
            account_id=free_account.id,
            used_percent=15.0,
            window="secondary",
            reset_at=stale_reset,
            window_minutes=10080,
            recorded_at=now - timedelta(days=2),
        )
        await usage_repo.add_entry(
            account_id=free_account.id,
            used_percent=100.0,
            window="primary",
            reset_at=weekly_reset,
            window_minutes=10080,
            recorded_at=now,
        )
        await usage_repo.add_entry(
            account_id=plus_account.id,
            used_percent=20.0,
            window="primary",
            reset_at=plus_primary_reset,
            window_minutes=300,
        )
        await usage_repo.add_entry(
            account_id=plus_account.id,
            used_percent=20.0,
            window="secondary",
            reset_at=plus_secondary_reset,
            window_minutes=10080,
        )

        balancer = LoadBalancer(_repo_factory)
        selection = await balancer.select_account()

        assert selection.account is not None
        assert selection.account.id == plus_account.id

        refreshed_free = await session.get(Account, free_account.id)
        assert refreshed_free is not None
        await session.refresh(refreshed_free)
        assert refreshed_free.status == AccountStatus.ACTIVE


@pytest.mark.asyncio
async def test_load_balancer_filters_accounts_by_persisted_additional_usage(db_setup):
    encryptor = TokenEncryptor()
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    exhausted_account = Account(
        id="acc_additional_full",
        email="additional_full@example.com",
        plan_type="pro",
        access_token_encrypted=encryptor.encrypt("access-full"),
        refresh_token_encrypted=encryptor.encrypt("refresh-full"),
        id_token_encrypted=encryptor.encrypt("id-full"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )
    eligible_account = Account(
        id="acc_additional_ok",
        email="additional_ok@example.com",
        plan_type="pro",
        access_token_encrypted=encryptor.encrypt("access-ok"),
        refresh_token_encrypted=encryptor.encrypt("refresh-ok"),
        id_token_encrypted=encryptor.encrypt("id-ok"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        additional_repo = AdditionalUsageRepository(session)
        await accounts_repo.upsert(exhausted_account)
        await accounts_repo.upsert(eligible_account)

        for account, used_percent in ((exhausted_account, 40.0), (eligible_account, 20.0)):
            await usage_repo.add_entry(
                account_id=account.id,
                used_percent=used_percent,
                window="primary",
                reset_at=now_epoch + 300,
                window_minutes=5,
                recorded_at=now,
            )

        await additional_repo.add_entry(
            account_id=exhausted_account.id,
            limit_name="codex_other",
            metered_feature="codex_bengalfox",
            window="primary",
            used_percent=100.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
            recorded_at=now,
        )
        await additional_repo.add_entry(
            account_id=eligible_account.id,
            limit_name="codex_other",
            metered_feature="codex_bengalfox",
            window="primary",
            used_percent=25.0,
            reset_at=now_epoch + 300,
            window_minutes=5,
            recorded_at=now,
        )

    balancer = LoadBalancer(_repo_factory)
    selection = await balancer.select_account(additional_limit_name="codex_spark")

    assert selection.account is not None
    assert selection.account.id == eligible_account.id


@pytest.mark.asyncio
async def test_load_balancer_burn_first_additional_quota_ignores_standard_quota_exhaustion(db_setup):
    get_account_selection_cache().invalidate()
    encryptor = TokenEncryptor()
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())

    spark_account = Account(
        id="acc_spark_standard_full",
        email="spark_standard_full@example.com",
        plan_type="pro",
        access_token_encrypted=encryptor.encrypt("access-spark"),
        refresh_token_encrypted=encryptor.encrypt("refresh-spark"),
        id_token_encrypted=encryptor.encrypt("id-spark"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        additional_repo = AdditionalUsageRepository(session)
        await accounts_repo.upsert(spark_account)

        for window, window_minutes in (("primary", 300), ("secondary", 10080)):
            await usage_repo.add_entry(
                account_id=spark_account.id,
                used_percent=100.0,
                window=window,
                reset_at=now_epoch + 3600,
                window_minutes=window_minutes,
                recorded_at=now,
            )
            await additional_repo.add_entry(
                account_id=spark_account.id,
                limit_name="codex_other",
                metered_feature="codex_bengalfox",
                window=window,
                used_percent=20.0,
                reset_at=now_epoch + 3600,
                window_minutes=window_minutes,
                recorded_at=now,
            )

    balancer = LoadBalancer(_repo_factory)
    selection = await balancer.select_account(additional_limit_name="codex_spark")

    assert selection.account is not None
    assert selection.account.id == spark_account.id


@pytest.mark.asyncio
async def test_load_balancer_selects_best_draining_account_when_all_are_draining(db_setup):
    encryptor = TokenEncryptor()
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_reset = now_epoch + 3600
    secondary_reset = now_epoch + 7200

    account_a = Account(
        id="acc_all_draining_a",
        email="all_draining_a@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access-drain-a"),
        refresh_token_encrypted=encryptor.encrypt("refresh-drain-a"),
        id_token_encrypted=encryptor.encrypt("id-drain-a"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )
    account_b = Account(
        id="acc_all_draining_b",
        email="all_draining_b@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access-drain-b"),
        refresh_token_encrypted=encryptor.encrypt("refresh-drain-b"),
        id_token_encrypted=encryptor.encrypt("id-drain-b"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        await accounts_repo.upsert(account_a)
        await accounts_repo.upsert(account_b)

        await usage_repo.add_entry(
            account_id=account_a.id,
            used_percent=94.0,
            window="primary",
            reset_at=primary_reset,
            window_minutes=300,
            recorded_at=now,
        )
        await usage_repo.add_entry(
            account_id=account_a.id,
            used_percent=96.0,
            window="secondary",
            reset_at=secondary_reset,
            window_minutes=10080,
            recorded_at=now,
        )
        await usage_repo.add_entry(
            account_id=account_b.id,
            used_percent=88.0,
            window="primary",
            reset_at=primary_reset,
            window_minutes=300,
            recorded_at=now,
        )
        await usage_repo.add_entry(
            account_id=account_b.id,
            used_percent=93.0,
            window="secondary",
            reset_at=secondary_reset,
            window_minutes=10080,
            recorded_at=now,
        )

    balancer = LoadBalancer(_repo_factory)
    selection = await balancer.select_account(routing_strategy="usage_weighted")

    assert selection.account is not None
    assert selection.account.id == account_b.id
    assert balancer._runtime[account_a.id].health_tier == HEALTH_TIER_DRAINING
    assert balancer._runtime[account_b.id].health_tier == HEALTH_TIER_DRAINING


@pytest.mark.asyncio
async def test_load_balancer_fill_first_cycles_through_accounts(db_setup):
    encryptor = TokenEncryptor()
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    primary_reset = now_epoch + 3600
    secondary_reset = now_epoch + 7 * 24 * 3600

    accounts: list[Account] = []
    for suffix in ("a", "b", "c"):
        accounts.append(
            Account(
                id=f"acc_fill_first_{suffix}",
                email=f"fill_first_{suffix}@example.com",
                plan_type="plus",
                access_token_encrypted=encryptor.encrypt(f"access-{suffix}"),
                refresh_token_encrypted=encryptor.encrypt(f"refresh-{suffix}"),
                id_token_encrypted=encryptor.encrypt(f"id-{suffix}"),
                last_refresh=now,
                status=AccountStatus.ACTIVE,
                deactivation_reason=None,
            )
        )

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        for account in accounts:
            await accounts_repo.upsert(account)
        for account, primary, secondary in (
            (accounts[0], 0.0, 0.0),
            (accounts[1], 0.0, 0.0),
            (accounts[2], 0.0, 0.0),
        ):
            await usage_repo.add_entry(
                account_id=account.id,
                used_percent=primary,
                window="primary",
                reset_at=primary_reset,
                window_minutes=300,
                recorded_at=now,
            )
            await usage_repo.add_entry(
                account_id=account.id,
                used_percent=secondary,
                window="secondary",
                reset_at=secondary_reset,
                window_minutes=10080,
                recorded_at=now,
            )

    balancer = LoadBalancer(_repo_factory)

    first = await balancer.select_account(routing_strategy="fill_first")
    assert first.account is not None
    assert first.account.id == accounts[0].id

    again = await balancer.select_account(routing_strategy="fill_first")
    assert again.account is not None
    assert again.account.id == accounts[0].id

    async with SessionLocal() as session:
        usage_repo = UsageRepository(session)
        await usage_repo.add_entry(
            account_id=accounts[0].id,
            used_percent=60.0,
            window="primary",
            reset_at=primary_reset,
            window_minutes=300,
            recorded_at=now,
        )

    second = await balancer.select_account(routing_strategy="fill_first")
    assert second.account is not None
    assert second.account.id == accounts[0].id

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        accounts[0].status = AccountStatus.RATE_LIMITED
        accounts[0].reset_at = primary_reset
        await accounts_repo.upsert(accounts[0])
        await usage_repo.add_entry(
            account_id=accounts[1].id,
            used_percent=70.0,
            window="primary",
            reset_at=primary_reset,
            window_minutes=300,
            recorded_at=now,
        )
    balancer._runtime.clear()

    third = await balancer.select_account(routing_strategy="fill_first")
    assert third.account is not None
    assert third.account.id == accounts[1].id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("used_a", "used_b", "balance_a", "balance_b", "expected"),
    [
        (15, 14, 500, 500, ["b", "b"]),
        (14, 14, 500, 500, ["a", "b"]),
        (100, 97, 500, 500, ["b", "b"]),
        (100, 100, 0, 500, ["b", "b"]),
        (100, 100, 0, 0, [None, None]),
        (100, None, 500, 0, [None, None]),
    ],
)
async def test_weekly_first_subscription_pool(db_setup, used_a, used_b, balance_a, balance_b, expected):
    now = utcnow()
    encryptor = TokenEncryptor()
    async with _repo_factory() as repos:
        for account_id, used, balance in [("a", used_a, balance_a), ("b", used_b, balance_b)]:
            token = encryptor.encrypt(account_id)
            await repos.accounts.upsert(
                Account(
                    id=account_id,
                    email=f"{account_id}@example.com",
                    plan_type="prolite",
                    access_token_encrypted=token,
                    refresh_token_encrypted=token,
                    id_token_encrypted=token,
                    last_refresh=now,
                    status=AccountStatus.ACTIVE,
                )
            )
            if used is not None:
                await repos.usage.add_entry(
                    account_id,
                    used,
                    window="primary",
                    window_minutes=10080,
                    credits_has=balance > 0,
                    credits_balance=balance,
                    recorded_at=now,
                )
                await repos.usage.add_entry(account_id, 0, window="secondary", window_minutes=0, recorded_at=now)
    balancer = LoadBalancer(_repo_factory)
    for target in expected:
        selected = await balancer.select_account(
            routing_strategy="weekly_first", sticky_key="movable-test", sticky_kind=StickySessionKind.PROMPT_CACHE
        )
        assert (selected.account.id if selected.account else None) == target
    if used_a == 100 and used_b == 97:
        excluded = await balancer.select_account(routing_strategy="weekly_first", exclude_account_ids={"b"})
        required = await balancer.select_account(routing_strategy="weekly_first", required_account_id="a")
        assert excluded.account is None
        assert required.account is None


@pytest.mark.asyncio
@pytest.mark.usage_refresh_request_path
@pytest.mark.parametrize(
    "outcome",
    [
        "available",
        "exhausted",
        "missing",
        "monthly_replaced_primary",
        "monthly_replaced_secondary",
        "unusable",
        "error",
        "timeout",
        "stale",
        "expired",
        "scoped",
        "bounded",
        "debounce",
        "after_debounce",
        "recovery_error",
        "stream_cap",
        "stream_cap_exhausted",
        "stream_cap_required",
        "stream_cap_sticky",
        "stream_cap_hard_affinity",
    ],
)
async def test_weekly_first_refreshes_missing_evidence_and_reselects(db_setup, monkeypatch, outcome):
    now = utcnow()
    expires = int(now.replace(tzinfo=timezone.utc).timestamp()) + 3600
    fetches: list[str] = []
    cap_outcome = outcome.startswith("stream_cap")
    multi_account_outcome = outcome in {"bounded", "debounce", "after_debounce"}
    sticky_kind = {
        "stream_cap_sticky": StickySessionKind.PROMPT_CACHE,
        "stream_cap_hard_affinity": StickySessionKind.CODEX_SESSION,
    }.get(outcome)
    started = asyncio.Event()
    release = asyncio.Event()
    joined = asyncio.Event()
    usage_updater_module._clear_usage_refresh_state()
    encryptor = TokenEncryptor()
    token = encryptor.encrypt("test-token")

    async with _repo_factory() as repos:
        account_ids = ["funded", "unknown"]
        if multi_account_outcome:
            account_ids.extend(["unknown-b", "unknown-c", "unknown-d"])
        for account_id in account_ids:
            await repos.accounts.upsert(
                Account(
                    id=account_id,
                    chatgpt_account_id=account_id,
                    email=f"{account_id}@example.com",
                    plan_type="prolite",
                    access_token_encrypted=token,
                    refresh_token_encrypted=token,
                    id_token_encrypted=token,
                    last_refresh=now,
                    status=AccountStatus.ACTIVE,
                )
            )
        await repos.usage.add_entry(
            "funded",
            35 if cap_outcome else 100,
            window="primary",
            window_minutes=10080,
            credits_has=True,
            credits_balance=500,
        )
        if sticky_kind is not None:
            await repos.sticky_sessions.upsert("cap-affinity", "funded", kind=sticky_kind)
        if outcome.startswith("monthly_replaced_"):
            await repos.usage.add_entry(
                "unknown",
                100,
                window=outcome.removeprefix("monthly_replaced_"),
                window_minutes=10080,
                recorded_at=now - timedelta(seconds=30),
                reset_at=expires,
            )
            await repos.usage.add_entry(
                "unknown",
                10,
                window="monthly",
                window_minutes=43200,
                recorded_at=now,
                reset_at=expires,
            )
        if outcome in {"stale", "expired"}:
            await repos.usage.add_entry(
                "unknown",
                25,
                window="primary",
                window_minutes=10080,
                recorded_at=now - timedelta(minutes=30) if outcome == "stale" else now,
                reset_at=expires if outcome == "stale" else expires - 3700,
            )

        if multi_account_outcome:
            for account_id, minutes_ago in [("unknown-b", 30), ("unknown-d", 90)]:
                await repos.usage.add_entry(
                    account_id,
                    100,
                    window="primary",
                    window_minutes=10080,
                    recorded_at=now - timedelta(minutes=minutes_ago),
                    reset_at=expires,
                )

    async def fetch_usage(*, account_id, **kwargs):
        fetches.append(account_id)
        started.set()
        if outcome in {"available", "timeout"}:
            await release.wait()
        if outcome == "error" or (outcome in {"debounce", "after_debounce"} and account_id != "unknown-b"):
            raise UsageFetchError(503, "usage unavailable")
        if outcome.startswith("monthly_replaced_"):
            return UsagePayload.model_validate(
                {
                    "rate_limit": {
                        "primary_window": {"used_percent": 10, "limit_window_seconds": 2592000, "reset_at": expires}
                    }
                }
            )
        if outcome == "missing":
            return UsagePayload.model_validate(
                {"rate_limit": {"primary_window": {"used_percent": 10, "limit_window_seconds": 18000}}}
            )
        # Seven days can be reported in the upstream primary slot for weekly-only plans.
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": {
                            "exhausted": 100,
                            "bounded": 100,
                            "debounce": 100,
                            "stream_cap_exhausted": 100,
                            "unusable": None,
                        }.get(outcome, 25),
                        "limit_window_seconds": 604800,
                        "reset_at": expires,
                    }
                },
                "credits": {
                    "has_credits": outcome == "stream_cap_exhausted",
                    "balance": "500" if outcome == "stream_cap_exhausted" else "0",
                },
            }
        )

    monkeypatch.setattr(usage_updater_module, "fetch_usage", fetch_usage)
    if outcome == "after_debounce":
        # The first three requests are immediately eligible again, modelling traffic spaced past the debounce.
        monkeypatch.setattr(usage_updater_module, "_REQUEST_REFRESH_DEBOUNCE_SECONDS", 0.0)
    if outcome == "recovery_error":
        cache = AccountSelectionCache(ttl_seconds=30)
        monkeypatch.setattr(load_balancer_module, "get_account_selection_cache", lambda: cache)
        monkeypatch.setattr(usage_updater_module, "get_account_selection_cache", lambda: cache)

        async def recover_quota_status(*args, **kwargs):
            raise RuntimeError("status recovery failed after committing usage")

        monkeypatch.setattr(usage_updater_module.UsageUpdater, "_recover_quota_status_from_usage", recover_quota_status)

    balancer = LoadBalancer(_repo_factory)
    if outcome == "available":
        original_request = usage_updater_module.UsageUpdater.request_refresh

        def request_refresh(account_id, *, join_inflight=False):
            request = original_request(account_id, join_inflight=join_inflight)
            if started.is_set() and join_inflight and request is not None:
                joined.set()
            return request

        monkeypatch.setattr(usage_updater_module.UsageUpdater, "request_refresh", staticmethod(request_refresh))
        tasks = [asyncio.create_task(balancer.select_account(routing_strategy="weekly_first"))]
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            tasks.append(
                asyncio.create_task(LoadBalancer(_repo_factory).select_account(routing_strategy="weekly_first"))
            )
            await asyncio.wait_for(joined.wait(), timeout=2)
            release.set()
            selections = await asyncio.gather(*tasks)
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            active = usage_updater_module._requested_refresh_inflight("unknown")
            if active is not None:
                await asyncio.gather(active, return_exceptions=True)
        assert [result.account.id if result.account else None for result in selections] == ["unknown", "unknown"]
    elif outcome == "timeout":
        monkeypatch.setattr(quota_selection, "_WEEKLY_REFRESH_WAIT_SECONDS", 0.05)
        try:
            result = await asyncio.wait_for(balancer.select_account(routing_strategy="weekly_first"), timeout=1)
            assert started.is_set()
            assert result.account is None
        finally:
            release.set()
            active = usage_updater_module._requested_refresh_inflight("unknown")
            if active is not None:
                await active
        result = await balancer.select_account(routing_strategy="weekly_first")
        assert result.account is not None and result.account.id == "unknown"
    elif cap_outcome:
        caps = AccountConcurrencyCaps(response_create_limit=0, stream_limit=1)
        lease = await balancer.acquire_account_lease("funded", kind="stream", concurrency_caps=caps)
        assert lease is not None
        try:
            result = await balancer.select_account(
                routing_strategy="weekly_first",
                sticky_key="cap-affinity" if sticky_kind is not None else None,
                sticky_kind=sticky_kind,
                lease_kind="stream",
                concurrency_caps=caps,
                required_account_id="funded" if outcome == "stream_cap_required" else None,
            )
            try:
                if outcome in {"stream_cap", "stream_cap_sticky"}:
                    assert result.account is not None and result.account.id == "unknown"
                else:
                    assert result.account is None and result.error_code == "account_stream_cap"
            finally:
                await balancer.release_account_lease(result.lease)
        finally:
            await balancer.release_account_lease(lease)
        if outcome == "stream_cap_hard_affinity":
            async with _repo_factory() as repos:
                assert (
                    await repos.sticky_sessions.get_account_id("cap-affinity", kind=StickySessionKind.CODEX_SESSION)
                    == "funded"
                )
    elif multi_account_outcome:
        result = await balancer.select_account(routing_strategy="weekly_first")
        assert result.account is None
        assert sorted(fetches) == ["unknown", "unknown-c", "unknown-d"]
        result = await balancer.select_account(routing_strategy="weekly_first")
        if outcome == "after_debounce":
            assert "unknown-b" in fetches[3:] and len(fetches[3:]) <= 3
            assert result.account is not None and result.account.id == "unknown-b"
        else:
            assert fetches[-1:] == ["unknown-b"] and len(fetches) == 4
            assert (result.account.id if result.account else None) == ("funded" if outcome == "bounded" else None)
    else:
        result = await balancer.select_account(
            routing_strategy="weekly_first", exclude_account_ids={"unknown"} if outcome == "scoped" else None
        )
        if outcome in {"stale", "expired", "recovery_error"}:
            assert result.account is not None and result.account.id == "unknown"
        elif outcome == "exhausted":
            assert result.account is not None and result.account.id == "funded"
        else:
            assert result.account is None

    if not multi_account_outcome:
        assert fetches == (
            [] if outcome in {"scoped", "stream_cap_required", "stream_cap_hard_affinity"} else ["unknown"]
        )


class _VirtualClock:
    def __init__(self, current: float) -> None:
        self._current = current

    def monotonic(self) -> float:
        return self._current

    def time(self) -> float:
        return self._current

    def now(self) -> datetime:
        return datetime.fromtimestamp(self._current, timezone.utc).replace(tzinfo=None)


@pytest.mark.asyncio
@pytest.mark.usage_refresh_request_path
@pytest.mark.parametrize("confirmed_state", ["cooldown", "backoff", "response_create_cap", "admissible"])
async def test_weekly_first_discovery_uses_post_admission_candidates(db_setup, monkeypatch, confirmed_state):
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    expires = now_epoch + 3600
    fetches: list[str] = []
    usage_updater_module._clear_usage_refresh_state()
    encryptor = TokenEncryptor()
    token = encryptor.encrypt("test-token")

    async with _repo_factory() as repos:
        for account_id in ("confirmed", "unknown"):
            await repos.accounts.upsert(
                Account(
                    id=account_id,
                    chatgpt_account_id=account_id,
                    email=f"{account_id}@example.com",
                    plan_type="prolite",
                    access_token_encrypted=token,
                    refresh_token_encrypted=token,
                    id_token_encrypted=token,
                    last_refresh=now,
                    status=AccountStatus.ACTIVE,
                )
            )
        await repos.usage.add_entry(
            "confirmed",
            20,
            window="primary",
            window_minutes=10080,
            recorded_at=now,
            reset_at=expires,
        )

    async def fetch_usage(*, account_id, **kwargs):
        fetches.append(account_id)
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 25,
                        "limit_window_seconds": 604800,
                        "reset_at": expires,
                    }
                }
            }
        )

    monkeypatch.setattr(usage_updater_module, "fetch_usage", fetch_usage)
    clock = _VirtualClock(float(now_epoch))
    balancer = LoadBalancer(_repo_factory, clock=clock)
    lease = None
    caps = None
    lease_kind = None
    if confirmed_state == "cooldown":
        balancer._runtime["confirmed"] = RuntimeState(cooldown_until=float(now_epoch + 60))
    elif confirmed_state == "backoff":
        balancer._runtime["confirmed"] = RuntimeState(error_count=3, last_error_at=float(now_epoch - 5))
    elif confirmed_state == "response_create_cap":
        caps = AccountConcurrencyCaps(response_create_limit=1, stream_limit=0)
        lease_kind = "response_create"
        lease = await balancer.acquire_account_lease("confirmed", kind="response_create", concurrency_caps=caps)
        assert lease is not None

    try:
        result = await balancer.select_account(
            routing_strategy="weekly_first",
            lease_kind=lease_kind,
            concurrency_caps=caps,
        )
        try:
            assert result.account is not None
            if confirmed_state == "admissible":
                assert fetches == []
                assert result.account.id == "confirmed"
            else:
                assert fetches == ["unknown"]
                assert result.account.id == "unknown"
        finally:
            await balancer.release_account_lease(result.lease)
    finally:
        await balancer.release_account_lease(lease)


@pytest.mark.asyncio
async def test_weekly_first_secondary_only_poll_negative_credits_overrides_older_primary_balance(db_setup, monkeypatch):
    now = utcnow()
    expires = int(now.replace(tzinfo=timezone.utc).timestamp()) + 3600
    encryptor = TokenEncryptor()
    token = encryptor.encrypt("test-token")
    account = Account(
        id="acc_neg_credits_override",
        chatgpt_account_id="acc_neg_credits_override",
        email="neg-credits@example.com",
        plan_type="prolite",
        access_token_encrypted=token,
        refresh_token_encrypted=token,
        id_token_encrypted=token,
        last_refresh=now,
        status=AccountStatus.ACTIVE,
    )
    async with _repo_factory() as repos:
        await repos.accounts.upsert(account)
        await repos.usage.add_entry(
            account.id,
            100.0,
            window="primary",
            window_minutes=300,
            credits_has=True,
            credits_unlimited=False,
            credits_balance=500.0,
            recorded_at=now - timedelta(seconds=60),
            reset_at=expires,
        )

    async def fetch_usage(**kwargs):
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": None,
                    "secondary_window": {
                        "used_percent": 100.0,
                        "limit_window_seconds": 604800,
                        "reset_at": expires,
                    },
                },
                "credits": {
                    "has_credits": False,
                    "unlimited": False,
                    "balance": "0",
                },
            }
        )

    monkeypatch.setattr(usage_updater_module, "fetch_usage", fetch_usage)
    async with _repo_factory() as repos:
        updater = UsageUpdater(repos.usage, repos.accounts)
        await updater.refresh_accounts([account], latest_usage={})

    balancer = LoadBalancer(_repo_factory)
    selected = await balancer.select_account(routing_strategy="weekly_first")
    assert selected.account is None


@pytest.mark.asyncio
@pytest.mark.usage_refresh_request_path
@pytest.mark.parametrize("outcome", ["available", "purchased_blocked", "purchased_when_pool_exhausted"])
async def test_weekly_first_hard_codex_session_owner_discovers_without_substituting(db_setup, monkeypatch, outcome):
    now = utcnow()
    expires = int(now.replace(tzinfo=timezone.utc).timestamp()) + 3600
    fetches: list[str] = []
    usage_updater_module._clear_usage_refresh_state()
    encryptor = TokenEncryptor()
    token = encryptor.encrypt("test-token")

    async with _repo_factory() as repos:
        for account_id in ("a", "b"):
            await repos.accounts.upsert(
                Account(
                    id=account_id,
                    chatgpt_account_id=account_id,
                    email=f"{account_id}@example.com",
                    plan_type="prolite",
                    access_token_encrypted=token,
                    refresh_token_encrypted=token,
                    id_token_encrypted=token,
                    last_refresh=now,
                    status=AccountStatus.ACTIVE,
                )
            )
        await repos.usage.add_entry(
            "a",
            100.0 if outcome == "purchased_when_pool_exhausted" else 20.0,
            window="primary",
            window_minutes=10080,
            credits_has=False,
            credits_balance=0.0,
            recorded_at=now,
            reset_at=expires,
        )
        await repos.sticky_sessions.upsert(
            "hard-codex-session",
            "b",
            kind=StickySessionKind.CODEX_SESSION,
        )

    async def fetch_usage(*, account_id, **kwargs):
        fetches.append(account_id)
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 30.0 if outcome == "available" else 100.0,
                        "limit_window_seconds": 604800,
                        "reset_at": expires,
                    }
                },
                "credits": {
                    "has_credits": outcome != "available",
                    "balance": "500" if outcome != "available" else "0",
                },
            }
        )

    monkeypatch.setattr(usage_updater_module, "fetch_usage", fetch_usage)
    balancer = LoadBalancer(_repo_factory)
    selected = await balancer.select_account(
        routing_strategy="weekly_first",
        sticky_key="hard-codex-session",
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_source="turn_state",
    )
    assert fetches == ["b"]
    if outcome == "purchased_blocked":
        assert selected.account is None
        assert selected.error_code == "hard_affinity_saturated"
    else:
        assert selected.account is not None and selected.account.id == "b"


@pytest.mark.asyncio
async def test_weekly_first_hard_codex_session_owner_admits_backed_off_owner_with_virtual_clock(db_setup):
    clock = _VirtualClock(1_700_000_000.0)
    now = clock.now()
    expires = int(clock.time()) + 3600
    encryptor = TokenEncryptor()
    token = encryptor.encrypt("test-token")

    async with _repo_factory() as repos:
        await repos.accounts.upsert(
            Account(
                id="hard-owner",
                chatgpt_account_id="hard-owner",
                email="hard-owner@example.com",
                plan_type="prolite",
                access_token_encrypted=token,
                refresh_token_encrypted=token,
                id_token_encrypted=token,
                last_refresh=now,
                status=AccountStatus.ACTIVE,
            )
        )
        await repos.usage.add_entry(
            "hard-owner",
            20.0,
            window="primary",
            window_minutes=10080,
            recorded_at=now,
            reset_at=expires,
        )
        await repos.sticky_sessions.upsert(
            "hard-backoff-session",
            "hard-owner",
            kind=StickySessionKind.CODEX_SESSION,
        )

    balancer = LoadBalancer(_repo_factory, clock=clock)
    balancer._runtime["hard-owner"] = RuntimeState(error_count=3, last_error_at=clock.time() - 5.0)
    selected = await balancer.select_account(
        routing_strategy="weekly_first",
        sticky_key="hard-backoff-session",
        sticky_kind=StickySessionKind.CODEX_SESSION,
        sticky_source="turn_state",
    )
    assert selected.account is not None
    assert selected.account.id == "hard-owner"


@pytest.mark.asyncio
@pytest.mark.usage_refresh_request_path
@pytest.mark.parametrize(
    ("scenario", "observe_only", "expected_account", "expected_fetches"),
    [
        ("confirmed", False, "sub", []),
        ("confirmed", True, "sub", []),
        ("unknown", True, None, []),
        ("unknown", False, "unknown", ["unknown"]),
        ("reserve_closed", False, None, []),
        ("purchased_blocked_by_sub", False, None, []),
    ],
)
async def test_opportunistic_admission_weekly_first_rules(
    db_setup,
    monkeypatch,
    scenario,
    observe_only,
    expected_account,
    expected_fetches,
):
    now = utcnow()
    now_epoch = int(now.replace(tzinfo=timezone.utc).timestamp())
    expires = now_epoch + 3600
    fetches: list[str] = []
    usage_updater_module._clear_usage_refresh_state()
    encryptor = TokenEncryptor()
    token = encryptor.encrypt("test-token")

    async with _repo_factory() as repos:
        if scenario == "unknown":
            await repos.accounts.upsert(
                Account(
                    id="unknown",
                    chatgpt_account_id="unknown",
                    email="unknown@example.com",
                    plan_type="plus",
                    access_token_encrypted=token,
                    refresh_token_encrypted=token,
                    id_token_encrypted=token,
                    last_refresh=now,
                    status=AccountStatus.ACTIVE,
                )
            )
        else:
            await repos.accounts.upsert(
                Account(
                    id="sub",
                    chatgpt_account_id="sub",
                    email="sub@example.com",
                    plan_type="plus",
                    routing_policy="preserve" if scenario == "purchased_blocked_by_sub" else "normal",
                    access_token_encrypted=token,
                    refresh_token_encrypted=token,
                    id_token_encrypted=token,
                    last_refresh=now,
                    status=AccountStatus.ACTIVE,
                )
            )
            await repos.usage.add_entry(
                "sub",
                98.0 if scenario == "reserve_closed" else 10.0,
                window="primary",
                window_minutes=300,
                recorded_at=now,
                reset_at=expires,
            )
            await repos.usage.add_entry(
                "sub",
                20.0,
                window="secondary",
                window_minutes=10080,
                recorded_at=now,
                reset_at=expires + 86400,
            )
        if scenario == "purchased_blocked_by_sub":
            await repos.accounts.upsert(
                Account(
                    id="paid",
                    chatgpt_account_id="paid",
                    email="paid@example.com",
                    plan_type="plus",
                    access_token_encrypted=token,
                    refresh_token_encrypted=token,
                    id_token_encrypted=token,
                    last_refresh=now,
                    status=AccountStatus.ACTIVE,
                )
            )
            await repos.usage.add_entry(
                "paid",
                10.0,
                window="primary",
                window_minutes=300,
                credits_has=True,
                credits_balance=500.0,
                recorded_at=now,
                reset_at=expires,
            )
            await repos.usage.add_entry(
                "paid",
                100.0,
                window="secondary",
                window_minutes=10080,
                recorded_at=now,
                reset_at=expires + 86400,
            )

    async def fetch_usage(*, account_id, **kwargs):
        fetches.append(account_id)
        return UsagePayload.model_validate(
            {
                "rate_limit": {
                    "primary_window": {
                        "used_percent": 10.0,
                        "limit_window_seconds": 18000,
                        "reset_at": expires,
                    },
                    "secondary_window": {
                        "used_percent": 20.0,
                        "limit_window_seconds": 604800,
                        "reset_at": expires + 86400,
                    },
                }
            }
        )

    monkeypatch.setattr(usage_updater_module, "fetch_usage", fetch_usage)
    balancer = LoadBalancer(_repo_factory, clock=_VirtualClock(float(now_epoch)))
    runtime_before = dict(balancer._runtime)
    result = await balancer.check_opportunistic_admission(
        model="gpt-5.1",
        account_ids=None,
        prefer_earlier_reset_accounts=False,
        routing_strategy="weekly_first",
        budget_threshold_pct=95.0,
        observe_only=observe_only,
    )
    assert fetches == expected_fetches
    if expected_account is None:
        assert result.account is None
        assert result.error_code == OPPORTUNISTIC_BURN_WINDOW_CLOSED
    else:
        assert result.account is not None
        assert result.account.id == expected_account
    if observe_only:
        assert balancer._runtime == runtime_before


@pytest.mark.asyncio
async def test_load_balancer_relative_availability_prefers_lower_usage_plus_with_open_stream_leases(db_setup):
    """Issue #2554: one open stream lease on Plus must not clamp weekly usage to 100%."""
    encryptor = TokenEncryptor()
    now_epoch = 1_700_000_000
    now = datetime.fromtimestamp(now_epoch, tz=timezone.utc).replace(tzinfo=None)
    primary_reset = now_epoch + 3600
    secondary_reset = now_epoch + 48 * 3600

    # Alphabetically earlier ID + earlier last_selected_at so fallback ties
    # would otherwise pick the 95% account if both clamped to 100%.
    account_95 = Account(
        id="acc_a_plus_95",
        email="plus95@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access-95"),
        refresh_token_encrypted=encryptor.encrypt("refresh-95"),
        id_token_encrypted=encryptor.encrypt("id-95"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )
    account_38 = Account(
        id="acc_z_plus_38",
        email="plus38@example.com",
        plan_type="plus",
        access_token_encrypted=encryptor.encrypt("access-38"),
        refresh_token_encrypted=encryptor.encrypt("refresh-38"),
        id_token_encrypted=encryptor.encrypt("id-38"),
        last_refresh=now,
        status=AccountStatus.ACTIVE,
        deactivation_reason=None,
    )

    async with SessionLocal() as session:
        accounts_repo = AccountsRepository(session)
        usage_repo = UsageRepository(session)
        await accounts_repo.upsert(account_95)
        await accounts_repo.upsert(account_38)

        for account_id, primary_used, secondary_used in (
            (account_95.id, 10.0, 95.0),
            (account_38.id, 10.0, 38.0),
        ):
            await usage_repo.add_entry(
                account_id=account_id,
                used_percent=primary_used,
                window="primary",
                reset_at=primary_reset,
                window_minutes=300,
                recorded_at=now,
            )
            await usage_repo.add_entry(
                account_id=account_id,
                used_percent=secondary_used,
                window="secondary",
                reset_at=secondary_reset,
                window_minutes=10080,
                recorded_at=now,
            )

    balancer = LoadBalancer(_repo_factory, clock=_VirtualClock(float(now_epoch)))
    caps = AccountConcurrencyCaps(response_create_limit=8, stream_limit=8)
    lease_95 = await balancer.acquire_account_lease(
        account_95.id,
        kind="stream",
        estimated_tokens=10_240.0,
        concurrency_caps=caps,
    )
    lease_38 = await balancer.acquire_account_lease(
        account_38.id,
        kind="stream",
        estimated_tokens=10_240.0,
        concurrency_caps=caps,
    )
    assert lease_95 is not None
    assert lease_38 is not None
    balancer._runtime[account_95.id].last_selected_at = float(now_epoch - 600)
    balancer._runtime[account_38.id].last_selected_at = float(now_epoch - 10)

    try:
        for _ in range(10):
            selection = await balancer.select_account(
                routing_strategy="relative_availability",
                relative_availability_power=2.0,
                relative_availability_top_k=5,
                lease_kind="stream",
                estimated_lease_tokens=10_240.0,
                concurrency_caps=caps,
            )
            assert selection.account is not None
            assert selection.account.id == account_38.id
            await balancer.release_account_lease(selection.lease)

        async with SessionLocal() as session:
            await StickySessionsRepository(session).upsert(
                "thread-95",
                account_95.id,
                kind=StickySessionKind.PROMPT_CACHE,
            )
        reallocated = await balancer.select_account(
            sticky_key="thread-95",
            sticky_kind=StickySessionKind.PROMPT_CACHE,
            reallocate_sticky=False,
            routing_strategy="relative_availability",
            relative_availability_power=2.0,
            relative_availability_top_k=5,
            budget_threshold_pct=95.0,
            secondary_budget_threshold_pct=95.0,
            lease_kind="stream",
            estimated_lease_tokens=10_240.0,
            concurrency_caps=caps,
        )
        assert reallocated.account is not None
        assert reallocated.account.id == account_38.id
        await balancer.release_account_lease(reallocated.lease)
    finally:
        await balancer.release_account_lease(lease_95)
        await balancer.release_account_lease(lease_38)
