from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Generic, Protocol, TypeVar

from app.core.balancer import (
    AccountState,
    ResetPreferenceWindow,
    RoutingCostsByAccount,
    RoutingStrategy,
    SelectionResult,
    TrafficClass,
    evaluate_routing_pool,
)
from app.db.models import Account, AccountStatus
from app.modules.proxy._load_balancer.overload_backoff import filter_overload_backoff_candidates
from app.modules.proxy._load_balancer.sticky_selection import (
    SelectionInputsProtocol,
    StickySelectionOwner,
    _account_cap_error_code,
    _account_cap_error_message,
    _clone_account,
    _discard_superseded_attempt,
    _filter_recovery_probe_candidates,
    _filter_states_for_usage_limit_and_account_caps,
    _probing_result_requires_recovery_reservation,
    _release_selection_resources,
    _scope_required_account,
    _select_account_preferring_budget_safe,
)
from app.modules.proxy._load_balancer.tunables import RoutingTunables
from app.modules.proxy._load_balancer.types import (
    MAX_SELECTION_ATTEMPTS,
    AccountConcurrencyCaps,
    AccountLease,
    AccountLeaseKind,
    ProbeReservation,
    RuntimeState,
)
from app.modules.proxy.account_cache import AccountSelectionCache
from app.modules.proxy.fair_share import (
    API_KEY_STREAM_FAIR_SHARE_ERROR_CODE,
    fair_share_denial_message,
)
from app.modules.quota_planner.logic import build_routing_costs

# Preserve the established observability surface while implementation moves to
# a private module; operators and tests filter this logger by its public owner.
logger = logging.getLogger("app.modules.proxy.load_balancer")

SelectionInputsT = TypeVar("SelectionInputsT", bound=SelectionInputsProtocol)
AccountCapRejectionCallback = Callable[[AccountLeaseKind | None], None]


class UnboundSelectionOwner(StickySelectionOwner, Protocol):
    _runtime: dict[str, RuntimeState]
    _selection_inputs_cache: AccountSelectionCache


@dataclass(frozen=True, slots=True)
class UnboundSelectionRequest(Generic[SelectionInputsT]):
    prefer_earlier_reset_accounts: bool
    prefer_earlier_reset_window: ResetPreferenceWindow
    routing_strategy: RoutingStrategy
    relative_availability_power: float
    relative_availability_top_k: int
    required_account_id: str | None
    owner_restricted_selection: bool
    require_unambiguous_account: bool
    budget_threshold_pct: float
    secondary_budget_threshold_pct: float
    routing_costs_by_account_id: RoutingCostsByAccount | None
    lease_kind: AccountLeaseKind | None
    estimated_lease_tokens: float
    stream_reserve_slots: int
    traffic_class: TrafficClass
    concurrency_caps: AccountConcurrencyCaps
    redact_sensitive_details: bool
    # C2-2 routing/overload: dashboard snapshot resolved once by the caller.
    routing_tunables: RoutingTunables
    selection_inputs: SelectionInputsT
    selection_inputs_generation: int
    reload_inputs: Callable[[], Awaitable[tuple[SelectionInputsT, int]]]
    record_account_cap_rejection: AccountCapRejectionCallback
    allow_usage_exhaustion_error: bool = True
    api_key_id: str | None = None
    api_key_stream_fair_share_threshold_pct: int = 0
    # Requested model; scopes the per-model latency cohort weight of fresh draws.
    model: str | None = None
    lease_protected_until: float | None = None


@dataclass(frozen=True, slots=True)
class UnboundSelectionOutcome(Generic[SelectionInputsT]):
    selection_inputs: SelectionInputsT
    selection_inputs_generation: int
    selected_snapshot: Account | None
    selected_lease: AccountLease | None
    error_message: str | None
    error_code: str | None
    resets_at: int | None = None
    disposition: str = "shared_result"


async def run_unbound_selection_path(
    owner: UnboundSelectionOwner,
    *,
    request: UnboundSelectionRequest[SelectionInputsT],
) -> UnboundSelectionOutcome[SelectionInputsT]:
    selection_inputs = request.selection_inputs
    selection_inputs_generation = request.selection_inputs_generation
    prefer_earlier_reset_accounts = request.prefer_earlier_reset_accounts
    prefer_earlier_reset_window = request.prefer_earlier_reset_window
    routing_strategy = request.routing_strategy
    relative_availability_power = request.relative_availability_power
    relative_availability_top_k = request.relative_availability_top_k
    required_account_id = request.required_account_id
    require_unambiguous_account = request.require_unambiguous_account
    budget_threshold_pct = request.budget_threshold_pct
    secondary_budget_threshold_pct = request.secondary_budget_threshold_pct
    routing_costs_by_account_id = request.routing_costs_by_account_id
    lease_kind = request.lease_kind
    estimated_lease_tokens = request.estimated_lease_tokens
    stream_reserve_slots = request.stream_reserve_slots
    traffic_class = request.traffic_class
    caps = request.concurrency_caps
    redact_sensitive_details = request.redact_sensitive_details
    routing_tunables = request.routing_tunables
    load_selection_inputs = request.reload_inputs
    _record_account_cap_rejection = request.record_account_cap_rejection
    allow_usage_exhaustion_error = request.allow_usage_exhaustion_error
    api_key_id = request.api_key_id
    fair_share_threshold_pct = request.api_key_stream_fair_share_threshold_pct

    selected_snapshot: Account | None = None
    selected_lease: AccountLease | None = None
    error_message: str | None = None
    selection_error_code: str | None = None
    selection_resets_at: int | None = None

    def _direct_error(
        *,
        account: None,
        error_message: str | None,
        error_code: str | None = None,
    ) -> UnboundSelectionOutcome[SelectionInputsT]:
        assert account is None
        return UnboundSelectionOutcome(
            selection_inputs=selection_inputs,
            selection_inputs_generation=selection_inputs_generation,
            selected_snapshot=None,
            selected_lease=None,
            error_message=error_message,
            error_code=error_code,
            disposition="direct_error",
        )

    attempt = 0
    suppress_recovery_probe_candidates = False
    while True:
        attempt += 1
        probe_reservation: ProbeReservation | None = None
        probe_reservation_invalidated = False
        async with owner._runtime_lock:
            selection_now = owner._clock.time()
            states, account_map = owner._prepare_sticky_selection_states(
                selection_inputs,
                redact_sensitive_details=redact_sensitive_details,
                routing_tunables=routing_tunables,
                model=request.model,
            )
            states, account_map, quota_states = _scope_required_account(
                states,
                account_map,
                required_account_id,
                check_owner_pool=request.owner_restricted_selection and allow_usage_exhaustion_error,
                weekly_exhaustion_states=selection_inputs.weekly_exhaustion_states,
                now=selection_now,
            )
            effective_routing_costs = (
                routing_costs_by_account_id
                if routing_costs_by_account_id is not None
                else build_routing_costs(
                    settings=selection_inputs.quota_planner_settings,
                    states=states,
                    now=datetime.fromtimestamp(selection_now, timezone.utc),
                )
            )
            # Error-backoff peers stay counted in the fair-share pool: the
            # selector can still admit them through controlled backoff
            # fallback, so dropping them would disable the gate exactly
            # when the whole pool is congested.
            pool = evaluate_routing_pool(states, traffic_class=traffic_class, now=selection_now)
            fair_share_denial = owner._api_key_stream_fair_share_denial_locked(
                api_key_id=api_key_id,
                lease_kind=lease_kind,
                candidate_account_ids=[state.account_id for state in pool.capacity_candidates],
                caps=caps,
                stream_reserve_slots=stream_reserve_slots,
                threshold_pct=fair_share_threshold_pct,
                redact_sensitive_details=redact_sensitive_details,
            )
            selection_states, account_caps_exhausted = _filter_states_for_usage_limit_and_account_caps(
                states,
                pool=pool,
                lease_kind=lease_kind,
                caps=caps,
                stream_reserve_slots=stream_reserve_slots,
                traffic_class=traffic_class,
                now=selection_now,
            )
            if suppress_recovery_probe_candidates:
                selection_states = _filter_recovery_probe_candidates(
                    selection_states,
                    traffic_class=traffic_class,
                    now=selection_now,
                )
            if fair_share_denial is not None:
                # Gate and acquire share this lock section, so the denial is
                # atomic — no commit-phase re-check is needed on this path.
                selection_error_code = API_KEY_STREAM_FAIR_SHARE_ERROR_CODE
                error_message = fair_share_denial_message(fair_share_denial)
                result = SelectionResult(None, error_message)
            elif account_caps_exhausted:
                selection_error_code = _account_cap_error_code(lease_kind)
                selection_resets_at = None
                error_message = _account_cap_error_message(lease_kind, caps)
                result = SelectionResult(None, error_message)
                logger.warning(
                    "Account cap exhausted during selection lease_kind=%s reason=%s candidates=%s",
                    lease_kind,
                    selection_error_code,
                    len(states),
                )
                _record_account_cap_rejection(lease_kind)
            else:
                selection_error_code = None
                selection_resets_at = None

                def _select_from(candidates: list[AccountState]) -> SelectionResult:
                    return _select_account_preferring_budget_safe(
                        candidates,
                        hard_owner_pool=request.owner_restricted_selection,
                        prefer_earlier_reset=prefer_earlier_reset_accounts,
                        prefer_earlier_reset_window=prefer_earlier_reset_window,
                        routing_strategy=routing_strategy,
                        relative_availability_power=relative_availability_power,
                        relative_availability_top_k=relative_availability_top_k,
                        budget_threshold_pct=budget_threshold_pct,
                        secondary_budget_threshold_pct=secondary_budget_threshold_pct,
                        traffic_class=traffic_class,
                        ignore_standard_quota=False,
                        routing_costs_by_account_id=effective_routing_costs,
                        allow_usage_draining_burn_first=(
                            required_account_id is None and not require_unambiguous_account
                        ),
                        now=selection_now,
                        redact_sensitive_details=redact_sensitive_details,
                        allow_usage_exhaustion_error=allow_usage_exhaustion_error,
                        usage_exhaustion_states=quota_states,
                    )

                # Fresh admissions prefer accounts upstream is not currently
                # rejecting as overloaded. The cap-filtered pool stays intact
                # for cap-error detection below, and when the configured
                # strategy rejects every overload-free candidate the full pool
                # is selected from exactly as before. Sticky and continuity
                # selection never reach this path, so warm sessions on those
                # accounts keep flowing.
                overload_free_states = filter_overload_backoff_candidates(
                    selection_states,
                    owner._runtime,
                    now=selection_now,
                )
                effective_states = overload_free_states
                result = _select_from(overload_free_states)
                if result.account is None and overload_free_states is not selection_states:
                    effective_states = selection_states
                    result = _select_from(selection_states)
                selection_error_code = result.error_code
                if (
                    result.account is None
                    and result.error_code is None
                    and lease_kind is not None
                    and len(selection_states) < len(states)
                    and any(
                        state.status in (AccountStatus.ACTIVE, AccountStatus.REAUTH_REQUIRED)
                        for state in states
                        if state not in selection_states
                    )
                ):
                    selection_error_code = _account_cap_error_code(lease_kind)
                    result = SelectionResult(
                        None,
                        _account_cap_error_message(lease_kind, caps),
                        error_code=selection_error_code,
                    )
                # Probe reservation must see the pool the selection actually
                # ran over: reserving from the wider pool could pick an older
                # due probe the overload pass skipped and invalidate the
                # selection on an identity mismatch.
                probing_result_requires_reservation = _probing_result_requires_recovery_reservation(
                    effective_states,
                    result.account,
                    routing_strategy=routing_strategy,
                    traffic_class=traffic_class,
                    now=selection_now,
                )
                if probing_result_requires_reservation and result.account is not None:
                    # Unbound recovery admissions have the same
                    # externally-visible probe quiet interval as sticky
                    # ones, but account-state persistence happens after
                    # the runtime lock is released. Hold a reversible
                    # reservation until DB persistence and the final CAS
                    # both succeed; otherwise the failed request can
                    # consume minutes of recovery capacity.
                    probe_reservation = owner._reserve_due_probe_locked(
                        effective_states,
                        prefer_earlier_reset=prefer_earlier_reset_accounts,
                        prefer_earlier_reset_window=prefer_earlier_reset_window,
                        routing_strategy=routing_strategy,
                        relative_availability_power=relative_availability_power,
                        relative_availability_top_k=relative_availability_top_k,
                        traffic_class=traffic_class,
                        routing_costs_by_account_id=effective_routing_costs,
                    )
                    result_account_id = result.account.account_id
                    if probe_reservation is None or probe_reservation.account_id != result_account_id:
                        owner._release_due_probe_reservation_locked(probe_reservation)
                        probe_reservation = None
                        probe_reservation_invalidated = True

            selected_account_map = account_map
            selected_states = []
            if not probe_reservation_invalidated:
                for state in states:
                    account = account_map.get(state.account_id)
                    if account is None:
                        continue
                    selected_reserved_probe = bool(
                        probe_reservation is not None and state.account_id == probe_reservation.account_id
                    )
                    if not selected_reserved_probe:
                        owner._sync_runtime_state(
                            account,
                            state,
                            selected=False,
                        )
                    selected_states.append(state)

            if result.account is not None and not probe_reservation_invalidated:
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
                        selected_reserved_probe = bool(
                            probe_reservation is not None and selected.id == probe_reservation.account_id
                        )
                        selected_lease = owner._acquire_account_lease_locked(
                            selected.id,
                            kind=lease_kind,
                            estimated_tokens=estimated_lease_tokens,
                            # Keep the provisional recovery token intact
                            # until DB persistence and the final probe CAS
                            # commit the admission. Recording selection
                            # here would make the CAS fail while still
                            # consuming the quiet interval.
                            record_selection=False,
                            api_key_id=api_key_id,
                            protected_until=request.lease_protected_until,
                        )
                    selected_snapshot = _clone_account(selected)
                    selected_snapshot.status = result.account.status
                    selected_snapshot.deactivation_reason = result.account.deactivation_reason
                    selected_snapshot.reset_at = selected_reset_at
                    if probe_reservation is None:
                        # The routing cursor is a local fairness hint, not part
                        # of the durable admission transaction. Publish it
                        # before persistence releases the lock so concurrent
                        # round-robin selections cannot reuse this turn.
                        owner._record_account_selection_locked(selected.id)
            elif result.account is None:
                error_message = result.error_message
                selection_error_code = result.error_code or selection_error_code
                selection_resets_at = result.resets_at or selection_resets_at

        if probe_reservation_invalidated:
            selected_snapshot = None
            error_message = None
            selected_states = []
            selected_account_map = {}
            if attempt >= MAX_SELECTION_ATTEMPTS:
                suppress_recovery_probe_candidates = True
                attempt = 0
                selection_inputs, selection_inputs_generation = await load_selection_inputs()
                if selection_inputs.error_code is not None and not selection_inputs.accounts:
                    return _direct_error(
                        account=None,
                        error_message=selection_inputs.error_message,
                        error_code=selection_inputs.error_code,
                    )
                await asyncio.sleep(0)
                continue
            selection_inputs, selection_inputs_generation = await load_selection_inputs()
            if selection_inputs.error_code is not None and not selection_inputs.accounts:
                return _direct_error(
                    account=None,
                    error_message=selection_inputs.error_message,
                    error_code=selection_inputs.error_code,
                )
            await asyncio.sleep(0)
            continue

        pre_persist_runtime_state = {
            aid: (
                runtime.reset_at,
                runtime.cooldown_until,
                runtime.error_count,
                runtime.last_error_at,
            )
            for aid, runtime in owner._runtime.items()
        }
        try:
            async with owner._repo_factory() as repos:
                stale_account_ids = await owner._persist_selection_state(
                    repos.accounts,
                    selected_account_map,
                    selected_states,
                )
        except BaseException:
            await _release_selection_resources(owner, selected_lease, probe_reservation)
            selected_lease = None
            raise
        stale_account_ids = stale_account_ids or set()
        if selected_snapshot is not None and selected_snapshot.id in stale_account_ids:
            await _release_selection_resources(owner, selected_lease, probe_reservation)
            selected_lease = None
            if attempt >= MAX_SELECTION_ATTEMPTS:
                selected_snapshot = None
                error_message = None
                break
            selection_inputs, selection_inputs_generation = await load_selection_inputs()
            if selection_inputs.error_code is not None and not selection_inputs.accounts:
                return _direct_error(
                    account=None,
                    error_message=selection_inputs.error_message,
                    error_code=selection_inputs.error_code,
                )
            selected_snapshot = None
            error_message = None
            selected_states = []
            selected_account_map = {}
            continue

        if selected_snapshot is not None and owner._selection_inputs_cache.generation != selection_inputs_generation:
            final_authorization_failure = await _discard_superseded_attempt(
                owner,
                selected_snapshot.id,
                selected_lease,
                probe_reservation,
                final_attempt=attempt >= MAX_SELECTION_ATTEMPTS,
            )
            selected_lease = None
            if final_authorization_failure is not None:
                selected_snapshot = None
                error_message = final_authorization_failure.error_message
                selection_error_code = final_authorization_failure.error_code
                selection_resets_at = None
                break
            selection_inputs, selection_inputs_generation = await load_selection_inputs()
            if selection_inputs.error_code is not None and not selection_inputs.accounts:
                return _direct_error(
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
                owner._runtime.get(account_id, RuntimeState()).reset_at != before[0]
                or owner._runtime.get(account_id, RuntimeState()).cooldown_until != before[1]
                or owner._runtime.get(account_id, RuntimeState()).error_count != before[2]
                or owner._runtime.get(account_id, RuntimeState()).last_error_at != before[3]
                for account_id, before in pre_persist_runtime_state.items()
            )
            if runtime_recovered and attempt < MAX_SELECTION_ATTEMPTS:
                selection_inputs, selection_inputs_generation = await load_selection_inputs()
                if selection_inputs.error_code is not None and not selection_inputs.accounts:
                    return _direct_error(
                        account=None,
                        error_message=selection_inputs.error_message,
                        error_code=selection_inputs.error_code,
                    )
                error_message = None
                selected_states = []
                selected_account_map = {}
                await asyncio.sleep(0)
                continue

        if selected_snapshot is not None and probe_reservation is not None:
            reservation_committed = False
            try:
                async with owner._runtime_lock:
                    reservation_committed = (
                        owner._selection_inputs_cache.generation == selection_inputs_generation
                        and owner._commit_due_probe_reservation_locked(probe_reservation)
                    )
                    if reservation_committed:
                        owner._sync_committed_probe_state_locked(
                            probe_reservation,
                            selected_account_map,
                            selected_states,
                        )
                    else:
                        owner._release_due_probe_reservation_locked(probe_reservation)
            except BaseException:
                await _release_selection_resources(owner, selected_lease, probe_reservation)
                selected_lease = None
                raise
            if not reservation_committed:
                await _release_selection_resources(owner, selected_lease, probe_reservation)
                selected_lease = None
                selected_snapshot = None
                error_message = None
                selected_states = []
                selected_account_map = {}
                if attempt >= MAX_SELECTION_ATTEMPTS:
                    suppress_recovery_probe_candidates = True
                    attempt = 0
                    selection_inputs, selection_inputs_generation = await load_selection_inputs()
                    if selection_inputs.error_code is not None and not selection_inputs.accounts:
                        return _direct_error(
                            account=None,
                            error_message=selection_inputs.error_message,
                            error_code=selection_inputs.error_code,
                        )
                    await asyncio.sleep(0)
                    continue
                selection_inputs, selection_inputs_generation = await load_selection_inputs()
                if selection_inputs.error_code is not None and not selection_inputs.accounts:
                    return _direct_error(
                        account=None,
                        error_message=selection_inputs.error_message,
                        error_code=selection_inputs.error_code,
                    )
                await asyncio.sleep(0)
                continue

        break

    return UnboundSelectionOutcome(
        selection_inputs=selection_inputs,
        selection_inputs_generation=selection_inputs_generation,
        selected_snapshot=selected_snapshot,
        selected_lease=selected_lease,
        error_message=error_message,
        error_code=selection_error_code,
        resets_at=selection_resets_at,
    )
