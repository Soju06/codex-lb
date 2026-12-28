from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Collection
from dataclasses import replace
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.balancer import (
    TRAFFIC_CLASS_FOREGROUND,
    TRAFFIC_CLASS_OPPORTUNISTIC,
    AccountState,
    ResetPreferenceWindow,
    RoutingCostsByAccount,
    RoutingStrategy,
    SelectionResult,
    TrafficClass,
    drop_excluded,
)
from app.core.config.settings import get_settings
from app.core.crypto import TokenEncryptor
from app.core.openai.model_registry import get_model_registry
from app.core.plan_types import normalize_account_plan_type
from app.core.providers import normalize_provider_name
from app.core.resilience.degradation import format_degraded_error_message, set_degraded, set_normal
from app.db.models import Account, AccountStatus, AdditionalUsageHistory, StickySessionKind, UsageHistory
from app.modules.accounts.auth_manager import access_token_hard_expired, is_locally_owned
from app.modules.proxy.account_cache import get_account_selection_cache
from app.modules.proxy.account_lease_policy import (
    account_cap_error_code,
    filter_states_for_account_caps,
    record_account_cap_rejection,
)
from app.modules.proxy.budget_selection import select_account_preferring_budget_safe
from app.modules.proxy.caller_policy import CallerSelectionPolicy
from app.modules.proxy.fleet_guards import (
    filter_candidates_for_caller,
    load_team_headroom_floors,
    unauthenticated_lease_allowed,
)
from app.modules.proxy.load_balancer_leases import LoadBalancerLeaseMixin
from app.modules.proxy.load_balancer_policy import (
    _ADDITIONAL_QUOTA_EXEMPT_PLAN_TYPES,
    _ROUTING_POLICY_NORMAL,
    ADDITIONAL_QUOTA_DATA_UNAVAILABLE,
    ADDITIONAL_QUOTA_EXHAUSTED,
    NO_ADDITIONAL_QUOTA_ELIGIBLE_ACCOUNTS,
    NO_PLAN_SUPPORT_FOR_MODEL,
    OPPORTUNISTIC_BURN_WINDOW_CLOSED,
    AccountSelection,
    SelectionInputs,
    _additional_quota_routing_policy_override,
    _additional_usage_fresh_since,
    _AdditionalLimitFilterResult,
    _clone_selection_inputs,
    _gated_limit_name_for_model,
    _is_upstream_circuit_breaker_open,
    _latest_additional_by_key,
    _load_dashboard_additional_quota_routing_overrides,
    _mapped_model_has_registry_entry,
    _normalize_account_routing_policy,
    _normalize_additional_quota_key,
    _parse_additional_quota_routing_policies,
    _SelectionInputs,
    _usage_refresh_interval_seconds,
    selectable_accounts,
)
from app.modules.proxy.load_balancer_state import (
    _build_states,
    _rate_limited_freshness_entry,
    _select_long_window_entry,
    _state_from_account,
    _usage_entry_is_recent_available,
    _usage_entry_is_recent_enough,
    _usage_entry_recorded_after_block,
    background_recovery_state_from_account,
)
from app.modules.proxy.load_balancer_sticky import (
    _RECOVERABLE_STATUSES,
    _STICKY_EXISTING_UNSET,
    _STICKY_GRACE_PERIOD_SECONDS,
    LoadBalancerStickyMixin,
)
from app.modules.proxy.model_account_filter import filter_accounts_for_model
from app.modules.proxy.orm_clone import clone_account, clone_standard_usage_history, clone_usage_history
from app.modules.proxy.repo_bundle import ProxyRepoFactory, ProxyRepositories
from app.modules.proxy.request_policy import resolve_model_alias
from app.modules.proxy.reserve_floor import is_hard_sticky
from app.modules.proxy.runtime_state import AccountLease, AccountLeaseKind, RuntimeState
from app.modules.proxy.selection_state_persistence import optional_repo_context
from app.modules.quota_planner.logic import PlannerSettings, build_routing_costs

logger = logging.getLogger(__name__)

_MAX_SELECTION_ATTEMPTS = 4


class LoadBalancer(LoadBalancerLeaseMixin, LoadBalancerStickyMixin):
    def __init__(self, repo_factory: ProxyRepoFactory) -> None:
        self._repo_factory = repo_factory
        self._runtime: dict[str, RuntimeState] = {}
        self._runtime_lock = asyncio.Lock()
        self._account_locks: dict[str, asyncio.Lock] = {}
        self._account_locks_registry_lock = asyncio.Lock()
        self._selection_inputs_cache = get_account_selection_cache()
        self._encryptor = TokenEncryptor()

    async def select_account(
        self,
        sticky_key: str | None = None,
        *,
        sticky_kind: StickySessionKind | None = None,
        reallocate_sticky: bool = False,
        sticky_max_age_seconds: int | None = None,
        prefer_earlier_reset_accounts: bool = False,
        prefer_earlier_reset_window: ResetPreferenceWindow = "secondary",
        routing_strategy: RoutingStrategy = "capacity_weighted",
        relative_availability_power: float = 2.0,
        relative_availability_top_k: int = 5,
        model: str | None = None,
        provider: str | None = None,
        additional_limit_name: str | None = None,
        account_ids: Collection[str] | None = None,
        exclude_account_ids: Collection[str] | None = None,
        ignore_primary_quota_account_ids: Collection[str] | None = None,
        burn_first_account_ids: Collection[str] | None = None,
        burn_first_sticky_drain: bool = False,
        require_security_work_authorized: bool = False,
        budget_threshold_pct: float = 95.0,
        secondary_budget_threshold_pct: float = 100.0,
        headroom_reallocate: bool = False,
        hold_sticky_until_exhausted: bool = False,
        routing_costs_by_account_id: RoutingCostsByAccount | None = None,
        lease_kind: AccountLeaseKind | None = None,
        estimated_lease_tokens: float = 0.0,
        traffic_class: TrafficClass = TRAFFIC_CLASS_FOREGROUND,
        allow_personal_fallback: bool = True,
        is_unauthenticated: bool = False,
        caller_policy: CallerSelectionPolicy | None = None,
    ) -> AccountSelection:
        if caller_policy is not None:
            traffic_class = caller_policy.traffic_class
            allow_personal_fallback = caller_policy.allow_personal_fallback
            is_unauthenticated = caller_policy.is_unauthenticated
        excluded_ids = set(exclude_account_ids or ())
        scoped_account_ids = None if account_ids is None else set(account_ids)
        request_ignore_primary_quota_ids = frozenset(ignore_primary_quota_account_ids or ())
        request_burn_first_ids = frozenset(burn_first_account_ids or ())
        failed_result: SelectionResult | None = None
        provider_name = normalize_provider_name(provider)

        async def load_selection_inputs() -> _SelectionInputs:
            selection_inputs = await self._load_selection_inputs(
                model=model,
                provider=provider_name,
                additional_limit_name=additional_limit_name,
                account_ids=scoped_account_ids,
            )
            if require_security_work_authorized and selection_inputs.accounts:
                authorized_accounts = [
                    account for account in selection_inputs.accounts if bool(account.security_work_authorized)
                ]
                if not authorized_accounts:
                    return _SelectionInputs(
                        accounts=[],
                        latest_primary={},
                        latest_secondary={},
                        latest_monthly=selection_inputs.latest_monthly,
                        quota_planner_settings=selection_inputs.quota_planner_settings,
                        runtime_accounts=selection_inputs.runtime_accounts,
                        error_message="No accounts marked as authorized for security work",
                        error_code="no_security_work_authorized_accounts",
                    )
                selection_inputs = replace(selection_inputs, accounts=authorized_accounts)
            if excluded_ids and selection_inputs.accounts:
                filtered_accounts = [account for account in selection_inputs.accounts if account.id not in excluded_ids]
                if require_security_work_authorized and not filtered_accounts:
                    return _SelectionInputs(
                        accounts=[],
                        latest_primary={},
                        latest_secondary={},
                        latest_monthly=selection_inputs.latest_monthly,
                        quota_planner_settings=selection_inputs.quota_planner_settings,
                        runtime_accounts=selection_inputs.runtime_accounts,
                        error_message="No accounts marked as authorized for security work",
                        error_code="no_security_work_authorized_accounts",
                    )
                selection_inputs = replace(selection_inputs, accounts=filtered_accounts)
            return selection_inputs

        selection_inputs = await load_selection_inputs()
        if _is_upstream_circuit_breaker_open(
            provider=provider_name,
            account_ids=[a.id for a in selection_inputs.accounts],
        ):
            set_degraded("upstream circuit breaker is open", provider=provider_name)
        elif selection_inputs.accounts or selection_inputs.error_code is not None:
            set_normal(provider=provider_name)
        if selection_inputs.error_code is not None and not selection_inputs.accounts:
            return AccountSelection(
                account=None,
                error_message=selection_inputs.error_message,
                error_code=selection_inputs.error_code,
            )
        selected_snapshot: Account | None = None
        error_message: str | None = None
        selected_states: list[AccountState] = []
        selected_account_map: dict[str, Account] = {}
        selected_lease: AccountLease | None = None
        selection_error_code: str | None = None
        if sticky_key is None:
            attempt = 0
            while True:
                attempt += 1
                async with self._runtime_lock:
                    self._reclaim_stale_account_leases_locked()
                    self._prune_runtime(selection_inputs.runtime_accounts or selection_inputs.accounts)
                    states, account_map = _build_states(
                        accounts=selection_inputs.accounts,
                        latest_primary=selection_inputs.latest_primary,
                        latest_secondary=selection_inputs.latest_secondary,
                        latest_monthly=selection_inputs.latest_monthly,
                        runtime=self._runtime,
                        routing_policy_override=selection_inputs.routing_policy_override,
                        ignore_standard_quota_account_ids=selection_inputs.ignore_standard_quota_account_ids,
                        ignore_primary_quota_account_ids=request_ignore_primary_quota_ids,
                        burn_first_account_ids=request_burn_first_ids,
                        sticky_key=sticky_key,
                        caller_policy=caller_policy,
                    )
                    effective_routing_costs = (
                        routing_costs_by_account_id
                        if routing_costs_by_account_id is not None
                        else build_routing_costs(
                            settings=selection_inputs.quota_planner_settings,
                            states=states,
                            now=datetime.now(timezone.utc),
                        )
                    )
                    selection_states, blocked_result, selection_error_code = filter_candidates_for_caller(
                        states,
                        is_unauthenticated=is_unauthenticated,
                        lease_kind=lease_kind,
                        floors=selection_inputs.team_headroom_floors,
                        settings=get_settings(),
                    )
                    if blocked_result is not None:
                        result = blocked_result
                        error_message = result.error_message
                        failed_result = result
                    else:
                        result = select_account_preferring_budget_safe(
                            selection_states,
                            prefer_earlier_reset=prefer_earlier_reset_accounts,
                            prefer_earlier_reset_window=prefer_earlier_reset_window,
                            routing_strategy=routing_strategy,
                            relative_availability_power=relative_availability_power,
                            relative_availability_top_k=relative_availability_top_k,
                            budget_threshold_pct=budget_threshold_pct,
                            secondary_budget_threshold_pct=secondary_budget_threshold_pct,
                            traffic_class=traffic_class,
                            allow_personal_fallback=allow_personal_fallback,
                            ignore_standard_quota=False,
                            routing_costs_by_account_id=effective_routing_costs,
                        )
                    selected_account_map = account_map
                    selected_states = []
                    for state in states:
                        account = account_map.get(state.account_id)
                        if account is None:
                            continue
                        self._sync_request_selection_state(
                            account,
                            state,
                            selected=result.account is not None and state.account_id == result.account.account_id,
                            preserve_quota_state=state.account_id in request_ignore_primary_quota_ids,
                        )
                        selected_states.append(state)
                    if result.account is not None:
                        selected = account_map.get(result.account.account_id)
                        if selected is None:
                            error_message = result.error_message
                        else:
                            selected_reset_at = selected.reset_at
                            for state in selected_states:
                                if state.account_id == result.account.account_id:
                                    state.status = result.account.status
                                    state.deactivation_reason = result.account.deactivation_reason
                                    selected_reset_at = int(state.reset_at) if state.reset_at else None
                                    break
                            if lease_kind is not None:
                                selected_lease = self._acquire_account_lease_locked(
                                    selected.id,
                                    kind=lease_kind,
                                    estimated_tokens=estimated_lease_tokens,
                                )
                            selected_snapshot = clone_account(selected)
                            selected_snapshot.status = result.account.status
                            selected_snapshot.deactivation_reason = result.account.deactivation_reason
                            selected_snapshot.reset_at = selected_reset_at
                    else:
                        error_message = result.error_message
                        failed_result = result
                pre_persist_runtime_state = {
                    aid: (
                        runtime.reset_at,
                        runtime.cooldown_until,
                        runtime.error_count,
                        runtime.last_error_at,
                    )
                    for aid, runtime in self._runtime.items()
                }
                pre_persist_cache_generation = self._selection_inputs_cache.generation
                try:
                    stale_account_ids = await self._persist_selection_state_if_changed(
                        selected_account_map,
                        selected_states,
                        skip_account_ids=request_ignore_primary_quota_ids,
                    )
                except BaseException:
                    await self.release_account_lease(selected_lease)
                    selected_lease = None
                    raise
                stale_account_ids = stale_account_ids or set()
                if selected_snapshot is not None and selected_snapshot.id in stale_account_ids:
                    await self.release_account_lease(selected_lease)
                    selected_lease = None
                    if attempt >= _MAX_SELECTION_ATTEMPTS:
                        selected_snapshot = None
                        error_message = None
                        break
                    selection_inputs = await load_selection_inputs()
                    if selection_inputs.error_code is not None and not selection_inputs.accounts:
                        return AccountSelection(
                            account=None,
                            error_message=selection_inputs.error_message,
                            error_code=selection_inputs.error_code,
                        )
                    selected_snapshot = None
                    error_message = None
                    selected_states = []
                    selected_account_map = {}
                    continue
                if (
                    selected_snapshot is not None
                    and self._selection_inputs_cache.generation != pre_persist_cache_generation
                    and attempt < _MAX_SELECTION_ATTEMPTS
                ):
                    await self.release_account_lease(selected_lease)
                    selected_lease = None
                    selection_inputs = await load_selection_inputs()
                    if selection_inputs.error_code is not None and not selection_inputs.accounts:
                        return AccountSelection(
                            account=None,
                            error_message=selection_inputs.error_message,
                            error_code=selection_inputs.error_code,
                        )
                    selected_snapshot = None
                    error_message = None
                    selected_states = []
                    selected_account_map = {}
                    await asyncio.sleep(0)
                    continue
                if selected_snapshot is None and error_message == "No available accounts":
                    runtime_recovered = any(
                        self._runtime.get(account_id, RuntimeState()).reset_at != before[0]
                        or self._runtime.get(account_id, RuntimeState()).cooldown_until != before[1]
                        or self._runtime.get(account_id, RuntimeState()).error_count != before[2]
                        or self._runtime.get(account_id, RuntimeState()).last_error_at != before[3]
                        for account_id, before in pre_persist_runtime_state.items()
                    )
                    if runtime_recovered and attempt < _MAX_SELECTION_ATTEMPTS:
                        selection_inputs = await load_selection_inputs()
                        if selection_inputs.error_code is not None and not selection_inputs.accounts:
                            return AccountSelection(
                                account=None,
                                error_message=selection_inputs.error_message,
                                error_code=selection_inputs.error_code,
                            )
                        error_message = None
                        selected_states = []
                        selected_account_map = {}
                        await asyncio.sleep(0)
                        continue
                break
        else:
            sticky_existing_account_id: str | None | object = _STICKY_EXISTING_UNSET
            attempt = 0
            while True:
                attempt += 1
                async with self._runtime_lock:
                    self._reclaim_stale_account_leases_locked()
                    self._prune_runtime(selection_inputs.runtime_accounts or selection_inputs.accounts)
                    states, account_map = _build_states(
                        accounts=selection_inputs.accounts,
                        latest_primary=selection_inputs.latest_primary,
                        latest_secondary=selection_inputs.latest_secondary,
                        latest_monthly=selection_inputs.latest_monthly,
                        runtime=self._runtime,
                        routing_policy_override=selection_inputs.routing_policy_override,
                        ignore_standard_quota_account_ids=selection_inputs.ignore_standard_quota_account_ids,
                        ignore_primary_quota_account_ids=request_ignore_primary_quota_ids,
                        burn_first_account_ids=request_burn_first_ids,
                        sticky_key=sticky_key,
                        caller_policy=caller_policy,
                    )
                    effective_routing_costs = (
                        routing_costs_by_account_id
                        if routing_costs_by_account_id is not None
                        else build_routing_costs(
                            settings=selection_inputs.quota_planner_settings,
                            states=states,
                            now=datetime.now(timezone.utc),
                        )
                    )
                async with optional_repo_context(self._repo_factory, bool(sticky_key)) as repos:
                    if sticky_key and sticky_kind == StickySessionKind.CODEX_SESSION and repos is not None:
                        sticky_existing_account_id = await repos.sticky_sessions.get_account_id(
                            sticky_key,
                            kind=sticky_kind,
                            max_age_seconds=sticky_max_age_seconds,
                        )
                    hard_sticky = is_hard_sticky(sticky_kind, sticky_existing_account_id, account_map)
                    selection_states, blocked_result, selection_error_code = filter_candidates_for_caller(
                        states,
                        is_unauthenticated=is_unauthenticated,
                        hard_sticky=hard_sticky,
                        lease_kind=lease_kind,
                        floors=selection_inputs.team_headroom_floors,
                        settings=get_settings(),
                    )
                    if blocked_result is not None:
                        result = blocked_result
                        failed_result = result
                        error_message = result.error_message
                    else:
                        result = await self._select_with_stickiness(
                            states=selection_states,
                            account_map=account_map,
                            sticky_key=sticky_key,
                            sticky_kind=sticky_kind,
                            reallocate_sticky=reallocate_sticky,
                            sticky_max_age_seconds=sticky_max_age_seconds,
                            budget_threshold_pct=budget_threshold_pct,
                            secondary_budget_threshold_pct=secondary_budget_threshold_pct,
                            headroom_reallocate=headroom_reallocate,
                            burn_first_sticky_drain=burn_first_sticky_drain,
                            hold_sticky_until_exhausted=hold_sticky_until_exhausted,
                            prefer_earlier_reset_accounts=prefer_earlier_reset_accounts,
                            prefer_earlier_reset_window=prefer_earlier_reset_window,
                            routing_strategy=routing_strategy,
                            relative_availability_power=relative_availability_power,
                            relative_availability_top_k=relative_availability_top_k,
                            sticky_repo=None if repos is None else repos.sticky_sessions,
                            sticky_existing_account_id=sticky_existing_account_id,
                            traffic_class=traffic_class,
                            allow_personal_fallback=allow_personal_fallback,
                            ignore_standard_quota=False,
                            routing_costs_by_account_id=effective_routing_costs,
                        )
                selected_account_map = account_map
                selected_states = []
                async with self._runtime_lock:
                    for state in states:
                        account = account_map.get(state.account_id)
                        if account is None:
                            continue
                        self._sync_request_selection_state(
                            account,
                            state,
                            selected=result.account is not None and state.account_id == result.account.account_id,
                            preserve_quota_state=state.account_id in request_ignore_primary_quota_ids,
                        )
                        selected_states.append(state)
                    if result.account is not None:
                        selected = account_map.get(result.account.account_id)
                        if selected is None:
                            error_message = result.error_message
                        else:
                            selected_reset_at = selected.reset_at
                            for state in selected_states:
                                if state.account_id == result.account.account_id:
                                    state.status = result.account.status
                                    state.deactivation_reason = result.account.deactivation_reason
                                    selected_reset_at = int(state.reset_at) if state.reset_at else None
                                    break
                            selected_snapshot = clone_account(selected)
                            selected_snapshot.status = result.account.status
                            selected_snapshot.deactivation_reason = result.account.deactivation_reason
                            selected_snapshot.reset_at = selected_reset_at
                            if lease_kind is not None:
                                selected_state = next(
                                    (state for state in selected_states if state.account_id == selected.id),
                                    None,
                                )
                                lease_blocked = not self._account_lease_allowed_locked(
                                    selected.id, kind=lease_kind
                                ) or (
                                    is_unauthenticated
                                    and not unauthenticated_lease_allowed(
                                        self._runtime.setdefault(selected.id, RuntimeState()),
                                        selected_state,
                                        settings=get_settings(),
                                    )
                                )
                                if lease_blocked:
                                    selected_snapshot = None
                                    error_message = "No available accounts"
                                    selection_error_code = account_cap_error_code(lease_kind)
                                    record_account_cap_rejection(lease_kind)
                                else:
                                    selected_lease = self._acquire_account_lease_locked(
                                        selected.id,
                                        kind=lease_kind,
                                        estimated_tokens=estimated_lease_tokens,
                                    )
                    else:
                        error_message = result.error_message
                        failed_result = result
                try:
                    stale_account_ids = await self._persist_selection_state_if_changed(
                        selected_account_map,
                        selected_states,
                        skip_account_ids=request_ignore_primary_quota_ids,
                    )
                except BaseException:
                    await self.release_account_lease(selected_lease)
                    selected_lease = None
                    raise
                stale_account_ids = stale_account_ids or set()
                if selected_snapshot is not None and selected_snapshot.id in stale_account_ids:
                    await self.release_account_lease(selected_lease)
                    selected_lease = None
                    selected_snapshot = None
                    error_message = None
                    selected_states = []
                    selected_account_map = {}
                    if attempt >= _MAX_SELECTION_ATTEMPTS:
                        break
                    selection_inputs = await load_selection_inputs()
                    if selection_inputs.error_code is not None and not selection_inputs.accounts:
                        return AccountSelection(
                            account=None,
                            error_message=selection_inputs.error_message,
                            error_code=selection_inputs.error_code,
                        )
                    await asyncio.sleep(0)
                    continue
                if (
                    selected_snapshot is None
                    and selection_error_code is not None
                    and selection_error_code != "no_accounts"
                    and not hard_sticky
                    and attempt < _MAX_SELECTION_ATTEMPTS
                ):
                    selection_inputs = await load_selection_inputs()
                    if selection_inputs.error_code is not None and not selection_inputs.accounts:
                        return AccountSelection(
                            account=None,
                            error_message=selection_inputs.error_message,
                            error_code=selection_inputs.error_code,
                        )
                    error_message = None
                    selected_states = []
                    selected_account_map = {}
                    await asyncio.sleep(0)
                    continue
                break
        if selected_snapshot is None:
            logger.warning(
                "No account selected strategy=%s sticky=%s model=%s error=%s",
                routing_strategy,
                bool(sticky_key),
                model,
                error_message,
            )
            if traffic_class == TRAFFIC_CLASS_OPPORTUNISTIC and error_message:
                return AccountSelection(
                    account=None,
                    error_message=error_message,
                    error_code=OPPORTUNISTIC_BURN_WINDOW_CLOSED,
                )
            if error_message == "No available accounts":
                set_degraded("all upstream accounts are unavailable", provider=provider_name)
                error_message = format_degraded_error_message(error_message, provider=provider_name)
            return AccountSelection(
                account=None,
                error_message=error_message,
                error_code=selection_error_code,
                excluded_accounts=list(failed_result.excluded_accounts) if failed_result else [],
                retry_at=failed_result.retry_at if failed_result else None,
            )
        logger.info(
            "Selected account_id=%s strategy=%s sticky=%s model=%s",
            selected_snapshot.id,
            routing_strategy,
            bool(sticky_key),
            model,
        )
        return AccountSelection(account=selected_snapshot, error_message=None, error_code=None, lease=selected_lease)

    async def _load_selection_inputs(
        self,
        *,
        model: str | None,
        provider: str | None = None,
        additional_limit_name: str | None = None,
        account_ids: Collection[str] | None = None,
    ) -> _SelectionInputs:
        provider_name = normalize_provider_name(provider)
        effective_limit_name = additional_limit_name or _gated_limit_name_for_model(
            model,
            provider_name=provider_name,
        )
        additional_quota_routing_policies: dict[str, str] = {}
        if effective_limit_name is not None:
            additional_quota_routing_policies = await _load_dashboard_additional_quota_routing_overrides()
        additional_quota_routing_policies_cache_key = (
            () if not additional_quota_routing_policies else tuple(sorted(additional_quota_routing_policies.items()))
        )
        cache_key = (
            provider_name,
            model,
            additional_limit_name,
            additional_quota_routing_policies_cache_key,
            None if account_ids is None else tuple(sorted(set(account_ids))),
        )
        cached = await self._selection_inputs_cache.get(cache_key)
        if cached is not None:
            selection_settings = get_settings()
            encryptor = self._encryptor
            accounts = [
                clone_account(account)
                for account in selectable_accounts(cached.accounts)
                if (
                    account.status != AccountStatus.EXCHANGE_UNCERTAIN
                    or not access_token_hard_expired(encryptor, account)
                )
                and (is_locally_owned(account, selection_settings) or not access_token_hard_expired(encryptor, account))
            ]
            return _clone_selection_inputs(cached, accounts=accounts)
        load_generation = self._selection_inputs_cache.generation
        async with self._repo_factory() as repos:
            all_accounts = await repos.accounts.list_accounts()
            all_accounts = [
                account for account in all_accounts if normalize_provider_name(account.provider) == provider_name
            ]
            selection_settings = get_settings()
            encryptor = self._encryptor
            excluded_mirror_count = 0
            eligible_accounts = []
            for account in all_accounts:
                if not is_locally_owned(account, selection_settings) and access_token_hard_expired(encryptor, account):
                    excluded_mirror_count += 1
                    continue
                if account.status == AccountStatus.EXCHANGE_UNCERTAIN and access_token_hard_expired(encryptor, account):
                    continue
                eligible_accounts.append(account)
            all_accounts = eligible_accounts
            if excluded_mirror_count:
                logger.debug(
                    "Excluded %d non-owned, expired mirrored account(s) from selection",
                    excluded_mirror_count,
                )
            quota_planner_repo = getattr(repos, "quota_planner", None)
            get_quota_planner_settings = getattr(quota_planner_repo, "get_settings", None)
            if callable(get_quota_planner_settings):
                try:
                    settings_result = get_quota_planner_settings()
                    quota_planner_settings = (
                        await settings_result if inspect.isawaitable(settings_result) else settings_result
                    )
                    if not isinstance(quota_planner_settings, PlannerSettings):
                        quota_planner_settings = PlannerSettings()
                except Exception:
                    logger.warning("Failed to load quota planner settings; using defaults", exc_info=True)
                    quota_planner_settings = PlannerSettings()
            else:
                quota_planner_settings = PlannerSettings()
            accounts_session = getattr(repos.accounts, "session", None)
            team_headroom_floors = await load_team_headroom_floors(
                accounts_session if isinstance(accounts_session, AsyncSession) else None,
                provider_name=provider_name,
                settings=selection_settings,
            )
            ignore_standard_quota_status = effective_limit_name is not None
            routing_policy_override = _additional_quota_routing_policy_override(
                effective_limit_name,
                additional_quota_routing_policies,
            )
            accounts = selectable_accounts(all_accounts)
            pool = accounts
            if account_ids is not None:
                allowed_account_ids = set(account_ids)
                accounts = [account for account in accounts if account.id in allowed_account_ids]
            pre_model_filter_accounts = accounts
            if model and _mapped_model_has_registry_entry(model):
                accounts = filter_accounts_for_model(pre_model_filter_accounts, model)
                pool = filter_accounts_for_model(pool, model)
            accounts = drop_excluded(accounts, pool, resolve_model_alias(model))
            if model and not accounts:
                if not all_accounts:
                    selection_inputs = _SelectionInputs(
                        accounts=[],
                        latest_primary={},
                        latest_secondary={},
                        latest_monthly={},
                        quota_planner_settings=quota_planner_settings,
                        runtime_accounts=[clone_account(account) for account in all_accounts],
                    )
                    await self._selection_inputs_cache.set(
                        _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
                    )
                    return selection_inputs
                if not pre_model_filter_accounts:
                    selection_inputs = _SelectionInputs(
                        accounts=[],
                        latest_primary={},
                        latest_secondary={},
                        latest_monthly={},
                        quota_planner_settings=quota_planner_settings,
                        runtime_accounts=[clone_account(account) for account in all_accounts],
                    )
                    await self._selection_inputs_cache.set(
                        _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
                    )
                    return selection_inputs
                selection_inputs = _SelectionInputs(
                    accounts=[],
                    latest_primary={},
                    latest_secondary={},
                    latest_monthly={},
                    quota_planner_settings=quota_planner_settings,
                    runtime_accounts=[clone_account(account) for account in all_accounts],
                    error_message=f"No accounts with a plan supporting model '{model}'",
                    error_code=NO_PLAN_SUPPORT_FOR_MODEL,
                )
                await self._selection_inputs_cache.set(
                    _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
                )
                return selection_inputs
            if effective_limit_name:
                additional_filter = await self._filter_accounts_for_additional_limit(
                    accounts,
                    model=model,
                    limit_name=effective_limit_name,
                    explicit_limit=additional_limit_name is not None,
                    repos=repos,
                )
                accounts = additional_filter.accounts
                if not accounts:
                    selection_inputs = _SelectionInputs(
                        accounts=[],
                        latest_primary={},
                        latest_secondary={},
                        latest_monthly={},
                        quota_planner_settings=quota_planner_settings,
                        runtime_accounts=[clone_account(account) for account in all_accounts],
                        error_message=additional_filter.error_message,
                        error_code=additional_filter.error_code,
                    )
                    await self._selection_inputs_cache.set(
                        _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
                    )
                    return selection_inputs
            if not accounts:
                selection_inputs = _SelectionInputs(
                    accounts=[],
                    latest_primary={},
                    latest_secondary={},
                    latest_monthly={},
                    quota_planner_settings=quota_planner_settings,
                    runtime_accounts=[clone_account(account) for account in all_accounts],
                )
                await self._selection_inputs_cache.set(
                    _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
                )
                return selection_inputs
            latest = await repos.usage.latest_by_window(("primary", "secondary", "monthly"))
            standard_latest_primary = latest["primary"]
            standard_latest_secondary = latest["secondary"]
            latest_monthly = latest["monthly"]
            if effective_limit_name:
                registry = get_model_registry()
                model_known = bool(model) and registry.has_model(model)
                latest_primary = additional_filter.latest_primary
                latest_secondary = additional_filter.latest_secondary
                quota_scoped_account_ids = frozenset(
                    account.id
                    for account in accounts
                    if additional_limit_name is not None
                    or (
                        model is not None
                        and model_known
                        and normalize_account_plan_type(account.plan_type) not in _ADDITIONAL_QUOTA_EXEMPT_PLAN_TYPES
                        and registry.is_account_eligible_for_model(account.id, account.plan_type, model)
                    )
                )
                latest_primary: dict[str, UsageHistory | AdditionalUsageHistory] = dict(standard_latest_primary)
                latest_secondary: dict[str, UsageHistory | AdditionalUsageHistory] = dict(standard_latest_secondary)
                for account_id in quota_scoped_account_ids:
                    latest_primary.pop(account_id, None)
                    latest_secondary.pop(account_id, None)
                    if account_id in additional_filter.latest_primary:
                        latest_primary[account_id] = additional_filter.latest_primary[account_id]
                    if account_id in additional_filter.latest_secondary:
                        latest_secondary[account_id] = additional_filter.latest_secondary[account_id]
                ignore_standard_quota_account_ids = quota_scoped_account_ids
            else:
                latest_primary = standard_latest_primary
                latest_secondary = standard_latest_secondary
                ignore_standard_quota_account_ids = frozenset()
            selection_inputs = _SelectionInputs(
                accounts=[clone_account(account) for account in accounts],
                latest_primary={
                    account_id: clone_usage_history(entry) for account_id, entry in latest_primary.items()
                },
                latest_secondary={
                    account_id: clone_usage_history(entry) for account_id, entry in latest_secondary.items()
                },
                latest_monthly={
                    account_id: clone_standard_usage_history(entry) for account_id, entry in latest_monthly.items()
                },
                quota_planner_settings=quota_planner_settings,
                runtime_accounts=[clone_account(account) for account in all_accounts],
                ignore_standard_quota_account_ids=ignore_standard_quota_account_ids,
                ignore_standard_quota_status=ignore_standard_quota_status,
                persist_standard_quota_status=True,
                routing_policy_override=routing_policy_override,
                team_headroom_floors=team_headroom_floors,
            )
            await self._selection_inputs_cache.set(
                _clone_selection_inputs(selection_inputs), key=cache_key, generation=load_generation
            )
            return selection_inputs

    async def check_opportunistic_admission(
        self,
        *,
        model: str | None,
        account_ids: Collection[str] | None,
        prefer_earlier_reset_accounts: bool,
        routing_strategy: RoutingStrategy,
        budget_threshold_pct: float,
        prefer_earlier_reset_window: ResetPreferenceWindow = "secondary",
        secondary_budget_threshold_pct: float = 100.0,
        lease_kind: AccountLeaseKind | None = None,
    ) -> AccountSelection:
        selection_inputs = await self._load_selection_inputs(
            model=model,
            account_ids=account_ids,
        )
        if selection_inputs.error_code is not None and not selection_inputs.accounts:
            return AccountSelection(
                account=None,
                error_message=selection_inputs.error_message,
                error_code=selection_inputs.error_code,
            )
        async with self._runtime_lock:
            self._reclaim_stale_account_leases_locked()
            self._prune_runtime(selection_inputs.runtime_accounts or selection_inputs.accounts)
            states, account_map = _build_states(
                accounts=selection_inputs.accounts,
                latest_primary=selection_inputs.latest_primary,
                latest_secondary=selection_inputs.latest_secondary,
                latest_monthly=selection_inputs.latest_monthly,
                runtime=self._runtime,
                routing_policy_override=selection_inputs.routing_policy_override,
                ignore_standard_quota_account_ids=selection_inputs.ignore_standard_quota_account_ids,
            )
            selection_states = filter_states_for_account_caps(states, lease_kind=lease_kind)
            if not selection_states and states:
                logger.warning(
                    "Account cap exhausted during opportunistic admission lease_kind=%s reason=%s candidates=%s",
                    lease_kind,
                    account_cap_error_code(lease_kind),
                    len(states),
                )
                record_account_cap_rejection(lease_kind)
                return AccountSelection(
                    account=None,
                    error_message="opportunistic burn window closed: no account capacity available",
                    error_code=OPPORTUNISTIC_BURN_WINDOW_CLOSED,
                )
        result = select_account_preferring_budget_safe(
            selection_states,
            prefer_earlier_reset=prefer_earlier_reset_accounts,
            prefer_earlier_reset_window=prefer_earlier_reset_window,
            routing_strategy=routing_strategy,
            budget_threshold_pct=budget_threshold_pct,
            secondary_budget_threshold_pct=secondary_budget_threshold_pct,
            apply_secondary_budget_threshold=True,
            deterministic_probe=True,
            traffic_class=TRAFFIC_CLASS_OPPORTUNISTIC,
            allow_personal_fallback=not get_settings().proxy_unauthenticated_exclude_personal,
            ignore_standard_quota=False,
        )
        if result.account is None:
            return AccountSelection(
                account=None,
                error_message=result.error_message,
                error_code=OPPORTUNISTIC_BURN_WINDOW_CLOSED,
            )
        account = account_map.get(result.account.account_id)
        if account is None:
            return AccountSelection(
                account=None,
                error_message=result.error_message or "opportunistic burn window closed: no account available",
                error_code=OPPORTUNISTIC_BURN_WINDOW_CLOSED,
            )
        return AccountSelection(account=clone_account(account), error_message=None, error_code=None)

    async def _filter_accounts_for_additional_limit(
        self,
        accounts: list[Account],
        *,
        model: str | None,
        limit_name: str,
        explicit_limit: bool = False,
        repos: ProxyRepositories,
    ) -> _AdditionalLimitFilterResult:
        if not accounts:
            return _AdditionalLimitFilterResult(accounts=[], latest_primary={}, latest_secondary={})
        fresh_since = _additional_usage_fresh_since()
        account_ids = [account.id for account in accounts]
        latest_primary = await _latest_additional_by_key(
            repos.additional_usage,
            limit_name,
            "primary",
            account_ids=account_ids,
        )
        latest_secondary = await _latest_additional_by_key(
            repos.additional_usage,
            limit_name,
            "secondary",
            account_ids=account_ids,
        )
        fresh_primary = await _latest_additional_by_key(
            repos.additional_usage,
            limit_name,
            "primary",
            account_ids=account_ids,
            since=fresh_since,
        )
        fresh_secondary = await _latest_additional_by_key(
            repos.additional_usage,
            limit_name,
            "secondary",
            account_ids=account_ids,
            since=fresh_since,
        )
        fresh_account_ids = set(fresh_primary) | set(fresh_secondary)
        eligible_accounts = list(accounts)
        logger.info(
            (
                "Applied gated model routing model=%s limit_name=%s "
                "candidate_accounts=%s fresh_accounts=%s eligible_accounts=%s"
            ),
            model,
            limit_name,
            len(accounts),
            len(fresh_account_ids),
            len(eligible_accounts),
        )
        eligible_ids = {account.id for account in eligible_accounts}
        return _AdditionalLimitFilterResult(
            accounts=eligible_accounts,
            latest_primary={
                account_id: entry for account_id, entry in latest_primary.items() if account_id in eligible_ids
            },
            latest_secondary={
                account_id: entry for account_id, entry in latest_secondary.items() if account_id in eligible_ids
            },
        )

__all__ = [
    "ADDITIONAL_QUOTA_DATA_UNAVAILABLE",
    "ADDITIONAL_QUOTA_EXHAUSTED",
    "AccountLease",
    "AccountLeaseKind",
    "AccountSelection",
    "LoadBalancer",
    "NO_ADDITIONAL_QUOTA_ELIGIBLE_ACCOUNTS",
    "NO_PLAN_SUPPORT_FOR_MODEL",
    "OPPORTUNISTIC_BURN_WINDOW_CLOSED",
    "RuntimeState",
    "SelectionInputs",
    "_ADDITIONAL_QUOTA_EXEMPT_PLAN_TYPES",
    "_AdditionalLimitFilterResult",
    "_RECOVERABLE_STATUSES",
    "_ROUTING_POLICY_NORMAL",
    "_STICKY_EXISTING_UNSET",
    "_STICKY_GRACE_PERIOD_SECONDS",
    "_SelectionInputs",
    "_additional_quota_routing_policy_override",
    "_additional_usage_fresh_since",
    "_build_states",
    "_clone_selection_inputs",
    "_gated_limit_name_for_model",
    "_is_upstream_circuit_breaker_open",
    "_latest_additional_by_key",
    "_load_dashboard_additional_quota_routing_overrides",
    "_mapped_model_has_registry_entry",
    "_normalize_account_routing_policy",
    "_normalize_additional_quota_key",
    "_parse_additional_quota_routing_policies",
    "_rate_limited_freshness_entry",
    "_select_long_window_entry",
    "_state_from_account",
    "_usage_entry_is_recent_available",
    "_usage_entry_is_recent_enough",
    "_usage_entry_recorded_after_block",
    "_usage_refresh_interval_seconds",
    "background_recovery_state_from_account",
    "selectable_accounts",
]
