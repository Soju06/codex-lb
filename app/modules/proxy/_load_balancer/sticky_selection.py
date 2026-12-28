from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Generic, Literal, Protocol, TypeVar, assert_never

if TYPE_CHECKING:
    from app.modules.proxy._load_balancer.quota_selection import WeeklyQuota

from app.core.balancer import (
    HEALTH_TIER_DRAINING,
    HEALTH_TIER_HEALTHY,
    HEALTH_TIER_PROBING,
    ROUTING_POLICY_BURN_FIRST,
    ROUTING_POLICY_PRESERVE,
    TRAFFIC_CLASS_FOREGROUND,
    AccountState,
    ResetPreferenceWindow,
    RoutingCostsByAccount,
    RoutingPoolEvaluation,
    RoutingStrategy,
    SelectionResult,
    TrafficClass,
    evaluate_health_tier,
    evaluate_routing_pool,
    pool_usage_exhaustion,
    reauth_reason_blocks_routing,
    select_account,
)
from app.core.balancer.logic import (
    ACCOUNT_USAGE_LIMIT_REACHED_ERROR_CODE,
    ACCOUNT_USAGE_LIMIT_REACHED_ERROR_MESSAGE,
    _known_expired_reauth,
)
from app.core.clock import Clock, scheduler_for
from app.core.crypto import TokenEncryptor
from app.core.utils.shared_future import _await_result_deferring_cancellation
from app.core.utils.time import utcnow
from app.db.models import Account, AccountStatus, AdditionalUsageHistory, StickySessionKind, UsageHistory
from app.db.snapshot import clone_row
from app.modules.accounts.repository import AccountsRepository
from app.modules.proxy._load_balancer.overload_backoff import (
    filter_overload_backoff_candidates,
    isolation_substitute_seed,
    overload_backoff_active,
    overload_isolation_active,
    sticky_owner_isolation_reroute_pool,
)
from app.modules.proxy._load_balancer.tunables import RoutingTunables
from app.modules.proxy._load_balancer.types import (
    MAX_SELECTION_ATTEMPTS,
    SELECTION_STATE_CHANGED,
    SELECTION_STATE_CHANGED_MESSAGE,
    AccountConcurrencyCaps,
    AccountLease,
    AccountLeaseKind,
    ProbeReservation,
    RuntimeState,
    filter_states_for_account_caps,
)
from app.modules.proxy.account_cache import AccountSelectionCache
from app.modules.proxy.affinity import _CodexSessionSource
from app.modules.proxy.fair_share import (
    API_KEY_STREAM_FAIR_SHARE_ERROR_CODE,
    FairShareDecision,
    fair_share_denial_message,
)
from app.modules.proxy.repo_bundle import ProxyRepoFactory
from app.modules.proxy.sticky_repository import StickyOwnerLookup, StickySessionsRepository
from app.modules.quota_planner.logic import PlannerSettings, build_routing_costs
from app.modules.usage.authorization import OwnerAuthorization, OwnerAuthorizationKind

# Preserve the established observability surface while implementation moves to
# a private module; operators and tests filter this logger by its public owner.
logger = logging.getLogger("app.modules.proxy.load_balancer")

_STICKY_GRACE_PERIOD_SECONDS = 10.0
_STICKY_EXISTING_UNSET = object()
_RECOVERABLE_STATUSES = frozenset(
    {
        AccountStatus.ACTIVE,
        AccountStatus.REAUTH_REQUIRED,
        AccountStatus.RATE_LIMITED,
        AccountStatus.QUOTA_EXCEEDED,
    }
)
_AMBIGUOUS_CONVERSATION_OWNER_CODE = "conversation_owner_unavailable"
_AMBIGUOUS_CONVERSATION_OWNER_MESSAGE = "Conversation owner cannot be determined from the eligible account pool"

StickySelectionDisposition = Literal["shared_result", "direct_error"]
AccountCapRejectionCallback = Callable[[AccountLeaseKind | None], None]


class SelectionInputsProtocol(Protocol):
    def weekly_used(self, account_id: str) -> float | None: ...

    @property
    def weekly_exhaustion_states(self) -> list[AccountState] | None: ...

    @property
    def accounts(self) -> list[Account]: ...

    @property
    def latest_primary(self) -> dict[str, UsageHistory | AdditionalUsageHistory]: ...

    @property
    def latest_secondary(self) -> dict[str, UsageHistory | AdditionalUsageHistory]: ...

    @property
    def latest_monthly(self) -> dict[str, UsageHistory]: ...

    @property
    def standard_latest_primary(self) -> dict[str, UsageHistory]: ...

    @property
    def standard_latest_secondary(self) -> dict[str, UsageHistory]: ...

    @property
    def quota_planner_settings(self) -> PlannerSettings: ...

    @property
    def runtime_accounts(self) -> list[Account] | None: ...

    @property
    def error_message(self) -> str | None: ...

    @property
    def error_code(self) -> str | None: ...

    @property
    def ignore_standard_quota_account_ids(self) -> frozenset[str]: ...

    @property
    def routing_policy_override(self) -> str | None: ...

    @property
    def effective_continuity_owner_candidates(self) -> list[Account]: ...

    @property
    def effective_sticky_mutation_authority_account_ids(self) -> frozenset[str]: ...

    @property
    def standard_windows(self) -> dict[str, tuple[UsageHistory | None, UsageHistory | None]]: ...

    @property
    def ignore_standard_quota_status(self) -> bool: ...

    @property
    def weekly_quota(self) -> dict[str, WeeklyQuota]: ...

    def with_weekly_quota(
        self,
        *,
        accounts: list[Account],
        weekly_quota: dict[str, WeeklyQuota],
    ) -> SelectionInputsProtocol: ...


@dataclass(frozen=True, slots=True)
class InitialStickyOwnerLookups:
    legacy_existing_account_id: str | None = None
    legacy_abandoned_account_id: str | None = None
    legacy_owner_conflict: bool = False
    sticky_seed_account_id: str | None = None
    initial_sticky_owner_lookup: StickyOwnerLookup | None = None


async def lookup_initial_sticky_owners(
    repo_factory: ProxyRepoFactory,
    *,
    sticky_key: str | None,
    sticky_kind: StickySessionKind | None,
    sticky_source: _CodexSessionSource | None,
    sticky_max_age_seconds: int | None,
    legacy_sticky_key: str | None,
    legacy_continuity_source: _CodexSessionSource | None,
    sticky_seed_key: str | None,
    sticky_seed_kind: StickySessionKind | None,
    required_account_id: str | None,
) -> InitialStickyOwnerLookups:
    needs_owner_lookups = (
        legacy_sticky_key is not None
        or (sticky_seed_key is not None and sticky_seed_kind is not None)
        or (sticky_key is not None and sticky_kind is not None)
    )
    if not needs_owner_lookups:
        return InitialStickyOwnerLookups()

    legacy_existing_account_id: str | None = None
    legacy_abandoned_account_id: str | None = None
    sticky_seed_account_id: str | None = None
    initial_sticky_owner_lookup: StickyOwnerLookup | None = None
    # One shared session serves the legacy/seed/first-sticky owner
    # lookups. The SELECTs stay separate on purpose so the per-source
    # predicate semantics of get_account_id_and_abandonment (tombstone
    # visibility, max_age handling) are untouched; the saving is the
    # 2-3 extra pool checkouts + session create/teardown lifecycles
    # per request. Each later source still starts a fresh read
    # transaction (release_read_snapshot): on SQLite/WAL the shared
    # session would otherwise pin one snapshot at the first SELECT
    # and hide a hard sticky or seed owner committed concurrently
    # between the reads, letting selection overwrite that mapping.
    async with repo_factory() as repos:
        owner_snapshot_pinned = False
        if legacy_sticky_key is not None:
            legacy_owner_lookup = await repos.sticky_sessions.get_account_id_and_abandonment(
                legacy_sticky_key,
                kind=StickySessionKind.CODEX_SESSION,
                max_age_seconds=None,
                continuity_source=legacy_continuity_source or "session_header",
            )
            legacy_existing_account_id = legacy_owner_lookup.account_id
            abandoned_account_id = legacy_owner_lookup.abandoned_account_id
            if legacy_owner_lookup.continuity_abandoned is True and isinstance(abandoned_account_id, str):
                legacy_abandoned_account_id = abandoned_account_id
            if required_account_id is not None and (
                legacy_existing_account_id is not None and legacy_existing_account_id != required_account_id
            ):
                return InitialStickyOwnerLookups(
                    legacy_existing_account_id=legacy_existing_account_id,
                    legacy_abandoned_account_id=legacy_abandoned_account_id,
                    legacy_owner_conflict=True,
                )
            owner_snapshot_pinned = True
        if sticky_seed_key is not None and sticky_seed_kind is not None:
            if owner_snapshot_pinned:
                await repos.sticky_sessions.release_read_snapshot()
            sticky_seed_account_id = await repos.sticky_sessions.get_account_id(
                sticky_seed_key,
                kind=sticky_seed_kind,
            )
            owner_snapshot_pinned = True
        if sticky_key is not None and sticky_kind is not None:
            if owner_snapshot_pinned:
                await repos.sticky_sessions.release_read_snapshot()
            initial_sticky_owner_lookup = await repos.sticky_sessions.get_account_id_and_abandonment(
                sticky_key,
                kind=sticky_kind,
                max_age_seconds=sticky_max_age_seconds,
                continuity_source=sticky_source,
            )
    return InitialStickyOwnerLookups(
        legacy_existing_account_id=legacy_existing_account_id,
        legacy_abandoned_account_id=legacy_abandoned_account_id,
        sticky_seed_account_id=sticky_seed_account_id,
        initial_sticky_owner_lookup=initial_sticky_owner_lookup,
    )


def resolved_hard_sticky_owner_id(
    *,
    sticky_key: str | None,
    sticky_kind: StickySessionKind | None,
    sticky_source: _CodexSessionSource | None,
    legacy_sticky_key: str | None,
    legacy_existing_account_id: str | None,
    initial_sticky_owner_lookup: StickyOwnerLookup | None,
    abandon_unavailable_legacy_owner: bool,
    selection_inputs: SelectionInputsProtocol,
) -> str | None:
    if sticky_key is None or sticky_kind is None:
        return None
    sticky_existing_is_legacy = isinstance(legacy_existing_account_id, str)
    sticky_existing_account_id = (
        legacy_existing_account_id
        if sticky_existing_is_legacy
        else (initial_sticky_owner_lookup.account_id if initial_sticky_owner_lookup is not None else None)
    )
    if not isinstance(sticky_existing_account_id, str):
        return None
    bare_session_key = (
        sticky_kind == StickySessionKind.CODEX_SESSION
        and sticky_source == "session_header"
        and legacy_sticky_key is not None
        and not sticky_existing_is_legacy
    )
    hard_sticky = sticky_existing_is_legacy or (sticky_kind == StickySessionKind.CODEX_SESSION and not bare_session_key)
    if not hard_sticky:
        return None
    if (
        abandon_unavailable_legacy_owner
        and sticky_existing_is_legacy
        and sticky_source in {"session_header", "thread_header"}
        and legacy_sticky_key is not None
        and sticky_existing_account_id in selection_inputs.effective_sticky_mutation_authority_account_ids
    ):
        owner_account = next(
            (
                account
                for account in (selection_inputs.runtime_accounts or selection_inputs.accounts)
                if account.id == sticky_existing_account_id
            ),
            None,
        )
        if owner_account is not None and owner_account.status in {
            AccountStatus.PAUSED,
            AccountStatus.RATE_LIMITED,
            AccountStatus.QUOTA_EXCEEDED,
        }:
            return None
    return sticky_existing_account_id


SelectionInputsT = TypeVar("SelectionInputsT", bound=SelectionInputsProtocol)


class SelectionStatesOwner(Protocol):
    """What ``prepare_selection_states`` needs from the balancer: runtime, clock, encryptor, lock-held maintenance."""

    _clock: Clock
    _runtime: dict[str, RuntimeState]
    _encryptor: TokenEncryptor

    def _reclaim_stale_account_leases_locked(
        self,
        *,
        routing_tunables: RoutingTunables,
        redact_sensitive_details: bool = False,
    ) -> None: ...

    def _prune_runtime(self, accounts: Iterable[Account]) -> None: ...


def prepare_selection_states(
    owner: SelectionStatesOwner,
    selection_inputs: SelectionInputsProtocol,
    *,
    build_states: Callable[..., tuple[list[AccountState], dict[str, Account]]],
    redact_sensitive_details: bool,
    routing_tunables: RoutingTunables,
    soft_drain_enabled: bool | None = None,
    model: str | None = None,
) -> tuple[list[AccountState], dict[str, Account]]:
    """Build the live selection states for one attempt of a selection path.

    Runs under the owner's runtime lock: reclaims stale leases, prunes runtime
    entries for accounts that left the pool, builds the states over the live
    runtime with ``build_states`` (``load_balancer._build_states``; passed in
    so the balancer module stays the seam tests patch).
    ``model`` is the requested model the latency cohort weight is scoped to.
    """
    owner._reclaim_stale_account_leases_locked(
        routing_tunables=routing_tunables,
        redact_sensitive_details=redact_sensitive_details,
    )
    owner._prune_runtime(selection_inputs.runtime_accounts or selection_inputs.accounts)
    states, account_map = build_states(
        accounts=selection_inputs.accounts,
        latest_primary=selection_inputs.latest_primary,
        latest_secondary=selection_inputs.latest_secondary,
        latest_monthly=selection_inputs.latest_monthly,
        standard_latest_primary=getattr(selection_inputs, "standard_latest_primary", None),
        standard_latest_secondary=getattr(selection_inputs, "standard_latest_secondary", None),
        runtime=owner._runtime,
        now=owner._clock.time(),
        routing_policy_override=selection_inputs.routing_policy_override,
        ignore_standard_quota_account_ids=selection_inputs.ignore_standard_quota_account_ids,
        encryptor=owner._encryptor,
        routing_tunables=routing_tunables,
        # C2-3 resilience toggles: an explicit value (opportunistic admission)
        # wins; selection carries it on its inputs.
        soft_drain_enabled=(
            soft_drain_enabled
            if soft_drain_enabled is not None
            else getattr(selection_inputs, "soft_drain_enabled", None)
        ),
        model=model,
    )
    for state in states:
        state.weekly_subscription_used = selection_inputs.weekly_used(state.account_id)
    return states, account_map


def _scope_required_account(
    states: list[AccountState],
    account_map: dict[str, Account],
    required_account_id: str | None,
    *,
    check_owner_pool: bool,
    weekly_exhaustion_states: list[AccountState] | None,
    now: float,
) -> tuple[list[AccountState], dict[str, Account], list[AccountState]]:
    """Narrow dispatch to the owner while retaining the eligible pool for quota evidence."""
    if required_account_id is None:
        return states, account_map, states
    pinned = [state for state in states if state.account_id == required_account_id]
    # A configured single account defines its own pool. A continuity pin
    # restricts dispatch only, and must itself have usable quota evidence.
    quota_states = pinned
    if check_owner_pool:
        quota_states = weekly_exhaustion_states if weekly_exhaustion_states is not None else states
        owner = next((state for state in quota_states if state.account_id == required_account_id), None)
        if owner is None or owner.blocks_routing or pool_usage_exhaustion([owner], current=now) is None:
            quota_states = []
    return (
        pinned,
        {required_account_id: account_map[required_account_id]} if required_account_id in account_map else {},
        quota_states,
    )


class StickySelectionOwner(Protocol):
    _clock: Clock
    _runtime: dict[str, RuntimeState]
    _runtime_lock: asyncio.Lock
    _repo_factory: ProxyRepoFactory
    _selection_inputs_cache: AccountSelectionCache

    def _prepare_sticky_selection_states(
        self,
        selection_inputs: SelectionInputsProtocol,
        *,
        redact_sensitive_details: bool,
        routing_tunables: RoutingTunables,
        model: str | None = None,
    ) -> tuple[list[AccountState], dict[str, Account]]: ...

    def _sync_runtime_state(
        self,
        account: Account,
        state: AccountState,
        *,
        selected: bool = False,
        expected_version: int | None = None,
    ) -> bool: ...

    def _account_lease_allowed_locked(
        self,
        account_id: str,
        *,
        kind: AccountLeaseKind,
        caps: AccountConcurrencyCaps,
        stream_reserve_slots: int = 0,
    ) -> bool: ...

    def _acquire_account_lease_locked(
        self,
        account_id: str,
        *,
        kind: AccountLeaseKind,
        estimated_tokens: float,
        record_selection: bool = True,
        api_key_id: str | None = None,
        protected_until: float | None = None,
    ) -> AccountLease: ...

    def _record_account_selection_locked(self, account_id: str) -> None: ...

    def _api_key_stream_fair_share_denial_locked(
        self,
        *,
        api_key_id: str | None,
        lease_kind: AccountLeaseKind | None,
        candidate_account_ids: Collection[str],
        caps: AccountConcurrencyCaps,
        stream_reserve_slots: int,
        threshold_pct: int,
        redact_sensitive_details: bool = False,
    ) -> FairShareDecision | None: ...

    def _reserve_due_probe_locked(
        self,
        states: list[AccountState],
        *,
        prefer_earlier_reset: bool,
        prefer_earlier_reset_window: ResetPreferenceWindow,
        routing_strategy: RoutingStrategy,
        relative_availability_power: float,
        relative_availability_top_k: int,
        traffic_class: TrafficClass,
        routing_costs_by_account_id: RoutingCostsByAccount | None,
    ) -> ProbeReservation | None: ...

    def _probe_reservation_current_locked(self, reservation: ProbeReservation | None) -> bool: ...

    def _release_due_probe_reservation_locked(self, reservation: ProbeReservation | None) -> None: ...

    def _commit_due_probe_reservation_locked(self, reservation: ProbeReservation | None) -> bool: ...

    def _sync_committed_probe_state_locked(
        self,
        reservation: ProbeReservation,
        account_map: dict[str, Account],
        states: list[AccountState],
    ) -> None: ...

    async def _persist_selection_state(
        self,
        accounts_repo: AccountsRepository,
        account_map: dict[str, Account],
        states: list[AccountState],
    ) -> set[str]: ...

    async def _select_with_stickiness(
        self,
        *,
        states: list[AccountState],
        account_map: dict[str, Account],
        sticky_key: str | None,
        sticky_kind: StickySessionKind | None,
        reallocate_sticky: bool,
        require_unambiguous_account: bool,
        sticky_max_age_seconds: int | None,
        budget_threshold_pct: float,
        secondary_budget_threshold_pct: float,
        prefer_earlier_reset_accounts: bool,
        prefer_earlier_reset_window: ResetPreferenceWindow,
        routing_strategy: RoutingStrategy,
        relative_availability_power: float,
        relative_availability_top_k: int,
        sticky_repo: StickySessionsRepository | None,
        routing_costs_by_account_id: RoutingCostsByAccount | None,
        sticky_existing_account_id: str | None | object,
        initial_preferred_account_id: str | None,
        preserve_existing_mapping_on_fallback: bool,
        preserve_reason_request_local: bool = False,
        pinned_grace_blocked: bool = False,
        traffic_class: TrafficClass,
        ignore_standard_quota: bool,
        allow_usage_exhaustion_error: bool = True,
        usage_exhaustion_states: Iterable[AccountState] | None = None,
        sticky_refresh_skip_deadline: datetime | None = None,
        hard_owner_pool: bool = False,
        redact_sensitive_details: bool = False,
    ) -> _StickySelectionOutcome: ...

    async def release_account_lease(self, lease: AccountLease | None) -> None: ...

    async def authorize_account_fresh(self, account_id: str) -> OwnerAuthorization: ...


async def _release_selection_resources(
    owner: StickySelectionOwner,
    lease: AccountLease | None,
    probe: ProbeReservation | None,
    *,
    restore_affinity: Callable[[], Awaitable[None]] | None = None,
    original_cancellation: asyncio.CancelledError | None = None,
) -> None:
    """Finish provisional admission cleanup even if cancellation is repeated."""

    async def release() -> Exception | None:
        try:
            try:
                await owner.release_account_lease(lease)
            finally:
                try:
                    async with owner._runtime_lock:
                        owner._release_due_probe_reservation_locked(probe)
                finally:
                    if restore_affinity is not None:
                        await restore_affinity()
        except Exception as exc:
            return exc
        return None

    error, cancellation = await _await_result_deferring_cancellation(release(), scheduler=scheduler_for(owner))
    cancellation = original_cancellation or cancellation
    if cancellation is not None:
        if error is not None:
            logger.warning("Selection cleanup failed during cancellation", exc_info=error)
        raise cancellation
    if error is not None:
        raise error


async def _discard_superseded_attempt(
    owner: StickySelectionOwner,
    account_id: str,
    lease: AccountLease | None,
    probe: ProbeReservation | None,
    *,
    final_attempt: bool,
) -> SelectionResult | None:
    """Release an attempt whose selection inputs changed before it was returned.

    Earlier attempts retry from fresh inputs (``None``). The final attempt
    reads the owner directly so a specific owner or policy denial is reported.
    """
    try:
        if not final_attempt:
            return None
        authorization = await owner.authorize_account_fresh(account_id)
    finally:
        await _release_selection_resources(owner, lease, probe)
    match authorization.kind:
        case OwnerAuthorizationKind.ALLOWED:
            # A fresh owner policy cannot validate the superseded model,
            # security, API-key and capacity selection inputs.
            return SelectionResult(None, SELECTION_STATE_CHANGED_MESSAGE, SELECTION_STATE_CHANGED)
        case OwnerAuthorizationKind.USAGE_POLICY_BLOCKED:
            return SelectionResult(
                None, ACCOUNT_USAGE_LIMIT_REACHED_ERROR_MESSAGE, ACCOUNT_USAGE_LIMIT_REACHED_ERROR_CODE
            )
        case OwnerAuthorizationKind.OWNER_UNAVAILABLE:
            return SelectionResult(None, "Selected account owner is unavailable", "preferred_account_unavailable")
        case OwnerAuthorizationKind.AUTHORIZATION_FAILED:
            return SelectionResult(
                None, "Unable to verify account usage limit; retry later.", "account_usage_limit_authorization_failed"
            )
    assert_never(authorization.kind)


@dataclass(frozen=True, slots=True)
class StickySelectionRequest(Generic[SelectionInputsT]):
    sticky_key: str
    sticky_kind: StickySessionKind | None
    reallocate_sticky: bool
    sticky_source: _CodexSessionSource | None
    legacy_sticky_key: str | None
    legacy_existing_account_id: str | None
    legacy_abandoned_account_id: str | None
    sticky_seed_key: str | None
    sticky_seed_kind: StickySessionKind | None
    sticky_seed_account_id: str | None
    spill_bare_session_on_account_cap: bool
    abandon_unavailable_legacy_owner: bool
    require_unambiguous_account: bool
    sticky_max_age_seconds: int | None
    prefer_earlier_reset_accounts: bool
    prefer_earlier_reset_window: ResetPreferenceWindow
    routing_strategy: RoutingStrategy
    relative_availability_power: float
    relative_availability_top_k: int
    required_account_id: str | None
    owner_restricted_selection: bool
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
    # Accounts this request's retry loop already failed over from. Distinct
    # from the pre-exclusion continuity pool, which also differs from the
    # routable pool by catalog-evidence model filtering.
    exclude_account_ids: frozenset[str] = frozenset()
    # Requested model; scopes the per-model latency cohort weight of fresh draws.
    model: str | None = None
    # First-iteration owner read performed by the caller inside its shared
    # owner-lookup session (see load_balancer.select_account). Consumed exactly
    # once; retries re-read fresh ownership evidence through a repo bundle.
    initial_sticky_owner_lookup: StickyOwnerLookup | None = None
    lease_protected_until: float | None = None


@dataclass(frozen=True, slots=True)
class _StickyMutation:
    # ``None`` is an intentional delete; absence of a mutation means preserve
    # the current mapping until final admission succeeds.
    account_id: str | None
    # Set only when this mutation is a pure same-owner freshness rewrite of a
    # row this request's lookup observed inside the repository's refresh-skip
    # window. The persist site revalidates the deadline against the clock at
    # write time and may then omit the statement entirely; a mutation that
    # rebinds, deletes, or must initialize a seed mapping never carries it.
    refresh_skip_deadline: datetime | None = None


@dataclass(frozen=True, slots=True)
class _StickySelectionOutcome:
    selection: SelectionResult
    mutation: _StickyMutation | None = None
    # The candidate pool the selection actually ran over when a NEW account
    # was chosen for the key (overload-free first pass); ``None`` means the
    # caller's full pool. Probe reservation must use the same pool.
    effective_states: list[AccountState] | None = None
    # ``(mapping, overload_free_candidates)`` when this selection released an
    # isolated sticky owner. Carried rather than logged, because selection can
    # still lose the candidate to a concurrent lease or be retried on stale
    # state -- and a release that never served must not reach the counter. The
    # caller emits it once admission has actually succeeded.
    isolation_release: tuple[str, int] | None = None


@dataclass(frozen=True, slots=True)
class StickySelectionOutcome(Generic[SelectionInputsT]):
    selection_inputs: SelectionInputsT
    selected_snapshot: Account | None
    selected_lease: AccountLease | None
    error_message: str | None
    error_code: str | None
    resets_at: int | None = None
    disposition: StickySelectionDisposition = "shared_result"
    hard_affinity_bound: bool = False
    # Set only alongside ``hard_affinity_saturated`` when the resolved hard
    # owner is one of the caller's own ``exclude_account_ids``
    # (``_hard_affinity_owner_excluded_by_caller``).
    hard_affinity_owner_excluded: bool = False


def _hard_affinity_owner_excluded_by_caller(
    *,
    error_code: str | None,
    owner_account_id: str | None | object,
    exclude_account_ids: frozenset[str],
) -> bool:
    """Whether this ``hard_affinity_saturated`` was caused by the caller's own exclusion.

    ``hard_affinity_saturated`` means "the resolved hard ``CODEX_SESSION``
    owner is not selectable". Two causes reach the same code and the callers'
    recovery wait (``_HARD_AFFINITY_RECOVERY_SLEEP_SECONDS``) can only help
    one of them:

    * the owner is briefly unavailable (cap, health backoff, status) -- it may
      recover inside the wait, which is exactly why the short wait exists;
    * the caller passed the owner in ``exclude_account_ids`` -- the exclusion
      filter drops it from the pool before ownership narrows selection to it
      (``select_account``), so **no** amount of waiting can produce a
      candidate while the caller keeps excluding it. Selection is not going to
      spill to another account either: a resolved hard row is ownership
      evidence, never a preference.

    Only the selector can tell these apart, because only it knows which
    account the row resolved to. Reporting the distinction (rather than the
    owner id itself) keeps the account id out of surfaces that would have to
    redact it, and answers exactly the question every caller asks: "is my own
    exclusion set the reason, so is waiting futile?"
    """
    return (
        error_code == "hard_affinity_saturated"
        and isinstance(owner_account_id, str)
        and owner_account_id in exclude_account_ids
    )


async def run_sticky_selection_path(
    owner: StickySelectionOwner,
    *,
    request: StickySelectionRequest[SelectionInputsT],
) -> StickySelectionOutcome[SelectionInputsT]:
    selection_inputs = request.selection_inputs
    selection_inputs_generation = request.selection_inputs_generation
    sticky_key = request.sticky_key
    sticky_kind = request.sticky_kind
    reallocate_sticky = request.reallocate_sticky
    sticky_source = request.sticky_source
    legacy_sticky_key = request.legacy_sticky_key
    legacy_existing_account_id = request.legacy_existing_account_id
    legacy_abandoned_account_id = request.legacy_abandoned_account_id
    sticky_seed_key = request.sticky_seed_key
    sticky_seed_kind = request.sticky_seed_kind
    sticky_seed_account_id = request.sticky_seed_account_id
    spill_bare_session_on_account_cap = request.spill_bare_session_on_account_cap
    abandon_unavailable_legacy_owner = request.abandon_unavailable_legacy_owner
    require_unambiguous_account = request.require_unambiguous_account
    sticky_max_age_seconds = request.sticky_max_age_seconds
    prefer_earlier_reset_accounts = request.prefer_earlier_reset_accounts
    prefer_earlier_reset_window = request.prefer_earlier_reset_window
    routing_strategy = request.routing_strategy
    relative_availability_power = request.relative_availability_power
    relative_availability_top_k = request.relative_availability_top_k
    required_account_id = request.required_account_id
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
    ) -> StickySelectionOutcome[SelectionInputsT]:
        assert account is None
        return StickySelectionOutcome(
            selection_inputs=selection_inputs,
            selected_snapshot=None,
            selected_lease=None,
            error_message=error_message,
            error_code=error_code,
            disposition="direct_error",
        )

    sticky_existing_account_id: str | None | object = _STICKY_EXISTING_UNSET
    sticky_continuity_abandoned = False
    sticky_refresh_skip_deadline: datetime | None = None
    # A thread row whose process seed exists but is still unowned must keep
    # its retention write: that write doubles as the seed-initialization
    # carrier (see the ``initialize_seed_key`` argument at the persist site
    # below), and suppressing it would let sibling threads select divergent
    # owners until the skip window closes. Thread-only affinity without a
    # seed key has nothing to initialize and stays skippable.
    seed_initialization_pending = (
        sticky_source == "thread_header" and sticky_seed_key is not None and sticky_seed_account_id is None
    )
    # A source-qualified marker can be observed before this call or after a
    # retirement CAS miss. In both cases its retained owner is authoritative
    # exclusion evidence even though it is no longer affinity ownership for
    # the matching session-header source.
    retired_legacy_owner_account_ids = (
        {legacy_abandoned_account_id} if legacy_abandoned_account_id is not None else set()
    )
    attempt = 0
    suppress_recovery_probe_candidates = False
    # The post-persistence fence needs its own budget: probe suppression
    # resets ``attempt``, so sharing it could retry forever under churn.
    post_persist_generation_retries = 0
    pending_initial_owner_lookup = request.initial_sticky_owner_lookup
    sticky_owner_lookup: StickyOwnerLookup | None = None
    while True:
        attempt += 1
        sticky_existing_is_legacy = isinstance(legacy_existing_account_id, str)
        if sticky_kind is not None:
            async with owner._runtime_lock:
                pass
            if pending_initial_owner_lookup is not None:
                # The caller already read this iteration's owner inside its
                # shared owner-lookup session. Consume it exactly once so
                # every retry (including post-reset attempts that wrap
                # ``attempt`` back to 1) still re-reads fresh evidence.
                sticky_owner_lookup = pending_initial_owner_lookup
                pending_initial_owner_lookup = None
            else:
                async with owner._repo_factory() as repos:
                    sticky_owner_lookup = await repos.sticky_sessions.get_account_id_and_abandonment(
                        sticky_key,
                        kind=sticky_kind,
                        max_age_seconds=sticky_max_age_seconds,
                        continuity_source=sticky_source,
                    )
            sticky_existing_account_id = sticky_owner_lookup.account_id
            # `is True` (not a truthy check): an un-configured test double
            # for sticky_sessions may return an object whose attribute
            # access auto-vivifies to a mock rather than a real bool, and
            # that must fail safe as "not abandoned", the same as it
            # always has, rather than silently bypassing the ambiguous
            # owner check below.
            sticky_continuity_abandoned = sticky_owner_lookup.continuity_abandoned is True
            if sticky_source == "history_session" and sticky_continuity_abandoned:
                # An earlier replica can retire this row. A tombstone cannot
                # justify choosing a replacement for account-local history.
                return _direct_error(
                    account=None,
                    error_message="Hard affinity owner account is unavailable",
                    error_code="hard_affinity_saturated",
                )
            # ``isinstance`` for the same test-double reason as above. The
            # deadline is only ever an optimization hint: None always
            # falls back to today's write-on-every-request refresh
            # behavior, and seed-needing requests never skip.
            observed_refresh_skip_deadline = sticky_owner_lookup.refresh_skip_deadline
            sticky_refresh_skip_deadline = (
                observed_refresh_skip_deadline
                if isinstance(observed_refresh_skip_deadline, datetime) and not seed_initialization_pending
                else None
            )
            sticky_abandoned_account_id = sticky_owner_lookup.abandoned_account_id
            if sticky_owner_lookup.continuity_abandoned is True and isinstance(
                sticky_abandoned_account_id,
                str,
            ):
                retired_legacy_owner_account_ids.add(sticky_abandoned_account_id)
            if sticky_existing_is_legacy:
                # Mixed-version replicas can create both rows on
                # different accounts. The raw row was loaded before
                # branch selection and always wins as possible hard
                # turn-state ownership.
                sticky_existing_account_id = legacy_existing_account_id
                sticky_continuity_abandoned = False
                # The freshness observation belongs to the namespaced row,
                # not the raw legacy owner that now shadows it.
                sticky_refresh_skip_deadline = None
        async with owner._runtime_lock:
            states, account_map = owner._prepare_sticky_selection_states(
                selection_inputs,
                redact_sensitive_details=redact_sensitive_details,
                routing_tunables=routing_tunables,
                model=request.model,
            )
            if retired_legacy_owner_account_ids:
                # Retirement is authoritative even when this selector loaded a
                # pre-retirement account snapshot (or another replica still has
                # one cached). Never let that stale snapshot immediately repin
                # the account this request just proved durably unavailable.
                states = [state for state in states if state.account_id not in retired_legacy_owner_account_ids]
                account_map = {
                    account_id: account
                    for account_id, account in account_map.items()
                    if account_id not in retired_legacy_owner_account_ids
                }
            states, account_map, quota_states = _scope_required_account(
                states,
                account_map,
                required_account_id,
                check_owner_pool=request.owner_restricted_selection and allow_usage_exhaustion_error,
                weekly_exhaustion_states=selection_inputs.weekly_exhaustion_states,
                now=owner._clock.time(),
            )
            effective_routing_costs = (
                routing_costs_by_account_id
                if routing_costs_by_account_id is not None
                else build_routing_costs(
                    settings=selection_inputs.quota_planner_settings,
                    states=states,
                    now=datetime.fromtimestamp(owner._clock.time(), timezone.utc),
                )
            )
            # Key shape is deliberately irrelevant here. Only typed
            # source provenance created by the affinity parser can
            # grant mobility; otherwise a crafted hard turn-state key
            # could become spillable.
            bare_session_key = (
                sticky_kind == StickySessionKind.CODEX_SESSION
                and sticky_source == "session_header"
                and legacy_sticky_key is not None
                and not sticky_existing_is_legacy
            )
            cap_spillover_allowed = spill_bare_session_on_account_cap and lease_kind is not None and bare_session_key
            hard_sticky = isinstance(sticky_existing_account_id, str) and (
                sticky_existing_is_legacy or (sticky_kind == StickySessionKind.CODEX_SESSION and not bare_session_key)
            )
            if hard_sticky and required_account_id is not None and sticky_existing_account_id != required_account_id:
                return _direct_error(
                    account=None,
                    error_message="Account-owned continuity sources conflict; retry the logical turn",
                    error_code="continuity_owner_conflict",
                )
            # A resolved hard row proves ownership. Without one, use the
            # same pre-health/pre-cap pool as the no-sticky path above.
            #
            # A tombstoned row (sticky_continuity_abandoned — see
            # purge_stale_hard_codex_session_mappings) is exempted from this
            # fail-closed check even though it's just as pool-ambiguous as a
            # never-seen key: unlike a never-seen key, we know this session's
            # owner was durably unavailable and continuity was deliberately
            # abandoned, so picking a fresh owner here is what lets the
            # request recover instead of failing closed forever with no path
            # back to a resolved hard row.
            if (
                require_unambiguous_account
                and not hard_sticky
                and not sticky_continuity_abandoned
                and len(selection_inputs.effective_continuity_owner_candidates) != 1
            ):
                return _direct_error(
                    account=None,
                    error_message=_AMBIGUOUS_CONVERSATION_OWNER_MESSAGE,
                    error_code=_AMBIGUOUS_CONVERSATION_OWNER_CODE,
                )
            # Fair share is measured against the routable pool,
            # before hard-sticky narrows selection to the owner account.
            # Error-backoff peers stay counted: the selector can still
            # admit them through controlled backoff fallback, so dropping
            # them here would disable the gate under pool-wide backoff.
            selection_now = owner._clock.time()
            pool = evaluate_routing_pool(states, traffic_class=traffic_class, now=selection_now)
            fair_share_candidate_ids = [state.account_id for state in pool.capacity_candidates]
            # A policy-blocked hard owner reports its policy denial instead of
            # waiting on peer-pool fair share.
            hard_owner_usage_limit_blocked = hard_sticky and any(
                state.account_id == sticky_existing_account_id and state.usage_limit_state.blocks_account_use
                for state in states
            )
            fair_share_denial = (
                None
                if hard_owner_usage_limit_blocked
                else owner._api_key_stream_fair_share_denial_locked(
                    api_key_id=api_key_id,
                    lease_kind=lease_kind,
                    candidate_account_ids=fair_share_candidate_ids,
                    caps=caps,
                    stream_reserve_slots=stream_reserve_slots,
                    threshold_pct=fair_share_threshold_pct,
                    redact_sensitive_details=redact_sensitive_details,
                )
            )
            # An isolated soft owner may be released to a sibling by the
            # overload isolation stage (see ``_run_select_with_stickiness``).
            owner_overload_isolated = isinstance(sticky_existing_account_id, str) and overload_isolation_active(
                owner._runtime.get(sticky_existing_account_id), owner._clock.time()
            )
            if hard_sticky:
                # A resolved hard Codex mapping is an ownership
                # constraint, not a preference. Scope, exclusions,
                # health, and caps may make it unavailable, but must
                # never delete or rebind it.
                selection_states = [state for state in states if state.account_id == sticky_existing_account_id]
                account_caps_exhausted = False
            elif bare_session_key and isinstance(sticky_existing_account_id, str) and not cap_spillover_allowed:
                # Mobility was revoked by owner-bearing payload or
                # recovery stage. Keep the old cap exception for this
                # soft hint; the authoritative preferred-owner path
                # normally bypasses it.
                selection_states = states
                account_caps_exhausted = False
                if owner_overload_isolated:
                    # The owner keeps its cap exemption, but a sibling it
                    # may be released to must pass the caps: otherwise the
                    # reroute could pick a saturated sibling that lease
                    # admission then rejects while the owner had capacity.
                    cap_eligible_ids = {
                        state.account_id
                        for state in _filter_states_for_account_caps(
                            states,
                            lease_kind=lease_kind,
                            caps=caps,
                            stream_reserve_slots=stream_reserve_slots,
                        )
                    }
                    selection_states = [
                        state
                        for state in states
                        if state.account_id == sticky_existing_account_id or state.account_id in cap_eligible_ids
                    ]
            else:
                selection_states, account_caps_exhausted = _filter_states_for_usage_limit_and_account_caps(
                    states,
                    pool=pool,
                    lease_kind=lease_kind,
                    caps=caps,
                    stream_reserve_slots=stream_reserve_slots,
                    traffic_class=traffic_class,
                    now=selection_now,
                )
            if cap_spillover_allowed and lease_kind == "stream":
                # Stream selection immediately precedes response-create
                # admission. Prefer an account that can satisfy both,
                # while preserving the later create-cap error when all
                # are full.
                response_create_states, _ = _filter_states_for_usage_limit_and_account_caps(
                    selection_states,
                    lease_kind="response_create",
                    caps=caps,
                    stream_reserve_slots=0,
                    traffic_class=traffic_class,
                    now=owner._clock.time(),
                )
                selection_states = response_create_states or selection_states
            grace_deadline = selection_now + _STICKY_GRACE_PERIOD_SECONDS
            pinned_grace_blocked = (
                lease_kind is not None
                and not hard_sticky
                and not reallocate_sticky
                and (not bare_session_key or cap_spillover_allowed)
                and isinstance(sticky_existing_account_id, str)
                and any(
                    state.account_id == sticky_existing_account_id
                    and state.status == AccountStatus.RATE_LIMITED
                    and state.reset_at is not None
                    and state.reset_at <= grace_deadline
                    and (state.cooldown_until is None or state.cooldown_until <= grace_deadline)
                    and not state.usage_limit_state.blocks_account_use
                    for state in selection_states
                )
                and not owner._account_lease_allowed_locked(
                    sticky_existing_account_id, kind=lease_kind, caps=caps, stream_reserve_slots=stream_reserve_slots
                )
            )
            # Cap spillover is request-local: the mapping is preserved so the
            # session returns to its owner once the cap clears. Overload
            # isolation is request-local for the same reason (see
            # ``_run_select_with_stickiness``), so an owner that is both
            # capped and isolated preserves too -- rebinding it would strand
            # the thread on the sibling after both conditions clear.
            # Why the mapping is being kept matters downstream: only pressure
            # that is *request-local* (a cap, this request's exclusion list)
            # means "this owner can serve the next turn". An owner kept because
            # the conversation's ownership is ambiguous
            # (``require_unambiguous_account``) may be out of this request's
            # routable or security scope entirely, and must not be treated as a
            # warm owner waiting out an isolation window.
            preserve_reason_request_local = (
                bare_session_key
                and isinstance(sticky_existing_account_id, str)
                and (
                    cap_spillover_allowed
                    # An explicit reallocation is an instruction to retire the
                    # mapping, and it outranks cap spillover exactly as it
                    # already does on the TTL-bounded branch below. Without
                    # this the owner is absent from ``selection_states``, so
                    # the later ``caller_requested_reallocation`` guard is
                    # never reached and the row survives a reallocation that
                    # used to rebind it. The ``require_unambiguous_account``
                    # arm below is not gated: it is a correctness requirement
                    # about an ambiguous conversation owner, not a locality
                    # preference, so a caller cannot waive it.
                    and not reallocate_sticky
                    and any(
                        state.account_id == sticky_existing_account_id and not state.blocks_routing for state in states
                    )
                    and (
                        pinned_grace_blocked
                        or not any(state.account_id == sticky_existing_account_id for state in selection_states)
                    )
                )
            )
            preserve_existing_mapping = preserve_reason_request_local or (
                bare_session_key and isinstance(sticky_existing_account_id, str) and require_unambiguous_account
            )
            if (
                not preserve_existing_mapping
                and isinstance(sticky_existing_account_id, str)
                and not hard_sticky
                and not reallocate_sticky
                and sticky_max_age_seconds is not None
                and all(state.account_id != sticky_existing_account_id for state in selection_states)
            ):
                # A soft TTL-bounded owner (prompt-cache thread row) missing
                # from this request's candidates only because of request-local
                # pressure -- the per-account cap filter dropped it, or the
                # retry loop excluded it after a transient upstream failure
                # while its persisted status is still recoverable -- keeps its
                # mapping. Same rule as bare-session cap spillover: serve the
                # alternate for this request so the conversation returns to
                # its warm owner next turn. A PAUSED/DEACTIVATED owner, a
                # routing-blocked REAUTH_REQUIRED owner, or one outside the
                # request's continuity scope is still rebound.
                # ``_selectable_accounts`` drops PAUSED/DEACTIVATED before
                # ``_build_states``, while routing-blocked REAUTH_REQUIRED
                # stays in ``states`` with ``state.blocks_routing = True``, so
                # both arms must check routing-block state explicitly.
                preserve_reason_request_local = any(
                    state.account_id == sticky_existing_account_id and not state.blocks_routing for state in states
                ) or (
                    sticky_existing_account_id in request.exclude_account_ids
                    and any(
                        account.id == sticky_existing_account_id
                        and account.status in _RECOVERABLE_STATUSES
                        and not reauth_reason_blocks_routing(account.deactivation_reason)
                        for account in selection_inputs.effective_continuity_owner_candidates
                    )
                )
                preserve_existing_mapping = preserve_reason_request_local
            if suppress_recovery_probe_candidates:
                selection_states = _filter_recovery_probe_candidates(
                    selection_states,
                    traffic_class=traffic_class,
                    now=owner._clock.time(),
                )
            probe_reservation: ProbeReservation | None = None
        # Raw sticky rows are global, while account-assigned API keys and
        # other authenticated policies narrow a request's mutation authority.
        # Keep this check on the pre-health continuity pool: quota exhaustion
        # may authorize retirement, but being outside policy scope never does.
        legacy_owner_in_effective_policy_scope = (
            isinstance(sticky_existing_account_id, str)
            and sticky_existing_account_id in selection_inputs.effective_sticky_mutation_authority_account_ids
        )
        if (
            abandon_unavailable_legacy_owner
            and hard_sticky
            and sticky_existing_is_legacy
            and sticky_source in {"session_header", "thread_header"}
            and legacy_sticky_key is not None
            and isinstance(sticky_existing_account_id, str)
            and legacy_owner_in_effective_policy_scope
        ):
            async with owner._repo_factory() as repos:
                owner_retired = await repos.sticky_sessions.abandon_legacy_session_header_owner_if_unavailable(
                    legacy_sticky_key,
                    kind=StickySessionKind.CODEX_SESSION,
                    expected_account_id=sticky_existing_account_id,
                )
                authoritative_legacy_owner = None
                if not owner_retired:
                    authoritative_legacy_owner = await repos.sticky_sessions.get_account_id_and_abandonment(
                        legacy_sticky_key,
                        kind=StickySessionKind.CODEX_SESSION,
                        continuity_source="session_header",
                    )
            # One guarded write is authoritative for this selection. Repeating
            # it in capacity-wait retries would add write pressure and could
            # reinterpret a later status transition as restart authorization.
            abandon_unavailable_legacy_owner = False
            if owner_retired:
                # The raw compatibility row is now a tombstone. Drop only the
                # selection loop's cached legacy owner and run the normal path
                # again so namespaced affinity, leases, and admission checks
                # are established through the existing selection path.
                logger.info(
                    "Legacy Codex session-header owner abandoned for self-contained goal restart account_id=%s",
                    "<redacted>" if redact_sensitive_details else sticky_existing_account_id,
                )
                retired_legacy_owner_account_ids.add(sticky_existing_account_id)
                legacy_existing_account_id = None
                continue
            # A failed compare-and-set means the cached owner is no longer
            # authoritative: it may have recovered, another request may have
            # rebound the raw row, or another worker may already have
            # tombstoned it. Re-read under a fresh transaction and restart the
            # loop so each outcome is handled by normal selection. Retaining
            # the stale owner here would defeat the CAS and can fail a restart
            # even though a concurrent operation already established a valid
            # replacement.
            assert authoritative_legacy_owner is not None
            legacy_existing_account_id = authoritative_legacy_owner.account_id
            if authoritative_legacy_owner.continuity_abandoned is True:
                abandoned_account_id = authoritative_legacy_owner.abandoned_account_id
                if isinstance(abandoned_account_id, str):
                    retired_legacy_owner_account_ids.add(abandoned_account_id)
            continue
        sticky_outcome = _StickySelectionOutcome(selection=SelectionResult(None, None))
        if fair_share_denial is not None:
            # Denial parks in the transport capacity-wait loop like a cap
            # denial. Sticky DB work, mapping mutation, and probe
            # reservation are all skipped so mappings are preserved.
            selection_error_code = API_KEY_STREAM_FAIR_SHARE_ERROR_CODE
            result = SelectionResult(None, fair_share_denial_message(fair_share_denial))
        elif hard_sticky and not selection_states:
            exhaustion = (
                pool_usage_exhaustion(quota_states, current=selection_now)
                if required_account_id is not None
                and request.owner_restricted_selection
                and allow_usage_exhaustion_error
                else None
            )
            result = exhaustion or SelectionResult(
                None, "Hard affinity owner account is unavailable", error_code="hard_affinity_saturated"
            )
            selection_error_code = result.error_code
            selection_resets_at = result.resets_at
        elif account_caps_exhausted:
            selection_error_code = _account_cap_error_code(lease_kind)
            selection_resets_at = None
            result = SelectionResult(None, _account_cap_error_message(lease_kind, caps))
            logger.warning(
                "Account cap exhausted during sticky selection lease_kind=%s reason=%s candidates=%s",
                lease_kind,
                selection_error_code,
                len(states),
            )
            _record_account_cap_rejection(lease_kind)
        elif hard_sticky:
            # Hard rows are ownership evidence. Select only from the
            # resolved owner state and never enter sticky fallback code,
            # which may delete or rebind soft mappings under pressure.
            result = _select_account_preferring_budget_safe(
                selection_states,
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
                allow_usage_exhaustion_error=allow_usage_exhaustion_error,
                usage_exhaustion_states=quota_states,
                # The dispatch pool is exactly the resolved owner, so a transient
                # backoff on it leaves nothing to fail over to. Persisted
                # unavailability (paused, deactivated, rate limited, quota
                # exceeded, expired reauth) filters the owner out earlier and
                # still fails closed here.
                hard_owner_pool=True,
                now=owner._clock.time(),
            )
            if result.account is None:
                selection_error_code = result.error_code or "hard_affinity_saturated"
                selection_resets_at = result.resets_at
                result = replace(
                    result,
                    error_message=result.error_message or "Hard affinity owner account is unavailable",
                    error_code=selection_error_code,
                )
            else:
                selection_error_code = None
                selection_resets_at = None
        else:
            selection_error_code = None
            selection_resets_at = None
            try:
                async with owner._repo_factory() as repos:
                    sticky_outcome = await owner._select_with_stickiness(
                        states=selection_states,
                        account_map=account_map,
                        sticky_key=sticky_key,
                        sticky_kind=sticky_kind,
                        reallocate_sticky=reallocate_sticky,
                        require_unambiguous_account=require_unambiguous_account,
                        sticky_max_age_seconds=sticky_max_age_seconds,
                        budget_threshold_pct=budget_threshold_pct,
                        secondary_budget_threshold_pct=secondary_budget_threshold_pct,
                        prefer_earlier_reset_accounts=prefer_earlier_reset_accounts,
                        prefer_earlier_reset_window=prefer_earlier_reset_window,
                        routing_strategy=routing_strategy,
                        relative_availability_power=relative_availability_power,
                        relative_availability_top_k=relative_availability_top_k,
                        sticky_repo=repos.sticky_sessions,
                        sticky_existing_account_id=sticky_existing_account_id,
                        initial_preferred_account_id=(
                            sticky_seed_account_id
                            if not isinstance(sticky_existing_account_id, str) and not sticky_continuity_abandoned
                            else None
                        ),
                        preserve_existing_mapping_on_fallback=preserve_existing_mapping,
                        preserve_reason_request_local=preserve_reason_request_local,
                        pinned_grace_blocked=pinned_grace_blocked,
                        traffic_class=traffic_class,
                        ignore_standard_quota=False,
                        routing_costs_by_account_id=effective_routing_costs,
                        allow_usage_exhaustion_error=allow_usage_exhaustion_error,
                        usage_exhaustion_states=quota_states,
                        sticky_refresh_skip_deadline=sticky_refresh_skip_deadline,
                        hard_owner_pool=request.owner_restricted_selection,
                        redact_sensitive_details=redact_sensitive_details,
                    )
                    result = sticky_outcome.selection
                    selection_error_code = result.error_code
                    if (
                        result.account is None
                        and result.error_code is None
                        and lease_kind is not None
                        and (
                            pinned_grace_blocked
                            or (
                                len(selection_states) < len(states)
                                and any(
                                    state.status in (AccountStatus.ACTIVE, AccountStatus.REAUTH_REQUIRED)
                                    for state in states
                                    if state not in selection_states
                                )
                            )
                        )
                    ):
                        selection_error_code = _account_cap_error_code(lease_kind)
                        result = SelectionResult(
                            None,
                            _account_cap_error_message(lease_kind, caps),
                            error_code=selection_error_code,
                        )
            except BaseException:
                async with owner._runtime_lock:
                    owner._release_due_probe_reservation_locked(probe_reservation)
                raise
        selected_account_map = account_map
        selected_states = []
        probe_reservation_invalidated = False
        reserved_probe_admitted = False
        async with owner._runtime_lock:
            selected: Account | None = None
            selection_admitted = False
            selected_reserved_probe = False
            should_reserve_probe = bool(
                result.account is not None
                and (
                    not isinstance(sticky_existing_account_id, str)
                    or result.account.account_id != sticky_existing_account_id
                    or reallocate_sticky
                )
            )
            # A fresh binding may have been chosen from the overload-free
            # subset; reserve the recovery probe from that same pool so an
            # older due probe the pass skipped cannot invalidate the match.
            probe_states = sticky_outcome.effective_states or selection_states
            probing_result_requires_reservation = _probing_result_requires_recovery_reservation(
                probe_states,
                result.account,
                routing_strategy=routing_strategy,
                traffic_class=traffic_class,
                now=owner._clock.time(),
            )
            if should_reserve_probe and probing_result_requires_reservation and seed_initialization_pending:
                # A reversible probe write cannot publish an immutable seed.
                # Retry without discretionary probes to initialize both rows.
                suppress_recovery_probe_candidates = True
                probe_reservation_invalidated = True
            elif should_reserve_probe and probing_result_requires_reservation:
                # Sticky persistence happens outside the runtime lock.
                # Delay the reversible reservation until after sticky
                # selection proves we are not simply retaining a
                # selectable owner; otherwise an owner-retaining request
                # can temporarily consume the only due probing slot and
                # make concurrent unbound traffic miss recovery.
                probe_reservation = owner._reserve_due_probe_locked(
                    probe_states,
                    prefer_earlier_reset=prefer_earlier_reset_accounts,
                    prefer_earlier_reset_window=prefer_earlier_reset_window,
                    routing_strategy=routing_strategy,
                    relative_availability_power=relative_availability_power,
                    relative_availability_top_k=relative_availability_top_k,
                    traffic_class=traffic_class,
                    routing_costs_by_account_id=effective_routing_costs,
                )
                if (
                    probe_reservation is not None
                    and result.account is not None
                    and probe_reservation.account_id != result.account.account_id
                ):
                    owner._release_due_probe_reservation_locked(probe_reservation)
                    probe_reservation = None
                if probe_reservation is None and result.account is not None:
                    # The result came from a pre-DB snapshot, but the
                    # current runtime no longer admits that probing
                    # candidate. Rebuild from fresh state instead of
                    # returning or persisting stale recovery affinity.
                    probe_reservation_invalidated = True
            if result.account is None:
                error_message = result.error_message
                selection_error_code = result.error_code or selection_error_code
                selection_resets_at = result.resets_at or selection_resets_at
            elif probe_reservation_invalidated:
                selected = None
            else:
                selected = account_map.get(result.account.account_id)
                selected_reserved_probe = bool(
                    selected is not None
                    and probe_reservation is not None
                    and selected.id == probe_reservation.account_id
                )
                if selected_reserved_probe and not owner._probe_reservation_current_locked(probe_reservation):
                    # A health mutation won the CAS while sticky DB work
                    # was in flight. Do not return or persist affinity to
                    # the stale probing snapshot; rebuild and select from
                    # the newer runtime state instead.
                    owner._release_due_probe_reservation_locked(probe_reservation)
                    selected = None
                    probe_reservation_invalidated = True
                elif selected is None:
                    error_message = result.error_message
                elif lease_kind is not None and not owner._account_lease_allowed_locked(
                    selected.id,
                    kind=lease_kind,
                    caps=caps,
                    stream_reserve_slots=stream_reserve_slots,
                ):
                    selection_error_code = _account_cap_error_code(lease_kind)
                    error_message = _account_cap_error_message(lease_kind, caps)
                elif (
                    lease_kind is not None
                    and (
                        fair_share_recheck := owner._api_key_stream_fair_share_denial_locked(
                            api_key_id=api_key_id,
                            lease_kind=lease_kind,
                            candidate_account_ids=fair_share_candidate_ids,
                            caps=caps,
                            stream_reserve_slots=stream_reserve_slots,
                            threshold_pct=fair_share_threshold_pct,
                            redact_sensitive_details=redact_sensitive_details,
                        )
                    )
                    is not None
                ):
                    # Sticky DB work runs between the filter-phase gate and
                    # this commit section; concurrent selections for one key
                    # could otherwise overshoot the share.
                    selection_error_code = API_KEY_STREAM_FAIR_SHARE_ERROR_CODE
                    error_message = fair_share_denial_message(fair_share_recheck)
                else:
                    selection_admitted = True
                    if lease_kind is not None:
                        selected_lease = owner._acquire_account_lease_locked(
                            selected.id,
                            kind=lease_kind,
                            estimated_tokens=estimated_lease_tokens,
                            # Record the ordinary selection exactly once below;
                            # a recovery probe keeps its provisional token until
                            # persistence commits the admission.
                            record_selection=False,
                            api_key_id=api_key_id,
                            protected_until=request.lease_protected_until,
                        )
                    if not selected_reserved_probe:
                        # The cursor is a local fairness hint. Publish it while
                        # the lock is held so a concurrent new sticky session
                        # cannot select from the same round-robin snapshot.
                        owner._record_account_selection_locked(selected.id)

            if not probe_reservation_invalidated:
                reserved_probe_admitted = selection_admitted and selected_reserved_probe
                if not reserved_probe_admitted:
                    owner._release_due_probe_reservation_locked(probe_reservation)
                for state in states:
                    account = account_map.get(state.account_id)
                    if account is None:
                        continue
                    state_is_reserved_probe = False
                    if reserved_probe_admitted:
                        assert probe_reservation is not None
                        state_is_reserved_probe = state.account_id == probe_reservation.account_id
                    if not state_is_reserved_probe:
                        owner._sync_runtime_state(
                            account,
                            state,
                            # Ordinary selections were recorded above; a probe
                            # remains provisional until its reservation commits.
                            selected=False,
                        )
                    selected_states.append(state)
                if selection_admitted and selected is not None and result.account is not None:
                    selected_reset_at = selected.reset_at
                    for state in selected_states:
                        if state.account_id == result.account.account_id:
                            state.status = result.account.status
                            state.deactivation_reason = result.account.deactivation_reason
                            selected_reset_at = int(state.reset_at) if state.reset_at else None
                            break
                    selected_snapshot = _clone_account(selected)
                    selected_snapshot.status = result.account.status
                    selected_snapshot.deactivation_reason = result.account.deactivation_reason
                    selected_snapshot.reset_at = selected_reset_at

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
            selected_snapshot = None
            error_message = None
            selected_states = []
            selected_account_map = {}
            if attempt >= MAX_SELECTION_ATTEMPTS:
                break
            selection_inputs, selection_inputs_generation = await load_selection_inputs()
            if selection_inputs.error_code is not None and not selection_inputs.accounts:
                return _direct_error(
                    account=None,
                    error_message=selection_inputs.error_message,
                    error_code=selection_inputs.error_code,
                )
            await asyncio.sleep(0)
            continue
        if selected_snapshot is not None and owner._selection_inputs_cache.generation != selection_inputs_generation:
            # Account or usage data changed after this attempt loaded its
            # selection snapshot. The lease and any probe reservation are
            # still provisional, and the sticky mutation has not been written
            # yet, so discard the attempt and re-evaluate the hard gates from a
            # fresh snapshot before publishing affinity or returning admission.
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
        if (
            selected_snapshot is None
            and selection_error_code is not None
            and selection_error_code != "account_usage_limit_reached"
            and not hard_sticky
            and attempt < MAX_SELECTION_ATTEMPTS
        ):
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
        claim_history_owner = (
            sticky_source == "history_session"
            and sticky_existing_account_id is None
            and not sticky_continuity_abandoned
            and selected_snapshot is not None
        )
        if claim_history_owner:
            assert selected_snapshot is not None and sticky_key is not None and sticky_kind is not None
            try:
                async with owner._repo_factory() as repos:
                    claimed_owner = await repos.sticky_sessions.insert_if_absent(
                        sticky_key, selected_snapshot.id, sticky_kind
                    )
            except BaseException:
                await owner.release_account_lease(selected_lease)
                async with owner._runtime_lock:
                    owner._release_due_probe_reservation_locked(probe_reservation)
                raise
            if claimed_owner != selected_snapshot.id:
                # Losing the durable claim cancels the provisional probe.
                # Selection must admit the durable owner before sending.
                await owner.release_account_lease(selected_lease)
                async with owner._runtime_lock:
                    owner._release_due_probe_reservation_locked(probe_reservation)
                return _direct_error(
                    account=None,
                    error_message="Hard affinity owner account is unavailable",
                    error_code="hard_affinity_saturated",
                )
        should_persist_sticky_mutation = (
            not claim_history_owner
            and sticky_outcome.mutation is not None
            and selection_error_code is None
            and (selected_snapshot is not None or result.account is None)
        )
        if selected_snapshot is not None and reserved_probe_admitted:
            reservation_committed = False
            affinity_matches = True
            restore_affinity: Callable[[], Awaitable[None]] | None = None
            try:
                if should_persist_sticky_mutation:
                    probe_sticky_kind, probe_mutation = sticky_kind, sticky_outcome.mutation
                    assert probe_sticky_kind is not None and probe_mutation is not None
                    assert sticky_owner_lookup is not None
                    probe_account_id = probe_mutation.account_id
                    if probe_account_id is None:
                        # A provisional deletion leaves no row to identify during rollback.
                        affinity_matches = False
                    elif not _sticky_refresh_write_skippable(probe_mutation, initialize_seed_key=None):
                        probe_write_time = utcnow()
                        if sticky_owner_lookup.observed_updated_at is not None:
                            probe_write_time = max(
                                probe_write_time, sticky_owner_lookup.observed_updated_at + timedelta(microseconds=1)
                            )

                        async def restore_probe_affinity(
                            kind: StickySessionKind = probe_sticky_kind,
                            account_id: str = probe_account_id,
                            written_at: datetime = probe_write_time,
                            observed: StickyOwnerLookup = sticky_owner_lookup,
                        ) -> None:
                            async with owner._repo_factory() as repos:
                                await repos.sticky_sessions.restore_if_current(
                                    sticky_key,
                                    kind=kind,
                                    expected_account_id=account_id,
                                    expected_updated_at=written_at,
                                    observed=observed,
                                )

                        async def write_probe_affinity(
                            kind: StickySessionKind = probe_sticky_kind,
                            account_id: str = probe_account_id,
                            written_at: datetime = probe_write_time,
                            observed: StickyOwnerLookup = sticky_owner_lookup,
                        ) -> Exception | None:
                            nonlocal affinity_matches, restore_affinity
                            try:
                                async with owner._repo_factory() as repos:
                                    affinity_matches = await repos.sticky_sessions.write_probe_affinity(
                                        sticky_key, account_id, kind=kind, observed=observed, updated_at=written_at
                                    )
                                    if affinity_matches:
                                        restore_affinity = restore_probe_affinity
                            except Exception as error:
                                return error
                            return None

                        # Wait for the write outcome before treating any row as
                        # ours to roll back, even when the caller is cancelled.
                        write_error, cancellation = await _await_result_deferring_cancellation(
                            write_probe_affinity(), scheduler=scheduler_for(owner)
                        )
                        if cancellation is not None:
                            if write_error is not None:
                                logger.warning("Probe affinity write failed during cancellation", exc_info=write_error)
                            raise cancellation
                        if write_error is not None:
                            raise write_error
                async with owner._runtime_lock:
                    assert probe_reservation is not None
                    reservation_committed = (
                        affinity_matches
                        and owner._selection_inputs_cache.generation == selection_inputs_generation
                        and owner._commit_due_probe_reservation_locked(probe_reservation)
                    )
                    if reservation_committed:
                        owner._sync_committed_probe_state_locked(
                            probe_reservation,
                            selected_account_map,
                            selected_states,
                        )
            except BaseException as exc:
                await _release_selection_resources(
                    owner,
                    selected_lease,
                    probe_reservation,
                    restore_affinity=restore_affinity,
                    original_cancellation=exc if isinstance(exc, asyncio.CancelledError) else None,
                )
                selected_lease = None
                raise
            if not reservation_committed:
                # Runtime health changed while account-state persistence
                # was in flight. The lease, probe quiet interval, and
                # provisional affinity must not escape; restore the
                # previous sticky owner before retrying against a fresh
                # runtime snapshot.
                await _release_selection_resources(
                    owner, selected_lease, probe_reservation, restore_affinity=restore_affinity
                )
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
        if should_persist_sticky_mutation and not reserved_probe_admitted:
            # Sticky decisions stay provisional until cap classification,
            # final lease admission, account-state persistence, and the
            # probe CAS (when present) all succeed. Applying one final
            # desired-state mutation avoids unsafe compensating writes.
            assert sticky_kind is not None
            sticky_mutation = sticky_outcome.mutation
            assert sticky_mutation is not None
            initialize_seed_key = (
                sticky_seed_key if sticky_source == "thread_header" and sticky_seed_account_id is None else None
            )
            if not _sticky_refresh_write_skippable(sticky_mutation, initialize_seed_key=initialize_seed_key):
                try:
                    async with owner._repo_factory() as repos:
                        await _persist_sticky_mutation(
                            sticky_repo=repos.sticky_sessions,
                            sticky_key=sticky_key,
                            sticky_kind=sticky_kind,
                            mutation=sticky_mutation,
                            initialize_seed_key=initialize_seed_key,
                            initialize_seed_kind=sticky_seed_kind,
                        )
                except BaseException:
                    # Never leak the local concurrency lease when sticky
                    # persistence fails.
                    await _release_selection_resources(owner, selected_lease, probe_reservation)
                    selected_lease = None
                    raise
        if selected_snapshot is not None and owner._selection_inputs_cache.generation != selection_inputs_generation:
            # Affinity may already be committed. Keep that owner, but release
            # the provisional admission and retry from fresh inputs so the
            # committed owner passes every gate again.
            await _release_selection_resources(owner, selected_lease, probe_reservation)
            selected_lease = None
            if post_persist_generation_retries >= MAX_SELECTION_ATTEMPTS:
                return _direct_error(
                    account=None,
                    error_message=SELECTION_STATE_CHANGED_MESSAGE,
                    error_code=SELECTION_STATE_CHANGED,
                )
            post_persist_generation_retries += 1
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
        if sticky_outcome.isolation_release is not None:
            # Here, not at selection: the candidate can still be lost to a
            # concurrent lease or the attempt retried on stale state, and this
            # counter is the one the accounts-per-conversation change is judged
            # by -- a release that never served must not appear in it, and a
            # retried attempt must not appear twice. Account identifiers are
            # deliberately omitted: this path has no privacy flag and private
            # realtime diagnostics must not expose them.
            release_mapping, overload_free_candidates = sticky_outcome.isolation_release
            logger.info(
                "sticky_owner_overload_isolation_reroute sticky_kind=%s overload_free_candidates=%d mapping=%s",
                sticky_kind.value if sticky_kind is not None else "unknown",
                overload_free_candidates,
                release_mapping,
            )
        break

    return StickySelectionOutcome(
        selection_inputs=selection_inputs,
        selected_snapshot=selected_snapshot,
        selected_lease=selected_lease,
        error_message=error_message,
        error_code=selection_error_code,
        resets_at=selection_resets_at,
        hard_affinity_bound=hard_sticky,
        hard_affinity_owner_excluded=_hard_affinity_owner_excluded_by_caller(
            error_code=selection_error_code,
            owner_account_id=sticky_existing_account_id,
            exclude_account_ids=request.exclude_account_ids,
        ),
    )


async def _select_with_stickiness(
    *,
    states: list[AccountState],
    account_map: dict[str, Account],
    sticky_key: str | None,
    sticky_kind: StickySessionKind | None,
    reallocate_sticky: bool,
    require_unambiguous_account: bool = False,
    sticky_max_age_seconds: int | None,
    budget_threshold_pct: float = 95.0,
    secondary_budget_threshold_pct: float = 100.0,
    prefer_earlier_reset_accounts: bool,
    prefer_earlier_reset_window: ResetPreferenceWindow,
    routing_strategy: RoutingStrategy,
    relative_availability_power: float = 2.0,
    relative_availability_top_k: int = 5,
    sticky_repo: StickySessionsRepository | None,
    routing_costs_by_account_id: RoutingCostsByAccount | None = None,
    sticky_existing_account_id: str | None | object = _STICKY_EXISTING_UNSET,
    initial_preferred_account_id: str | None = None,
    preserve_existing_mapping_on_fallback: bool = False,
    preserve_reason_request_local: bool = False,
    pinned_grace_blocked: bool = False,
    traffic_class: TrafficClass = TRAFFIC_CLASS_FOREGROUND,
    ignore_standard_quota: bool = False,
    allow_usage_exhaustion_error: bool = True,
    usage_exhaustion_states: Iterable[AccountState] | None = None,
    sticky_refresh_skip_deadline: datetime | None = None,
    overload_backoff_runtime: Mapping[str, RuntimeState] | None = None,
    hard_owner_pool: bool = False,
    clock: Clock,
    redact_sensitive_details: bool = False,
) -> _StickySelectionOutcome:
    if not sticky_key or not sticky_repo:
        return _StickySelectionOutcome(
            selection=_select_account_preferring_budget_safe(
                states,
                hard_owner_pool=hard_owner_pool,
                prefer_earlier_reset=prefer_earlier_reset_accounts,
                prefer_earlier_reset_window=prefer_earlier_reset_window,
                routing_strategy=routing_strategy,
                relative_availability_power=relative_availability_power,
                relative_availability_top_k=relative_availability_top_k,
                budget_threshold_pct=budget_threshold_pct,
                traffic_class=traffic_class,
                ignore_standard_quota=ignore_standard_quota,
                routing_costs_by_account_id=routing_costs_by_account_id,
                allow_usage_draining_burn_first=not require_unambiguous_account,
                now=clock.time(),
                redact_sensitive_details=redact_sensitive_details,
                allow_usage_exhaustion_error=allow_usage_exhaustion_error,
                usage_exhaustion_states=usage_exhaustion_states,
            )
        )
    if sticky_kind is None:
        raise ValueError("sticky_kind is required when sticky_key is provided")

    pending_mutation: _StickyMutation | None = None

    def finish_selection(
        selection: SelectionResult,
        *,
        persist_account_id: str | None = None,
        refresh_skip_deadline: datetime | None = None,
        effective_states: list[AccountState] | None = None,
    ) -> _StickySelectionOutcome:
        mutation = pending_mutation
        if persist_account_id is not None:
            mutation = _StickyMutation(
                account_id=persist_account_id,
                refresh_skip_deadline=refresh_skip_deadline,
            )
        return _StickySelectionOutcome(
            selection=selection,
            mutation=mutation,
            effective_states=effective_states,
            isolation_release=isolation_release,
        )

    if sticky_existing_account_id is _STICKY_EXISTING_UNSET:
        existing = await sticky_repo.get_account_id(
            sticky_key,
            kind=sticky_kind,
            max_age_seconds=sticky_max_age_seconds,
        )
        # The skip deadline is only valid for the lookup that produced the
        # caller's ``sticky_existing_account_id``; this fresh lookup did not
        # observe row freshness, so fall back to write-through refresh.
        sticky_refresh_skip_deadline = None
    else:
        existing = sticky_existing_account_id if isinstance(sticky_existing_account_id, str) else None
    # When the pinned account is temporarily unavailable (rate-limited,
    # error backoff) but still in the pool, pick a fallback WITHOUT
    # overwriting the sticky mapping so the next request returns to the
    # original account — and its warm OpenAI prompt cache — once it
    # recovers.  Only reallocate_sticky=True opts in to permanent
    # reassignment.
    persist_fallback = not preserve_existing_mapping_on_fallback
    apply_sticky_secondary_budget_threshold = False
    # Set when an isolated soft owner is released: the replacement pick and the
    # overload-free pool it came from (probe reservation must see that pool).
    overload_reroute: SelectionResult | None = None
    overload_reroute_pool: list[AccountState] | None = None
    usage_exhaustion_state_list = list(usage_exhaustion_states) if usage_exhaustion_states is not None else states
    # True when that release is request-local: the substitute serves this turn
    # and the sticky row keeps pointing at the isolated owner, so the thread
    # returns home when isolation lifts instead of accumulating one permanent
    # new owner per isolation episode it touches. Never true when the caller
    # asked for reallocation: ``reallocate_sticky`` is an explicit instruction
    # to retire the mapping and the isolation reroute reuses the same local
    # further down, so the caller's intent is captured before that happens.
    #
    # ``STICKY_THREAD`` is the exception, because on that kind the flag carries
    # no per-request intent to respect: ``affinity.py`` sets it on *every*
    # sticky-thread policy (see ``_resolve_affinity_policy``), so reading it as
    # "this caller asked to retire the mapping" would exempt the whole kind
    # from retention and leave it accumulating an owner per isolation episode --
    # while the two kinds either side of it stopped.
    caller_requested_reallocation = reallocate_sticky and sticky_kind != StickySessionKind.STICKY_THREAD
    overload_reroute_request_local = False
    isolation_release: tuple[str, int] | None = None
    # A mapping kept because the conversation's owner is *ambiguous* is not a
    # warm owner waiting out isolation: it may sit outside this request's
    # routable or security scope. It still keeps its row -- ambiguity is a
    # reason not to rebind -- but it must not have its TTL extended by a turn
    # served elsewhere, and it is not an isolation release to count.
    retention_may_write = not preserve_existing_mapping_on_fallback or preserve_reason_request_local

    def _choose_from(candidates: list[AccountState], *, selection_seed: str | None = None) -> SelectionResult:
        return _select_account_preferring_budget_safe(
            candidates,
            hard_owner_pool=hard_owner_pool,
            selection_seed=selection_seed,
            prefer_earlier_reset=prefer_earlier_reset_accounts,
            prefer_earlier_reset_window=prefer_earlier_reset_window,
            routing_strategy=routing_strategy,
            relative_availability_power=relative_availability_power,
            relative_availability_top_k=relative_availability_top_k,
            budget_threshold_pct=budget_threshold_pct,
            secondary_budget_threshold_pct=secondary_budget_threshold_pct,
            apply_secondary_budget_threshold=apply_sticky_secondary_budget_threshold,
            traffic_class=traffic_class,
            ignore_standard_quota=ignore_standard_quota,
            routing_costs_by_account_id=routing_costs_by_account_id,
            # Only a key with no mapping is fresh routing; an existing owner
            # (pinned, isolated, or off-pool) must not be rebound by this.
            allow_usage_draining_burn_first=(not existing and not require_unambiguous_account),
            now=clock.time(),
            redact_sensitive_details=redact_sensitive_details,
            allow_usage_exhaustion_error=allow_usage_exhaustion_error,
            usage_exhaustion_states=usage_exhaustion_state_list,
        )

    if routing_strategy != "weekly_first" and not existing and initial_preferred_account_id is not None:
        initial_preferred = next(
            (state for state in states if state.account_id == initial_preferred_account_id),
            None,
        )
        # The process-session preference is a fresh upstream admission on that
        # account: do not honor it while the account is in overload backoff and
        # the strategy can actually select an overload-free candidate. A pool
        # whose only alternatives are unselectable (cooldown, exhausted) keeps
        # the preference, so the bypass can never fail a request the
        # preferred account would have served.
        if (
            initial_preferred is not None
            and overload_backoff_runtime is not None
            and overload_backoff_active(overload_backoff_runtime.get(initial_preferred.account_id), clock.time())
        ):
            preference_free_pool = filter_overload_backoff_candidates(
                states, overload_backoff_runtime, now=clock.time()
            )
            if preference_free_pool is not states:
                alternative = _choose_from(preference_free_pool)
                if alternative.account is not None and alternative.account.account_id != initial_preferred.account_id:
                    overload_reroute = alternative
                    overload_reroute_pool = preference_free_pool
        if initial_preferred is not None and overload_reroute is None:
            initial_result = select_account(
                [initial_preferred],
                prefer_earlier_reset=prefer_earlier_reset_accounts,
                prefer_earlier_reset_window=prefer_earlier_reset_window,
                routing_strategy=routing_strategy,
                # A seed preference may be declined in favour of a healthier
                # sibling, so the fallback stays off for it. A hard owner pool
                # has no sibling: declining the seed there declines the only
                # account that can serve the thread.
                allow_backoff_fallback=hard_owner_pool,
                hard_owner_pool=hard_owner_pool,
                relative_availability_power=relative_availability_power,
                relative_availability_top_k=relative_availability_top_k,
                traffic_class=traffic_class,
                ignore_standard_quota=ignore_standard_quota,
                routing_costs=routing_costs_by_account_id,
            )
            if initial_result.account is not None:
                # Persist only the new thread row. The process mapping supplied
                # the preference but is deliberately outside this mutation.
                return finish_selection(
                    initial_result,
                    persist_account_id=initial_preferred.account_id,
                )

    if routing_strategy != "weekly_first" and existing:
        pinned = next((state for state in states if state.account_id == existing), None)
        if pinned is not None:
            # Retaining the pinned owner persists only to advance
            # ``updated_at`` on TTL-based kinds. When this request's lookup
            # already observed the row inside the repository's refresh-skip
            # window, the persist site may skip that write after revalidating
            # the observed deadline against the clock: concurrent requests on
            # a hot session otherwise serialize on the same row's upsert
            # lock. Rebinds and deletes never carry the deadline and always
            # write immediately.
            pinned_refresh_account_id = pinned.account_id if sticky_max_age_seconds is not None else None
            pinned_refresh_skip_deadline = (
                sticky_refresh_skip_deadline if pinned_refresh_account_id is not None else None
            )
            # Proactively rebind session affinity for any sticky kind
            # once the pinned account is already above the configured
            # budget threshold. That preserves continuity below the
            # threshold while avoiding obvious short-window failures once
            # the session is skating on the edge of exhaustion.
            now = clock.time()
            budget_pressured = (
                sticky_kind
                in (
                    StickySessionKind.PROMPT_CACHE,
                    StickySessionKind.STICKY_THREAD,
                    StickySessionKind.CODEX_SESSION,
                )
                and routing_strategy not in ("sequential_drain", "reset_drain", "single_account")
                and pinned.status != AccountStatus.RATE_LIMITED
                and _state_above_sticky_budget_threshold(
                    pinned,
                    budget_threshold_pct,
                    secondary_budget_threshold_pct,
                )
            )
            rate_limit_far_away = (
                sticky_kind == StickySessionKind.PROMPT_CACHE
                and pinned.status == AccountStatus.RATE_LIMITED
                and pinned.reset_at is not None
                and pinned.reset_at - now >= 600  # 10 minutes
            )

            burn_first_reallocate = pinned.routing_policy != ROUTING_POLICY_BURN_FIRST
            if burn_first_reallocate:
                burn_first_candidates = [state for state in states if state.routing_policy == ROUTING_POLICY_BURN_FIRST]
                if burn_first_candidates:
                    burn_first = select_account(
                        burn_first_candidates,
                        prefer_earlier_reset=prefer_earlier_reset_accounts,
                        routing_strategy=routing_strategy,
                        allow_backoff_fallback=False,
                        deterministic_probe=True,
                        relative_availability_power=relative_availability_power,
                        relative_availability_top_k=relative_availability_top_k,
                        traffic_class=traffic_class,
                        ignore_standard_quota=ignore_standard_quota,
                    )
                    burn_first_reallocate = burn_first.account is not None

            # Isolation stage of the overload backoff: the pinned owner is a
            # *soft* mapping (hard continuity owners never reach this path)
            # and every request re-entering it is a fresh admission upstream
            # keeps rejecting, so release it while the strategy can still pick
            # an overload-free sibling. Soft backoff levels below isolation
            # keep the owner, so a short burst never churns warm sessions.
            if (
                sticky_kind
                in (
                    StickySessionKind.PROMPT_CACHE,
                    StickySessionKind.STICKY_THREAD,
                    StickySessionKind.CODEX_SESSION,
                )
                # Retention is only ever applied to an owner that can come
                # back. A PAUSED/DEACTIVATED owner is not "isolated, will
                # recover" -- it is gone, and it must fall through to the
                # unchanged rebind path below so the mapping is released on
                # this turn rather than held for the isolation window.
                and not pinned.blocks_routing
                and pinned.status in _RECOVERABLE_STATUSES
            ):
                overload_reroute_pool = sticky_owner_isolation_reroute_pool(
                    states,
                    overload_backoff_runtime,
                    owner_account_id=pinned.account_id,
                    now=now,
                )

            if overload_reroute_pool is not None:
                # A budget-pressured owner's replacement honors the same
                # secondary-budget filter the budget reallocation applies, so
                # the substitute is not an equally pressured sibling that the
                # next turn would reallocate again.
                if budget_pressured:
                    apply_sticky_secondary_budget_threshold = True
                # The release is request-local, so this pick is repeated on
                # every turn of the thread while isolation holds. A plain
                # weighted draw would answer differently each time and rotate
                # the conversation across the siblings -- more churn than the
                # single rebind this change replaces -- so the pick is seeded
                # by the thread instead.
                #
                # The seed is spent *inside* the selector, among the accounts
                # it would otherwise draw from, rather than picking a
                # substitute here and asking the selector to ratify it: every
                # gate the selector applies is pool-relative (it accepts an
                # over-budget account only when no safe one is visible, a
                # draining one only when nothing healthier is, a ``preserve``
                # one only when no ``normal`` one is), and validating a single
                # candidate hides all of them.
                candidate = _choose_from(
                    overload_reroute_pool,
                    selection_seed=isolation_substitute_seed(
                        sticky_key=sticky_key,
                        owner_account_id=pinned.account_id,
                    ),
                )
                if candidate.account is not None and candidate.account.account_id != pinned.account_id:
                    overload_reroute = candidate
                    overload_reroute_request_local = not caller_requested_reallocation
                    # Account identifiers are deliberately omitted: this path
                    # has no privacy flag and private realtime diagnostics
                    # must not expose them. The isolation-engaged warning
                    # already names the account under the redaction policy.
                    #
                    # ``mapping=retained`` is the attributable marker for the
                    # accounts-per-conversation factor: it says this turn went
                    # to a sibling *without* adding an owner to the thread.
                    if retention_may_write or not overload_reroute_request_local:
                        isolation_release = (
                            "retained" if overload_reroute_request_local else "rebound",
                            len(overload_reroute_pool),
                        )
                else:
                    overload_reroute_pool = None

            if overload_reroute is not None:
                # Skips the pinned-owner return and the rate-limit grace
                # retry below; the mutation block honors
                # ``overload_reroute_request_local`` and keeps the mapping.
                reallocate_sticky = True
            elif not ((budget_pressured or rate_limit_far_away) and burn_first_reallocate):
                pinned_result = select_account(
                    [pinned],
                    prefer_earlier_reset=prefer_earlier_reset_accounts,
                    prefer_earlier_reset_window=prefer_earlier_reset_window,
                    routing_strategy=routing_strategy,
                    # Retaining a *soft* pinned owner is a locality preference
                    # that may be declined so a sibling serves the turn. When
                    # the owner is a hard continuity owner there is no sibling
                    # to decline to, so its own transient backoff would fail
                    # the turn outright.
                    allow_backoff_fallback=hard_owner_pool,
                    hard_owner_pool=hard_owner_pool,
                    relative_availability_power=relative_availability_power,
                    relative_availability_top_k=relative_availability_top_k,
                    traffic_class=traffic_class,
                    ignore_standard_quota=ignore_standard_quota,
                    routing_costs=routing_costs_by_account_id,
                )
                if pinned_result.account is not None:
                    return finish_selection(
                        pinned_result,
                        persist_account_id=pinned_refresh_account_id,
                        refresh_skip_deadline=pinned_refresh_skip_deadline,
                    )
            else:
                # Reallocate only when a burn-first target exists and can
                # currently be selected, avoiding sticky churn to
                # ineligible targets.
                # Before reallocating, check whether the pool has a
                # meaningfully better candidate.  When every account
                # is above the budget threshold, reallocating just
                # wastes DB writes and destroys prompt-cache locality
                # (thrashing).
                if budget_pressured:
                    apply_sticky_secondary_budget_threshold = True
                    pool_best = _select_account_preferring_budget_safe(
                        states,
                        hard_owner_pool=hard_owner_pool,
                        prefer_earlier_reset=prefer_earlier_reset_accounts,
                        prefer_earlier_reset_window=prefer_earlier_reset_window,
                        routing_strategy=routing_strategy,
                        relative_availability_power=relative_availability_power,
                        relative_availability_top_k=relative_availability_top_k,
                        deterministic_probe=True,
                        budget_threshold_pct=budget_threshold_pct,
                        secondary_budget_threshold_pct=secondary_budget_threshold_pct,
                        apply_secondary_budget_threshold=True,
                        traffic_class=traffic_class,
                        ignore_standard_quota=ignore_standard_quota,
                        routing_costs_by_account_id=routing_costs_by_account_id,
                        allow_usage_exhaustion_error=allow_usage_exhaustion_error,
                        usage_exhaustion_states=usage_exhaustion_states,
                        now=now,
                    )
                    pool_also_exhausted = pool_best.account is not None and (
                        pool_best.account.account_id == pinned.account_id
                        or _state_above_sticky_budget_threshold(
                            pool_best.account,
                            budget_threshold_pct,
                            secondary_budget_threshold_pct,
                        )
                    )
                    if pool_also_exhausted:
                        pinned_result = select_account(
                            [pinned],
                            prefer_earlier_reset=prefer_earlier_reset_accounts,
                            prefer_earlier_reset_window=prefer_earlier_reset_window,
                            routing_strategy=routing_strategy,
                            allow_backoff_fallback=hard_owner_pool,
                            hard_owner_pool=hard_owner_pool,
                            relative_availability_power=relative_availability_power,
                            relative_availability_top_k=relative_availability_top_k,
                            traffic_class=traffic_class,
                            ignore_standard_quota=ignore_standard_quota,
                            routing_costs=routing_costs_by_account_id,
                        )
                        if pinned_result.account is not None:
                            return finish_selection(
                                pinned_result,
                                persist_account_id=pinned_refresh_account_id,
                                refresh_skip_deadline=pinned_refresh_skip_deadline,
                            )
                reallocate_sticky = True
            # Grace period: if the pinned account is rate-limited with a
            # known reset time within a short window, retry selection
            # with a small time advance to preserve prompt cache.
            # A shallow copy is used so the time-advanced selection does
            # not mutate the original state (which is later synced to DB
            # by _sync_state for all accounts).
            if not pinned_grace_blocked and not reallocate_sticky and pinned.status == AccountStatus.RATE_LIMITED:
                grace_copy = replace(pinned)
                grace_result = select_account(
                    [grace_copy],
                    now=clock.time() + _STICKY_GRACE_PERIOD_SECONDS,
                    prefer_earlier_reset=prefer_earlier_reset_accounts,
                    prefer_earlier_reset_window=prefer_earlier_reset_window,
                    routing_strategy=routing_strategy,
                    allow_backoff_fallback=False,
                    relative_availability_power=relative_availability_power,
                    relative_availability_top_k=relative_availability_top_k,
                    traffic_class=traffic_class,
                    ignore_standard_quota=ignore_standard_quota,
                    routing_costs=routing_costs_by_account_id,
                )
                if grace_result.account is not None:
                    return finish_selection(
                        grace_result,
                        persist_account_id=pinned_refresh_account_id,
                        refresh_skip_deadline=pinned_refresh_skip_deadline,
                    )
            if overload_reroute_request_local:
                # Overload isolation is a property of the *account*, not of
                # the thread, and it lifts. Deleting or rebinding the mapping
                # here is what made one conversation accumulate a new account
                # per isolation episode; preserving it costs nothing in
                # availability because the turn is already being served by
                # the substitute.
                persist_fallback = False
                # Preserving must not mean going silent. A TTL-based kind
                # (PROMPT_CACHE) expires on ``updated_at``, and the default
                # affinity TTL and the default isolation window are both 1800
                # seconds -- so suppressing every write would let the retained
                # row die *before* isolation lifts, and the next turn would
                # persist the substitute as a brand-new owner. That is the
                # accumulation this change exists to remove, arriving through
                # the back door. Rewrite the same owner instead: the row stays
                # on the warm account and its freshness tracks the thread.
                if sticky_max_age_seconds is not None and retention_may_write:
                    pending_mutation = _StickyMutation(
                        account_id=pinned.account_id,
                        refresh_skip_deadline=sticky_refresh_skip_deadline,
                    )
            elif reallocate_sticky:
                pending_mutation = _StickyMutation(account_id=None)
            elif pinned.blocks_routing or pinned.status not in _RECOVERABLE_STATUSES:
                # Permanently down (PAUSED/DEACTIVATED or routing-blocked REAUTH_REQUIRED)
                # — let the fallback be persisted to rebind the mapping.
                pass
            elif sticky_max_age_seconds is not None:
                # TTL-based kind (PROMPT_CACHE): preserve the original
                # mapping so the next request returns to the warm-cache
                # account once it recovers.  The TTL will naturally
                # expire the mapping if recovery takes too long.
                persist_fallback = False
            # else: durable kind without TTL (CODEX_SESSION) — persist
            # fallback so the session sticks to one account during
            # the outage instead of bouncing across random fallbacks.
        else:
            if not preserve_existing_mapping_on_fallback:
                pending_mutation = _StickyMutation(account_id=None)

    # Reaching here means a NEW account is being chosen for this key (no
    # owner, an unusable owner, or a reallocation): a fresh upstream
    # admission, not warm-session reuse. Prefer accounts upstream is not
    # currently rejecting as overloaded; fall back to the full pool when the
    # strategy rejects every overload-free candidate. The pinned-owner paths
    # above never consult the overload window, so an established owner keeps
    # serving its session even while backed off.
    # The owner is isolated *and* absent from selection -- a concurrency cap or
    # this request's exclusion list removed it before selection ran, so the
    # isolation branch above never saw a ``pinned`` state for it. Everything
    # that branch does for a retained owner has to happen here too.
    owner_isolated_off_pool = (
        preserve_existing_mapping_on_fallback
        # ...for request-local pressure only. A mapping kept because the
        # conversation's owner is ambiguous may be outside this request's
        # routable or security scope, and refreshing it would pin the thread
        # to an account that cannot serve it, turn after turn.
        and preserve_reason_request_local
        and isinstance(existing, str)
        and not persist_fallback
        and not reallocate_sticky
        and overload_backoff_runtime is not None
        and overload_isolation_active(overload_backoff_runtime.get(existing), clock.time())
    )
    if owner_isolated_off_pool and isinstance(existing, str):
        existing_owner_state = next(
            (state for state in usage_exhaustion_state_list if state.account_id == existing),
            None,
        )
        if (
            sticky_kind
            in (
                StickySessionKind.PROMPT_CACHE,
                StickySessionKind.STICKY_THREAD,
                StickySessionKind.CODEX_SESSION,
            )
            and existing_owner_state is not None
            and routing_strategy not in ("sequential_drain", "reset_drain", "single_account")
            # Unlike the pinned branch, no RATE_LIMITED carve-out. There the
            # exclusion exists because a rate-limited owner takes the separate
            # grace-retry path instead of budget reallocation; here the owner
            # never reached selection at all, so skipping the filter would just
            # hand its replacement to a sibling the budget rule excludes.
            and _state_above_sticky_budget_threshold(
                existing_owner_state,
                budget_threshold_pct,
                secondary_budget_threshold_pct,
            )
        ):
            apply_sticky_secondary_budget_threshold = True
    fallback_candidates = states
    if overload_reroute is not None and overload_reroute_pool is not None:
        fallback_candidates = overload_reroute_pool
        chosen = overload_reroute
    else:
        if overload_backoff_runtime is not None:
            fallback_candidates = filter_overload_backoff_candidates(states, overload_backoff_runtime, now=clock.time())
        chosen = _choose_from(fallback_candidates)
        if chosen.account is None and fallback_candidates is not states:
            fallback_candidates = states
            chosen = _choose_from(states)
        # When an *isolated* owner's mapping is being kept while it sits out
        # this turn -- cap-filtered or excluded by this request's retry loop,
        # so it never reached ``selection_states`` and the isolation branch
        # above could not see a ``pinned`` state -- the substitute is re-picked
        # on every turn just as it is there, so it gets the same thread-seeded
        # pick. The seed is spent inside the selector, so the pool-relative
        # gates all hold.
        #
        # Only for isolation. Ordinary cap or retry spillover is a one-turn
        # detour on a healthy pool, and seeding it would trade that pool's
        # load-proportional draw (and its recovery probes) for stability
        # nothing is asking for.
        if owner_isolated_off_pool and isinstance(existing, str) and chosen.account is not None:
            seeded = _choose_from(
                fallback_candidates,
                selection_seed=isolation_substitute_seed(sticky_key=sticky_key, owner_account_id=existing),
            )
            if seeded.account is not None:
                chosen = seeded
            serving = chosen.account
            if serving is not None and serving.account_id != existing:
                # This is an isolation release too -- the owner is isolated and
                # a sibling is serving its turn -- so it belongs in the same
                # counter. Leaving it to the generic spillover line would
                # undercount exactly the releases this change is measured by.
                # Account identifiers stay out, as on the branch above.
                isolation_release = ("retained", len(fallback_candidates))
    if (
        isinstance(existing, str)
        and chosen.account is not None
        and chosen.account.account_id != existing
        # The reroute branch already logged its own outcome, retained or not.
        and overload_reroute is None
        # ...as did the off-pool retention path. And a mapping that is being
        # *kept* for any reason -- including an ambiguous owner, which is
        # preserved but deliberately neither refreshed nor counted -- is not a
        # rebind, whatever account served this turn.
        and not owner_isolated_off_pool
        and persist_fallback
        and overload_backoff_runtime is not None
        and overload_isolation_active(overload_backoff_runtime.get(existing), clock.time())
    ):
        # An isolated owner whose mapping is being rebound rather than kept:
        # past recovering, dropped before selection ran (``_selectable_accounts``
        # removes paused and deactivated accounts), or outside this request's
        # scope. Still an isolation release, and the counter must carry both
        # halves of what isolation does to a conversation or it reports only the
        # reversible one.
        #
        # Emitted here, where the replacement is known: the request may instead
        # have failed, or kept its owner, and a release that did not happen must
        # not be counted. Account identifiers stay out, as on the retained line.
        isolation_release = ("rebound", len(fallback_candidates))
    if pending_mutation is None and sticky_max_age_seconds is not None and owner_isolated_off_pool:
        # The owner is isolated and its mapping is being kept, but it never
        # reached ``selection_states`` -- a cap or this request's exclusion
        # list removed it -- so the retention branch above could not see a
        # ``pinned`` state and scheduled no write. Preserving must not mean
        # going silent on a TTL-based kind: the default affinity TTL and the
        # default isolation window are both 1800 seconds, so a retained row
        # left unwritten expires *during* the episode and the next turn
        # persists the substitute as a brand-new owner -- the accumulation
        # this change removes, arriving through the back door.
        #
        # Scoped to isolation on purpose. When an owner is merely rate-limited
        # the TTL expiring *is* the intended escape, and refreshing it would
        # hold a conversation on an account that may never come back.
        pending_mutation = _StickyMutation(
            account_id=existing,
            refresh_skip_deadline=sticky_refresh_skip_deadline,
        )
    chosen_pool = fallback_candidates if fallback_candidates is not states else None
    if persist_fallback and chosen.account is not None and chosen.account.account_id in account_map:
        return finish_selection(chosen, persist_account_id=chosen.account.account_id, effective_states=chosen_pool)
    if preserve_existing_mapping_on_fallback and chosen.account is not None and existing is not None:
        # Spillover is deliberately request-local. The alternate may create
        # its own hard response/file/bridge owner, but local cap pressure
        # alone never turns this soft mapping into a distributed commit.
        logger.info(
            "internal_soft_affinity_spillover old_account_id=%s new_account_id=%s sticky_kind=%s",
            "<redacted>" if redact_sensitive_details else existing,
            "<redacted>" if redact_sensitive_details else chosen.account.account_id,
            sticky_kind.value,
        )
    return finish_selection(chosen, effective_states=chosen_pool)


def _sticky_refresh_write_skippable(
    mutation: _StickyMutation,
    *,
    initialize_seed_key: str | None,
) -> bool:
    """Whether this mutation's write may be omitted at persist time.

    True only for a pure same-owner freshness rewrite whose observed skip
    deadline still holds now, at the moment the statement would otherwise be
    issued — admission and account-state persistence sit between selection
    and this point, so the deadline computed at lookup time must be
    revalidated to keep the mapping's effective expiry within the documented
    skip-window bound. Deletes and seed-initializing writes are never
    skippable.
    """
    if mutation.account_id is None or initialize_seed_key is not None:
        return False
    deadline = mutation.refresh_skip_deadline
    return isinstance(deadline, datetime) and utcnow() <= deadline


async def _persist_sticky_mutation(
    *,
    sticky_repo: StickySessionsRepository,
    sticky_key: str,
    sticky_kind: StickySessionKind,
    mutation: _StickyMutation,
    initialize_seed_key: str | None = None,
    initialize_seed_kind: StickySessionKind | None = None,
) -> None:
    if mutation.account_id is None:
        await sticky_repo.delete(sticky_key, kind=sticky_kind)
        return
    if initialize_seed_key is not None:
        if initialize_seed_kind is None:
            raise ValueError("initialize_seed_kind is required when initialize_seed_key is provided")
        # Current Codex sends thread-id on the first root request, so a fresh
        # process has no older bare-session request available to create its
        # default. Initialize it exactly once from the first admitted thread.
        # insert-if-absent is essential: failover or a later child may move its
        # own bounded row but can never rewrite the process/sibling default.
        # The repository operation is intentionally atomic; splitting it into
        # the public insert/upsert methods would commit a process default even
        # when persistence of the initiating thread fails.
        await sticky_repo.upsert_with_seed_if_absent(
            sticky_key,
            mutation.account_id,
            kind=sticky_kind,
            seed_key=initialize_seed_key,
            seed_kind=initialize_seed_kind,
        )
        return
    await sticky_repo.upsert(sticky_key, mutation.account_id, kind=sticky_kind)


_filter_states_for_account_caps = filter_states_for_account_caps


def _filter_states_for_usage_limit_and_account_caps(
    states: Iterable[AccountState],
    *,
    lease_kind: AccountLeaseKind | None,
    caps: AccountConcurrencyCaps,
    stream_reserve_slots: int = 0,
    traffic_class: TrafficClass = TRAFFIC_CLASS_FOREGROUND,
    pool: RoutingPoolEvaluation | None = None,
    now: float,
) -> tuple[list[AccountState], bool]:
    evaluation = pool if pool is not None else evaluate_routing_pool(states, traffic_class=traffic_class, now=now)
    admitted = _filter_states_for_account_caps(
        evaluation.all_states,
        lease_kind=lease_kind,
        caps=caps,
        stream_reserve_slots=stream_reserve_slots,
    )
    admitted_ids = {state.account_id for state in admitted}
    if evaluation.capacity_candidates and not any(
        state.account_id in admitted_ids for state in evaluation.capacity_candidates
    ):
        return [], True
    excluded_ids = {state.account_id for state in evaluation.routable_candidates} - admitted_ids
    # A local cooldown can expire between the capacity snapshot and the sticky
    # draw. Keep the other ineligible states as evidence for fallback and errors.
    excluded_ids.update(
        state.account_id
        for state in evaluation.all_states
        if state.account_id not in admitted_ids
        and state.status in (AccountStatus.ACTIVE, AccountStatus.REAUTH_REQUIRED)
        and state.cooldown_until is not None
        and not state.usage_limit_state.blocks_account_use
        and not _known_expired_reauth(state, max(now, state.cooldown_until))
    )
    return [state for state in evaluation.all_states if state.account_id not in excluded_ids], False


def _probing_result_requires_recovery_reservation(
    states: Collection[AccountState],
    result_account: AccountState | None,
    *,
    routing_strategy: str,
    traffic_class: TrafficClass,
    now: float,
) -> bool:
    if routing_strategy in ("sequential_drain", "reset_drain", "single_account", "weekly_first"):
        return False
    if result_account is None or result_account.health_tier != HEALTH_TIER_PROBING:
        return False
    return _pool_has_available_healthy_account_without_backoff(states, traffic_class=traffic_class, now=now)


def _filter_recovery_probe_candidates(
    states: list[AccountState],
    *,
    traffic_class: TrafficClass,
    now: float,
) -> list[AccountState]:
    if not _pool_has_available_healthy_account_without_backoff(states, traffic_class=traffic_class, now=now):
        return states
    return [state for state in states if state.health_tier != HEALTH_TIER_PROBING]


def _pool_has_available_healthy_account_without_backoff(
    states: Iterable[AccountState],
    *,
    traffic_class: TrafficClass,
    now: float,
) -> bool:
    return _pool_has_available_account_without_backoff(
        (state for state in states if state.health_tier == HEALTH_TIER_HEALTHY),
        traffic_class=traffic_class,
        now=now,
    )


def _pool_has_available_account_without_backoff(
    states: Iterable[AccountState],
    *,
    traffic_class: TrafficClass,
    now: float,
) -> bool:
    """Return whether the complete pool passes non-cap routing eligibility."""
    # ``select_account`` normalizes expired quota/cooldown fields in place;
    # classify on copies so cap-error reporting cannot mutate the real
    # selection snapshot before sticky persistence. Keep the pool intact:
    # opportunistic admission compares candidates with one another.
    return bool(evaluate_routing_pool(states, now=now, traffic_class=traffic_class).normal_candidates)


def _account_cap_error_code(lease_kind: AccountLeaseKind | None) -> str | None:
    if lease_kind == "response_create":
        return "account_response_create_cap"
    if lease_kind == "stream":
        return "account_stream_cap"
    return None


def _account_cap_error_message(lease_kind: AccountLeaseKind | None, caps: AccountConcurrencyCaps) -> str:
    if lease_kind == "response_create":
        cap = caps.response_create_limit
        if caps.replica_count > 1 and caps.configured_response_create_limit is not None:
            return (
                f"Account response-create capacity is exhausted; this replica's share is {cap} "
                f"of the per-account limit {caps.configured_response_create_limit} "
                f"across {caps.replica_count} replicas"
            )
        return f"Account response-create capacity is exhausted; per-account limit is {cap}"
    if lease_kind == "stream":
        cap = caps.stream_limit
        if caps.replica_count > 1 and caps.configured_stream_limit is not None:
            return (
                f"Account stream capacity is exhausted; this replica's share is {cap} "
                f"of the per-account limit {caps.configured_stream_limit} "
                f"across {caps.replica_count} replicas. "
                "Increase the dashboard stream limit or wait for active streams to finish."
            )
        return (
            f"Account stream capacity is exhausted; per-account limit is {cap}. "
            "Increase the dashboard stream limit or wait for active streams to finish."
        )
    return "Account capacity is exhausted"


def _state_above_budget_threshold(state: AccountState, budget_threshold_pct: float) -> bool:
    used_percent = state.priority_used_percent if state.priority_used_percent is not None else state.used_percent
    return used_percent is not None and used_percent > budget_threshold_pct


def _state_above_sticky_budget_threshold(
    state: AccountState,
    budget_threshold_pct: float,
    secondary_budget_threshold_pct: float | None = None,
) -> bool:
    secondary_threshold = (
        budget_threshold_pct if secondary_budget_threshold_pct is None else secondary_budget_threshold_pct
    )
    used_percent = state.priority_used_percent if state.priority_used_percent is not None else state.used_percent
    if state.limit_scoped_usage and state.priority_secondary_used_percent is None:
        secondary_used_percent = used_percent
    else:
        secondary_used_percent = (
            state.priority_secondary_used_percent
            if state.priority_secondary_used_percent is not None
            else state.secondary_used_percent
        )
    return (used_percent is not None and used_percent > budget_threshold_pct) or (
        secondary_used_percent is not None and secondary_used_percent > secondary_threshold
    )


def _select_account_preferring_budget_safe(
    states: Iterable[AccountState],
    *,
    prefer_earlier_reset: bool,
    prefer_earlier_reset_window: ResetPreferenceWindow = "secondary",
    routing_strategy: RoutingStrategy,
    relative_availability_power: float = 2.0,
    relative_availability_top_k: int = 5,
    budget_threshold_pct: float,
    secondary_budget_threshold_pct: float = 100.0,
    apply_secondary_budget_threshold: bool = False,
    allow_backoff_fallback: bool = True,
    hard_owner_pool: bool = False,
    deterministic_probe: bool = False,
    traffic_class: TrafficClass = TRAFFIC_CLASS_FOREGROUND,
    ignore_standard_quota: bool = False,
    routing_costs_by_account_id: RoutingCostsByAccount | None = None,
    allow_usage_exhaustion_error: bool = True,
    usage_exhaustion_states: Iterable[AccountState] | None = None,
    selection_seed: str | None = None,
    allow_usage_draining_burn_first: bool = False,
    now: float | None = None,
    redact_sensitive_details: bool = False,
) -> SelectionResult:
    all_states = list(states)
    usage_limit_blocked = [state for state in all_states if state.usage_limit_state.blocks_account_use]
    state_list = [state for state in all_states if not state.usage_limit_state.blocks_account_use]
    if routing_strategy == "weekly_first":
        return select_account(
            all_states,
            now=now,
            routing_strategy=routing_strategy,
            traffic_class=traffic_class,
            ignore_standard_quota=ignore_standard_quota,
            allow_backoff_fallback=allow_backoff_fallback,
            hard_owner_pool=hard_owner_pool,
            allow_usage_exhaustion_error=allow_usage_exhaustion_error,
            usage_exhaustion_states=usage_exhaustion_states,
        )
    # Classify before the recovery prepass: select_account resets error_count and
    # last_error_at on the shared states once the error backoff expires, which
    # would erase the error evidence evaluate_health_tier still counts as drain.
    # ``now`` is the caller's clock reading; the exception is skipped without it.
    usage_draining_burn_first: list[AccountState] = []
    if (
        allow_usage_draining_burn_first
        and now is not None
        and routing_strategy not in ("sequential_drain", "reset_drain", "single_account")
    ):
        usage_draining_burn_first = [
            state for state in state_list if _is_usage_only_draining_burn_first(state, now=now)
        ]
    if (
        state_list
        and selection_seed is None
        and routing_strategy not in ("sequential_drain", "reset_drain", "single_account")
    ):
        # This pass must precede budget-safe and routing-policy shortcuts below;
        # otherwise a healthy preferred account can starve PROBING indefinitely.
        #
        # A seeded caller is exempt. The due probe is whichever probing account
        # went quiet longest, so admitting one advances its clock and hands the
        # next turn to a different sibling -- the rotation the seed exists to
        # prevent. Probes ride on unbound traffic and on every other thread
        # instead, so nothing here starves them; only the handful of
        # conversations being held warm through an isolation window stop
        # carrying them.
        recovery_probe = select_account(
            [*state_list, *usage_limit_blocked],
            prefer_earlier_reset=prefer_earlier_reset,
            prefer_earlier_reset_window=prefer_earlier_reset_window,
            routing_strategy=routing_strategy,
            allow_backoff_fallback=allow_backoff_fallback,
            hard_owner_pool=hard_owner_pool,
            deterministic_probe=deterministic_probe,
            recovery_probe_only=True,
            relative_availability_power=relative_availability_power,
            relative_availability_top_k=relative_availability_top_k,
            traffic_class=traffic_class,
            ignore_standard_quota=ignore_standard_quota,
            routing_costs=routing_costs_by_account_id,
            allow_usage_exhaustion_error=False,
        )
        if recovery_probe.account is not None:
            return recovery_probe
    if usage_draining_burn_first:
        healthy_fallbacks = [state for state in state_list if state.health_tier == HEALTH_TIER_HEALTHY]
        # Deterministic proof that a healthy fallback is selectable; it
        # runs on clones and must not consume or log a weighted winner.
        fallback = select_account(
            (replace(state) for state in healthy_fallbacks),
            now=now,
            routing_strategy="single_account",
            allow_backoff_fallback=False,
            traffic_class=traffic_class,
            ignore_standard_quota=ignore_standard_quota,
            allow_usage_exhaustion_error=allow_usage_exhaustion_error,
            usage_exhaustion_states=usage_exhaustion_states,
        )
        if fallback.account is None:
            _log_usage_drain_outcome(
                "no_fallback",
                None,
                usage_draining_burn_first,
                healthy_fallbacks,
                redact_sensitive_details=redact_sensitive_details,
            )
        else:
            selection_state_by_id = {
                state.account_id: state for state in (*usage_draining_burn_first, *healthy_fallbacks)
            }
            # Tier is normalized only inside this comparison pool; the
            # original state of the single winner is what gets returned.
            selection_context = [
                *(replace(state, health_tier=HEALTH_TIER_HEALTHY) for state in usage_draining_burn_first),
                *(replace(state) for state in healthy_fallbacks),
            ]
            burn_first = select_account(
                selection_context,
                now=now,
                prefer_earlier_reset=prefer_earlier_reset,
                prefer_earlier_reset_window=prefer_earlier_reset_window,
                routing_strategy=routing_strategy,
                allow_backoff_fallback=False,
                deterministic_probe=deterministic_probe,
                relative_availability_power=relative_availability_power,
                relative_availability_top_k=relative_availability_top_k,
                traffic_class=traffic_class,
                ignore_standard_quota=ignore_standard_quota,
                routing_costs=routing_costs_by_account_id,
                allow_usage_exhaustion_error=allow_usage_exhaustion_error,
                usage_exhaustion_states=usage_exhaustion_states,
                selection_seed=selection_seed,
            )
            selected_state = (
                selection_state_by_id.get(burn_first.account.account_id) if burn_first.account is not None else None
            )
            if selected_state is None:
                outcome = "no_selection"
            elif any(state.account_id == selected_state.account_id for state in usage_draining_burn_first):
                outcome = "selected_burn_first"
            else:
                outcome = "selected_healthy"
            _log_usage_drain_outcome(
                outcome,
                selected_state,
                usage_draining_burn_first,
                healthy_fallbacks,
                redact_sensitive_details=redact_sensitive_details,
            )
            if selected_state is not None:
                return SelectionResult(selected_state, burn_first.error_message)
    state_budget_threshold = (
        (
            lambda state: _state_above_sticky_budget_threshold(
                state,
                budget_threshold_pct,
                secondary_budget_threshold_pct,
            )
        )
        if apply_secondary_budget_threshold
        else (lambda state: _state_above_budget_threshold(state, budget_threshold_pct))
    )
    if routing_strategy in ("sequential_drain", "reset_drain", "single_account"):
        budget_safe_states = [
            state
            for state in state_list
            if state.routing_policy != ROUTING_POLICY_PRESERVE and not state_budget_threshold(state)
        ]
        return select_account(
            [*(budget_safe_states or state_list), *usage_limit_blocked],
            prefer_earlier_reset=prefer_earlier_reset,
            prefer_earlier_reset_window=prefer_earlier_reset_window,
            routing_strategy=routing_strategy,
            allow_backoff_fallback=allow_backoff_fallback,
            hard_owner_pool=hard_owner_pool,
            deterministic_probe=deterministic_probe,
            relative_availability_power=relative_availability_power,
            relative_availability_top_k=relative_availability_top_k,
            traffic_class=traffic_class,
            ignore_standard_quota=ignore_standard_quota,
            routing_costs=routing_costs_by_account_id,
            allow_usage_exhaustion_error=allow_usage_exhaustion_error,
            usage_exhaustion_states=usage_exhaustion_states,
            selection_seed=selection_seed,
        )

    best_health_states = _best_health_tier_states(state_list)
    burn_first_states = [state for state in best_health_states if state.routing_policy == ROUTING_POLICY_BURN_FIRST]
    if burn_first_states:
        burn_first = select_account(
            burn_first_states,
            prefer_earlier_reset=prefer_earlier_reset,
            prefer_earlier_reset_window=prefer_earlier_reset_window,
            routing_strategy=routing_strategy,
            allow_backoff_fallback=False,
            deterministic_probe=deterministic_probe,
            relative_availability_power=relative_availability_power,
            relative_availability_top_k=relative_availability_top_k,
            traffic_class=traffic_class,
            ignore_standard_quota=ignore_standard_quota,
            routing_costs=routing_costs_by_account_id,
            allow_usage_exhaustion_error=allow_usage_exhaustion_error,
            usage_exhaustion_states=usage_exhaustion_states,
            selection_seed=selection_seed,
        )
        if burn_first.account is not None:
            return burn_first

    preferred_states = [
        state
        for state in state_list
        if state.routing_policy != ROUTING_POLICY_PRESERVE and not state_budget_threshold(state)
    ]
    if preferred_states:
        # A narrowed pool falls through below; only a terminal selection needs
        # policy-blocked accounts as error evidence.
        selection_pool = (
            preferred_states if len(preferred_states) != len(state_list) else [*state_list, *usage_limit_blocked]
        )
        preferred = select_account(
            selection_pool,
            prefer_earlier_reset=prefer_earlier_reset,
            prefer_earlier_reset_window=prefer_earlier_reset_window,
            routing_strategy=routing_strategy,
            allow_backoff_fallback=allow_backoff_fallback,
            hard_owner_pool=hard_owner_pool,
            deterministic_probe=deterministic_probe,
            relative_availability_power=relative_availability_power,
            relative_availability_top_k=relative_availability_top_k,
            traffic_class=traffic_class,
            ignore_standard_quota=ignore_standard_quota,
            routing_costs=routing_costs_by_account_id,
            allow_usage_exhaustion_error=allow_usage_exhaustion_error,
            usage_exhaustion_states=usage_exhaustion_states,
            selection_seed=selection_seed,
        )
        if preferred.account is not None:
            return preferred
        if len(preferred_states) == len(state_list):
            return preferred
    if routing_strategy == "usage_weighted" and state_list:
        return select_account(
            [*state_list, *usage_limit_blocked],
            prefer_earlier_reset=prefer_earlier_reset,
            prefer_earlier_reset_window=prefer_earlier_reset_window,
            routing_strategy=routing_strategy,
            allow_backoff_fallback=allow_backoff_fallback,
            hard_owner_pool=hard_owner_pool,
            deterministic_probe=deterministic_probe,
            usage_weighted_order="primary_first",
            traffic_class=traffic_class,
            ignore_standard_quota=ignore_standard_quota,
            routing_costs=routing_costs_by_account_id,
            allow_usage_exhaustion_error=allow_usage_exhaustion_error,
            usage_exhaustion_states=usage_exhaustion_states,
            selection_seed=selection_seed,
        )
    return select_account(
        [*state_list, *usage_limit_blocked],
        prefer_earlier_reset=prefer_earlier_reset,
        prefer_earlier_reset_window=prefer_earlier_reset_window,
        routing_strategy=routing_strategy,
        allow_backoff_fallback=allow_backoff_fallback,
        hard_owner_pool=hard_owner_pool,
        deterministic_probe=deterministic_probe,
        relative_availability_power=relative_availability_power,
        relative_availability_top_k=relative_availability_top_k,
        traffic_class=traffic_class,
        ignore_standard_quota=ignore_standard_quota,
        routing_costs=routing_costs_by_account_id,
        allow_usage_exhaustion_error=allow_usage_exhaustion_error,
        usage_exhaustion_states=usage_exhaustion_states,
        selection_seed=selection_seed,
    )


def _persisted_usage_percents(state: AccountState) -> tuple[float | None, float | None]:
    # Usage before runtime lease/in-flight pressure, which inflates the
    # effective values but does not feed the health tier.
    return (
        state.persisted_used_percent if state.persisted_used_percent is not None else state.used_percent,
        (
            state.persisted_secondary_used_percent
            if state.persisted_secondary_used_percent is not None
            else state.secondary_used_percent
        ),
    )


def _log_usage_drain_outcome(
    outcome: str,
    selected: AccountState | None,
    candidates: list[AccountState],
    healthy_fallbacks: list[AccountState],
    *,
    redact_sensitive_details: bool = False,
) -> None:
    primary, secondary = _persisted_usage_percents(selected if selected is not None else candidates[0])
    logger.info(
        "Usage-draining burn_first outcome=%s selected=%s candidates=%s fallbacks=%d primary=%s secondary=%s",
        outcome,
        ("<redacted>" if redact_sensitive_details else selected.account_id) if selected is not None else "-",
        "<redacted>" if redact_sensitive_details else ",".join(state.account_id for state in candidates),
        len(healthy_fallbacks),
        f"{primary:.1f}" if primary is not None else "-",
        f"{secondary:.1f}" if secondary is not None else "-",
    )


def _is_usage_only_draining_burn_first(
    state: AccountState,
    *,
    now: float,
) -> bool:
    used_percent, secondary_used_percent = _persisted_usage_percents(state)
    if (
        state.status != AccountStatus.ACTIVE
        or state.routing_policy != ROUTING_POLICY_BURN_FIRST
        or state.health_tier != HEALTH_TIER_DRAINING
        or (used_percent is not None and used_percent >= 100.0)
        or (secondary_used_percent is not None and secondary_used_percent >= 100.0)
    ):
        return False
    usage_only_state = replace(
        state,
        used_percent=used_percent,
        secondary_used_percent=secondary_used_percent,
        health_tier=HEALTH_TIER_HEALTHY,
        error_count=0,
        last_error_at=None,
    )
    error_only_state = replace(
        state,
        health_tier=HEALTH_TIER_HEALTHY,
        used_percent=None,
        secondary_used_percent=None,
    )
    return (
        evaluate_health_tier(usage_only_state, now=now) == HEALTH_TIER_DRAINING
        and evaluate_health_tier(error_only_state, now=now) == HEALTH_TIER_HEALTHY
    )


def _best_health_tier_states(states: list[AccountState]) -> list[AccountState]:
    healthy = [state for state in states if state.health_tier == HEALTH_TIER_HEALTHY]
    if healthy:
        return healthy
    probing = [state for state in states if state.health_tier == HEALTH_TIER_PROBING]
    if probing:
        return probing
    draining = [state for state in states if state.health_tier == HEALTH_TIER_DRAINING]
    return draining or states


def _clone_account(account: Account) -> Account:
    return clone_row(account)
