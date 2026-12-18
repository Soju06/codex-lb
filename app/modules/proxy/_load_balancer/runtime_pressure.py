"""Runtime pressure and soft-drain health-tier helpers for load-balancer state assembly."""

from __future__ import annotations

from app.core.balancer import (
    HEALTH_TIER_DRAINING,
    HEALTH_TIER_HEALTHY,
    AccountState,
    evaluate_health_tier,
)
from app.db.models import AccountStatus
from app.modules.api_keys.service import (
    API_KEY_USAGE_RESERVATION_DEFAULT_OUTPUT_TOKENS,
    API_KEY_USAGE_RESERVATION_MAX_TOKEN_BUDGET,
)
from app.modules.proxy._load_balancer.tunables import RoutingTunables
from app.modules.proxy._load_balancer.types import RuntimeState

_MAX_LEASE_TOKEN_ESTIMATE = float(
    API_KEY_USAGE_RESERVATION_MAX_TOKEN_BUDGET + API_KEY_USAGE_RESERVATION_DEFAULT_OUTPUT_TOKENS
)
_PRESSURE_USED_PERCENT_CEILING = 99.9


def compute_runtime_pressure_pct(runtime: RuntimeState, tunables: RoutingTunables) -> float:
    """Compute effective runtime pressure percentage points from active leases and streams."""
    inflight_pressure_pct = (
        runtime.inflight_response_creates + runtime.inflight_streams
    ) * tunables.inflight_penalty_pct
    leased_token_pressure_pct = 0.0
    if runtime.leased_tokens > 0.0:
        leased_token_pressure_pct = tunables.lease_token_weight * runtime.leased_tokens / _MAX_LEASE_TOKEN_ESTIMATE
    return inflight_pressure_pct + leased_token_pressure_pct


def apply_runtime_pressure_pct(used_percent: float | None, pressure_pct: float) -> float | None:
    """Add runtime pressure without letting pressure alone saturate below-100% usage to 100%."""
    if used_percent is None:
        return None
    if used_percent >= 100.0:
        return 100.0
    if pressure_pct <= 0.0:
        return used_percent
    return min(max(used_percent, _PRESSURE_USED_PERCENT_CEILING), used_percent + pressure_pct)


def sync_runtime_health_tier(
    *,
    account_id: str,
    status: AccountStatus,
    used_percent: float | None,
    secondary_used_percent: float | None,
    routing_policy: str,
    runtime: RuntimeState,
    now: float,
    soft_drain_enabled: bool,
) -> int:
    """Update replica-local soft-drain health tier on runtime state and return the active tier."""
    before = (
        runtime.health_tier,
        runtime.drain_entered_at,
        runtime.probe_success_streak,
    )
    if soft_drain_enabled:
        new_tier = evaluate_health_tier(
            AccountState(
                account_id=account_id,
                status=status,
                used_percent=used_percent,
                secondary_used_percent=secondary_used_percent,
                last_error_at=runtime.last_error_at,
                error_count=runtime.error_count,
                health_tier=runtime.health_tier,
                routing_policy=routing_policy,
            ),
            now=now,
            drain_entered_at=runtime.drain_entered_at,
            probe_success_streak=runtime.probe_success_streak,
            # Drain/probe thresholds are fixed in
            # ``app/core/balancer/logic.py`` (evaluate_health_tier defaults).
        )
        if new_tier == HEALTH_TIER_DRAINING and runtime.health_tier != HEALTH_TIER_DRAINING:
            runtime.drain_entered_at = now
            runtime.probe_success_streak = 0
        if new_tier == HEALTH_TIER_HEALTHY:
            runtime.drain_entered_at = None
            runtime.probe_success_streak = 0
        runtime.health_tier = new_tier
    else:
        runtime.health_tier = HEALTH_TIER_HEALTHY
        runtime.drain_entered_at = None
        runtime.probe_success_streak = 0

    after = (
        runtime.health_tier,
        runtime.drain_entered_at,
        runtime.probe_success_streak,
    )
    if after != before:
        runtime.version += 1
        runtime.health_version += 1
    return runtime.health_tier
