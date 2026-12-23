from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from collections.abc import Collection
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, cast

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

from app.core.usage import pricing_catalog
from app.core.usage.pricing import DEFAULT_PRICING_MODELS
from app.core.utils.time import utcnow
from app.db.models import (
    Account,
    AccountStatus,
    ApiKey,
    ApiKeyAccountAssignment,
    ApiKeyLimit,
    ApiKeyModelSourceAssignment,
    LimitType,
    ModelSource,
    UsageHistory,
)
from app.db.sqlite_lock_retry import is_sqlite_lock_error
from app.modules.api_keys.last_used_coalescer import ApiKeyLastUsedCoalescer
from app.modules.api_keys.repository import (
    _UNSET,
    ApiKeyTrendBucket,
    ApiKeyUsageSummary,
    ApiKeyUsageTotals,
    ReservationResult,
    UsageReservationData,
    UsageReservationItemData,
    _Unset,
)
from app.modules.api_keys.service import (
    ApiKeyCreateData,
    ApiKeyInvalidError,
    ApiKeyRateLimitExceededError,
    ApiKeyRequestUsageBudget,
    ApiKeysRepositoryProtocol,
    ApiKeysService,
    ApiKeyUpdateData,
    ApiKeyValidationError,
    LimitRuleInput,
    _build_api_key_trends,
    _hash_key,
    _normalize_usage_sections,
)
from app.modules.usage.repository import UsageRepository

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "message",
    [
        "database is locked",
        "database table is locked",
        "database schema is locked",
        "SQLITE_BUSY_SNAPSHOT",
    ],
)
def test_usage_writes_still_classify_every_transient_lock_message(message: str) -> None:
    # These four messages were matched by this module's own predicate before it
    # was replaced by the shared one; the shared predicate must keep matching
    # every one of them or a usage-reservation write stops retrying.
    assert is_sqlite_lock_error(OperationalError("sqlite busy", {}, Exception(message))) is True


class _FakeApiKeysRepository(ApiKeysRepositoryProtocol):
    def __init__(self) -> None:
        self.rows: dict[str, ApiKey] = {}
        self._limits: dict[str, list[ApiKeyLimit]] = {}
        self._account_assignments: dict[str, list[ApiKeyAccountAssignment]] = {}
        self._source_assignments: dict[str, list[ApiKeyModelSourceAssignment]] = {}
        self._accounts: dict[str, Account] = {}
        self._model_sources: dict[str, ModelSource] = {}
        self._limit_id_seq = 0
        self._reservations: dict[str, UsageReservationData] = {}
        self.list_all_accounts_calls = 0
        self.list_accounts_by_ids_calls: list[list[str]] = []
        self.commit_calls = 0
        self.rollback_calls = 0
        self.commit_count = 0
        self.touched_reservations: list[str] = []

    async def get_usage_summary_by_key_id(self, key_id: str) -> ApiKeyUsageSummary:
        raise NotImplementedError

    async def trends_by_key(
        self,
        key_id: str,
        since: datetime,
        until: datetime,
        bucket_seconds: int = 3600,
    ) -> list[ApiKeyTrendBucket]:
        raise NotImplementedError

    async def usage_7d(self, key_id: str, since: datetime, until: datetime) -> ApiKeyUsageTotals:
        raise NotImplementedError

    async def create(self, row: ApiKey, *, commit: bool = True) -> ApiKey:
        del commit
        self.rows[row.id] = row
        row.limits = []
        row.account_assignments = []
        row.source_assignments = []
        return row

    async def get_by_id(self, key_id: str) -> ApiKey | None:
        row = self.rows.get(key_id)
        if row is not None:
            row.limits = self._limits.get(key_id, [])
            row.account_assignments = self._account_assignments.get(key_id, [])
            row.source_assignments = self._source_assignments.get(key_id, [])
        return row

    async def get_for_limit_enforcement(self, key_id: str) -> ApiKey | None:
        return await self.get_by_id(key_id)

    async def get_by_hash(self, key_hash: str) -> ApiKey | None:
        for row in self.rows.values():
            if row.key_hash == key_hash:
                row.limits = self._limits.get(row.id, [])
                row.account_assignments = self._account_assignments.get(row.id, [])
                row.source_assignments = self._source_assignments.get(row.id, [])
                return row
        return None

    async def list_all(self) -> list[ApiKey]:
        result = sorted(self.rows.values(), key=lambda row: row.created_at, reverse=True)
        for row in result:
            row.limits = self._limits.get(row.id, [])
            row.account_assignments = self._account_assignments.get(row.id, [])
            row.source_assignments = self._source_assignments.get(row.id, [])
        return result

    async def list_accounts_by_ids(self, account_ids: list[str]) -> list[Account]:
        self.list_accounts_by_ids_calls.append(list(account_ids))
        return [self._accounts[account_id] for account_id in account_ids if account_id in self._accounts]

    async def list_model_sources_by_ids(self, source_ids: list[str]) -> list[ModelSource]:
        return [self._model_sources[source_id] for source_id in source_ids if source_id in self._model_sources]

    async def pool_plan_counts(self, key_id: str) -> dict[str, int]:
        raise AssertionError("fixed limits must not query pool capacity")

    async def list_all_accounts(self) -> list[Account]:
        self.list_all_accounts_calls += 1
        return list(self._accounts.values())

    async def list_usage_summary_by_key(self) -> dict[str, ApiKeyUsageSummary]:
        return {}

    async def get_limit_usage_value(
        self,
        key_id: str,
        *,
        limit_type: LimitType,
        since: datetime,
        until: datetime,
        model_filter: str | None,
    ) -> int:
        del key_id, limit_type, since, until, model_filter
        return 0

    async def update(
        self,
        key_id: str,
        *,
        name: str | _Unset = _UNSET,
        allowed_models: str | None | _Unset = _UNSET,
        apply_to_codex_model: bool | _Unset = _UNSET,
        auto_enable_astra_notes: bool | _Unset = _UNSET,
        enforced_model: str | None | _Unset = _UNSET,
        enforced_reasoning_effort: str | None | _Unset = _UNSET,
        allowed_reasoning_efforts: str | None | _Unset = _UNSET,
        enforced_service_tier: str | None | _Unset = _UNSET,
        traffic_class: str | _Unset = _UNSET,
        transport_policy_override: str | None | _Unset = _UNSET,
        thread_cache_identity_override: str | None | _Unset = _UNSET,
        usage_sections: str | _Unset = _UNSET,
        account_assignment_scope_enabled: bool | _Unset = _UNSET,
        source_assignment_scope_enabled: bool | _Unset = _UNSET,
        expires_at: datetime | None | _Unset = _UNSET,
        is_active: bool | _Unset = _UNSET,
        key_hash: str | _Unset = _UNSET,
        key_prefix: str | _Unset = _UNSET,
        commit: bool = True,
    ) -> ApiKey | None:
        del commit
        row = self.rows.get(key_id)
        if row is None:
            return None
        for field, value in {
            "name": name,
            "allowed_models": allowed_models,
            "apply_to_codex_model": apply_to_codex_model,
            "auto_enable_astra_notes": auto_enable_astra_notes,
            "enforced_model": enforced_model,
            "enforced_reasoning_effort": enforced_reasoning_effort,
            "allowed_reasoning_efforts": allowed_reasoning_efforts,
            "enforced_service_tier": enforced_service_tier,
            "traffic_class": traffic_class,
            "transport_policy_override": transport_policy_override,
            "thread_cache_identity_override": thread_cache_identity_override,
            "usage_sections": usage_sections,
            "account_assignment_scope_enabled": account_assignment_scope_enabled,
            "source_assignment_scope_enabled": source_assignment_scope_enabled,
            "expires_at": expires_at,
            "is_active": is_active,
            "key_hash": key_hash,
            "key_prefix": key_prefix,
        }.items():
            if value is _UNSET:
                continue
            setattr(row, field, value)
        row.limits = self._limits.get(key_id, [])
        row.source_assignments = self._source_assignments.get(key_id, [])
        return row

    async def delete(self, key_id: str) -> bool:
        if key_id not in self.rows:
            return False
        self.rows.pop(key_id)
        self._limits.pop(key_id, None)
        self._source_assignments.pop(key_id, None)
        return True

    async def commit(self) -> None:
        self.commit_calls += 1
        self.commit_count += 1
        return None

    async def rollback(self) -> None:
        self.rollback_calls += 1
        return None

    async def get_limits_by_key(self, key_id: str) -> list[ApiKeyLimit]:
        return list(self._limits.get(key_id, []))

    async def replace_limits(self, key_id: str, limits: list[ApiKeyLimit]) -> list[ApiKeyLimit]:
        for limit in limits:
            self._limit_id_seq += 1
            limit.id = self._limit_id_seq
            limit.api_key_id = key_id
        self._limits[key_id] = list(limits)
        row = self.rows.get(key_id)
        if row is not None:
            row.limits = self._limits[key_id]
        return self._limits[key_id]

    async def upsert_limits(
        self,
        key_id: str,
        limits: list[ApiKeyLimit],
        *,
        commit: bool = True,
        preserve_matched_usage: bool = False,
    ) -> list[ApiKeyLimit]:
        del commit
        existing = self._limits.get(key_id, [])
        existing_by_key = {(limit.limit_type, limit.limit_window, limit.model_filter): limit for limit in existing}

        updated: list[ApiKeyLimit] = []
        for incoming in limits:
            key = (incoming.limit_type, incoming.limit_window, incoming.model_filter)
            matched = existing_by_key.get(key)
            if matched is not None:
                matched.max_value = incoming.max_value
                if not preserve_matched_usage:
                    matched.current_value = incoming.current_value
                    matched.reset_at = incoming.reset_at
                updated.append(matched)
                continue
            self._limit_id_seq += 1
            incoming.id = self._limit_id_seq
            incoming.api_key_id = key_id
            updated.append(incoming)

        self._limits[key_id] = updated
        row = self.rows.get(key_id)
        if row is not None:
            row.limits = updated
        return updated

    async def replace_account_assignments(self, key_id: str, account_ids: list[str], *, commit: bool = True) -> None:
        del commit
        assignments = [ApiKeyAccountAssignment(api_key_id=key_id, account_id=account_id) for account_id in account_ids]
        self._account_assignments[key_id] = assignments
        row = self.rows.get(key_id)
        if row is not None:
            row.account_assignments = assignments

    async def replace_source_assignments(self, key_id: str, source_ids: list[str], *, commit: bool = True) -> None:
        del commit
        assignments = [ApiKeyModelSourceAssignment(api_key_id=key_id, source_id=source_id) for source_id in source_ids]
        self._source_assignments[key_id] = assignments
        row = self.rows.get(key_id)
        if row is not None:
            row.source_assignments = assignments

    async def increment_limit_usage(
        self,
        key_id: str,
        *,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost_microdollars: int,
        credit_units: int = 0,
    ) -> None:
        limits = self._limits.get(key_id, [])
        for limit in limits:
            if limit.model_filter is not None and limit.model_filter != model:
                continue
            increment = (
                credit_units
                if limit.limit_type == LimitType.CREDITS
                else _compute_increment(limit, input_tokens, output_tokens, cost_microdollars)
            )
            if increment > 0:
                limit.current_value += increment

    async def reset_limit(self, limit_id: int, *, expected_reset_at: datetime, new_reset_at: datetime) -> bool:
        for limits in self._limits.values():
            for limit in limits:
                if limit.id == limit_id and limit.reset_at == expected_reset_at:
                    limit.current_value = 0
                    limit.reset_at = new_reset_at
                    return True
        return False

    async def try_reserve_usage(
        self,
        limit_id: int,
        *,
        delta: int,
        expected_reset_at: datetime,
        ceiling: int,
        expected_pool_share: str | None,
    ) -> ReservationResult:
        limit = _find_limit_by_id(self._limits, limit_id)
        if limit is None:
            return ReservationResult(False, limit_id, None, None, None)
        if limit.reset_at != expected_reset_at:
            return ReservationResult(False, limit_id, limit.current_value, limit.max_value, limit.reset_at)
        if limit.pool_share != expected_pool_share or limit.current_value + delta > min(ceiling, limit.max_value):
            return ReservationResult(False, limit_id, limit.current_value, limit.max_value, limit.reset_at)
        limit.current_value += delta
        return ReservationResult(True, limit_id, limit.current_value, limit.max_value, limit.reset_at)

    async def adjust_reserved_usage(
        self,
        limit_id: int,
        *,
        delta: int,
        expected_reset_at: datetime,
    ) -> bool:
        limit = _find_limit_by_id(self._limits, limit_id)
        if limit is None or limit.reset_at != expected_reset_at:
            return False
        next_value = limit.current_value + delta
        if next_value < 0:
            return False
        limit.current_value = next_value
        return True

    async def create_usage_reservation(
        self,
        reservation_id: str,
        *,
        key_id: str,
        model: str,
        items: list[UsageReservationItemData],
        credit_service_tier: str | None = None,
    ) -> None:
        self._reservations[reservation_id] = UsageReservationData(
            reservation_id=reservation_id,
            api_key_id=key_id,
            model=model,
            credit_service_tier=credit_service_tier,
            status="reserved",
            items=[
                UsageReservationItemData(
                    limit_id=item.limit_id,
                    limit_type=item.limit_type,
                    reserved_delta=item.reserved_delta,
                    expected_reset_at=item.expected_reset_at,
                    actual_delta=item.actual_delta,
                )
                for item in items
            ],
        )

    async def get_usage_reservation(self, reservation_id: str) -> UsageReservationData | None:
        reservation = self._reservations.get(reservation_id)
        if reservation is None:
            return None
        return replace(
            reservation,
            items=[
                UsageReservationItemData(
                    limit_id=item.limit_id,
                    limit_type=item.limit_type,
                    reserved_delta=item.reserved_delta,
                    expected_reset_at=item.expected_reset_at,
                    actual_delta=item.actual_delta,
                )
                for item in reservation.items
            ],
        )

    async def update_reservation_item_reserved_delta(
        self,
        reservation_id: str,
        *,
        limit_id: int,
        reserved_delta: int,
    ) -> None:
        reservation = self._reservations.get(reservation_id)
        if reservation is None:
            return
        self._reservations[reservation_id] = UsageReservationData(
            reservation_id=reservation.reservation_id,
            api_key_id=reservation.api_key_id,
            model=reservation.model,
            status=reservation.status,
            items=[
                UsageReservationItemData(
                    limit_id=item.limit_id,
                    limit_type=item.limit_type,
                    reserved_delta=reserved_delta if item.limit_id == limit_id else item.reserved_delta,
                    expected_reset_at=item.expected_reset_at,
                    actual_delta=item.actual_delta,
                )
                for item in reservation.items
            ],
        )

    async def transition_usage_reservation_status(
        self,
        reservation_id: str,
        *,
        expected_status: str,
        new_status: str,
    ) -> bool:
        reservation = self._reservations.get(reservation_id)
        if reservation is None or reservation.status != expected_status:
            return False
        self._reservations[reservation_id] = replace(reservation, status=new_status)
        return True

    async def upsert_reservation_item_actual(
        self,
        reservation_id: str,
        *,
        item: UsageReservationItemData,
        actual_delta: int,
    ) -> None:
        reservation = self._reservations.get(reservation_id)
        if reservation is None:
            return
        updated_items: list[UsageReservationItemData] = []
        found = False
        for existing in reservation.items:
            if existing.limit_id == item.limit_id:
                updated_items.append(
                    UsageReservationItemData(
                        limit_id=existing.limit_id,
                        limit_type=existing.limit_type,
                        reserved_delta=existing.reserved_delta,
                        expected_reset_at=existing.expected_reset_at,
                        actual_delta=actual_delta,
                    )
                )
                found = True
            else:
                updated_items.append(existing)
        if not found:
            updated_items.append(
                UsageReservationItemData(
                    limit_id=item.limit_id,
                    limit_type=item.limit_type,
                    reserved_delta=item.reserved_delta,
                    expected_reset_at=item.expected_reset_at,
                    actual_delta=actual_delta,
                )
            )
        self._reservations[reservation_id] = replace(reservation, items=updated_items)

    async def settle_usage_reservation(
        self,
        reservation_id: str,
        *,
        status: str,
        input_tokens: int | None,
        output_tokens: int | None,
        cached_input_tokens: int | None,
        cost_microdollars: int | None,
        cache_write_input_tokens: int | None = None,
    ) -> None:
        reservation = self._reservations.get(reservation_id)
        if reservation is None:
            return
        self._reservations[reservation_id] = replace(reservation, status=status)

    async def touch_usage_reservation(self, reservation_id: str) -> bool:
        reservation = self._reservations.get(reservation_id)
        if reservation is None or reservation.status != "reserved":
            return False
        self.touched_reservations.append(reservation_id)
        return True


class _FakeUsageRepository(UsageRepository):
    def __init__(
        self,
        *,
        primary: dict[str, UsageHistory],
        secondary: dict[str, UsageHistory],
    ) -> None:
        self._primary = primary
        self._secondary = secondary
        self.calls: list[tuple[str | None, list[str] | None]] = []

    async def latest_by_account(
        self,
        window: str | None = None,
        *,
        account_ids: Collection[str] | None = None,
    ) -> dict[str, UsageHistory]:
        self.calls.append((window, None if account_ids is None else list(account_ids)))
        source = self._secondary if window == "secondary" else self._primary
        rows = dict(source)
        if account_ids is not None:
            allowed = set(account_ids)
            rows = {account_id: row for account_id, row in rows.items() if account_id in allowed}
        return rows


class _TransactionalAssignmentFailureRepo(_FakeApiKeysRepository):
    def __init__(self) -> None:
        super().__init__()
        self._pending_rows: dict[str, ApiKey] = {}
        self._pending_account_assignments: dict[str, list[ApiKeyAccountAssignment]] = {}
        self._pending_source_assignments: dict[str, list[ApiKeyModelSourceAssignment]] = {}

    async def create(self, row: ApiKey, *, commit: bool = True) -> ApiKey:
        row.limits = []
        row.account_assignments = []
        row.source_assignments = []
        if commit:
            return await super().create(row, commit=commit)
        self._pending_rows[row.id] = row
        return row

    async def get_by_id(self, key_id: str) -> ApiKey | None:
        row = self.rows.get(key_id)
        if row is not None:
            row.limits = self._limits.get(key_id, [])
            row.account_assignments = self._account_assignments.get(key_id, [])
            row.source_assignments = self._source_assignments.get(key_id, [])
        return row

    async def replace_account_assignments(self, key_id: str, account_ids: list[str], *, commit: bool = True) -> None:
        del account_ids, commit
        raise RuntimeError("assignment insert failed")

    async def commit(self) -> None:
        self.commit_calls += 1
        self.rows.update(self._pending_rows)
        self._account_assignments.update(self._pending_account_assignments)
        self._source_assignments.update(self._pending_source_assignments)
        self._pending_rows = {}
        self._pending_account_assignments = {}
        self._pending_source_assignments = {}

    async def rollback(self) -> None:
        self.rollback_calls += 1
        self._pending_rows = {}
        self._pending_account_assignments = {}
        self._pending_source_assignments = {}


def _compute_increment(limit: ApiKeyLimit, input_tokens: int, output_tokens: int, cost_microdollars: int) -> int:
    if limit.limit_type == LimitType.TOTAL_TOKENS:
        return input_tokens + output_tokens
    if limit.limit_type == LimitType.INPUT_TOKENS:
        return input_tokens
    if limit.limit_type == LimitType.OUTPUT_TOKENS:
        return output_tokens
    if limit.limit_type == LimitType.COST_USD:
        return cost_microdollars
    return 0


def _find_limit_by_id(
    limits_by_key: dict[str, list[ApiKeyLimit]],
    limit_id: int,
) -> ApiKeyLimit | None:
    for limits in limits_by_key.values():
        for limit in limits:
            if limit.id == limit_id:
                return limit
    return None


async def _async_noop(*args, **kwargs) -> None:
    del args, kwargs


def _make_usage_history(
    account_id: str,
    *,
    used_percent: float,
    reset_at: int | None = None,
    window_minutes: int | None = None,
    recorded_at: datetime | None = None,
) -> UsageHistory:
    return UsageHistory(
        account_id=account_id,
        used_percent=used_percent,
        reset_at=reset_at,
        window_minutes=window_minutes,
        recorded_at=recorded_at or utcnow(),
    )


@pytest.mark.asyncio
async def test_create_key_stores_hash_and_prefix() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="dev-key",
            allowed_models=["o3-pro"],
            expires_at=None,
        )
    )

    assert re.fullmatch(r"sk-clb-[0-9a-f]{48}", created.key)
    assert created.key_prefix == created.key[:15]
    assert created.allowed_models == ["o3-pro"]
    assert created.traffic_class == "foreground"

    stored = await repo.get_by_id(created.id)
    assert stored is not None
    assert stored.key_hash != created.key
    assert stored.key_prefix == created.key[:15]
    assert stored.traffic_class == "foreground"


@pytest.mark.asyncio
async def test_create_key_persists_opportunistic_traffic_class() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="fixer-nucat-worker",
            allowed_models=None,
            traffic_class="opportunistic",
            expires_at=None,
        )
    )

    assert created.traffic_class == "opportunistic"
    stored = await repo.get_by_id(created.id)
    assert stored is not None
    assert stored.traffic_class == "opportunistic"


@pytest.mark.asyncio
async def test_update_key_changes_traffic_class() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(ApiKeyCreateData(name="worker", allowed_models=None))

    updated = await service.update_key(
        created.id,
        ApiKeyUpdateData(traffic_class="opportunistic", traffic_class_set=True),
    )

    assert updated.traffic_class == "opportunistic"


@pytest.mark.asyncio
async def test_api_key_read_skips_null_allowed_models() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="nullable-models",
            allowed_models=["gpt-5.2"],
            expires_at=None,
        )
    )
    row = await repo.get_by_id(created.id)
    assert row is not None
    row.allowed_models = '[null, " gpt-5.2 ", 42, "", "gpt-5.5"]'

    reloaded = await service.get_key_by_id(created.id)

    assert reloaded.allowed_models == ["gpt-5.2", "gpt-5.5"]


@pytest.mark.asyncio
async def test_create_key_normalizes_timezone_aware_expiry_to_utc_naive() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="expiring-key",
            allowed_models=None,
            expires_at=datetime(2026, 3, 20, 23, 59, 59, tzinfo=timezone(timedelta(hours=9))),
        )
    )

    assert created.expires_at == datetime(2026, 3, 20, 14, 59, 59)

    stored = await repo.get_by_id(created.id)
    assert stored is not None
    assert stored.expires_at == datetime(2026, 3, 20, 14, 59, 59)


@pytest.mark.asyncio
async def test_create_key_rejects_enforced_model_outside_allowed_models() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    with pytest.raises(ValueError, match="enforced_model"):
        await service.create_key(
            ApiKeyCreateData(
                name="invalid-policy",
                allowed_models=["model-alpha"],
                enforced_model="model-beta",
                expires_at=None,
            )
        )


@pytest.mark.asyncio
async def test_create_key_normalizes_enforced_reasoning_effort() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="reasoning-policy",
            allowed_models=None,
            enforced_reasoning_effort="HIGH",
            expires_at=None,
        )
    )

    assert created.enforced_reasoning_effort == "high"


@pytest.mark.asyncio
async def test_create_key_normalizes_allowed_reasoning_efforts() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="selectable-reasoning-policy",
            allowed_models=None,
            allowed_reasoning_efforts=["XHIGH", "low", "high", "low"],
        )
    )

    assert created.allowed_reasoning_efforts == ["low", "high", "xhigh"]
    stored = await repo.get_by_id(created.id)
    assert stored is not None
    assert stored.allowed_reasoning_efforts == '["low", "high", "xhigh"]'
    assert (await service.validate_key(created.key)).id == created.id


@pytest.mark.asyncio
async def test_create_key_accepts_and_orders_persistent_reasoning_effort() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    allowlist_key = await service.create_key(
        ApiKeyCreateData(
            name="persistent-allowlist",
            allowed_models=None,
            allowed_reasoning_efforts=["PERSISTENT", "low", "ultra"],
        )
    )
    enforced_key = await service.create_key(
        ApiKeyCreateData(
            name="persistent-enforced",
            allowed_models=None,
            enforced_reasoning_effort="PERSISTENT",
        )
    )

    assert allowlist_key.allowed_reasoning_efforts == ["low", "ultra", "persistent"]
    assert enforced_key.enforced_reasoning_effort == "persistent"


@pytest.mark.asyncio
async def test_create_key_rejects_empty_or_conflicting_reasoning_policies() -> None:
    service = ApiKeysService(_FakeApiKeysRepository())

    with pytest.raises(ApiKeyValidationError, match="must not be empty"):
        await service.create_key(
            ApiKeyCreateData(name="empty-reasoning-policy", allowed_models=None, allowed_reasoning_efforts=[])
        )

    with pytest.raises(ApiKeyValidationError, match="cannot be configured together"):
        await service.create_key(
            ApiKeyCreateData(
                name="conflicting-reasoning-policy",
                allowed_models=None,
                enforced_reasoning_effort="low",
                allowed_reasoning_efforts=["low"],
            )
        )


@pytest.mark.asyncio
async def test_update_key_validates_effective_reasoning_policy() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(name="switchable-reasoning-policy", allowed_models=None, enforced_reasoning_effort="low")
    )

    with pytest.raises(ApiKeyValidationError, match="cannot be configured together"):
        await service.update_key(
            created.id,
            ApiKeyUpdateData(
                allowed_reasoning_efforts=["low", "medium"],
                allowed_reasoning_efforts_set=True,
            ),
        )

    updated = await service.update_key(
        created.id,
        ApiKeyUpdateData(
            enforced_reasoning_effort=None,
            enforced_reasoning_effort_set=True,
            allowed_reasoning_efforts=["low", "medium"],
            allowed_reasoning_efforts_set=True,
        ),
    )

    assert updated.enforced_reasoning_effort is None
    assert updated.allowed_reasoning_efforts == ["low", "medium"]


@pytest.mark.asyncio
async def test_update_key_translates_reasoning_policy_constraint_race() -> None:
    class ConstraintFailingRepository(_FakeApiKeysRepository):
        fail_reasoning_policy_commit = False

        async def commit(self) -> None:
            if self.fail_reasoning_policy_commit:
                raise IntegrityError(
                    "UPDATE api_keys",
                    {},
                    Exception("CHECK constraint failed: ck_api_keys_reasoning_policy_exclusive"),
                )
            await super().commit()

    repo = ConstraintFailingRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(ApiKeyCreateData(name="concurrent-reasoning-policy", allowed_models=None))
    repo.fail_reasoning_policy_commit = True

    with pytest.raises(ApiKeyValidationError, match="cannot be configured together"):
        await service.update_key(
            created.id,
            ApiKeyUpdateData(
                allowed_reasoning_efforts=["low"],
                allowed_reasoning_efforts_set=True,
            ),
        )

    assert repo.rollback_calls == 1


@pytest.mark.asyncio
async def test_create_key_persists_apply_to_codex_model_flag() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="codex-visibility-policy",
            allowed_models=["gpt-5.2"],
            apply_to_codex_model=True,
            expires_at=None,
        )
    )

    assert created.apply_to_codex_model is True

    stored = await repo.get_by_id(created.id)
    assert stored is not None
    assert stored.apply_to_codex_model is True


@pytest.mark.asyncio
async def test_create_key_normalizes_fast_service_tier_alias() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="service-tier-policy",
            allowed_models=None,
            enforced_service_tier="FAST",
            expires_at=None,
        )
    )

    assert created.enforced_service_tier == "priority"


@pytest.mark.asyncio
async def test_create_key_preserves_ultrafast_service_tier() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="ultrafast-service-tier-policy",
            allowed_models=None,
            enforced_service_tier=" ULTRAFAST ",
            expires_at=None,
        )
    )

    assert created.enforced_service_tier == "ultrafast"


@pytest.mark.asyncio
async def test_update_key_normalizes_service_tier_alias() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="service-tier-update",
            allowed_models=None,
            expires_at=None,
        )
    )

    updated = await service.update_key(
        created.id,
        ApiKeyUpdateData(
            enforced_service_tier="fast",
            enforced_service_tier_set=True,
        ),
    )

    assert updated.enforced_service_tier == "priority"


@pytest.mark.asyncio
async def test_update_key_tracks_assignment_scope_after_clear() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    repo._accounts = {
        "acc-a": Account(
            id="acc-a",
            chatgpt_account_id=None,
            email="a@example.com",
            plan_type="plus",
            access_token_encrypted=b"access",
            refresh_token_encrypted=b"refresh",
            id_token_encrypted=b"id",
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        ),
    }

    created = await service.create_key(
        ApiKeyCreateData(
            name="assignment-scope",
            allowed_models=None,
            expires_at=None,
        )
    )

    scoped = await service.update_key(
        created.id,
        ApiKeyUpdateData(
            assigned_account_ids=["acc-a"],
            assigned_account_ids_set=True,
        ),
    )
    assert scoped.account_assignment_scope_enabled is True
    assert scoped.assigned_account_ids == ["acc-a"]

    cleared = await service.update_key(
        created.id,
        ApiKeyUpdateData(
            assigned_account_ids=[],
            assigned_account_ids_set=True,
        ),
    )
    assert cleared.account_assignment_scope_enabled is False
    assert cleared.assigned_account_ids == []


@pytest.mark.asyncio
async def test_create_key_persists_assigned_accounts() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    repo._accounts = {
        "acc-a": Account(
            id="acc-a",
            chatgpt_account_id=None,
            email="a@example.com",
            plan_type="plus",
            access_token_encrypted=b"access",
            refresh_token_encrypted=b"refresh",
            id_token_encrypted=b"id",
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        ),
    }

    created = await service.create_key(
        ApiKeyCreateData(
            name="assignment-scope",
            allowed_models=None,
            expires_at=None,
            assigned_account_ids=["acc-a"],
        )
    )

    assert created.account_assignment_scope_enabled is True
    assert created.assigned_account_ids == ["acc-a"]


@pytest.mark.asyncio
async def test_create_key_persists_assigned_model_sources() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    repo._model_sources = {
        "src-local": ModelSource(
            id="src-local",
            name="Local",
            kind="openai_compatible",
            base_url="http://localhost:8000/v1",
            is_enabled=True,
        ),
    }

    created = await service.create_key(
        ApiKeyCreateData(
            name="source-scope",
            allowed_models=None,
            expires_at=None,
            assigned_source_ids=["src-local"],
        )
    )

    assert created.source_assignment_scope_enabled is True
    assert created.assigned_source_ids == ["src-local"]


@pytest.mark.asyncio
async def test_update_key_tracks_model_source_scope_after_clear() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    repo._model_sources = {
        "src-local": ModelSource(
            id="src-local",
            name="Local",
            kind="openai_compatible",
            base_url="http://localhost:8000/v1",
            is_enabled=True,
        ),
    }
    created = await service.create_key(
        ApiKeyCreateData(
            name="source-scope",
            allowed_models=None,
            expires_at=None,
            assigned_source_ids=["src-local"],
        )
    )

    cleared = await service.update_key(
        created.id,
        ApiKeyUpdateData(
            assigned_source_ids=[],
            assigned_source_ids_set=True,
        ),
    )

    assert cleared.source_assignment_scope_enabled is False
    assert cleared.assigned_source_ids == []


@pytest.mark.asyncio
async def test_create_key_rejects_unknown_assigned_model_sources() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    with pytest.raises(ValueError, match="Unknown model source ids: missing-source"):
        await service.create_key(
            ApiKeyCreateData(
                name="source-scope",
                allowed_models=None,
                expires_at=None,
                assigned_source_ids=["missing-source"],
            )
        )


@pytest.mark.asyncio
async def test_create_key_rolls_back_when_account_assignment_write_fails() -> None:
    repo = _TransactionalAssignmentFailureRepo()
    service = ApiKeysService(repo)
    repo._accounts = {
        "acc-a": Account(
            id="acc-a",
            chatgpt_account_id=None,
            email="a@example.com",
            plan_type="plus",
            access_token_encrypted=b"access",
            refresh_token_encrypted=b"refresh",
            id_token_encrypted=b"id",
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        ),
    }

    with pytest.raises(RuntimeError, match="assignment insert failed"):
        await service.create_key(
            ApiKeyCreateData(
                name="assignment-scope",
                allowed_models=None,
                expires_at=None,
                assigned_account_ids=["acc-a"],
            )
        )

    assert repo.commit_calls == 0
    assert repo.rollback_calls == 1
    assert repo.rows == {}


@pytest.mark.asyncio
async def test_create_key_rejects_unknown_assigned_accounts() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    with pytest.raises(ValueError, match="Unknown account ids: missing-account"):
        await service.create_key(
            ApiKeyCreateData(
                name="assignment-scope",
                allowed_models=None,
                expires_at=None,
                assigned_account_ids=["missing-account"],
            )
        )


@pytest.mark.asyncio
async def test_list_keys_uses_only_assigned_accounts_for_pooled_credits() -> None:
    repo = _FakeApiKeysRepository()
    repo._accounts = {
        "acc-a": Account(
            id="acc-a",
            chatgpt_account_id=None,
            email="a@example.com",
            plan_type="plus",
            access_token_encrypted=b"access-a",
            refresh_token_encrypted=b"refresh-a",
            id_token_encrypted=b"id-a",
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        ),
        "acc-b": Account(
            id="acc-b",
            chatgpt_account_id=None,
            email="b@example.com",
            plan_type="plus",
            access_token_encrypted=b"access-b",
            refresh_token_encrypted=b"refresh-b",
            id_token_encrypted=b"id-b",
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        ),
    }
    service = ApiKeysService(
        repo,
        _FakeUsageRepository(
            primary={
                "acc-a": _make_usage_history("acc-a", used_percent=25.0),
                "acc-b": _make_usage_history("acc-b", used_percent=75.0),
            },
            secondary={
                "acc-a": _make_usage_history("acc-a", used_percent=10.0),
                "acc-b": _make_usage_history("acc-b", used_percent=60.0),
            },
        ),
    )

    created = await service.create_key(
        ApiKeyCreateData(
            name="assigned-only",
            allowed_models=None,
            expires_at=None,
            assigned_account_ids=["acc-a"],
        )
    )

    account_calls_before_list = len(repo.list_accounts_by_ids_calls)
    listed = await service.list_keys()
    account_calls_after_list = repo.list_accounts_by_ids_calls[account_calls_before_list:]

    assert listed[0].id == created.id
    assert listed[0].pooled_credits is not None
    assert repo.list_all_accounts_calls == 0
    assert account_calls_after_list == [["acc-a"]]
    assert cast(_FakeUsageRepository, service._usage_repository).calls == [
        ("primary", ["acc-a"]),
        ("secondary", ["acc-a"]),
    ]


@pytest.mark.asyncio
async def test_list_keys_falls_back_to_all_accounts_when_key_is_unassigned() -> None:
    repo = _FakeApiKeysRepository()
    repo._accounts = {
        "acc-a": Account(
            id="acc-a",
            chatgpt_account_id=None,
            email="a@example.com",
            plan_type="plus",
            access_token_encrypted=b"access-a",
            refresh_token_encrypted=b"refresh-a",
            id_token_encrypted=b"id-a",
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        ),
        "acc-b": Account(
            id="acc-b",
            chatgpt_account_id=None,
            email="b@example.com",
            plan_type="plus",
            access_token_encrypted=b"access-b",
            refresh_token_encrypted=b"refresh-b",
            id_token_encrypted=b"id-b",
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        ),
    }
    usage_repo = _FakeUsageRepository(
        primary={
            "acc-a": _make_usage_history("acc-a", used_percent=25.0),
            "acc-b": _make_usage_history("acc-b", used_percent=75.0),
        },
        secondary={
            "acc-a": _make_usage_history("acc-a", used_percent=10.0),
            "acc-b": _make_usage_history("acc-b", used_percent=60.0),
        },
    )
    service = ApiKeysService(repo, usage_repo)

    await service.create_key(
        ApiKeyCreateData(
            name="unassigned",
            allowed_models=None,
            expires_at=None,
        )
    )

    account_calls_before_list = len(repo.list_accounts_by_ids_calls)
    listed = await service.list_keys()
    account_calls_after_list = repo.list_accounts_by_ids_calls[account_calls_before_list:]

    assert listed[0].pooled_credits is not None
    assert repo.list_all_accounts_calls == 1
    assert account_calls_after_list == []
    assert usage_repo.calls == [("primary", None), ("secondary", None)]


@pytest.mark.asyncio
async def test_list_keys_keeps_scoped_empty_pool_when_assignments_are_missing() -> None:
    repo = _FakeApiKeysRepository()
    repo._accounts = {
        "acc-a": Account(
            id="acc-a",
            chatgpt_account_id=None,
            email="a@example.com",
            plan_type="plus",
            access_token_encrypted=b"access-a",
            refresh_token_encrypted=b"refresh-a",
            id_token_encrypted=b"id-a",
            last_refresh=utcnow(),
            status=AccountStatus.ACTIVE,
        ),
    }
    usage_repo = _FakeUsageRepository(
        primary={"acc-a": _make_usage_history("acc-a", used_percent=25.0)},
        secondary={"acc-a": _make_usage_history("acc-a", used_percent=10.0)},
    )
    service = ApiKeysService(repo, usage_repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="scoped-empty",
            allowed_models=None,
            expires_at=None,
            assigned_account_ids=["acc-a"],
        )
    )
    repo._account_assignments[created.id] = []

    account_calls_before_list = len(repo.list_accounts_by_ids_calls)
    listed = await service.list_keys()
    account_calls_after_list = repo.list_accounts_by_ids_calls[account_calls_before_list:]

    assert listed[0].pooled_credits is not None
    assert listed[0].pooled_credits.remaining_percent_primary is None
    assert listed[0].pooled_credits.remaining_percent_secondary is None
    assert listed[0].pooled_credits.capacity_credits_primary == 0.0
    assert repo.list_all_accounts_calls == 0
    assert account_calls_after_list == []
    assert usage_repo.calls == []


@pytest.mark.asyncio
async def test_update_key_persists_apply_to_codex_model_flag() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="codex-visibility-update",
            allowed_models=["gpt-5.2"],
            expires_at=None,
        )
    )

    updated = await service.update_key(
        created.id,
        ApiKeyUpdateData(
            apply_to_codex_model=True,
            apply_to_codex_model_set=True,
        ),
    )

    assert updated.apply_to_codex_model is True

    stored = await repo.get_by_id(created.id)
    assert stored is not None
    assert stored.apply_to_codex_model is True


@pytest.mark.asyncio
async def test_update_key_ignores_null_apply_to_codex_model_patch_value() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="codex-visibility-null-update",
            allowed_models=["gpt-5.2"],
            apply_to_codex_model=True,
            expires_at=None,
        )
    )

    updated = await service.update_key(
        created.id,
        ApiKeyUpdateData(
            apply_to_codex_model=None,
            apply_to_codex_model_set=True,
        ),
    )

    assert updated.apply_to_codex_model is True

    stored = await repo.get_by_id(created.id)
    assert stored is not None
    assert stored.apply_to_codex_model is True


@pytest.mark.asyncio
async def test_create_key_with_limits() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)

    created = await service.create_key(
        ApiKeyCreateData(
            name="limited-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000),
                LimitRuleInput(limit_type="cost_usd", limit_window="daily", max_value=5_000_000),
            ],
        )
    )

    assert len(created.limits) == 2
    token_limit = next(lim for lim in created.limits if lim.limit_type == "total_tokens")
    cost_limit = next(lim for lim in created.limits if lim.limit_type == "cost_usd")
    assert token_limit.max_value == 1_000_000
    assert token_limit.limit_window == "weekly"
    assert token_limit.current_value == 0
    assert cost_limit.max_value == 5_000_000
    assert cost_limit.limit_window == "daily"


@pytest.mark.asyncio
async def test_validate_key_accepts_legacy_base64url_format() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="legacy-key",
            allowed_models=None,
            expires_at=None,
        )
    )
    legacy_key = f"sk-clb-{'A' * 43}"
    row = await repo.get_by_id(created.id)
    assert row is not None
    row.key_hash = _hash_key(legacy_key)
    row.key_prefix = legacy_key[:15]

    validated = await service.validate_key(legacy_key)

    assert validated.id == created.id


@pytest.mark.asyncio
async def test_validate_key_checks_expiry_and_limit() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="limited-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=10),
            ],
        )
    )

    # validate_key now checks auth/expiry only.
    limits = await repo.get_limits_by_key(created.id)
    limits[0].current_value = 10
    limits[0].reset_at = utcnow() + timedelta(days=1)
    validated = await service.validate_key(created.key)
    assert validated.id == created.id

    with pytest.raises(ApiKeyRateLimitExceededError):
        await service.enforce_limits_for_request(created.id, request_model="gpt-5")

    # Test expiry
    limits[0].current_value = 5
    row = await repo.get_by_id(created.id)
    assert row is not None
    row.expires_at = utcnow() - timedelta(seconds=1)
    with pytest.raises(ApiKeyInvalidError):
        await service.validate_key(created.key)


@pytest.mark.asyncio
async def test_validate_key_lazy_resets_expired_limit() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="reset-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=10),
            ],
        )
    )

    # Set limit as expired
    limits = await repo.get_limits_by_key(created.id)
    limits[0].current_value = 9
    limits[0].reset_at = utcnow() - timedelta(days=8)

    validated = await service.validate_key(created.key)
    assert validated.id == created.id

    # Verify lazy reset occurred
    updated_limits = await repo.get_limits_by_key(created.id)
    assert updated_limits[0].current_value == 0
    assert updated_limits[0].reset_at > utcnow()


@pytest.mark.asyncio
async def test_validate_key_does_not_refetch_when_limits_do_not_need_reset() -> None:
    class _CountingRepo(_FakeApiKeysRepository):
        def __init__(self) -> None:
            super().__init__()
            self.get_by_hash_calls = 0

        async def get_by_hash(self, key_hash: str) -> ApiKey | None:
            self.get_by_hash_calls += 1
            return await super().get_by_hash(key_hash)

    repo = _CountingRepo()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="single-fetch",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=10),
            ],
        )
    )

    validated = await service.validate_key(created.key)

    assert validated.id == created.id
    assert repo.get_by_hash_calls == 1


@pytest.mark.asyncio
async def test_validate_key_advances_reset_strictly_into_future(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="boundary-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=10),
            ],
        )
    )
    fixed_now = utcnow()
    monkeypatch.setattr("app.modules.api_keys.service.utcnow", lambda: fixed_now)

    limits = await repo.get_limits_by_key(created.id)
    limits[0].current_value = 7
    limits[0].reset_at = fixed_now - timedelta(days=14)

    await service.validate_key(created.key)

    updated_limits = await repo.get_limits_by_key(created.id)
    assert updated_limits[0].current_value == 0
    assert updated_limits[0].reset_at == fixed_now + timedelta(days=7)


@pytest.mark.asyncio
async def test_validate_key_multi_limit_all_must_pass() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="multi-limit-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=100),
                LimitRuleInput(limit_type="cost_usd", limit_window="daily", max_value=5_000_000),
            ],
        )
    )

    limits = await repo.get_limits_by_key(created.id)
    token_limit = next(lim for lim in limits if lim.limit_type == LimitType.TOTAL_TOKENS)
    cost_limit = next(lim for lim in limits if lim.limit_type == LimitType.COST_USD)

    # Token within range, cost exceeded → should fail
    token_limit.current_value = 50
    cost_limit.current_value = 5_000_000
    token_limit.reset_at = utcnow() + timedelta(days=1)
    cost_limit.reset_at = utcnow() + timedelta(days=1)

    with pytest.raises(ApiKeyRateLimitExceededError) as exc_info:
        await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
    assert "cost_usd" in str(exc_info.value)


@pytest.mark.asyncio
async def test_credits_accrue_fractional_usage_and_enforce_the_limit() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="credits-accrual",
            allowed_models=None,
            limits=[LimitRuleInput(limit_type="credits", limit_window="5h", max_value=1)],
        )
    )
    assert created.limits[0].max_value == 1

    for _ in range(2):
        reservation = await service.enforce_limits_for_request(
            created.id,
            request_model="gpt-5.6-sol",
            request_usage_budget=ApiKeyRequestUsageBudget(input_tokens=1, output_tokens=0),
        )
        assert reservation is not None
        limits = await repo.get_limits_by_key(created.id)
        assert limits[0].current_value > 0
        # The published Standard rate is 100 credits per million input tokens:
        # each settlement consumes 0.6 credits, not zero rounded whole credits.
        await service.finalize_usage_reservation(
            reservation.reservation_id,
            model="gpt-5.6-sol",
            input_tokens=6_000,
            output_tokens=0,
        )

    assert limits[0].current_value == 120_000_000
    usage = await service.get_key_by_id(created.id)
    assert usage.limits[0].max_value == 1
    assert usage.limits[0].current_value == 1
    with pytest.raises(ApiKeyRateLimitExceededError, match="credits"):
        await service.enforce_limits_for_request(created.id, request_model="gpt-5.6-sol")


@pytest.mark.asyncio
async def test_credit_reservation_releases_and_settles_cached_usage_once() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="credits-cached",
            allowed_models=None,
            limits=[LimitRuleInput(limit_type="credits", limit_window="5h", max_value=2)],
        )
    )
    first = await service.enforce_limits_for_request(created.id, request_model="gpt-6.1-sol")
    assert first is not None
    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value > 0
    await service.release_usage_reservation(first.reservation_id)
    assert limits[0].current_value == 0
    second = await service.enforce_limits_for_request(created.id, request_model="gpt-6.1-sol")
    assert second is not None
    for _ in range(2):
        await service.finalize_usage_reservation(
            second.reservation_id,
            model="response-model-snapshot",
            input_tokens=100_000,
            output_tokens=0,
            cached_input_tokens=100_000,
            service_tier="response-tier-snapshot",
        )
    # The admitted model's cached rate is 2.5 credits per million tokens.
    assert limits[0].current_value == 25_000_000


@pytest.mark.parametrize("model,tier", [("unpriced-model", None), ("gpt-6.1-sol", "unpriced-tier")])
@pytest.mark.asyncio
async def test_credit_reservation_refuses_unpriced_requests(model: str, tier: str | None) -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="credits-unpriced",
            allowed_models=None,
            limits=[LimitRuleInput(limit_type="credits", limit_window="5h", max_value=1)],
        )
    )
    with pytest.raises(ApiKeyRateLimitExceededError, match="No published Codex credit rate"):
        await service.enforce_limits_for_request(
            created.id,
            request_model=model,
            request_service_tier=tier,
            request_usage_budget=ApiKeyRequestUsageBudget(input_tokens=0, output_tokens=0),
        )
    assert not repo._reservations
    assert (await repo.get_limits_by_key(created.id))[0].current_value == 0


@pytest.mark.asyncio
async def test_model_less_credit_admission_and_failure_without_usage_do_not_charge() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="credits-metadata",
            allowed_models=None,
            limits=[LimitRuleInput(limit_type="credits", limit_window="5h", max_value=1)],
        )
    )
    reservation = await service.enforce_limits_for_request(created.id, request_model=None)
    assert reservation is not None
    await service.fail_usage_reservation(reservation.reservation_id, model="unpriced-model")
    assert (await repo.get_limits_by_key(created.id))[0].current_value == 0


@pytest.mark.asyncio
async def test_credit_record_usage_keeps_fractional_units() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="credits-record",
            allowed_models=None,
            limits=[LimitRuleInput(limit_type="credits", limit_window="5h", max_value=1)],
        )
    )
    await service.record_usage(created.id, model="gpt-6-luna", input_tokens=1, output_tokens=0, cached_input_tokens=1)
    assert (await repo.get_limits_by_key(created.id))[0].current_value == 25


@pytest.mark.asyncio
async def test_enforce_limits_reserves_tier_aware_cost_budget() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    priority_created = await service.create_key(
        ApiKeyCreateData(
            name="priority-cost-reserve-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="cost_usd", limit_window="weekly", max_value=1_000_000),
            ],
        )
    )

    priority_reservation = await service.enforce_limits_for_request(
        priority_created.id,
        request_model="gpt-5.4",
        request_service_tier="priority",
        request_usage_budget=ApiKeyRequestUsageBudget(input_tokens=8192, output_tokens=8192),
    )
    assert priority_reservation is not None
    assert priority_reservation.key_id == priority_created.id

    priority_limits = await repo.get_limits_by_key(priority_created.id)
    priority_cost_limit = next(lim for lim in priority_limits if lim.limit_type == LimitType.COST_USD)
    assert priority_cost_limit.current_value == 286_720

    standard_created = await service.create_key(
        ApiKeyCreateData(
            name="standard-cost-reserve-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="cost_usd", limit_window="weekly", max_value=1_000_000),
            ],
        )
    )
    standard_reservation = await service.enforce_limits_for_request(
        standard_created.id,
        request_model="gpt-5.4",
        request_service_tier=None,
        request_usage_budget=ApiKeyRequestUsageBudget(input_tokens=8192, output_tokens=8192),
    )
    assert standard_reservation is not None
    assert standard_reservation.key_id == standard_created.id

    standard_limits = await repo.get_limits_by_key(standard_created.id)
    standard_cost_limit = next(lim for lim in standard_limits if lim.limit_type == LimitType.COST_USD)
    assert standard_cost_limit.current_value == 143_360


def test_api_key_request_usage_budget_rejects_non_integer_tokens() -> None:
    with pytest.raises(TypeError, match="input_tokens"):
        ApiKeyRequestUsageBudget(input_tokens=cast(Any, "128"))
    with pytest.raises(TypeError, match="output_tokens"):
        ApiKeyRequestUsageBudget(output_tokens=cast(Any, True))


@pytest.mark.asyncio
async def test_enforce_limits_default_budget_allows_eight_priority_lanes_under_five_dollars() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="priority-lanes",
            allowed_models=None,
            expires_at=None,
            limits=[LimitRuleInput(limit_type="cost_usd", limit_window="weekly", max_value=5_000_000)],
        )
    )

    reservations = await asyncio.gather(
        *(
            service.enforce_limits_for_request(
                created.id,
                request_model="gpt-5.5",
                request_service_tier="priority",
            )
            for _ in range(8)
        )
    )

    assert len(reservations) == 8
    granted = [reservation for reservation in reservations if reservation is not None]
    assert len(granted) == 8
    assert {reservation.key_id for reservation in granted} == {created.id}
    limits = await repo.get_limits_by_key(created.id)
    cost_limit = next(lim for lim in limits if lim.limit_type == LimitType.COST_USD)
    assert 0 < cost_limit.current_value < 5_000_000


@pytest.mark.asyncio
async def test_enforce_limits_request_budget_bounds_token_and_cost_reservations() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="bounded-request",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="input_tokens", limit_window="weekly", max_value=1_000_000),
                LimitRuleInput(limit_type="output_tokens", limit_window="weekly", max_value=1_000_000),
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000),
                LimitRuleInput(limit_type="cost_usd", limit_window="weekly", max_value=1_000_000),
            ],
        )
    )

    await service.enforce_limits_for_request(
        created.id,
        request_model="gpt-5.5",
        request_service_tier="priority",
        request_usage_budget=ApiKeyRequestUsageBudget(input_tokens=123, output_tokens=456),
    )

    limits = await repo.get_limits_by_key(created.id)
    by_type = {limit.limit_type: limit.current_value for limit in limits}
    assert by_type[LimitType.INPUT_TOKENS] == 123
    assert by_type[LimitType.OUTPUT_TOKENS] == 456
    assert by_type[LimitType.TOTAL_TOKENS] == 579
    assert 0 < by_type[LimitType.COST_USD] < 1_000_000


@pytest.mark.asyncio
async def test_finalize_usage_reservation_accounts_for_zero_reserved_limit_item() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="zero-output-reserve",
            allowed_models=None,
            expires_at=None,
            limits=[LimitRuleInput(limit_type="output_tokens", limit_window="weekly", max_value=1_000)],
        )
    )

    reservation = await service.enforce_limits_for_request(
        created.id,
        request_model="gpt-5.5",
        request_usage_budget=ApiKeyRequestUsageBudget(input_tokens=0, output_tokens=0),
    )
    assert reservation is not None

    limits = await repo.get_limits_by_key(created.id)
    output_limit = next(limit for limit in limits if limit.limit_type == LimitType.OUTPUT_TOKENS)
    assert output_limit.current_value == 0

    await service.finalize_usage_reservation(
        reservation.reservation_id,
        model="gpt-5.5",
        input_tokens=0,
        output_tokens=100,
    )

    assert output_limit.current_value == 100


@pytest.mark.asyncio
async def test_enforce_limits_retries_sqlite_busy_reservation_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BusyRepo(_FakeApiKeysRepository):
        def __init__(self) -> None:
            super().__init__()
            self.create_usage_reservation_calls = 0

        async def create_usage_reservation(
            self,
            reservation_id: str,
            *,
            key_id: str,
            model: str,
            items: list[UsageReservationItemData],
            credit_service_tier: str | None = None,
        ) -> None:
            self.create_usage_reservation_calls += 1
            if self.create_usage_reservation_calls < 3:
                raise OperationalError("insert usage reservation", {}, Exception("database is locked"))
            await super().create_usage_reservation(
                reservation_id,
                key_id=key_id,
                model=model,
                items=items,
                credit_service_tier=credit_service_tier,
            )

    repo = _BusyRepo()
    service = ApiKeysService(repo)
    monkeypatch.setattr("app.db.sqlite_lock_retry.asyncio.sleep", _async_noop)
    created = await service.create_key(
        ApiKeyCreateData(
            name="busy-retry-key",
            allowed_models=None,
            expires_at=None,
            limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000)],
        )
    )
    initial_commit_count = repo.commit_count

    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")

    assert reservation is not None
    assert reservation.key_id == created.id
    assert repo.create_usage_reservation_calls == 3
    assert repo.commit_count == initial_commit_count + 1


@pytest.mark.asyncio
async def test_enforce_limits_without_limits_skips_reservation_and_commit() -> None:
    repo = _FakeApiKeysRepository()
    coalescer = ApiKeyLastUsedCoalescer()
    service = ApiKeysService(repo, last_used_coalescer=coalescer)
    created = await service.create_key(ApiKeyCreateData(name="unlimited-key", allowed_models=None, expires_at=None))
    initial_commit_count = repo.commit_count
    initial_rollback_calls = repo.rollback_calls

    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")

    assert reservation is None
    assert repo._reservations == {}
    # The implicit transaction opened by the admission SELECTs must be closed
    # on the limit-free path (long-lived sessions would otherwise idle in
    # transaction across the upstream round-trip) — via commit(), never
    # rollback(): rollback expires every ORM object tracked by a shared
    # session even with expire_on_commit=False, which broke quota-planner
    # warmup probes. The commit is read-only (no reservation was inserted).
    assert repo.commit_count == initial_commit_count + 1
    assert repo.rollback_calls == initial_rollback_calls
    # Settlement never runs without a reservation, so admission itself must
    # record the last-used touch for limit-free keys.
    pending = coalescer.pending_snapshot()
    assert set(pending) == {created.id}
    assert pending[created.id] <= utcnow()


@pytest.mark.asyncio
async def test_enforce_limits_with_no_applicable_limits_skips_reservation_and_leaves_limits_untouched() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="filtered-limits-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(
                    limit_type="total_tokens",
                    limit_window="weekly",
                    max_value=10_000,
                    model_filter="gpt-5.1",
                ),
            ],
        )
    )
    initial_commit_count = repo.commit_count
    initial_rollback_calls = repo.rollback_calls

    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.5")

    assert reservation is None
    assert repo._reservations == {}
    # One read-only commit closes the admission transaction; no rollback
    # (rollback would expire shared-session ORM state — see the limit-free
    # transaction-close comment in _enforce_limits_for_request_once).
    assert repo.commit_count == initial_commit_count + 1
    assert repo.rollback_calls == initial_rollback_calls
    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 0


@pytest.mark.asyncio
async def test_enforce_limits_with_applicable_limit_still_creates_reservation() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="limited-regression-key",
            allowed_models=None,
            expires_at=None,
            limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000)],
        )
    )
    initial_commit_count = repo.commit_count

    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")

    assert reservation is not None
    assert reservation.key_id == created.id
    assert reservation.has_applicable_limits is True
    assert reservation.reservation_id in repo._reservations
    assert repo.commit_count == initial_commit_count + 1


@pytest.mark.asyncio
async def test_enforce_limits_retries_sqlite_busy_during_lazy_reset_rolls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    class _BusyRepo(_FakeApiKeysRepository):
        def __init__(self) -> None:
            super().__init__()
            self.reset_limit_calls = 0
            self.rollback_calls = 0

        async def reset_limit(
            self,
            limit_id: int,
            *,
            expected_reset_at: datetime,
            new_reset_at: datetime,
        ) -> bool:
            self.reset_limit_calls += 1
            if self.reset_limit_calls < 3:
                raise OperationalError("reset expired limit", {}, Exception("database is locked"))
            return await super().reset_limit(limit_id, expected_reset_at=expected_reset_at, new_reset_at=new_reset_at)

        async def rollback(self) -> None:
            self.rollback_calls += 1
            await super().rollback()

    repo = _BusyRepo()
    service = ApiKeysService(repo)
    monkeypatch.setattr("app.db.sqlite_lock_retry.asyncio.sleep", _async_noop)
    created = await service.create_key(
        ApiKeyCreateData(
            name="busy-lazy-reset-retry-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=10_000),
            ],
        )
    )
    initial_commit_count = repo.commit_count

    limits = await repo.get_limits_by_key(created.id)
    limits[0].current_value = 0
    limits[0].reset_at = utcnow() - timedelta(days=8)

    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5")

    assert reservation is not None
    assert reservation.key_id == created.id
    assert repo.reset_limit_calls == 3
    assert repo.rollback_calls >= 2
    assert repo.commit_count == initial_commit_count + 1


@pytest.mark.asyncio
async def test_update_key_normalizes_timezone_aware_expiry_to_utc_naive() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(ApiKeyCreateData(name="update-expiry", allowed_models=None, expires_at=None))

    updated = await service.update_key(
        created.id,
        ApiKeyUpdateData(
            expires_at=datetime(2026, 4, 1, 5, 30, 0, tzinfo=timezone(timedelta(hours=-7))),
            expires_at_set=True,
        ),
    )
    assert updated.expires_at == datetime(2026, 4, 1, 12, 30, 0)

    stored = await repo.get_by_id(created.id)
    assert stored is not None
    assert stored.expires_at == datetime(2026, 4, 1, 12, 30, 0)


@pytest.mark.asyncio
async def test_update_key_limit_patch_preserves_matched_usage() -> None:
    class _ConcurrentUsageRepo(_FakeApiKeysRepository):
        def __init__(self) -> None:
            super().__init__()
            self.inject_after_read = False
            self.concurrent_reset_at = datetime(2026, 8, 22, 12, 0, 0)

        async def upsert_limits(
            self,
            key_id: str,
            limits: list[ApiKeyLimit],
            *,
            commit: bool = True,
            preserve_matched_usage: bool = False,
        ) -> list[ApiKeyLimit]:
            if self.inject_after_read:
                existing = self._limits[key_id][0]
                existing.current_value = 725
                existing.reset_at = self.concurrent_reset_at
            return await super().upsert_limits(
                key_id,
                limits,
                commit=commit,
                preserve_matched_usage=preserve_matched_usage,
            )

    repo = _ConcurrentUsageRepo()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="limit-preservation-key",
            allowed_models=None,
            expires_at=None,
            limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000)],
        )
    )
    limits = await repo.get_limits_by_key(created.id)
    limits[0].current_value = 275
    original_reset_at = limits[0].reset_at
    repo.inject_after_read = True

    await service.update_key(
        created.id,
        ApiKeyUpdateData(
            limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=2_000)],
            limits_set=True,
        ),
    )

    stored = await repo.get_limits_by_key(created.id)
    assert stored[0].max_value == 2_000
    assert stored[0].current_value == 725
    assert stored[0].reset_at == repo.concurrent_reset_at
    assert stored[0].reset_at != original_reset_at


@pytest.mark.asyncio
@pytest.mark.parametrize("lock_message", ["database is locked", "SQLITE_BUSY_SNAPSHOT"])
async def test_update_key_retries_after_sqlite_snapshot_conflict(lock_message: str) -> None:
    class _BusyPatchRepo(_FakeApiKeysRepository):
        fail_next_commit = False

        async def commit(self) -> None:
            if self.fail_next_commit:
                self.fail_next_commit = False
                raise OperationalError("UPDATE api_keys", {}, Exception(lock_message))
            await super().commit()

    repo = _BusyPatchRepo()
    service = ApiKeysService(repo)
    created = await service.create_key(ApiKeyCreateData(name="busy-key", allowed_models=None))
    repo.fail_next_commit = True

    updated = await service.update_key(
        created.id,
        ApiKeyUpdateData(name="retried-key", name_set=True),
    )

    assert updated.name == "retried-key"
    assert repo.commit_calls == 2
    assert repo.rollback_calls == 1


@pytest.mark.asyncio
async def test_update_key_does_not_retry_a_wrapper_without_driver_evidence() -> None:
    # The spec-governed PATCH retry (api-keys "API Key update") owes a retry to
    # "a transient SQLite lock or snapshot conflict". A wrapper with no driver
    # exception carries no such evidence: the only text left to match is the
    # rendered statement and its bound parameters, and matching those is exactly
    # the false positive the shared predicate exists to remove. So this must
    # propagate on the first attempt instead of spending the budget on it.
    class _OrigLessPatchRepo(_FakeApiKeysRepository):
        fail_commits = False
        failed_commits = 0

        async def commit(self) -> None:
            if self.fail_commits:
                self.failed_commits += 1
                raise OperationalError(
                    "UPDATE api_keys SET name = ?",
                    {"name": "database is locked"},
                    cast(BaseException, None),
                )
            await super().commit()

    repo = _OrigLessPatchRepo()
    service = ApiKeysService(repo)
    created = await service.create_key(ApiKeyCreateData(name="orig-less-key", allowed_models=None))
    repo.fail_commits = True

    with pytest.raises(OperationalError):
        await service.update_key(created.id, ApiKeyUpdateData(name="retried-key", name_set=True))

    # One attempt, not the four a classified lock failure would have spent.
    assert repo.failed_commits == 1
    assert repo.rollback_calls == 1


@pytest.mark.asyncio
async def test_update_key_limit_reset_still_clears_matched_usage() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="limit-reset-key",
            allowed_models=None,
            expires_at=None,
            limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000)],
        )
    )
    limits = await repo.get_limits_by_key(created.id)
    limits[0].current_value = 275

    await service.update_key(
        created.id,
        ApiKeyUpdateData(
            limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=2_000)],
            limits_set=True,
            reset_usage=True,
        ),
    )

    stored = await repo.get_limits_by_key(created.id)
    assert stored[0].max_value == 2_000
    assert stored[0].current_value == 0


@pytest.mark.asyncio
async def test_regenerate_key_rotates_hash_and_prefix() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(ApiKeyCreateData(name="regen-key", allowed_models=None, expires_at=None))

    row_before = await repo.get_by_id(created.id)
    assert row_before is not None
    old_hash = row_before.key_hash
    old_prefix = row_before.key_prefix

    regenerated = await service.regenerate_key(created.id)
    row_after = await repo.get_by_id(created.id)
    assert row_after is not None

    assert re.fullmatch(r"sk-clb-[0-9a-f]{48}", regenerated.key)
    assert row_after.key_hash != old_hash
    assert row_after.key_prefix != old_prefix


@pytest.mark.asyncio
async def test_record_usage_increments_matching_limits() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="usage-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000),
                LimitRuleInput(limit_type="input_tokens", limit_window="weekly", max_value=500_000),
                LimitRuleInput(limit_type="output_tokens", limit_window="weekly", max_value=500_000),
            ],
        )
    )

    await service.record_usage(
        created.id,
        model="test-model",
        input_tokens=100,
        output_tokens=50,
        cached_input_tokens=20,
    )

    limits = await repo.get_limits_by_key(created.id)
    total_limit = next(lim for lim in limits if lim.limit_type == LimitType.TOTAL_TOKENS)
    input_limit = next(lim for lim in limits if lim.limit_type == LimitType.INPUT_TOKENS)
    output_limit = next(lim for lim in limits if lim.limit_type == LimitType.OUTPUT_TOKENS)

    assert total_limit.current_value == 150  # input + output
    assert input_limit.current_value == 100
    assert output_limit.current_value == 50


@pytest.mark.asyncio
async def test_record_usage_model_filter_matching() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="model-filter-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000),
                LimitRuleInput(
                    limit_type="total_tokens", limit_window="weekly", max_value=500_000, model_filter="gpt-5.1"
                ),
            ],
        )
    )

    # Record usage for gpt-5.1 → both limits should increment
    await service.record_usage(
        created.id,
        model="gpt-5.1",
        input_tokens=100,
        output_tokens=50,
    )

    limits = await repo.get_limits_by_key(created.id)
    global_limit = next(lim for lim in limits if lim.model_filter is None)
    model_limit = next(lim for lim in limits if lim.model_filter == "gpt-5.1")
    assert global_limit.current_value == 150
    assert model_limit.current_value == 150

    # Record usage for different model → only global limit increments
    await service.record_usage(
        created.id,
        model="gpt-4o-mini",
        input_tokens=200,
        output_tokens=100,
    )

    limits = await repo.get_limits_by_key(created.id)
    global_limit = next(lim for lim in limits if lim.model_filter is None)
    model_limit = next(lim for lim in limits if lim.model_filter == "gpt-5.1")
    assert global_limit.current_value == 450  # 150 + 300
    assert model_limit.current_value == 150  # unchanged


@pytest.mark.asyncio
async def test_record_usage_cost_limit_uses_service_tier_pricing() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="priority-cost-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="cost_usd", limit_window="weekly", max_value=100_000_000),
            ],
        )
    )

    await service.record_usage(
        created.id,
        model="gpt-5.4",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        service_tier="priority",
    )

    limits = await repo.get_limits_by_key(created.id)
    cost_limit = next(lim for lim in limits if lim.limit_type == LimitType.COST_USD)
    assert cost_limit.current_value == 35_000_000


@pytest.mark.asyncio
async def test_record_usage_cost_limit_uses_legacy_gpt_5_priority_pricing() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="legacy-priority-cost-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="cost_usd", limit_window="weekly", max_value=100_000_000),
            ],
        )
    )

    await service.record_usage(
        created.id,
        model="gpt-5.1",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        service_tier="priority",
    )

    limits = await repo.get_limits_by_key(created.id)
    cost_limit = next(lim for lim in limits if lim.limit_type == LimitType.COST_USD)
    assert cost_limit.current_value == 22_500_000


@pytest.mark.asyncio
async def test_record_usage_cost_limit_uses_flex_service_tier_pricing() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="flex-cost-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="cost_usd", limit_window="weekly", max_value=100_000_000),
            ],
        )
    )

    await service.record_usage(
        created.id,
        model="gpt-5.4-mini",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        service_tier="flex",
    )

    limits = await repo.get_limits_by_key(created.id)
    cost_limit = next(lim for lim in limits if lim.limit_type == LimitType.COST_USD)
    assert cost_limit.current_value == 2_625_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "budget_tokens", "expected_reserved_microdollars", "expected_final_microdollars"),
    [
        ("gpt-5.6", 8_192, 286_720, 31_000_000),
        ("gpt-5.6-sol-snapshot", 8_192, 286_720, 31_000_000),
        ("gpt-5.6-terra-snapshot", 8_192, 114_688, 12_400_000),
        ("gpt-5.6-luna-snapshot", 8_192, 11_468, 1_240_000),
        ("gpt-6.2-astra-snapshot", 5_000, 240_000, 41_600_000),
        ("gpt-6.2-sol-2026-11-21", 5_000, 60_000, 10_400_000),
    ],
)
async def test_usage_reservation_uses_personality_pricing(
    model: str,
    budget_tokens: int,
    expected_reserved_microdollars: int,
    expected_final_microdollars: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exercise reservation/settlement against fixed rates, independent of daily catalog updates.
    monkeypatch.setattr(pricing_catalog, "_prices", dict(DEFAULT_PRICING_MODELS))
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name=f"{model}-cost-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="cost_usd", limit_window="weekly", max_value=100_000_000),
            ],
        )
    )

    reservation = await service.enforce_limits_for_request(
        created.id,
        request_model=model,
        request_usage_budget=ApiKeyRequestUsageBudget(input_tokens=budget_tokens, output_tokens=budget_tokens),
    )
    assert reservation is not None

    limits = await repo.get_limits_by_key(created.id)
    cost_limit = next(lim for lim in limits if lim.limit_type == LimitType.COST_USD)
    assert cost_limit.current_value == expected_reserved_microdollars

    await service.finalize_usage_reservation(
        reservation.reservation_id,
        model=model,
        input_tokens=200_000,
        output_tokens=1_000_000,
    )

    assert cost_limit.current_value == expected_final_microdollars


@pytest.mark.asyncio
async def test_release_usage_reservation_restores_reserved_counter() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="reservation-release-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=100),
            ],
        )
    )

    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
    assert reservation is not None
    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 100

    await service.release_usage_reservation(reservation.reservation_id)
    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 0


_ANCHORED_BUDGET = ApiKeyRequestUsageBudget(input_tokens=None, output_tokens=None)


@pytest.mark.asyncio
async def test_extend_usage_reservation_grows_items_to_the_new_budget_and_settles_from_them() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="extend-grows",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="input_tokens", limit_window="weekly", max_value=1_000_000),
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000),
            ],
        )
    )
    reservation = await service.enforce_limits_for_request(
        created.id,
        request_model="gpt-5.1",
        request_usage_budget=ApiKeyRequestUsageBudget(input_tokens=128, output_tokens=None),
    )
    assert reservation is not None

    await service.extend_usage_reservation(
        reservation.reservation_id,
        request_model="gpt-5.1",
        request_usage_budget=_ANCHORED_BUDGET,
    )

    by_type = {limit.limit_type: limit.current_value for limit in await repo.get_limits_by_key(created.id)}
    assert by_type == {LimitType.INPUT_TOKENS: 8_192, LimitType.TOTAL_TOKENS: 10_240}
    stored = await repo.get_usage_reservation(reservation.reservation_id)
    assert stored is not None
    assert sorted(item.reserved_delta for item in stored.items) == [8_192, 10_240]

    await service.finalize_usage_reservation(
        reservation.reservation_id,
        model="gpt-5.1",
        input_tokens=24,
        output_tokens=2,
    )

    by_type = {limit.limit_type: limit.current_value for limit in await repo.get_limits_by_key(created.id)}
    assert by_type == {LimitType.INPUT_TOKENS: 24, LimitType.TOTAL_TOKENS: 26}


@pytest.mark.asyncio
async def test_extend_usage_reservation_stays_within_the_remaining_room() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="extend-clamped",
            allowed_models=None,
            expires_at=None,
            limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=3_000)],
        )
    )
    reservation = await service.enforce_limits_for_request(
        created.id,
        request_model="gpt-5.1",
        request_usage_budget=ApiKeyRequestUsageBudget(input_tokens=128, output_tokens=None),
    )
    assert reservation is not None

    await service.extend_usage_reservation(
        reservation.reservation_id,
        request_model="gpt-5.1",
        request_usage_budget=_ANCHORED_BUDGET,
    )

    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 3_000
    stored = await repo.get_usage_reservation(reservation.reservation_id)
    assert stored is not None
    assert [item.reserved_delta for item in stored.items] == [3_000]

    await service.release_usage_reservation(reservation.reservation_id)
    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 0


@pytest.mark.asyncio
async def test_extend_usage_reservation_never_shrinks_or_touches_a_settled_reservation() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="extend-no-shrink",
            allowed_models=None,
            expires_at=None,
            limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000)],
        )
    )
    reservation = await service.enforce_limits_for_request(
        created.id,
        request_model="gpt-5.1",
        request_usage_budget=_ANCHORED_BUDGET,
    )
    assert reservation is not None

    await service.extend_usage_reservation(
        reservation.reservation_id,
        request_model="gpt-5.1",
        request_usage_budget=ApiKeyRequestUsageBudget(input_tokens=10, output_tokens=None),
    )
    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 10_240

    await service.release_usage_reservation(reservation.reservation_id)
    await service.extend_usage_reservation(
        reservation.reservation_id,
        request_model="gpt-5.1",
        request_usage_budget=_ANCHORED_BUDGET,
    )
    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 0
    stored = await repo.get_usage_reservation(reservation.reservation_id)
    assert stored is not None
    assert stored.status == "released"


@pytest.mark.asyncio
async def test_touch_usage_reservation_only_updates_reserved_reservation() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="reservation-touch-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=100),
            ],
        )
    )

    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
    assert reservation is not None

    assert await service.touch_usage_reservation(reservation.reservation_id) is True
    await service.release_usage_reservation(reservation.reservation_id)
    assert await service.touch_usage_reservation(reservation.reservation_id) is False
    assert repo.touched_reservations == [reservation.reservation_id]


@pytest.mark.asyncio
async def test_finalize_usage_reservation_is_idempotent() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="reservation-finalize-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=100),
            ],
        )
    )

    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
    assert reservation is not None
    await service.finalize_usage_reservation(
        reservation.reservation_id,
        model="gpt-5.1",
        input_tokens=10,
        output_tokens=5,
        cached_input_tokens=0,
    )
    await service.finalize_usage_reservation(
        reservation.reservation_id,
        model="gpt-5.1",
        input_tokens=10,
        output_tokens=5,
        cached_input_tokens=0,
    )

    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 15


@pytest.mark.asyncio
async def test_finalize_usage_reservation_records_last_used_in_coalescer() -> None:
    repo = _FakeApiKeysRepository()
    coalescer = ApiKeyLastUsedCoalescer()
    service = ApiKeysService(repo, last_used_coalescer=coalescer)
    created = await service.create_key(
        ApiKeyCreateData(
            name="reservation-last-used-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=100),
            ],
        )
    )
    initial_commit_count = repo.commit_count

    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
    assert reservation is not None
    assert repo.commit_count == initial_commit_count + 1

    await service.finalize_usage_reservation(
        reservation.reservation_id,
        model="gpt-5.1",
        input_tokens=10,
        output_tokens=5,
        cached_input_tokens=0,
    )

    stored = await repo.get_by_id(created.id)
    assert stored is not None
    # Write-behind: the settlement commit no longer carries the last_used_at
    # UPDATE; the touch is recorded in the coalescer for the periodic flush.
    assert stored.last_used_at is None
    pending = coalescer.pending_snapshot()
    assert set(pending) == {created.id}
    assert pending[created.id] <= utcnow()
    assert repo.commit_count == initial_commit_count + 2


@pytest.mark.asyncio
async def test_finalize_usage_reservation_retries_sqlite_busy_settlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BusyRepo(_FakeApiKeysRepository):
        def __init__(self) -> None:
            super().__init__()
            self.get_usage_reservation_calls = 0

        async def get_usage_reservation(self, reservation_id: str) -> UsageReservationData | None:
            self.get_usage_reservation_calls += 1
            if self.get_usage_reservation_calls < 3:
                raise OperationalError("settle usage reservation", {}, Exception("database is locked"))
            return await super().get_usage_reservation(reservation_id)

    repo = _BusyRepo()
    service = ApiKeysService(repo)
    monkeypatch.setattr("app.db.sqlite_lock_retry.asyncio.sleep", _async_noop)
    created = await service.create_key(
        ApiKeyCreateData(
            name="reservation-finalize-busy-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=100),
            ],
        )
    )
    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
    assert reservation is not None

    await service.finalize_usage_reservation(
        reservation.reservation_id,
        model="gpt-5.1",
        input_tokens=10,
        output_tokens=5,
        cached_input_tokens=0,
    )

    stored = await repo.get_usage_reservation(reservation.reservation_id)
    limits = await repo.get_limits_by_key(created.id)
    assert stored is not None
    assert stored.status == "finalized"
    assert limits[0].current_value == 15
    assert repo.get_usage_reservation_calls == 4
    assert repo.rollback_calls >= 2


@pytest.mark.asyncio
async def test_release_usage_reservation_retries_sqlite_busy_settlement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BusyRepo(_FakeApiKeysRepository):
        def __init__(self) -> None:
            super().__init__()
            self.get_usage_reservation_calls = 0

        async def get_usage_reservation(self, reservation_id: str) -> UsageReservationData | None:
            self.get_usage_reservation_calls += 1
            if self.get_usage_reservation_calls < 3:
                raise OperationalError("release usage reservation", {}, Exception("database is locked"))
            return await super().get_usage_reservation(reservation_id)

    repo = _BusyRepo()
    service = ApiKeysService(repo)
    monkeypatch.setattr("app.db.sqlite_lock_retry.asyncio.sleep", _async_noop)
    created = await service.create_key(
        ApiKeyCreateData(
            name="reservation-release-busy-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=100),
            ],
        )
    )
    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
    assert reservation is not None

    await service.release_usage_reservation(reservation.reservation_id)

    stored = await repo.get_usage_reservation(reservation.reservation_id)
    limits = await repo.get_limits_by_key(created.id)
    assert stored is not None
    assert stored.status == "released"
    assert limits[0].current_value == 0
    assert repo.get_usage_reservation_calls == 4
    assert repo.rollback_calls >= 2


@pytest.mark.asyncio
async def test_fail_usage_reservation_preserves_failed_request_record() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="reservation-fail-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=100),
            ],
        )
    )

    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
    assert reservation is not None
    await service.fail_usage_reservation(
        reservation.reservation_id,
        model="gpt-5.1",
        input_tokens=None,
        output_tokens=None,
        cached_input_tokens=None,
    )

    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 0
    stored = await repo.get_usage_reservation(reservation.reservation_id)
    assert stored is not None
    assert stored.status == "failed"


@pytest.mark.asyncio
async def test_release_after_finalize_is_noop() -> None:
    """Finalize 후 release 호출 시 quota 이중 반영 없음 (멱등성)."""
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="finalize-then-release-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=100),
            ],
        )
    )

    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
    assert reservation is not None
    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 100  # reserved

    await service.finalize_usage_reservation(
        reservation.reservation_id,
        model="gpt-5.1",
        input_tokens=10,
        output_tokens=5,
        cached_input_tokens=0,
    )

    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 15  # finalized: 100 -> 15

    # Release after finalize should be no-op
    await service.release_usage_reservation(reservation.reservation_id)

    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 15  # unchanged


@pytest.mark.asyncio
async def test_finalize_after_release_is_noop() -> None:
    """Release 후 finalize 호출 시 quota 반영 없음 (멱등성)."""
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="release-then-finalize-key",
            allowed_models=None,
            expires_at=None,
            limits=[
                LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=100),
            ],
        )
    )

    reservation = await service.enforce_limits_for_request(created.id, request_model="gpt-5.1")
    assert reservation is not None

    await service.release_usage_reservation(reservation.reservation_id)

    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 0  # released: 100 -> 0

    # Finalize after release should be no-op
    await service.finalize_usage_reservation(
        reservation.reservation_id,
        model="gpt-5.1",
        input_tokens=10,
        output_tokens=5,
        cached_input_tokens=0,
    )

    limits = await repo.get_limits_by_key(created.id)
    assert limits[0].current_value == 0  # unchanged


def test_build_api_key_trends_includes_partial_boundary_hours() -> None:
    since = datetime(2026, 3, 23, 10, 37, 0)
    until = datetime(2026, 3, 30, 10, 37, 0)
    oldest_bucket = datetime(2026, 3, 23, 10, 0, 0, tzinfo=timezone.utc)
    newest_bucket = datetime(2026, 3, 30, 10, 0, 0, tzinfo=timezone.utc)

    trends = _build_api_key_trends(
        "key-123",
        [
            ApiKeyTrendBucket(bucket_epoch=int(oldest_bucket.timestamp()), total_tokens=5, total_cost_usd=0.1),
            ApiKeyTrendBucket(bucket_epoch=int(newest_bucket.timestamp()), total_tokens=7, total_cost_usd=0.2),
        ],
        since,
        until,
        bucket_seconds=3600,
    )

    assert len(trends.cost) == 169
    assert len(trends.tokens) == 169
    assert trends.cost[0].t == oldest_bucket
    assert trends.cost[-1].t == newest_bucket
    assert sum(point.v for point in trends.tokens) == pytest.approx(12.0)
    assert sum(point.v for point in trends.cost) == pytest.approx(0.3)


def test_build_api_key_trends_keeps_aligned_windows_at_168_buckets() -> None:
    since = datetime(2026, 3, 23, 11, 0, 0)
    until = datetime(2026, 3, 30, 11, 0, 0)
    oldest_bucket = datetime(2026, 3, 23, 11, 0, 0, tzinfo=timezone.utc)
    newest_bucket = datetime(2026, 3, 30, 10, 0, 0, tzinfo=timezone.utc)

    trends = _build_api_key_trends(
        "key-123",
        [
            ApiKeyTrendBucket(bucket_epoch=int(oldest_bucket.timestamp()), total_tokens=5, total_cost_usd=0.1),
            ApiKeyTrendBucket(bucket_epoch=int(newest_bucket.timestamp()), total_tokens=7, total_cost_usd=0.2),
        ],
        since,
        until,
        bucket_seconds=3600,
    )

    assert len(trends.cost) == 168
    assert len(trends.tokens) == 168
    assert trends.cost[0].t == oldest_bucket
    assert trends.cost[-1].t == newest_bucket
    assert sum(point.v for point in trends.tokens) == pytest.approx(12.0)
    assert sum(point.v for point in trends.cost) == pytest.approx(0.3)


class TestNormalizeUsageSections:
    def test_none_returns_default(self) -> None:
        assert _normalize_usage_sections(None) == "upstream_limits,account_pool_usage"

    def test_empty_string_returns_empty(self) -> None:
        assert _normalize_usage_sections("") == ""

    def test_whitespace_only_returns_empty(self) -> None:
        assert _normalize_usage_sections("  ") == ""

    def test_single_valid_section(self) -> None:
        assert _normalize_usage_sections("upstream_limits") == "upstream_limits"

    def test_both_sections(self) -> None:
        result = _normalize_usage_sections("upstream_limits,account_pool_usage")
        sections = set(result.split(","))
        assert sections == {"upstream_limits", "account_pool_usage"}

    def test_spaces_around_commas(self) -> None:
        result = _normalize_usage_sections(" upstream_limits , account_pool_usage ")
        sections = set(result.split(","))
        assert sections == {"upstream_limits", "account_pool_usage"}

    def test_dedupes_sections_preserving_order(self) -> None:
        result = _normalize_usage_sections("account_pool_usage,upstream_limits,account_pool_usage")
        assert result == "account_pool_usage,upstream_limits"

    def test_rejects_invalid_section(self) -> None:
        with pytest.raises(ApiKeyValidationError, match="Invalid usage sections"):
            _normalize_usage_sections("upstream_limits,invalid_section")

    def test_rejects_completely_invalid(self) -> None:
        with pytest.raises(ApiKeyValidationError, match="Invalid usage sections"):
            _normalize_usage_sections("garbage")


async def test_create_key_stores_usage_sections() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="my-key",
            allowed_models=None,
            usage_sections="upstream_limits",
        )
    )
    assert created.usage_sections == "upstream_limits"


async def test_create_key_stores_empty_usage_sections() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="my-key",
            allowed_models=None,
            usage_sections="",
        )
    )
    assert created.usage_sections == ""
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    created = await service.create_key(
        ApiKeyCreateData(
            name="my-key",
            allowed_models=None,
        )
    )
    assert created.usage_sections == "upstream_limits,account_pool_usage"


async def test_update_key_usage_sections() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    now = utcnow()
    repo.rows["key-1"] = ApiKey(
        id="key-1",
        name="test",
        key_hash="abc",
        key_prefix="sk-",
        allowed_models=None,
        apply_to_codex_model=False,
        account_assignment_scope_enabled=False,
        usage_sections="upstream_limits,account_pool_usage",
        expires_at=None,
        is_active=True,
        created_at=now,
        last_used_at=None,
    )
    updated = await service.update_key(
        "key-1",
        ApiKeyUpdateData(
            usage_sections="account_pool_usage",
            usage_sections_set=True,
        ),
    )
    assert updated.usage_sections == "account_pool_usage"


async def test_create_key_rejects_invalid_usage_sections() -> None:
    repo = _FakeApiKeysRepository()
    service = ApiKeysService(repo)
    with pytest.raises(ApiKeyValidationError, match="Invalid usage sections"):
        await service.create_key(
            ApiKeyCreateData(
                name="my-key",
                allowed_models=None,
                usage_sections="bad_section",
            )
        )


class _NamedDriverLockError(sqlite3.OperationalError):
    """The driver-raised shape: ``sqlite3`` sets ``sqlite_errorname`` itself."""

    def __init__(self, error_name: str) -> None:
        super().__init__("database is locked")
        self.sqlite_errorname = error_name


@pytest.mark.asyncio
async def test_update_key_retry_names_the_lock_mechanism(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # ``database is locked`` is emitted both for an instant
    # SQLITE_BUSY_SNAPSHOT (retrying is the whole fix) and for a SQLITE_BUSY
    # returned only after the full busy timeout (a foreign writer held the
    # slot, so the retry budget is beside the point). The retry decision must
    # record which one it saw or the next production hit is unclassifiable.
    class _BusyPatchRepo(_FakeApiKeysRepository):
        fail_next_commit = False

        async def commit(self) -> None:
            if self.fail_next_commit:
                self.fail_next_commit = False
                raise OperationalError("UPDATE api_keys", {}, _NamedDriverLockError("SQLITE_BUSY_SNAPSHOT"))
            await super().commit()

    repo = _BusyPatchRepo()
    service = ApiKeysService(repo)
    monkeypatch.setattr("app.db.sqlite_lock_retry.asyncio.sleep", _async_noop)
    created = await service.create_key(ApiKeyCreateData(name="busy-key", allowed_models=None))
    repo.fail_next_commit = True

    with caplog.at_level(logging.DEBUG, logger="app.db.sqlite_lock_retry"):
        updated = await service.update_key(created.id, ApiKeyUpdateData(name="retried-key", name_set=True))

    assert updated.name == "retried-key"
    assert any(
        "what=update_key" in record.getMessage() and "sqlite_errorname=SQLITE_BUSY_SNAPSHOT" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_touch_usage_reservation_reports_the_exhausted_lock_budget(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Control flow is unchanged: a lock that outlives the budget still
    # propagates to the caller. What is new is that the give-up says which
    # mechanism it was.
    class _AlwaysBusyRepo(_FakeApiKeysRepository):
        async def touch_usage_reservation(self, reservation_id: str) -> bool:
            raise OperationalError("touch reservation", {}, _NamedDriverLockError("SQLITE_BUSY"))

    repo = _AlwaysBusyRepo()
    service = ApiKeysService(repo)
    monkeypatch.setattr("app.db.sqlite_lock_retry.asyncio.sleep", _async_noop)

    with caplog.at_level(logging.DEBUG, logger="app.db.sqlite_lock_retry"):
        with pytest.raises(OperationalError):
            await service.touch_usage_reservation("reservation-1")

    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert any(
        "budget exhausted" in message
        and "what=touch_usage_reservation" in message
        and "sqlite_errorname=SQLITE_BUSY" in message
        for message in warnings
    )
