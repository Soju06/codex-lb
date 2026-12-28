"""Usage-evidence normalization and weekly-first selection policy."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isfinite

from app.core import usage as usage_core
from app.core.balancer import (
    TRAFFIC_CLASS_FOREGROUND,
    TRAFFIC_CLASS_OPPORTUNISTIC,
    AccountState,
    TrafficClass,
    filter_opportunistic_candidates,
    partition_admissible_states,
)
from app.core.clock import Scheduler
from app.core.usage.refresh_policy import usage_freshness_horizon_seconds
from app.core.utils.time import to_utc_naive
from app.db.models import Account, AccountStatus, AdditionalUsageHistory, UsageHistory
from app.modules.proxy._load_balancer.types import (
    AccountConcurrencyCaps,
    AccountLeaseKind,
    filter_states_for_account_caps,
)
from app.modules.usage.mappers import usage_history_to_window_row
from app.modules.usage.updater import UsageUpdater

_WEEKLY_REFRESH_MAX_ACCOUNTS = 3
_WEEKLY_REFRESH_WAIT_SECONDS = 0.75

UsageWindowEntry = UsageHistory | AdditionalUsageHistory


@dataclass(frozen=True, slots=True)
class _NormalizedUsageInputs:
    primary_used: float | None
    primary_reset: int | None
    primary_window_minutes: int | None
    effective_secondary_entry: UsageWindowEntry | None
    secondary_used: float | None
    secondary_reset: int | None


@dataclass(frozen=True, slots=True)
class WeeklyQuota:
    used: float | None
    short_window_full: bool
    purchased_available: bool
    latest_usage_at: datetime

    @property
    def confirms_exhaustion(self) -> bool:
        return self.used is not None and (self.short_window_full or (self.used >= 100 and not self.purchased_available))


StandardQuotaWindows = dict[str, tuple[UsageHistory | None, UsageHistory | None]]


def effective_standard_windows(
    *,
    accounts: Iterable[Account],
    standard_windows: StandardQuotaWindows,
    latest_primary: Mapping[str, UsageWindowEntry],
    latest_secondary: Mapping[str, UsageWindowEntry],
    ignore_standard_quota_status: bool,
) -> StandardQuotaWindows:
    if standard_windows:
        return standard_windows
    if ignore_standard_quota_status:
        return {}
    return {
        account.id: (
            primary if isinstance(primary := latest_primary.get(account.id), UsageHistory) else None,
            secondary if isinstance(secondary := latest_secondary.get(account.id), UsageHistory) else None,
        )
        for account in accounts
    }


def _admissible_weekly_account_ids(
    states: Iterable[AccountState],
    *,
    candidates: list[Account],
    now: float,
    lease_kind: AccountLeaseKind | None,
    caps: AccountConcurrencyCaps | None,
    stream_reserve_slots: int,
    traffic_class: TrafficClass,
) -> set[str]:
    cap_states = (
        filter_states_for_account_caps(
            states,
            lease_kind=lease_kind,
            caps=caps,
            stream_reserve_slots=stream_reserve_slots,
        )
        if caps is not None
        else list(states)
    )
    available, _ = partition_admissible_states(cap_states, now=now, ignore_standard_quota=False)
    if traffic_class == TRAFFIC_CLASS_OPPORTUNISTIC:
        candidate_ids = {account.id for account in candidates}
        opportunistic_pool = [state for state in available if state.account_id in candidate_ids]
        if not opportunistic_pool:
            return set()
        opportunistic_available, _ = filter_opportunistic_candidates(opportunistic_pool, now)
        return {state.account_id for state in opportunistic_available}
    return {state.account_id for state in available}


class WeeklyQuotaDiscovery:
    """Track the single bounded discovery attempt for one account selection."""

    def __init__(self, *, scheduler: Scheduler) -> None:
        self._scheduler = scheduler
        self._attempted = False
        self._timed_out = False
        self._unknown_ids: list[str] = []
        self.should_refresh_before_selection = False

    def reset_candidates(self) -> None:
        self._unknown_ids = []
        self.should_refresh_before_selection = False

    def evaluate(
        self,
        accounts: list[Account],
        standard_windows: StandardQuotaWindows,
        *,
        monthly_windows: dict[str, UsageHistory],
        excluded_ids: set[str],
        required_account_id: str | None,
        now_epoch: int,
        states: Iterable[AccountState] | None = None,
        now: float | None = None,
        lease_kind: AccountLeaseKind | None = None,
        caps: AccountConcurrencyCaps | None = None,
        stream_reserve_slots: int = 0,
        traffic_class: TrafficClass = TRAFFIC_CLASS_FOREGROUND,
    ) -> tuple[list[Account], dict[str, WeeklyQuota]]:
        # Evaluate exhaustion before retry exclusions, affinity, or local
        # capacity can shrink the pool to a paid-only singleton.
        quota = {
            account.id: weekly_quota(
                account,
                *standard_windows.get(account.id, (None, None)),
                monthly=monthly_windows.get(account.id),
                now_epoch=now_epoch,
            )
            for account in accounts
        }
        candidates = _weekly_first_candidates(accounts, quota)
        if not self._attempted:
            selection_scope = {
                account.id
                for account in accounts
                if account.id not in excluded_ids and (required_account_id is None or account.id == required_account_id)
            }
            self._unknown_ids = sorted(
                (
                    account.id
                    for account in accounts
                    if account.id in selection_scope
                    and account.status != AccountStatus.REAUTH_REQUIRED
                    and quota[account.id].used is None
                ),
                key=lambda account_id: (
                    UsageUpdater.last_requested_refresh_at(account_id),
                    quota[account_id].latest_usage_at,
                    account_id,
                ),
            )
            admissible_ids = (
                selection_scope
                if states is None
                else _admissible_weekly_account_ids(
                    states,
                    candidates=candidates,
                    now=float(now_epoch) if now is None else now,
                    lease_kind=lease_kind,
                    caps=caps,
                    stream_reserve_slots=stream_reserve_slots,
                    traffic_class=traffic_class,
                )
            )
            self.should_refresh_before_selection = bool(self._unknown_ids) and not any(
                account.id in selection_scope and account.id in admissible_ids for account in candidates
            )
        if self._timed_out:
            candidates = [
                account for account in candidates if (used := quota[account.id].used) is not None and used < 100
            ]
        return candidates, quota

    async def refresh(self) -> bool:
        if self._attempted or not self._unknown_ids:
            return False
        self._attempted = True
        self._timed_out = not await _refresh_missing_weekly_usage(self._unknown_ids, scheduler=self._scheduler)
        return True


async def _refresh_missing_weekly_usage(account_ids: list[str], *, scheduler: Scheduler) -> bool:
    requests = []
    for account_id in account_ids:
        request = UsageUpdater.request_refresh(account_id, join_inflight=True)
        if request is None:
            continue
        requests.append(request)
        if len(requests) == _WEEKLY_REFRESH_MAX_ACCOUNTS:
            break

    try:
        await scheduler.wait_for(asyncio.gather(*requests), timeout=_WEEKLY_REFRESH_WAIT_SECONDS)
    except TimeoutError:
        # Shared refreshes can finish after this selection has stopped waiting.
        return False
    return True


def weekly_quota(
    account: Account,
    primary: UsageHistory | None,
    secondary: UsageHistory | None,
    *,
    monthly: UsageHistory | None = None,
    now_epoch: int,
) -> WeeklyQuota:
    # An observed monthly-only fetch supersedes earlier rows in either weekly storage slot.
    primary = usage_core.current_usage_with_long_window(primary, monthly)
    secondary = usage_core.current_usage_with_long_window(secondary, monthly)
    usage = normalize_usage_inputs(
        account=account, primary_entry=primary, secondary_entry=secondary, now_epoch=now_epoch
    )
    entry = usage.effective_secondary_entry
    used = usage.secondary_used
    weekly_used = (
        used
        if entry is not None
        and used is not None
        and isfinite(used)
        and used >= 0
        and usage_core.is_weekly_window_minutes(entry.window_minutes)
        and (entry.reset_at is None or entry.reset_at > now_epoch)
        and usage_entry_is_recent_enough(entry.recorded_at, now=now_epoch)
        else None
    )
    has, unlimited, balance = extract_credit_status(primary, secondary)
    primary_used = health_tier_primary_used(plan_type=account.plan_type, primary_used=usage.primary_used)
    return WeeklyQuota(
        weekly_used,
        (primary_used or 0) >= 100,
        unlimited is True or (has is not False and (balance or 0) > 0),
        max(
            (
                to_utc_naive(entry.recorded_at)
                for entry in (primary, secondary)
                if entry and entry.recorded_at is not None
            ),
            default=datetime.min,
        ),
    )


def _weekly_first_candidates(accounts: list[Account], quota: dict[str, WeeklyQuota]) -> list[Account]:
    subscription = []
    purchased = []
    all_exhausted = True
    for account in accounts:
        evidence = quota[account.id]
        if evidence.used is None or evidence.used < 100:
            all_exhausted = False
            if evidence.used is not None and not evidence.short_window_full:
                subscription.append(account)
        elif evidence.purchased_available:
            purchased.append(account)
    return purchased if all_exhausted else subscription


def normalize_usage_inputs(
    *,
    account: Account,
    primary_entry: UsageWindowEntry | None,
    secondary_entry: UsageWindowEntry | None,
    now_epoch: int,
) -> _NormalizedUsageInputs:
    """Normalize persisted usage for routing and explicit probe settlement."""
    primary_used = primary_entry.used_percent if primary_entry else None
    primary_reset = primary_entry.reset_at if primary_entry else None
    primary_window_minutes = primary_entry.window_minutes if primary_entry else None
    effective_secondary_entry = secondary_entry
    if (
        effective_secondary_entry is not None
        and effective_secondary_entry.window == "monthly"
        and effective_secondary_entry.used_percent is None
        and usage_core.capacity_for_plan(account.plan_type, "monthly") is None
    ):
        effective_secondary_entry = None
    primary_row = usage_history_to_window_row(primary_entry) if primary_entry is not None else None
    secondary_row = usage_history_to_window_row(secondary_entry) if secondary_entry is not None else None
    # A weekly row in the primary slot is never short-window evidence,
    # even when a newer secondary snapshot wins the comparison.
    if primary_row is not None and usage_core.is_weekly_window_minutes(primary_row.window_minutes):
        if usage_core.should_use_weekly_primary(primary_row, secondary_row):
            effective_secondary_entry = primary_entry
        primary_used = None
        primary_reset = None
        primary_window_minutes = None

    secondary_used = effective_secondary_entry.used_percent if effective_secondary_entry else None
    secondary_reset = effective_secondary_entry.reset_at if effective_secondary_entry else None

    # Expired rows describe prior windows. Zero derived values without
    # rewriting history so stale samples cannot hold drain tiers forever.
    if primary_used is not None and primary_reset is not None and primary_reset <= now_epoch:
        primary_used = 0.0
        primary_reset = None
    # A strictly newer long-window row proves a later fetch no longer
    # reported the short window, so phase planning drops the stale duration.
    if (
        primary_window_minutes is not None
        and primary_entry is not None
        and effective_secondary_entry is not None
        and effective_secondary_entry is not primary_entry
        and (effective_secondary_entry.recorded_at - primary_entry.recorded_at).total_seconds()
        > usage_core.SIBLING_FETCH_MARGIN_SECONDS
    ):
        primary_window_minutes = None
    if secondary_used is not None and secondary_reset is not None and secondary_reset <= now_epoch:
        secondary_used = 0.0
        secondary_reset = None

    return _NormalizedUsageInputs(
        primary_used=primary_used,
        primary_reset=primary_reset,
        primary_window_minutes=primary_window_minutes,
        effective_secondary_entry=effective_secondary_entry,
        secondary_used=secondary_used,
        secondary_reset=secondary_reset,
    )


def health_tier_primary_used(*, plan_type: str | None, primary_used: float | None) -> float | None:
    """Drop primary usage when the plan has no primary-window capacity."""
    # Storage may retain a legacy/synthetic primary row for free accounts. The
    # health state machine must follow plan capacity, not the row's slot, or
    # both ordinary routing and Force Probe can drain an account on a quota it
    # does not have.
    if usage_core.capacity_for_plan(plan_type, "primary") == 0.0:
        return None
    return primary_used


def usage_entry_recorded_after_block(entry: UsageWindowEntry | None, blocked_at: float) -> bool:
    if entry is None or entry.recorded_at is None:
        return False
    recorded_at = entry.recorded_at
    if recorded_at.tzinfo is None:
        recorded_at = recorded_at.replace(tzinfo=timezone.utc)
    # Persistence truncates block timestamps to whole seconds. A sample
    # within that same second cannot prove it was captured after the block.
    return int(recorded_at.timestamp()) > int(blocked_at)


def extract_credit_status(
    *entries: UsageWindowEntry | None,
    recorded_after: float | None = None,
) -> tuple[bool | None, bool | None, float | None]:
    credit_entries: list[UsageHistory] = [
        entry
        for entry in entries
        if isinstance(entry, UsageHistory)
        and (recorded_after is None or usage_entry_recorded_after_block(entry, recorded_after))
        and not (entry.credits_has is None and entry.credits_unlimited is None and entry.credits_balance is None)
    ]
    if not credit_entries:
        return None, None, None
    entry = max(
        credit_entries,
        key=lambda item: item.recorded_at if item.recorded_at is not None else datetime.min,
    )
    if entry is not None:
        return entry.credits_has, entry.credits_unlimited, entry.credits_balance
    return None, None, None


def usage_entry_is_recent_enough(recorded_at: datetime | None, *, now: float) -> bool:
    if recorded_at is None:
        return False
    current_time = datetime.fromtimestamp(now, tz=timezone.utc)
    interval_seconds = usage_freshness_horizon_seconds()
    recorded_time = recorded_at if recorded_at.tzinfo is not None else recorded_at.replace(tzinfo=timezone.utc)
    return recorded_time >= current_time - timedelta(seconds=interval_seconds)
