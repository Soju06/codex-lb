from __future__ import annotations

from collections.abc import Collection
from dataclasses import replace
from typing import TYPE_CHECKING

from app.core.balancer import (
    TRAFFIC_CLASS_FOREGROUND,
    TrafficClass,
    select_account,
)
from app.modules.proxy._load_balancer.types import RuntimeState

if TYPE_CHECKING:
    from app.modules.proxy.load_balancer import LoadBalancer


def _clone_runtime_for_availability(runtime: RuntimeState) -> RuntimeState:
    return replace(
        runtime,
        tps_weights=dict(runtime.tps_weights) if runtime.tps_weights is not None else None,
    )


async def has_selectable_account_for_image_host(
    load_balancer: LoadBalancer,
    *,
    model: str,
    account_ids: Collection[str],
    traffic_class: TrafficClass = TRAFFIC_CLASS_FOREGROUND,
    ignore_standard_quota: bool = False,
    bypass_quota_exceeded: bool = False,
    bypass_quota_exceeded_account_ids: Collection[str] | None = None,
) -> bool:
    """Return whether the balancer can select at least one scoped account for ``model``."""
    from app.modules.proxy import load_balancer as load_balancer_module

    selection_inputs = await load_balancer._load_selection_inputs(
        model=model,
        account_ids=account_ids,
    )
    if not selection_inputs.accounts:
        return False

    async with load_balancer._runtime_lock:
        now = load_balancer._clock.time()
        runtime_copy = {
            account.id: _clone_runtime_for_availability(load_balancer._runtime[account.id])
            for account in selection_inputs.accounts
            if account.id in load_balancer._runtime
        }
        states, _ = load_balancer_module._build_states(
            accounts=selection_inputs.accounts,
            latest_primary=selection_inputs.latest_primary,
            latest_secondary=selection_inputs.latest_secondary,
            latest_monthly=selection_inputs.latest_monthly,
            standard_latest_primary=getattr(selection_inputs, "standard_latest_primary", None),
            standard_latest_secondary=getattr(selection_inputs, "standard_latest_secondary", None),
            runtime=runtime_copy,
            now=now,
            routing_policy_override=selection_inputs.routing_policy_override,
            ignore_standard_quota_account_ids=selection_inputs.ignore_standard_quota_account_ids,
            encryptor=load_balancer._encryptor,
            soft_drain_enabled=False,
            model=model,
            log_weight_transitions=False,
        )

    selection = select_account(
        states,
        now=now,
        allow_backoff_fallback=True,
        traffic_class=traffic_class,
        ignore_standard_quota=ignore_standard_quota,
        bypass_quota_exceeded=bypass_quota_exceeded,
        bypass_quota_exceeded_account_ids=bypass_quota_exceeded_account_ids,
        allow_usage_exhaustion_error=False,
    )
    return selection.account is not None
