"""Scope routing inputs and prove Chat quota exhaustion before account selection."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace

from app.core.balancer import TRAFFIC_CLASS_FOREGROUND, SelectionResult, TrafficClass
from app.core.balancer.logic import pool_usage_exhaustion
from app.core.clock import Clock
from app.core.crypto import TokenEncryptor
from app.db.models import Account, AdditionalUsageHistory, StickySessionKind, UsageHistory
from app.modules.proxy._load_balancer.opportunistic_admission import StatesBuilder
from app.modules.proxy._load_balancer.sticky_selection import SelectionInputsProtocol
from app.modules.proxy._load_balancer.tunables import RoutingTunables
from app.modules.proxy._load_balancer.types import RuntimeState
from app.modules.proxy.affinity import _CodexSessionSource
from app.modules.proxy.repo_bundle import ProxyRepoFactory
from app.modules.proxy.sticky_repository import StickyOwnerLookup
from app.modules.quota_planner.logic import PlannerSettings

CONTINUITY_OWNER_UNAVAILABLE = "continuity_owner_unavailable"
CONTINUITY_OWNER_POLICY_CONFLICT = "continuity_owner_policy_conflict"


@dataclass(frozen=True, slots=True)
class SelectionInputs(SelectionInputsProtocol):
    accounts: list[Account]
    latest_primary: dict[str, UsageHistory | AdditionalUsageHistory]
    latest_secondary: dict[str, UsageHistory | AdditionalUsageHistory]
    latest_monthly: dict[str, UsageHistory]
    # Resolve ownership before transient routing filters; keep that stronger
    # candidate pool alongside the effective routing pool.
    continuity_owner_candidates: list[Account] | None = None
    # Sticky mutation authority precedes model/service-tier eligibility; keep
    # it separate because a model-ineligible account can still own the raw row
    # this authenticated request may retire.
    sticky_mutation_authority_account_ids: frozenset[str] | None = None
    quota_planner_settings: PlannerSettings = PlannerSettings()
    runtime_accounts: list[Account] | None = None
    error_message: str | None = None
    error_code: str | None = None
    ignore_standard_quota_account_ids: frozenset[str] = frozenset()
    ignore_standard_quota_status: bool = False
    persist_standard_quota_status: bool = True
    routing_policy_override: str | None = None
    quota_admitted_catalog_omission_account_ids: frozenset[str] = frozenset()
    # C2-3 resilience toggles: resolved once per selection from the dashboard
    # snapshot passed to ``select_account``; None = inherit the env alias.
    soft_drain_enabled: bool | None = None

    @property
    def effective_continuity_owner_candidates(self) -> list[Account]:
        if self.continuity_owner_candidates is None:
            return self.accounts
        return self.continuity_owner_candidates

    @property
    def effective_sticky_mutation_authority_account_ids(self) -> frozenset[str]:
        if self.sticky_mutation_authority_account_ids is None:
            return frozenset(account.id for account in self.effective_continuity_owner_candidates)
        return self.sticky_mutation_authority_account_ids


def _required_continuity_owner_failure(
    selection_inputs: SelectionInputs,
    *,
    required_account_id: str,
) -> tuple[str, str] | None:
    if selection_inputs.error_code is not None:
        return None
    eligible_ids = {account.id for account in selection_inputs.effective_continuity_owner_candidates} | {
        account.id for account in selection_inputs.accounts
    }
    if required_account_id in eligible_ids:
        return None
    runtime_accounts = (
        selection_inputs.accounts if selection_inputs.runtime_accounts is None else selection_inputs.runtime_accounts
    )
    if required_account_id not in {account.id for account in runtime_accounts}:
        return CONTINUITY_OWNER_UNAVAILABLE, "Required continuity owner account no longer exists"
    return CONTINUITY_OWNER_POLICY_CONFLICT, "Required continuity owner is outside the eligible account policy"


def scope_selection_inputs(
    selection_inputs: SelectionInputs,
    *,
    require_security_work_authorized: bool,
    excluded_ids: set[str],
    capture_quota_proof: bool,
    required_continuity_owner_id: str | None,
) -> tuple[SelectionInputs, SelectionInputs | None]:
    """Return routing and optional pre-exclusion proof views in gate order."""
    if require_security_work_authorized:
        # Ownership scope and routing availability are separate. Even
        # an already-empty routing pool must have its owner candidates
        # security-filtered before conversation ambiguity is decided.
        security_scope_accounts = (
            selection_inputs.runtime_accounts
            if selection_inputs.runtime_accounts is not None
            else [
                *selection_inputs.effective_continuity_owner_candidates,
                *selection_inputs.accounts,
            ]
        )
        security_authorized_account_ids = frozenset(
            account.id for account in security_scope_accounts if bool(account.security_work_authorized)
        )
        authorized_mutation_account_ids = (
            selection_inputs.effective_sticky_mutation_authority_account_ids & security_authorized_account_ids
        )
        authorized_owner_candidates = [
            account
            for account in selection_inputs.effective_continuity_owner_candidates
            if bool(account.security_work_authorized)
        ]
        authorized_accounts = [
            account for account in selection_inputs.accounts if bool(account.security_work_authorized)
        ]
        if selection_inputs.accounts and not authorized_accounts:
            return SelectionInputs(
                accounts=[],
                latest_primary={},
                latest_secondary={},
                latest_monthly=selection_inputs.latest_monthly,
                continuity_owner_candidates=authorized_owner_candidates,
                sticky_mutation_authority_account_ids=authorized_mutation_account_ids,
                quota_planner_settings=selection_inputs.quota_planner_settings,
                runtime_accounts=selection_inputs.runtime_accounts,
                error_message="No accounts marked as authorized for security work",
                error_code="no_security_work_authorized_accounts",
            ), None
        selection_inputs = SelectionInputs(
            accounts=authorized_accounts,
            latest_primary=selection_inputs.latest_primary,
            latest_secondary=selection_inputs.latest_secondary,
            latest_monthly=selection_inputs.latest_monthly,
            continuity_owner_candidates=authorized_owner_candidates,
            sticky_mutation_authority_account_ids=authorized_mutation_account_ids,
            quota_planner_settings=selection_inputs.quota_planner_settings,
            runtime_accounts=selection_inputs.runtime_accounts,
            error_message=selection_inputs.error_message,
            error_code=selection_inputs.error_code,
            ignore_standard_quota_account_ids=selection_inputs.ignore_standard_quota_account_ids,
            ignore_standard_quota_status=selection_inputs.ignore_standard_quota_status,
            persist_standard_quota_status=selection_inputs.persist_standard_quota_status,
            routing_policy_override=selection_inputs.routing_policy_override,
            quota_admitted_catalog_omission_account_ids=(selection_inputs.quota_admitted_catalog_omission_account_ids),
        )
    quota_proof_inputs = selection_inputs if capture_quota_proof else None
    if excluded_ids and selection_inputs.accounts:
        filtered_accounts = [account for account in selection_inputs.accounts if account.id not in excluded_ids]
        if require_security_work_authorized and not filtered_accounts and not capture_quota_proof:
            return SelectionInputs(
                accounts=[],
                latest_primary={},
                latest_secondary={},
                latest_monthly=selection_inputs.latest_monthly,
                continuity_owner_candidates=selection_inputs.effective_continuity_owner_candidates,
                sticky_mutation_authority_account_ids=(
                    selection_inputs.effective_sticky_mutation_authority_account_ids
                ),
                quota_planner_settings=selection_inputs.quota_planner_settings,
                runtime_accounts=selection_inputs.runtime_accounts,
                error_message="No accounts marked as authorized for security work",
                error_code="no_security_work_authorized_accounts",
            ), None
        selection_inputs = SelectionInputs(
            accounts=filtered_accounts,
            latest_primary=selection_inputs.latest_primary,
            latest_secondary=selection_inputs.latest_secondary,
            latest_monthly=selection_inputs.latest_monthly,
            continuity_owner_candidates=selection_inputs.effective_continuity_owner_candidates,
            sticky_mutation_authority_account_ids=(selection_inputs.effective_sticky_mutation_authority_account_ids),
            quota_planner_settings=selection_inputs.quota_planner_settings,
            runtime_accounts=selection_inputs.runtime_accounts,
            error_message=selection_inputs.error_message,
            error_code=selection_inputs.error_code,
            ignore_standard_quota_account_ids=selection_inputs.ignore_standard_quota_account_ids,
            ignore_standard_quota_status=selection_inputs.ignore_standard_quota_status,
            persist_standard_quota_status=selection_inputs.persist_standard_quota_status,
            routing_policy_override=selection_inputs.routing_policy_override,
            quota_admitted_catalog_omission_account_ids=(selection_inputs.quota_admitted_catalog_omission_account_ids),
        )
    if required_continuity_owner_id is not None:
        failure = _required_continuity_owner_failure(
            selection_inputs,
            required_account_id=required_continuity_owner_id,
        )
        if failure is not None:
            error_code, error_message = failure
            return replace(
                selection_inputs,
                accounts=[],
                latest_primary={},
                latest_secondary={},
                error_message=error_message,
                error_code=error_code,
            ), quota_proof_inputs
    return selection_inputs, quota_proof_inputs


def prove_chat_quota_exhaustion(
    *,
    inputs: SelectionInputs | None,
    rejections: Mapping[str, int | float | None] | None,
    excluded_ids: set[str],
    allow_usage_exhaustion_error: bool,
    owner_restricted_selection: bool,
    required_account_id: str | None,
    traffic_class: TrafficClass,
    circuit_breaker_open: bool,
    sticky_kind: StickySessionKind | None,
    clock: Clock,
    runtime: Mapping[str, RuntimeState],
    encryptor: TokenEncryptor,
    build_states: StatesBuilder,
    tunables: RoutingTunables,
    soft_drain_enabled: bool,
) -> SelectionResult | None:
    if (
        rejections is None
        or inputs is None
        or not allow_usage_exhaustion_error
        or owner_restricted_selection
        or required_account_id is not None
        or traffic_class != TRAFFIC_CLASS_FOREGROUND
        or circuit_breaker_open
        or inputs.ignore_standard_quota_status
        or sticky_kind not in (None, StickySessionKind.PROMPT_CACHE)
    ):
        return None
    # Use the eligible view before exclusions and keep state-building read-only.
    now = clock.time()
    states, _ = build_states(
        accounts=inputs.accounts,
        latest_primary=inputs.latest_primary,
        latest_secondary=inputs.latest_secondary,
        latest_monthly=inputs.latest_monthly,
        runtime={account.id: replace(runtime.get(account.id, RuntimeState())) for account in inputs.accounts},
        now=now,
        encryptor=encryptor,
        routing_tunables=tunables,
        soft_drain_enabled=soft_drain_enabled,
        log_weight_transitions=False,
    )
    return pool_usage_exhaustion(
        states, current=now, request_quota_rejections=rejections, excluded_account_ids=excluded_ids
    )


@dataclass(frozen=True, slots=True)
class SelectionOwners:
    legacy_account_id: str | None
    legacy_abandoned_account_id: str | None
    seed_account_id: str | None
    initial_sticky_lookup: StickyOwnerLookup | None


async def load_selection_owners(
    repo_factory: ProxyRepoFactory,
    *,
    legacy_sticky_key: str | None,
    legacy_continuity_source: _CodexSessionSource | None,
    sticky_seed_key: str | None,
    sticky_seed_kind: StickySessionKind | None,
    sticky_key: str | None,
    sticky_kind: StickySessionKind | None,
    sticky_max_age_seconds: int | None,
    sticky_source: _CodexSessionSource | None,
    required_account_id: str | None,
) -> SelectionOwners | None:
    """Load ownership evidence in order; None denotes a required-owner conflict."""
    legacy_existing_account_id: str | None = None
    legacy_abandoned_account_id: str | None = None
    sticky_seed_account_id: str | None = None
    initial_sticky_owner_lookup: StickyOwnerLookup | None = None
    needs_owner_lookups = (
        legacy_sticky_key is not None
        or (sticky_seed_key is not None and sticky_seed_kind is not None)
        or (sticky_key is not None and sticky_kind is not None)
    )
    if needs_owner_lookups:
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
                    # Raw rows may be historical turn-state ownership. The
                    # bounded thread TTL must never age out that hard evidence.
                    max_age_seconds=None,
                    # Process-session raw text is session_header even when
                    # request locality is thread_header. Thread-only raw keys
                    # keep thread_header so a session_header tombstone cannot
                    # hide a distinct thread owner.
                    continuity_source=legacy_continuity_source or "session_header",
                )
                legacy_existing_account_id = legacy_owner_lookup.account_id
                abandoned_account_id = legacy_owner_lookup.abandoned_account_id
                if legacy_owner_lookup.continuity_abandoned is True and isinstance(abandoned_account_id, str):
                    legacy_abandoned_account_id = abandoned_account_id
                if required_account_id is not None and (
                    legacy_existing_account_id is not None and legacy_existing_account_id != required_account_id
                ):
                    # The required owner came from a file/response/bridge index,
                    # while the raw row may be legacy turn-state ownership. Neither
                    # source can be discarded or rewritten to resolve a conflict.
                    return None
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
                # First-iteration owner read for run_sticky_selection_path,
                # hoisted here so it shares this session. The selection
                # loop consumes it exactly once; every retry (including
                # post-reset attempts) still re-reads fresh ownership
                # evidence through its own repo bundle.
                initial_sticky_owner_lookup = await repos.sticky_sessions.get_account_id_and_abandonment(
                    sticky_key,
                    kind=sticky_kind,
                    max_age_seconds=sticky_max_age_seconds,
                    continuity_source=sticky_source,
                )
    return SelectionOwners(
        legacy_existing_account_id, legacy_abandoned_account_id, sticky_seed_account_id, initial_sticky_owner_lookup
    )
