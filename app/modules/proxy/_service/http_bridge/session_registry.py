from __future__ import annotations

import asyncio
import logging
import weakref
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
from typing import Any

import anyio

from app.core.clients.proxy import ProxyResponseError
from app.core.clock import clock_for, scheduler_for
from app.core.config.dashboard_overrides import effective_settings
from app.core.errors import openai_error
from app.core.metrics.prometheus import (
    PROMETHEUS_AVAILABLE,
    bridge_durable_recover_total,
    bridge_instance_mismatch_total,
    http_bridge_operation_abandonment_total,
)
from app.core.utils.shared_future import _await_result_deferring_cancellation
from app.core.utils.time import utcnow
from app.db.models import StickySessionKind
from app.modules.proxy._service.http_bridge import helpers as _http_bridge_helpers
from app.modules.proxy._service.http_bridge.helpers import (
    _HTTP_BRIDGE_CLAIM_OWNER_CHECK_VAR,
    _abort_http_bridge_inflight_creation_by_future_locked,
    _abort_http_bridge_inflight_creation_locked,
    _await_task_deferring_cancellation,
    _claim_durable_http_bridge_session_for_marker,
    _fail_http_bridge_inflight_marker_for_waiters,
    _forget_http_bridge_denied_anchor_fence_owner,
    _has_http_bridge_replacement_capacity_locked,
    _http_bridge_allow_durable_takeover,
    _http_bridge_capacity_after_planned_closes,
    _http_bridge_claim_allows_takeover,
    _http_bridge_durable_lease_ttl_seconds,
    _http_bridge_live_previous_response_alias_owner,
    _http_bridge_live_turn_state_alias_owner,
    _http_bridge_owner_lookup_unavailable_error_envelope,
    _http_bridge_previous_response_alias_key,
    _http_bridge_request_budget_seconds,
    _http_bridge_startup_wait_timeout_error,
    _http_bridge_turn_state_alias_key,
    _is_missing_durable_bridge_table_error,
    _log_http_bridge_event,
    _persist_http_bridge_previous_response_alias,
    _persist_http_bridge_replacement_account,
    _persist_http_bridge_turn_state_alias,
    _persistent_http_bridge_affinity,
    _reconcile_durable_http_bridge_ownership,
    _record_bridge_reattach,
    _register_http_bridge_turn_state_aliases_locked,
    _renew_durable_http_bridge_lease,
    _service_get_settings_cache,
    _track_alias_registration,
)
from app.modules.proxy._service.http_bridge.protocol import _HTTPBridgeServiceProtocol
from app.modules.proxy._service.http_bridge.service_stubs import (
    _call_with_supported_optional_kwargs,
    _headers_with_turn_state,
    _service_get_settings,
    _upstream_turn_state_from_socket,
)
from app.modules.proxy._service.observability import _hash_identifier
from app.modules.proxy._service.support import (
    _complete_http_bridge_handoff,
    _DurableOperationLineage,
    _ensure_http_bridge_operation_lineage,
    _http_bridge_operation_owner_epoch,
    _HTTPBridgeSession,
    _HTTPBridgeSessionKey,
    _WebSocketUpstreamControl,
)
from app.modules.proxy.account_eligibility import account_access_token_expires_at as _token_expiry
from app.modules.proxy.affinity import _AffinityPolicy, _extract_model_class
from app.modules.proxy.continuity import (
    HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_REBINDABLE_KINDS,
    is_http_bridge_account_neutral_replay,
    without_http_bridge_session_affinity_headers,
)
from app.modules.proxy.durable_bridge_coordinator import DurableBridgeLookup
from app.modules.proxy.durable_bridge_repository import (
    DurableBridgeAliasRegistration,
    DurableBridgeAliasRegistrationReceipt,
    DurableBridgeClaimSupersededError,
)
from app.modules.proxy.durable_bridge_runtime import http_bridge_owner_process_epoch
from app.modules.proxy.load_balancer import AccountLease

logger = logging.getLogger("app.modules.proxy.service")
_HTTP_BRIDGE_BACKGROUND_CLEANUP_WARN_THRESHOLD = 100


def _recovery_can_rebind_live_alias(session: _HTTPBridgeSession) -> bool:
    return session.key.affinity_kind in HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_REBINDABLE_KINDS or (
        is_http_bridge_account_neutral_replay(
            kind=session.key.affinity_kind,
            key=session.key.affinity_key,
        )
    )


def _requires_durable_recovery_alias_serialization(session: _HTTPBridgeSession) -> bool:
    return (
        session.durable_session_id is not None
        and session.durable_owner_epoch is not None
        and is_http_bridge_account_neutral_replay(
            kind=session.key.affinity_kind,
            key=session.key.affinity_key,
        )
    )


class _HTTPBridgeSessionRegistryMixin:
    def _schedule_http_bridge_session_closes(
        self: _HTTPBridgeServiceProtocol,
        sessions: list["_HTTPBridgeSession"],
        *,
        reason: str,
    ) -> None:
        for session in sessions:
            if len(self._background_cleanup_tasks) >= _HTTP_BRIDGE_BACKGROUND_CLEANUP_WARN_THRESHOLD:
                logger.warning(
                    "http_bridge_background_cleanup_backlog action=session_close count=%d threshold=%d reason=%s",
                    len(self._background_cleanup_tasks),
                    _HTTP_BRIDGE_BACKGROUND_CLEANUP_WARN_THRESHOLD,
                    reason,
                )
            self._schedule_cancel_safe_cleanup(
                self._close_http_bridge_session_bounded(session, reason=reason),
                action="http_bridge_session_close",
                request_id=_hash_identifier(session.key.affinity_key),
            )

    async def _fail_http_bridge_inflight_session_creation(
        self: Any,
        key: "_HTTPBridgeSessionKey",
        inflight_future: asyncio.Future["_HTTPBridgeSession"] | None,
        exc: BaseException,
    ) -> bool:
        if inflight_future is None:
            return False
        async with self._http_bridge_lock:
            return _abort_http_bridge_inflight_creation_locked(self, key, inflight_future, exc)

    async def _evict_http_bridge_inflight_waiter(
        self: Any,
        inflight_future: asyncio.Future["_HTTPBridgeSession"],
        exc: BaseException,
        *,
        max_sessions: int | None = None,
    ) -> "_HTTPBridgeSessionKey | None":
        async with self._http_bridge_lock:
            if max_sessions is not None and _http_bridge_capacity_after_planned_closes(self, ()) < max_sessions:
                return None
            stale_key = None
            for candidate_key, candidate_future in self._http_bridge_inflight_sessions.items():
                if candidate_future is inflight_future:
                    stale_key = candidate_key
                    break
            if stale_key is None:
                return None
            return _abort_http_bridge_inflight_creation_by_future_locked(self, inflight_future, exc)

    async def prune_idle_http_bridge_sessions(self: Any) -> int:
        """Run the idle sweep off the request path (issue #1354).

        The sweep is otherwise reached only from
        ``_get_or_create_http_bridge_session``, so a replica that stops taking
        bridge requests keeps idle sessions' upstream WebSockets open until
        restart. Heartbeat-driven, so it runs without traffic or leadership.
        """
        async with self._http_bridge_lock:
            pruned_sessions = self._prune_http_bridge_sessions_locked()
        if not pruned_sessions:
            return 0
        self._schedule_http_bridge_session_closes(pruned_sessions, reason="idle_sweep")
        return len(pruned_sessions)

    async def abandon_stale_http_bridge_operations(self: Any) -> int:
        """Fence ownerless ambiguous operations after the bridge budget.

        The in-memory registry and event batcher are both part of the safety
        proof. A durable row is only eligible when no canonical or detached
        generation, including terminal event settlement, still references it.
        """
        # M1 stream/bridge budgets: this pass runs from the ring heartbeat, outside
        # any request binding, so the dashboard-managed bridge budget is applied
        # from one snapshot read here (``effective_settings``), never the bare
        # environment value. A snapshot failure keeps the environment budget.
        settings = _service_get_settings()
        try:
            settings = effective_settings(await _service_get_settings_cache().get(), settings)
        except Exception:
            logger.warning(
                "HTTP bridge stale operation abandonment could not read the dashboard settings snapshot; "
                "using the environment budget",
                exc_info=True,
            )
        inactivity_seconds = max(30.0 * 60.0, _http_bridge_request_budget_seconds(settings))
        maintenance_now = utcnow()
        cutoff = maintenance_now - timedelta(seconds=inactivity_seconds)
        lease_expired_before = maintenance_now - timedelta(seconds=_http_bridge_durable_lease_ttl_seconds())
        protected_operation_ids: set[str] = set()
        async with self._http_bridge_lock:
            local_sessions = [
                *self._http_bridge_sessions.values(),
                *self._http_bridge_detached_sessions.values(),
            ]
            for session in local_sessions:
                protected_operation_ids.update(
                    operation_id
                    for request_state in tuple(session.pending_requests)
                    if (operation_id := getattr(request_state, "operation_id", None))
                )

        batcher = getattr(self, "_http_bridge_operation_event_batcher", None)
        pending_operation_ids = getattr(batcher, "pending_operation_ids", None)
        if callable(pending_operation_ids):
            protected_operation_ids.update(await pending_operation_ids())

        abandon_stale_operations = getattr(self._durable_bridge, "abandon_stale_operations", None)
        if not callable(abandon_stale_operations):
            return 0
        abandonments = await abandon_stale_operations(
            cutoff=cutoff,
            lease_expired_before=lease_expired_before,
            protected_operation_ids=protected_operation_ids,
        )
        for abandonment in abandonments:
            source_state = str(abandonment.source_state)
            if PROMETHEUS_AVAILABLE and http_bridge_operation_abandonment_total is not None:
                http_bridge_operation_abandonment_total.labels(source_state=source_state).inc()
            logger.warning(
                "Abandoned stale HTTP bridge operation",
                extra={
                    "source_state": source_state,
                    "reason": "stale_owner",
                    "age_seconds": round(float(abandonment.age_seconds), 3),
                    "owner_lease_outcome": abandonment.owner_lease_outcome,
                    "session_hash": abandonment.session_hash,
                },
            )
        return len(abandonments)

    def _initialize_http_bridge_session_registry(self: _HTTPBridgeServiceProtocol) -> None:
        # Canonical and detached registries both own live generations until
        # common resource finalization removes the latter entry.
        self._http_bridge_sessions = {}
        self._http_bridge_detached_sessions = {}

    async def close_all_http_bridge_sessions(self: _HTTPBridgeServiceProtocol) -> bool:
        async with self._http_bridge_lock:
            sessions_to_close, inflight_futures = self._take_all_http_bridge_sessions_locked()
        shutdown_error = ProxyResponseError(
            503,
            openai_error(
                "upstream_unavailable",
                "HTTP responses session bridge is shutting down",
                error_type="server_error",
            ),
        )

        async def finish_shutdown() -> bool:
            for inflight_future in inflight_futures:
                if inflight_future.done():
                    continue
                _fail_http_bridge_inflight_marker_for_waiters(inflight_future, shutdown_error)
            # The registry snapshot is no longer discoverable after the lock is
            # released. Start every close concurrently, then await every result,
            # so cancellation cannot strand the tail of a sequential close loop.
            close_results = await asyncio.gather(
                *(self._close_http_bridge_session(session) for session in sessions_to_close),
                return_exceptions=True,
            )
            background_cleanup_drained = await self._drain_http_bridge_background_cleanup_tasks(reason="shutdown")
            # Session/background cleanup may still enqueue durable operation
            # events, so the spooler must outlive both. Close it before
            # propagating an individual session-close failure: the batcher's
            # flusher is a service-owned task and must not leak merely because
            # one detached generation remains registered for a later retry.
            event_batcher = getattr(self, "_http_bridge_operation_event_batcher", None)
            close_batcher = getattr(event_batcher, "close", None)
            if callable(close_batcher):
                await close_batcher()
            for result in close_results:
                if isinstance(result, BaseException):
                    raise result
            return background_cleanup_drained

        shutdown_task = scheduler_for(self).create_task(finish_shutdown(), name="http-bridge-shutdown-close-all")
        result, cancellation = await _await_task_deferring_cancellation(shutdown_task)
        if cancellation is not None:
            raise cancellation
        return result

    async def http_bridge_turn_state_alias_is_synthesized(
        self: _HTTPBridgeServiceProtocol,
        turn_state: str,
        api_key_id: str | None,
    ) -> bool:
        async with self._http_bridge_lock:
            return _http_bridge_helpers._http_bridge_local_turn_state_alias_is_synthesized_locked(
                self, turn_state, api_key_id
            )

    async def _register_http_bridge_turn_state(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
        turn_state: str,
        *,
        synthesized: bool = False,
    ) -> bool:
        if _requires_durable_recovery_alias_serialization(session):
            async with session.recovery_alias_lock:
                return await self._register_http_bridge_turn_state_impl(
                    session,
                    turn_state,
                    synthesized=synthesized,
                )
        return await self._register_http_bridge_turn_state_impl(session, turn_state, synthesized=synthesized)

    async def _register_http_bridge_turn_state_impl(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
        turn_state: str,
        *,
        synthesized: bool = False,
    ) -> bool:
        registered, _receipt = await self._register_http_bridge_turn_state_core(
            session,
            turn_state,
            reversible=False,
            synthesized=synthesized,
        )
        return registered

    async def _register_http_bridge_recovery_turn_state_locked(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
        turn_state: str,
        *,
        synthesized: bool = False,
    ) -> tuple[bool, DurableBridgeAliasRegistrationReceipt | None]:
        if not _requires_durable_recovery_alias_serialization(session):
            return False, None
        return await self._register_http_bridge_turn_state_core(
            session,
            turn_state,
            reversible=True,
            synthesized=synthesized,
        )

    async def _rollback_http_bridge_recovery_turn_state_registration(
        self: _HTTPBridgeServiceProtocol,
        receipt: DurableBridgeAliasRegistrationReceipt,
    ) -> bool:
        rolled_back = await self._durable_bridge.rollback_recovery_turn_state_registration(receipt=receipt)
        if not rolled_back:
            return False

        async with self._http_bridge_lock:
            current_session = next(
                (
                    candidate
                    for candidate in self._http_bridge_sessions.values()
                    if candidate.durable_session_id == receipt.session_id
                    and candidate.durable_owner_epoch == receipt.owner_epoch
                ),
                None,
            )
            if current_session is None:
                return True
            alias_key = _http_bridge_turn_state_alias_key(
                receipt.alias_value,
                current_session.key.api_key_id,
            )
            if self._http_bridge_turn_state_index.get(alias_key) != current_session.key:
                # A newer live registration owns the alias. The durable rollback
                # is fenced, so the local index must preserve that newer owner.
                return True

            current_session.downstream_turn_state_aliases.discard(receipt.alias_value)
            current_session.turn_state_alias_registration_generations.pop(receipt.alias_value, None)
            if current_session.downstream_turn_state == receipt.alias_value:
                current_session.downstream_turn_state = receipt.previous_latest_turn_state

            previous_session = next(
                (
                    candidate
                    for candidate in self._http_bridge_sessions.values()
                    if candidate.durable_session_id == receipt.previous_alias_session_id
                    and candidate.durable_owner_epoch == receipt.previous_alias_owner_epoch
                    and candidate.account.id == receipt.previous_alias_account_id
                    and not candidate.closed
                ),
                None,
            )
            if previous_session is None:
                self._http_bridge_turn_state_index.pop(alias_key, None)
                return True

            _track_alias_registration(previous_session, receipt.alias_value, turn_state=True)
            previous_session.downstream_turn_state_aliases.add(receipt.alias_value)
            if previous_session.downstream_turn_state is None:
                previous_session.downstream_turn_state = receipt.alias_value
            self._http_bridge_turn_state_index[alias_key] = previous_session.key
        return True

    async def _register_http_bridge_turn_state_core(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
        turn_state: str,
        *,
        reversible: bool,
        synthesized: bool,
    ) -> tuple[bool, DurableBridgeAliasRegistrationReceipt | None]:
        defer_durable_publication = False
        deferred_live_alias_owner: _HTTPBridgeSession | None = None
        async with self._http_bridge_lock:
            if session.closed or (
                session.upstream_control.retire_after_drain
                and self._http_bridge_sessions.get(session.key) is not session
            ):
                # A detached predecessor may finish its admitted response, but
                # publishing continuity aliases under its reused key would make
                # them resolve to the replacement generation (and account).
                return False, None
            account_neutral_recovery = is_http_bridge_account_neutral_replay(
                kind=session.key.affinity_kind,
                key=session.key.affinity_key,
            )
            if account_neutral_recovery and (session.durable_session_id is None or session.durable_owner_epoch is None):
                return False, None
            defer_durable_publication = (
                account_neutral_recovery
                and session.durable_session_id is not None
                and session.durable_owner_epoch is not None
            )
            live_alias_owner = _http_bridge_live_turn_state_alias_owner(self, session, turn_state)
            if live_alias_owner is not None:
                can_rebind_recovery_alias = account_neutral_recovery and _recovery_can_rebind_live_alias(
                    live_alias_owner
                )
                if not can_rebind_recovery_alias:
                    return not account_neutral_recovery, None
                if defer_durable_publication:
                    deferred_live_alias_owner = live_alias_owner
                else:
                    live_alias_owner.downstream_turn_state_aliases.discard(turn_state)
                    live_alias_owner.synthesized_downstream_turn_state_aliases.discard(turn_state)
                    live_alias_owner.turn_state_alias_registration_generations.pop(turn_state, None)
                    if live_alias_owner.downstream_turn_state == turn_state:
                        live_alias_owner.downstream_turn_state = None
            if account_neutral_recovery:
                session.codex_session = True
                session.idle_ttl_seconds = max(
                    session.idle_ttl_seconds,
                    float(_http_bridge_helpers.HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS),
                )
                session.headers = without_http_bridge_session_affinity_headers(session.headers)
            registration_generation = _track_alias_registration(session, turn_state, turn_state=True)
            if not defer_durable_publication:
                session.downstream_turn_state_aliases.add(turn_state)
                if synthesized:
                    session.synthesized_downstream_turn_state_aliases.add(turn_state)
                if session.downstream_turn_state is None:
                    session.downstream_turn_state = turn_state
                if live_alias_owner is not None:
                    alias_key = _http_bridge_turn_state_alias_key(turn_state, session.key.api_key_id)
                    self._http_bridge_turn_state_index[alias_key] = session.key
                _register_http_bridge_turn_state_aliases_locked(self, session)
        if session.durable_session_id is None or session.durable_owner_epoch is None:
            return True, None
        durable_result, receipt = await _persist_http_bridge_turn_state_alias(
            self,
            session,
            turn_state=turn_state,
            registration_generation=registration_generation,
            instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
            lease_ttl_seconds=_http_bridge_durable_lease_ttl_seconds(),
            local_alias_was_published=not defer_durable_publication,
            reversible=reversible,
        )
        if not defer_durable_publication:
            return True, receipt
        if durable_result != DurableBridgeAliasRegistration.REGISTERED:
            return False, receipt
        async with self._http_bridge_lock:
            if (
                session.closed
                or self._http_bridge_sessions.get(session.key) is not session
                or session.turn_state_alias_registration_generations.get(turn_state) != registration_generation
            ):
                if session.turn_state_alias_registration_generations.get(turn_state) == registration_generation:
                    session.turn_state_alias_registration_generations.pop(turn_state, None)
                    session.synthesized_downstream_turn_state_aliases.discard(turn_state)
                return False, receipt
            current_live_owner = _http_bridge_live_turn_state_alias_owner(self, session, turn_state)
            if (
                current_live_owner is not None
                and current_live_owner is not deferred_live_alias_owner
                and not _recovery_can_rebind_live_alias(current_live_owner)
            ):
                session.turn_state_alias_registration_generations.pop(turn_state, None)
                return False, receipt
            if current_live_owner is not None:
                current_live_owner.downstream_turn_state_aliases.discard(turn_state)
                current_live_owner.synthesized_downstream_turn_state_aliases.discard(turn_state)
                current_live_owner.turn_state_alias_registration_generations.pop(turn_state, None)
                if current_live_owner.downstream_turn_state == turn_state:
                    current_live_owner.downstream_turn_state = None
            session.downstream_turn_state_aliases.add(turn_state)
            if synthesized:
                session.synthesized_downstream_turn_state_aliases.add(turn_state)
            if session.downstream_turn_state is None:
                session.downstream_turn_state = turn_state
            alias_key = _http_bridge_turn_state_alias_key(turn_state, session.key.api_key_id)
            self._http_bridge_turn_state_index[alias_key] = session.key
            _register_http_bridge_turn_state_aliases_locked(self, session)
        return True, receipt

    async def _register_http_bridge_previous_response_id(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
        response_id: str,
        *,
        input_item_count: int | None = None,
        input_full_fingerprint: str | None = None,
        pending_tool_calls: Mapping[str, str] | None = None,
    ) -> bool:
        if _requires_durable_recovery_alias_serialization(session):
            async with session.recovery_alias_lock:
                return await self._register_http_bridge_previous_response_id_impl(
                    session,
                    response_id,
                    input_item_count=input_item_count,
                    input_full_fingerprint=input_full_fingerprint,
                    pending_tool_calls=pending_tool_calls,
                )
        return await self._register_http_bridge_previous_response_id_impl(
            session,
            response_id,
            input_item_count=input_item_count,
            input_full_fingerprint=input_full_fingerprint,
            pending_tool_calls=pending_tool_calls,
        )

    async def _register_http_bridge_previous_response_id_impl(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
        response_id: str,
        *,
        input_item_count: int | None = None,
        input_full_fingerprint: str | None = None,
        pending_tool_calls: Mapping[str, str] | None = None,
    ) -> bool:
        stripped_response_id = response_id.strip()
        if not stripped_response_id:
            return False
        defer_durable_publication = False
        deferred_live_alias_owner: _HTTPBridgeSession | None = None
        async with self._http_bridge_lock:
            if session.closed:
                return False
            if (
                session.upstream_control.retire_after_drain
                and self._http_bridge_sessions.get(session.key) is not session
            ):
                return False
            alias_key = _http_bridge_previous_response_alias_key(stripped_response_id, session.key.api_key_id)
            account_neutral_recovery = is_http_bridge_account_neutral_replay(
                kind=session.key.affinity_kind,
                key=session.key.affinity_key,
            )
            if account_neutral_recovery and (session.durable_session_id is None or session.durable_owner_epoch is None):
                return False
            defer_durable_publication = (
                account_neutral_recovery
                and session.durable_session_id is not None
                and session.durable_owner_epoch is not None
            )
            live_alias_owner = _http_bridge_live_previous_response_alias_owner(
                self,
                session,
                stripped_response_id,
            )
            if live_alias_owner is not None:
                can_rebind_recovery_alias = account_neutral_recovery and _recovery_can_rebind_live_alias(
                    live_alias_owner
                )
                if not can_rebind_recovery_alias:
                    return not account_neutral_recovery
                if defer_durable_publication:
                    deferred_live_alias_owner = live_alias_owner
                else:
                    live_alias_owner.previous_response_ids.discard(stripped_response_id)
                    live_alias_owner.previous_response_alias_registration_generations.pop(stripped_response_id, None)
            registration_generation = _track_alias_registration(session, stripped_response_id, turn_state=False)
            if not defer_durable_publication:
                self._http_bridge_previous_response_index[alias_key] = session.key
                session.previous_response_ids.add(stripped_response_id)
        if session.durable_session_id is None or session.durable_owner_epoch is None:
            return True
        durable_result = await _persist_http_bridge_previous_response_alias(
            self,
            session,
            response_id=stripped_response_id,
            registration_generation=registration_generation,
            input_item_count=input_item_count,
            input_full_fingerprint=input_full_fingerprint,
            pending_tool_calls=pending_tool_calls,
            instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
            lease_ttl_seconds=_http_bridge_durable_lease_ttl_seconds(),
            local_alias_was_published=not defer_durable_publication,
        )
        if not defer_durable_publication:
            # The in-memory alias stands either way, but the caller's
            # quarantine clear and supersession are gated on the durable
            # anchor actually advancing: a swallowed durable failure here
            # left the old poisoned anchor stored for other replicas while
            # this worker cleared its only protection.
            return durable_result == DurableBridgeAliasRegistration.REGISTERED
        if durable_result != DurableBridgeAliasRegistration.REGISTERED:
            return False
        async with self._http_bridge_lock:
            if (
                session.closed
                or self._http_bridge_sessions.get(session.key) is not session
                or session.previous_response_alias_registration_generations.get(stripped_response_id)
                != registration_generation
            ):
                if (
                    session.previous_response_alias_registration_generations.get(stripped_response_id)
                    == registration_generation
                ):
                    session.previous_response_alias_registration_generations.pop(stripped_response_id, None)
                return False
            current_live_owner = _http_bridge_live_previous_response_alias_owner(
                self,
                session,
                stripped_response_id,
            )
            if (
                current_live_owner is not None
                and current_live_owner is not deferred_live_alias_owner
                and not _recovery_can_rebind_live_alias(current_live_owner)
            ):
                session.previous_response_alias_registration_generations.pop(stripped_response_id, None)
                return False
            if current_live_owner is not None:
                current_live_owner.previous_response_ids.discard(stripped_response_id)
                current_live_owner.previous_response_alias_registration_generations.pop(
                    stripped_response_id,
                    None,
                )
            self._http_bridge_previous_response_index[alias_key] = session.key
            session.previous_response_ids.add(stripped_response_id)
        return True

    async def _unregister_http_bridge_turn_states(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
    ) -> None:
        async with self._http_bridge_lock:
            self._unregister_http_bridge_turn_states_locked(session)

    async def _unregister_http_bridge_previous_response_ids(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
    ) -> None:
        async with self._http_bridge_lock:
            self._unregister_http_bridge_previous_response_ids_locked(session)

    async def _unregister_http_bridge_previous_response_id(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
        response_id: str,
        *,
        expected_durable_session_id: str | None = None,
        expected_durable_owner_epoch: int | None = None,
    ) -> bool:
        async with self._http_bridge_lock:
            if (
                expected_durable_session_id is not None and session.durable_session_id != expected_durable_session_id
            ) or (
                expected_durable_owner_epoch is not None and session.durable_owner_epoch != expected_durable_owner_epoch
            ):
                return False
            self._unregister_http_bridge_previous_response_id_locked(session, response_id)
        return True

    def _detach_http_bridge_session_locked(
        self: _HTTPBridgeServiceProtocol,
        key: _HTTPBridgeSessionKey,
        *,
        expected_session: _HTTPBridgeSession | None = None,
        mark_closed: bool = True,
    ) -> _HTTPBridgeSession | None:
        session = self._http_bridge_sessions.get(key)
        if session is None or (expected_session is not None and session is not expected_session):
            return None
        self._http_bridge_sessions.pop(key, None)
        if mark_closed:
            session.closed = True
        # Detachment removes only canonical routing. Even an idle generation
        # marked closed may retain a slow-closing socket, reader, durable lease,
        # or account lease, so lifecycle/capacity ownership lasts through the
        # common resource-close finalizer for every detached generation.
        self._http_bridge_detached_sessions[id(session)] = session
        self._unregister_http_bridge_turn_states_locked(session)
        self._unregister_http_bridge_previous_response_ids_locked(session)
        return session

    def _take_all_http_bridge_sessions_locked(
        self: _HTTPBridgeServiceProtocol,
    ) -> tuple[list[_HTTPBridgeSession], list[asyncio.Future[_HTTPBridgeSession]]]:
        sessions = [*self._http_bridge_sessions.values(), *self._http_bridge_detached_sessions.values()]
        inflight_futures = list(self._http_bridge_inflight_sessions.values())
        # Shutdown removes canonical routing immediately, but resource ownership
        # remains discoverable until each close succeeds. A failed close can
        # then be retried by a later shutdown pass instead of orphaning its
        # socket, durable lease, account lease, or unsettled requests.
        for session in self._http_bridge_sessions.values():
            self._http_bridge_detached_sessions[id(session)] = session
        self._http_bridge_sessions.clear()
        for released_future in self._http_bridge_inflight_sessions.values():
            _http_bridge_helpers._signal_http_bridge_inflight_marker_released(released_future)
        self._http_bridge_inflight_sessions.clear()
        self._http_bridge_previous_response_index.clear()
        return sessions, inflight_futures

    def _unregister_http_bridge_turn_states_locked(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
    ) -> None:
        current_session = self._http_bridge_sessions.get(session.key)
        for alias in tuple(session.downstream_turn_state_aliases):
            alias_key = _http_bridge_turn_state_alias_key(alias, session.key.api_key_id)
            if (
                current_session is not None
                and current_session is not session
                and alias in current_session.downstream_turn_state_aliases
            ):
                continue
            if self._http_bridge_turn_state_index.get(alias_key) == session.key:
                self._http_bridge_turn_state_index.pop(alias_key, None)
        session.downstream_turn_state_aliases.clear()
        session.synthesized_downstream_turn_state_aliases.clear()
        session.turn_state_alias_registration_generations.clear()

    def _unregister_http_bridge_previous_response_ids_locked(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
    ) -> None:
        for response_id in tuple(session.previous_response_ids):
            self._unregister_http_bridge_previous_response_id_locked(session, response_id)
        session.previous_response_ids.clear()
        session.previous_response_alias_registration_generations.clear()

    def _unregister_http_bridge_previous_response_id_locked(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
        response_id: str,
    ) -> None:
        if response_id not in session.previous_response_ids:
            return
        alias_key = _http_bridge_previous_response_alias_key(response_id, session.key.api_key_id)
        current_session = self._http_bridge_sessions.get(session.key)
        if (
            not (
                current_session is not None
                and current_session is not session
                and response_id in current_session.previous_response_ids
            )
            and self._http_bridge_previous_response_index.get(alias_key) == session.key
        ):
            self._http_bridge_previous_response_index.pop(alias_key, None)
        session.previous_response_ids.discard(response_id)
        session.previous_response_alias_registration_generations.pop(response_id, None)

    def _schedule_http_bridge_session_closes(
        self: _HTTPBridgeServiceProtocol,
        sessions: list["_HTTPBridgeSession"],
        *,
        reason: str,
    ) -> None:
        for session in sessions:
            if len(self._background_cleanup_tasks) >= _HTTP_BRIDGE_BACKGROUND_CLEANUP_WARN_THRESHOLD:
                logger.warning(
                    "http_bridge_background_cleanup_backlog action=session_close count=%d threshold=%d reason=%s",
                    len(self._background_cleanup_tasks),
                    _HTTP_BRIDGE_BACKGROUND_CLEANUP_WARN_THRESHOLD,
                    reason,
                )
            self._schedule_cancel_safe_cleanup(
                self._close_http_bridge_session_bounded(session, reason=reason),
                action="http_bridge_session_close",
                request_id=_hash_identifier(session.key.affinity_key),
            )

    def _promote_http_bridge_session_to_codex_affinity(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
        *,
        turn_state: str,
    ) -> None:
        session.affinity = _AffinityPolicy(key=turn_state, kind=StickySessionKind.CODEX_SESSION)
        session.codex_session = True
        session.downstream_turn_state = turn_state
        session.downstream_turn_state_aliases.add(turn_state)
        session.idle_ttl_seconds = max(
            session.idle_ttl_seconds,
            float(_http_bridge_helpers.HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS),
        )
        session.headers = _headers_with_turn_state(session.headers, turn_state)

    async def _claim_durable_http_bridge_session(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
        *,
        allow_takeover: bool,
        force_owner_epoch_advance: bool = False,
        claim_account_id: str | None = None,
        clear_latest_turn_state: bool = False,
        record_restart_takeover: bool = False,
        claim_owner_still_active: Callable[[], bool] | None = None,
    ) -> None:
        effective_owner_check = claim_owner_still_active or _HTTP_BRIDGE_CLAIM_OWNER_CHECK_VAR.get()

        # The database commit can finish before claim_live_session returns.
        # Keep the claim owned until its release fence is on the session.
        async def claim() -> Exception | None:
            try:
                await _HTTPBridgeSessionRegistryMixin._claim_and_record_durable_http_bridge_session(
                    self,
                    session,
                    allow_takeover=allow_takeover,
                    force_owner_epoch_advance=force_owner_epoch_advance,
                    claim_account_id=claim_account_id,
                    clear_latest_turn_state=clear_latest_turn_state,
                    record_restart_takeover=record_restart_takeover,
                    claim_owner_still_active=effective_owner_check,
                )
            except Exception as exc:
                return exc
            return None

        error, cancellation = await _await_result_deferring_cancellation(claim(), scheduler=scheduler_for(self))
        if cancellation is not None:
            raise cancellation
        if error is not None:
            raise error

    async def _claim_and_record_durable_http_bridge_session(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
        *,
        allow_takeover: bool,
        force_owner_epoch_advance: bool = False,
        claim_account_id: str | None = None,
        clear_latest_turn_state: bool = False,
        record_restart_takeover: bool = False,
        claim_owner_still_active: Callable[[], bool] | None = None,
    ) -> None:
        current_instance = _service_get_settings().http_responses_session_bridge_instance_id
        current_process_epoch = http_bridge_owner_process_epoch()
        try:
            lookup: DurableBridgeLookup | None = None
            for claim_attempt in range(2):
                if claim_owner_still_active is not None and not claim_owner_still_active():
                    raise _http_bridge_startup_wait_timeout_error(
                        "http_bridge_session_registration",
                        code="capacity_exhausted_active_sessions",
                    )
                optional_kwargs = (
                    {"should_commit": claim_owner_still_active} if claim_owner_still_active is not None else {}
                )
                lookup = await _call_with_supported_optional_kwargs(
                    self._durable_bridge.claim_live_session,
                    optional_kwargs=optional_kwargs,
                    session_key_kind=session.key.affinity_kind,
                    session_key_value=session.key.affinity_key,
                    api_key_id=session.key.api_key_id,
                    instance_id=current_instance,
                    owner_process_epoch=current_process_epoch,
                    lease_ttl_seconds=_http_bridge_durable_lease_ttl_seconds(),
                    account_id=claim_account_id or session.account.id,
                    model=session.request_model,
                    service_tier=session.request_service_tier,
                    latest_turn_state=None if clear_latest_turn_state else session.downstream_turn_state,
                    latest_response_id=None,
                    allow_takeover=allow_takeover,
                    force_owner_epoch_advance=force_owner_epoch_advance or claim_attempt > 0,
                )
                if lookup.owner_instance_id == current_instance:
                    break
                if lookup.owner_instance_id is None and claim_attempt == 0:
                    # The lookup used to decide ``allow_takeover`` can race a
                    # concurrent close/release. If the first claim lands after
                    # ownership has already been cleared, retry once with the
                    # forced epoch-advance path instead of treating an ownerless
                    # row as a foreign replica.
                    await asyncio.sleep(0)
                    continue
                if not allow_takeover or claim_attempt > 0:
                    break
                if not _http_bridge_allow_durable_takeover(lookup):
                    # The claim reported a live foreign owner: we lost the race
                    # rather than hitting transient contention. The repository
                    # already dropped its takeover permission for that reason,
                    # and retrying here with a fresh call would restore it and
                    # steal the winner's live lease (issue #1695).
                    break
                await asyncio.sleep(0)
            assert lookup is not None
            if lookup.owner_instance_id != current_instance:
                _log_http_bridge_event(
                    "owner_mismatch_retry",
                    session.key,
                    account_id=None,
                    model=session.request_model,
                    detail=(
                        f"expected_instance={lookup.owner_instance_id}, "
                        f"current_instance={current_instance}, outcome=claim_rejected"
                    ),
                    cache_key_family=session.key.affinity_kind,
                    model_class=_extract_model_class(session.request_model) if session.request_model else None,
                    owner_check_applied=True,
                )
                if PROMETHEUS_AVAILABLE and bridge_instance_mismatch_total is not None:
                    bridge_instance_mismatch_total.labels(outcome="retry").inc()
                raise ProxyResponseError(
                    409,
                    openai_error(
                        "bridge_instance_mismatch",
                        "HTTP bridge session is owned by a different instance; retry to reach the correct replica",
                        error_type="server_error",
                    ),
                )
            async with session.lifecycle_lock:
                previous_durable_session_id = session.durable_session_id
                previous_durable_owner_epoch = session.durable_owner_epoch
                next_owner_changed = (
                    previous_durable_session_id != lookup.session_id
                    or previous_durable_owner_epoch != lookup.owner_epoch
                )
                if next_owner_changed:
                    previous_owner_key = (
                        previous_durable_session_id
                        if previous_durable_session_id is not None
                        else f"local:{id(session)}"
                    )
                    _forget_http_bridge_denied_anchor_fence_owner(
                        self,
                        previous_owner_key,
                        owner_epoch=previous_durable_owner_epoch,
                    )
                session.durable_session_id = lookup.session_id
                session.durable_owner_epoch = lookup.owner_epoch
            session.headers = _headers_with_turn_state(session.headers, session.downstream_turn_state)
            if (
                PROMETHEUS_AVAILABLE
                and bridge_durable_recover_total is not None
                and record_restart_takeover
                and lookup.owner_epoch > 1
            ):
                bridge_durable_recover_total.labels(path="restart_takeover").inc()
                _record_bridge_reattach(path="restart_takeover", outcome="success")
            if session.key.affinity_kind == "session_header":
                if claim_owner_still_active is not None and not claim_owner_still_active():
                    raise _http_bridge_startup_wait_timeout_error(
                        "http_bridge_session_registration",
                        code="capacity_exhausted_active_sessions",
                    )
                await self._durable_bridge.register_session_header(
                    session_id=lookup.session_id,
                    api_key_id=session.key.api_key_id,
                    session_header=session.key.affinity_key,
                )
        except DurableBridgeClaimSupersededError as exc:
            raise _http_bridge_startup_wait_timeout_error(
                "http_bridge_session_registration",
                code="capacity_exhausted_active_sessions",
            ) from exc
        except Exception as exc:
            if _is_missing_durable_bridge_table_error(exc):
                if is_http_bridge_account_neutral_replay(
                    kind=session.key.affinity_kind,
                    key=session.key.affinity_key,
                ):
                    raise ProxyResponseError(
                        502,
                        _http_bridge_owner_lookup_unavailable_error_envelope(),
                    ) from exc
                logger.warning("Durable bridge tables missing; using in-memory bridge session fallback", exc_info=True)
                return
            raise

    async def _refresh_durable_http_bridge_session(
        self: _HTTPBridgeServiceProtocol,
        session: _HTTPBridgeSession,
    ) -> None:
        """Renew the durable lease; callers must hold ``self._http_bridge_lock``."""

        await _renew_durable_http_bridge_lease(self, session)

    async def reconcile_durable_http_bridge_ownership(self: _HTTPBridgeServiceProtocol) -> int:
        """Close local sessions whose durable row is owned by another instance/epoch."""

        return await _reconcile_durable_http_bridge_ownership(self)


def _maybe_retire_busy_codex_bridge_session(
    service: _HTTPBridgeServiceProtocol,
    key: _HTTPBridgeSessionKey,
    existing: _HTTPBridgeSession | None,
    reusable: bool,
    replace_busy_codex_session: bool,
    previous_response_id: str | None,
    request_model: str | None,
    *,
    max_sessions: int | None = None,
    model_transition_parent_key: _HTTPBridgeSessionKey | None = None,
) -> bool:
    if (
        not reusable
        or not replace_busy_codex_session
        or existing is None
        or not existing.codex_session
        or existing.closed
        or previous_response_id is not None
        or not existing.pending_requests
        or existing.queued_request_count > len(existing.pending_requests)
        or existing.admission_waiter_count > 0
        or (
            max_sessions is not None
            and not _has_http_bridge_replacement_capacity_locked(
                service,
                max_sessions=max_sessions,
                model_transition_parent_key=model_transition_parent_key,
            )
        )
    ):
        return False
    existing.upstream_control.reconnect_requested = True
    existing.upstream_control.retire_after_drain = True
    _log_http_bridge_event(
        "replace_busy_codex_session",
        key,
        account_id=existing.account.id,
        model=request_model,
        pending_count=service._http_bridge_pending_count_nowait(
            existing,
            context="busy_codex_steer_log",
        ),
        detail="reason=unanchored_full_resend_while_pending",
        cache_key_family=key.affinity_kind,
        model_class=_extract_model_class(request_model) if request_model else None,
        owner_check_applied=True,
    )
    return True


async def _link_retired_busy_codex_bridge_predecessor(
    service: Any,
    predecessor: _HTTPBridgeSession | None,
    successor: _HTTPBridgeSession,
) -> None:
    if predecessor is None:
        return
    successor.skip_durable_anchor_rehydration_once = True
    if (
        predecessor.durable_session_id is None
        or successor.durable_session_id != predecessor.durable_session_id
        or not isinstance(predecessor.durable_owner_epoch, int)
        or not isinstance(successor.durable_owner_epoch, int)
        or successor.durable_owner_epoch <= predecessor.durable_owner_epoch
    ):
        return
    lineage = _ensure_http_bridge_operation_lineage(predecessor)
    predecessor.durable_operation_successor = successor
    successor.durable_operation_predecessor_ref = weakref.ref(predecessor)
    promoted_epoch = _http_bridge_operation_owner_epoch(successor)
    if isinstance(promoted_epoch, int) and (
        predecessor.durable_operation_promoted_epoch is None
        or promoted_epoch > predecessor.durable_operation_promoted_epoch
    ):
        predecessor.durable_operation_promoted_epoch = promoted_epoch
    if lineage is not None:
        if isinstance(promoted_epoch, int) and promoted_epoch > lineage.promoted_epoch:
            lineage.promoted_epoch = promoted_epoch
        successor.durable_operation_lineage = lineage
    advance = getattr(
        getattr(service, "_http_bridge_operation_event_batcher", None),
        "advance_session_owner_epoch",
        None,
    )
    if callable(advance):
        await advance(
            session_id=successor.durable_session_id,
            instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
            previous_owner_epoch=predecessor.durable_owner_epoch,
            new_owner_epoch=successor.durable_owner_epoch,
        )


async def _claim_and_link_durable_http_bridge_session_for_marker(
    service: Any,
    key: _HTTPBridgeSessionKey,
    inflight_future: asyncio.Future[_HTTPBridgeSession] | None,
    created_session: _HTTPBridgeSession,
    *,
    durable_lookup: DurableBridgeLookup | None,
    drain_recovery_rebind: bool,
    force_durable_takeover: bool,
    same_replica_durable_predecessor: bool,
    replaced_busy_predecessor: _HTTPBridgeSession | None,
) -> None:
    claim_kwargs: dict[str, Any] = {
        "allow_takeover": not drain_recovery_rebind
        and _http_bridge_claim_allows_takeover(
            durable_lookup,
            force=force_durable_takeover,
        ),
        "force_owner_epoch_advance": (force_durable_takeover or same_replica_durable_predecessor),
    }
    if durable_lookup is not None and _http_bridge_allow_durable_takeover(durable_lookup):
        claim_kwargs["record_restart_takeover"] = True
    handoff_event: asyncio.Event | None = None
    lineage: _DurableOperationLineage | None = None
    linked = False
    if replaced_busy_predecessor is not None:
        handoff_event = asyncio.Event()
        lineage = _ensure_http_bridge_operation_lineage(replaced_busy_predecessor)
        replaced_busy_predecessor.pending_replacement_handoff_events.add(handoff_event)
        if lineage is not None:
            lineage.pending_handoff_events.add(handoff_event)
    try:
        await _claim_durable_http_bridge_session_for_marker(
            service, key, inflight_future, created_session, **claim_kwargs
        )
        await _link_retired_busy_codex_bridge_predecessor(service, replaced_busy_predecessor, created_session)
        linked = True
    finally:
        if replaced_busy_predecessor is not None and handoff_event is not None:
            try:
                if (
                    not linked
                    and replaced_busy_predecessor.durable_session_id is not None
                    and created_session.durable_session_id == replaced_busy_predecessor.durable_session_id
                    and isinstance(replaced_busy_predecessor.durable_owner_epoch, int)
                    and isinstance(created_session.durable_owner_epoch, int)
                    and created_session.durable_owner_epoch > replaced_busy_predecessor.durable_owner_epoch
                ):
                    with anyio.CancelScope(shield=True):
                        await _link_retired_busy_codex_bridge_predecessor(
                            service, replaced_busy_predecessor, created_session
                        )
            finally:
                handoff_event.set()
                replaced_busy_predecessor.pending_replacement_handoff_events.discard(handoff_event)
                if lineage is not None:
                    lineage.pending_handoff_events.discard(handoff_event)


async def _finalize_http_bridge_reconnect(
    service: Any,
    session: "_HTTPBridgeSession",
    *,
    account: Any,
    connect_headers: dict[str, str],
    upstream: Any,
    old_upstream: Any,
    selected_account_lease: AccountLease | None,
    selection: Any,
    owner_rebind_affinity: _AffinityPolicy | None,
    selection_affinity: _AffinityPolicy | None,
    restart_reader: bool,
    release_selected_account_lease: Callable[[], Awaitable[None]],
    abort_selected_handoff: Callable[[], Awaitable[None]],
) -> None:
    """Swap an HTTP bridge session onto its newly opened replacement connection."""
    try:
        if owner_rebind_affinity is not None:
            await service._claim_http_bridge_replacement_before_swap(
                session,
                account_id=account.id,
                upstream=upstream,
                release_selected_account_lease=release_selected_account_lease,
                owner_rebind_affinity=owner_rebind_affinity,
            )
        if owner_rebind_affinity is not None or account.id != session.account.id:
            await service._unregister_http_bridge_turn_states(session)
            await service._unregister_http_bridge_previous_response_ids(session)
            session.last_completed_response_id = None
            session.last_completed_response_account_id = None
            session.last_completed_input_count = 0
            session.last_completed_input_prefix_fingerprint = None
            session.last_completed_output_items = ()
            session.last_completed_output_response_id = None
            session.last_pending_tool_calls.clear()
            session.affinity = _persistent_http_bridge_affinity(selection_affinity or session.affinity)
            session.codex_session = session.key.affinity_kind == "thread_header"
            session.upstream_turn_state = None
            session.downstream_turn_state = None
            session.headers = {
                key: value for key, value in session.headers.items() if key.lower() != "x-codex-turn-state"
            }
        await _persist_http_bridge_replacement_account(service, session, account.id)
        try:
            await old_upstream.close()
        except Exception:
            logger.debug("Failed to close HTTP bridge upstream websocket before reconnect", exc_info=True)
        session.closed = True
        if selected_account_lease is not session.account_lease:
            old_lease = session.account_lease
            if old_lease is not None:
                await service._load_balancer.release_account_lease(old_lease)
                session.account_lease = None
        session.replace_connection(
            account,
            connect_headers,
            upstream,
            _token_expiry(account, service._encryptor),
            connected_at=clock_for(service).monotonic(),
        )
        session.account_lease = selected_account_lease
        session.catalog_omission_quota_admission = selection.catalog_omission_quota_admission
        session.upstream_control = _WebSocketUpstreamControl()
        session.closed = False
        session.last_upstream_close_code = None
        session.upstream_turn_state = _upstream_turn_state_from_socket(upstream) or session.upstream_turn_state
        _complete_http_bridge_handoff(session, service._http_bridge_inflight_sessions)
    except BaseException:
        await abort_selected_handoff()
        raise
    if restart_reader:
        session.upstream_reader = service._spawn_http_bridge_upstream_reader(session)
    _log_http_bridge_event(
        "reconnect",
        session.key,
        account_id=account.id,
        model=session.request_model,
        detail=f"selected_account_id={account.id}, durable_session_id={session.durable_session_id}",
        cache_key_family=session.key.affinity_kind,
        model_class=_extract_model_class(session.request_model) if session.request_model else None,
    )
