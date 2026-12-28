from __future__ import annotations

import time
from collections.abc import Collection
from dataclasses import dataclass

from app.core.balancer.opportunistic import _filter_opportunistic_candidates
from app.core.balancer.state import HEALTH_TIER_HEALTHY, TRAFFIC_CLASS_OPPORTUNISTIC, AccountState, TrafficClass
from app.core.balancer.tiers import reserve_account_ids, reserve_floors, shared_first
from app.core.config.settings import get_settings
from app.db.models import AccountStatus


@dataclass(slots=True)
class EligibleAccounts:
    available: list[AccountState]
    in_error_backoff: list[AccountState]
    cooled: list[AccountState]
    personal_isolated: bool
    opportunistic_block: str | None


def eligible_accounts(
    states: list[AccountState],
    *,
    current: float,
    traffic_class: TrafficClass,
    allow_personal_fallback: bool,
    ignore_standard_quota: bool,
    bypass_quota_exceeded: bool = False,
    bypass_quota_exceeded_account_ids: Collection[str] | None = None,
) -> EligibleAccounts:
    available: list[AccountState] = []
    in_error_backoff: list[AccountState] = []
    cooled: list[AccountState] = []
    bypass_account_ids = None if bypass_quota_exceeded_account_ids is None else set(bypass_quota_exceeded_account_ids)

    for state in states:
        bypass_standard_quota = (
            ignore_standard_quota
            or state.ignore_standard_quota
            or bypass_quota_exceeded
            or (bypass_account_ids is not None and state.account_id in bypass_account_ids)
        )
        if state.status in (AccountStatus.REAUTH_REQUIRED, AccountStatus.EXCHANGE_UNCERTAIN, AccountStatus.DEACTIVATED):
            continue
        if state.status == AccountStatus.PAUSED:
            continue
        if state.status == AccountStatus.RATE_LIMITED:
            if state.reset_at and current >= state.reset_at:
                state.status = AccountStatus.ACTIVE
                state.reset_at = None
            elif not bypass_standard_quota:
                continue
        if state.status == AccountStatus.QUOTA_EXCEEDED:
            if state.reset_at and current >= state.reset_at:
                state.status = AccountStatus.ACTIVE
                state.reset_at = None
            elif not bypass_standard_quota:
                continue
        if state.reserve_floor_blocked:
            continue
        if state.error_rule_cooldown_until is not None:
            if current < state.error_rule_cooldown_until:
                continue
            state.error_rule_cooldown_until = None
        if state.cooldown_until and current >= state.cooldown_until:
            state.cooldown_until = None
            state.last_error_at = None
            if state.blocked_at is None:
                state.error_count = 0
        if state.cooldown_until and current < state.cooldown_until:
            cooled.append(state)
            continue
        if state.error_count >= 3 and state.blocked_at is None:
            backoff = min(300, 30 * (2 ** (state.error_count - 3)))
            if state.last_error_at and current - state.last_error_at < backoff:
                in_error_backoff.append(state)
                continue

            state.error_count = 0
            state.last_error_at = None
        available.append(state)

    personal_isolated = False
    if not allow_personal_fallback and available:
        available = shared_first(available, allow_personal_fallback=False)
        personal_isolated = not available

    reason = None
    if traffic_class == TRAFFIC_CLASS_OPPORTUNISTIC and available:
        available, reason = _filter_opportunistic_candidates(available, current)

    return EligibleAccounts(available, in_error_backoff, cooled, personal_isolated, reason)


def prefer_regular_accounts(
    states: list[AccountState],
    *,
    traffic_class: TrafficClass | None = None,
    allow_personal_fallback: bool = True,
    ignore_standard_quota: bool = False,
) -> list[AccountState]:
    reserve = reserve_account_ids()
    if not reserve or len(states) < 2 or not any(state.account_id in reserve for state in states):
        return states
    settings = get_settings()
    available = states
    if traffic_class is not None:
        available = eligible_accounts(
            states,
            current=time.time(),
            traffic_class=traffic_class,
            allow_personal_fallback=allow_personal_fallback,
            ignore_standard_quota=ignore_standard_quota,
        ).available

    floored = reserve_floors()
    if any(state.account_id not in floored for state in available):
        available = [state for state in available if state.account_id not in floored]
        states = [state for state in states if state.account_id not in floored]

    def healthy(state: AccountState) -> bool:
        primary = state.raw_used_percent if state.raw_used_percent is not None else state.used_percent
        secondary = state.raw_secondary_used_percent
        if secondary is None:
            secondary = state.secondary_used_percent
        return (
            state.health_tier == HEALTH_TIER_HEALTHY
            and (primary is None or primary < settings.drain_primary_threshold_pct)
            and (secondary is None or secondary < settings.drain_secondary_threshold_pct)
        )

    ready = [state for state in available if healthy(state)]
    normal = [state for state in ready if state.account_id not in reserve]
    return normal or ready or states
