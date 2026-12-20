from __future__ import annotations

import asyncio
import random
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core import usage as usage_core
from app.core.balancer import (
    ACCOUNT_USAGE_LIMIT_REACHED_ERROR_CODE,
    HEALTH_TIER_DRAINING,
    HEALTH_TIER_HEALTHY,
    HEALTH_TIER_PROBING,
    RATE_LIMIT_RESET_MAX_HORIZON_SECONDS,
    RATE_LIMITED_MIN_COOLDOWN_SECONDS,
    ROUTING_POLICY_PRESERVE,
    AccountState,
    RoutingCost,
    effective_forced_refresh_permanent_code,
    evaluate_routing_pool,
    handle_permanent_failure,
    handle_quota_exceeded,
    handle_rate_limit,
    permanent_failure_code_blocks_routing,
    plausible_rate_limit_reset_at,
    select_account,
)
from app.core.balancer.logic import DRAIN_PRIMARY_THRESHOLD_PCT, ERROR_BACKOFF_THRESHOLD, PROBE_QUIET_SECONDS
from app.core.usage.account_limits import AccountUsageLimitState
from app.core.usage.quota import apply_usage_quota
from app.core.usage.refresh_policy import usage_freshness_horizon_seconds
from app.db.models import Account, AccountStatus, AdditionalUsageHistory, StickySessionKind, UsageHistory
from app.modules.proxy._load_balancer.quota_selection import extract_credit_status, usage_entry_is_recent_enough
from app.modules.proxy._load_balancer.sticky_selection import _filter_states_for_usage_limit_and_account_caps
from app.modules.proxy._load_balancer.tunables import RoutingTunables
from app.modules.proxy.load_balancer import (
    AccountConcurrencyCaps,
    RuntimeState,
    _additional_quota_applies_to_plan,
    _AdditionalLimitFilterResult,
    _build_states,
    _rate_limited_freshness_entry,
    _select_account_preferring_budget_safe,
    _select_long_window_entry,
    _state_above_sticky_budget_threshold,
    _state_from_account,
    background_recovery_state_from_account,
)
from tests.simulation.virtual_time import VirtualClock

pytestmark = pytest.mark.unit


def test_select_account_picks_lowest_used_percent():
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=50.0),
        AccountState("b", AccountStatus.ACTIVE, used_percent=10.0),
    ]
    result = select_account(states, routing_strategy="usage_weighted")
    assert result.account is not None
    assert result.account.account_id == "b"


def _opportunistic_pool(now: float) -> list[AccountState]:
    return [
        AccountState(
            "near-floor",
            AccountStatus.ACTIVE,
            used_percent=96.0,
            secondary_used_percent=96.0,
            reset_at=now + 3600,
            secondary_reset_at=int(now + 3600),
        ),
        AccountState(
            "peer",
            AccountStatus.ACTIVE,
            used_percent=20.0,
            secondary_used_percent=20.0,
            reset_at=now + 3600,
            secondary_reset_at=int(now + 3600),
        ),
    ]


def test_routing_eligibility_does_not_normalize_live_states() -> None:
    now = 1_700_000_000.0
    expired = AccountState(
        "expired",
        AccountStatus.RATE_LIMITED,
        used_percent=80.0,
        reset_at=now - 1,
    )

    eligible = evaluate_routing_pool([expired], now=now).normal_candidates

    assert eligible == (expired,)
    assert expired.status == AccountStatus.RATE_LIMITED
    assert expired.reset_at == now - 1
    assert expired.used_percent == 80.0


def test_opportunistic_account_cap_filter_keeps_pool_eligible_membership() -> None:
    now = 1_700_000_000.0
    states = _opportunistic_pool(now)
    states[0].inflight_streams = 1

    eligible, exhausted = _filter_states_for_usage_limit_and_account_caps(
        states,
        lease_kind="stream",
        caps=AccountConcurrencyCaps(response_create_limit=1, stream_limit=1),
        traffic_class="opportunistic",
        now=now,
    )

    assert not exhausted
    assert [state.account_id for state in eligible] == ["peer"]


def test_select_account_never_uses_reached_limit_even_for_burn_first_policy() -> None:
    limited = AccountState(
        "limited",
        AccountStatus.ACTIVE,
        used_percent=1.0,
        routing_policy="burn_first",
        usage_limit_state=AccountUsageLimitState.REACHED,
    )
    available = AccountState(
        "available",
        AccountStatus.ACTIVE,
        used_percent=90.0,
        routing_policy="preserve",
        usage_limit_state=AccountUsageLimitState.AVAILABLE,
    )

    result = _select_account_preferring_budget_safe(
        [limited, available],
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "available"


@pytest.mark.parametrize(
    "limit_state",
    [AccountUsageLimitState.REACHED, AccountUsageLimitState.DATA_UNAVAILABLE],
)
def test_select_account_returns_stable_error_when_all_accounts_are_usage_limited(
    limit_state: AccountUsageLimitState,
) -> None:
    state = AccountState(
        "limited",
        AccountStatus.ACTIVE,
        usage_limit_state=limit_state,
    )

    result = select_account([state])

    assert result.account is None
    assert result.error_code == ACCOUNT_USAGE_LIMIT_REACHED_ERROR_CODE
    assert result.error_message is not None


def test_select_account_prefers_local_policy_error_over_upstream_exhausted_peer() -> None:
    now = 1_700_000_000.0
    upstream_exhausted = AccountState(
        "upstream-exhausted",
        AccountStatus.RATE_LIMITED,
        used_percent=100.0,
        reset_at=now + 3600,
    )
    locally_capped = AccountState(
        "locally-capped",
        AccountStatus.ACTIVE,
        usage_limit_state=AccountUsageLimitState.REACHED,
    )

    result = select_account([upstream_exhausted, locally_capped], now=now)

    assert result.account is None
    assert result.error_code == ACCOUNT_USAGE_LIMIT_REACHED_ERROR_CODE


def test_additional_quota_bypass_does_not_bypass_standard_usage_limit() -> None:
    now = datetime.now(timezone.utc)
    account = _make_test_account(account_id="additional-limited")
    account.usage_limit_enabled = True
    account.usage_limit_percent = 10.0
    standard_primary = _make_test_usage(
        account_id=account.id,
        window="primary",
        used_percent=10.0,
        reset_at=int((now + timedelta(hours=1)).timestamp()),
        recorded_at=now.replace(tzinfo=None),
    )
    additional_primary = AdditionalUsageHistory(
        id=1,
        account_id=account.id,
        quota_key="codex-spark",
        limit_name="codex-spark",
        metered_feature="codex-spark",
        window="primary",
        used_percent=1.0,
        reset_at=int((now + timedelta(hours=1)).timestamp()),
        window_minutes=300,
        recorded_at=now.replace(tzinfo=None),
    )

    states, _ = _build_states(
        accounts=[account],
        latest_primary={account.id: additional_primary},
        latest_secondary={},
        latest_monthly={},
        standard_latest_primary={account.id: standard_primary},
        standard_latest_secondary={},
        runtime={},
        ignore_standard_quota_account_ids=frozenset({account.id}),
    )
    result = select_account(states, ignore_standard_quota=True)

    assert states[0].used_percent == 1.0
    assert states[0].usage_limit_state is AccountUsageLimitState.REACHED
    assert result.account is None
    assert result.error_code == ACCOUNT_USAGE_LIMIT_REACHED_ERROR_CODE


def test_select_account_applies_planner_cold_start_penalty():
    states = [
        AccountState("cold", AccountStatus.ACTIVE, used_percent=0.0),
        AccountState("active", AccountStatus.ACTIVE, used_percent=20.0),
    ]

    result = select_account(
        states,
        routing_strategy="usage_weighted",
        routing_costs={"cold": RoutingCost(total=40.0, reason="cold_start_outside_work")},
    )

    assert result.account is not None
    assert result.account.account_id == "active"


def test_select_account_prefers_expiring_active_window_bonus():
    states = [
        AccountState("expiring", AccountStatus.ACTIVE, used_percent=60.0),
        AccountState("fresh", AccountStatus.ACTIVE, used_percent=10.0),
    ]

    result = select_account(
        states,
        routing_strategy="usage_weighted",
        routing_costs={"expiring": RoutingCost(total=-20.0, reason="expiring_active_window")},
    )

    assert result.account is not None
    assert result.account.account_id == "expiring"


def test_select_account_prefers_earlier_secondary_reset_bucket():
    now = time.time()
    states = [
        AccountState(
            "a",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            secondary_reset_at=int(now + 3 * 24 * 3600),
        ),
        AccountState(
            "b",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            secondary_used_percent=50.0,
            secondary_reset_at=int(now + 2 * 3600),
        ),
    ]
    result = select_account(states, now=now, prefer_earlier_reset=True, routing_strategy="usage_weighted")
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_secondary_reset_is_bucketed_by_day():
    now = time.time()
    states = [
        AccountState(
            "a",
            AccountStatus.ACTIVE,
            used_percent=20.0,
            secondary_used_percent=20.0,
            secondary_reset_at=int(now + 23 * 3600),
        ),
        AccountState(
            "b",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            secondary_reset_at=int(now + 1 * 3600),
        ),
    ]
    result = select_account(states, now=now, prefer_earlier_reset=True, routing_strategy="usage_weighted")
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_prefers_lower_secondary_used_with_same_reset_bucket():
    now = time.time()
    states = [
        AccountState(
            "a",
            AccountStatus.ACTIVE,
            used_percent=5.0,
            secondary_used_percent=80.0,
            secondary_reset_at=int(now + 6 * 3600),
        ),
        AccountState(
            "b",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            secondary_used_percent=10.0,
            secondary_reset_at=int(now + 1 * 3600),
        ),
    ]
    result = select_account(states, now=now, prefer_earlier_reset=True, routing_strategy="usage_weighted")
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_deprioritizes_missing_secondary_reset_at():
    now = time.time()
    states = [
        AccountState(
            "a",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            secondary_used_percent=0.0,
            secondary_reset_at=None,
        ),
        AccountState(
            "b",
            AccountStatus.ACTIVE,
            used_percent=90.0,
            secondary_used_percent=90.0,
            secondary_reset_at=int(now + 1 * 3600),
        ),
    ]
    result = select_account(states, now=now, prefer_earlier_reset=True, routing_strategy="usage_weighted")
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_ignores_reset_when_disabled():
    now = time.time()
    states = [
        AccountState(
            "a",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            secondary_reset_at=int(now + 5 * 24 * 3600),
        ),
        AccountState(
            "b",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            secondary_used_percent=50.0,
            secondary_reset_at=int(now + 1 * 3600),
        ),
    ]
    result = select_account(states, now=now, prefer_earlier_reset=False, routing_strategy="usage_weighted")
    assert result.account is not None
    assert result.account.account_id == "a"


def test_select_account_prefers_burn_first_policy_before_usage():
    states = [
        AccountState("normal", AccountStatus.ACTIVE, used_percent=1.0, routing_policy="normal"),
        AccountState("temp", AccountStatus.ACTIVE, used_percent=80.0, routing_policy="burn_first"),
    ]

    result = select_account(states, routing_strategy="usage_weighted")

    assert result.account is not None
    assert result.account.account_id == "temp"


def test_select_account_preserves_accounts_until_no_others_are_available():
    states = [
        AccountState("review", AccountStatus.ACTIVE, used_percent=1.0, routing_policy="preserve"),
        AccountState("normal", AccountStatus.REAUTH_REQUIRED, used_percent=95.0, routing_policy="normal"),
    ]

    result = select_account(states, routing_strategy="usage_weighted")

    assert result.account is not None
    assert result.account.account_id == "normal"


def test_select_account_falls_back_to_preserve_policy_when_needed():
    states = [
        AccountState("review", AccountStatus.ACTIVE, used_percent=70.0, routing_policy="preserve"),
        AccountState("normal", AccountStatus.RATE_LIMITED, used_percent=1.0, reset_at=int(time.time() + 60)),
    ]

    result = select_account(states, routing_strategy="usage_weighted")

    assert result.account is not None
    assert result.account.account_id == "review"


def test_select_account_treats_unknown_routing_policy_as_normal():
    states = [
        AccountState("review", AccountStatus.ACTIVE, used_percent=1.0, routing_policy="preserve"),
        AccountState("legacy", AccountStatus.ACTIVE, used_percent=95.0, routing_policy="unexpected"),
    ]

    result = select_account(states, routing_strategy="usage_weighted")

    assert result.account is not None
    assert result.account.account_id == "legacy"


def test_select_account_can_ignore_standard_quota_for_additional_pool():
    states = [
        AccountState(
            "spark",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=100.0,
            reset_at=int(time.time() + 3600),
        )
    ]

    result = select_account(states, routing_strategy="usage_weighted", ignore_standard_quota=True)

    assert result.account is not None
    assert result.account.account_id == "spark"


def test_select_account_can_ignore_standard_rate_limit_for_additional_pool():
    states = [
        AccountState(
            "spark",
            AccountStatus.RATE_LIMITED,
            used_percent=100.0,
            reset_at=int(time.time() + 3600),
        )
    ]

    result = select_account(states, routing_strategy="usage_weighted", ignore_standard_quota=True)

    assert result.account is not None
    assert result.account.account_id == "spark"


def test_select_account_does_not_ignore_live_cooldown_for_additional_pool():
    now = time.time()
    states = [
        AccountState(
            "spark",
            AccountStatus.ACTIVE,
            used_percent=1.0,
            cooldown_until=now + 60,
        )
    ]

    result = select_account(states, now=now, routing_strategy="usage_weighted", ignore_standard_quota=True)

    assert result.account is None


def test_budget_safe_selection_keeps_burn_first_ahead_of_threshold():
    states = [
        AccountState("normal", AccountStatus.ACTIVE, used_percent=1.0, routing_policy="normal"),
        AccountState("temp", AccountStatus.ACTIVE, used_percent=99.0, routing_policy="burn_first"),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "temp"


def test_budget_safe_selection_applies_burn_first_after_health_tier_filtering():
    states = [
        AccountState(
            "normal",
            AccountStatus.ACTIVE,
            used_percent=1.0,
            routing_policy="normal",
            health_tier=HEALTH_TIER_HEALTHY,
        ),
        AccountState(
            "temp",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            routing_policy="burn_first",
            health_tier=HEALTH_TIER_DRAINING,
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "normal"


def test_due_probe_precedes_healthy_burn_first_policy():
    now = time.time()
    states = [
        AccountState(
            "healthy-burn-first",
            AccountStatus.ACTIVE,
            used_percent=40.0,
            routing_policy="burn_first",
            health_tier=HEALTH_TIER_HEALTHY,
        ),
        AccountState(
            "due-probe",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            routing_policy="normal",
            health_tier=HEALTH_TIER_PROBING,
            last_selected_at=now - PROBE_QUIET_SECONDS - 1.0,
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "due-probe"


def test_due_preserve_probe_precedes_healthy_normal_policy():
    now = time.time()
    states = [
        AccountState(
            "healthy-normal",
            AccountStatus.ACTIVE,
            used_percent=40.0,
            routing_policy="normal",
            health_tier=HEALTH_TIER_HEALTHY,
        ),
        AccountState(
            "due-preserve-probe",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            routing_policy=ROUTING_POLICY_PRESERVE,
            health_tier=HEALTH_TIER_PROBING,
            last_selected_at=now - PROBE_QUIET_SECONDS - 1.0,
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "due-preserve-probe"


def test_unavailable_due_probe_does_not_bypass_availability_gates():
    now = time.time()
    states = [
        AccountState(
            "healthy",
            AccountStatus.ACTIVE,
            used_percent=40.0,
            health_tier=HEALTH_TIER_HEALTHY,
        ),
        AccountState(
            "blocked-probe",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            health_tier=HEALTH_TIER_PROBING,
            last_selected_at=now - PROBE_QUIET_SECONDS - 1.0,
            cooldown_until=now + 60.0,
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "healthy"


def test_budget_safe_selection_falls_back_when_burn_first_unavailable():
    states = [
        AccountState(
            "temp",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=100.0,
            reset_at=int(time.time() + 300_000),
            routing_policy="burn_first",
        ),
        AccountState("normal", AccountStatus.ACTIVE, used_percent=1.0, routing_policy="normal"),
        AccountState("review", AccountStatus.ACTIVE, used_percent=1.0, routing_policy="preserve"),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "normal"


def test_budget_safe_selection_keeps_preserve_behind_over_budget_normal():
    states = [
        AccountState("review", AccountStatus.ACTIVE, used_percent=1.0, routing_policy="preserve"),
        AccountState("normal", AccountStatus.ACTIVE, used_percent=99.0, routing_policy="normal"),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "normal"


def test_opportunistic_burn_first_can_reach_zero_when_another_account_remains():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "normal",
            AccountStatus.ACTIVE,
            used_percent=20.0,
            secondary_used_percent=20.0,
            routing_policy="normal",
        ),
        AccountState(
            "temp",
            AccountStatus.ACTIVE,
            used_percent=100.0,
            secondary_used_percent=100.0,
            routing_policy="burn_first",
        ),
    ]

    result = select_account(states, now=now, routing_strategy="usage_weighted", traffic_class="opportunistic")

    assert result.account is not None
    assert result.account.account_id == "temp"


def test_opportunistic_normal_can_reach_zero_when_preserve_has_foreground_reserve():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "normal",
            AccountStatus.ACTIVE,
            used_percent=100.0,
            secondary_used_percent=100.0,
            routing_policy="normal",
        ),
        AccountState(
            "review",
            AccountStatus.ACTIVE,
            used_percent=20.0,
            reset_at=now + 3 * 3600,
            secondary_used_percent=20.0,
            secondary_reset_at=int(now + 3 * 24 * 3600),
            routing_policy="preserve",
        ),
    ]

    result = select_account(states, now=now, routing_strategy="usage_weighted", traffic_class="opportunistic")

    assert result.account is not None
    assert result.account.account_id == "normal"


def test_opportunistic_last_normal_keeps_emergency_floor():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "normal",
            AccountStatus.ACTIVE,
            used_percent=96.0,
            secondary_used_percent=96.0,
            routing_policy="normal",
        )
    ]

    result = select_account(states, now=now, routing_strategy="usage_weighted", traffic_class="opportunistic")

    assert result.account is None
    assert result.error_message == (
        "opportunistic burn window closed: no expendable account has emergency foreground reserve"
    )


def test_opportunistic_backoff_fallback_rechecks_emergency_floor():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "normal-a",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=99.0,
            routing_policy="normal",
            error_count=3,
            last_error_at=now - 1,
        ),
        AccountState(
            "normal-b",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=99.0,
            routing_policy="normal",
            error_count=3,
            last_error_at=now - 2,
        ),
    ]

    result = select_account(states, now=now, routing_strategy="usage_weighted", traffic_class="opportunistic")

    assert result.account is None
    assert result.error_message == (
        "opportunistic burn window closed: no expendable account has emergency foreground reserve"
    )


def test_opportunistic_preserve_skips_when_weekly_floor_would_be_crossed():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "review",
            AccountStatus.ACTIVE,
            used_percent=20.0,
            reset_at=now + 3 * 3600,
            secondary_used_percent=96.0,
            secondary_reset_at=int(now + 3 * 24 * 3600),
            routing_policy="preserve",
        )
    ]

    result = select_account(states, now=now, routing_strategy="usage_weighted", traffic_class="opportunistic")

    assert result.account is None
    assert result.error_message == (
        "opportunistic burn window closed: preserve floor or stale usage data blocks opportunistic burn"
    )


def test_opportunistic_preserve_skips_when_short_window_floor_would_be_crossed():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "review",
            AccountStatus.ACTIVE,
            used_percent=92.0,
            reset_at=now + 3 * 3600,
            secondary_used_percent=20.0,
            secondary_reset_at=int(now + 3 * 24 * 3600),
            routing_policy="preserve",
        )
    ]

    result = select_account(states, now=now, routing_strategy="usage_weighted", traffic_class="opportunistic")

    assert result.account is None
    assert result.error_message == (
        "opportunistic burn window closed: preserve floor or stale usage data blocks opportunistic burn"
    )


def test_opportunistic_preserve_weekly_floor_decreases_near_reset_when_pace_is_behind():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "review",
            AccountStatus.ACTIVE,
            used_percent=30.0,
            reset_at=now + 3 * 3600,
            secondary_used_percent=90.0,
            secondary_reset_at=int(now + 5 * 3600),
            routing_policy="preserve",
        )
    ]

    result = select_account(states, now=now, routing_strategy="usage_weighted", traffic_class="opportunistic")

    assert result.account is not None
    assert result.account.account_id == "review"


def test_opportunistic_preserve_short_window_floor_remains_nonzero_near_weekly_reset():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "review",
            AccountStatus.ACTIVE,
            used_percent=96.0,
            reset_at=now + 30 * 60,
            secondary_used_percent=94.0,
            secondary_reset_at=int(now + 5 * 3600),
            routing_policy="preserve",
        )
    ]

    result = select_account(states, now=now, routing_strategy="usage_weighted", traffic_class="opportunistic")

    assert result.account is None
    assert result.error_message == (
        "opportunistic burn window closed: preserve floor or stale usage data blocks opportunistic burn"
    )


def test_select_account_skips_rate_limited_until_reset():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.RATE_LIMITED, used_percent=5.0, reset_at=int(now + 60)),
        AccountState("b", AccountStatus.ACTIVE, used_percent=10.0),
    ]
    result = select_account(states, now=now)
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_reports_pool_wide_usage_exhaustion_structurally():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "a",
            AccountStatus.RATE_LIMITED,
            used_percent=100.0,
            reset_at=int(now + 600),
            primary_reset_at=int(now + 60),
        ),
        AccountState(
            "b",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=100.0,
            reset_at=int(now + 7200),
            primary_reset_at=int(now + 3600),
        ),
        AccountState("paused", AccountStatus.PAUSED),
    ]

    result = select_account(states, now=now)

    assert result.account is None
    assert result.error_code == "usage_limit_reached"
    assert result.error_message == "Rate limit exceeded. Try again in 60s"
    assert result.resets_at == int(now + 60)


def test_select_account_fails_over_when_one_account_remains_usable():
    now = 1_700_000_000.0
    states = [
        AccountState("exhausted", AccountStatus.QUOTA_EXCEEDED, used_percent=100.0, reset_at=int(now + 3600)),
        AccountState("usable", AccountStatus.ACTIVE, used_percent=40.0),
    ]

    result = select_account(states, now=now)

    assert result.account is not None
    assert result.account.account_id == "usable"
    assert result.error_code is None
    assert result.error_message is None


def test_select_account_reports_secondary_usage_exhaustion_reset():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "a",
            AccountStatus.RATE_LIMITED,
            used_percent=10.0,
            secondary_used_percent=100.0,
            reset_at=int(now + 60),
            secondary_reset_at=int(now + 3600),
        )
    ]

    result = select_account(states, now=now)

    assert result.account is None
    assert result.error_code == "usage_limit_reached"
    assert result.error_message == "Rate limit exceeded. Try again in 300s"
    assert result.resets_at == int(now + 3600)


def test_select_account_omits_synthesized_primary_usage_reset():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "a",
            AccountStatus.RATE_LIMITED,
            used_percent=100.0,
            reset_at=int(now + 60),
            primary_reset_at=None,
        )
    ]

    result = select_account(states, now=now)

    assert result.account is None
    assert result.error_code == "usage_limit_reached"
    assert result.error_message == "Usage limit reached"
    assert result.resets_at is None


def test_select_account_waits_for_latest_exhausted_window_per_account():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "a",
            AccountStatus.RATE_LIMITED,
            used_percent=100.0,
            secondary_used_percent=100.0,
            reset_at=int(now + 600),
            primary_reset_at=int(now + 60),
            secondary_reset_at=int(now + 3600),
        ),
        AccountState(
            "b",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=100.0,
            reset_at=int(now + 7200),
            primary_reset_at=int(now + 7200),
        ),
    ]

    result = select_account(states, now=now)

    assert result.account is None
    assert result.error_code == "usage_limit_reached"
    assert result.error_message == "Rate limit exceeded. Try again in 300s"
    assert result.resets_at == int(now + 3600)


def test_select_account_requires_usage_window_evidence_for_quota_exhaustion():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.QUOTA_EXCEEDED, reset_at=int(now + 3600)),
    ]

    result = select_account(states, now=now)

    assert result.account is None
    assert result.error_code is None
    assert result.error_message == "Rate limit exceeded. Try again in 300s"


def test_select_account_can_disable_pool_usage_exhaustion_for_owner_scope():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "owner",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=100.0,
            reset_at=int(now + 3600),
        )
    ]

    result = select_account(states, now=now, allow_usage_exhaustion_error=False)

    assert result.account is None
    assert result.error_code is None
    assert result.error_message == "Rate limit exceeded. Try again in 300s"


@pytest.mark.parametrize("limit_state", [AccountUsageLimitState.DISABLED, AccountUsageLimitState.REACHED])
def test_budget_safe_selection_uses_full_scope_for_usage_exhaustion(limit_state: AccountUsageLimitState) -> None:
    now = time.time()
    cap_filtered_states = [
        AccountState(
            "exhausted",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=100.0,
            reset_at=int(now + 3600),
            usage_limit_state=limit_state,
        )
    ]
    full_scope_states = [
        AccountState(
            "capped-but-usable",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            reset_at=int(now + 3600),
        ),
        *cap_filtered_states,
    ]

    result = _select_account_preferring_budget_safe(
        cap_filtered_states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
        usage_exhaustion_states=full_scope_states,
    )

    assert result.account is None
    assert result.error_code is None
    assert result.error_message == "Rate limit exceeded. Try again in 300s"


@pytest.mark.parametrize("limit_state", [AccountUsageLimitState.DISABLED, AccountUsageLimitState.REACHED])
def test_budget_safe_capacity_selection_forwards_usage_exhaustion_controls(limit_state: AccountUsageLimitState) -> None:
    now = time.time()
    owner_scope = [
        AccountState(
            "owner",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=100.0,
            reset_at=int(now + 600),
            primary_reset_at=int(now + 3600),
            usage_limit_state=limit_state,
        )
    ]
    full_scope = [
        *owner_scope,
        AccountState(
            "pool-usable",
            AccountStatus.ACTIVE,
            used_percent=10.0,
        ),
    ]

    result = _select_account_preferring_budget_safe(
        owner_scope,
        prefer_earlier_reset=False,
        routing_strategy="capacity_weighted",
        budget_threshold_pct=95.0,
        allow_usage_exhaustion_error=False,
        usage_exhaustion_states=full_scope,
    )

    assert result.account is None
    assert result.error_code is None
    assert result.error_message == "Rate limit exceeded. Try again in 300s"


def test_opportunistic_budget_safe_selection_uses_full_scope_for_usage_exhaustion() -> None:
    now = time.time()
    cap_filtered_states = [
        AccountState(
            "exhausted",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=100.0,
            reset_at=int(now + 3600),
        )
    ]
    full_scope_states = [
        AccountState(
            "capped-but-usable",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            reset_at=int(now + 3600),
        ),
        *cap_filtered_states,
    ]

    result = _select_account_preferring_budget_safe(
        cap_filtered_states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
        traffic_class="opportunistic",
        usage_exhaustion_states=full_scope_states,
    )

    assert result.account is None
    assert result.error_code is None
    assert result.error_message == "Rate limit exceeded. Try again in 300s"


def test_select_account_uses_raw_priority_usage_for_exhaustion_evidence() -> None:
    now = 1_700_000_000.0
    states = [
        AccountState(
            "pressure-adjusted",
            AccountStatus.RATE_LIMITED,
            used_percent=100.0,
            priority_used_percent=98.0,
            reset_at=int(now + 60),
        )
    ]

    result = select_account(states, now=now)

    assert result.account is None
    assert result.error_code is None
    assert result.error_message == "No available accounts"


def test_select_account_does_not_treat_generic_rate_limit_as_usage_exhaustion():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.RATE_LIMITED, used_percent=5.0, reset_at=int(now + 60)),
        AccountState("b", AccountStatus.RATE_LIMITED, secondary_used_percent=10.0, reset_at=int(now + 120)),
    ]

    result = select_account(states, now=now)

    assert result.account is None
    assert result.error_code is None
    assert result.error_message == "No available accounts"


def test_select_account_does_not_misclassify_transient_backoff_as_usage_exhaustion():
    now = 1_700_000_000.0
    states = [
        AccountState("quota", AccountStatus.QUOTA_EXCEEDED, reset_at=int(now + 3600)),
        AccountState(
            "transient",
            AccountStatus.ACTIVE,
            error_count=3,
            last_error_at=now,
        ),
    ]

    result = select_account(states, now=now, allow_backoff_fallback=False)

    assert result.account is None
    assert result.error_code is None


def test_select_account_does_not_report_ignored_standard_quota_as_pool_exhaustion():
    now = 1_700_000_000.0
    state = AccountState("quota", AccountStatus.QUOTA_EXCEEDED, reset_at=int(now + 3600))

    result = select_account([state], now=now, ignore_standard_quota=True)

    assert result.account is not None
    assert result.account.account_id == "quota"


def test_select_account_excludes_per_account_standard_quota_bypass_from_pool_exhaustion():
    now = 1_700_000_000.0
    state = AccountState(
        "quota",
        AccountStatus.QUOTA_EXCEEDED,
        reset_at=int(now + 3600),
        cooldown_until=now + 30,
        ignore_standard_quota=True,
    )

    result = select_account([state], now=now)

    assert result.account is None
    assert result.error_code is None


def test_select_account_excludes_scoped_standard_quota_bypass_from_pool_exhaustion():
    now = 1_700_000_000.0
    state = AccountState(
        "quota",
        AccountStatus.QUOTA_EXCEEDED,
        reset_at=int(now + 3600),
        cooldown_until=now + 30,
    )

    result = select_account([state], now=now, bypass_quota_exceeded_account_ids={"quota"})

    assert result.account is None
    assert result.error_code is None


def test_select_account_reports_paused_and_deactivated_without_reauth_reason():
    states = [
        AccountState("paused", AccountStatus.PAUSED, used_percent=5.0),
        AccountState("deactivated", AccountStatus.DEACTIVATED, used_percent=5.0),
    ]

    result = select_account(states)

    assert result.account is None
    assert result.error_message == "All accounts are paused or deactivated"


def test_select_account_round_robin_prefers_least_recently_selected():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=90.0, last_selected_at=now - 2),
        AccountState("b", AccountStatus.ACTIVE, used_percent=10.0, last_selected_at=now - 30),
        AccountState("c", AccountStatus.ACTIVE, used_percent=5.0, last_selected_at=now - 5),
    ]
    result = select_account(states, now=now, routing_strategy="round_robin")
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_round_robin_prefers_never_selected():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=1.0, last_selected_at=now - 1),
        AccountState("b", AccountStatus.ACTIVE, used_percent=99.0, last_selected_at=None),
    ]
    result = select_account(states, now=now, routing_strategy="round_robin")
    assert result.account is not None
    assert result.account.account_id == "b"


def _round_robin_tie_pool() -> list[AccountState]:
    # Five accounts that are exactly tied on the round-robin primary keys:
    # no planner cost and never-selected (last_selected_at is None -> 0.0). The
    # only differentiator is the final tie-break.
    return [AccountState(f"acct-{i}", AccountStatus.ACTIVE, used_percent=10.0) for i in range(1, 6)]


def _round_robin_winner(salt: str, *, now: float) -> str:
    result = select_account(_round_robin_tie_pool(), now=now, routing_strategy="round_robin", replica_salt=salt)
    assert result.account is not None
    return result.account.account_id


def test_round_robin_distinct_salts_decorrelate_exact_tie():
    now = 1_700_000_000.0

    winner_a = select_account(
        _round_robin_tie_pool(), now=now, routing_strategy="round_robin", replica_salt="replica-a"
    ).account
    winner_b = select_account(
        _round_robin_tie_pool(), now=now, routing_strategy="round_robin", replica_salt="replica-b"
    ).account

    assert winner_a is not None and winner_b is not None
    # Two replicas with distinct salts break the exact tie toward different
    # accounts instead of both herding onto the lexicographically-first account.
    assert winner_a.account_id != winner_b.account_id
    # Pre-change the final tie-break was ``account_id`` alone, so every replica
    # (any salt) selected "acct-1"; this asserts the second replica no longer
    # herds onto that account.
    assert winner_b.account_id == "acct-2"
    assert {winner_a.account_id, winner_b.account_id} <= {f"acct-{i}" for i in range(1, 6)}


def test_round_robin_many_salts_spread_across_pool():
    now = 1_700_000_000.0
    winners = {_round_robin_winner(f"replica-{i}", now=now) for i in range(12)}
    # A herd (pre-change behavior) would collapse to a single account; the salt
    # spreads exact-tie winners across multiple equally-good accounts.
    assert len(winners) > 1


def test_round_robin_salt_does_not_change_primary_ordering():
    now = 1_700_000_000.0
    for salt in ("replica-a", "replica-b", "replica-c"):
        states = [
            AccountState("a", AccountStatus.ACTIVE, used_percent=90.0, last_selected_at=now - 2),
            AccountState("b", AccountStatus.ACTIVE, used_percent=10.0, last_selected_at=now - 30),
            AccountState("c", AccountStatus.ACTIVE, used_percent=5.0, last_selected_at=now - 5),
        ]
        result = select_account(states, now=now, routing_strategy="round_robin", replica_salt=salt)
        assert result.account is not None
        # Least-recently-selected wins regardless of salt: primary ordering is
        # untouched, only genuine ties are decorrelated.
        assert result.account.account_id == "b"


def test_round_robin_salt_respects_planner_cost_before_tie_break():
    now = 1_700_000_000.0
    states = _round_robin_tie_pool()
    # Give one otherwise-tied account the lowest planner cost; it must win under
    # any salt because planner cost precedes the decorrelated tie-break.
    for salt in ("replica-a", "replica-b", "replica-z"):
        result = select_account(
            states,
            now=now,
            routing_strategy="round_robin",
            replica_salt=salt,
            routing_costs={"acct-4": RoutingCost(total=-1.0, reason="cheapest")},
        )
        assert result.account is not None
        assert result.account.account_id == "acct-4"


def test_round_robin_single_replica_deterministic():
    now = 1_700_000_000.0
    winners = {_round_robin_winner("replica-fixed", now=now) for _ in range(20)}
    # A fixed salt is stable per call, so a single replica selects the same
    # account every time (no random per-call jitter).
    assert len(winners) == 1


def test_round_robin_salt_precedence_explicit_over_configured():
    from app.core.balancer import configure_replica_salt

    now = 1_700_000_000.0
    try:
        configure_replica_salt("replica-a")
        # No explicit salt -> configured process salt is used (== replica-a).
        configured = select_account(_round_robin_tie_pool(), now=now, routing_strategy="round_robin").account
        explicit_same = select_account(
            _round_robin_tie_pool(), now=now, routing_strategy="round_robin", replica_salt="replica-a"
        ).account
        # Explicit salt wins over the configured process salt.
        explicit_other = select_account(
            _round_robin_tie_pool(), now=now, routing_strategy="round_robin", replica_salt="replica-b"
        ).account
        assert configured is not None and explicit_same is not None and explicit_other is not None
        assert configured.account_id == explicit_same.account_id == "acct-1"
        assert explicit_other.account_id == "acct-2"
    finally:
        configure_replica_salt(None)


def test_select_account_single_account_returns_selected_candidate():
    states = [
        AccountState("selected", AccountStatus.ACTIVE, used_percent=10.0, secondary_used_percent=20.0),
    ]
    result = select_account(states, routing_strategy="single_account")
    assert result.account is not None
    assert result.account.account_id == "selected"


def test_select_account_single_account_uses_active_candidate_even_if_local_usage_exhausted():
    states = [
        AccountState("selected", AccountStatus.ACTIVE, used_percent=100.0, secondary_used_percent=20.0),
    ]
    result = select_account(states, routing_strategy="single_account")
    assert result.account is not None
    assert result.account.account_id == "selected"


def test_select_account_sequential_drain_uses_lowest_capacity_first_until_exhausted():
    states = [
        AccountState(
            "pro", AccountStatus.ACTIVE, used_percent=0.0, secondary_used_percent=0.0, capacity_credits=50_400.0
        ),
        AccountState(
            "plus", AccountStatus.ACTIVE, used_percent=0.0, secondary_used_percent=0.0, capacity_credits=7_560.0
        ),
        AccountState(
            "free", AccountStatus.ACTIVE, used_percent=95.0, secondary_used_percent=95.0, capacity_credits=1_134.0
        ),
    ]
    result = select_account(states, routing_strategy="sequential_drain")
    assert result.account is not None
    assert result.account.account_id == "free"


def test_select_account_sequential_drain_keeps_lowest_capacity_active_candidate_when_local_usage_exhausted():
    states = [
        AccountState(
            "free", AccountStatus.ACTIVE, used_percent=100.0, secondary_used_percent=99.0, capacity_credits=1_134.0
        ),
        AccountState(
            "plus", AccountStatus.ACTIVE, used_percent=0.0, secondary_used_percent=0.0, capacity_credits=7_560.0
        ),
        AccountState(
            "pro", AccountStatus.ACTIVE, used_percent=0.0, secondary_used_percent=0.0, capacity_credits=50_400.0
        ),
    ]
    result = select_account(states, routing_strategy="sequential_drain")
    assert result.account is not None
    assert result.account.account_id == "free"


def test_select_account_sequential_drain_does_not_switch_on_draining_health_tier():
    states = [
        AccountState(
            "free",
            AccountStatus.ACTIVE,
            used_percent=90.0,
            secondary_used_percent=90.0,
            health_tier=1,
            capacity_credits=1_134.0,
        ),
        AccountState(
            "plus",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            secondary_used_percent=0.0,
            health_tier=0,
            capacity_credits=7_560.0,
        ),
    ]
    result = select_account(states, routing_strategy="sequential_drain")
    assert result.account is not None
    assert result.account.account_id == "free"


def test_select_account_sequential_drain_stable_with_equal_capacity_accounts():
    states = [
        AccountState(
            "plus-a", AccountStatus.ACTIVE, used_percent=0.0, secondary_used_percent=0.0, capacity_credits=7_560.0
        ),
        AccountState(
            "plus-b", AccountStatus.ACTIVE, used_percent=0.0, secondary_used_percent=0.0, capacity_credits=7_560.0
        ),
    ]
    first = select_account(states, routing_strategy="sequential_drain")
    second = select_account(list(reversed(states)), routing_strategy="sequential_drain")
    assert first.account is not None
    assert second.account is not None
    assert first.account.account_id == second.account.account_id


def test_select_account_reset_drain_prefers_nearest_weekly_reset_with_remaining_quota():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "soon-5h-late-weekly",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            reset_at=int(now + 300),
            secondary_reset_at=int(now + 5 * 24 * 3600),
        ),
        AccountState(
            "later-5h-soon-weekly",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            secondary_used_percent=20.0,
            reset_at=int(now + 7200),
            secondary_reset_at=int(now + 2 * 24 * 3600),
        ),
        AccountState(
            "middle",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            secondary_used_percent=0.0,
            reset_at=int(now + 1800),
            secondary_reset_at=int(now + 3 * 24 * 3600),
        ),
    ]
    result = select_account(states, now=now, routing_strategy="reset_drain")
    assert result.account is not None
    assert result.account.account_id == "later-5h-soon-weekly"


def test_select_account_reset_drain_skips_exhausted_nearest_reset_account():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "soon-exhausted",
            AccountStatus.ACTIVE,
            used_percent=100.0,
            secondary_used_percent=10.0,
            secondary_reset_at=int(now + 300),
        ),
        AccountState(
            "next",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            secondary_used_percent=0.0,
            secondary_reset_at=int(now + 1800),
        ),
    ]
    result = select_account(states, now=now, routing_strategy="reset_drain")
    assert result.account is not None
    assert result.account.account_id == "next"


@pytest.mark.parametrize("soon_seconds,later_seconds", [(2 * 3600, 20 * 3600), (3599, 3600)])
def test_select_account_reset_drain_prefers_earlier_hour_over_more_remaining_quota(soon_seconds, later_seconds):
    now = 1_700_000_000.0
    states = [
        AccountState(
            "later-high-left",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            secondary_reset_at=int(now + later_seconds),
        ),
        AccountState(
            "soon-low-left",
            AccountStatus.ACTIVE,
            used_percent=90.0,
            secondary_used_percent=90.0,
            secondary_reset_at=int(now + soon_seconds),
        ),
    ]
    result = select_account(states, now=now, routing_strategy="reset_drain")
    assert result.account is not None
    assert result.account.account_id == "soon-low-left"


def test_select_account_reset_drain_drains_highest_remaining_inside_same_reset_bucket():
    now = 1_700_000_000.0
    reset_at = int(now + 300)
    states = [
        AccountState(
            "low-left",
            AccountStatus.ACTIVE,
            used_percent=90.0,
            secondary_used_percent=90.0,
            secondary_reset_at=reset_at,
        ),
        AccountState(
            "high-left",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            secondary_reset_at=reset_at,
        ),
    ]
    result = select_account(states, now=now, routing_strategy="reset_drain")
    assert result.account is not None
    assert result.account.account_id == "high-left"


def test_select_account_reset_drain_uses_hour_bucket_before_exact_reset_time():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "soon-low-left",
            AccountStatus.ACTIVE,
            used_percent=95.0,
            secondary_used_percent=95.0,
            secondary_reset_at=int(now + 300),
        ),
        AccountState(
            "later-high-left",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            secondary_reset_at=int(now + 1800),
        ),
    ]
    result = select_account(states, now=now, routing_strategy="reset_drain")
    assert result.account is not None
    assert result.account.account_id == "later-high-left"


def test_select_account_reset_drain_falls_back_to_primary_reset_when_weekly_unknown():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "late-primary", AccountStatus.ACTIVE, used_percent=0.0, secondary_used_percent=0.0, reset_at=int(now + 1800)
        ),
        AccountState(
            "soon-primary", AccountStatus.ACTIVE, used_percent=0.0, secondary_used_percent=0.0, reset_at=int(now + 300)
        ),
    ]
    result = select_account(states, now=now, routing_strategy="reset_drain")
    assert result.account is not None
    assert result.account.account_id == "soon-primary"


@pytest.mark.parametrize("reset_offset", [None, 0, -1])
def test_select_account_reset_drain_prefers_future_reset_over_unknown_or_expired_reset(reset_offset):
    now = 1_700_000_000.0
    states = [
        AccountState(
            "unknown-high-left",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            secondary_reset_at=None if reset_offset is None else int(now + reset_offset),
        ),
        AccountState(
            "known-low-left",
            AccountStatus.ACTIVE,
            used_percent=90.0,
            secondary_used_percent=90.0,
            secondary_reset_at=int(now + 20 * 3600),
        ),
    ]
    result = select_account(states, now=now, routing_strategy="reset_drain")
    assert result.account is not None
    assert result.account.account_id == "known-low-left"


def test_handle_rate_limit_sets_reset_at_from_message(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_rate_limit(state, {"message": "Try again in 1.5s"})
    assert state.status == AccountStatus.RATE_LIMITED
    assert state.cooldown_until is not None
    assert state.cooldown_until == pytest.approx(now + 1.5)


def test_handle_rate_limit_uses_backoff_when_no_delay(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    monkeypatch.setattr("app.core.balancer.logic.backoff_seconds", lambda _: 0.2)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_rate_limit(state, {"message": "Rate limit exceeded."})
    assert state.status == AccountStatus.RATE_LIMITED
    assert state.cooldown_until is not None
    assert state.cooldown_until == pytest.approx(now + 0.2)


def test_handle_rate_limit_persists_floored_deadline_without_reset_metadata(monkeypatch):
    # Regression: a metadata-free 429 must persist a reset_at deadline so a
    # peer replica sharing the database cannot flip the account back to
    # ACTIVE while the cooldown is running. The sub-second backoff is floored
    # at RATE_LIMITED_MIN_COOLDOWN_SECONDS for the persisted deadline only.
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    monkeypatch.setattr("app.core.balancer.logic.backoff_seconds", lambda _: 0.2)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_rate_limit(state, {"message": "Rate limit exceeded."})
    assert state.status == AccountStatus.RATE_LIMITED
    assert state.blocked_at == pytest.approx(now)
    assert state.reset_at == pytest.approx(now + RATE_LIMITED_MIN_COOLDOWN_SECONDS)
    # Local cooldown keeps the raw backoff so the marking replica's own
    # recovery gates are unchanged.
    assert state.cooldown_until == pytest.approx(now + 0.2)


def test_handle_rate_limit_persists_retry_after_deadline_verbatim(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_rate_limit(state, {"message": "Try again in 20m"})
    assert state.reset_at == pytest.approx(now + 1200.0)
    assert state.cooldown_until == pytest.approx(now + 1200.0)


def test_handle_rate_limit_short_retry_after_deadline_rounds_up_for_persistence(monkeypatch):
    # Regression: the persistence path writes ``int(state.reset_at)``, so a
    # short or fractional Retry-After hint near a second boundary used to
    # truncate to a timestamp already elapsed for peer replicas, dropping the
    # hinted cooldown entirely. The persisted deadline must round UP.
    now = 1_700_000_000.9
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_rate_limit(state, {"message": "Try again in 500ms"})
    assert state.reset_at is not None
    assert state.reset_at == 1_700_000_002.0  # ceil(now + 0.5), not int(now + 0.5) == 1_700_000_001
    # The peer-visible integer deadline stays in the future.
    assert int(state.reset_at) > now
    # Local cooldown keeps the raw hint so the marking replica's own recovery
    # gates are unchanged.
    assert state.cooldown_until == pytest.approx(now + 0.5)


def test_handle_rate_limit_upstream_reset_metadata_still_wins(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_rate_limit(state, {"message": "Rate limit exceeded.", "resets_in_seconds": 600})
    assert state.reset_at == pytest.approx(now + 600.0)


def test_handle_rate_limit_accepts_plausible_absolute_reset_metadata(monkeypatch):
    now = 1_700_000_000.0
    reset_at = now + 30 * 24 * 3600 + 0.25
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)

    handle_rate_limit(state, {"message": "Rate limit exceeded.", "resets_at": reset_at})

    assert state.reset_at == 1_702_592_001


def test_handle_rate_limit_rejects_implausible_absolute_reset_metadata(monkeypatch):
    # Production incident shape: this value maps to January 2446 and must not
    # pin the account until then. With no other usable hint, the durable reset
    # falls back to the existing minimum peer-visible cooldown.
    now = 1_784_146_959.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    monkeypatch.setattr("app.core.balancer.logic.backoff_seconds", lambda _: 0.2)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)

    handle_rate_limit(state, {"message": "Rate limit exceeded.", "resets_at": 15_023_672_358})

    assert state.reset_at == now + RATE_LIMITED_MIN_COOLDOWN_SECONDS
    assert state.cooldown_until == pytest.approx(now + 0.2)


def test_handle_rate_limit_uses_valid_relative_reset_after_invalid_absolute(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)

    handle_rate_limit(
        state,
        {
            "message": "Rate limit exceeded.",
            "resets_at": 15_023_672_358,
            "resets_in_seconds": 600.25,
        },
    )

    assert state.reset_at == 1_700_000_601


@pytest.mark.parametrize("reset_at", [float("nan"), float("inf"), -float("inf"), 1_699_999_999.0])
def test_handle_rate_limit_rejects_nonfinite_and_elapsed_reset_metadata(monkeypatch, reset_at):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    monkeypatch.setattr("app.core.balancer.logic.backoff_seconds", lambda _: 0.2)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)

    handle_rate_limit(state, {"message": "Rate limit exceeded.", "resets_at": reset_at})

    assert state.reset_at == now + RATE_LIMITED_MIN_COOLDOWN_SECONDS


def test_handle_rate_limit_rejects_oversized_integer_metadata_without_overflow(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    monkeypatch.setattr("app.core.balancer.logic.backoff_seconds", lambda _: 0.2)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)

    handle_rate_limit(
        state,
        {
            "message": "Rate limit exceeded.",
            "resets_at": 10**309,
            "resets_in_seconds": 10**309,
        },
    )

    assert state.reset_at == now + RATE_LIMITED_MIN_COOLDOWN_SECONDS


@pytest.mark.parametrize("metadata_key", ["resets_at", "resets_in_seconds"])
def test_handle_rate_limit_horizon_edge_remains_valid_after_rounding(monkeypatch, metadata_key):
    now = 1_700_000_000.9
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    metadata_value = (
        now + RATE_LIMIT_RESET_MAX_HORIZON_SECONDS
        if metadata_key == "resets_at"
        else RATE_LIMIT_RESET_MAX_HORIZON_SECONDS
    )

    handle_rate_limit(state, {metadata_key: metadata_value})

    expected = int(now + RATE_LIMIT_RESET_MAX_HORIZON_SECONDS) + 1
    assert state.reset_at == expected
    assert plausible_rate_limit_reset_at(state.reset_at, now=now) == float(expected)


def test_handle_rate_limit_cooldown_honors_word_unit_hint(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_rate_limit(state, {"message": "Try again in 2 minutes"})
    assert state.cooldown_until is not None
    assert state.cooldown_until - now == pytest.approx(120.0)


def test_handle_rate_limit_cooldown_honors_compact_hint_and_selection_skips_account(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    rate_limited = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    fallback = AccountState("b", AccountStatus.ACTIVE, used_percent=10.0)

    handle_rate_limit(rate_limited, {"message": "Please try again in 6m0s."})

    assert rate_limited.cooldown_until is not None
    assert rate_limited.cooldown_until - now == pytest.approx(360.0)
    result = select_account([rate_limited, fallback], now=now)
    assert result.account is fallback


def test_handle_rate_limit_cooldown_honors_minute_hint_and_selection_skips_account(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    rate_limited = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    fallback = AccountState("b", AccountStatus.ACTIVE, used_percent=10.0)

    handle_rate_limit(rate_limited, {"message": "Try again in 20m"})

    assert rate_limited.cooldown_until is not None
    assert rate_limited.cooldown_until - now == pytest.approx(1200.0)
    result = select_account([rate_limited, fallback], now=now)
    assert result.account is fallback


def test_handle_rate_limit_cooldown_ignores_unsupported_longer_unit(monkeypatch):
    # Regression for the externally failing product path: an unsupported word
    # whose prefix is a real unit ("month" -> "m") must not be mis-read as a
    # minute hint and persisted as a 60s cooldown. It has no usable hint, so the
    # cooldown must fall back to backoff instead of a bogus parsed delay.
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    monkeypatch.setattr("app.core.balancer.logic.backoff_seconds", lambda _: 0.2)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_rate_limit(state, {"message": "Try again in 1 month"})
    # backoff (0.2), not a bogus 60s parsed from the "m" in "month".
    assert state.cooldown_until is not None
    assert state.cooldown_until - now == pytest.approx(0.2)


def test_select_account_skips_cooldown_until_expired():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=5.0, cooldown_until=now + 60),
        AccountState("b", AccountStatus.ACTIVE, used_percent=10.0),
    ]
    result = select_account(states, now=now)
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_resets_error_count_when_cooldown_expires():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        cooldown_until=now - 1,
        last_error_at=now - 10,
        error_count=4,
    )
    result = select_account([state], now=now)
    assert result.account is not None
    assert state.cooldown_until is None
    assert state.last_error_at is None
    assert state.error_count == 0


def test_select_account_reports_cooldown_wait_time():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=5.0, cooldown_until=now + 30),
        AccountState("b", AccountStatus.ACTIVE, used_percent=10.0, cooldown_until=now + 60),
    ]
    result = select_account(states, now=now)
    assert result.account is None
    assert result.error_message is not None
    assert "Try again in" in result.error_message


def test_select_account_caps_quota_exceeded_retry_hint():
    now = 1_700_000_000.0
    far_future_reset = int(now + 89_872)
    states = [
        AccountState(
            "a",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=100.0,
            reset_at=far_future_reset,
            primary_reset_at=far_future_reset,
        ),
        AccountState(
            "b",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=100.0,
            reset_at=int(now + 271_819),
            primary_reset_at=int(now + 271_819),
        ),
    ]
    result = select_account(states, now=now)
    assert result.account is None
    assert result.error_message == "Rate limit exceeded. Try again in 300s"
    # The underlying state values are intentionally not clamped — only the
    # surfaced hint is.
    assert states[0].reset_at == far_future_reset


def test_select_account_preserves_short_quota_exceeded_retry_hint():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "a",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=100.0,
            reset_at=int(now + 60),
            primary_reset_at=int(now + 60),
        ),
    ]
    result = select_account(states, now=now)
    assert result.account is None
    assert result.error_message == "Rate limit exceeded. Try again in 60s"


def test_select_account_caps_cooldown_retry_hint():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "a",
            AccountStatus.ACTIVE,
            used_percent=5.0,
            cooldown_until=now + 86_400,
        ),
    ]
    result = select_account(states, now=now)
    assert result.account is None
    assert result.error_message == "Rate limit exceeded. Try again in 300s"
    assert states[0].cooldown_until == now + 86_400


def test_apply_usage_quota_sets_fallback_reset_from_evaluation_time():
    now = 1_700_000_000.0
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.ACTIVE,
        primary_used=100.0,
        primary_reset=None,
        primary_window_minutes=1,
        runtime_reset=None,
        secondary_used=None,
        secondary_reset=None,
        now=now,
    )
    assert status == AccountStatus.RATE_LIMITED
    assert used_percent == 100.0
    assert reset_at is not None
    assert reset_at == pytest.approx(now + 60.0)


def test_usage_recency_uses_injected_evaluation_time() -> None:
    clock = VirtualClock(epoch_value=2_000_000_000.0)
    recent_window_seconds = usage_freshness_horizon_seconds()
    recent = datetime.fromtimestamp(clock.time() - recent_window_seconds + 1.0, tz=timezone.utc)
    stale = datetime.fromtimestamp(clock.time() - recent_window_seconds - 1.0, tz=timezone.utc)

    assert usage_entry_is_recent_enough(recent, now=clock.time())
    assert not usage_entry_is_recent_enough(stale, now=clock.time())


def test_apply_usage_quota_secondary_exhausted_without_credits_sets_quota_exceeded():
    secondary_reset = 1_700_000_000
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.ACTIVE,
        primary_used=40.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=None,
        secondary_used=100.0,
        secondary_reset=secondary_reset,
        credits_has=False,
        credits_unlimited=False,
        credits_balance=0.0,
    )
    assert status == AccountStatus.QUOTA_EXCEEDED
    assert used_percent == 100.0
    assert reset_at == secondary_reset


def test_apply_usage_quota_preserves_explicit_quota_when_fresh_secondary_usage_is_still_exhausted():
    secondary_reset = 1_700_003_600
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.QUOTA_EXCEEDED,
        primary_used=15.0,
        primary_reset=None,
        primary_window_minutes=300,
        runtime_reset=None,
        secondary_used=100.0,
        secondary_reset=secondary_reset,
        credits_has=False,
        credits_unlimited=False,
        credits_balance=0.0,
        infer_status_from_usage=False,
    )

    assert status == AccountStatus.QUOTA_EXCEEDED
    assert used_percent == 100.0
    assert reset_at == secondary_reset


def test_apply_usage_quota_secondary_exhausted_with_credits_reactivates_account():
    future_reset = 1_700_000_000.0
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.QUOTA_EXCEEDED,
        primary_used=40.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=future_reset,
        secondary_used=100.0,
        secondary_reset=int(future_reset),
        credits_has=False,
        credits_unlimited=False,
        credits_balance=25.0,
    )
    assert status == AccountStatus.ACTIVE
    assert used_percent == 40.0
    assert reset_at is None


def test_handle_quota_exceeded_sets_used_percent_and_cooldown():
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_quota_exceeded(state, {})
    assert state.status == AccountStatus.QUOTA_EXCEEDED
    assert state.used_percent == 100.0
    assert state.cooldown_until is not None


def test_handle_quota_exceeded_rejects_implausible_reset_metadata(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)

    handle_quota_exceeded(state, {"resets_at": 15_023_672_358})

    assert state.status == AccountStatus.QUOTA_EXCEEDED
    assert state.reset_at == int(now + 3600)


def test_handle_permanent_failure_sets_reason():
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_permanent_failure(state, "refresh_token_expired")
    assert state.status == AccountStatus.REAUTH_REQUIRED
    assert state.deactivation_reason is not None


def test_handle_permanent_failure_sets_reauth_required_for_token_invalidated():
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_permanent_failure(state, "token_invalidated")
    assert state.status == AccountStatus.REAUTH_REQUIRED
    assert state.deactivation_reason == "Authentication token invalidated - re-login required"


def test_handle_permanent_failure_sets_reauth_required_for_token_revoked():
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_permanent_failure(state, "token_revoked")
    assert state.status == AccountStatus.REAUTH_REQUIRED
    assert state.deactivation_reason == "Authentication token revoked - re-login required"


def test_select_account_skips_reauth_account_with_revoked_access_token():
    revoked = AccountState(
        "revoked",
        AccountStatus.REAUTH_REQUIRED,
        deactivation_reason="Authentication token revoked - re-login required",
    )
    healthy = AccountState("healthy", AccountStatus.ACTIVE)

    no_fallback = select_account([revoked])
    assert no_fallback.account is None

    result = select_account([revoked, healthy])

    assert result.account is not None
    assert result.account.account_id == "healthy"


def test_select_account_admits_backoff_fallback_when_other_account_is_reason_blocked():
    now = 1_700_000_000.0
    revoked_active = AccountState(
        "revoked-active",
        AccountStatus.ACTIVE,
        deactivation_reason="Authentication token revoked - re-login required",
    )
    backed_off = AccountState(
        "backed-off",
        AccountStatus.ACTIVE,
        error_count=ERROR_BACKOFF_THRESHOLD,
        last_error_at=now - 5.0,
    )

    assert select_account([revoked_active], now=now).account is None

    result = select_account([revoked_active, backed_off], now=now)

    assert result.account is not None
    assert result.account.account_id == "backed-off"


def test_select_account_keeps_reauth_account_with_only_revoked_refresh_token():
    refresh_revoked = AccountState(
        "refresh-revoked",
        AccountStatus.REAUTH_REQUIRED,
        deactivation_reason="Refresh token was revoked - re-login required",
    )

    result = select_account([refresh_revoked])

    assert result.account is not None
    assert result.account.account_id == "refresh-revoked"


def test_handle_permanent_failure_blocks_routing_for_token_expired_despite_future_expiry():
    now = 1_700_000_000.0
    expired_early = AccountState(
        "expired-early",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        access_token_expires_at=now + 86_400.0,
    )
    handle_permanent_failure(expired_early, "token_expired")
    assert expired_early.status == AccountStatus.REAUTH_REQUIRED
    assert expired_early.deactivation_reason == "Authentication token expired - re-login required"
    assert expired_early.blocks_routing is True

    refresh_only = AccountState(
        "refresh-only",
        AccountStatus.REAUTH_REQUIRED,
        used_percent=50.0,
        deactivation_reason="Refresh token expired - re-login required",
        access_token_expires_at=now + 86_400.0,
    )
    healthy = AccountState("healthy", AccountStatus.ACTIVE, used_percent=80.0)

    only_expired = select_account([expired_early], now=now)
    assert only_expired.account is None
    assert only_expired.error_message == "All accounts require re-authentication"

    picked_healthy = select_account([expired_early, healthy], now=now)
    assert picked_healthy.account is not None
    assert picked_healthy.account.account_id == "healthy"

    picked_refresh_only = select_account([expired_early, refresh_only], now=now)
    assert picked_refresh_only.account is not None
    assert picked_refresh_only.account.account_id == "refresh-only"


def test_effective_forced_refresh_permanent_code_preserves_upstream_token_rejection():
    assert permanent_failure_code_blocks_routing("token_expired") is True
    assert permanent_failure_code_blocks_routing("refresh_token_expired") is False
    assert (
        effective_forced_refresh_permanent_code(
            "refresh_token_invalidated",
            upstream_error_code="token_expired",
        )
        == "token_expired"
    )
    assert (
        effective_forced_refresh_permanent_code(
            "refresh_token_invalidated",
            upstream_error_code="invalid_api_key",
        )
        == "refresh_token_invalidated"
    )
    assert (
        effective_forced_refresh_permanent_code(
            "account_deactivated",
            upstream_error_code="token_expired",
        )
        == "account_deactivated"
    )


def test_handle_permanent_failure_sets_reason_for_account_deactivated():
    state = AccountState("a", AccountStatus.ACTIVE, used_percent=5.0)
    handle_permanent_failure(state, "account_deactivated")
    assert state.status == AccountStatus.DEACTIVATED
    assert state.deactivation_reason == "Account has been deactivated"


def test_handle_permanent_failure_scopes_deactivated_workspace_to_its_record():
    unavailable = AccountState("workspace_a", AccountStatus.ACTIVE, used_percent=5.0)
    healthy = AccountState("workspace_b", AccountStatus.ACTIVE, used_percent=5.0)
    handle_permanent_failure(unavailable, "deactivated_workspace")
    assert unavailable.status == AccountStatus.DEACTIVATED
    assert unavailable.deactivation_reason == "Workspace has been deactivated"
    assert healthy.status == AccountStatus.ACTIVE
    assert healthy.deactivation_reason is None


def test_apply_usage_quota_respects_runtime_reset_for_quota_exceeded(monkeypatch):
    now = 1_700_000_000.0
    future = now + 3600.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    # Normally 50% used would reset it to ACTIVE, but runtime_reset is in future
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.QUOTA_EXCEEDED,
        primary_used=50.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=future,
        secondary_used=None,
        secondary_reset=None,
    )
    assert status == AccountStatus.QUOTA_EXCEEDED
    assert used_percent == 50.0
    assert reset_at == future


@pytest.mark.parametrize(
    ("status", "primary_used", "secondary_used"),
    [
        (AccountStatus.QUOTA_EXCEEDED, None, 50.0),
        (AccountStatus.RATE_LIMITED, 50.0, None),
        (AccountStatus.RATE_LIMITED, None, 50.0),
    ],
)
def test_apply_usage_quota_uses_explicit_evaluation_time_for_runtime_recovery(
    status: AccountStatus,
    primary_used: float | None,
    secondary_used: float | None,
) -> None:
    clock = VirtualClock(epoch_value=2_000_000_000.0)

    recovered, _, reset_at = apply_usage_quota(
        status=status,
        primary_used=primary_used,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=clock.time() - 1.0,
        secondary_used=secondary_used,
        secondary_reset=None,
        now=clock.time(),
    )
    blocked, _, blocked_reset_at = apply_usage_quota(
        status=status,
        primary_used=primary_used,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=clock.time() + 1.0,
        secondary_used=secondary_used,
        secondary_reset=None,
        now=clock.time(),
    )

    assert recovered == AccountStatus.ACTIVE
    assert reset_at is None
    assert blocked == status
    assert blocked_reset_at == clock.time() + 1.0


def test_state_from_account_passes_injected_time_to_runtime_recovery() -> None:
    clock = VirtualClock(epoch_value=2_000_000_000.0)
    account = _make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=int(clock.time() - 1.0))

    state = _state_from_account(
        account=account,
        primary_entry=_make_test_usage(window="primary", used_percent=50.0),
        secondary_entry=None,
        runtime=RuntimeState(reset_at=clock.time() - 1.0),
        now=clock.time(),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.reset_at is None


def test_apply_usage_quota_respects_runtime_reset_for_rate_limited(monkeypatch):
    now = 1_700_000_000.0
    future = now + 3600.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    # Normally 50% used would reset it to ACTIVE, but runtime_reset is in future
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.RATE_LIMITED,
        primary_used=50.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=future,
        secondary_used=None,
        secondary_reset=None,
    )
    assert status == AccountStatus.RATE_LIMITED
    assert used_percent == 50.0
    assert reset_at == future


def test_apply_usage_quota_resets_to_active_if_runtime_reset_expired(monkeypatch):
    now = 1_700_000_000.0
    past = now - 3600.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.RATE_LIMITED,
        primary_used=50.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=past,
        secondary_used=None,
        secondary_reset=None,
    )
    assert status == AccountStatus.ACTIVE
    assert used_percent == 50.0
    assert reset_at is None


def test_select_account_resets_used_percent_when_rate_limit_expires():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.RATE_LIMITED,
        used_percent=100.0,
        reset_at=now - 10,
    )

    result = select_account([state], now=now)

    assert result.account is not None
    assert state.status == AccountStatus.ACTIVE
    assert state.used_percent == 0.0
    assert state.reset_at is None


def test_select_account_resets_secondary_used_percent_when_quota_exceeded_expires():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.QUOTA_EXCEEDED,
        used_percent=100.0,
        secondary_used_percent=100.0,
        reset_at=now - 10,
    )

    result = select_account([state], now=now)

    assert result.account is not None
    assert state.status == AccountStatus.ACTIVE
    assert state.used_percent == 0.0
    assert state.secondary_used_percent == 0.0
    assert state.reset_at is None


def test_apply_usage_quota_clears_quota_exceeded_when_runtime_reset_is_none(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.QUOTA_EXCEEDED,
        primary_used=30.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=None,
        secondary_used=5.0,
        secondary_reset=int(now + 3600),
    )
    assert status == AccountStatus.ACTIVE
    assert used_percent == 30.0
    assert reset_at is None


def test_apply_usage_quota_clears_rate_limited_when_runtime_reset_is_none(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.RATE_LIMITED,
        primary_used=10.0,
        primary_reset=int(now + 3600),
        primary_window_minutes=60,
        runtime_reset=None,
        secondary_used=None,
        secondary_reset=None,
    )
    assert status == AccountStatus.ACTIVE
    assert used_percent == 10.0
    assert reset_at is None


def test_quota_exceeded_cooldown_blocks_selection_despite_low_usage():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        cooldown_until=now + 120.0,
    )
    result = select_account([state], now=now)
    assert result.account is None


def test_quota_exceeded_cooldown_allows_selection_after_expiry():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        cooldown_until=now - 1.0,
    )
    result = select_account([state], now=now)
    assert result.account is not None
    assert result.account.account_id == "a"


def test_bypass_quota_exceeded_keeps_account_in_pool():
    """When bypass_quota_exceeded=True, a QUOTA_EXCEEDED account should not be filtered out."""
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.QUOTA_EXCEEDED,
        used_percent=100.0,
        reset_at=int(now) + 3600,
    )
    # Default (bypass=False) → account is excluded.
    result_default = select_account([state], now=now)
    assert result_default.account is None

    # With bypass=True → account stays in the pool.
    result_bypass = select_account([state], now=now, bypass_quota_exceeded=True)
    assert result_bypass.account is not None
    assert result_bypass.account.account_id == "a"


def test_bypass_quota_exceeded_still_recovers_expired_quota_state():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.QUOTA_EXCEEDED,
        used_percent=100.0,
        secondary_used_percent=100.0,
        reset_at=int(now) - 1,
    )

    result = select_account([state], now=now, bypass_quota_exceeded=True)

    assert result.account is not None
    assert result.account.account_id == "a"
    assert state.status == AccountStatus.ACTIVE
    assert state.used_percent == 0.0
    assert state.secondary_used_percent == 0.0
    assert state.reset_at is None


def test_bypass_quota_exceeded_does_not_bypass_error_backoff_fallback():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.QUOTA_EXCEEDED,
        used_percent=100.0,
        reset_at=int(now) + 3600,
        error_count=3,
        last_error_at=now - 1.0,
    )

    result = select_account(
        [state],
        now=now,
        allow_backoff_fallback=True,
        bypass_quota_exceeded=True,
    )

    assert result.account is None


def test_bypass_quota_exceeded_can_be_scoped_to_account_ids():
    now = 1_700_000_000.0
    blocked = AccountState("blocked", AccountStatus.QUOTA_EXCEEDED, used_percent=100.0, reset_at=int(now) + 3600)
    allowed = AccountState("allowed", AccountStatus.QUOTA_EXCEEDED, used_percent=100.0, reset_at=int(now) + 3600)

    result = select_account(
        [blocked, allowed],
        now=now,
        routing_strategy="round_robin",
        bypass_quota_exceeded_account_ids={"allowed"},
    )

    assert result.account is not None
    assert result.account.account_id == "allowed"


def test_scoped_quota_bypass_ignores_quota_cooldown_only_for_allowed_account():
    now = 1_700_000_000.0
    blocked = AccountState(
        "blocked",
        AccountStatus.QUOTA_EXCEEDED,
        used_percent=100.0,
        reset_at=int(now) + 3600,
        cooldown_until=now + 120.0,
    )
    allowed = AccountState(
        "allowed",
        AccountStatus.QUOTA_EXCEEDED,
        used_percent=100.0,
        reset_at=int(now) + 3600,
        cooldown_until=now + 120.0,
    )

    result = select_account(
        [blocked, allowed],
        now=now,
        routing_strategy="round_robin",
        bypass_quota_exceeded_account_ids={"allowed"},
    )

    assert result.account is None
    assert allowed.cooldown_until == now + 120.0


def test_scoped_quota_bypass_does_not_ignore_active_account_cooldown():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        cooldown_until=now + 120.0,
    )

    result = select_account([state], now=now, bypass_quota_exceeded_account_ids={"a"})

    assert result.account is None


def test_requested_limit_relative_availability_uses_requested_secondary_only_when_available():
    now = int(time.time())
    states = [
        AccountState(
            "limited-high-second",
            AccountStatus.ACTIVE,
            used_percent=1.0,
            secondary_used_percent=100.0,
            secondary_reset_at=now + 3_600,
            priority_used_percent=1.0,
            priority_capacity_credits=100.0,
            limit_scoped_usage=True,
        ),
        AccountState(
            "not-limited",
            AccountStatus.ACTIVE,
            used_percent=80.0,
            secondary_used_percent=20.0,
            secondary_reset_at=now + 3_600,
            priority_capacity_credits=100.0,
        ),
    ]

    result = select_account(
        states,
        routing_strategy="relative_availability",
        deterministic_probe=True,
        now=now,
    )

    assert result.account is not None
    assert result.account.account_id == "limited-high-second"


def test_requested_limit_relative_availability_uses_requested_reset_window():
    now = int(time.time())
    states = [
        AccountState(
            "ordinary-late-requested-soon",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            secondary_used_percent=90.0,
            secondary_reset_at=now + 7 * 24 * 3600,
            priority_used_percent=0.0,
            priority_secondary_used_percent=0.0,
            priority_reset_at=now + 3_600,
            priority_capacity_credits=100.0,
            limit_scoped_usage=True,
        ),
        AccountState(
            "ordinary-soon-requested-late",
            AccountStatus.ACTIVE,
            used_percent=0.0,
            secondary_used_percent=0.0,
            secondary_reset_at=now + 3_600,
            priority_used_percent=0.0,
            priority_secondary_used_percent=0.0,
            priority_reset_at=now + 7 * 24 * 3600,
            priority_capacity_credits=100.0,
            limit_scoped_usage=True,
        ),
    ]

    result = select_account(
        states,
        routing_strategy="relative_availability",
        deterministic_probe=True,
        now=now,
    )

    assert result.account is not None
    assert result.account.account_id == "ordinary-late-requested-soon"


def test_bypass_quota_exceeded_keeps_reauth_request_routable():
    """Reauth remains selectable while paused and deactivated stay blocked."""
    now = 1_700_000_000.0
    paused = AccountState("p", AccountStatus.PAUSED, used_percent=5.0)
    reauth = AccountState("r", AccountStatus.REAUTH_REQUIRED, used_percent=5.0)
    deactivated = AccountState("d", AccountStatus.DEACTIVATED, used_percent=5.0)
    quota = AccountState("q", AccountStatus.QUOTA_EXCEEDED, used_percent=100.0, reset_at=int(now) + 3600)

    result = select_account([paused, reauth, deactivated, quota], now=now, bypass_quota_exceeded=True)
    assert result.account is not None
    assert result.account.account_id == "r"


def _make_test_account(
    account_id: str = "a",
    status: AccountStatus = AccountStatus.ACTIVE,
    reset_at: int | None = None,
    blocked_at: int | None = None,
    plan_type: str = "plus",
) -> Account:
    return Account(
        id=account_id,
        chatgpt_account_id="chatgpt-" + account_id,
        email=f"{account_id}@test.com",
        plan_type=plan_type,
        access_token_encrypted=b"a",
        refresh_token_encrypted=b"r",
        id_token_encrypted=b"i",
        last_refresh=datetime(2025, 1, 1),
        status=status,
        reset_at=reset_at,
        blocked_at=blocked_at,
    )


def _make_test_usage(
    account_id: str = "a",
    window: str = "secondary",
    used_percent: float | None = 10.0,
    reset_at: int | None = None,
    recorded_at: datetime | None = None,
    window_minutes: int | None = None,
    credits_has: bool | None = None,
    credits_unlimited: bool | None = None,
    credits_balance: float | None = None,
) -> UsageHistory:
    return UsageHistory(
        id=1,
        account_id=account_id,
        recorded_at=recorded_at or datetime(2025, 1, 1),
        window=window,
        used_percent=used_percent,
        reset_at=reset_at,
        window_minutes=window_minutes if window_minutes is not None else (10080 if window == "secondary" else 300),
        credits_has=credits_has,
        credits_unlimited=credits_unlimited,
        credits_balance=credits_balance,
    )


def _epoch_to_naive_utc(epoch: float) -> datetime:
    from datetime import timezone

    return datetime.fromtimestamp(epoch, timezone.utc).replace(tzinfo=None)


def _usage_limit_test_repositories(
    accounts: list[Account],
    primary_usage: dict[str, UsageHistory],
) -> MagicMock:
    async def latest_by_account(*, window: str = "primary", **_kwargs):
        if window == "primary":
            return primary_usage
        return {}

    repos = MagicMock()
    repos.accounts.list_accounts = AsyncMock(return_value=accounts)
    repos.usage.latest_by_account = AsyncMock(side_effect=latest_by_account)
    repos.sticky_sessions.get_account_id = AsyncMock(return_value=None)
    repos.sticky_sessions.upsert = AsyncMock()
    repos.sticky_sessions.delete = AsyncMock()
    repos.__aenter__ = AsyncMock(return_value=repos)
    repos.__aexit__ = AsyncMock(return_value=None)
    return repos


@pytest.mark.asyncio
async def test_usage_limited_account_recovers_after_fresh_post_reset_observation() -> None:
    from app.modules.proxy.load_balancer import LoadBalancer

    now = datetime.now(timezone.utc)
    account = _make_test_account(account_id="recovery-limited")
    account.usage_limit_enabled = True
    account.usage_limit_percent = 10.0
    reached_usage = _make_test_usage(
        account_id=account.id,
        window="primary",
        used_percent=10.0,
        reset_at=int((now + timedelta(hours=1)).timestamp()),
        recorded_at=now.replace(tzinfo=None),
    )
    repos = _usage_limit_test_repositories([account], {account.id: reached_usage})
    repos.accounts.update_status = AsyncMock()
    repos.accounts.update_status_if_current = AsyncMock()
    balancer = LoadBalancer(repo_factory=lambda: repos)

    blocked = await balancer.select_account(routing_strategy="usage_weighted")

    assert blocked.account is None
    assert blocked.error_code == ACCOUNT_USAGE_LIMIT_REACHED_ERROR_CODE

    recovered_usage = _make_test_usage(
        account_id=account.id,
        window="primary",
        used_percent=0.0,
        reset_at=int((now + timedelta(hours=1)).timestamp()),
        recorded_at=now.replace(tzinfo=None),
    )

    async def latest_by_account(*, window: str = "primary", **_kwargs):
        return {} if window != "primary" else {account.id: recovered_usage}

    repos.usage.latest_by_account = AsyncMock(side_effect=latest_by_account)
    balancer._selection_inputs_cache.invalidate()

    selection = await balancer.select_account(routing_strategy="usage_weighted")

    assert selection.account is not None
    assert selection.account.id == account.id
    assert account.status is AccountStatus.ACTIVE
    assert repos.accounts.update_status.await_count == 0
    assert repos.accounts.update_status_if_current.await_count == 0


@pytest.mark.asyncio
async def test_sticky_selection_falls_back_from_usage_limited_account() -> None:
    from app.modules.proxy.load_balancer import LoadBalancer

    now = datetime.now(timezone.utc)
    limited = _make_test_account(account_id="sticky-limited")
    limited.usage_limit_enabled = True
    limited.usage_limit_percent = 10.0
    available = _make_test_account(account_id="sticky-available")
    available.usage_limit_enabled = True
    available.usage_limit_percent = 10.0
    usage = {
        limited.id: _make_test_usage(
            account_id=limited.id,
            window="primary",
            used_percent=10.0,
            reset_at=int((now + timedelta(hours=1)).timestamp()),
            recorded_at=now.replace(tzinfo=None),
        ),
        available.id: _make_test_usage(
            account_id=available.id,
            window="primary",
            used_percent=5.0,
            reset_at=int((now + timedelta(hours=1)).timestamp()),
            recorded_at=now.replace(tzinfo=None),
        ),
    }
    repos = _usage_limit_test_repositories([limited, available], usage)
    repos.sticky_sessions.get_account_id_and_abandonment = AsyncMock(
        return_value=SimpleNamespace(
            account_id=limited.id,
            continuity_abandoned=False,
            abandoned_account_id=None,
            refresh_skip_deadline=None,
        )
    )
    balancer = LoadBalancer(repo_factory=lambda: repos)

    selection = await balancer.select_account(
        sticky_key="sticky-usage-limit",
        sticky_kind=StickySessionKind.STICKY_THREAD,
        routing_strategy="usage_weighted",
    )

    assert selection.account is not None
    assert selection.account.id == available.id
    repos.sticky_sessions.upsert.assert_awaited_with(
        "sticky-usage-limit",
        available.id,
        kind=StickySessionKind.STICKY_THREAD,
    )


def test_state_from_account_keeps_active_account_selectable_when_primary_usage_snapshot_is_exhausted(
    monkeypatch,
):
    now = 1_700_000_000.0
    future_reset = int(now + 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE),
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=100.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
        ),
        secondary_entry=None,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.used_percent == 100.0
    assert state.reset_at is None
    assert state.primary_reset_at == future_reset
    selection = select_account([state], routing_strategy="single_account")
    assert selection.account is not None
    assert selection.account.account_id == state.account_id


def test_state_from_account_keeps_raw_usage_evidence_separate_from_pressure(monkeypatch):
    now = 1_700_000_000.0
    future_reset = int(now + 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=future_reset, blocked_at=int(now)),
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=98.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
        ),
        secondary_entry=None,
        runtime=RuntimeState(inflight_streams=1),
    )

    assert state.used_percent == 99.9
    assert state.priority_used_percent == 98.0


def test_state_from_account_preserves_pressure_for_active_routing(monkeypatch):
    now = 1_700_000_000.0
    future_reset = int(now + 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE),
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=94.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
        ),
        secondary_entry=None,
        runtime=RuntimeState(inflight_streams=1),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.used_percent == 96.5
    assert state.priority_used_percent is None
    assert _state_above_sticky_budget_threshold(state, 95.0) is True


def test_state_from_account_clears_stale_advisory_account_reset_for_active_account(monkeypatch):
    now = 1_700_000_000.0
    future_reset = int(now + 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.core.balancer.logic.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE, reset_at=future_reset),
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=100.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
        ),
        secondary_entry=None,
        runtime=RuntimeState(reset_at=future_reset),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.used_percent == 100.0
    assert state.reset_at is None
    assert state.primary_reset_at == future_reset

    handle_rate_limit(state, {"message": "rate limit"})
    assert state.status == AccountStatus.RATE_LIMITED
    # The stale advisory reset (now + 300) is not reused; the persisted
    # deadline is the floored backoff fallback so peer replicas honor the
    # cooldown even when the 429 carried no reset metadata.
    assert state.reset_at == pytest.approx(now + RATE_LIMITED_MIN_COOLDOWN_SECONDS)
    assert state.cooldown_until is not None
    assert now + 0.18 <= state.cooldown_until <= now + 0.22


def test_state_from_account_floors_resetless_rate_limited_row_instead_of_advisory_reset(
    monkeypatch,
):
    now = 1_700_000_000.0
    future_reset = int(now + 300)
    cooldown_until = now + 0.2
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    blocked_at = now - 1
    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=None),
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=100.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
        ),
        secondary_entry=None,
        runtime=RuntimeState(cooldown_until=cooldown_until, blocked_at=blocked_at),
    )

    # A RATE_LIMITED row without a persisted reset_at (legacy row) is held by
    # the blocked_at + RATE_LIMITED_MIN_COOLDOWN_SECONDS floor instead of
    # flipping straight back to ACTIVE; the stale advisory reset (now + 300)
    # is still not reused.
    assert state.status == AccountStatus.RATE_LIMITED
    assert state.used_percent == 100.0
    assert state.reset_at == pytest.approx(blocked_at + RATE_LIMITED_MIN_COOLDOWN_SECONDS)
    assert state.primary_reset_at == future_reset
    assert state.cooldown_until == cooldown_until


def test_state_from_account_keeps_active_account_selectable_when_secondary_usage_snapshot_is_exhausted(
    monkeypatch,
):
    now = 1_700_000_000.0
    future_reset = int(now + 7 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE),
        primary_entry=None,
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=100.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
        ),
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.reset_at is None
    assert state.secondary_used_percent == 100.0
    assert state.secondary_reset_at == future_reset
    selection = select_account([state], routing_strategy="single_account")
    assert selection.account is not None
    assert selection.account.account_id == state.account_id


@pytest.mark.parametrize("credits_balance", [None, 0.0])
def test_state_from_account_preserves_persisted_quota_exceeded_with_bare_has_credits(
    credits_balance: float | None,
):
    now = 1_788_706_800.0
    blocked_at = int(now - 10)
    secondary_reset = 1_789_131_968

    state = _state_from_account(
        account=_make_test_account(
            status=AccountStatus.QUOTA_EXCEEDED,
            plan_type="team",
            reset_at=secondary_reset,
            blocked_at=blocked_at,
        ),
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=0.0,
            reset_at=1_788_722_939,
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=300,
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=100.0,
            reset_at=secondary_reset,
            recorded_at=_epoch_to_naive_utc(now - 5),
            window_minutes=10080,
            credits_has=True,
            credits_unlimited=False,
            credits_balance=credits_balance,
        ),
        runtime=RuntimeState(),
        now=now,
    )

    assert state.status == AccountStatus.QUOTA_EXCEEDED
    assert state.used_percent == 100.0
    assert state.reset_at == secondary_reset
    assert state.secondary_used_percent == 100.0
    selection = select_account([state], now=now, routing_strategy="single_account")
    assert selection.account is None


def test_state_from_account_reactivates_persisted_quota_exceeded_with_spendable_credits():
    now = 1_788_706_800.0
    secondary_reset = 1_789_131_968

    state = _state_from_account(
        account=_make_test_account(
            status=AccountStatus.QUOTA_EXCEEDED,
            plan_type="team",
            reset_at=secondary_reset,
            blocked_at=int(now - 10),
        ),
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=0.0,
            reset_at=1_788_722_939,
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=300,
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=100.0,
            reset_at=secondary_reset,
            recorded_at=_epoch_to_naive_utc(now - 5),
            window_minutes=10080,
            credits_has=True,
            credits_unlimited=False,
            credits_balance=12.5,
        ),
        runtime=RuntimeState(),
        now=now,
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.reset_at is None
    assert state.secondary_used_percent == 100.0
    selection = select_account([state], now=now, routing_strategy="single_account")
    assert selection.account is not None
    assert selection.account.account_id == state.account_id


def test_state_from_account_zeroes_stale_exhausted_primary_usage_after_reset(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE),
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=100.0,
            reset_at=int(now - 10),
            recorded_at=_epoch_to_naive_utc(now - 30),
        ),
        secondary_entry=None,
        runtime=RuntimeState(),
    )

    assert state.used_percent == 0.0
    assert state.reset_at is None


def test_state_from_account_zeroes_stale_exhausted_secondary_usage_after_reset(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE),
        primary_entry=None,
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=100.0,
            reset_at=int(now - 10),
            recorded_at=_epoch_to_naive_utc(now - 30),
        ),
        runtime=RuntimeState(),
    )

    assert state.secondary_used_percent == 0.0
    assert state.secondary_reset_at is None


def test_state_from_account_expires_stale_partial_primary_usage_after_reset(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE),
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=87.0,
            reset_at=int(now - 10),
            recorded_at=_epoch_to_naive_utc(now - 3600),
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=40.0,
            reset_at=int(now + 5 * 24 * 3600),
            recorded_at=_epoch_to_naive_utc(now - 30),
        ),
        runtime=RuntimeState(),
    )

    assert state.used_percent == 0.0
    assert state.reset_at is None
    # A frozen sub-100% sample from a window upstream no longer reports must
    # not hold the account in the soft-drain tier.
    assert state.health_tier == HEALTH_TIER_HEALTHY
    assert state.secondary_used_percent == 40.0


def test_state_from_account_drops_stale_window_duration_when_superseded(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE),
        # Upstream stopped reporting the short window: the primary row is
        # hours older than the weekly row written by later fetches.
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=40.0,
            reset_at=int(now - 7200),
            recorded_at=_epoch_to_naive_utc(now - 3 * 3600),
            window_minutes=300,
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=40.0,
            reset_at=int(now + 5 * 24 * 3600),
            recorded_at=_epoch_to_naive_utc(now - 30),
        ),
        runtime=RuntimeState(),
    )

    assert state.primary_window_minutes is None


def test_state_from_account_drops_superseded_window_duration_before_expiry(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE),
        # Upstream stopped reporting the short window while the stale row's
        # reset is still in the future: the newer weekly row proves the
        # short window is gone, so plannability must drop immediately.
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=40.0,
            reset_at=int(now + 3600),
            recorded_at=_epoch_to_naive_utc(now - 3 * 3600),
            window_minutes=300,
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=40.0,
            reset_at=int(now + 5 * 24 * 3600),
            recorded_at=_epoch_to_naive_utc(now - 30),
        ),
        runtime=RuntimeState(),
    )

    assert state.primary_window_minutes is None


def test_state_from_account_keeps_window_duration_for_same_fetch_rows(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE),
        # Both rows came from the same fetch; the reset elapsed between
        # refreshes, which does not mean the short window disappeared.
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=40.0,
            reset_at=int(now - 10),
            recorded_at=_epoch_to_naive_utc(now - 60),
            window_minutes=300,
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=40.0,
            reset_at=int(now + 5 * 24 * 3600),
            recorded_at=_epoch_to_naive_utc(now - 59),
        ),
        runtime=RuntimeState(),
    )

    assert state.primary_window_minutes == 300


def test_state_from_account_expires_stale_partial_secondary_usage_after_reset(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE),
        primary_entry=None,
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=60.0,
            reset_at=int(now - 10),
            recorded_at=_epoch_to_naive_utc(now - 3600),
        ),
        runtime=RuntimeState(),
    )

    assert state.secondary_used_percent == 0.0
    assert state.secondary_reset_at is None


def test_state_from_account_carries_primary_window_minutes(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE),
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=10.0,
            reset_at=int(now + 3600),
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=300,
        ),
        secondary_entry=None,
        runtime=RuntimeState(),
    )

    assert state.primary_window_minutes == 300
    assert state.primary_reset_at == int(now + 3600)


def test_state_from_account_clears_primary_window_minutes_for_weekly_only(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE, plan_type="free"),
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=20.0,
            reset_at=int(now + 5 * 24 * 3600),
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=10080,
        ),
        secondary_entry=None,
        runtime=RuntimeState(),
    )

    # The weekly-primary remap moves the row to the secondary slot; the
    # account has no short window and must not look phase-plannable.
    assert state.primary_window_minutes is None
    assert state.secondary_used_percent == 20.0


def test_state_from_account_treats_monthly_usage_as_advisory_long_window_pressure(monkeypatch):
    now = 1_700_000_000.0
    future_reset = int(now + 30 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    state = _state_from_account(
        account=_make_test_account(status=AccountStatus.ACTIVE, plan_type="free"),
        primary_entry=None,
        secondary_entry=_make_test_usage(
            window="monthly",
            used_percent=100.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=43200,
        ),
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.reset_at is None
    assert state.secondary_used_percent == 100.0
    assert state.secondary_reset_at == future_reset
    assert state.capacity_credits == usage_core.capacity_for_plan("free", "monthly")


def test_state_from_account_ignores_stale_monthly_usage_after_upgrade(monkeypatch):
    now = 1_700_000_000.0
    weekly_reset = int(now + 7 * 24 * 3600)
    monthly_reset = int(now + 30 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.ACTIVE, plan_type="plus")

    selected_entry = _select_long_window_entry(
        account=account,
        monthly_entry=_make_test_usage(
            window="monthly",
            used_percent=100.0,
            reset_at=monthly_reset,
            recorded_at=_epoch_to_naive_utc(now - 120),
            window_minutes=43200,
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=20.0,
            reset_at=weekly_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=10080,
        ),
    )
    state = _state_from_account(
        account=account,
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=5.0,
            reset_at=int(now + 5 * 3600),
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=300,
        ),
        secondary_entry=selected_entry,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.secondary_used_percent == 20.0
    assert state.secondary_reset_at == weekly_reset
    assert state.capacity_credits == usage_core.capacity_for_plan("plus", "secondary")


def test_state_from_account_ignores_stale_monthly_after_newer_primary_only(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    account = _make_test_account(status=AccountStatus.ACTIVE, plan_type="plus")
    primary = _make_test_usage(
        window="primary",
        used_percent=5.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
        window_minutes=300,
    )
    monthly = _make_test_usage(
        window="monthly",
        used_percent=100.0,
        reset_at=int(now + 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 120),
        window_minutes=43800,
    )
    states, _ = _build_states(
        accounts=[account],
        latest_primary={account.id: primary},
        latest_secondary={},
        latest_monthly={account.id: monthly},
        runtime={},
        now=now,
    )

    assert states[0].status == AccountStatus.ACTIVE
    assert states[0].secondary_used_percent is None


def test_state_from_account_keeps_observed_monthly_exhaustion_without_monthly_capacity(monkeypatch):
    now = 1_700_000_000.0
    monthly_reset = int(now + 30 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.ACTIVE, plan_type="plus")
    # Paid plans report observed monthly usage after duration reclassification
    # (e.g. 43,800 minutes) but have no monthly credit-capacity estimate.
    assert usage_core.capacity_for_plan(account.plan_type, "monthly") is None

    monthly_entry = _make_test_usage(
        window="monthly",
        used_percent=100.0,
        reset_at=monthly_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=43200,
    )

    # The observed monthly row is the current long-window signal and must stay
    # routing-relevant without any monthly credit-capacity estimate.
    selected_entry = _select_long_window_entry(
        account=account,
        monthly_entry=monthly_entry,
        secondary_entry=None,
    )
    assert selected_entry is monthly_entry

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=monthly_entry,
        runtime=RuntimeState(),
    )

    # A 100%-used account must keep its routing quota signal instead of
    # losing it and remaining selectable.
    assert state.secondary_used_percent == 100.0
    assert state.secondary_reset_at == monthly_reset


@pytest.mark.parametrize(
    ("primary_minutes", "primary_age", "expected_primary_used"),
    [(43800, 120, None), (300, 120, None), (300, 12, 100.0)],
)
def test_state_from_account_uses_only_current_primary_with_observed_monthly(
    primary_minutes, primary_age, expected_primary_used
):
    now = 1_700_000_000.0
    account = _make_test_account(status=AccountStatus.ACTIVE, plan_type="team")
    primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        reset_at=int(now + 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - primary_age),
        window_minutes=primary_minutes,
    )
    monthly = _make_test_usage(
        window="monthly",
        used_percent=5.0,
        reset_at=int(now + 30 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
        window_minutes=43800,
    )
    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=monthly,
        runtime=RuntimeState(),
        now=now,
    )

    assert state.used_percent == expected_primary_used
    assert state.secondary_used_percent == 5.0


def test_state_from_account_ignores_zero_capacity_monthly_primary_window(monkeypatch):
    now = 1_700_000_000.0
    future_reset = int(now + 14 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=future_reset)
    account.plan_type = "free"

    state = _state_from_account(
        account=account,
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=100.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=43200,
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=10.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=10080,
        ),
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.used_percent is None
    assert state.reset_at is None
    assert state.secondary_used_percent == 10.0
    assert state.secondary_reset_at == future_reset


def test_state_from_account_ignores_zero_capacity_primary_for_active_free_account(monkeypatch):
    now = 1_700_000_000.0
    future_reset = int(now + 14 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(status=AccountStatus.ACTIVE, reset_at=None)
    account.plan_type = "free"

    state = _state_from_account(
        account=account,
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=100.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=43200,
        ),
        secondary_entry=None,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.used_percent is None
    assert state.reset_at is None


def test_state_from_account_preserves_free_rate_limit_without_weekly_usage_signal(monkeypatch):
    now = 1_700_000_000.0
    future_reset = int(now + 14 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=future_reset)
    account.plan_type = "free"

    state = _state_from_account(
        account=account,
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=100.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=43200,
        ),
        secondary_entry=None,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == future_reset


def test_state_from_account_preserves_free_rate_limit_for_legacy_unknown_primary_window(monkeypatch):
    now = 1_700_000_000.0
    future_reset = int(now + 14 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=future_reset)
    account.plan_type = "free"

    state = _state_from_account(
        account=account,
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=100.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=None,
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=10.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=10080,
        ),
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == future_reset


def test_state_from_account_free_plan_rate_limit_holds_floor_despite_fresh_monthly_quota(monkeypatch):
    # Regression (codex P1): a free-plan (zero primary capacity) account marked
    # RATE_LIMITED by a 429 without reset metadata (blocked_at set, reset_at
    # NULL) must not be flipped back to ACTIVE by the zero-primary-capacity
    # recovery rewrite while fresh monthly usage shows quota available. The
    # blocked_at + RATE_LIMITED_MIN_COOLDOWN_SECONDS floor applies first.
    now = 1_700_000_000.0
    blocked_at = int(now - 5)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=None,
        blocked_at=blocked_at,
        plan_type="free",
    )
    monthly_entry = _make_test_usage(
        window="monthly",
        used_percent=10.0,
        reset_at=int(now + 30 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=43200,
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=monthly_entry,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == pytest.approx(blocked_at + RATE_LIMITED_MIN_COOLDOWN_SECONDS)

    # Once the floor has elapsed the zero-primary recovery proceeds as before.
    later = blocked_at + RATE_LIMITED_MIN_COOLDOWN_SECONDS + 1.0
    monkeypatch.setattr("time.time", lambda: later)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: later)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(later))
    recovered = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=monthly_entry,
        runtime=RuntimeState(),
    )

    assert recovered.status == AccountStatus.ACTIVE


def test_state_from_account_free_plan_peer_honors_persisted_rate_limit_deadline(monkeypatch):
    # Regression (codex P1): the persisted 429 cooldown deadline (reset_at)
    # must survive the zero-primary-capacity ACTIVE rewrite on a peer replica
    # even when fresh monthly usage shows quota available.
    now = 1_700_000_000.0
    blocked_at = int(now - 5)
    cooldown_reset = int(now + 25)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=cooldown_reset,
        blocked_at=blocked_at,
        plan_type="free",
    )
    monthly_entry = _make_test_usage(
        window="monthly",
        used_percent=10.0,
        reset_at=int(now + 30 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=43200,
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=monthly_entry,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == cooldown_reset


def test_state_from_account_zero_capacity_recovery_respects_recent_blocked_at_floor(monkeypatch):
    # Regression (codex P2): a legacy RATE_LIMITED row (reset_at NULL) with a
    # blocked_at seconds ago must be held by the minimum-cooldown floor; the
    # zero-primary-capacity recovery rewrite must not bypass it.
    now = 1_700_000_000.0
    future_reset = int(now + 14 * 24 * 3600)
    blocked_at = int(now - 5)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=None,
        blocked_at=blocked_at,
        plan_type="free",
    )

    state = _state_from_account(
        account=account,
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=100.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=43200,
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=10.0,
            reset_at=future_reset,
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=10080,
        ),
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == pytest.approx(blocked_at + RATE_LIMITED_MIN_COOLDOWN_SECONDS)


@pytest.mark.parametrize("primary_used", [None, 100.0], ids=["missing-primary", "synthetic-exhausted-primary"])
def test_state_from_account_marking_replica_recovers_free_plan_on_fresh_post_block_usage(monkeypatch, primary_used):
    # Once the local cooldown elapsed, fresh applicable quota may recover the
    # marking replica early. A synthetic primary row must not block a plan
    # with zero primary-window capacity.
    now = 1_700_000_000.0
    blocked_at = now - 10.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=int(now + 20),
        blocked_at=int(blocked_at),
        plan_type="free",
    )
    monthly_entry = _make_test_usage(
        window="monthly",
        used_percent=10.0,
        reset_at=int(now + 30 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 2),
        window_minutes=43200,
    )

    state = _state_from_account(
        account=account,
        primary_entry=(
            _make_test_usage(
                window="primary",
                used_percent=primary_used,
                reset_at=int(now + 3600),
                recorded_at=_epoch_to_naive_utc(now - 2),
                window_minutes=43200,
            )
            if primary_used is not None
            else None
        ),
        secondary_entry=monthly_entry,
        runtime=RuntimeState(cooldown_until=now - 1, blocked_at=blocked_at),
    )

    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_unknown_plan_keeps_primary_exhaustion_during_recovery(monkeypatch):
    # An unrecognized plan is not evidence of a zero-primary-capacity account.
    # Preserve primary exhaustion until the persisted rate-limit deadline is
    # known to have elapsed rather than treating unknown as a Free alias.
    now = 1_700_000_000.0
    blocked_at = now - 10.0
    persisted_reset = int(now + 20)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=persisted_reset,
        blocked_at=int(blocked_at),
        plan_type="unknown",
    )
    state = _state_from_account(
        account=account,
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=100.0,
            reset_at=int(now + 3600),
            recorded_at=_epoch_to_naive_utc(now - 2),
            window_minutes=43200,
        ),
        secondary_entry=_make_test_usage(
            window="monthly",
            used_percent=10.0,
            reset_at=int(now + 30 * 24 * 3600),
            recorded_at=_epoch_to_naive_utc(now - 2),
            window_minutes=43200,
        ),
        runtime=RuntimeState(cooldown_until=now - 1, blocked_at=blocked_at),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == persisted_reset


@pytest.mark.parametrize("long_reset_offset", [None, 3600, 0, -1])
@pytest.mark.parametrize("primary_available", [True, False])
def test_rate_limit_recovery_ignores_expired_long_window_veto(monkeypatch, long_reset_offset, primary_available):
    now = 1_700_000_000.0
    blocked_at = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))
    account = _make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=int(now + 7200), blocked_at=blocked_at)
    state = _state_from_account(
        account=account,
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=10.0 if primary_available else 100.0,
            reset_at=int(now + 3600),
            recorded_at=_epoch_to_naive_utc(now - 1),
        ),
        secondary_entry=_make_test_usage(
            used_percent=100.0,
            reset_at=None if long_reset_offset is None else int(now + long_reset_offset),
            recorded_at=_epoch_to_naive_utc(now - 10),
        ),
        runtime=RuntimeState(cooldown_until=now - 1, blocked_at=float(blocked_at)),
    )
    can_recover = primary_available and long_reset_offset is not None and long_reset_offset <= 0
    assert state.status == (AccountStatus.ACTIVE if can_recover else AccountStatus.RATE_LIMITED)
    assert state.reset_at == (None if can_recover else account.reset_at)


@pytest.mark.parametrize("sample_offset", [-310.0, -300.0, -299.4, -250.0, -1.0])
@pytest.mark.parametrize("long_has_reset", [False, True])
def test_quota_deadline_replacement_requires_fresh_post_block_exhaustion(monkeypatch, sample_offset, long_has_reset):
    now = 1_700_000_000.0
    blocked_at = int(now - 300)
    fallback = int(now - 1)
    long_reset = int(now + 7200) if long_has_reset else None
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))
    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=fallback, blocked_at=blocked_at)
    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=_make_test_usage(
            used_percent=100.0, reset_at=long_reset, recorded_at=_epoch_to_naive_utc(now + sample_offset)
        ),
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.QUOTA_EXCEEDED
    assert state.reset_at == (long_reset if sample_offset == -1.0 else fallback)
    assert state.blocked_at == blocked_at


def test_state_from_account_stale_runtime_block_does_not_recover_free_plan_peer_marked_block(monkeypatch):
    # Regression (codex P2): leftover runtime cooldown state from an EARLIER
    # 429 must not count as having observed the CURRENT 429. Here the
    # persisted block (blocked_at now-10) was written by a peer replica after
    # this replica's stale runtime marker (now-900); the zero-primary recovery
    # must keep honoring the persisted deadline.
    now = 1_700_000_000.0
    stale_runtime_blocked_at = now - 900.0
    persisted_blocked_at = int(now - 10)
    persisted_reset = int(now + 1200)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=persisted_reset,
        blocked_at=persisted_blocked_at,
        plan_type="free",
    )
    monthly_entry = _make_test_usage(
        window="monthly",
        used_percent=10.0,
        reset_at=int(now + 30 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 2),
        window_minutes=43200,
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=monthly_entry,
        runtime=RuntimeState(cooldown_until=now - 600, blocked_at=stale_runtime_blocked_at),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == persisted_reset


def test_state_from_account_stale_runtime_block_does_not_recover_peer_marked_rate_limit(monkeypatch):
    # Regression (codex P2): same stale-runtime scenario on a standard plan.
    # Fresh primary usage recorded after the peer's block must not clear the
    # persisted cooldown when this replica's runtime block marker predates the
    # current persisted blocked_at.
    now = 1_700_000_000.0
    stale_runtime_blocked_at = now - 900.0
    persisted_blocked_at = int(now - 60)
    persisted_reset = int(now + 1200)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=persisted_reset,
        blocked_at=persisted_blocked_at,
    )
    fresh_primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    state = _state_from_account(
        account=account,
        primary_entry=fresh_primary,
        secondary_entry=None,
        runtime=RuntimeState(cooldown_until=now - 600, blocked_at=stale_runtime_blocked_at),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == persisted_reset


def test_state_from_account_recovers_quota_exceeded_on_restart_without_blocked_at_when_usage_shows_new_reset_window(
    monkeypatch,
):
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    next_reset = int(now + 7200)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=next_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_uses_secondary_credits_when_primary_lacks_credit_fields(monkeypatch):
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    primary = _make_test_usage(
        window="primary",
        used_percent=40.0,
        reset_at=None,
        recorded_at=_epoch_to_naive_utc(now - 30),
    )
    secondary = _make_test_usage(
        used_percent=100.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
        credits_balance=25.0,
    )

    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.ACTIVE
    assert state.used_percent == 40.0
    assert state.reset_at is None
    assert state.blocked_at is None


def test_state_from_account_keeps_quota_exceeded_on_restart_when_fresh_usage_is_missing_and_no_blocked_at(
    monkeypatch,
):
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 600),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.QUOTA_EXCEEDED


def test_state_from_account_preserves_credits_when_weekly_primary_replaces_secondary(monkeypatch):
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    weekly_primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        reset_at=int(now + 7200),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=10080,
    )
    previous_secondary_with_credits = _make_test_usage(
        window="secondary",
        used_percent=95.0,
        reset_at=int(now + 5400),
        recorded_at=_epoch_to_naive_utc(now - 60),
        window_minutes=10080,
        credits_has=True,
        credits_unlimited=False,
        credits_balance=1.0,
    )

    state = _state_from_account(
        account=account,
        primary_entry=weekly_primary,
        secondary_entry=previous_secondary_with_credits,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.ACTIVE
    assert state.reset_at is None
    assert state.secondary_used_percent == 100.0


def test_state_from_account_uses_freshest_credit_snapshot(monkeypatch):
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    stale_primary_with_credits = _make_test_usage(
        window="primary",
        used_percent=100.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 120),
        credits_has=True,
        credits_unlimited=False,
        credits_balance=10.0,
    )
    fresh_secondary_without_credits = _make_test_usage(
        window="secondary",
        used_percent=100.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
        credits_has=False,
        credits_unlimited=False,
        credits_balance=0.0,
    )

    state = _state_from_account(
        account=account,
        primary_entry=stale_primary_with_credits,
        secondary_entry=fresh_secondary_without_credits,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.QUOTA_EXCEEDED
    assert extract_credit_status(stale_primary_with_credits, fresh_secondary_without_credits) == (
        False,
        False,
        0.0,
    )


def test_state_from_account_keeps_quota_exceeded_without_blocked_at_when_usage_stays_on_same_reset_window(
    monkeypatch,
):
    now = 1_700_000_000.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.QUOTA_EXCEEDED


def test_state_from_account_clears_quota_exceeded_after_restart_with_persisted_blocked_at(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.QUOTA_EXCEEDED,
        reset_at=future_reset,
        blocked_at=int(blocked),
    )
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.ACTIVE
    assert state.blocked_at is None


def test_state_from_account_keeps_quota_exceeded_after_cooldown_when_secondary_usage_is_exhausted(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    fallback_reset = int(now + 3600)
    secondary_reset = int(now + 5 * 24 * 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.QUOTA_EXCEEDED,
        reset_at=fallback_reset,
        blocked_at=int(blocked),
    )
    primary = _make_test_usage(
        window="primary",
        used_percent=15.0,
        reset_at=int(now + 300),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=300,
        credits_has=False,
        credits_unlimited=False,
        credits_balance=0.0,
    )
    secondary = _make_test_usage(
        used_percent=100.0,
        reset_at=secondary_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.QUOTA_EXCEEDED
    assert state.reset_at == secondary_reset
    assert state.blocked_at == blocked


def test_state_from_account_keeps_quota_exceeded_after_restart_when_persisted_blocked_at_is_recent(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 60.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.QUOTA_EXCEEDED,
        reset_at=future_reset,
        blocked_at=int(blocked),
    )
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.QUOTA_EXCEEDED


def test_state_from_account_keeps_quota_exceeded_after_restart_when_secondary_usage_is_older_than_block(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.QUOTA_EXCEEDED,
        reset_at=future_reset,
        blocked_at=int(blocked),
    )
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )
    assert state.status == AccountStatus.QUOTA_EXCEEDED


def test_state_from_account_clears_quota_exceeded_after_cooldown_expiry(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    runtime = RuntimeState()
    runtime.cooldown_until = now - 1.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=runtime,
    )
    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_keeps_quota_exceeded_during_active_cooldown(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 10.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 5),
    )

    runtime = RuntimeState()
    runtime.cooldown_until = now + 60.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=runtime,
    )
    assert state.status == AccountStatus.QUOTA_EXCEEDED


def test_state_from_account_keeps_quota_exceeded_when_usage_is_stale(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 60.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)
    secondary = _make_test_usage(
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )

    runtime = RuntimeState()
    runtime.cooldown_until = now - 1.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=secondary,
        runtime=runtime,
    )
    assert state.status == AccountStatus.QUOTA_EXCEEDED


def test_state_from_account_keeps_quota_exceeded_when_no_usage_data(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.QUOTA_EXCEEDED, reset_at=future_reset)

    runtime = RuntimeState()
    runtime.cooldown_until = now - 1.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=None,
        runtime=runtime,
    )
    assert state.status == AccountStatus.QUOTA_EXCEEDED


def test_state_from_account_rate_limited_checks_primary_freshness(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=future_reset)
    stale_primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )
    fresh_secondary = _make_test_usage(
        window="secondary",
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    runtime = RuntimeState()
    runtime.cooldown_until = now - 1.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=stale_primary,
        secondary_entry=fresh_secondary,
        runtime=runtime,
    )
    assert state.status == AccountStatus.RATE_LIMITED


@pytest.mark.parametrize("window", ["primary", "secondary"])
@pytest.mark.parametrize("measured", [False, True], ids=["no-data", "measured-zero"])
def test_rate_limit_recovery_distinguishes_placeholders_from_measured_zero(window, measured):
    now = 1_700_000_000.0
    primary = _make_test_usage(window="primary", recorded_at=_epoch_to_naive_utc(now - 10))
    secondary = _make_test_usage(window="secondary", recorded_at=_epoch_to_naive_utc(now - 10))
    entry = primary if window == "primary" else secondary
    entry.used_percent = 0.0
    entry.window_minutes = 300 if measured else None
    entry.reset_at = None

    freshness = _rate_limited_freshness_entry(
        account=_make_test_account(status=AccountStatus.RATE_LIMITED),
        primary_entry=primary,
        long_window_entry=secondary,
        now=now,
    )

    assert freshness is (primary if measured else None)


@pytest.mark.parametrize(
    "primary_used,secondary_used,secondary_age",
    [
        (10.0, 100.0, 10),
        (100.0, 10.0, 10),
        (100.0, 100.0, 10),
        pytest.param(None, 10.0, 140, id="null-primary-stale-secondary"),
    ],
)
def test_state_from_account_keeps_rate_limit_without_available_fresh_usage(
    monkeypatch, primary_used, secondary_used, secondary_age
):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))
    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=future_reset,
        blocked_at=int(blocked),
    )
    primary = _make_test_usage(
        window="primary",
        used_percent=primary_used,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 10),
    )
    secondary = _make_test_usage(
        window="secondary",
        used_percent=secondary_used,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - secondary_age),
    )

    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=secondary,
        runtime=RuntimeState(cooldown_until=now - 1, blocked_at=blocked),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == future_reset
    assert state.blocked_at == blocked


@pytest.mark.parametrize("secondary_used,credits_balance", [(None, None), (10.0, None), (100.0, 25.0)])
def test_state_from_account_rate_limited_clears_with_fresh_primary(monkeypatch, secondary_used, credits_balance):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=future_reset)
    fresh_primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 10),
        credits_balance=credits_balance,
    )

    runtime = RuntimeState()
    runtime.cooldown_until = now - 1.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=fresh_primary,
        secondary_entry=(
            _make_test_usage(
                window="secondary",
                used_percent=secondary_used,
                reset_at=int(now + 5 * 24 * 3600),
                recorded_at=_epoch_to_naive_utc(now - 10),
            )
            if secondary_used is not None
            else None
        ),
        runtime=runtime,
    )
    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_rate_limited_ignores_pre_block_credit_snapshot(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=future_reset,
        blocked_at=int(blocked),
    )
    stale_primary_with_credits = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=int(now - 1),
        recorded_at=_epoch_to_naive_utc(now - 300),
        credits_has=True,
        credits_unlimited=False,
        credits_balance=25.0,
    )
    fresh_exhausted_secondary = _make_test_usage(
        window="secondary",
        used_percent=100.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    state = _state_from_account(
        account=account,
        primary_entry=stale_primary_with_credits,
        secondary_entry=fresh_exhausted_secondary,
        runtime=RuntimeState(cooldown_until=now - 1, blocked_at=blocked),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == future_reset


def test_state_from_account_free_plan_recovers_after_expired_long_window(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=int(now - 1),
        blocked_at=int(blocked),
        plan_type="free",
    )
    synthetic_primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
        window_minutes=43200,
    )
    expired_monthly = _make_test_usage(
        window="monthly",
        used_percent=100.0,
        reset_at=int(now - 1),
        recorded_at=_epoch_to_naive_utc(now - 10),
        window_minutes=43200,
    )

    state = _state_from_account(
        account=account,
        primary_entry=synthetic_primary,
        secondary_entry=expired_monthly,
        runtime=RuntimeState(cooldown_until=now - 1, blocked_at=blocked),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.used_percent is None


def test_state_from_account_free_plan_weekly_primary_at_100_with_credits_keeps_rate_limit_reset(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=future_reset,
        blocked_at=int(blocked),
        plan_type="free",
    )
    weekly_in_primary_slot = _make_test_usage(
        window="primary",
        used_percent=100.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
        window_minutes=10080,
        credits_has=True,
        credits_unlimited=False,
        credits_balance=25.0,
    )

    state = _state_from_account(
        account=account,
        primary_entry=weekly_in_primary_slot,
        secondary_entry=None,
        runtime=RuntimeState(cooldown_until=now - 1.0, blocked_at=blocked, reset_at=future_reset),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == future_reset
    assert state.blocked_at == blocked


@pytest.mark.parametrize("primary_used", [10.0, 100.0])
def test_state_from_account_rate_limited_requires_available_primary(monkeypatch, primary_used):
    now = 1_700_000_000.0
    blocked = now - 130.0
    future_reset = int(now + 3600)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.RATE_LIMITED, reset_at=future_reset)
    fresh_primary = _make_test_usage(
        window="primary",
        used_percent=primary_used,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    runtime = RuntimeState()
    runtime.cooldown_until = now - 1.0
    runtime.blocked_at = blocked

    state = _state_from_account(
        account=account,
        primary_entry=fresh_primary,
        secondary_entry=None,
        runtime=runtime,
    )
    assert state.status == (AccountStatus.ACTIVE if primary_used < 100.0 else AccountStatus.RATE_LIMITED)


@pytest.mark.parametrize("primary_reset_offset", [None, -10, 3600])
@pytest.mark.parametrize("secondary_used", [40.0, 100.0])
def test_state_from_account_early_recovery_requires_elapsed_primary_and_available_newer_long_window(
    monkeypatch, primary_reset_offset, secondary_used
):
    now = 1_700_000_000.0
    blocked = now - 130
    deadline = int(now + 7200)
    monkeypatch.setattr("time.time", lambda: now)
    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=deadline,
        blocked_at=int(blocked),
    )
    primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        reset_at=None if primary_reset_offset is None else int(now + primary_reset_offset),
        recorded_at=_epoch_to_naive_utc(blocked - 1),
    )
    secondary = _make_test_usage(
        used_percent=secondary_used,
        reset_at=int(now + 7 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
    )
    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=secondary,
        runtime=RuntimeState(blocked_at=blocked, cooldown_until=now - 1, reset_at=deadline),
    )
    recovered = primary_reset_offset == -10 and secondary_used < 100.0
    assert state.status == (AccountStatus.ACTIVE if recovered else AccountStatus.RATE_LIMITED)
    assert state.reset_at == (None if recovered else deadline)


def test_background_recovery_state_preserves_rate_limit_cooldown_when_reset_is_in_future(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 300.0
    future_reset = int(now + 1500)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=future_reset,
        blocked_at=int(blocked),
    )
    fresh_primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=future_reset,
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=fresh_primary,
        secondary_entry=None,
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.cooldown_until == pytest.approx(future_reset)


def test_state_from_account_rejected_reset_requires_fresh_post_block_evidence(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 60.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=15_023_672_358,
        blocked_at=int(blocked),
    )
    stale_primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(blocked - 10),
    )

    state = _state_from_account(
        account=account,
        primary_entry=stale_primary,
        secondary_entry=None,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == 15_023_672_358.0
    assert state.blocked_at == blocked


def test_state_from_account_rejected_reset_requires_all_quota_windows_available(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 60.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=15_023_672_358,
        blocked_at=int(blocked),
    )
    fresh_primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
    )
    exhausted_secondary = _make_test_usage(
        window="secondary",
        used_percent=100.0,
        reset_at=int(now + 7 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
        window_minutes=10080,
    )

    state = _state_from_account(
        account=account,
        primary_entry=fresh_primary,
        secondary_entry=exhausted_secondary,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == 15_023_672_358.0


@pytest.mark.parametrize(
    "plan_type, primary_used, secondary_used, credits_balance",
    [
        ("free", 100.0, 10.0, None),
        (None, 10.0, 100.0, 25.0),
    ],
    ids=["free-synthetic-primary", "credits-available-secondary"],
)
def test_state_from_account_rejected_reset_uses_credit_aware_quota_availability(
    monkeypatch, plan_type, primary_used, secondary_used, credits_balance
):
    now = 1_700_000_000.0
    blocked = now - 130.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=15_023_672_358,
        blocked_at=int(blocked),
        plan_type=plan_type,
    )
    primary = _make_test_usage(
        window="primary",
        used_percent=primary_used,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
        credits_balance=credits_balance,
    )
    secondary = _make_test_usage(
        window="monthly" if plan_type == "free" else "secondary",
        used_percent=secondary_used,
        reset_at=int(now + 7 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
        window_minutes=43200 if plan_type == "free" else 10080,
    )

    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=secondary,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.reset_at is None


def test_state_from_account_rejected_reset_without_block_recovers_from_fresh_usage(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=15_023_672_358,
        blocked_at=None,
    )
    fresh_primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    state = _state_from_account(
        account=account,
        primary_entry=fresh_primary,
        secondary_entry=None,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.reset_at is None
    assert state.blocked_at is None


def test_state_from_account_preserves_elapsed_reset_for_selector_recovery(monkeypatch):
    now = 1_700_000_000.0
    elapsed_reset = now - 10.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=int(elapsed_reset),
        blocked_at=int(now - 60),
    )
    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=None,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == elapsed_reset
    selection = select_account([state], now=now)
    assert selection.account is state
    assert state.status == AccountStatus.ACTIVE
    assert state.reset_at is None


def test_state_from_account_does_not_apply_rate_limit_repair_to_quota_exceeded(monkeypatch):
    now = 1_700_000_000.0
    implausible_reset = 15_023_672_358
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.QUOTA_EXCEEDED,
        reset_at=implausible_reset,
        blocked_at=int(now - 5),
    )
    exhausted_secondary = _make_test_usage(
        window="secondary",
        used_percent=100.0,
        reset_at=int(now + 7 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
        window_minutes=10080,
    )
    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=exhausted_secondary,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.QUOTA_EXCEEDED
    assert state.reset_at == implausible_reset
    assert select_account([state], now=now).account is None


def test_background_recovery_state_recovers_rate_limited_after_reset_elapses(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=int(blocked),
    )
    fresh_primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=past_reset,
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=fresh_primary,
        secondary_entry=None,
    )

    assert state.status == AccountStatus.ACTIVE


@pytest.mark.parametrize("plan_type", ["plus", "free"])
@pytest.mark.parametrize("has_block_marker", [False, True])
def test_background_recovery_state_ignores_only_unsupported_monthly_exhaustion(
    monkeypatch, plan_type, has_block_marker
):
    now = 1_700_000_000.0
    blocked = int(now - 7200)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))
    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=int(now - 300),
        blocked_at=blocked if has_block_marker else None,
        plan_type=plan_type,
    )
    primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
    )
    monthly = _make_test_usage(
        window="monthly",
        used_percent=100.0,
        reset_at=int(now + 30 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
        window_minutes=43200,
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=monthly,
    )

    # Observed monthly exhaustion (used_percent set) is routing-relevant on
    # every plan per the review requirement; only unsupported (unobserved)
    # monthly rows may be ignored when monthly capacity is unknown.
    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == account.reset_at
    assert state.blocked_at == account.blocked_at


def test_background_recovery_state_recovers_monthly_only_rate_limited_after_reset_elapses(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=int(now - 10),
        plan_type="free",
    )
    fresh_monthly = _make_test_usage(
        window="monthly",
        used_percent=40.0,
        reset_at=int(now + 30 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=43200,
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=fresh_monthly,
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.reset_at is None


def test_background_recovery_state_prefers_fresh_monthly_over_stale_primary(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=int(blocked),
        plan_type="free",
    )
    stale_primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        reset_at=past_reset,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
        window_minutes=43200,
    )
    fresh_monthly = _make_test_usage(
        window="monthly",
        used_percent=40.0,
        reset_at=int(now + 30 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=43200,
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=stale_primary,
        secondary_entry=fresh_monthly,
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.reset_at is None


def test_background_recovery_state_recovers_when_upstream_stops_reporting_primary(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=int(blocked),
        plan_type="plus",
    )
    # The primary row was never rewritten after the block because upstream
    # stopped reporting the short window; the weekly row proves the
    # post-block refresh happened.
    stale_primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        reset_at=past_reset,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )
    fresh_secondary = _make_test_usage(
        window="secondary",
        used_percent=40.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=stale_primary,
        secondary_entry=fresh_secondary,
    )

    assert state.status == AccountStatus.ACTIVE


def test_background_recovery_state_recovers_without_any_primary_row(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=int(blocked),
        plan_type="plus",
    )
    # Upstream never wrote a primary row for this account; the post-block
    # refresh recorded only the weekly window with fresh capacity.
    fresh_secondary = _make_test_usage(
        window="secondary",
        used_percent=40.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=fresh_secondary,
    )

    assert state.status == AccountStatus.ACTIVE


def test_state_from_account_keeps_resetless_rate_limit_without_primary_row(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    # A resetless 429 whose runtime cooldown was lost to a restart: an old
    # sub-100% weekly row is not fresh recovery evidence, and with no reset
    # deadline to expire the block must be preserved.
    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=None,
        blocked_at=None,
    )
    stale_secondary = _make_test_usage(
        window="secondary",
        used_percent=40.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 2 * 24 * 3600),
    )

    state = _state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=stale_secondary,
        runtime=RuntimeState(),
    )

    assert state.status == AccountStatus.RATE_LIMITED


def test_background_recovery_state_keeps_rate_limited_without_primary_row_and_stale_secondary(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=int(blocked),
        plan_type="plus",
    )
    stale_secondary = _make_test_usage(
        window="secondary",
        used_percent=40.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=None,
        secondary_entry=stale_secondary,
    )

    assert state.status == AccountStatus.RATE_LIMITED


def test_background_recovery_state_keeps_rate_limited_when_long_window_exhausted(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=int(blocked),
        plan_type="plus",
    )
    stale_primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        reset_at=past_reset,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )
    # The post-block weekly row is itself exhausted: it must not act as
    # recovery evidence and route traffic to an account with no long quota.
    exhausted_secondary = _make_test_usage(
        window="secondary",
        used_percent=100.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=stale_primary,
        secondary_entry=exhausted_secondary,
    )

    assert state.status == AccountStatus.RATE_LIMITED


def test_background_recovery_state_uses_shared_freshness_horizon(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.refresh_policy.USAGE_REFRESH_INTERVAL_SECONDS", 600)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=int(now - 300),
        blocked_at=None,
        plan_type="plus",
    )
    primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 500),
    )
    secondary = _make_test_usage(
        window="secondary",
        used_percent=10.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 500),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=secondary,
    )

    assert state.status == AccountStatus.ACTIVE


def test_background_recovery_state_ignores_pre_block_credit_snapshot(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=int(blocked),
        plan_type="plus",
    )
    stale_primary_with_credits = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=past_reset,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
        credits_has=True,
        credits_unlimited=False,
        credits_balance=25.0,
    )
    fresh_exhausted_secondary = _make_test_usage(
        window="secondary",
        used_percent=100.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=stale_primary_with_credits,
        secondary_entry=fresh_exhausted_secondary,
    )

    assert state.status == AccountStatus.RATE_LIMITED


def test_background_recovery_state_requires_fresh_long_window_for_zero_primary_plan(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=int(blocked),
        plan_type="free",
    )
    synthetic_primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=43200,
    )
    stale_weekly = _make_test_usage(
        window="secondary",
        used_percent=40.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=synthetic_primary,
        secondary_entry=stale_weekly,
    )

    assert state.status == AccountStatus.RATE_LIMITED


def test_background_recovery_state_uses_fresh_weekly_primary_for_zero_primary_plan(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr("app.modules.proxy.load_balancer.utcnow", lambda: _epoch_to_naive_utc(now))

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=int(blocked),
        plan_type="free",
    )
    fresh_weekly_primary = _make_test_usage(
        window="primary",
        used_percent=40.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=10_080,
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=fresh_weekly_primary,
        secondary_entry=None,
    )

    assert state.status == AccountStatus.ACTIVE
    assert state.reset_at is None
    assert state.blocked_at is None


def test_background_recovery_state_keeps_rate_limited_when_primary_reset_metadata_missing(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=int(blocked),
        plan_type="plus",
    )
    # The primary sample omits reset metadata entirely: it has not provably
    # expired, so a newer weekly row must not supersede it as evidence.
    stale_primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        reset_at=None,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )
    fresh_secondary = _make_test_usage(
        window="secondary",
        used_percent=40.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=stale_primary,
        secondary_entry=fresh_secondary,
    )

    assert state.status == AccountStatus.RATE_LIMITED


def test_background_recovery_state_keeps_rate_limited_when_all_rows_predate_block(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=int(blocked),
        plan_type="plus",
    )
    stale_primary = _make_test_usage(
        window="primary",
        used_percent=100.0,
        reset_at=past_reset,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )
    stale_secondary = _make_test_usage(
        window="secondary",
        used_percent=40.0,
        reset_at=int(now + 5 * 24 * 3600),
        recorded_at=_epoch_to_naive_utc(blocked - 20),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=stale_primary,
        secondary_entry=stale_secondary,
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == pytest.approx(past_reset)


def test_background_recovery_state_keeps_rate_limited_when_primary_predates_block(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    past_reset = int(now - 300)
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=past_reset,
        blocked_at=int(blocked),
    )
    stale_primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=past_reset,
        recorded_at=_epoch_to_naive_utc(blocked - 30),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=stale_primary,
        secondary_entry=None,
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at == pytest.approx(past_reset)
    assert state.blocked_at == pytest.approx(blocked)
    assert state.cooldown_until == pytest.approx(past_reset)


def test_background_recovery_state_keeps_rate_limited_without_persisted_reset(monkeypatch):
    now = 1_700_000_000.0
    blocked = now - 7200.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(
        status=AccountStatus.RATE_LIMITED,
        reset_at=None,
        blocked_at=int(blocked),
    )
    fresh_primary = _make_test_usage(
        window="primary",
        used_percent=10.0,
        reset_at=int(now + 300),
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    state = background_recovery_state_from_account(
        account=account,
        primary_entry=fresh_primary,
        secondary_entry=None,
    )

    assert state.status == AccountStatus.RATE_LIMITED
    assert state.reset_at is None
    assert state.blocked_at == pytest.approx(blocked)


def test_state_from_account_drains_at_fixed_primary_threshold(monkeypatch):
    """Drain thresholds are the fixed constants in ``app.core.balancer.logic``
    (85% primary by default); ``_state_from_account`` applies them without any
    settings plumbing.
    """
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_settings",
        lambda: SimpleNamespace(soft_drain_enabled=True),
    )

    account = _make_test_account(status=AccountStatus.ACTIVE)
    primary = _make_test_usage(
        window="primary",
        used_percent=DRAIN_PRIMARY_THRESHOLD_PCT + 1.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=None,
        runtime=RuntimeState(),
    )

    assert state.health_tier == 1


def test_state_from_account_promotes_to_probing_after_fixed_quiet_window(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_settings",
        lambda: SimpleNamespace(soft_drain_enabled=True),
    )

    account = _make_test_account(status=AccountStatus.ACTIVE)
    runtime = RuntimeState(
        health_tier=1,
        drain_entered_at=now - (PROBE_QUIET_SECONDS + 1.0),
        probe_success_streak=0,
    )
    primary = _make_test_usage(
        window="primary",
        used_percent=50.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
    )

    state = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=None,
        runtime=runtime,
    )

    assert state.health_tier == 2


def test_error_backoff_resets_error_count_when_expired():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        error_count=7,
        last_error_at=now - 400,
    )
    result = select_account([state], now=now)
    assert result.account is not None
    assert result.account.account_id == "a"
    assert state.error_count == 0
    assert state.last_error_at is None


def test_error_backoff_does_not_reset_when_still_active():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        error_count=5,
        last_error_at=now - 60,
    )
    result = select_account([state], now=now)
    assert result.account is None
    assert state.error_count == 5


def test_hard_owner_pool_admits_sole_backed_off_owner():
    """A hard continuity owner has no sibling to fail over to.

    Both existing fallback clauses ask whether the pool is empty for a reason
    other than the backoff, and both answer by inspecting the *other*
    accounts. A pool narrowed to the resolved owner has none, so without
    ``hard_owner_pool`` the owner's own transient backoff fails the turn.
    """
    now = 1_700_000_000.0
    owner = AccountState(
        "owner",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        error_count=5,
        last_error_at=now - 60,
    )

    result = select_account([owner], now=now, hard_owner_pool=True)

    assert result.account is not None
    assert result.account.account_id == "owner"
    # The backoff is honoured rather than cleared: the owner is admitted
    # because it is the only candidate, and its counters survive for the next
    # selection.
    assert owner.error_count == 5
    assert owner.last_error_at == now - 60


def test_hard_owner_pool_still_fails_closed_on_persisted_unavailability():
    now = 1_700_000_000.0
    owner = AccountState(
        "owner",
        AccountStatus.PAUSED,
        used_percent=5.0,
        error_count=5,
        last_error_at=now - 60,
    )

    result = select_account([owner], now=now, hard_owner_pool=True)

    assert result.account is None


def test_hard_owner_pool_does_not_change_multi_account_selection():
    now = 1_700_000_000.0
    backed_off = AccountState(
        "backed_off",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        error_count=5,
        last_error_at=now - 60,
    )
    healthy = AccountState("healthy", AccountStatus.ACTIVE, used_percent=50.0)

    result = select_account([backed_off, healthy], now=now, hard_owner_pool=True)

    assert result.account is not None
    assert result.account.account_id == "healthy"


def test_error_backoff_expired_account_does_not_immediately_relock():
    now = 1_700_000_000.0
    state = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=5.0,
        error_count=7,
        last_error_at=now - 400,
    )
    result = select_account([state], now=now)
    assert result.account is not None
    assert state.error_count == 0

    state.error_count = 2
    state.last_error_at = now + 1

    result2 = select_account([state], now=now + 2)
    assert result2.account is not None
    assert result2.account.account_id == "a"


@pytest.mark.asyncio
async def test_load_selection_inputs_serializes_usage_queries_on_shared_session():
    """Usage reads sharing one repository context must never overlap."""
    from app.modules.proxy.load_balancer import LoadBalancer

    mock_accounts_repo = AsyncMock()
    mock_accounts_repo.list_accounts = AsyncMock(
        return_value=[_make_test_account(account_id="a", status=AccountStatus.ACTIVE)]
    )

    mock_usage_repo = AsyncMock()
    in_flight = 0
    max_in_flight = 0
    calls: list[str] = []

    async def guarded_query(*, window: str | None = None):
        nonlocal in_flight, max_in_flight
        label = window or "primary"
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        if in_flight > 1:
            in_flight -= 1
            raise AssertionError(f"overlapping shared-session usage read: {label}")
        calls.append(label)
        try:
            await asyncio.sleep(0)
            return {"a": _make_test_usage(account_id="a", window=label)}
        finally:
            in_flight -= 1

    mock_usage_repo.latest_by_account = AsyncMock(side_effect=guarded_query)

    mock_repos = MagicMock()
    mock_repos.accounts = mock_accounts_repo
    mock_repos.usage = mock_usage_repo
    mock_repos.__aenter__ = AsyncMock(return_value=mock_repos)
    mock_repos.__aexit__ = AsyncMock(return_value=None)

    balancer = LoadBalancer(repo_factory=lambda: mock_repos)
    result = await balancer._load_selection_inputs(model=None)

    assert max_in_flight == 1
    assert calls == ["primary", "secondary", "monthly"]
    assert result.latest_primary["a"].window == "primary"
    assert result.latest_secondary["a"].window == "secondary"
    assert result.latest_monthly["a"].window == "monthly"
    assert result.standard_latest_primary == {}
    assert result.standard_latest_secondary == {}


@pytest.mark.asyncio
async def test_load_selection_inputs_sets_burn_first_override_for_additional_quota():
    from app.modules.proxy.load_balancer import ROUTING_POLICY_BURN_FIRST, LoadBalancer

    async def _mocked_additional_filter(
        self,
        accounts: list[Account],
        *,
        model: str | None,
        limit_name: str,
        explicit_limit: bool,
        repos,
        require_fresh_evidence_account_ids: frozenset[str],
    ) -> _AdditionalLimitFilterResult:
        return _AdditionalLimitFilterResult(
            accounts=accounts,
            latest_primary={},
            latest_secondary={},
        )

    mock_accounts_repo = AsyncMock()
    mock_accounts_repo.list_accounts = AsyncMock(
        return_value=[_make_test_account(account_id="a", status=AccountStatus.ACTIVE)]
    )
    mock_repos = MagicMock()
    mock_repos.accounts = mock_accounts_repo
    mock_repos.usage.latest_by_account = AsyncMock(return_value={})
    mock_repos.additional_usage = AsyncMock()
    mock_repos.__aenter__ = AsyncMock(return_value=mock_repos)
    mock_repos.__aexit__ = AsyncMock(return_value=None)

    balancer = LoadBalancer(repo_factory=lambda: mock_repos)
    with pytest.MonkeyPatch().context() as monkeypatch:
        monkeypatch.setattr(
            "app.modules.proxy.load_balancer.LoadBalancer._filter_accounts_for_additional_limit",
            _mocked_additional_filter,
        )
        monkeypatch.setattr(
            "app.modules.proxy.load_balancer.get_settings_cache",
            lambda: SimpleNamespace(
                get=AsyncMock(
                    return_value=SimpleNamespace(additional_quota_routing_policies_json='{"codex-spark":"burn_first"}')
                )
            ),
        )
        selection_inputs = await balancer._load_selection_inputs(model=None, additional_limit_name="codex-spark")

    states, _ = _build_states(
        accounts=selection_inputs.accounts,
        latest_primary=selection_inputs.latest_primary,
        latest_secondary=selection_inputs.latest_secondary,
        latest_monthly=selection_inputs.latest_monthly,
        runtime={},
        routing_policy_override=selection_inputs.routing_policy_override,
        ignore_standard_quota_account_ids=selection_inputs.ignore_standard_quota_account_ids,
    )

    assert selection_inputs.ignore_standard_quota_status is True
    assert selection_inputs.routing_policy_override == ROUTING_POLICY_BURN_FIRST
    assert states[0].routing_policy == ROUTING_POLICY_BURN_FIRST


@pytest.mark.asyncio
async def test_security_work_filter_preserves_additional_quota_metadata():
    from app.modules.proxy.load_balancer import LoadBalancer

    account = _make_test_account(account_id="acc-security", status=AccountStatus.QUOTA_EXCEEDED)
    account.security_work_authorized = True

    async def _mocked_additional_filter(
        self,
        accounts: list[Account],
        *,
        model: str | None,
        limit_name: str,
        explicit_limit: bool,
        repos,
        require_fresh_evidence_account_ids: frozenset[str],
    ) -> _AdditionalLimitFilterResult:
        return _AdditionalLimitFilterResult(
            accounts=accounts,
            latest_primary={},
            latest_secondary={},
        )

    mock_accounts_repo = AsyncMock()
    mock_accounts_repo.list_accounts = AsyncMock(return_value=[account])
    mock_repos = MagicMock()
    mock_repos.accounts = mock_accounts_repo
    mock_repos.usage.latest_by_account = AsyncMock(return_value={})
    mock_repos.__aenter__ = AsyncMock(return_value=mock_repos)
    mock_repos.__aexit__ = AsyncMock(return_value=None)

    balancer = LoadBalancer(repo_factory=lambda: mock_repos)
    with pytest.MonkeyPatch().context() as monkeypatch:
        monkeypatch.setattr(
            "app.modules.proxy.load_balancer.LoadBalancer._filter_accounts_for_additional_limit",
            _mocked_additional_filter,
        )
        monkeypatch.setattr(
            "app.modules.proxy.load_balancer.get_settings_cache",
            lambda: SimpleNamespace(
                get=AsyncMock(return_value=SimpleNamespace(additional_quota_routing_policies_json="{}"))
            ),
        )

        selection = await balancer.select_account(
            additional_limit_name="codex-spark",
            require_security_work_authorized=True,
        )

    assert selection.account is not None
    assert selection.account.id == account.id


@pytest.mark.asyncio
async def test_load_selection_inputs_uses_canonicalized_additional_quota_alias_key():
    from app.modules.proxy.load_balancer import ROUTING_POLICY_BURN_FIRST, LoadBalancer

    async def _mocked_additional_filter(
        self,
        accounts: list[Account],
        *,
        model: str | None,
        limit_name: str,
        explicit_limit: bool,
        repos,
        require_fresh_evidence_account_ids: frozenset[str],
    ) -> _AdditionalLimitFilterResult:
        return _AdditionalLimitFilterResult(
            accounts=accounts,
            latest_primary={},
            latest_secondary={},
        )

    mock_accounts_repo = AsyncMock()
    mock_accounts_repo.list_accounts = AsyncMock(
        return_value=[_make_test_account(account_id="a", status=AccountStatus.ACTIVE)]
    )
    mock_repos = MagicMock()
    mock_repos.accounts = mock_accounts_repo
    mock_repos.usage.latest_by_account = AsyncMock(return_value={})
    mock_repos.additional_usage = AsyncMock()
    mock_repos.__aenter__ = AsyncMock(return_value=mock_repos)
    mock_repos.__aexit__ = AsyncMock(return_value=None)

    balancer = LoadBalancer(repo_factory=lambda: mock_repos)
    with pytest.MonkeyPatch().context() as monkeypatch:
        monkeypatch.setattr(
            "app.modules.proxy.load_balancer.LoadBalancer._filter_accounts_for_additional_limit",
            _mocked_additional_filter,
        )
        monkeypatch.setattr(
            "app.modules.proxy.load_balancer.get_settings_cache",
            lambda: SimpleNamespace(
                get=AsyncMock(
                    return_value=SimpleNamespace(additional_quota_routing_policies_json='{"codex-spark":"burn_first"}')
                )
            ),
        )
        selection_inputs = await balancer._load_selection_inputs(
            model=None,
            additional_limit_name="gpt-5.3-codex-spark",
        )

    states, _ = _build_states(
        accounts=selection_inputs.accounts,
        latest_primary=selection_inputs.latest_primary,
        latest_secondary=selection_inputs.latest_secondary,
        latest_monthly=selection_inputs.latest_monthly,
        runtime={},
        routing_policy_override=selection_inputs.routing_policy_override,
        ignore_standard_quota_account_ids=selection_inputs.ignore_standard_quota_account_ids,
    )

    assert selection_inputs.ignore_standard_quota_status is True
    assert selection_inputs.routing_policy_override == ROUTING_POLICY_BURN_FIRST
    assert states[0].routing_policy == ROUTING_POLICY_BURN_FIRST


@pytest.mark.asyncio
async def test_load_selection_inputs_uses_registry_additional_quota_routing_policy_by_default():
    from app.modules.proxy.load_balancer import ROUTING_POLICY_BURN_FIRST, LoadBalancer

    async def _mocked_additional_filter(
        self,
        accounts: list[Account],
        *,
        model: str | None,
        limit_name: str,
        explicit_limit: bool,
        repos,
        require_fresh_evidence_account_ids: frozenset[str],
    ) -> _AdditionalLimitFilterResult:
        return _AdditionalLimitFilterResult(
            accounts=accounts,
            latest_primary={},
            latest_secondary={},
        )

    mock_accounts_repo = AsyncMock()
    mock_accounts_repo.list_accounts = AsyncMock(
        return_value=[_make_test_account(account_id="a", status=AccountStatus.ACTIVE)]
    )
    mock_repos = MagicMock()
    mock_repos.accounts = mock_accounts_repo
    mock_repos.usage.latest_by_account = AsyncMock(return_value={})
    mock_repos.additional_usage = AsyncMock()
    mock_repos.__aenter__ = AsyncMock(return_value=mock_repos)
    mock_repos.__aexit__ = AsyncMock(return_value=None)

    balancer = LoadBalancer(repo_factory=lambda: mock_repos)
    with pytest.MonkeyPatch().context() as monkeypatch:
        monkeypatch.setattr(
            "app.modules.proxy.load_balancer.LoadBalancer._filter_accounts_for_additional_limit",
            _mocked_additional_filter,
        )
        monkeypatch.setattr(
            "app.modules.proxy.load_balancer.get_settings_cache",
            lambda: SimpleNamespace(
                get=AsyncMock(return_value=SimpleNamespace(additional_quota_routing_policies_json="{}"))
            ),
        )
        selection_inputs = await balancer._load_selection_inputs(model=None, additional_limit_name="codex-spark")

    states, _ = _build_states(
        accounts=selection_inputs.accounts,
        latest_primary=selection_inputs.latest_primary,
        latest_secondary=selection_inputs.latest_secondary,
        latest_monthly=selection_inputs.latest_monthly,
        runtime={},
        routing_policy_override=selection_inputs.routing_policy_override,
        ignore_standard_quota_account_ids=selection_inputs.ignore_standard_quota_account_ids,
    )

    assert selection_inputs.routing_policy_override == ROUTING_POLICY_BURN_FIRST
    assert states[0].routing_policy == ROUTING_POLICY_BURN_FIRST


@pytest.mark.asyncio
async def test_load_selection_inputs_inherits_account_policy_for_additional_quota_by_default():
    from app.modules.proxy.load_balancer import LoadBalancer

    async def _mocked_additional_filter(
        self,
        accounts: list[Account],
        *,
        model: str | None,
        limit_name: str,
        explicit_limit: bool,
        repos,
        require_fresh_evidence_account_ids: frozenset[str],
    ) -> _AdditionalLimitFilterResult:
        return _AdditionalLimitFilterResult(
            accounts=accounts,
            latest_primary={},
            latest_secondary={},
        )

    account = _make_test_account(account_id="a", status=AccountStatus.ACTIVE)
    account.routing_policy = "preserve"
    mock_accounts_repo = AsyncMock()
    mock_accounts_repo.list_accounts = AsyncMock(return_value=[account])
    mock_repos = MagicMock()
    mock_repos.accounts = mock_accounts_repo
    mock_repos.usage.latest_by_account = AsyncMock(return_value={})
    mock_repos.additional_usage = AsyncMock()
    mock_repos.__aenter__ = AsyncMock(return_value=mock_repos)
    mock_repos.__aexit__ = AsyncMock(return_value=None)

    balancer = LoadBalancer(repo_factory=lambda: mock_repos)
    with pytest.MonkeyPatch().context() as monkeypatch:
        monkeypatch.setattr(
            "app.modules.proxy.load_balancer.LoadBalancer._filter_accounts_for_additional_limit",
            _mocked_additional_filter,
        )
        monkeypatch.setattr(
            "app.modules.proxy.load_balancer.get_settings_cache",
            lambda: SimpleNamespace(
                get=AsyncMock(
                    return_value=SimpleNamespace(additional_quota_routing_policies_json='{"codex-spark":"inherit"}')
                )
            ),
        )
        selection_inputs = await balancer._load_selection_inputs(model=None, additional_limit_name="codex-spark")

    states, _ = _build_states(
        accounts=selection_inputs.accounts,
        latest_primary=selection_inputs.latest_primary,
        latest_secondary=selection_inputs.latest_secondary,
        latest_monthly=selection_inputs.latest_monthly,
        runtime={},
        routing_policy_override=selection_inputs.routing_policy_override,
    )

    assert selection_inputs.routing_policy_override is None
    assert states[0].routing_policy == "preserve"


@pytest.mark.asyncio
async def test_load_selection_inputs_preserves_sync_quota_planner_settings():
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.proxy.load_balancer import LoadBalancer
    from app.modules.quota_planner.logic import PlannerSettings

    planner_settings = PlannerSettings(mode="enforce", timezone="Asia/Tbilisi")
    mock_repos = MagicMock()
    mock_repos.accounts.list_accounts = AsyncMock(return_value=[])
    mock_repos.quota_planner.get_settings = lambda: planner_settings
    mock_repos.__aenter__ = AsyncMock(return_value=mock_repos)
    mock_repos.__aexit__ = AsyncMock(return_value=None)
    balancer = LoadBalancer(repo_factory=lambda: mock_repos)

    result = await balancer._load_selection_inputs(model="gpt-sync-planner-settings")

    assert result.quota_planner_settings is planner_settings


def test_select_account_capacity_weighted_pro_plus_same_usage_prefers_pro_by_capacity():
    random.seed(11)
    n = 2000
    pro = AccountState(
        "pro",
        AccountStatus.ACTIVE,
        used_percent=50.0,
        secondary_used_percent=10.0,
        plan_type="pro",
        capacity_credits=50400.0,
    )
    plus = AccountState(
        "plus",
        AccountStatus.ACTIVE,
        used_percent=50.0,
        secondary_used_percent=10.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )

    counts = {"pro": 0, "plus": 0}
    for _ in range(n):
        result = select_account([pro, plus], routing_strategy="capacity_weighted")
        assert result.account is not None
        counts[result.account.account_id] += 1

    pro_ratio = counts["pro"] / n
    expected_pro_ratio = 50400.0 / (50400.0 + 7560.0)
    assert abs(pro_ratio - expected_pro_ratio) <= 0.05


def test_select_account_capacity_weighted_same_tier_lower_usage_selected_more():
    random.seed(22)
    n = 2000
    low_usage = AccountState(
        "plus-low",
        AccountStatus.ACTIVE,
        used_percent=20.0,
        secondary_used_percent=20.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )
    high_usage = AccountState(
        "plus-high",
        AccountStatus.ACTIVE,
        used_percent=80.0,
        secondary_used_percent=80.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )

    counts = {"plus-low": 0, "plus-high": 0}
    for _ in range(n):
        result = select_account([low_usage, high_usage], routing_strategy="capacity_weighted")
        assert result.account is not None
        counts[result.account.account_id] += 1

    low_ratio = counts["plus-low"] / n
    expected_low_ratio = 0.8
    assert abs(low_ratio - expected_low_ratio) <= 0.05


def test_select_account_capacity_weighted_all_exhausted_falls_back_deterministically():
    a = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=60.0,
        secondary_used_percent=100.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )
    b = AccountState(
        "b",
        AccountStatus.ACTIVE,
        used_percent=40.0,
        secondary_used_percent=100.0,
        plan_type="pro",
        capacity_credits=50400.0,
    )

    for _ in range(50):
        result = select_account([a, b], routing_strategy="capacity_weighted")
        assert result.account is not None
        assert result.account.account_id == "b"


def test_select_account_capacity_weighted_single_account_always_selected():
    only = AccountState(
        "only",
        AccountStatus.ACTIVE,
        used_percent=77.0,
        secondary_used_percent=55.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )

    for _ in range(100):
        result = select_account([only], routing_strategy="capacity_weighted")
        assert result.account is not None
        assert result.account.account_id == "only"


def test_select_account_capacity_weighted_zero_capacity_treated_as_zero_weight():
    random.seed(33)
    zero_capacity = AccountState(
        "zero-capacity",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        plan_type="plus",
        capacity_credits=0.0,
    )
    weighted = AccountState(
        "weighted",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )

    for _ in range(200):
        result = select_account([zero_capacity, weighted], routing_strategy="capacity_weighted")
        assert result.account is not None
        assert result.account.account_id == "weighted"


def test_select_account_capacity_weighted_unknown_plan_uses_conservative_fallback_weight():
    random.seed(34)
    n = 2000
    unknown_plan = AccountState(
        "unknown-plan",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        plan_type="unknown",
        capacity_credits=None,
    )
    plus = AccountState(
        "plus",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )

    counts = {"unknown-plan": 0, "plus": 0}
    for _ in range(n):
        result = select_account([unknown_plan, plus], routing_strategy="capacity_weighted")
        assert result.account is not None
        counts[result.account.account_id] += 1

    unknown_ratio = counts["unknown-plan"] / n
    assert 0.05 <= unknown_ratio <= 0.25
    assert counts["plus"] > counts["unknown-plan"]


@pytest.mark.parametrize("plan_type", ["pro", "prolite", "promax", "team", "business", "enterprise"])
def test_additional_quota_applies_to_quota_enforced_and_unmapped_plans(plan_type):
    assert _additional_quota_applies_to_plan(quota_key="codex_spark", plan_type=plan_type) is True


def test_additional_quota_applies_conservatively_when_plan_is_missing():
    assert _additional_quota_applies_to_plan(quota_key="codex_spark", plan_type=None) is True


def test_additional_quota_applies_conservatively_when_plan_is_unknown():
    assert _additional_quota_applies_to_plan(quota_key="codex_spark", plan_type="unknown") is True


@pytest.mark.parametrize("plan_type", ["free", "plus", "edu"])
def test_additional_quota_does_not_apply_to_known_non_additional_quota_plans(plan_type):
    assert _additional_quota_applies_to_plan(quota_key="codex_spark", plan_type=plan_type) is False


def test_select_account_capacity_weighted_education_alias_uses_edu_capacity():
    random.seed(35)
    n = 2000
    education = AccountState(
        "education",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        plan_type="education",
        capacity_credits=None,
    )
    plus = AccountState(
        "plus",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )

    counts = {"education": 0, "plus": 0}
    for _ in range(n):
        result = select_account([education, plus], routing_strategy="capacity_weighted")
        assert result.account is not None
        counts[result.account.account_id] += 1

    education_ratio = counts["education"] / n
    assert 0.45 <= education_ratio <= 0.55


@pytest.mark.parametrize("routing_strategy", ["capacity_weighted", "relative_availability"])
def test_select_account_promax_uses_pro_capacity_not_unknown_plan_fallback(routing_strategy):
    random.seed(36)
    n = 2000
    promax = AccountState(
        "promax",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        plan_type="promax",
        capacity_credits=None,
    )
    pro = AccountState(
        "pro",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        plan_type="pro",
        capacity_credits=50400.0,
    )

    counts = {"promax": 0, "pro": 0}
    for _ in range(n):
        result = select_account([promax, pro], routing_strategy=routing_strategy)
        assert result.account is not None
        counts[result.account.account_id] += 1

    promax_ratio = counts["promax"] / n
    assert 0.45 <= promax_ratio <= 0.55


def test_select_account_capacity_weighted_three_tiers_distribution_matches_capacity():
    random.seed(44)
    n = 2000
    pro = AccountState(
        "pro",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=0.0,
        plan_type="pro",
        capacity_credits=50400.0,
    )
    plus = AccountState(
        "plus",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=0.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )
    free = AccountState(
        "free",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=0.0,
        plan_type="free",
        capacity_credits=1134.0,
    )

    counts = {"pro": 0, "plus": 0, "free": 0}
    for _ in range(n):
        result = select_account([pro, plus, free], routing_strategy="capacity_weighted")
        assert result.account is not None
        counts[result.account.account_id] += 1

    pro_ratio = counts["pro"] / n
    plus_ratio = counts["plus"] / n
    free_ratio = counts["free"] / n
    total_capacity = 50400.0 + 7560.0 + 1134.0

    assert abs(pro_ratio - (50400.0 / total_capacity)) <= 0.05
    assert abs(plus_ratio - (7560.0 / total_capacity)) <= 0.05
    assert abs(free_ratio - (1134.0 / total_capacity)) <= 0.05
    assert pro_ratio > plus_ratio > free_ratio


def test_select_account_capacity_weighted_prefers_earlier_reset_bucket():
    random.seed(55)
    now = time.time()
    early = AccountState(
        "early",
        AccountStatus.ACTIVE,
        used_percent=80.0,
        secondary_used_percent=80.0,
        secondary_reset_at=int(now + 2 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    late = AccountState(
        "late",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        secondary_reset_at=int(now + 4 * 24 * 3600),
        plan_type="pro",
        capacity_credits=50400.0,
    )

    for _ in range(100):
        result = select_account(
            [early, late],
            now=now,
            prefer_earlier_reset=True,
            routing_strategy="capacity_weighted",
        )
        assert result.account is not None
        assert result.account.account_id == "early"


def test_all_primary_pressured_fallback_skips_unavailable_account():
    now = time.time()
    states = [
        AccountState(
            "blocked",
            AccountStatus.ACTIVE,
            used_percent=96.0,
            secondary_used_percent=5.0,
            cooldown_until=now + 60,
        ),
        AccountState(
            "available",
            AccountStatus.ACTIVE,
            used_percent=98.0,
            secondary_used_percent=90.0,
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "available"


def test_budget_safe_selection_preserves_secondary_first_when_all_primary_safe():
    states = [
        AccountState("secondary-high", AccountStatus.ACTIVE, used_percent=10.0, secondary_used_percent=90.0),
        AccountState("secondary-low", AccountStatus.ACTIVE, used_percent=20.0, secondary_used_percent=1.0),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "secondary-low"


def test_all_primary_pressured_fallback_prefers_healthy_over_draining():
    states = [
        AccountState(
            "draining",
            AccountStatus.ACTIVE,
            used_percent=96.0,
            secondary_used_percent=5.0,
            health_tier=1,
        ),
        AccountState(
            "healthy",
            AccountStatus.ACTIVE,
            used_percent=98.0,
            secondary_used_percent=90.0,
            health_tier=0,
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "healthy"


def test_primary_pressured_fallback_ignores_unavailable_safe_accounts():
    states = [
        AccountState(
            "safe-but-exhausted",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=10.0,
            secondary_used_percent=10.0,
        ),
        AccountState(
            "higher-primary",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=1.0,
        ),
        AccountState(
            "lower-primary",
            AccountStatus.ACTIVE,
            used_percent=96.0,
            secondary_used_percent=99.0,
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "lower-primary"


def test_primary_pressured_fallback_preserves_additional_quota_standard_ignore():
    states = [
        AccountState(
            "additional-quota-available",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=96.0,
            secondary_used_percent=97.0,
            reset_at=int(time.time() + 3600),
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
        ignore_standard_quota=True,
    )

    assert result.account is not None
    assert result.account.account_id == "additional-quota-available"


def test_all_primary_pressured_fallback_honors_primary_reset_preference():
    now = time.time()
    states = [
        AccountState(
            "late",
            AccountStatus.ACTIVE,
            used_percent=98.0,
            secondary_used_percent=50.0,
            primary_reset_at=int(now + 4 * 3600),
            secondary_reset_at=int(now + 3600),
        ),
        AccountState(
            "early",
            AccountStatus.ACTIVE,
            used_percent=98.0,
            secondary_used_percent=50.0,
            primary_reset_at=int(now + 30 * 60),
            secondary_reset_at=int(now + 7 * 24 * 3600),
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=True,
        prefer_earlier_reset_window="primary",
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "early"


def test_drain_budget_safe_selection_filters_over_threshold_accounts():
    states = [
        AccountState(
            "over-budget-lowest-capacity",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=10.0,
        ),
        AccountState(
            "under-budget",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="sequential_drain",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "under-budget"


def test_burn_first_selection_honors_primary_reset_preference():
    now = time.time()
    states = [
        AccountState(
            "secondary-early-primary-late",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            primary_reset_at=int(now + 6 * 3600),
            secondary_reset_at=int(now + 30 * 60),
            routing_policy="burn_first",
        ),
        AccountState(
            "primary-early-secondary-late",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            primary_reset_at=int(now + 30 * 60),
            secondary_reset_at=int(now + 6 * 3600),
            routing_policy="burn_first",
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=True,
        prefer_earlier_reset_window="primary",
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "primary-early-secondary-late"


def test_primary_pressured_fallback_honors_reset_bucket_before_primary_usage():
    now = time.time()
    states = [
        AccountState(
            "earlier-reset-higher-primary",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=1.0,
            secondary_reset_at=int(now + 3600),
        ),
        AccountState(
            "later-reset-lower-primary",
            AccountStatus.ACTIVE,
            used_percent=96.0,
            secondary_used_percent=99.0,
            secondary_reset_at=int(now + 7 * 24 * 3600),
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=True,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "earlier-reset-higher-primary"


def test_sticky_budget_threshold_still_counts_secondary_pressure():
    state = AccountState(
        "sticky",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=99.0,
    )

    assert _state_above_sticky_budget_threshold(state, 95.0) is True


def test_select_account_uses_requested_limit_usage_before_account_usage():
    states = [
        AccountState(
            "account-high-limit-low",
            AccountStatus.ACTIVE,
            used_percent=90.0,
            secondary_used_percent=90.0,
            priority_used_percent=10.0,
            priority_secondary_used_percent=10.0,
        ),
        AccountState(
            "account-low-limit-high",
            AccountStatus.ACTIVE,
            used_percent=20.0,
            secondary_used_percent=20.0,
            priority_used_percent=80.0,
            priority_secondary_used_percent=80.0,
        ),
    ]

    result = select_account(states, routing_strategy="usage_weighted")

    assert result.account is not None
    assert result.account.account_id == "account-high-limit-low"


def test_select_account_uses_requested_limit_reset_for_burn_first():
    now = time.time()
    states = [
        AccountState(
            "base-early-limit-late",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            secondary_reset_at=int(now + 3600),
            priority_used_percent=10.0,
            priority_secondary_used_percent=10.0,
            priority_reset_at=int(now + 5 * 24 * 3600),
        ),
        AccountState(
            "base-late-limit-early",
            AccountStatus.ACTIVE,
            used_percent=90.0,
            secondary_used_percent=90.0,
            secondary_reset_at=int(now + 5 * 24 * 3600),
            priority_used_percent=90.0,
            priority_secondary_used_percent=90.0,
            priority_reset_at=int(now + 3600),
        ),
    ]

    result = select_account(
        states,
        now=now,
        prefer_earlier_reset=True,
        routing_strategy="usage_weighted",
    )

    assert result.account is not None
    assert result.account.account_id == "base-late-limit-early"


def test_budget_safe_selection_uses_requested_limit_pressure():
    states = [
        AccountState(
            "base-pressured-limit-safe",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=99.0,
            priority_used_percent=10.0,
            priority_secondary_used_percent=10.0,
        ),
        AccountState(
            "base-safe-limit-pressured",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=10.0,
            priority_used_percent=99.0,
            priority_secondary_used_percent=99.0,
        ),
    ]

    result = _select_account_preferring_budget_safe(
        states,
        prefer_earlier_reset=False,
        routing_strategy="usage_weighted",
        budget_threshold_pct=95.0,
    )

    assert result.account is not None
    assert result.account.account_id == "base-pressured-limit-safe"


def test_sticky_budget_threshold_uses_requested_limit_pressure():
    state = AccountState(
        "sticky",
        AccountStatus.ACTIVE,
        used_percent=99.0,
        secondary_used_percent=99.0,
        priority_used_percent=10.0,
        priority_secondary_used_percent=10.0,
    )

    assert _state_above_sticky_budget_threshold(state, 95.0) is False


def test_select_account_capacity_weighted_prefers_capacity_within_same_reset_bucket():
    random.seed(66)
    n = 2000
    now = time.time()
    pro = AccountState(
        "pro",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        secondary_reset_at=int(now + 3 * 3600),
        plan_type="pro",
        capacity_credits=50400.0,
    )
    plus = AccountState(
        "plus",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        secondary_reset_at=int(now + 2 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    late = AccountState(
        "late",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 5 * 24 * 3600),
        plan_type="enterprise",
        capacity_credits=50400.0,
    )

    counts = {"pro": 0, "plus": 0, "late": 0}
    for _ in range(n):
        result = select_account(
            [pro, plus, late],
            now=now,
            prefer_earlier_reset=True,
            routing_strategy="capacity_weighted",
        )
        assert result.account is not None
        counts[result.account.account_id] += 1

    assert counts["late"] == 0
    pro_ratio = counts["pro"] / n
    expected_pro_ratio = 50400.0 / (50400.0 + 7560.0)
    assert abs(pro_ratio - expected_pro_ratio) <= 0.05


def test_select_account_capacity_weighted_preserves_sampling_with_equal_planner_costs():
    random.seed(67)
    n = 2000
    pro = AccountState(
        "pro",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        plan_type="pro",
        capacity_credits=50400.0,
    )
    plus = AccountState(
        "plus",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )

    counts = {"pro": 0, "plus": 0}
    for _ in range(n):
        result = select_account(
            [pro, plus],
            routing_strategy="capacity_weighted",
            routing_costs={
                "pro": RoutingCost(total=1.0, reason="same_planner_cost"),
                "plus": RoutingCost(total=1.0, reason="same_planner_cost"),
            },
        )
        assert result.account is not None
        counts[result.account.account_id] += 1

    pro_ratio = counts["pro"] / n
    expected_pro_ratio = 50400.0 / (50400.0 + 7560.0)
    assert abs(pro_ratio - expected_pro_ratio) <= 0.05


def test_select_account_capacity_weighted_filters_higher_planner_costs_before_sampling():
    random.seed(68)
    low_cost_plus = AccountState(
        "low-cost-plus",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )
    high_cost_pro = AccountState(
        "high-cost-pro",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_used_percent=10.0,
        plan_type="pro",
        capacity_credits=50400.0,
    )

    for _ in range(100):
        result = select_account(
            [low_cost_plus, high_cost_pro],
            routing_strategy="capacity_weighted",
            routing_costs={
                "low-cost-plus": RoutingCost(total=1.0, reason="inside_work"),
                "high-cost-pro": RoutingCost(total=5.0, reason="cold_start"),
            },
        )
        assert result.account is not None
        assert result.account.account_id == "low-cost-plus"


def test_select_account_capacity_weighted_with_prefer_deprioritizes_missing_reset():
    random.seed(77)
    now = time.time()
    missing_reset = AccountState(
        "missing-reset",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=None,
        plan_type="pro",
        capacity_credits=50400.0,
    )
    known_reset = AccountState(
        "known-reset",
        AccountStatus.ACTIVE,
        used_percent=95.0,
        secondary_used_percent=95.0,
        secondary_reset_at=int(now + 2 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )

    for _ in range(100):
        result = select_account(
            [missing_reset, known_reset],
            now=now,
            prefer_earlier_reset=True,
            routing_strategy="capacity_weighted",
        )
        assert result.account is not None
        assert result.account.account_id == "known-reset"


def test_select_account_capacity_weighted_with_prefer_falls_back_when_earliest_bucket_zero_weight():
    random.seed(88)
    now = time.time()
    earliest_high_usage = AccountState(
        "earliest-high-usage",
        AccountStatus.ACTIVE,
        used_percent=30.0,
        secondary_used_percent=100.0,
        secondary_reset_at=int(now + 2 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    earliest_lower_usage = AccountState(
        "earliest-lower-usage",
        AccountStatus.ACTIVE,
        used_percent=20.0,
        secondary_used_percent=100.0,
        secondary_reset_at=int(now + 3 * 3600),
        plan_type="pro",
        capacity_credits=50400.0,
    )
    later_healthy = AccountState(
        "later-healthy",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 3 * 24 * 3600),
        plan_type="enterprise",
        capacity_credits=50400.0,
    )

    for _ in range(100):
        result = select_account(
            [earliest_high_usage, earliest_lower_usage, later_healthy],
            now=now,
            prefer_earlier_reset=True,
            routing_strategy="capacity_weighted",
        )
        assert result.account is not None
        assert result.account.account_id == "earliest-lower-usage"


def test_apply_usage_quota_allows_secondary_100_when_credits_exist():
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.ACTIVE,
        primary_used=11.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=None,
        secondary_used=100.0,
        secondary_reset=1_700_010_000,
        credits_has=True,
        credits_unlimited=False,
        credits_balance=959.0,
    )
    assert status == AccountStatus.ACTIVE
    assert used_percent == 11.0
    assert reset_at is None


@pytest.mark.parametrize("credits_balance", [None, 0.0])
def test_apply_usage_quota_secondary_exhausted_credits_has_without_positive_balance_stays_quota_exceeded(
    credits_balance: float | None,
) -> None:
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.ACTIVE,
        primary_used=0.0,
        primary_reset=1_788_722_939,
        primary_window_minutes=300,
        runtime_reset=None,
        secondary_used=100.0,
        secondary_reset=1_789_131_968,
        credits_has=True,
        credits_unlimited=False,
        credits_balance=credits_balance,
    )

    assert status == AccountStatus.QUOTA_EXCEEDED
    assert used_percent == 100.0
    assert reset_at == 1_789_131_968


@pytest.mark.parametrize(
    "persisted_status",
    [AccountStatus.ACTIVE, AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED],
)
@pytest.mark.parametrize(
    ("credits_has", "credits_unlimited", "credits_balance"),
    [(True, False, None), (True, False, 0.0), (None, None, None)],
    ids=["bare_flag_missing_balance", "bare_flag_zero_balance", "no_credit_metadata"],
)
def test_apply_usage_quota_both_windows_exhausted_without_spendable_credits_stays_quota_exceeded(
    persisted_status: AccountStatus,
    credits_has: bool | None,
    credits_unlimited: bool | None,
    credits_balance: float | None,
) -> None:
    status, used_percent, reset_at = apply_usage_quota(
        status=persisted_status,
        primary_used=100.0,
        primary_reset=1_700_000_300,
        primary_window_minutes=300,
        runtime_reset=None,
        secondary_used=100.0,
        secondary_reset=1_789_131_968,
        credits_has=credits_has,
        credits_unlimited=credits_unlimited,
        credits_balance=credits_balance,
    )

    assert status == AccountStatus.QUOTA_EXCEEDED
    assert used_percent == 100.0
    assert reset_at == 1_789_131_968


@pytest.mark.parametrize("credits_balance", [None, 0.0])
def test_apply_usage_quota_primary_exhausted_with_unexhausted_secondary_keeps_rate_limited(
    credits_balance: float | None,
) -> None:
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.ACTIVE,
        primary_used=100.0,
        primary_reset=1_700_000_300,
        primary_window_minutes=300,
        runtime_reset=None,
        secondary_used=40.0,
        secondary_reset=1_789_131_968,
        credits_has=True,
        credits_unlimited=False,
        credits_balance=credits_balance,
    )

    assert status == AccountStatus.RATE_LIMITED
    assert used_percent == 100.0
    assert reset_at == 1_700_000_300


def test_apply_usage_quota_clamps_exhausted_primary_without_status_inference() -> None:
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.ACTIVE,
        primary_used=120.0,
        primary_reset=1_700_000_300,
        primary_window_minutes=300,
        runtime_reset=None,
        secondary_used=0.0,
        secondary_reset=1_789_131_968,
        infer_status_from_usage=False,
    )

    assert status == AccountStatus.ACTIVE
    assert used_percent == 100.0
    assert reset_at is None


def test_apply_usage_quota_secondary_exhausted_allows_unlimited_credits() -> None:
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.ACTIVE,
        primary_used=0.0,
        primary_reset=1_788_722_939,
        primary_window_minutes=300,
        runtime_reset=None,
        secondary_used=100.0,
        secondary_reset=1_789_131_968,
        credits_has=True,
        credits_unlimited=True,
        credits_balance=None,
    )

    assert status == AccountStatus.ACTIVE
    assert used_percent == 0.0
    assert reset_at is None


def test_apply_usage_quota_keeps_primary_100_rate_limited_with_credits():
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.ACTIVE,
        primary_used=100.0,
        primary_reset=1_700_005_000,
        primary_window_minutes=None,
        runtime_reset=None,
        secondary_used=100.0,
        secondary_reset=1_700_010_000,
        credits_has=True,
        credits_unlimited=False,
        credits_balance=959.0,
    )
    assert status == AccountStatus.RATE_LIMITED
    assert used_percent == 100.0
    assert reset_at == 1_700_005_000


def test_apply_usage_quota_keeps_primary_100_rate_limited_without_credits():
    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.ACTIVE,
        primary_used=100.0,
        primary_reset=1_700_005_000,
        primary_window_minutes=None,
        runtime_reset=None,
        secondary_used=99.0,
        secondary_reset=1_700_010_000,
        credits_has=False,
        credits_unlimited=False,
        credits_balance=0.0,
    )
    assert status == AccountStatus.RATE_LIMITED
    assert used_percent == 100.0
    assert reset_at == 1_700_005_000


def test_apply_usage_quota_preserves_rate_limited_runtime_reset_when_credits_balance_positive(monkeypatch):
    now = 1_700_000_000.0
    future = now + 3600.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.RATE_LIMITED,
        primary_used=99.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=future,
        secondary_used=100.0,
        secondary_reset=1_700_010_000,
        credits_has=None,
        credits_unlimited=None,
        credits_balance=1.0,
    )
    assert status == AccountStatus.RATE_LIMITED
    assert used_percent == 99.0
    assert reset_at == future


def test_apply_usage_quota_preserves_rate_limited_when_status_rate_limited_with_primary_100_and_credits(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    future = now + 120.0

    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.RATE_LIMITED,
        primary_used=100.0,
        primary_reset=1_700_005_000,
        primary_window_minutes=None,
        runtime_reset=future,
        secondary_used=None,
        secondary_reset=None,
        credits_has=True,
        credits_unlimited=False,
        credits_balance=959.0,
    )
    assert status == AccountStatus.RATE_LIMITED
    assert used_percent == 100.0
    assert reset_at == 1_700_005_000


def test_apply_usage_quota_clears_quota_exceeded_when_credits_balance_positive(monkeypatch):
    now = 1_700_000_000.0
    future = now + 3600.0
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    status, used_percent, reset_at = apply_usage_quota(
        status=AccountStatus.QUOTA_EXCEEDED,
        primary_used=20.0,
        primary_reset=None,
        primary_window_minutes=None,
        runtime_reset=future,
        secondary_used=100.0,
        secondary_reset=1_700_010_000,
        credits_has=None,
        credits_unlimited=None,
        credits_balance=1.0,
    )
    assert status == AccountStatus.ACTIVE
    assert used_percent == 20.0
    assert reset_at is None


def test_select_account_relative_availability_prefers_more_urgent_weekly_capacity():
    random.seed(101)
    now = time.time()
    soon_plus = AccountState(
        "soon-plus",
        AccountStatus.ACTIVE,
        used_percent=60.0,
        secondary_used_percent=60.0,
        secondary_reset_at=int(now + 6 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    later_pro = AccountState(
        "later-pro",
        AccountStatus.ACTIVE,
        used_percent=60.0,
        secondary_used_percent=60.0,
        secondary_reset_at=int(now + 72 * 3600),
        plan_type="pro",
        capacity_credits=50400.0,
    )

    counts = {"soon-plus": 0, "later-pro": 0}
    for _ in range(2000):
        result = select_account([soon_plus, later_pro], now=now, routing_strategy="relative_availability")
        assert result.account is not None
        counts[result.account.account_id] += 1

    assert counts["soon-plus"] > counts["later-pro"]


def test_select_account_relative_availability_filters_higher_planner_costs():
    now = time.time()
    low_cost = AccountState(
        "low-cost",
        AccountStatus.ACTIVE,
        used_percent=90.0,
        secondary_used_percent=90.0,
        secondary_reset_at=int(now + 24 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    high_cost_urgent = AccountState(
        "high-cost-urgent",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 3600),
        plan_type="pro",
        capacity_credits=50400.0,
    )

    result = select_account(
        [low_cost, high_cost_urgent],
        now=now,
        routing_strategy="relative_availability",
        deterministic_probe=True,
        routing_costs={
            "low-cost": RoutingCost(total=1.0, reason="budget_safe"),
            "high-cost-urgent": RoutingCost(total=9.0, reason="expensive"),
        },
    )
    assert result.account is not None
    assert result.account.account_id == "low-cost"


def test_select_account_relative_availability_ignores_prefer_earlier_reset_bucket():
    now = time.time()
    early_low = AccountState(
        "early-low",
        AccountStatus.ACTIVE,
        used_percent=90.0,
        secondary_used_percent=90.0,
        secondary_reset_at=int(now + 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    later_high = AccountState(
        "later-high",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 6 * 3600),
        plan_type="pro",
        capacity_credits=50400.0,
    )

    result = select_account(
        [early_low, later_high],
        now=now,
        prefer_earlier_reset=True,
        routing_strategy="relative_availability",
        deterministic_probe=True,
    )
    assert result.account is not None
    assert result.account.account_id == "later-high"


def test_select_account_relative_availability_missing_reset_uses_seven_day_fallback():
    now = time.time()
    missing_reset = AccountState(
        "missing-reset",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=None,
        plan_type="pro",
        capacity_credits=50400.0,
    )
    known_reset = AccountState(
        "known-reset",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 24 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )

    result = select_account(
        [missing_reset, known_reset],
        now=now,
        routing_strategy="relative_availability",
        deterministic_probe=True,
    )
    assert result.account is not None
    assert result.account.account_id == "known-reset"


def test_select_account_relative_availability_clamps_divisor_floor_to_five_minutes():
    now = time.time()
    first = AccountState(
        "a",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 5),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    second = AccountState(
        "b",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 299),
        plan_type="plus",
        capacity_credits=7560.0,
    )

    result = select_account(
        [first, second],
        now=now,
        routing_strategy="relative_availability",
        deterministic_probe=True,
    )
    assert result.account is not None
    assert result.account.account_id == "a"


def test_select_account_fill_first_picks_highest_primary_used_percent():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=30.0),
        AccountState("b", AccountStatus.ACTIVE, used_percent=5.0),
        AccountState("c", AccountStatus.ACTIVE, used_percent=0.0),
    ]
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    assert result.account.account_id == "a"


def test_select_account_fill_first_breaks_ties_by_account_id():
    now = 1_700_000_000.0
    states = [
        AccountState("zeta", AccountStatus.ACTIVE, used_percent=0.0),
        AccountState("alpha", AccountStatus.ACTIVE, used_percent=0.0),
        AccountState("mike", AccountStatus.ACTIVE, used_percent=0.0),
    ]
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    assert result.account.account_id == "alpha"


def test_select_account_fill_first_treats_none_used_percent_as_zero():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=10.0),
        AccountState("b", AccountStatus.ACTIVE, used_percent=None),
    ]
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    assert result.account.account_id == "a"


def test_select_account_fill_first_is_deterministic_across_calls():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.ACTIVE, used_percent=12.0),
        AccountState("b", AccountStatus.ACTIVE, used_percent=4.0),
        AccountState("c", AccountStatus.ACTIVE, used_percent=80.0),
    ]
    selections: set[str] = set()
    for _ in range(50):
        result = select_account(states, now=now, routing_strategy="fill_first")
        assert result.account is not None
        selections.add(result.account.account_id)
    assert selections == {"c"}


def test_select_account_fill_first_skips_rate_limited_account():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.RATE_LIMITED, used_percent=0.0, reset_at=int(now + 60)),
        AccountState("b", AccountStatus.ACTIVE, used_percent=5.0),
        AccountState("c", AccountStatus.ACTIVE, used_percent=20.0),
    ]
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    assert result.account.account_id == "c"


def test_select_account_fill_first_skips_quota_exceeded_account():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "a",
            AccountStatus.QUOTA_EXCEEDED,
            used_percent=100.0,
            reset_at=int(now + 3600),
            cooldown_until=now + 60,
        ),
        AccountState("b", AccountStatus.ACTIVE, used_percent=10.0),
        AccountState("c", AccountStatus.ACTIVE, used_percent=70.0),
    ]
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    assert result.account.account_id == "c"


def test_select_account_fill_first_prefers_healthy_over_draining():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "draining-low",
            AccountStatus.ACTIVE,
            used_percent=1.0,
            health_tier=1,
        ),
        AccountState(
            "healthy-mid",
            AccountStatus.ACTIVE,
            used_percent=40.0,
            health_tier=0,
        ),
    ]
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    assert result.account.account_id == "healthy-mid"


def test_select_account_fill_first_falls_back_to_draining_when_no_healthy():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "draining-low",
            AccountStatus.ACTIVE,
            used_percent=1.0,
            health_tier=1,
        ),
        AccountState(
            "draining-mid",
            AccountStatus.ACTIVE,
            used_percent=40.0,
            health_tier=1,
        ),
    ]
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    assert result.account.account_id == "draining-mid"


def test_select_account_fill_first_prefer_earlier_reset_filters_pool():
    now = 1_700_000_000.0
    early_high_usage = AccountState(
        "early-high",
        AccountStatus.ACTIVE,
        used_percent=80.0,
        secondary_reset_at=int(now + 2 * 3600),
    )
    early_low_usage = AccountState(
        "early-low",
        AccountStatus.ACTIVE,
        used_percent=10.0,
        secondary_reset_at=int(now + 3 * 3600),
    )
    late_zero_usage = AccountState(
        "late-zero",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_reset_at=int(now + 5 * 24 * 3600),
    )
    result = select_account(
        [early_high_usage, early_low_usage, late_zero_usage],
        now=now,
        prefer_earlier_reset=True,
        routing_strategy="fill_first",
    )
    assert result.account is not None
    assert result.account.account_id == "early-high"


def test_select_account_fill_first_returns_no_available_when_pool_empty():
    now = 1_700_000_000.0
    states = [
        AccountState("a", AccountStatus.PAUSED),
        AccountState("b", AccountStatus.DEACTIVATED),
    ]
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is None
    assert result.error_message is not None


def test_select_account_fill_first_cycle_after_account_drops_out():
    now = 1_700_000_000.0
    a = AccountState("a", AccountStatus.ACTIVE, used_percent=0.0)
    b = AccountState("b", AccountStatus.ACTIVE, used_percent=0.0)
    c = AccountState("c", AccountStatus.ACTIVE, used_percent=0.0)
    states = [a, b, c]

    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    assert result.account.account_id == "a"

    a.used_percent = 50.0
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    assert result.account.account_id == "a"

    a.status = AccountStatus.RATE_LIMITED
    a.reset_at = int(now + 600)
    b.used_percent = 60.0
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    assert result.account.account_id == "b"

    a.status = AccountStatus.ACTIVE
    a.used_percent = 0.0
    a.reset_at = None
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    assert result.account.account_id == "b"


def test_select_account_relative_availability_top_k_limits_weighted_draw():
    random.seed(202)
    now = time.time()
    leader = AccountState(
        "leader",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    runner_up = AccountState(
        "runner-up",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 2 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    tail = AccountState(
        "tail",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 3 * 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )

    for _ in range(200):
        result = select_account(
            [leader, runner_up, tail],
            now=now,
            routing_strategy="relative_availability",
            relative_availability_top_k=1,
        )
        assert result.account is not None
        assert result.account.account_id == "leader"


def test_select_account_relative_availability_power_sharpens_preference_for_the_leader():
    now = time.time()
    leader = AccountState(
        "leader",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 3600),
        plan_type="plus",
        capacity_credits=7560.0,
    )
    close_second = AccountState(
        "close-second",
        AccountStatus.ACTIVE,
        used_percent=0.0,
        secondary_used_percent=0.0,
        secondary_reset_at=int(now + 4500),
        plan_type="plus",
        capacity_credits=7560.0,
    )

    counts_power_1 = {"leader": 0, "close-second": 0}
    random.seed(303)
    for _ in range(3000):
        result = select_account(
            [leader, close_second],
            now=now,
            routing_strategy="relative_availability",
            relative_availability_power=1.0,
        )
        assert result.account is not None
        counts_power_1[result.account.account_id] += 1

    counts_power_4 = {"leader": 0, "close-second": 0}
    random.seed(303)
    for _ in range(3000):
        result = select_account(
            [leader, close_second],
            now=now,
            routing_strategy="relative_availability",
            relative_availability_power=4.0,
        )
        assert result.account is not None
        counts_power_4[result.account.account_id] += 1

    leader_ratio_power_1 = counts_power_1["leader"] / 3000
    leader_ratio_power_4 = counts_power_4["leader"] / 3000
    assert leader_ratio_power_4 > leader_ratio_power_1 + 0.05


def test_select_account_fill_first_secondary_used_breaks_primary_tie_high_first():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "alpha",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=29.0,
        ),
        AccountState(
            "bravo",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=98.0,
        ),
        AccountState(
            "charlie",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=93.0,
        ),
    ]
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    # bravo has the highest secondary_used (98%), so least remaining weekly
    # capacity, so it gets drained first.
    assert result.account.account_id == "bravo"


def test_select_account_fill_first_secondary_tie_falls_back_to_account_id():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "zeta",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=98.0,
        ),
        AccountState(
            "alpha",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=98.0,
        ),
        AccountState(
            "mike",
            AccountStatus.ACTIVE,
            used_percent=99.0,
            secondary_used_percent=98.0,
        ),
    ]
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    assert result.account.account_id == "alpha"


def test_select_account_fill_first_secondary_none_treated_as_zero():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "a",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            secondary_used_percent=None,
        ),
        AccountState(
            "b",
            AccountStatus.ACTIVE,
            used_percent=50.0,
            secondary_used_percent=10.0,
        ),
    ]
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    # b has secondary 10% > a's None-as-0, so b drains first.
    assert result.account.account_id == "b"


def test_select_account_fill_first_primary_dominates_over_secondary():
    now = 1_700_000_000.0
    states = [
        AccountState(
            "high-secondary",
            AccountStatus.ACTIVE,
            used_percent=80.0,
            secondary_used_percent=99.0,
        ),
        AccountState(
            "low-primary",
            AccountStatus.ACTIVE,
            used_percent=10.0,
            secondary_used_percent=5.0,
        ),
    ]
    result = select_account(states, now=now, routing_strategy="fill_first")
    assert result.account is not None
    # Primary still wins -- only ties break on secondary.
    assert result.account.account_id == "high-secondary"


def test_background_recovery_state_from_account_follows_the_dashboard_soft_drain_and_tunables(monkeypatch):
    """Usage-refresh recovery builds its state from the values the caller resolved from its dashboard row."""
    import app.modules.proxy.load_balancer as load_balancer_module

    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)
    account = _make_test_account(status=AccountStatus.ACTIVE)
    draining_primary = _make_test_usage(
        window="primary",
        used_percent=DRAIN_PRIMARY_THRESHOLD_PCT + 5.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 10),
        window_minutes=300,
    )
    captured: list[dict[str, object]] = []
    original_state_from_account = load_balancer_module._state_from_account

    def recording_state_from_account(**kwargs):
        captured.append(kwargs)
        return original_state_from_account(**kwargs)

    monkeypatch.setattr(load_balancer_module, "_state_from_account", recording_state_from_account)
    dashboard_tunables = RoutingTunables(inflight_penalty_pct=37.5)

    # Environment layer (soft drain defaults on): the account above the fixed threshold drains.
    assert (
        background_recovery_state_from_account(
            account=account,
            primary_entry=draining_primary,
            secondary_entry=None,
        ).health_tier
        == 1
    )
    # The dashboard value the caller resolved wins: soft drain off keeps the account healthy.
    state = background_recovery_state_from_account(
        account=account,
        primary_entry=draining_primary,
        secondary_entry=None,
        routing_tunables=dashboard_tunables,
        soft_drain_enabled=False,
    )
    assert state.health_tier == 0
    assert captured[-1]["soft_drain_enabled"] is False
    assert captured[-1]["routing_tunables"] is dashboard_tunables
    assert captured[0]["soft_drain_enabled"] is None
    assert captured[0]["routing_tunables"] is None


@pytest.mark.parametrize("plan_type", ["plus", "pro", "free", "unknown"])
def test_state_from_account_leased_token_pressure_scales_in_percentage_points(monkeypatch, plan_type):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.ACTIVE, plan_type=plan_type)
    primary = _make_test_usage(
        window="primary",
        used_percent=20.0,
        reset_at=int(now + 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=300,
    )
    secondary = _make_test_usage(
        window="secondary",
        used_percent=38.0,
        reset_at=int(now + 48 * 3600),
        recorded_at=_epoch_to_naive_utc(now - 30),
        window_minutes=10080,
    )

    full_lease = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=secondary,
        runtime=RuntimeState(inflight_streams=1, leased_tokens=10_240.0),
        now=now,
        routing_tunables=RoutingTunables(inflight_penalty_pct=2.5, lease_token_weight=1.0),
    )
    if plan_type == "free":
        assert full_lease.used_percent is None
        assert full_lease.persisted_used_percent is None
    else:
        assert full_lease.used_percent == pytest.approx(23.5)
        assert full_lease.persisted_used_percent == pytest.approx(20.0)
    assert full_lease.secondary_used_percent == pytest.approx(41.5)
    assert full_lease.persisted_secondary_used_percent == pytest.approx(38.0)

    half_lease = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=secondary,
        runtime=RuntimeState(inflight_streams=1, leased_tokens=5_120.0),
        now=now,
        routing_tunables=RoutingTunables(inflight_penalty_pct=2.5, lease_token_weight=1.0),
    )
    assert half_lease.secondary_used_percent == pytest.approx(41.0)

    weighted_lease = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=secondary,
        runtime=RuntimeState(inflight_streams=1, leased_tokens=10_240.0),
        now=now,
        routing_tunables=RoutingTunables(inflight_penalty_pct=2.5, lease_token_weight=2.0),
    )
    assert weighted_lease.secondary_used_percent == pytest.approx(42.5)

    zero_weight = _state_from_account(
        account=account,
        primary_entry=primary,
        secondary_entry=secondary,
        runtime=RuntimeState(inflight_streams=1, leased_tokens=10_240.0),
        now=now,
        routing_tunables=RoutingTunables(inflight_penalty_pct=2.5, lease_token_weight=0.0),
    )
    assert zero_weight.secondary_used_percent == pytest.approx(40.5)


def test_state_from_account_runtime_pressure_does_not_saturate_below_100_to_100(monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr("app.core.usage.quota.time.time", lambda: now)

    account = _make_test_account(status=AccountStatus.ACTIVE, plan_type="plus")
    heavy_pressure = RuntimeState(inflight_streams=4, leased_tokens=40_960.0)
    tunables = RoutingTunables(inflight_penalty_pct=5.0, lease_token_weight=1.0)

    below_full = _state_from_account(
        account=account,
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=95.0,
            reset_at=int(now + 3600),
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=300,
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=95.0,
            reset_at=int(now + 48 * 3600),
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=10080,
        ),
        runtime=heavy_pressure,
        now=now,
        routing_tunables=tunables,
    )
    assert below_full.used_percent == pytest.approx(99.9)
    assert below_full.secondary_used_percent == pytest.approx(99.9)
    assert below_full.used_percent is not None and below_full.used_percent < 100.0
    assert below_full.secondary_used_percent is not None and below_full.secondary_used_percent < 100.0

    near_full_no_pressure = _state_from_account(
        account=account,
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=99.95,
            reset_at=int(now + 3600),
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=300,
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=99.95,
            reset_at=int(now + 48 * 3600),
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=10080,
        ),
        runtime=RuntimeState(),
        now=now,
        routing_tunables=tunables,
    )
    assert near_full_no_pressure.used_percent == pytest.approx(99.95)
    assert near_full_no_pressure.secondary_used_percent == pytest.approx(99.95)

    already_full = _state_from_account(
        account=account,
        primary_entry=_make_test_usage(
            window="primary",
            used_percent=100.0,
            reset_at=int(now + 3600),
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=300,
        ),
        secondary_entry=_make_test_usage(
            window="secondary",
            used_percent=100.0,
            reset_at=int(now + 48 * 3600),
            recorded_at=_epoch_to_naive_utc(now - 30),
            window_minutes=10080,
        ),
        runtime=heavy_pressure,
        now=now,
        routing_tunables=tunables,
    )
    assert already_full.used_percent == 100.0
    assert already_full.secondary_used_percent == 100.0


def test_select_account_relative_availability_zero_score_fallback_prefers_persisted_usage():
    now = 1_700_000_000.0
    # Both candidates score 0.0 under relative_availability (100% effective
    # secondary), while near-full has earlier last_selected_at and smaller id.
    near_full = AccountState(
        "acc-a-near-full",
        AccountStatus.ACTIVE,
        used_percent=100.0,
        secondary_used_percent=100.0,
        persisted_used_percent=40.0,
        persisted_secondary_used_percent=95.0,
        secondary_reset_at=int(now + 48 * 3600),
        last_selected_at=now - 500.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )
    fresher = AccountState(
        "acc-z-fresher",
        AccountStatus.ACTIVE,
        used_percent=100.0,
        secondary_used_percent=100.0,
        persisted_used_percent=20.0,
        persisted_secondary_used_percent=38.0,
        secondary_reset_at=int(now + 48 * 3600),
        last_selected_at=now - 10.0,
        plan_type="plus",
        capacity_credits=7560.0,
    )

    unseeded = select_account(
        [near_full, fresher],
        now=now,
        routing_strategy="relative_availability",
    )
    assert unseeded.account is not None
    assert unseeded.account.account_id == "acc-z-fresher"

    for seed in ("seed-0", "seed-1", "seed-2", "seed-3"):
        seeded = select_account(
            [near_full, fresher],
            now=now,
            routing_strategy="relative_availability",
            selection_seed=seed,
        )
        assert seeded.account is not None
        assert seeded.account.account_id == "acc-z-fresher"
