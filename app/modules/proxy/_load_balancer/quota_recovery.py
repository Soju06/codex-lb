from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import timezone
from typing import cast

from app.core import usage as usage_core
from app.core.balancer import AccountState
from app.db.models import Account, AccountStatus, AdditionalUsageHistory, UsageHistory
from app.db.snapshot import clone_row
from app.modules.proxy._load_balancer.quota_selection import usage_entry_is_recent_enough
from app.modules.proxy._load_balancer.types import RuntimeState
from app.modules.usage.additional_quota_keys import canonicalize_additional_quota_key
from app.modules.usage.mappers import usage_history_to_window_row

STANDARD_QUOTA_POOL = "standard"
_UNSET = object()


def quota_pool_for_limit_name(limit_name: str | None) -> str:
    if not limit_name:
        return STANDARD_QUOTA_POOL
    canonical = canonicalize_additional_quota_key(quota_key=limit_name, limit_name=limit_name)
    return f"additional:{canonical or limit_name}"


def quota_pool_for_entry(entry: UsageHistory | AdditionalUsageHistory | None) -> str | None:
    if entry is None:
        return None
    if isinstance(entry, UsageHistory):
        return STANDARD_QUOTA_POOL
    canonical = canonicalize_additional_quota_key(
        quota_key=getattr(entry, "quota_key", None),
        limit_name=getattr(entry, "limit_name", None),
        metered_feature=getattr(entry, "metered_feature", None),
    )
    return f"additional:{canonical or ''}"


def runtime_hold_pool(runtime: RuntimeState) -> str | None:
    if runtime.quota_hold_pool is not None:
        return runtime.quota_hold_pool
    if runtime.blocked_at is not None:
        return STANDARD_QUOTA_POOL
    return None


def _runtime_quota_recovered(
    account: Account,
    runtime: RuntimeState,
    entries: tuple[UsageHistory | AdditionalUsageHistory | None, ...],
    *,
    now: float,
) -> bool:
    if account.status != AccountStatus.ACTIVE or account.blocked_at is not None or runtime.blocked_at is None:
        return False
    hold_pool = runtime_hold_pool(runtime)
    if hold_pool is None:
        return False
    observed_after = max(
        runtime.blocked_at,
        runtime.last_error_at or 0,
    )
    measured = [entry for entry in entries if entry is not None]
    if not measured or any(entry.recorded_at is None for entry in measured):
        return False
    # An atomic snapshot stamps its windows together. A nearby timestamp does
    # not make a retained row part of the newest snapshot.
    newest = max(entry.recorded_at for entry in measured)
    measured = [entry for entry in measured if entry.recorded_at == newest]
    if not any(entry.reset_at is not None and entry.reset_at > now for entry in measured):
        return False
    return all(
        quota_pool_for_entry(entry) == hold_pool
        and entry.used_percent is not None
        and 0 <= entry.used_percent < 100
        and (entry.reset_at is None or entry.reset_at > now)
        and entry.recorded_at is not None
        and entry.recorded_at.replace(tzinfo=timezone.utc).timestamp() > observed_after
        and usage_entry_is_recent_enough(entry.recorded_at, now=now)
        for entry in measured
    )


def recovered_runtime_holds(
    account: Account,
    runtime: RuntimeState,
    primary: UsageHistory | AdditionalUsageHistory | None,
    primary_window_minutes: int | None,
    secondary: UsageHistory | AdditionalUsageHistory | None,
    *,
    latest_secondary: UsageHistory | AdditionalUsageHistory | None | object = _UNSET,
    now: float,
) -> tuple[float | None, float | None, float | None]:
    """Retire proven old quota holds without replacing leases or non-quota errors."""
    # Evaluate recovery against the newest committed standard snapshot rather than
    # a monthly projection that may lack a reset deadline or hide an exhausted
    # weekly window; keep weekly-primary remapping intact.
    if latest_secondary is not _UNSET:
        secondary = (
            primary if secondary is primary else cast("UsageHistory | AdditionalUsageHistory | None", latest_secondary)
        )
    # A missing duration is not an absent primary window. The caller already
    # remaps weekly-primary rows into secondary; do not count that row twice.
    if primary is secondary or usage_core.capacity_for_plan(account.plan_type, "primary") == 0.0:
        primary = None
    if not _runtime_quota_recovered(account, runtime, (primary, secondary), now=now):
        return runtime.reset_at, runtime.blocked_at, runtime.cooldown_until
    runtime.blocked_at = None
    runtime.reset_at = None
    runtime.cooldown_until = None
    runtime.quota_hold_pool = None
    if runtime.quota_error_count:
        runtime.error_count = max(0, runtime.error_count - runtime.quota_error_count)
        runtime.last_error_at = runtime.last_non_quota_error_at if runtime.error_count else None
        runtime.quota_error_count = 0
    runtime.version += 1
    runtime.health_version += 1
    return None, None, None


def effective_runtime_holds_for_entries(
    runtime: RuntimeState,
    entries: tuple[UsageHistory | AdditionalUsageHistory | None, ...],
    holds: tuple[float | None, float | None, float | None],
) -> tuple[float | None, float | None, float | None]:
    """Hide additional-pool runtime holds when evaluating another quota pool."""
    hold_pool = runtime_hold_pool(runtime)
    if hold_pool is None or hold_pool == STANDARD_QUOTA_POOL:
        return holds
    entry_pools = {pool for entry in entries if (pool := quota_pool_for_entry(entry)) is not None}
    if entry_pools == {hold_pool}:
        return holds
    return None, None, None


def recovered_runtime_holds_for_entries(
    account: Account,
    runtime: RuntimeState,
    primary: UsageHistory | AdditionalUsageHistory | None,
    primary_window_minutes: int | None,
    secondary: UsageHistory | AdditionalUsageHistory | None,
    *,
    latest_secondary: UsageHistory | AdditionalUsageHistory | None | object = _UNSET,
    now: float,
) -> tuple[float | None, float | None, float | None]:
    holds = recovered_runtime_holds(
        account,
        runtime,
        primary,
        primary_window_minutes,
        secondary,
        latest_secondary=latest_secondary,
        now=now,
    )
    return effective_runtime_holds_for_entries(runtime, (primary, secondary), holds)


def sync_runtime_hold_state(
    runtime: RuntimeState,
    state: AccountState,
    *,
    account: Account | None = None,
    selected_at: float | None = None,
    quota_hold_pool: str | None = None,
    now: float | None = None,
) -> bool:
    hold_pool = runtime_hold_pool(runtime)
    live_cooldown_active = (
        quota_hold_pool is None
        and runtime.blocked_at is not None
        and state.blocked_at is None
        and state.cooldown_until is not None
        and (now is None or state.cooldown_until > now)
        and (account is None or account.blocked_at is None)
        and state.status == AccountStatus.ACTIVE
        and (account is None or account.status == AccountStatus.ACTIVE)
    )
    preserve_hold = (
        quota_hold_pool is None
        and state.status
        not in (
            AccountStatus.DEACTIVATED,
            AccountStatus.REAUTH_REQUIRED,
        )
        and (
            live_cooldown_active
            or (state.ignore_standard_quota and hold_pool == STANDARD_QUOTA_POOL)
            or (not state.ignore_standard_quota and hold_pool is not None and hold_pool != STANDARD_QUOTA_POOL)
        )
    )

    dirty = False
    if not preserve_hold:
        sync_quota_error_history(runtime, state)
        if runtime.reset_at != state.reset_at:
            runtime.reset_at = state.reset_at
            dirty = True
        if runtime.cooldown_until != state.cooldown_until:
            runtime.cooldown_until = state.cooldown_until
            dirty = True
        if runtime.blocked_at != state.blocked_at:
            runtime.blocked_at = state.blocked_at
            dirty = True
        if state.blocked_at is None:
            runtime.quota_hold_pool = None
        elif quota_hold_pool is not None:
            runtime.quota_hold_pool = quota_hold_pool
        elif runtime.quota_hold_pool is None:
            runtime.quota_hold_pool = STANDARD_QUOTA_POOL
        if runtime.last_error_at != state.last_error_at:
            runtime.last_error_at = state.last_error_at
            dirty = True
        if runtime.error_count != state.error_count:
            runtime.error_count = state.error_count
            dirty = True
        if account is not None and (
            account.status != state.status or account.deactivation_reason != state.deactivation_reason
        ):
            dirty = True
    health_dirty = dirty
    if selected_at is not None:
        runtime.last_selected_at = selected_at
        dirty = True
    if dirty:
        runtime.version += 1
    if health_dirty:
        runtime.health_version += 1
    return dirty


def record_non_quota_error(runtime: RuntimeState, state: AccountState, minimum: int) -> None:
    runtime.last_non_quota_error_at = state.last_error_at
    runtime.quota_error_count = min(runtime.quota_error_count, max(0, state.error_count - minimum))


def preserve_non_quota_error(runtime: RuntimeState, state: AccountState) -> None:
    if state.error_count > runtime.quota_error_count and runtime.last_non_quota_error_at is None:
        runtime.last_non_quota_error_at = state.last_error_at


def clear_quota_error_history(runtime: RuntimeState) -> None:
    runtime.quota_error_count = 0
    runtime.last_non_quota_error_at = None


def sync_quota_error_history(
    runtime: RuntimeState,
    state: AccountState,
    *,
    preserve_block_marker: bool = False,
) -> None:
    if state.error_count == 0:
        clear_quota_error_history(runtime)
    elif not preserve_block_marker and runtime.blocked_at is not None and state.blocked_at is None:
        runtime.quota_error_count = 0


def clear_error_history(runtime: RuntimeState, *, bump_versions: bool = False) -> None:
    runtime.error_count = 0
    runtime.last_error_at = None
    clear_quota_error_history(runtime)
    if bump_versions:
        runtime.version += 1
        runtime.health_version += 1


def clone_usage_map(
    rows: Mapping[str, UsageHistory] | None,
    *,
    account_ids: frozenset[str] | None = None,
) -> dict[str, UsageHistory] | None:
    if rows is None:
        return None
    if account_ids is None:
        return {account_id: clone_row(entry) for account_id, entry in rows.items()}
    if not account_ids:
        return None
    return {account_id: clone_row(entry) for account_id, entry in rows.items() if account_id in account_ids}


def resolve_recovery_inputs(
    account: Account,
    primary: UsageHistory | AdditionalUsageHistory | None,
    effective_secondary: UsageHistory | AdditionalUsageHistory | None,
    latest_secondary: UsageHistory | AdditionalUsageHistory | None | object,
    recovery_primary: UsageHistory | None | object,
    recovery_secondary: UsageHistory | None | object,
    *,
    runtime: RuntimeState | None = None,
) -> tuple[
    UsageHistory | AdditionalUsageHistory | None,
    UsageHistory | AdditionalUsageHistory | None,
    UsageHistory | AdditionalUsageHistory | None | object,
]:
    if (recovery_primary is _UNSET and recovery_secondary is _UNSET) or (
        runtime is not None and runtime_hold_pool(runtime) != STANDARD_QUOTA_POOL
    ):
        return primary, effective_secondary, latest_secondary
    rec_raw_pri = None if recovery_primary is _UNSET else cast("UsageHistory | None", recovery_primary)
    rec_sec = None if recovery_secondary is _UNSET else cast("UsageHistory | None", recovery_secondary)
    rec_pri = usage_core.current_primary_usage(rec_raw_pri, rec_sec)
    rec_eff_sec: UsageHistory | None = rec_sec
    if (
        rec_eff_sec is not None
        and rec_eff_sec.window == "monthly"
        and rec_eff_sec.used_percent is None
        and usage_core.capacity_for_plan(account.plan_type, "monthly") is None
    ):
        rec_eff_sec = None
    pri_row = usage_history_to_window_row(rec_pri) if rec_pri is not None else None
    sec_row = usage_history_to_window_row(rec_sec) if rec_sec is not None else None
    if pri_row is not None and usage_core.should_use_weekly_primary(pri_row, sec_row):
        rec_eff_sec = rec_pri
    return rec_pri, rec_eff_sec, rec_sec


def should_preserve_runtime_block_marker(account: Account, state: AccountState, *, now: float) -> bool:
    return (
        state.blocked_at is None
        and state.status == AccountStatus.ACTIVE
        and account.status == AccountStatus.ACTIVE
        and account.blocked_at is None
        and state.cooldown_until is not None
        and state.cooldown_until > now
    )


def standard_quota_status_from_account(
    account: Account,
    *,
    now: float,
    primary_entry: UsageHistory | None,
    secondary_entry: UsageHistory | None,
    monthly_entry: UsageHistory | None = None,
    runtime: RuntimeState | None = None,
) -> AccountStatus:
    """Project the same persisted quota/cooldown eligibility used by routing."""
    from app.modules.proxy.load_balancer import _select_long_window_entry, _state_from_account

    state = _state_from_account(
        account=account,
        primary_entry=primary_entry,
        secondary_entry=_select_long_window_entry(
            account=account,
            secondary_entry=secondary_entry,
            monthly_entry=monthly_entry,
        ),
        latest_secondary_entry=secondary_entry,
        runtime=replace(runtime) if runtime is not None else RuntimeState(),
        now=now,
    )
    if (
        state.status == AccountStatus.ACTIVE
        and runtime is not None
        and runtime.blocked_at is not None
        and state.cooldown_until is not None
        and state.cooldown_until > now
    ):
        return AccountStatus.RATE_LIMITED
    return state.status


def is_cooldown_ready(
    account_status: AccountStatus,
    *,
    effective_blocked_at: float | None,
    runtime_blocked_at: float | None,
    runtime_cooldown_until: float | None,
    now: float,
    quota_exceeded_cooldown_seconds: float,
) -> bool:
    if account_status == AccountStatus.QUOTA_EXCEEDED:
        return effective_blocked_at is not None and now >= effective_blocked_at + quota_exceeded_cooldown_seconds
    return (
        runtime_cooldown_until is not None
        and runtime_cooldown_until <= now
        and runtime_blocked_at is not None
        and effective_blocked_at is not None
        and runtime_blocked_at >= effective_blocked_at
    )
