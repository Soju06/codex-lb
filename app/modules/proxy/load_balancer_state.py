from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Iterable

from app.core import usage as usage_core
from app.core.balancer import (
    HEALTH_TIER_DRAINING,
    HEALTH_TIER_HEALTHY,
    ROUTING_POLICY_BURN_FIRST,
    AccountState,
    evaluate_health_tier,
)
from app.core.config.settings import get_settings
from app.core.providers import OPENAI_PROVIDER_NAME, normalize_provider_name
from app.core.usage.quota import _has_usable_credits, apply_usage_quota
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, AdditionalUsageHistory, UsageHistory
from app.modules.proxy.account_warmup import candidates
from app.modules.proxy.anthropic_rate_limits import (
    KIMI_MONTHLY_LIMIT_REASON,
    bounded_retry_at,
    kimi_monthly_selection_state,
)
from app.modules.proxy.caller_policy import CallerSelectionPolicy
from app.modules.proxy.load_balancer_policy import (
    _ROUTING_POLICY_NORMAL,
    _normalize_account_routing_policy,
    _usage_refresh_interval_seconds,
)
from app.modules.proxy.reserve_floor import floor_block
from app.modules.proxy.runtime_state import RuntimeState
from app.modules.proxy.usage_credit_snapshot import extract_credit_status
from app.modules.usage.mappers import usage_history_to_window_row

_UsageWindowEntry = UsageHistory | AdditionalUsageHistory


def _build_states(
    *,
    accounts: Iterable[Account],
    latest_primary: Mapping[str, UsageHistory | AdditionalUsageHistory],
    latest_secondary: Mapping[str, UsageHistory | AdditionalUsageHistory],
    latest_monthly: Mapping[str, UsageHistory],
    runtime: dict[str, RuntimeState],
    routing_policy_override: str | None = None,
    ignore_standard_quota_account_ids: frozenset[str] = frozenset(),
    ignore_primary_quota_account_ids: frozenset[str] = frozenset(),
    burn_first_account_ids: frozenset[str] = frozenset(),
    sticky_key: str | None = None,
    caller_policy: CallerSelectionPolicy | None = None,
) -> tuple[list[AccountState], dict[str, Account]]:
    states: list[AccountState] = []
    account_map: dict[str, Account] = {}
    for account in candidates(accounts, sticky_key):
        secondary_entry: UsageHistory | AdditionalUsageHistory | None = latest_secondary.get(account.id)
        if account.id not in ignore_standard_quota_account_ids:
            secondary_entry = _select_long_window_entry(
                account=account,
                monthly_entry=latest_monthly.get(account.id),
                secondary_entry=secondary_entry,
            )
        state = _state_from_account(
            account=account,
            primary_entry=latest_primary.get(account.id),
            secondary_entry=secondary_entry,
            runtime=runtime.setdefault(account.id, RuntimeState()),
            ignore_primary_quota=account.id in ignore_primary_quota_account_ids,
        )
        if routing_policy_override is not None and account.id in ignore_standard_quota_account_ids:
            state.routing_policy = routing_policy_override
        if account.id in burn_first_account_ids and state.routing_policy == _ROUTING_POLICY_NORMAL:
            state.routing_policy = ROUTING_POLICY_BURN_FIRST
        state.ignore_standard_quota = account.id in ignore_standard_quota_account_ids
        if caller_policy is None or not caller_policy.owner_traffic:
            block = floor_block(account.id, (latest_primary.get(account.id), secondary_entry))
            if block is not None:
                state.reserve_floor_blocked = True
                state.reserve_floor_until = block.until
        states.append(state)
        account_map[account.id] = account
    return states, account_map


def _state_from_account(
    *,
    account: Account,
    primary_entry: UsageHistory | AdditionalUsageHistory | None,
    secondary_entry: UsageHistory | AdditionalUsageHistory | None,
    runtime: RuntimeState,
    ignore_primary_quota: bool = False,
) -> AccountState:
    routing_policy = _normalize_account_routing_policy(getattr(account, "routing_policy", None))
    primary_used = primary_entry.used_percent if primary_entry else None
    primary_reset = primary_entry.reset_at if primary_entry else None
    primary_window_minutes = primary_entry.window_minutes if primary_entry else None
    effective_secondary_entry = secondary_entry
    if (
        effective_secondary_entry is not None
        and effective_secondary_entry.window == "monthly"
        and usage_core.capacity_for_plan(account.plan_type, "monthly") is None
    ):
        effective_secondary_entry = None
    primary_row = usage_history_to_window_row(primary_entry) if primary_entry is not None else None
    secondary_row = usage_history_to_window_row(secondary_entry) if secondary_entry is not None else None
    if primary_row is not None and usage_core.should_use_weekly_primary(primary_row, secondary_row):
        effective_secondary_entry = primary_entry
        primary_used = None
        primary_reset = None
        primary_window_minutes = None
    secondary_used = effective_secondary_entry.used_percent if effective_secondary_entry else None
    secondary_reset = effective_secondary_entry.reset_at if effective_secondary_entry else None
    raw_credits_has, raw_credits_unlimited, raw_credits_balance = extract_credit_status(
        primary_entry,
        effective_secondary_entry,
        secondary_entry,
    )
    route_openai_credits = bool(getattr(get_settings(), "openai_route_to_credits", False))
    openai_account = normalize_provider_name(account.provider) == OPENAI_PROVIDER_NAME
    now_epoch = int(time.time())
    if primary_used is not None and primary_used >= 100.0:
        if primary_reset is not None and primary_reset <= now_epoch:
            primary_used = 0.0
            primary_reset = None
    if secondary_used is not None and secondary_used >= 100.0:
        if secondary_reset is not None and secondary_reset <= now_epoch:
            secondary_used = 0.0
            secondary_reset = None
    primary_quota_bypassed = (
        ignore_primary_quota
        and primary_used is not None
        and primary_used >= 100.0
        and primary_reset is not None
        and primary_reset > now_epoch
    )
    if primary_quota_bypassed:
        primary_used = None
        primary_reset = None
        primary_window_minutes = None
    ignore_zero_capacity_primary_runtime_reset = False
    status_seed = AccountStatus.ACTIVE if account.status == AccountStatus.EXCHANGE_UNCERTAIN else account.status
    if primary_quota_bypassed and account.status == AccountStatus.RATE_LIMITED:
        status_seed = AccountStatus.ACTIVE
    long_window_quota_available = (
        effective_secondary_entry is not None
        and _usage_entry_is_recent_enough(effective_secondary_entry.recorded_at)
        and effective_secondary_entry.used_percent is not None
        and float(effective_secondary_entry.used_percent) < 100.0
    )
    if usage_core.capacity_for_plan(account.plan_type, "primary") == 0.0 and (
        account.status != AccountStatus.RATE_LIMITED
        or (
            primary_window_minutes is not None
            and not usage_core.is_primary_window_minutes(primary_window_minutes)
            and long_window_quota_available
        )
        or (primary_entry is None and long_window_quota_available)
    ):
        primary_used = None
        primary_reset = None
        primary_window_minutes = None
        ignore_zero_capacity_primary_runtime_reset = account.status == AccountStatus.RATE_LIMITED
        if account.status == AccountStatus.RATE_LIMITED:
            status_seed = AccountStatus.ACTIVE
    ignore_primary_status_reset = primary_quota_bypassed and account.status == AccountStatus.RATE_LIMITED
    effective_runtime_reset = None
    if account.status != AccountStatus.ACTIVE:
        effective_runtime_reset = (
            None if ignore_zero_capacity_primary_runtime_reset or ignore_primary_status_reset else account.reset_at
        ) or runtime.reset_at
    effective_blocked_at = float(account.blocked_at) if account.blocked_at is not None else runtime.blocked_at
    if ignore_zero_capacity_primary_runtime_reset and effective_blocked_at is not None:
        marker_reset = account.reset_at or runtime.reset_at
        if bounded_retry_at(marker_reset, effective_blocked_at) > time.time():
            status_seed = account.status
            effective_runtime_reset = marker_reset
    kimi_monthly_block = account.provider == "kimi" and account.deactivation_reason == KIMI_MONTHLY_LIMIT_REASON
    effective_cooldown_until = runtime.cooldown_until
    if not kimi_monthly_block and account.provider != "gemini" and effective_blocked_at is not None:
        if status_seed in (AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED):
            effective_runtime_reset = bounded_retry_at(effective_runtime_reset, effective_blocked_at)
        if effective_cooldown_until is not None:
            effective_cooldown_until = bounded_retry_at(effective_cooldown_until, effective_blocked_at)
    if kimi_monthly_block:
        status_seed, effective_runtime_reset, effective_cooldown_until = kimi_monthly_selection_state(
            account, secondary_entry, runtime.reset_at, effective_cooldown_until
        )
    status = status_seed
    reset_at = effective_runtime_reset
    used_percent = primary_used
    if status in (AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED):
        if effective_blocked_at is None or reset_at is None or reset_at <= time.time():
            status = AccountStatus.ACTIVE
            reset_at = None
    if (
        openai_account
        and not route_openai_credits
        and _has_usable_credits(
            credits_has=raw_credits_has,
            credits_unlimited=raw_credits_unlimited,
            credits_balance=raw_credits_balance,
        )
    ) or (
        normalize_provider_name(account.provider) == "anthropic"
        and account.status == AccountStatus.QUOTA_EXCEEDED
        and secondary_used is not None
        and secondary_used >= 100.0
        and secondary_reset is not None
        and secondary_reset > now_epoch
    ):
        quota_status, quota_used, quota_reset = apply_usage_quota(
            status=status,
            primary_used=primary_used,
            primary_reset=primary_reset,
            primary_window_minutes=primary_window_minutes,
            runtime_reset=reset_at,
            secondary_used=secondary_used,
            secondary_reset=secondary_reset,
            credits_has=None,
            credits_unlimited=None,
            credits_balance=None,
        )
        if quota_status in (AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED):
            status = quota_status
            if quota_used is not None:
                used_percent = quota_used
            reset_at = quota_reset
    if status == AccountStatus.QUOTA_EXCEEDED:
        next_blocked_at = effective_blocked_at
    elif status == AccountStatus.RATE_LIMITED and account.status != AccountStatus.QUOTA_EXCEEDED:
        next_blocked_at = effective_blocked_at
    else:
        next_blocked_at = None
    settings = get_settings()
    if getattr(settings, "soft_drain_enabled", True):
        new_tier = evaluate_health_tier(
            AccountState(
                account_id=account.id,
                status=status,
                used_percent=used_percent,
                secondary_used_percent=secondary_used,
                last_error_at=runtime.last_error_at,
                error_count=runtime.error_count,
                health_tier=runtime.health_tier,
                routing_policy=routing_policy,
            ),
            now=time.time(),
            drain_entered_at=runtime.drain_entered_at,
            probe_success_streak=runtime.probe_success_streak,
            drain_primary_threshold_pct=getattr(settings, "drain_primary_threshold_pct", 85.0),
            drain_secondary_threshold_pct=getattr(settings, "drain_secondary_threshold_pct", 90.0),
            drain_error_window_seconds=getattr(settings, "drain_error_window_seconds", 60.0),
            drain_error_count_threshold=getattr(settings, "drain_error_count_threshold", 2),
            probe_quiet_seconds=getattr(settings, "probe_quiet_seconds", 60.0),
            probe_success_streak_required=getattr(settings, "probe_success_streak_required", 3),
        )
        if new_tier == HEALTH_TIER_DRAINING and runtime.health_tier != HEALTH_TIER_DRAINING:
            runtime.drain_entered_at = time.time()
            runtime.probe_success_streak = 0
        if new_tier == HEALTH_TIER_HEALTHY:
            runtime.drain_entered_at = None
            runtime.probe_success_streak = 0
        runtime.health_tier = new_tier
    else:
        new_tier = HEALTH_TIER_HEALTHY
        runtime.drain_entered_at = None
        runtime.probe_success_streak = 0
        runtime.health_tier = HEALTH_TIER_HEALTHY
    inflight_pressure_pct = (runtime.inflight_response_creates + runtime.inflight_streams) * getattr(
        settings, "proxy_account_inflight_penalty_pct", 2.5
    )
    leased_token_pressure_pct = 0.0
    long_window_key = "secondary"
    if effective_secondary_entry is not None and effective_secondary_entry.window == "monthly":
        long_window_key = "monthly"
    capacity_credits = usage_core.capacity_for_plan(account.plan_type, long_window_key) or 0.0
    if capacity_credits > 0.0 and runtime.leased_tokens > 0:
        lease_token_weight = getattr(settings, "proxy_account_lease_token_weight", 1.0)
        leased_token_pressure_pct = runtime.leased_tokens * lease_token_weight / capacity_credits * 100.0
    pressure_pct = inflight_pressure_pct + leased_token_pressure_pct
    effective_used_percent = None if used_percent is None else min(100.0, used_percent + pressure_pct)
    effective_secondary_used_percent = None if secondary_used is None else min(100.0, secondary_used + pressure_pct)
    return AccountState(
        account_id=account.id,
        status=status,
        used_percent=effective_used_percent,
        reset_at=reset_at,
        primary_reset_at=primary_reset,
        blocked_at=next_blocked_at,
        cooldown_until=effective_cooldown_until,
        error_rule_cooldown_until=runtime.error_rule_cooldown_until,
        secondary_used_percent=effective_secondary_used_percent,
        secondary_reset_at=secondary_reset,
        last_error_at=runtime.last_error_at,
        last_selected_at=runtime.last_selected_at,
        error_count=runtime.error_count,
        deactivation_reason=(
            None if kimi_monthly_block and status == AccountStatus.ACTIVE else account.deactivation_reason
        ),
        plan_type=account.plan_type,
        capacity_credits=capacity_credits,
        health_tier=new_tier,
        inflight_response_creates=runtime.inflight_response_creates,
        inflight_streams=runtime.inflight_streams,
        leased_tokens=runtime.leased_tokens,
        routing_policy=routing_policy,
        raw_used_percent=used_percent,
        raw_secondary_used_percent=secondary_used,
    )


def background_recovery_state_from_account(
    *,
    account: Account,
    primary_entry: UsageHistory | None,
    secondary_entry: UsageHistory | None,
) -> AccountState:
    runtime = RuntimeState()
    blocked_at = float(account.blocked_at) if account.blocked_at is not None else None
    reset_at = float(account.reset_at) if account.reset_at is not None else None
    if blocked_at is not None:
        runtime.blocked_at = blocked_at
    if account.status == AccountStatus.RATE_LIMITED and blocked_at is not None:
        if reset_at is not None:
            runtime.cooldown_until = reset_at
    state = _state_from_account(
        account=account,
        primary_entry=primary_entry,
        secondary_entry=secondary_entry,
        runtime=runtime,
    )
    if account.provider == "kimi" and account.deactivation_reason == KIMI_MONTHLY_LIMIT_REASON:
        return state
    if account.status == AccountStatus.RATE_LIMITED:
        freshness_entry = _rate_limited_freshness_entry(
            account=account,
            primary_entry=primary_entry,
            long_window_entry=secondary_entry,
        )
        if blocked_at is not None and reset_at is not None and state.status == AccountStatus.ACTIVE:
            if not _usage_entry_recorded_after_block(freshness_entry, blocked_at):
                return replace(
                    state,
                    status=AccountStatus.RATE_LIMITED,
                    reset_at=reset_at,
                    blocked_at=blocked_at,
                    cooldown_until=reset_at,
                )
        elif blocked_at is None and reset_at is not None and reset_at <= time.time():
            if not _usage_entry_is_recent_available(freshness_entry):
                return replace(
                    state,
                    status=AccountStatus.RATE_LIMITED,
                    reset_at=reset_at,
                    blocked_at=None,
                    cooldown_until=None,
                )
        if reset_at is None:
            return replace(
                state,
                status=AccountStatus.RATE_LIMITED,
                reset_at=None,
                blocked_at=blocked_at,
                cooldown_until=None,
            )
    return state


def _select_long_window_entry(
    *,
    account: Account,
    monthly_entry: UsageHistory | None,
    secondary_entry: UsageHistory | AdditionalUsageHistory | None,
) -> UsageHistory | AdditionalUsageHistory | None:
    if monthly_entry is None:
        return secondary_entry
    if account.provider == "kimi" or usage_core.capacity_for_plan(account.plan_type, "monthly") is not None:
        return monthly_entry
    return secondary_entry


def _rate_limited_freshness_entry(
    *,
    account: Account,
    primary_entry: _UsageWindowEntry | None,
    long_window_entry: _UsageWindowEntry | None,
) -> _UsageWindowEntry | None:
    if (
        long_window_entry is not None
        and long_window_entry.window == "monthly"
        and usage_core.capacity_for_plan(account.plan_type, "monthly") is not None
    ):
        return long_window_entry
    if primary_entry is not None:
        return primary_entry
    return None


def _usage_entry_is_recent_available(entry: _UsageWindowEntry | None) -> bool:
    return (
        entry is not None
        and _usage_entry_is_recent_enough(entry.recorded_at)
        and entry.used_percent is not None
        and float(entry.used_percent) < 100.0
    )


def _usage_entry_recorded_after_block(entry: _UsageWindowEntry | None, blocked_at: float) -> bool:
    if entry is None or entry.recorded_at is None:
        return False
    recorded_at = entry.recorded_at
    if recorded_at.tzinfo is None:
        recorded_at = recorded_at.replace(tzinfo=timezone.utc)
    return recorded_at.timestamp() > blocked_at


def _usage_entry_is_recent_enough(recorded_at: datetime | None) -> bool:
    if recorded_at is None:
        return False
    current_time = utcnow()
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    interval_seconds = max(_usage_refresh_interval_seconds() * 2, 180)
    recorded_time = recorded_at if recorded_at.tzinfo is not None else recorded_at.replace(tzinfo=timezone.utc)
    return recorded_time >= current_time - timedelta(seconds=interval_seconds)
