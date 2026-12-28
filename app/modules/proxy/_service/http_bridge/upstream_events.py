from __future__ import annotations

import asyncio
import inspect
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterable
from copy import deepcopy
from dataclasses import replace
from typing import Any, Final, TypeVar, cast

import anyio

from app.core.balancer.types import UpstreamError
from app.core.clients.files import create_file as core_create_file  # noqa: F401
from app.core.clients.files import finalize_file as core_finalize_file  # noqa: F401
from app.core.clients.proxy import CodexControlResponse as CodexControlResponse
from app.core.clients.proxy import (  # noqa: F401
    ImageFetchSession,
    ProxyResponseError,
    UpstreamProxyRouteTrace,
    _as_image_fetch_session,
    _inline_content_images,
    _inline_input_image_urls,
    _ws_transport_payload_budget_bytes,
    filter_inbound_headers,
    pop_compact_timeout_overrides,
    pop_stream_timeout_overrides,
    pop_transcribe_timeout_overrides,
    push_compact_timeout_overrides,
    push_stream_timeout_overrides,
    push_transcribe_timeout_overrides,
)
from app.core.clients.proxy import codex_control_request as core_codex_control_request  # noqa: F401
from app.core.clients.proxy import compact_responses as core_compact_responses  # noqa: F401
from app.core.clients.proxy import transcribe_audio as core_transcribe_audio  # noqa: F401
from app.core.clients.proxy_websocket import (
    UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE,
    UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE,
    UpstreamWebSocketMessage,
    UpstreamWebSocketTransportError,
    is_account_neutral_websocket_error_code,
)
from app.core.clock import REAL_CLOCK, REAL_SCHEDULER, Clock, Scheduler, clock_for, scheduler_for
from app.core.errors import response_failed_event
from app.core.openai.models import OpenAIEvent
from app.core.openai.parsing import (
    _LIFECYCLE_EVENT_TYPES,
    classify_event_type,
    parse_sse_event_payload,
    parse_websocket_event_payload,
    websocket_event_payload_has_finite_numbers,
)
from app.core.resilience.toggles import resolve_resilience_toggles
from app.core.types import JsonValue
from app.core.usage.live_hub import publish_live_usage
from app.core.usage.live_snapshots import EVENT_MARKER, parse_rate_limit_event_text
from app.core.utils.request_id import reset_request_id, set_request_id
from app.core.utils.shared_future import wait_on_shared_future
from app.core.utils.sse import format_sse_event, format_sse_event_from_text
from app.db.models import Account
from app.modules.proxy._service.api_key_usage import (
    _API_KEY_RESERVATION_HEARTBEAT_SECONDS as _API_KEY_RESERVATION_HEARTBEAT_SECONDS,
)
from app.modules.proxy._service.compact import (
    _sticky_key_for_compact_request as _sticky_key_for_compact_request,
)
from app.modules.proxy._service.compact import (
    _sticky_key_from_compact_payload as _sticky_key_from_compact_payload,
)
from app.modules.proxy._service.http_bridge import helpers as _http_bridge_helpers
from app.modules.proxy._service.http_bridge.accepted_replay import (
    _http_bridge_accepted_anchored_replay_candidate,
    _http_bridge_accepted_capacity_retry_allowed,
    _stage_websocket_request_state_for_replay,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL,
    _await_http_bridge_replacement_handoffs,
    _await_task_deferring_cancellation,
    _forget_http_bridge_denied_anchor_fence,
    _http_bridge_abandonment_may_settle_circuit,
    _http_bridge_ambiguous_image_warning,
    _http_bridge_denied_anchor_fence_current_map,
    _http_bridge_denied_anchor_fence_entry,
    _http_bridge_durable_lease_ttl_seconds,
    _http_bridge_event_proves_upstream_liveness,
    _http_bridge_eventless_precreated_deadline,
    _http_bridge_eventless_timeout_message,
    _http_bridge_image_send_is_ambiguous,
    _http_bridge_request_budget_seconds,
    _http_bridge_request_counts_against_queue,
    _http_bridge_request_state_holds_safe_replay,
    _http_bridge_retry_circuit_attempt_selection_for_pending_requests,
    _http_bridge_unclaimed_recovery_checkpoint,
    _log_http_bridge_event,
    _normalize_http_bridge_error_event,
    _record_http_bridge_denied_anchor_fence,
    _record_http_bridge_stuck_retire,
    _record_http_bridge_unmatched_upstream_liveness,
    _schedule_http_bridge_background_cleanup,
    _signal_http_bridge_idle_replay_progress,
)
from app.modules.proxy._service.http_bridge.quarantine import (
    _clear_http_bridge_quarantine,
    _http_bridge_local_failure_fence,
    _http_bridge_quarantine_clear_fence,
    _record_http_bridge_quarantine_eventless_timeout,
    _record_http_bridge_quarantine_wedged_pending,
)
from app.modules.proxy._service.http_bridge.retry_circuit import (
    _HTTP_BRIDGE_RETRY_CIRCUIT_ANCHOR_ABANDONED_DETAIL,
    _HTTP_BRIDGE_RETRY_CIRCUIT_FAILURE_THRESHOLD,
    _POISON_ANCHOR_CAPTURE_UNAVAILABLE,
    _http_bridge_anchor_poison_detail,
)
from app.modules.proxy._service.http_bridge.service_stubs import (
    _assign_websocket_response_id,
    _await_cancelled_task,
    _build_stream_incomplete_terminal_event_for_request,
    _classify_upstream_close,
    _find_websocket_request_state_by_response_id,
    _http_error_status_from_payload,
    _is_account_neutral_transport_drop,
    _is_missing_tool_output_error,
    _is_previous_response_not_found_error,
    _is_response_output_event,
    _is_security_work_authorization_required_error,
    _match_websocket_request_state_for_anonymous_event,
    _matching_websocket_request_states_for_missing_tool_output_error,
    _matching_websocket_request_states_for_previous_response_error,
    _maybe_rewrite_websocket_previous_response_not_found_event,
    _pop_matching_websocket_request_states,
    _pop_terminal_websocket_request_state,
    _prepare_websocket_request_state_for_account_switch,
    _previous_response_id_from_not_found_message,
    _release_websocket_response_create_gate,
    _response_output_item_done_tool_call,
    _rewrite_websocket_continuity_corruption_event,
    _rewrite_websocket_downstream_response_id,
    _rewrite_websocket_previous_response_owner_unavailable_event,
    _rewrite_websocket_suppressed_duplicate_tool_call_completion_event,
    _security_work_advisory_event,
    _service_get_settings,
    _service_get_settings_cache,
    _service_tier_from_event_payload,
    _upstream_websocket_disconnect_message,
    _upstream_websocket_payload_too_large_message,
    _websocket_auth_request_can_switch_account,
    _websocket_downstream_response_id,
    _websocket_event_error_code,
    _websocket_event_error_message,
    _websocket_event_error_param,
    _websocket_event_error_type,
    _websocket_event_upstream_error,
    _websocket_owner_pinned_quota_error_code,
    _websocket_precreated_auth_error_code,
    _websocket_precreated_retry_error_code,
    _websocket_response_id,
)
from app.modules.proxy._service.observability import (
    _hash_identifier as _hash_identifier,
)
from app.modules.proxy._service.observability import (
    _hash_identifier_or_none as _hash_identifier_or_none,
)
from app.modules.proxy._service.observability import (
    _interesting_header_keys as _interesting_header_keys,
)
from app.modules.proxy._service.observability import (
    _tools_hash as _tools_hash,
)
from app.modules.proxy._service.observability import (
    _truncate_identifier as _truncate_identifier,
)
from app.modules.proxy._service.support import (
    _ACCOUNT_MODEL_UNSUPPORTED_ERROR_CODE,
    _ACCOUNT_SELECTION_RECOVERY_DEFAULT_SLEEP_SECONDS,
    _ACCOUNT_SELECTION_RECOVERY_HEARTBEAT_SECONDS,
    _HARD_HTTP_BRIDGE_AFFINITY_KINDS,  # noqa: F401
    _MODEL_OUTPUT_EVENT_TYPES,
    _PENDING_TOOL_CALL_ITEM_TYPES,
    _WEBSOCKET_FULL_REPLAY_WAIT_POLL_SECONDS,  # noqa: F401
    _account_capacity_wait_payload,
    _call_with_supported_optional_kwargs,
    _clear_websocket_deferred_reasoning_downstream_texts,
    _clear_websocket_precreated_replay_fallback,
    _clear_websocket_request_error_overrides,
    _DeferredKeyedStreamHealthPenalty,
    _http_bridge_operation_owner_epoch,
    _HTTPBridgeCompletedDeliveryScope,
    _HTTPBridgeRetryCircuitAttemptSelection,
    _HTTPBridgeSession,
    _mark_response_create_attempt_observed,
    _pop_websocket_deferred_reasoning_downstream_texts,
    _record_completed_output_item_done,
    _record_completed_output_items_from_response_payload,
    _record_response_event,
    _revoke_http_bridge_event_queue,
    _signal_propagated_capacity_startup_ready,
    _signal_propagated_capacity_startup_wait,
    _websocket_request_can_replay_before_visible_output,
    _websocket_should_defer_reasoning_prelude,
    _websocket_unacknowledged_dispatch,
    _WebSocketReceiveTimeout,
    _WebSocketRequestState,
)
from app.modules.proxy._service.support import (
    _websocket_route_log_kwargs as _websocket_route_log_kwargs,
)
from app.modules.proxy._service.warmup import (
    WarmupExecutionData as WarmupExecutionData,
)
from app.modules.proxy._service.warmup import (
    WarmupFailedAccountData as WarmupFailedAccountData,
)
from app.modules.proxy._service.warmup import (
    WarmupSkippedAccountData as WarmupSkippedAccountData,
)
from app.modules.proxy._service.warmup import (
    WarmupSubmittedAccountData as WarmupSubmittedAccountData,
)
from app.modules.proxy._service.warmup import (
    _is_warmup_usage_eligible as _is_warmup_usage_eligible,
)
from app.modules.proxy._service.warmup import (
    _materialize_warmup_account as _materialize_warmup_account,
)
from app.modules.proxy._service.warmup import (
    _snapshot_warmup_account as _snapshot_warmup_account,
)
from app.modules.proxy._service.warmup import (
    _WarmupAccountSnapshot as _WarmupAccountSnapshot,
)
from app.modules.proxy._service.warmup import (
    _WarmupSubmitResult as _WarmupSubmitResult,
)
from app.modules.proxy._service.warmup import (
    _WarmupUsageSnapshot as _WarmupUsageSnapshot,
)
from app.modules.proxy.affinity import (
    _extract_model_class,
)
from app.modules.proxy.complete_transcript import (
    build_complete_replay_payload,
    build_replay_input_snapshot,
    build_unanchored_root_replay_payload,
    derive_replay_input_turn_count,
    items_match_for_echo,
    materialize_output_items_from_events,
    output_item_identities_match,
    output_item_identity,
    output_item_identity_is_valid,
    terminal_output_is_valid,
)
from app.modules.proxy.context_dispatch import record_context_dispatch
from app.modules.proxy.continuity import is_http_bridge_account_neutral_replay
from app.modules.proxy.durable_bridge_repository import (
    DURABLE_BRIDGE_TRANSCRIPT_REJECTED,
    DurableBridgeOperationSnapshot,
    durable_bridge_api_key_scope,
)
from app.modules.proxy.helpers import (
    _normalize_error_code,
    is_upstream_model_capacity_error,
)
from app.modules.proxy.replay_safety import durable_tool_call_identity
from app.modules.proxy.tool_call_dedupe import (
    mark_duplicate_tool_call_downstream_event,
    rewrite_parallel_tool_call_text,
)
from app.modules.proxy.tool_call_dedupe import (
    response_id_from_payload as tool_call_response_id_from_payload,
)

logger = logging.getLogger("app.modules.proxy.service")


_HTTP_BRIDGE_RECOVERY_SETTLEMENT_RETRY_DELAYS = (
    0.25,
    0.5,
    1.0,
    2.0,
    4.0,
    8.0,
    15.0,
    30.0,
    60.0,
    120.0,
)
_HTTP_BRIDGE_RECOVERY_SETTLEMENT_LEASE_REFRESH_INTERVAL_SECONDS = 10.0
_HTTP_BRIDGE_DENIED_ANCHOR_CLEAR_RETRY_DELAYS = (
    0.25,
    0.5,
    1.0,
    2.0,
    4.0,
    8.0,
    15.0,
    30.0,
    60.0,
)
# A single missing response.created is not proof that an account is bad: the
# upstream may have accepted the request while the transport was silent. Only
# repeated failures on separate bridge retirements are allowed to influence
# account routing, and the signal expires quickly so a transient upstream
# incident does not permanently drain an account.
_HTTP_BRIDGE_ACCOUNT_TIMEOUT_WINDOW_SECONDS = 300.0
_HTTP_BRIDGE_ACCOUNT_TIMEOUT_EJECTION_THRESHOLD = 3


async def _record_http_bridge_account_timeout_signal(
    service: Any,
    session: "_HTTPBridgeSession",
    *,
    detail: str = _HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL,
    account: Any = None,
) -> None:
    """Drain an account after repeated eventless upstream failures.

    This is deliberately separate from the per-session retry circuit. A
    timeout or abrupt eventless transport drop cannot be replayed safely for a
    continuity-bound turn, but three independent eventless failures are enough
    evidence to keep *new* turns away from that account until its normal
    health probe succeeds.
    """

    account = account if account is not None else session.account
    account_id = account.id
    now = clock_for(service).monotonic()
    async with service._http_bridge_account_timeout_lock:
        failures = service._http_bridge_account_timeout_failures.setdefault(account_id, [])
        failures[:] = [
            timestamp for timestamp in failures if now - timestamp < _HTTP_BRIDGE_ACCOUNT_TIMEOUT_WINDOW_SECONDS
        ]
        failures.append(now)
        if len(failures) < _HTTP_BRIDGE_ACCOUNT_TIMEOUT_EJECTION_THRESHOLD:
            return
        # Start a fresh evidence window after applying one health penalty. A
        # continuously failing account should be re-evaluated by normal
        # health-tier logic, not receive an unbounded error-count increase from
        # every pending request on one broken socket.
        failures.clear()

    try:
        # Health-tier draining starts at two transient errors. Apply exactly
        # that minimum penalty so one threshold event actually removes the
        # account from normal routing without over-counting the incident.
        await service._load_balancer.record_errors(account, 2)
    except Exception:
        logger.warning(
            "Failed to record repeated HTTP bridge account timeout account_id=%s",
            account_id,
            exc_info=True,
        )
    else:
        logger.warning(
            "HTTP bridge account temporarily drained after repeated eventless upstream failures "
            "account_id=%s detail=%s threshold=%s window_seconds=%.0f",
            account_id,
            detail,
            _HTTP_BRIDGE_ACCOUNT_TIMEOUT_EJECTION_THRESHOLD,
            _HTTP_BRIDGE_ACCOUNT_TIMEOUT_WINDOW_SECONDS,
        )


def _remaining_http_bridge_handoff_wait_seconds(service: Any, request_state: Any) -> float | None:
    deadline = getattr(request_state, "bridge_request_deadline", None)
    if not isinstance(deadline, (int, float)):
        return None
    return max(0.0, float(deadline) - clock_for(service).monotonic())


# Bound the persisted terminal output transcript per operation so a long
# response cannot exhaust the database.  An over-bound capture is dropped
# (fail-closed), never truncated: a partial transcript must never be marked
# complete.
_HTTP_BRIDGE_COMPLETE_TRANSCRIPT_MAX_BYTES: Final = 8 * 1024 * 1024


def _http_bridge_transcript_capture_enabled(settings: Any | None = None) -> bool:
    """Return whether the gated transcript-core capture writer is enabled.

    Default off: the transcript-core columns stay unwired until an operator
    explicitly opts in, because captured transcripts retain sensitive
    prompt/output content.
    """
    settings = settings or _service_get_settings()
    return bool(getattr(settings, "http_responses_session_bridge_complete_transcript_capture_enabled", False))


def _http_bridge_transcript_recovery_enabled(settings: Any | None = None) -> bool:
    """Return whether the gated transcript-core recovery reader is enabled.

    Default off: the recovery reader dispatches a server-constructed replay
    body without a client-visible anchor, so it stays an explicit operator
    opt-in. The unsafe partial-replay path is deliberately out of scope for
    this flag; it ships later behind its own independent gate.
    """
    settings = settings or _service_get_settings()
    return bool(getattr(settings, "http_responses_session_bridge_complete_transcript_recovery_enabled", False))


def _http_bridge_transcript_persistence_enabled(settings: Any | None = None) -> bool:
    """Return whether transcript persistence (capture or recovery) is enabled.

    The replay snapshot written for recovery summarizes the same terminal
    output the capture writer persists, so one combined gate keeps the two
    writers consistent: enabling recovery also collects the output the
    snapshot needs, and enabling capture keeps writing output without it.
    """
    return _http_bridge_transcript_capture_enabled(settings) or _http_bridge_transcript_recovery_enabled(settings)


def _record_http_bridge_response_output(
    request_state: _WebSocketRequestState,
    *,
    event_type: str | None,
    payload: dict[str, JsonValue] | None,
) -> None:
    """Capture the canonical terminal output for durable transcript replay.

    Fail-closed by construction: any malformed lifecycle frame, duplicate
    output index, identity mismatch, or unfinished added item marks the
    operation's transcript invalid instead of persisting a partial view.
    Collection is a no-op unless the gated transcript persistence (capture
    or recovery) is enabled, so the default-off release never touches the
    hot relay path.
    """
    if not _http_bridge_transcript_persistence_enabled():
        return
    if not isinstance(payload, dict):
        return
    if event_type in {"response.output_item.added", "response.output_item.done", "response.completed"} and (
        request_state.response_output_items_complete or request_state.response_output_items_event_invalid
    ):
        request_state.response_output_items_event_invalid = True
        request_state.response_output_items_complete = False
        request_state.response_output_items = []
        return
    if event_type == "response.output_item.added":
        output_index = payload.get("output_index")
        item = payload.get("item")
        if type(output_index) is not int or output_index < 0 or not isinstance(item, dict):
            request_state.response_output_items_event_invalid = True
            return
        if not output_item_identity_is_valid(output_item_identity(item)):
            request_state.response_output_items_event_invalid = True
            return
        if (
            output_index in request_state.response_output_item_added_indexes
            or output_index in request_state.response_output_items_by_index
        ):
            request_state.response_output_items_event_invalid = True
            return
        request_state.response_output_item_added_indexes.add(output_index)
        request_state.response_output_item_added_identities[output_index] = output_item_identity(item)
        return
    if event_type == "response.output_item.done":
        output_index = payload.get("output_index")
        item = payload.get("item")
        if type(output_index) is not int or output_index < 0 or not isinstance(item, dict):
            request_state.response_output_items_event_invalid = True
            return
        if not output_item_identity_is_valid(output_item_identity(item)):
            request_state.response_output_items_event_invalid = True
            return
        if output_index in request_state.response_output_items_by_index:
            request_state.response_output_items_event_invalid = True
            return
        added_identities = request_state.response_output_item_added_identities
        if output_index in added_identities and not output_item_identities_match(
            added_identities[output_index], output_item_identity(item)
        ):
            request_state.response_output_items_event_invalid = True
            return
        request_state.response_output_items_by_index[output_index] = cast(JsonValue, deepcopy(item))
        return
    if event_type != "response.completed":
        return
    unfinished_added_indexes = request_state.response_output_item_added_indexes.difference(
        request_state.response_output_items_by_index
    )
    if unfinished_added_indexes or request_state.response_output_items_event_invalid:
        request_state.response_output_items = []
        request_state.response_output_items_complete = False
        request_state.response_output_items_event_invalid = True
        return
    response = payload.get("response")
    if not terminal_output_is_valid(response):
        request_state.response_output_items = []
        request_state.response_output_items_complete = False
        request_state.response_output_items_event_invalid = True
        return
    output = response.get("output") if isinstance(response, dict) else None
    if not isinstance(output, list) or not all(isinstance(item, dict) for item in output):
        if request_state.response_output_items_by_index:
            output_indexes = sorted(request_state.response_output_items_by_index)
            if output_indexes != list(range(len(output_indexes))):
                request_state.response_output_items = []
                request_state.response_output_items_complete = False
                request_state.response_output_items_event_invalid = True
                return
            request_state.response_output_items = [
                request_state.response_output_items_by_index[index] for index in output_indexes
            ]
            request_state.response_output_items_complete = not request_state.response_output_items_event_invalid
            return
        # An absent/partial output must never be mistaken for a complete
        # transcript. The operation will remain fail-closed for reconstruction.
        request_state.response_output_items = []
        request_state.response_output_items_complete = False
        request_state.response_output_items_event_invalid = True
        return
    if request_state.response_output_items_by_index:
        output_indexes = sorted(request_state.response_output_items_by_index)
        if output_indexes != list(range(len(output_indexes))):
            request_state.response_output_items = []
            request_state.response_output_items_complete = False
            request_state.response_output_items_event_invalid = True
            return
    if output and request_state.response_output_items_by_index:
        indexed_output = [
            request_state.response_output_items_by_index[index]
            for index in sorted(request_state.response_output_items_by_index)
        ]
        if len(output) != len(indexed_output) or any(
            not isinstance(indexed_item, dict)
            or not isinstance(terminal_item, dict)
            or not output_item_identities_match(output_item_identity(indexed_item), output_item_identity(terminal_item))
            or not output_item_identities_match(output_item_identity(terminal_item), output_item_identity(indexed_item))
            or not items_match_for_echo(terminal_item, indexed_item)
            for terminal_item, indexed_item in zip(output, indexed_output)
        ):
            request_state.response_output_items = []
            request_state.response_output_items_complete = False
            request_state.response_output_items_event_invalid = True
            return
    if output == [] and request_state.response_output_items_by_index:
        if not request_state.response_output_items_event_invalid:
            request_state.response_output_items = [
                request_state.response_output_items_by_index[index]
                for index in sorted(request_state.response_output_items_by_index)
            ]
            request_state.response_output_items_complete = True
            return
        request_state.response_output_items = []
        request_state.response_output_items_complete = False
        return
    request_state.response_output_items = cast(list[JsonValue], deepcopy(output))
    request_state.response_output_items_complete = True


async def _get_http_bridge_operation_snapshot(service: Any, operation_id: str) -> Any | None:
    """Read the durable operation snapshot (None when the read fails)."""
    get_operation = getattr(getattr(service, "_durable_bridge", None), "get_operation", None)
    if not callable(get_operation):
        return None
    try:
        return await get_operation(operation_id=operation_id)
    except Exception:
        logger.warning(
            "Failed to read HTTP bridge operation snapshot operation_id=%s",
            operation_id,
            exc_info=True,
        )
        return None


async def _get_http_bridge_operation_event_spool(service: Any, operation_id: str) -> list[str]:
    """Read the durable event spool (empty when the read fails or is unavailable)."""
    get_operation_events = getattr(getattr(service, "_durable_bridge", None), "get_operation_events", None)
    if not callable(get_operation_events):
        return []
    try:
        return list(await get_operation_events(operation_id=operation_id))
    except Exception:
        logger.warning(
            "Failed to read HTTP bridge operation event spool operation_id=%s",
            operation_id,
            exc_info=True,
        )
        return []


async def _update_http_bridge_operation_state(
    service: Any,
    session: "_HTTPBridgeSession",
    request_state: Any,
    *,
    state: str,
    response_id: str | None = None,
) -> None:
    """Persist operation outcome without allowing journaling to break streaming."""
    operation_id = getattr(request_state, "operation_id", None)
    session_id = getattr(session, "durable_session_id", None)
    owner_epoch = _http_bridge_operation_owner_epoch(session)
    update_operation = getattr(getattr(service, "_durable_bridge", None), "update_operation", None)
    if not operation_id or session_id is None or owner_epoch is None or not callable(update_operation):
        return
    try:
        marked = await update_operation(
            operation_id=operation_id,
            session_id=session_id,
            instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
            owner_epoch=owner_epoch,
            state=state,
            response_id=response_id,
        )
        if not marked:
            remaining_budget = _remaining_http_bridge_handoff_wait_seconds(service, request_state)
            if remaining_budget is None or remaining_budget > 0.0:
                await _await_http_bridge_replacement_handoffs(
                    session,
                    timeout=remaining_budget,
                    scheduler=scheduler_for(service),
                )
                refreshed_epoch = _http_bridge_operation_owner_epoch(session)
                if isinstance(refreshed_epoch, int) and refreshed_epoch > owner_epoch:
                    owner_epoch = refreshed_epoch
                    marked = await update_operation(
                        operation_id=operation_id,
                        session_id=session_id,
                        instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                        owner_epoch=owner_epoch,
                        state=state,
                        response_id=response_id,
                    )
        if marked and response_id is not None:
            request_state.operation_persisted_response_id = response_id
            _signal_http_bridge_idle_replay_progress(request_state)
        if not marked:
            logger.info(
                "HTTP bridge operation outcome owner fence rejected operation_id=%s state=%s",
                operation_id,
                state,
            )
    except Exception:
        logger.warning(
            "Failed to persist HTTP bridge operation outcome operation_id=%s state=%s",
            operation_id,
            state,
            exc_info=True,
        )


async def _persist_http_bridge_complete_transcript(
    service: Any,
    session: "_HTTPBridgeSession",
    request_state: Any,
    *,
    operation_id: str,
    session_id: str,
    owner_epoch: int,
    response_id: str | None = None,
) -> None:
    """Persist complete transcript output after spool finalization commits.

    This helper is strictly best-effort and runs outside terminal delivery.
    It requires a readable operation snapshot whose ``event_spool_complete`` is
    ``True``; missing or unreadable snapshots are never treated as complete.
    While the gated recovery reader is enabled it also persists the bounded,
    self-contained replay input snapshot the reader reconstructs a recovery
    replay from.
    """
    if not _http_bridge_transcript_persistence_enabled():
        return
    update_operation = getattr(getattr(service, "_durable_bridge", None), "update_operation", None)
    if not operation_id or not callable(update_operation):
        return
    try:
        operation = await _get_http_bridge_operation_snapshot(service, operation_id)
        if operation is None or not operation.event_spool_complete:
            return
        response_output_items = list(getattr(request_state, "response_output_items", None) or [])
        response_output_items_complete = bool(getattr(request_state, "response_output_items_complete", False))
        request_model = getattr(request_state, "model", None)
        request_model_class = _extract_model_class(request_model) if isinstance(request_model, str) else None
        if not response_output_items and not getattr(request_state, "response_output_items_event_invalid", False):
            # Some streams leave the terminal output empty and carry the
            # canonical items in the spooled output_item.done events.
            # Materialize that representation before persisting.
            event_spool = await _get_http_bridge_operation_event_spool(service, operation_id)
            if event_spool:
                materialized_output = materialize_output_items_from_events(event_spool)
                if materialized_output is not None:
                    response_output_items = materialized_output
                    response_output_items_complete = True
                    _log_http_bridge_event(
                        "complete_transcript_output_materialized",
                        session.key,
                        account_id=session.account.id,
                        model=request_model,
                        detail=f"items={len(materialized_output)}",
                        cache_key_family=session.key.affinity_kind,
                        model_class=request_model_class,
                    )
        if not (response_output_items_complete and response_output_items):
            return
        serialized = json.dumps(response_output_items, ensure_ascii=True, separators=(",", ":"))
        serialized_bytes = len(serialized.encode("utf-8"))
        if serialized_bytes > _HTTP_BRIDGE_COMPLETE_TRANSCRIPT_MAX_BYTES:
            _log_http_bridge_event(
                "complete_transcript_output_dropped",
                session.key,
                account_id=session.account.id,
                model=request_model,
                detail=f"bytes={serialized_bytes}",
                cache_key_family=session.key.affinity_kind,
                model_class=request_model_class,
            )
            return
        settings = _service_get_settings()
        response_replay_input_json: str | None = None
        response_replay_input_complete = False
        response_replay_input_turn_count = 0
        if _http_bridge_transcript_recovery_enabled(settings):
            (
                response_replay_input_json,
                response_replay_input_complete,
                response_replay_input_turn_count,
            ) = await _build_http_bridge_replay_input_snapshot(
                service,
                session,
                request_state,
                operation_id=operation_id,
                request_text=getattr(request_state, "request_text", None),
                serialized_output_json=serialized,
            )
        update_kwargs: dict[str, Any] = {
            "operation_id": operation_id,
            "session_id": session_id,
            "instance_id": settings.http_responses_session_bridge_instance_id,
            "owner_epoch": owner_epoch,
            "state": "completed",
            "response_id": response_id,
            "response_output_items_json": serialized,
            "response_output_items_complete": True,
        }
        if response_replay_input_json is not None:
            update_kwargs["response_replay_input_json"] = response_replay_input_json
            update_kwargs["response_replay_input_complete"] = response_replay_input_complete
            update_kwargs["response_replay_input_turn_count"] = response_replay_input_turn_count
        elif response_replay_input_turn_count > 0:
            # Retain a positive over-bound marker so the reader rejects the
            # unsnapshotted root instead of treating it as one represented
            # turn and bypassing ``max_turns``.
            update_kwargs["response_replay_input_turn_count"] = response_replay_input_turn_count
        marked = await update_operation(**update_kwargs)
        if not marked:
            remaining_budget = _remaining_http_bridge_handoff_wait_seconds(service, request_state)
            if remaining_budget is None or remaining_budget > 0.0:
                await _await_http_bridge_replacement_handoffs(
                    session,
                    timeout=remaining_budget,
                    scheduler=scheduler_for(service),
                )
                refreshed_epoch = _http_bridge_operation_owner_epoch(session)
                if isinstance(refreshed_epoch, int) and refreshed_epoch > owner_epoch:
                    owner_epoch = refreshed_epoch
                    retry_kwargs = dict(update_kwargs)
                    retry_kwargs["owner_epoch"] = owner_epoch
                    marked = await update_operation(**retry_kwargs)
        if marked:
            _log_http_bridge_event(
                "complete_transcript_output_captured",
                session.key,
                account_id=session.account.id,
                model=request_model,
                detail=f"items={len(response_output_items)}",
                cache_key_family=session.key.affinity_kind,
                model_class=request_model_class,
            )
        else:
            logger.info(
                "HTTP bridge complete transcript capture rejected operation_id=%s",
                operation_id,
            )
    except Exception:
        logger.debug(
            "Failed to persist HTTP bridge complete transcript operation_id=%s",
            operation_id,
            exc_info=True,
        )


async def _build_http_bridge_replay_input_snapshot(
    service: Any,
    session: "_HTTPBridgeSession",
    request_state: Any,
    *,
    operation_id: str,
    request_text: str | None,
    serialized_output_json: str,
) -> tuple[str | None, bool, int]:
    """Build the bounded replay-input snapshot for one completed turn.

    Returns ``(snapshot_json, complete, represented_turn_count)``.  A
    snapshot is best effort: a missing parent transcript, an over-bound or
    unprovable represented-turn depth, or any construction failure yields
    ``(None, False, <marker>)`` so the terminal output still persists and
    the reader fails closed on the unsnapshotted root.
    """
    settings = _service_get_settings()
    max_input_items = int(getattr(settings, "http_responses_session_bridge_complete_transcript_max_input_items", 4096))
    max_bytes = int(getattr(settings, "http_responses_session_bridge_complete_transcript_max_bytes", 8 * 1024 * 1024))
    max_turns = int(getattr(settings, "http_responses_session_bridge_complete_transcript_max_turns", 256))
    request_model = getattr(request_state, "model", None)
    model_class = _extract_model_class(request_model) if isinstance(request_model, str) else None
    recovered_turn_count = int(getattr(request_state, "recovery_replay_turn_count", 0))
    parent_response_id = getattr(request_state, "operation_parent_response_id", None) or getattr(
        request_state, "previous_response_id", None
    )
    parent_turns: list[Any] = []
    parent_transcript_available = not bool(parent_response_id)
    try:
        if request_text and parent_response_id:
            get_transcript = getattr(getattr(service, "_durable_bridge", None), "get_complete_transcript", None)
            if callable(get_transcript):
                resolved_parent_turns = await get_transcript(
                    response_id=parent_response_id,
                    max_turns=max_turns,
                    max_bytes=max_bytes,
                    api_key_scope=durable_bridge_api_key_scope(
                        getattr(getattr(session, "key", None), "api_key_id", None)
                    ),
                )
                # Only a concrete turn list carries a usable parent chain. An
                # absent (``None``) or control-rejected (sentinel) result both
                # mean no parent transcript is available for the snapshot.
                parent_turns = resolved_parent_turns if isinstance(resolved_parent_turns, list) else []
                parent_transcript_available = bool(parent_turns)
        if not request_text:
            return None, False, 0
        if parent_transcript_available:
            snapshot = build_replay_input_snapshot(
                parent_turns,
                request_text=request_text,
                response_output_items_json=serialized_output_json,
                max_input_items=max_input_items,
                max_bytes=max_bytes,
            )
        else:
            snapshot = None
    except Exception:
        logger.warning(
            "Failed to build HTTP bridge replay snapshot operation_id=%s",
            operation_id,
            exc_info=True,
        )
        return None, False, 0
    if snapshot is None:
        return None, False, 0
    derived_root_turn_count: int | None = None
    if recovered_turn_count == 0 and not parent_turns and not parent_response_id:
        derived_root_turn_count = derive_replay_input_turn_count(request_text)
    unknown_root_depth = recovered_turn_count < 0 or (
        recovered_turn_count == 0 and not parent_turns and not parent_response_id and derived_root_turn_count is None
    )
    if unknown_root_depth:
        # A client-supplied root history has no trustworthy represented-turn
        # count. Keep the terminal output, but never persist a replay snapshot
        # that claims it contains only the replacement turn.
        _log_http_bridge_event(
            "complete_transcript_replay_snapshot_skipped",
            session.key,
            account_id=session.account.id,
            model=request_model,
            detail="represented_turn_count_unknown",
            cache_key_family=session.key.affinity_kind,
            model_class=model_class,
        )
        return None, False, 0
    represented_turn_count = max(0, recovered_turn_count)
    if represented_turn_count:
        # A recovery replay contains the completed ancestor turns; the
        # operation being persisted is one more represented turn.
        response_replay_input_turn_count = represented_turn_count + 1
    elif derived_root_turn_count is not None:
        response_replay_input_turn_count = derived_root_turn_count
    else:
        response_replay_input_turn_count = (
            sum(max(1, int(getattr(turn, "represented_turn_count", 1))) for turn in parent_turns) + 1
        )
    if response_replay_input_turn_count > max_turns:
        _log_http_bridge_event(
            "complete_transcript_replay_snapshot_skipped",
            session.key,
            account_id=session.account.id,
            model=request_model,
            detail=f"represented_turns={response_replay_input_turn_count};max_turns={max_turns}",
            cache_key_family=session.key.affinity_kind,
            model_class=model_class,
        )
        # Retain the over-bound marker; the snapshot itself is omitted.
        return None, False, response_replay_input_turn_count
    _log_http_bridge_event(
        "complete_transcript_replay_snapshot_persisted",
        session.key,
        account_id=session.account.id,
        model=request_model,
        detail=f"bytes={len(snapshot.encode('utf-8'))}",
        cache_key_family=session.key.affinity_kind,
        model_class=model_class,
    )
    return snapshot, True, response_replay_input_turn_count


def _schedule_http_bridge_complete_transcript_capture(
    scheduler: Scheduler,
    service: Any,
    session: "_HTTPBridgeSession",
    request_state: Any,
    *,
    operation_id: str,
    session_id: str,
    owner_epoch: int,
    response_id: str | None = None,
) -> None:
    task = scheduler.create_task(
        _persist_http_bridge_complete_transcript(
            service,
            session,
            request_state,
            operation_id=operation_id,
            session_id=session_id,
            owner_epoch=owner_epoch,
            response_id=response_id,
        ),
        name=f"http-bridge-transcript-capture-{operation_id}",
    )

    def _consume_capture_task(completed: asyncio.Task[None]) -> None:
        if completed.cancelled():
            return
        try:
            completed.result()
        except Exception:
            logger.debug(
                "Detached HTTP bridge transcript capture task failed operation_id=%s",
                operation_id,
                exc_info=True,
            )

    task.add_done_callback(_consume_capture_task)


async def _try_complete_transcript_recovery(
    service: Any,
    session: "_HTTPBridgeSession",
    request_state: "_WebSocketRequestState",
) -> bool:
    """Retry a stale anchor using a durable, complete transcript when enabled.

    The replay is constructed only from durably captured request bodies and
    terminal output items, validated by the account-neutral replay
    validators, and dispatched through the same bounded fresh-upstream retry
    path as every other server-side replay. Every failure leaves the request
    on the ordinary fail-closed stale-anchor handling.
    """
    settings = _service_get_settings()
    if not _http_bridge_transcript_recovery_enabled(settings):
        return False
    previous_response_id = request_state.previous_response_id
    recovery_anchor = previous_response_id or getattr(request_state, "complete_transcript_recovery_anchor", None)
    root_recovery = bool(
        previous_response_id is None
        and recovery_anchor
        and getattr(request_state, "replay_count", 0) == 0
        and getattr(request_state, "request_text", None)
        and getattr(request_state, "operation_id", None)
        and getattr(request_state, "operation_registered", False)
        and getattr(request_state, "operation_dispatched", False)
    )
    if not recovery_anchor or not request_state.request_text:
        return False
    # A stale-anchor error is only safe to replay when this attempt has not
    # already emitted response progress. Preserve the evidence instead of
    # resetting it and accidentally passing the eventless retry guard.
    if (
        request_state.response_event_count > 0
        or getattr(request_state, "replay_count", 0) > 0
        or (previous_response_id is None and getattr(request_state, "replay_count", 0) == 0 and not root_recovery)
        or (root_recovery and getattr(request_state, "complete_transcript_recovery_count", 0) >= 1)
        or request_state.upstream_model_output_seen
        or request_state.downstream_visible
        or request_state.last_downstream_sequence_number is not None
    ):
        return False
    if session.key.strength == "hard":
        get_retry_circuit_generation = getattr(service, "_http_bridge_retry_circuit_generation", None)
        if not callable(get_retry_circuit_generation):
            return False
        try:
            generation_captured, generation = await get_retry_circuit_generation(session)
        except Exception:
            logger.warning(
                "Complete HTTP bridge transcript recovery circuit lookup failed request_id=%s",
                request_state.request_id,
                exc_info=True,
            )
            return False
        if not generation_captured:
            return False
        request_state.verified_stale_anchor_retry_circuit_generation_captured = True
        request_state.verified_stale_anchor_retry_circuit_key = session.key
        request_state.verified_stale_anchor_retry_circuit_generation = generation
    get_transcript = getattr(getattr(service, "_durable_bridge", None), "get_complete_transcript", None)
    if not callable(get_transcript):
        return False
    replay_turn_count = 0
    replay_text: str | None = None
    try:
        transcript = await get_transcript(
            response_id=recovery_anchor,
            max_turns=int(getattr(settings, "http_responses_session_bridge_complete_transcript_max_turns", 256)),
            max_bytes=int(
                getattr(settings, "http_responses_session_bridge_complete_transcript_max_bytes", 8 * 1024 * 1024)
            ),
            api_key_scope=durable_bridge_api_key_scope(session.key.api_key_id),
        )
        max_input_items = int(
            getattr(settings, "http_responses_session_bridge_complete_transcript_max_input_items", 4096)
        )
        max_turns = int(getattr(settings, "http_responses_session_bridge_complete_transcript_max_turns", 256))
        max_bytes = int(
            getattr(settings, "http_responses_session_bridge_complete_transcript_max_bytes", 8 * 1024 * 1024)
        )
        # Distinguish a genuinely absent legacy transcript (``None``) from a
        # chain a recovery control rejected (the sentinel). A rejected chain
        # means the durable reader declined to replay the very history the
        # client root would replace, so the client-root fallback MUST NOT run;
        # only an absent chain leaves the root as a usable recovery source.
        transcript_rejected = transcript is DURABLE_BRIDGE_TRANSCRIPT_REJECTED
        turns = transcript if isinstance(transcript, list) else []
        if turns:
            replay_turn_count = sum(max(1, int(getattr(turn, "represented_turn_count", 1))) for turn in turns)
            if replay_turn_count + 1 <= max_turns:
                replay_text = build_complete_replay_payload(
                    turns,
                    continuation_request_text=request_state.request_text,
                    allow_unanchored_continuation=root_recovery,
                    max_input_items=max_input_items,
                    max_bytes=max_bytes,
                )
        elif root_recovery and not transcript_rejected:
            # The client supplied a complete root snapshot, but its
            # historical turn depth is not durable or independently
            # verifiable. Keep that unknown depth explicit so terminal
            # persistence cannot record an under-counted replay snapshot.
            root_turn_count = derive_replay_input_turn_count(request_state.request_text)
            replay_turn_count = root_turn_count - 1 if root_turn_count is not None else -1
            # Sessions created before durable transcript persistence may have
            # no completed operation chain at all.  A client-supplied root is
            # usable only when its complete history has a trustworthy depth
            # within the configured bound; otherwise fail closed before
            # constructing or dispatching the replay.
            if root_turn_count is not None and root_turn_count <= max_turns:
                replay_text = build_unanchored_root_replay_payload(
                    request_state.request_text,
                    max_input_items=max_input_items,
                    max_bytes=max_bytes,
                )
            else:
                replay_text = None
            if replay_text is not None:
                _log_http_bridge_event(
                    "complete_transcript_recovery_client_snapshot",
                    session.key,
                    account_id=session.account.id,
                    model=session.request_model,
                    detail="transcript_not_found_or_incomplete",
                    cache_key_family=session.key.affinity_kind,
                    model_class=_extract_model_class(session.request_model) if session.request_model else None,
                )
        else:
            replay_text = None
        if not turns and replay_text is None:
            detail = (
                "transcript_rejected_by_recovery_control"
                if transcript_rejected
                else "transcript_not_found_or_incomplete"
            )
            _log_http_bridge_event(
                "complete_transcript_recovery_ineligible",
                session.key,
                account_id=session.account.id,
                model=session.request_model,
                detail=detail,
                cache_key_family=session.key.affinity_kind,
                model_class=_extract_model_class(session.request_model) if session.request_model else None,
            )
            return False
    except Exception:
        logger.warning(
            "Complete HTTP bridge transcript recovery lookup failed request_id=%s",
            request_state.request_id,
            exc_info=True,
        )
        return False
    if not replay_text:
        _log_http_bridge_event(
            "complete_transcript_recovery_ineligible",
            session.key,
            account_id=session.account.id,
            model=session.request_model,
            detail="transcript_reconstruction_failed",
            cache_key_family=session.key.affinity_kind,
            model_class=_extract_model_class(session.request_model) if session.request_model else None,
        )
        return False

    operation_id = request_state.operation_id
    operation_fingerprint = request_state.operation_fingerprint
    rebind_operation = getattr(
        getattr(service, "_durable_bridge", None),
        "rebind_operation_for_complete_transcript",
        None,
    )
    if (
        not isinstance(operation_id, str)
        or not operation_id
        or not isinstance(operation_fingerprint, str)
        or not operation_fingerprint
        or not callable(rebind_operation)
        or session.durable_session_id is None
        or session.durable_owner_epoch is None
    ):
        return False

    async def rollback_rebound_operation(rebound_operation: DurableBridgeOperationSnapshot) -> bool:
        """Undo a durable rebind when dispatch never starts."""
        rollback_operation = getattr(
            getattr(service, "_durable_bridge", None),
            "rollback_operation_before_dispatch",
            None,
        )
        if not callable(rollback_operation):
            logger.warning(
                "Complete HTTP bridge transcript recovery rollback is unavailable request_id=%s",
                request_state.request_id,
            )
            return False
        try:
            rolled_back = bool(
                await rollback_operation(
                    operation_id=operation_id,
                    session_id=session.durable_session_id,
                    instance_id=settings.http_responses_session_bridge_instance_id,
                    owner_epoch=session.durable_owner_epoch,
                    restore_rebound=True,
                    rebound_from_session_id=rebound_operation.rebound_from_session_id,
                    rebound_from_account_id=rebound_operation.rebound_from_account_id,
                    rebound_from_model=rebound_operation.rebound_from_model,
                    rebound_from_parent_response_id=rebound_operation.rebound_from_parent_response_id,
                    rebound_from_request_text=rebound_operation.rebound_from_request_text,
                    expected_recovery_dispatch_count=expected_recovery_dispatch_count,
                    # Fence the refund to the claim token this attempt's
                    # rebind committed.  When the snapshot carries no token
                    # (older fake rows) the fence stays ``None`` and the
                    # generation-count CAS alone fences the refund.
                    rebind_claim_id=getattr(rebound_operation, "rebind_claim_id", None),
                )
            )
            return rolled_back
        except Exception:
            logger.warning(
                "Complete HTTP bridge transcript recovery rollback failed request_id=%s",
                request_state.request_id,
                exc_info=True,
            )
            return False

    async def recovery_claimed_by_concurrent_call() -> bool:
        """Detect a competing recovery that won the durable CAS claim."""
        lookup_sessions = getattr(getattr(service, "_durable_bridge", None), "lookup_sessions", None)
        if not callable(lookup_sessions) or session.durable_session_id is None:
            return False
        try:
            durable_sessions = await lookup_sessions(session_ids=[session.durable_session_id])
        except Exception:
            return False
        if len(durable_sessions) != 1:
            return False
        current_session = durable_sessions[0]
        if (
            getattr(current_session, "session_id", None) != session.durable_session_id
            or getattr(current_session, "owner_instance_id", None)
            != getattr(settings, "http_responses_session_bridge_instance_id", None)
            or getattr(current_session, "owner_epoch", None) != session.durable_owner_epoch
        ):
            return False
        get_operation = getattr(getattr(service, "_durable_bridge", None), "get_operation", None)
        if not callable(get_operation):
            return False
        try:
            current_operation = await get_operation(operation_id=operation_id)
        except Exception:
            return False
        # The winning replacement may already have settled by the time the
        # losing observer finishes its lookup.  The generation advance plus
        # local ownership is the claim proof; terminal state is not a reason
        # to clear the winner's shared registration.
        return bool(
            current_operation is not None
            and getattr(current_operation, "recovery_dispatch_count", 0) > expected_recovery_dispatch_count
        )

    # Capture the admitted operation generation before any awaited lookup.
    # A concurrent recovery must CAS the same generation observed here; it
    # must not read a winner's already-advanced generation and dispatch again.
    original_operation = await _get_http_bridge_operation_snapshot(service, operation_id)
    if original_operation is None:
        return False
    expected_recovery_dispatch_count = int(getattr(original_operation, "recovery_dispatch_count", 0))
    # Durable claim token for this recovery attempt.  The rebind writes it to
    # the operation row; every compensation this attempt runs presents it so
    # a losing caller that never committed cannot refund the winner's
    # generation (the generation-count CAS alone cannot prove which attempt
    # committed the generation when the rebind raises before the row read).
    rebind_claim_id = str(uuid.uuid4())

    rebind_task = scheduler_for(service).create_task(
        rebind_operation(
            operation_id=operation_id,
            session_id=session.durable_session_id,
            instance_id=settings.http_responses_session_bridge_instance_id,
            owner_epoch=session.durable_owner_epoch,
            account_id=session.account.id,
            model=request_state.model,
            request_text=replay_text,
            expected_recovery_dispatch_count=expected_recovery_dispatch_count,
            rebind_claim_id=rebind_claim_id,
        )
    )
    try:
        rebound_operation, rebind_cancellation = await _await_task_deferring_cancellation(rebind_task)
    except asyncio.CancelledError:
        # If the rebind task itself was cancelled, it did not return a
        # committed snapshot that can prove ownership of a durable mutation.
        # Do not compensate another recovery's generation without that proof.
        raise
    except Exception:
        # The rebind may have committed before its response was lost. Roll it
        # back under the owner fence instead of mistaking our own generation
        # advance for a competing recovery and suppressing the retry.
        if (
            original_operation.recovery_dispatch_count == expected_recovery_dispatch_count
            and original_operation.session_id == session.durable_session_id
        ):
            rollback_snapshot = replace(
                original_operation,
                rebound_from_session_id=original_operation.session_id,
                rebound_from_account_id=original_operation.account_id,
                rebound_from_model=original_operation.model,
                rebound_from_parent_response_id=original_operation.parent_response_id,
                rebound_from_request_text=original_operation.request_text,
                # Present THIS attempt's claim token, not the pre-rebind
                # snapshot's stale token: if our rebind committed before its
                # response was lost the row carries the new token and only
                # that token matches. If our rebind never committed the token
                # cannot match a concurrent winner's row, so the loser's
                # compensation fails closed instead of refunding the winner's
                # generation (a lost retry, never an undone dispatch).
                rebind_claim_id=rebind_claim_id,
            )
            with anyio.CancelScope(shield=True):
                if not await rollback_rebound_operation(rollback_snapshot):
                    # The compensation was rejected by the claim-token
                    # fence (the durable row was never committed by this
                    # attempt, or a concurrent winner owns it now) or it
                    # failed outright.  Detach the operation identity and
                    # registration exactly like the other rebind-failure
                    # branches so the fail-closed fallback cannot persist
                    # terminal state onto a row this attempt did not
                    # commit; the client still receives the fail-closed
                    # response without that durable identity.
                    request_state.operation_id = None
                    request_state.operation_registered = False
                    request_state.operation_created = False
                    request_state.operation_rebound = False
                    request_state.operation_rebind_required = True
                    request_state.operation_dispatched = False
                    return False
        logger.warning(
            "Complete HTTP bridge transcript recovery operation rebind failed request_id=%s",
            request_state.request_id,
            exc_info=True,
        )
        request_state.operation_id = None
        request_state.operation_registered = False
        request_state.operation_created = False
        request_state.operation_rebound = False
        request_state.operation_rebind_required = True
        request_state.operation_dispatched = False
        return False
    if rebind_cancellation is not None:
        # A completed snapshot is the ownership proof for compensation. A
        # ``None`` result means this call lost the durable CAS to another
        # recovery and must not roll the winner back.
        if rebound_operation is not None and bool(getattr(rebound_operation, "rebound", False)):
            with anyio.CancelScope(shield=True):
                await rollback_rebound_operation(rebound_operation)
        raise rebind_cancellation
    if rebound_operation is None and await recovery_claimed_by_concurrent_call():
        _log_http_bridge_event(
            "complete_transcript_recovery_concurrent_claim",
            session.key,
            account_id=session.account.id,
            model=session.request_model,
            detail="rebind_cas_lost_to_concurrent_claim",
            cache_key_family=session.key.affinity_kind,
            model_class=_extract_model_class(session.request_model) if session.request_model else None,
        )
        return True
    if rebound_operation is None or not bool(getattr(rebound_operation, "rebound", False)):
        _log_http_bridge_event(
            "complete_transcript_recovery_ineligible",
            session.key,
            account_id=session.account.id,
            model=session.request_model,
            detail="operation_rebind_failed",
            cache_key_family=session.key.affinity_kind,
            model_class=_extract_model_class(session.request_model) if session.request_model else None,
        )
        request_state.operation_id = None
        request_state.operation_registered = False
        request_state.operation_created = False
        request_state.operation_rebound = False
        request_state.operation_rebind_required = True
        request_state.operation_dispatched = False
        return False
    # Do not authorize an unanchored retry until the durable operation has
    # been rebound successfully. If the owner fence or database write fails,
    # preserve the original state so the ordinary retry path cannot resend
    # ambiguous work without a durable recovery claim.
    request_state.request_text = replay_text
    request_state.recovery_replay_turn_count = replay_turn_count if replay_turn_count < 0 else max(0, replay_turn_count)
    request_state.fresh_upstream_request_text = replay_text
    request_state.fresh_upstream_request_is_retry_safe = True
    request_state.complete_transcript_recovery_anchor = recovery_anchor
    # Retain the denial provenance before clearing the anchor for the
    # unanchored replay: if the fresh retry declines without dispatching, the
    # caller still runs the fail-closed rewrite and the denied-anchor
    # retirement, whose selector reads the current ``previous_response_id``
    # and proxy-injection flag. The retained provenance is restored below on
    # that failure path so the denial is still retired.
    denied_anchor_response_id = (
        request_state.previous_response_id if request_state.proxy_injected_previous_response_id else None
    )
    request_state.previous_response_id = None
    request_state.proxy_injected_previous_response_id = False
    request_state.hard_continuity_anchor = False
    request_state.response_id = None
    request_state.response_event_count = 0
    request_state.upstream_model_output_seen = False
    request_state.deferred_reasoning_downstream_texts = []
    request_state.suppress_next_created_downstream = False
    request_state.awaiting_response_created = True
    request_state.operation_parent_response_id = None
    request_state.operation_created = False
    request_state.operation_dispatched = False
    request_state.response_output_items = []
    request_state.response_output_items_by_index = {}
    request_state.response_output_item_added_indexes = set()
    request_state.response_output_item_added_identities = {}
    request_state.response_output_items_event_invalid = False
    request_state.response_output_items_complete = False
    request_state.operation_id = operation_id
    request_state.operation_fingerprint = operation_fingerprint
    request_state.operation_registered = True
    request_state.operation_rebind_required = False
    request_state.operation_rebound = True
    request_state.operation_rebound_from_session_id = rebound_operation.rebound_from_session_id
    request_state.operation_rebound_from_account_id = rebound_operation.rebound_from_account_id
    request_state.operation_rebound_from_model = rebound_operation.rebound_from_model
    request_state.operation_rebound_from_parent_response_id = rebound_operation.rebound_from_parent_response_id
    request_state.operation_rebound_from_request_text = rebound_operation.rebound_from_request_text
    request_state.verified_stale_anchor_replay = True
    request_state.complete_transcript_recovery_count = (
        getattr(request_state, "complete_transcript_recovery_count", 0) + 1
    )
    request_state.complete_transcript_recovery_retry_authorized = True
    # Carry the proven pre-rebind generation onto the request state so the
    # generic pre-dispatch cleanup can fence its refund against this exact
    # recovery generation (see ``_cleanup_http_bridge_submit_interruption``).
    request_state.complete_transcript_recovery_expected_dispatch_count = expected_recovery_dispatch_count
    request_state.complete_transcript_recovery_rebind_claim_id = rebind_claim_id
    request_enqueued = False
    request_counted_in_queue = False
    try:
        async with session.pending_lock:
            if request_state not in session.pending_requests:
                session.pending_requests.appendleft(request_state)
                request_enqueued = True
                if _http_bridge_request_counts_against_queue(request_state):
                    session.queued_request_count += 1
                    request_counted_in_queue = True
    except asyncio.CancelledError:
        # Cancellation while waiting for the queue lock still occurs before
        # the replacement send.  Run the same pre-dispatch compensation used
        # by the retry path so a fenced rebind cannot strand the operation.
        cleanup_task = scheduler_for(service).create_task(
            service._cleanup_http_bridge_submit_interruption(
                session,
                request_state=request_state,
                gate_acquired=False,
                request_enqueued=request_enqueued,
                counted_in_queue=request_counted_in_queue,
            )
        )
        await _await_task_deferring_cancellation(cleanup_task)
        raise
    _log_http_bridge_event(
        "complete_transcript_recovery_retry",
        session.key,
        account_id=session.account.id,
        model=session.request_model,
        detail=f"previous_response_id={recovery_anchor}",
        cache_key_family=session.key.affinity_kind,
        model_class=_extract_model_class(session.request_model) if session.request_model else None,
    )

    def mark_recovery_send_started() -> None:
        # Mark the rebound operation dispatched only after the final frame
        # size preflight and the pre-send ownership fence pass. A local
        # refusal before the socket send must stay proven pre-dispatch so the
        # fallback cleanup below can roll back the fenced rebind instead of
        # leaving it submitted and undispatched.
        request_state.operation_dispatched = request_state.operation_id is not None

    try:
        retried = await service._retry_http_bridge_request_on_fresh_upstream(
            session,
            request_state=request_state,
            text_data=replay_text,
            require_same_account=True,
            require_bound_account=True,
            on_send_started=mark_recovery_send_started,
        )
        if retried:
            return True
    except asyncio.CancelledError:
        # Reconnect/admission may be cancelled before the replacement send.
        # Finish the pre-dispatch cleanup before propagating cancellation so
        # the rebound operation and pending ownership are not stranded.
        cleanup_task = scheduler_for(service).create_task(
            service._cleanup_http_bridge_submit_interruption(
                session,
                request_state=request_state,
                gate_acquired=False,
                request_enqueued=True,
                counted_in_queue=_http_bridge_request_counts_against_queue(request_state),
            )
        )
        await _await_task_deferring_cancellation(cleanup_task)
        raise
    except UpstreamWebSocketTransportError:
        raise
    except Exception:
        logger.warning(
            "Complete HTTP bridge transcript recovery retry failed request_id=%s",
            request_state.request_id,
            exc_info=True,
        )
    try:
        # A false return means the replacement was not dispatched.  Undo the
        # durable rebind while the operation is still proven pre-dispatch so
        # a later identical request can retry instead of inheriting a stale
        # submitted generation.  The HTTP consumer is still attached and must
        # receive the fail-closed ``stream_incomplete`` terminal event, so the
        # downstream queue survives this cleanup (``discard_event_queue`` off);
        # only the pre-dispatch durable rollback runs here.
        await service._cleanup_http_bridge_submit_interruption(
            session,
            request_state=request_state,
            gate_acquired=False,
            request_enqueued=True,
            counted_in_queue=_http_bridge_request_counts_against_queue(request_state),
            discard_event_queue=False,
        )
    except Exception:
        logger.warning(
            "Failed to clean up pre-dispatch complete transcript recovery request_id=%s",
            request_state.request_id,
            exc_info=True,
        )
    if denied_anchor_response_id is not None:
        # The replacement send never dispatched, so the caller's fail-closed
        # denial bookkeeping (``_retire_denied_http_bridge_anchor``) still runs
        # and selects the denied anchor from the request state.  Restore the
        # retained proxy-injection provenance so the retirement can still find
        # the anchor the recovery cleared for the unanchored replay.
        request_state.previous_response_id = denied_anchor_response_id
        request_state.proxy_injected_previous_response_id = True
    return False


def _callable_accepts_kwarg(func: Callable[..., Any], name: str) -> bool:
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    parameter = parameters.get(name)
    return parameter is not None and parameter.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def _http_bridge_operation_state_for_event(event_type: str | None) -> str | None:
    return {
        "response.created": "acknowledged",
        "response.completed": "completed",
        "response.incomplete": "incomplete",
        "response.failed": "failed",
        "error": "failed",
    }.get(event_type)


def _enqueue_http_bridge_abort_eos(
    request_state: "_WebSocketRequestState",
    event_queue: asyncio.Queue[str | None],
) -> bool:
    """Publish an abort end marker without dropping buffered live events.

    Terminal bookkeeping has lost the normal downstream producer path when it
    aborts, so the stream must still receive an end marker.  A live queue keeps
    the marker as a bounded out-of-band terminal state when its event deque is
    full; the consumer observes it only after draining every buffered event.
    """
    if request_state.event_queue is not event_queue:
        return False
    enqueue_terminal = getattr(event_queue, "enqueue_terminal_nowait", None)
    if callable(enqueue_terminal):
        return bool(enqueue_terminal())
    if event_queue.maxsize > 0 and event_queue.qsize() >= event_queue.maxsize:
        return False
    try:
        event_queue.put_nowait(None)
    except asyncio.QueueFull:
        return False
    return True


def _enqueue_http_bridge_terminal_event(
    request_state: Any,
    event_queue: asyncio.Queue[str | None],
    event_block: str,
) -> bool:
    """Publish terminal event+EOS without waiting for live queue capacity."""
    if request_state.event_queue is not event_queue:
        return False
    enqueue_terminal = getattr(event_queue, "enqueue_terminal_event_nowait", None)
    if callable(enqueue_terminal):
        return bool(enqueue_terminal(event_block))
    if event_queue.maxsize > 0 and event_queue.qsize() + 2 > event_queue.maxsize:
        return False
    try:
        event_queue.put_nowait(event_block)
        event_queue.put_nowait(None)
        return True
    except asyncio.QueueFull:
        # The public queue API cannot append an ordered terminal sequence to a
        # full plain queue without evicting data. Live queues provide the
        # out-of-band terminal API above; plain queues fail closed here.
        return False


def _expire_http_bridge_event_delivery(
    request_state: Any,
    event_queue: asyncio.Queue[str | None],
    item: str | None,
) -> None:
    if item is not None:
        timeout_block = format_sse_event(
            response_failed_event(
                "request_timeout",
                "HTTP bridge request deadline expired while delivering queued output",
                response_id=_websocket_downstream_response_id(request_state),
            )
        )
        fail_deadline = getattr(event_queue, "fail_delivery_deadline", None)
        if callable(fail_deadline):
            fail_deadline(timeout_block)
        elif request_state.event_queue is event_queue:
            _enqueue_http_bridge_terminal_event(request_state, event_queue, timeout_block)
    _revoke_http_bridge_event_queue(request_state)


async def _enqueue_http_bridge_event(
    request_state: Any,
    event_queue: asyncio.Queue[str | None],
    event_block: str,
    *,
    terminal: bool = False,
    nonblocking_preconsumer: bool = False,
    scheduler: Scheduler = REAL_SCHEDULER,
    clock: Clock = REAL_CLOCK,
) -> bool:
    """Deliver a bridge event with bounded pre-consumer terminal handling."""
    event_queue_revoked = getattr(request_state, "event_queue_revoked", None)
    if terminal and event_queue_revoked is not None and event_queue_revoked.is_set():
        return _enqueue_http_bridge_terminal_event(request_state, event_queue, event_block)
    if event_queue_revoked is not None and event_queue_revoked.is_set():
        return False
    deadline = getattr(request_state, "bridge_request_deadline", None)
    if terminal and not getattr(request_state, "event_queue_consumer_started", False):
        if deadline is not None and deadline <= clock.monotonic():
            _expire_http_bridge_event_delivery(request_state, event_queue, event_block)
            return False
        return _enqueue_http_bridge_terminal_event(request_state, event_queue, event_block)
    if nonblocking_preconsumer:
        enqueue_best_effort = getattr(event_queue, "enqueue_best_effort_nowait", None)
        if callable(enqueue_best_effort):
            return bool(enqueue_best_effort(event_block))
        try:
            event_queue.put_nowait(event_block)
        except asyncio.QueueFull:
            logger.info("Dropping best-effort HTTP bridge advisory")
            return False
        return True

    if deadline is not None and deadline <= clock.monotonic():
        _expire_http_bridge_event_delivery(request_state, event_queue, event_block)
        return False
    if terminal:
        return _enqueue_http_bridge_terminal_event(request_state, event_queue, event_block)

    try:
        event_queue.put_nowait(event_block)
    except asyncio.QueueFull:
        fail_delivery = getattr(event_queue, "fail_delivery_deadline", None)
        if callable(fail_delivery):
            fail_delivery(
                format_sse_event(
                    response_failed_event(
                        "upstream_unavailable",
                        "HTTP bridge request live event buffer is full",
                        response_id=_websocket_downstream_response_id(request_state),
                    )
                )
            )
        _revoke_http_bridge_event_queue(request_state)
        return False
    return event_queue_revoked is None or not event_queue_revoked.is_set()


async def _enqueue_http_bridge_deferred_event(
    request_state: Any,
    event_queue: asyncio.Queue[str | None],
    event_block: str,
    *,
    scheduler: Scheduler = REAL_SCHEDULER,
    clock: Clock = REAL_CLOCK,
) -> bool:
    """Deliver one deferred event using its pre-reserved queue capacity."""

    transfer_deferred = getattr(event_queue, "transfer_deferred_nowait", None)
    if not callable(transfer_deferred):
        return await _enqueue_http_bridge_event(
            request_state, event_queue, event_block, scheduler=scheduler, clock=clock
        )
    release_deferred_item = getattr(event_queue, "release_deferred_item", None)
    event_queue_revoked = getattr(request_state, "event_queue_revoked", None)
    if event_queue_revoked is not None and event_queue_revoked.is_set():
        if callable(release_deferred_item):
            release_deferred_item(event_block)
        return False
    deadline = getattr(request_state, "bridge_request_deadline", None)
    if deadline is not None and deadline <= clock.monotonic():
        if callable(release_deferred_item):
            release_deferred_item(event_block)
        _expire_http_bridge_event_delivery(request_state, event_queue, event_block)
        return False
    if transfer_deferred(event_block):
        return event_queue_revoked is None or not event_queue_revoked.is_set()
    if not (event_queue_revoked is not None and event_queue_revoked.is_set()) and not getattr(
        event_queue, "terminal_budget_exceeded", False
    ):
        fail_delivery = getattr(event_queue, "fail_delivery_deadline", None)
        if callable(fail_delivery):
            fail_delivery(
                format_sse_event(
                    response_failed_event(
                        "upstream_unavailable",
                        "HTTP bridge request live event buffer is full",
                        response_id=_websocket_downstream_response_id(request_state),
                    )
                )
            )
        _revoke_http_bridge_event_queue(request_state)
    return False


async def _persist_http_bridge_operation_event(
    service: Any,
    session: "_HTTPBridgeSession",
    request_state: Any,
    event_block: str,
    *,
    terminal: bool = False,
    terminal_state: str | None = None,
    terminal_event_queue: Any | None = None,
    terminal_delivery_scope: _HTTPBridgeCompletedDeliveryScope | None = None,
    terminal_append_barrier: Callable[[], Awaitable[None]] | None = None,
    terminal_delivery_barrier: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """Spool one downstream-visible SSE block for reconnect replay.

    Return whether terminal failure handling already queued the block.
    """
    operation_id = getattr(request_state, "operation_id", None)
    session_id = getattr(session, "durable_session_id", None)
    owner_epoch = _http_bridge_operation_owner_epoch(session)
    batcher_enqueue = getattr(getattr(service, "_http_bridge_operation_event_batcher", None), "enqueue", None)
    append_event = getattr(getattr(service, "_durable_bridge", None), "append_operation_event", None)
    if not operation_id or session_id is None or owner_epoch is None:
        return False
    append_barrier_task: asyncio.Task[None] | None = None
    delivery_barrier_task: asyncio.Task[None] | None = None
    terminal_enqueued = False
    deferred_cancellation: asyncio.CancelledError | None = None
    scheduler = scheduler_for(service)

    async def release_terminal_append_barrier() -> asyncio.CancelledError | None:
        nonlocal append_barrier_task
        if terminal_append_barrier is None:
            return None
        if append_barrier_task is None:

            async def await_append_barrier() -> None:
                await terminal_append_barrier()

            append_barrier_task = scheduler.create_task(
                await_append_barrier(),
                name=f"http-bridge-terminal-append-barrier-{operation_id}",
            )
        _, cancellation = await _await_task_deferring_cancellation(append_barrier_task)
        return cancellation

    async def release_terminal_delivery_barrier() -> asyncio.CancelledError | None:
        nonlocal delivery_barrier_task
        if terminal_delivery_barrier is None:
            return None
        if delivery_barrier_task is None:

            async def await_delivery_barrier() -> None:
                await terminal_delivery_barrier()

            delivery_barrier_task = scheduler.create_task(
                await_delivery_barrier(),
                name=f"http-bridge-terminal-delivery-barrier-{operation_id}",
            )
        _, cancellation = await _await_task_deferring_cancellation(delivery_barrier_task)
        return cancellation

    async def enqueue_terminal_delivery() -> bool:
        if terminal_event_queue is None:
            return False
        delivery_queue = cast(asyncio.Queue[str | None], terminal_event_queue)
        delivered = await _enqueue_http_bridge_event(
            request_state,
            delivery_queue,
            event_block,
            terminal=True,
            scheduler=scheduler,
            clock=clock_for(service),
        )
        if not delivered:
            return False
        if terminal_delivery_scope is not None:
            async with session.pending_lock:
                terminal_delivery_scope.terminal_enqueued = True
        return True

    async def enqueue_terminal_delivery_deferring_cancellation() -> tuple[bool, asyncio.CancelledError | None]:
        delivery_task = scheduler.create_task(
            enqueue_terminal_delivery(),
            name=f"http-bridge-terminal-delivery-{operation_id}",
        )
        return await _await_task_deferring_cancellation(delivery_task)

    try:
        batcher = getattr(service, "_http_bridge_operation_event_batcher", None)
        append_terminal_batch = getattr(batcher, "append_terminal_event", None)
        if terminal and terminal_state is not None and callable(append_terminal_batch):
            instance_id = _service_get_settings().http_responses_session_bridge_instance_id
            expected_response_ids = tuple(
                dict.fromkeys(
                    response_identity
                    for response_identity in (
                        request_state.response_id,
                        getattr(request_state, "operation_persisted_response_id", None),
                        request_state.replay_downstream_response_id,
                    )
                    if response_identity is not None
                )
            )
            expected_response_id = expected_response_ids[0] if expected_response_ids else None
            alternate_expected_response_id = expected_response_ids[1] if len(expected_response_ids) > 1 else None
            response_id = _websocket_downstream_response_id(request_state)
            capture_enabled = terminal_state == "completed" and _http_bridge_transcript_persistence_enabled()
            batcher_accepts_finalized_callback = _callable_accepts_kwarg(append_terminal_batch, "on_spool_finalized")

            async def _capture_after_spool_finalized(finalized_owner_epoch: int) -> None:
                await _persist_http_bridge_complete_transcript(
                    service,
                    session,
                    request_state,
                    operation_id=operation_id,
                    session_id=session_id,
                    owner_epoch=finalized_owner_epoch,
                    response_id=response_id,
                )

            async def _invoke_append_terminal_batch(epoch: int) -> Any:
                optional_kwargs: dict[str, Any] = {
                    "await_handoff": lambda: _await_http_bridge_replacement_handoffs(session),
                }
                if capture_enabled and batcher_accepts_finalized_callback:
                    optional_kwargs["on_spool_finalized"] = _capture_after_spool_finalized
                return await _call_with_supported_optional_kwargs(
                    append_terminal_batch,
                    optional_kwargs=optional_kwargs,
                    operation_id=operation_id,
                    session_id=session_id,
                    instance_id=instance_id,
                    owner_epoch=epoch,
                    event_text=event_block,
                    max_bytes=int(
                        getattr(
                            _service_get_settings(),
                            "http_responses_session_bridge_operation_event_spool_max_bytes",
                            2 * 1024 * 1024,
                        )
                    ),
                    state=terminal_state,
                    response_id=response_id,
                )

            async def append_terminal_batch_capturing_error() -> tuple[Any | None, Exception | None]:
                try:
                    return await _invoke_append_terminal_batch(owner_epoch), None
                except Exception as exc:
                    # Return the optional-spool failure as data so the canonical
                    # defer helper can also return a caller-cancellation marker.
                    return None, exc

            append_task = scheduler.create_task(
                append_terminal_batch_capturing_error(),
                name=f"http-bridge-terminal-append-{operation_id}",
            )
            # Counted grouped siblings wait on this barrier; release it even when
            # append raises so gather(..., return_exceptions=True) cannot strand them.
            try:
                (append_result, append_error), deferred_cancellation = await _await_task_deferring_cancellation(
                    append_task
                )
            finally:
                barrier_cancellation = await release_terminal_append_barrier()
                deferred_cancellation = deferred_cancellation or barrier_cancellation
            if append_error is not None:
                raise append_error
            persisted = bool(append_result)
            append_dropped = bool(getattr(append_result, "dropped", False))
            remaining_handoff_budget = _remaining_http_bridge_handoff_wait_seconds(service, request_state)
            if (
                not persisted
                and not append_dropped
                and (remaining_handoff_budget is None or remaining_handoff_budget > 0.0)
            ):

                async def retry_terminal_append_capturing_error() -> tuple[Any | None, int, Exception | None]:
                    try:
                        await _await_http_bridge_replacement_handoffs(
                            session,
                            timeout=remaining_handoff_budget,
                            scheduler=scheduler,
                        )
                        refreshed_epoch = _http_bridge_operation_owner_epoch(session)
                        if isinstance(refreshed_epoch, int) and refreshed_epoch > owner_epoch:
                            return (
                                await _invoke_append_terminal_batch(refreshed_epoch),
                                refreshed_epoch,
                                None,
                            )
                    except Exception as exc:
                        return append_result, owner_epoch, exc
                    return append_result, owner_epoch, None

                retry_task = scheduler.create_task(
                    retry_terminal_append_capturing_error(),
                    name=f"http-bridge-terminal-append-retry-{operation_id}",
                )
                (
                    (retried_result, retried_epoch, retry_error),
                    retry_cancellation,
                ) = await _await_task_deferring_cancellation(retry_task)
                deferred_cancellation = deferred_cancellation or retry_cancellation
                if retry_error is not None:
                    logger.debug(
                        "Failed to retry HTTP bridge terminal append after handoff operation_id=%s",
                        operation_id,
                        exc_info=retry_error,
                    )
                else:
                    append_result = retried_result
                    owner_epoch = retried_epoch
                    persisted = bool(append_result)
            if not persisted:
                logger.info("HTTP bridge terminal event spool became incomplete operation_id=%s", operation_id)
            settlement_required = bool(getattr(append_result, "settlement_required", False))
            if settlement_required:
                terminal_enqueued, delivery_cancellation = await enqueue_terminal_delivery_deferring_cancellation()
                deferred_cancellation = deferred_cancellation or delivery_cancellation
            if terminal_delivery_barrier is not None:
                if not terminal_enqueued:
                    terminal_enqueued, delivery_cancellation = await enqueue_terminal_delivery_deferring_cancellation()
                    deferred_cancellation = deferred_cancellation or delivery_cancellation
                barrier_cancellation = await release_terminal_delivery_barrier()
                deferred_cancellation = deferred_cancellation or barrier_cancellation
            if persisted and capture_enabled and not batcher_accepts_finalized_callback:
                _schedule_http_bridge_complete_transcript_capture(
                    scheduler,
                    service,
                    session,
                    request_state,
                    operation_id=operation_id,
                    session_id=session_id,
                    owner_epoch=owner_epoch,
                    response_id=response_id,
                )
            if settlement_required:
                settle_terminal_batch = getattr(batcher, "settle_terminal_event", None)

                async def settle_terminal_append_failure() -> None:
                    if callable(settle_terminal_batch):
                        await _await_http_bridge_replacement_handoffs(session)
                        epoch_candidates = (
                            owner_epoch,
                            getattr(append_result, "owner_epoch", None),
                            _http_bridge_operation_owner_epoch(session),
                        )
                        settle_owner_epoch = max(epoch for epoch in epoch_candidates if isinstance(epoch, int))
                        await settle_terminal_batch(
                            operation_id=operation_id,
                            session_id=session_id,
                            instance_id=instance_id,
                            owner_epoch=settle_owner_epoch,
                            state=terminal_state,
                            expected_response_id=expected_response_id,
                            alternate_expected_response_id=alternate_expected_response_id,
                            response_id=response_id,
                        )
                    else:
                        await _update_http_bridge_operation_state(
                            service,
                            session,
                            request_state,
                            state=terminal_state,
                            response_id=response_id,
                        )

                settlement_task = scheduler.create_task(
                    settle_terminal_append_failure(),
                    name=f"http-bridge-terminal-settlement-{operation_id}",
                )
                _, settlement_cancellation = await _await_task_deferring_cancellation(settlement_task)
                deferred_cancellation = deferred_cancellation or settlement_cancellation
            if deferred_cancellation is not None:
                if not terminal_enqueued:
                    await enqueue_terminal_delivery_deferring_cancellation()
                raise deferred_cancellation
            return terminal_enqueued
        if callable(batcher_enqueue):
            await batcher_enqueue(
                operation_id=operation_id,
                session_id=session_id,
                instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                owner_epoch=owner_epoch,
                event_text=event_block,
                terminal=terminal,
            )
            return False
        if not callable(append_event):
            return False
        persisted = await append_event(
            operation_id=operation_id,
            session_id=session_id,
            instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
            owner_epoch=owner_epoch,
            event_text=event_block,
            max_bytes=int(
                getattr(
                    _service_get_settings(),
                    "http_responses_session_bridge_operation_event_spool_max_bytes",
                    2 * 1024 * 1024,
                )
            ),
        )
        if not persisted:
            logger.info("HTTP bridge operation event spool became incomplete operation_id=%s", operation_id)
        if terminal and terminal_state is not None:
            terminal_response_id = _websocket_downstream_response_id(request_state)
            await _update_http_bridge_operation_state(
                service,
                session,
                request_state,
                state=terminal_state,
                response_id=terminal_response_id,
            )
            if persisted and terminal_state == "completed" and _http_bridge_transcript_persistence_enabled():
                _schedule_http_bridge_complete_transcript_capture(
                    scheduler,
                    service,
                    session,
                    request_state,
                    operation_id=operation_id,
                    session_id=session_id,
                    owner_epoch=owner_epoch,
                    response_id=terminal_response_id,
                )
        return False
    except Exception:
        # The upstream result is still delivered. A reconnect can only replay
        # when every event was durably persisted, so never fail a live stream
        # because the optional spool is unavailable.
        logger.warning("Failed to persist HTTP bridge operation event operation_id=%s", operation_id, exc_info=True)
        barrier_cancellation = await release_terminal_append_barrier()
        deferred_cancellation = deferred_cancellation or barrier_cancellation
        if terminal_event_queue is not None and terminal and not terminal_enqueued:
            try:
                terminal_enqueued, delivery_cancellation = await enqueue_terminal_delivery_deferring_cancellation()
                deferred_cancellation = deferred_cancellation or delivery_cancellation
            except Exception:
                logger.debug(
                    "Failed to enqueue HTTP bridge terminal after spool error operation_id=%s",
                    operation_id,
                    exc_info=True,
                )
        barrier_cancellation = await release_terminal_delivery_barrier()
        deferred_cancellation = deferred_cancellation or barrier_cancellation
        if deferred_cancellation is not None:
            raise deferred_cancellation
        return terminal_enqueued


async def _wait_for_http_bridge_recovery_settlement_retry(
    service: Any,
    *,
    session_id: str,
    owner_epoch: int,
    api_key_id: str | None,
    delay_seconds: float,
) -> None:
    remaining = max(0.0, delay_seconds)
    while remaining > 0:
        await scheduler_for(service).sleep(
            min(remaining, _HTTP_BRIDGE_RECOVERY_SETTLEMENT_LEASE_REFRESH_INTERVAL_SECONDS)
        )
        remaining -= _HTTP_BRIDGE_RECOVERY_SETTLEMENT_LEASE_REFRESH_INTERVAL_SECONDS
        try:
            await service._durable_bridge.renew_live_session(
                session_id=session_id,
                api_key_id=api_key_id,
                instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                owner_epoch=owner_epoch,
                lease_ttl_seconds=_http_bridge_durable_lease_ttl_seconds(),
            )
        except Exception:
            logger.debug("Failed to refresh HTTP bridge lease during settlement backoff", exc_info=True)


async def _retry_http_bridge_recovery_settlement(
    service: Any,
    session: Any,
    *,
    session_id: str,
    api_key_id: str | None,
    instance_id: str,
    owner_epoch: int,
    origin_session_owner_epoch: int | None = None,
    request_fingerprint: str,
    response_id: str | None,
    release_origin_lease: bool,
) -> None:
    """Keep a response-observed journal row fenced until durable settlement succeeds."""

    for delay_seconds in _HTTP_BRIDGE_RECOVERY_SETTLEMENT_RETRY_DELAYS:
        await _wait_for_http_bridge_recovery_settlement_retry(
            service,
            session_id=session_id,
            owner_epoch=owner_epoch,
            api_key_id=api_key_id,
            delay_seconds=delay_seconds,
        )
        try:
            effective_epoch = owner_epoch
            if session is not None and getattr(session, "durable_session_id", None) == session_id:
                await _await_http_bridge_replacement_handoffs(session)
                successor_epoch = _http_bridge_operation_owner_epoch(session)
                if isinstance(successor_epoch, int) and successor_epoch > effective_epoch:
                    effective_epoch = successor_epoch
            marked = await service._durable_bridge.mark_recovery_attempt_replayed(
                session_id=session_id,
                api_key_id=api_key_id,
                instance_id=instance_id,
                owner_epoch=effective_epoch,
                request_fingerprint=request_fingerprint,
                response_id=response_id,
            )
            can_release_session_lease = getattr(session, "closed", False) and (
                origin_session_owner_epoch is None or effective_epoch == origin_session_owner_epoch
            )
            if marked and effective_epoch == owner_epoch and (release_origin_lease or can_release_session_lease):
                try:
                    await service._durable_bridge.release_live_session(
                        session_id=session_id,
                        instance_id=instance_id,
                        owner_epoch=owner_epoch,
                        draining=False,
                    )
                except Exception:
                    logger.debug("Failed to release HTTP bridge recovery origin lease", exc_info=True)
            if marked:
                return
            logger.warning("HTTP bridge recovery settlement owner fence rejected; retrying")
        except Exception:
            continue
    logger.error(
        "HTTP bridge recovery settlement retry budget exhausted session_id=%s fingerprint=%s",
        _hash_identifier(session_id),
        _hash_identifier(request_fingerprint),
    )


def _schedule_http_bridge_recovery_settlement_retry(
    service: Any,
    session: Any,
    **kwargs: Any,
) -> None:
    _schedule_http_bridge_background_cleanup(
        service,
        _retry_http_bridge_recovery_settlement(service, session, **kwargs),
        name=f"http-bridge-recovery-settlement-{_hash_identifier(kwargs['request_fingerprint'])}",
        error_message="HTTP bridge recovery settlement retry failed",
        attribute=("_http_bridge_recovery_session_id", kwargs["session_id"]),
    )


async def _retry_denied_http_bridge_anchor_clear(
    service: Any,
    session: Any,
    *,
    session_id: str | None,
    api_key_id: str | None,
    instance_id: str,
    owner_epoch: int | None,
    response_id: str,
    durable_cleared: bool = False,
) -> None:
    """Retry a transient durable clear under the original owner fence."""
    if session_id is None or owner_epoch is None:
        await _retry_denied_http_bridge_anchor_local_cleanup(
            service,
            session,
            response_id=response_id,
            owner_key=f"local:{id(session)}",
        )
        return
    for delay_seconds in _HTTP_BRIDGE_DENIED_ANCHOR_CLEAR_RETRY_DELAYS:
        if session.durable_session_id != session_id or session.durable_owner_epoch != owner_epoch:
            return
        await _wait_for_http_bridge_recovery_settlement_retry(
            service,
            session_id=session_id,
            owner_epoch=owner_epoch,
            api_key_id=api_key_id,
            delay_seconds=delay_seconds,
        )
        if not durable_cleared:
            try:
                cleared = await service._durable_bridge.clear_live_session_response_anchor_if_matches(
                    session_id=session_id,
                    api_key_id=api_key_id,
                    instance_id=instance_id,
                    owner_epoch=owner_epoch,
                    response_id=response_id,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Retrying denied HTTP bridge response-anchor clear after durable failure", exc_info=True)
                continue
            if cleared is None:
                # A clean no-match means the captured owner fence or denied
                # response is already gone.  It is a terminal bookkeeping
                # outcome, not a transient durable failure; keep the local
                # alias and denial fence because ownership may have advanced,
                # but do not spend the remaining retry budget on it.
                return
            durable_cleared = True
        # Owner rebinding can happen while the lease-renewal backoff is
        # sleeping. Serialize the final ownership check with rebinders before
        # touching the alias or the process-local denial fence.
        async with session.lifecycle_lock:
            if session.durable_session_id != session_id or session.durable_owner_epoch != owner_epoch:
                return
            try:
                unregister_succeeded = await service._unregister_http_bridge_previous_response_id(
                    session,
                    response_id,
                    expected_durable_session_id=session_id,
                    expected_durable_owner_epoch=owner_epoch,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "Retrying denied HTTP bridge response-alias unregister after cleanup failure",
                    exc_info=True,
                )
                continue
            if unregister_succeeded is False:
                return
            if not _forget_http_bridge_denied_anchor_fence(
                service,
                response_id,
                owner_key=session_id,
                owner_epoch=owner_epoch,
            ):
                return
            session.denied_proxy_injected_anchor_ids.discard(response_id)
            session.denied_proxy_injected_anchor_cleanup_pending.discard(response_id)
            session.denied_proxy_injected_anchor_generation += 1
            return
    logger.error(
        "Denied HTTP bridge response-anchor clear retry budget exhausted session_id=%s response_id=%s",
        _hash_identifier(session_id),
        _hash_identifier(response_id),
    )


async def _retry_denied_http_bridge_anchor_local_cleanup(
    service: Any,
    session: Any,
    *,
    response_id: str,
    owner_key: str,
) -> None:
    """Retry process-local alias cleanup for a session without a durable owner."""
    for delay_seconds in _HTTP_BRIDGE_DENIED_ANCHOR_CLEAR_RETRY_DELAYS:
        if delay_seconds:
            await scheduler_for(service).sleep(delay_seconds)
        async with session.lifecycle_lock:
            if session.durable_session_id is not None or session.durable_owner_epoch is not None:
                return
            entry = _http_bridge_denied_anchor_fence_entry(service, response_id)
            try:
                unregister_succeeded = await service._unregister_http_bridge_previous_response_id(
                    session,
                    response_id,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "Retrying local denied HTTP bridge response-alias unregister after cleanup failure",
                    exc_info=True,
                )
                continue
            if unregister_succeeded is False:
                continue
            # The local session can lose its durable identity after a
            # successor has already claimed the same response id.  Remove
            # this session's alias even when the process-local fence now
            # belongs to that durable successor; only forget the fence when
            # this local owner still owns it.
            if entry is not None and entry.owner_key == owner_key:
                _forget_http_bridge_denied_anchor_fence(
                    service,
                    response_id,
                    owner_key=owner_key,
                    owner_epoch=None,
                )
            session.denied_proxy_injected_anchor_ids.discard(response_id)
            session.denied_proxy_injected_anchor_cleanup_pending.discard(response_id)
            session.denied_proxy_injected_anchor_generation += 1
            return
    logger.error(
        "Denied HTTP bridge local response-anchor cleanup retry budget exhausted response_id=%s",
        _hash_identifier(response_id),
    )


def _schedule_denied_http_bridge_anchor_clear_retry(
    service: Any,
    session: Any,
    *,
    response_id: str,
    session_id: str | None = None,
    api_key_id: str | None = None,
    instance_id: str | None = None,
    owner_epoch: int | None = None,
    durable_cleared: bool = False,
) -> None:
    session_id = session.durable_session_id if session_id is None else session_id
    owner_epoch = session.durable_owner_epoch if owner_epoch is None else owner_epoch
    api_key_id = session.key.api_key_id if api_key_id is None else api_key_id
    instance_id = (
        _service_get_settings().http_responses_session_bridge_instance_id if instance_id is None else instance_id
    )
    if instance_id is None:
        return
    _schedule_http_bridge_background_cleanup(
        service,
        _retry_denied_http_bridge_anchor_clear(
            service,
            session,
            session_id=session_id,
            api_key_id=api_key_id,
            instance_id=instance_id,
            owner_epoch=owner_epoch,
            response_id=response_id,
            durable_cleared=durable_cleared,
        ),
        name=f"http-bridge-denied-anchor-clear-{_hash_identifier(response_id)}",
        error_message="HTTP bridge denied-anchor clear retry failed",
    )


T = TypeVar("T")
_TEXT_DELTA_EVENT_TYPES = frozenset({"response.output_text.delta", "response.refusal.delta"})
_UNSUPPORTED_DURABLE_TOOL_CALL_ITEM_TYPES = frozenset(
    {
        "computer_call",
        "mcp_approval_request",
    }
)


def _record_http_bridge_downstream_tool_call_identity(
    request_state: _WebSocketRequestState,
    *,
    event_type: str | None,
    payload: dict[str, JsonValue] | None,
) -> None:
    if event_type != "response.output_item.done" or not isinstance(payload, dict):
        return
    item = payload.get("item")
    if not isinstance(item, dict):
        return
    call_id = item.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        return
    upstream_identity = request_state.pending_tool_call_identities.get(call_id)
    if upstream_identity is None:
        return
    downstream_identity = durable_tool_call_identity(item)
    if downstream_identity is not None and downstream_identity != upstream_identity:
        request_state.downstream_tool_call_identities[call_id] = downstream_identity


def _record_http_bridge_tool_call_lifecycle(
    request_state: _WebSocketRequestState,
    *,
    event_type: str | None,
    payload: dict[str, JsonValue] | None,
    downstream_payload: dict[str, JsonValue] | None = None,
) -> None:
    if event_type not in {"response.output_item.added", "response.output_item.done"}:
        return
    item = payload.get("item") if isinstance(payload, dict) else None
    if not isinstance(item, dict):
        request_state.tool_call_manifest_invalid = True
        return
    item_type = item.get("type")
    if not isinstance(item_type, str):
        request_state.tool_call_manifest_invalid = True
        return
    if item_type in _UNSUPPORTED_DURABLE_TOOL_CALL_ITEM_TYPES:
        # These calls require client-provided continuation state but are not
        # representable by the direct function/custom/apply-patch replay proof.
        # Persisting only a parallel supported call would make a partial suffix
        # look complete, so keep the whole durable manifest unknown.
        request_state.tool_call_manifest_invalid = True
        return
    if item_type not in _PENDING_TOOL_CALL_ITEM_TYPES:
        return
    call_id = item.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        request_state.tool_call_manifest_invalid = True
        return
    target = (
        request_state.added_tool_call_types
        if event_type == "response.output_item.added"
        else request_state.pending_tool_call_types
    )
    existing = target.get(call_id)
    if existing is not None:
        request_state.tool_call_manifest_invalid = True
        return
    target[call_id] = item_type
    if event_type == "response.output_item.done":
        identity = durable_tool_call_identity(item)
        if identity is not None:
            request_state.pending_tool_call_identities[call_id] = identity
        if downstream_payload is not None:
            _record_http_bridge_downstream_tool_call_identity(
                request_state,
                event_type=event_type,
                payload=downstream_payload,
            )


def _response_completed_tool_call_types(payload: dict[str, JsonValue] | None) -> dict[str, str] | None:
    response = payload.get("response") if isinstance(payload, dict) else None
    output = response.get("output") if isinstance(response, dict) else None
    if not isinstance(output, list):
        return None
    result: dict[str, str] = {}
    for item in output:
        if not isinstance(item, dict):
            return None
        item_type = item.get("type")
        if not isinstance(item_type, str):
            return None
        if item_type in _UNSUPPORTED_DURABLE_TOOL_CALL_ITEM_TYPES:
            return None
        if item_type not in _PENDING_TOOL_CALL_ITEM_TYPES:
            continue
        call_id = item.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            return None
        existing = result.get(call_id)
        if existing is not None:
            return None
        result[call_id] = item_type
    return result


def _durable_pending_tool_call_manifest(
    request_state: _WebSocketRequestState,
    payload: dict[str, JsonValue] | None,
) -> dict[str, str] | None:
    terminal_calls = _response_completed_tool_call_types(payload)
    if request_state.tool_call_manifest_invalid or terminal_calls is None:
        return None
    if request_state.added_tool_call_types != request_state.pending_tool_call_types:
        return None
    if terminal_calls and terminal_calls != request_state.pending_tool_call_types:
        return None
    response = payload.get("response") if isinstance(payload, dict) else None
    output = response.get("output") if isinstance(response, dict) else None
    if isinstance(output, list):
        for item in output:
            if (
                isinstance(item, dict)
                and isinstance(item.get("call_id"), str)
                and item.get("call_id") in terminal_calls
            ):
                call_id = item.get("call_id")
                if isinstance(call_id, str) and durable_tool_call_identity(item) != (
                    request_state.pending_tool_call_identities.get(call_id)
                ):
                    return None
    manifest: dict[str, str] = {}
    for call_id, call_type in request_state.pending_tool_call_types.items():
        upstream_identity = request_state.pending_tool_call_identities.get(call_id, call_type)
        downstream_identity = request_state.downstream_tool_call_identities.get(call_id)
        if downstream_identity is not None and downstream_identity != upstream_identity:
            upstream_parts = upstream_identity.split(":")
            downstream_parts = downstream_identity.split(":")
            if (
                len(upstream_parts) == 3
                and len(downstream_parts) == 3
                and upstream_parts[0] == "v1"
                and downstream_parts[0] == "v1"
                and upstream_parts[1] == downstream_parts[1]
            ):
                manifest[call_id] = f"{upstream_identity}|{downstream_parts[2]}"
                continue
        manifest[call_id] = upstream_identity
    return manifest


_SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE = "security_work_authorization_required"
_SECURITY_WORK_RETRY_MESSAGE = (
    "Upstream flagged this request as possible cybersecurity work. "
    "codex-lb is retrying on an account marked as authorized for security work."
)


def _relinquish_http_bridge_capacity_wait_ownership(
    session: "_HTTPBridgeSession",
    request_state: _WebSocketRequestState,
    claimed_terminal_request_states: list[_WebSocketRequestState],
) -> None:
    """Pop a capacity-wait request from pending ownership and record the settlement claim.

    The selected-model capacity branch reserves its request *in* pending
    ownership while it waits (a younger submit must not take its queue slot),
    so the terminal pop that normally records the ``"claimed"`` marker never
    ran for it. Once the branch gives that ownership up -- the replay was
    refused or failed, or the request never had a consumer -- this bookkeeping
    continuation is the request's sole settlement owner exactly like a popped
    terminal, and an abort between here and ``_finalize_terminal_settlement``
    must reach the shielded abort settlement (issue #1594) instead of leaking
    the API-key reservation, its heartbeat, and the re-claimed create gate. The
    caller holds ``session.pending_lock``.
    """
    if request_state not in session.pending_requests:
        return
    session.note_unanswered_send(request_state)
    session.pending_requests.remove(request_state)
    if _http_bridge_request_counts_against_queue(request_state):
        session.queued_request_count = max(0, session.queued_request_count - 1)
    request_state.terminal_settlement_phase = "claimed"
    if request_state not in claimed_terminal_request_states:
        claimed_terminal_request_states.append(request_state)
        session.active_terminal_settlement_count += 1


async def _wait_before_http_bridge_model_capacity_retry(
    request_state: _WebSocketRequestState | None,
    *,
    emit_keepalives: bool,
    error_message: str | None,
    cancel_when_detached: bool = False,
    signal_startup_wait: bool = True,
    scheduler: Scheduler = REAL_SCHEDULER,
    clock: Clock = REAL_CLOCK,
) -> bool:
    """Sleep the bounded selected-model capacity delay before a bridge replay.

    A propagated-error stream (``emit_keepalives=False``) normally signals the
    pre-response startup wait so its startup probe keeps waiting instead of
    timing out. An accepted request already committed its response start, so
    the wait branch passes ``signal_startup_wait=False`` for it: re-signalling
    would re-arm the startup wait behind a stream that is already open (spec:
    "Accepted public streams are replayed without keepalives").
    """
    if request_state is None or not is_upstream_model_capacity_error(error_message):
        return True

    deadline = request_state.bridge_request_deadline
    if deadline is None:
        deadline = request_state.started_at + _http_bridge_request_budget_seconds(_service_get_settings())
    remaining_budget_seconds = max(0.0, deadline - clock.monotonic())
    if remaining_budget_seconds <= 0:
        return False

    sleep_seconds = min(_ACCOUNT_SELECTION_RECOVERY_DEFAULT_SLEEP_SECONDS, remaining_budget_seconds)
    request_state.account_capacity_waiting = True
    request_state.account_capacity_wait_reason = error_message
    request_state.account_capacity_wait_started_at = request_state.account_capacity_wait_started_at or clock.monotonic()
    request_state.account_capacity_wait_retry_after_seconds = sleep_seconds
    request_state.account_capacity_wait_suppress_keepalive = not emit_keepalives
    if not emit_keepalives and signal_startup_wait:
        _signal_http_bridge_capacity_startup_wait(request_state)
    try:
        remaining_sleep_seconds = sleep_seconds
        keepalive_countdown_seconds = 0.0
        while remaining_sleep_seconds > 0:
            if cancel_when_detached and request_state.event_queue is None:
                return False
            if emit_keepalives and keepalive_countdown_seconds <= 0 and request_state.event_queue is not None:
                await _enqueue_http_bridge_event(
                    request_state,
                    request_state.event_queue,
                    format_sse_event(
                        _account_capacity_wait_payload(
                            request_state,
                            request_id=request_state.request_log_id or request_state.request_id,
                            reason=error_message,
                            retry_after_seconds=remaining_sleep_seconds,
                            now=clock.monotonic(),
                        )
                    ),
                    nonblocking_preconsumer=True,
                    scheduler=scheduler,
                    clock=clock,
                )
                keepalive_countdown_seconds = _ACCOUNT_SELECTION_RECOVERY_HEARTBEAT_SECONDS
            chunk_seconds = min(
                remaining_sleep_seconds,
                (
                    _WEBSOCKET_FULL_REPLAY_WAIT_POLL_SECONDS
                    if cancel_when_detached
                    else _ACCOUNT_SELECTION_RECOVERY_HEARTBEAT_SECONDS
                ),
            )
            await scheduler.sleep(chunk_seconds)
            remaining_sleep_seconds -= chunk_seconds
            keepalive_countdown_seconds -= chunk_seconds
        return (not cancel_when_detached or request_state.event_queue is not None) and clock.monotonic() < deadline
    finally:
        request_state.account_capacity_waiting = False
        if emit_keepalives:
            request_state.account_capacity_wait_suppress_keepalive = False
        request_state.account_capacity_wait_reason = None
        request_state.account_capacity_wait_retry_after_seconds = None


async def _release_http_bridge_model_capacity_retry_admission(
    request_state: _WebSocketRequestState,
) -> None:
    """Release shared capacity while retaining the session create gate."""
    if request_state.response_create_admission is not None:
        request_state.response_create_admission.release()
        request_state.response_create_admission = None
        request_state.response_create_admission_reacquire_required = True
    account_response_create_lease = request_state.account_response_create_lease
    account_response_create_release = request_state.account_response_create_release
    request_state.account_response_create_lease = None
    request_state.account_response_create_release = None
    if account_response_create_lease is not None and account_response_create_release is not None:
        await account_response_create_release(account_response_create_lease)


def _signal_http_bridge_model_capacity_retry_ready(
    request_state: _WebSocketRequestState,
    *,
    waited_for_model_capacity_retry: bool,
    retried: bool,
) -> None:
    if waited_for_model_capacity_retry and retried and request_state.propagate_http_errors:
        if request_state.capacity_startup_wait_event is not None:
            request_state.capacity_startup_wait_event.clear()
        if request_state.capacity_startup_ready_event is not None:
            request_state.capacity_startup_ready_event.set()
        _signal_propagated_capacity_startup_ready()


def _signal_http_bridge_capacity_startup_wait(request_state: _WebSocketRequestState) -> None:
    if request_state.capacity_startup_ready_event is not None:
        request_state.capacity_startup_ready_event.clear()
    if request_state.capacity_startup_wait_event is not None:
        request_state.capacity_startup_wait_event.set()
    _signal_propagated_capacity_startup_wait()


def _archive_http_bridge_upstream_text(
    session: "_HTTPBridgeSession",
    text: str,
    request_state: "_WebSocketRequestState | None",
) -> None:
    _archive_http_bridge_upstream_message(
        session,
        UpstreamWebSocketMessage(kind="text", text=text),
        request_state,
    )


def _archive_http_bridge_upstream_message(
    session: "_HTTPBridgeSession",
    message: UpstreamWebSocketMessage,
    request_state: "_WebSocketRequestState | None",
) -> None:
    if request_state is None or request_state.archive_request_id is None:
        archive_request_id = None
    else:
        archive_request_id = request_state.archive_request_id
    archive_received = getattr(session.upstream, "archive_received", None)
    if not callable(archive_received):
        return
    token = set_request_id(archive_request_id)
    try:
        archive_received(message)
    finally:
        reset_request_id(token)


async def _http_bridge_receive_timeout_with_eventless_deadline(
    session: "_HTTPBridgeSession",
    receive_timeout: _WebSocketReceiveTimeout | None,
    *,
    now: float,
    stuck_gate_retire_after_seconds: float,
) -> _WebSocketReceiveTimeout | None:
    if session.closed:
        return receive_timeout
    async with session.pending_lock:
        deadlines = [
            deadline
            for request_state in session.pending_requests
            if (
                deadline := _http_bridge_eventless_precreated_deadline(
                    request_state,
                    stuck_gate_retire_after_seconds=stuck_gate_retire_after_seconds,
                )
            )
            is not None
        ]
    if not deadlines:
        return receive_timeout
    eventless_timeout = _WebSocketReceiveTimeout(
        timeout_seconds=max(0.0, min(deadlines) - now),
        error_code=_HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL,
        error_message="Upstream did not acknowledge response.create before the client-safe deadline",
        fail_all_pending=True,
    )
    if receive_timeout is None or eventless_timeout.timeout_seconds <= receive_timeout.timeout_seconds:
        return eventless_timeout
    return receive_timeout


async def _cancel_http_bridge_reader_child(
    task: asyncio.Task[Any] | None,
    *,
    label: str,
    scheduler_owner: Any,
    cleanup_tasks: set[asyncio.Task[None]] | None = None,
) -> bool:
    if task is None:
        return True
    if task.done():
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug("HTTP bridge reader child already failed during cleanup label=%s", label, exc_info=True)
        return True
    try:
        return bool(
            await _await_cancelled_task(
                task,
                label=label,
                cleanup_tasks=cleanup_tasks,
                scheduler=scheduler_for(scheduler_owner),
            )
        )
    except Exception:
        logger.debug("Failed to cancel HTTP bridge reader child label=%s", label, exc_info=True)
        return task.done()


async def _clear_durable_http_bridge_response_anchor(
    service: Any,
    session: "_HTTPBridgeSession",
) -> None:
    """Invalidate a durable proxy-injected anchor that proved eventless.

    Runs while ``session`` still owns the durable row (before retirement
    releases the lease), so the fenced write lands under the session's own
    owner epoch instead of silently losing the fence to a released owner.
    """
    if session.durable_session_id is None or session.durable_owner_epoch is None:
        return
    try:
        lookup = await service._durable_bridge.clear_live_session_response_anchor(
            session_id=session.durable_session_id,
            instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
            owner_epoch=session.durable_owner_epoch,
        )
    except Exception:
        logger.warning("Failed to clear durable HTTP bridge response anchor after stuck timeout", exc_info=True)
        return
    if lookup is None or lookup.owner_epoch != session.durable_owner_epoch or lookup.latest_response_id is not None:
        # None means the durable row is gone entirely (e.g. purged); an
        # epoch or anchor mismatch means a newer owner already claimed the
        # session before this fenced write executed. Either way, the anchor
        # was never actually cleared, so do not report an invalidation that
        # did not happen.
        return
    _log_http_bridge_event(
        "durable_anchor_invalidated",
        session.key,
        account_id=session.account.id,
        model=session.request_model,
        detail=_HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL,
        cache_key_family=session.key.affinity_kind,
        model_class=_extract_model_class(session.request_model) if session.request_model else None,
    )


async def _abandon_durable_http_bridge_continuity(
    service: Any,
    session: "_HTTPBridgeSession",
    *,
    detail: str = "repeated_zero_event_idle_timeout",
    settle_circuit: bool = False,
    expected_continuity: object = _POISON_ANCHOR_CAPTURE_UNAVAILABLE,
    authorized_episode: Any = None,
) -> bool:
    """Clear durable continuity before retiring a repeatedly poisoned bridge.

    ``rebind_session_account(clear_continuity=True)`` is an existing fenced
    write that clears the durable response/turn anchor and its alias rows while
    this worker still owns the session. The ordinary retirement path then
    closes the row and removes the process-local registrations.
    """
    if session.durable_session_id is None or session.durable_owner_epoch is None:
        return False
    # Captured BEFORE the continuity clear's await: this is the closest
    # snapshot to the episode the poison consult validated, and a sibling
    # replacing the circuit episode while the rebind is in flight must not
    # be mistaken for the authorizing one — the settle below clears only
    # the episode this abandonment invalidated.
    async with service._http_bridge_retry_circuit_lock:
        # The consulted episode outranks a registry re-read: a sibling
        # settle can remove the entry between the consult and this lock,
        # and a None capture would run the settle unfenced — free to clear
        # a replacement episode opened during the awaits below. The
        # registry read remains only for legacy callers with no consult.
        authorizing_state = (
            authorized_episode
            if authorized_episode is not None
            else service._http_bridge_retry_circuits.get(session.key)
        )
        abandonment_expected_episode = (
            (
                authorizing_state.persisted_updated_at_epoch,
                authorizing_state.consecutive_failures,
                authorizing_state.persisted_admission_generation,
            )
            if authorizing_state is not None
            else None
        )
    rebind_fence_kwargs: dict[str, Any] = {}
    if expected_continuity is not _POISON_ANCHOR_CAPTURE_UNAVAILABLE:
        # Fence the continuity clear on both anchors captured when the
        # episode was validated: a completion registering a fresh response
        # anchor or a turn-state write landing in between changes a column
        # and the fenced write matches nothing.
        expected_response_id, expected_turn_state = cast("tuple[str | None, str | None]", expected_continuity)
        rebind_fence_kwargs["expected_latest_response_id"] = expected_response_id
        rebind_fence_kwargs["expected_latest_turn_state"] = expected_turn_state
    try:
        cleared = await service._durable_bridge.rebind_session_account(
            session_id=session.durable_session_id,
            api_key_id=session.key.api_key_id,
            instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
            owner_epoch=session.durable_owner_epoch,
            account_id=session.account.id,
            clear_continuity=True,
            **rebind_fence_kwargs,
        )
    except Exception:
        logger.warning("Failed to abandon poisoned HTTP bridge continuity", exc_info=True)
        return False
    if not cleared:
        logger.warning(
            "Durable bridge continuity clear was fenced before poisoned anchor retirement",
            extra={
                "session_id": session.durable_session_id,
                "account_id": session.account.id,
            },
        )
        return False
    _log_http_bridge_event(
        "durable_anchor_poisoned",
        session.key,
        account_id=session.account.id,
        model=session.request_model,
        detail=detail,
        cache_key_family=session.key.affinity_kind,
        model_class=_extract_model_class(session.request_model) if session.request_model else None,
    )
    # Settle only when the requests this abandonment covers are actually
    # stranded. A stale-anchor rejection that still holds a verified full
    # resend is about to be replayed, and that replay claims the circuit
    # generation at dispatch (#1863); clearing the circuit under it removes the
    # fence it depends on, which is why `response.completed` also skips its
    # clear for such a replay. Settling unconditionally broke five variants of
    # the stale-owner replay suite, and settling for no funnel caller left the
    # production wedge cooling for 60s after its anchor was already gone.
    if not settle_circuit:
        return True
    # The circuit was opened by failures against the anchor this call just
    # removed, so its cooldown is now backing off a cause that no longer
    # exists. Leaving it running refuses requests that carry no anchor at all:
    # observed live as a burst of ~25 rejections logged
    # `reason=retry_circuit_cooldown_continuity_bound previous_response_id=None`
    # in the 60s after a successful clear, every one of which would have gone
    # upstream cleanly. A confirmed abandonment is proof the next attempt
    # cannot repeat that failure, which is the same evidence a completed
    # response carries, so settle the circuit the same way. A genuinely new
    # failure re-opens it at the usual threshold.
    # A sibling completion can race this settle after the continuity clear:
    # it registers a FRESH anchor and erases its own transitional tombstone,
    # and writing the tombstone here again would durably 404 every valid
    # follow-up riding that fresh anchor, with no registration left to erase
    # it. Re-read the continuity: an anchor that is present and different
    # from the one this abandonment removed is fresh evidence, and the
    # settle then writes a plain reset instead of the tombstone.
    abandonment_settled_detail: str | None = _HTTP_BRIDGE_RETRY_CIRCUIT_ANCHOR_ABANDONED_DETAIL
    abandoned_anchor, abandoned_turn_state = (
        (expected_continuity[0], expected_continuity[1])
        if isinstance(expected_continuity, tuple) and len(expected_continuity) == 2
        else (None, None)
    )

    def _continuity_is_fresh(observed: tuple[str | None, str | None] | None) -> bool:
        # Fresh evidence in EITHER continuity column: a delta can resolve
        # through the turn state alone, so a turn-state advance without a
        # response id is still continuity a tombstone must not fail closed.
        return observed is not None and (
            (observed[0] is not None and observed[0] != abandoned_anchor)
            or (observed[1] is not None and observed[1] != abandoned_turn_state)
        )

    if session.durable_session_id:
        try:
            post_clear_continuity = await service._durable_bridge.session_latest_continuity(
                session_id=session.durable_session_id
            )
        except Exception:
            # Unknown continuity keeps the tombstone: the stale-tombstone
            # cost is self-healing (the next completion settles and erases
            # it), while a missing tombstone silently drops delta context.
            post_clear_continuity = None
        if _continuity_is_fresh(post_clear_continuity):
            abandonment_settled_detail = None
    circuit_settled = await service._clear_http_bridge_retry_circuit(
        session,
        settled_detail=abandonment_settled_detail,
        settled_detail_authoritative=True,
        expected_episode=abandonment_expected_episode,
    )
    if not circuit_settled:
        # The clear reloads fresh state on every call, so one immediate
        # retry covers a transient durable failure or a double CAS miss
        # before the surviving cooldown is left to expire on its own. The
        # abandonment itself still reports success: the anchor is gone, the
        # marker must record that so the episode cannot clear now-empty
        # continuity again, and only the settlement is owed.
        circuit_settled = await service._clear_http_bridge_retry_circuit(
            session,
            settled_detail=abandonment_settled_detail,
            settled_detail_authoritative=True,
            expected_episode=abandonment_expected_episode,
        )
    if not circuit_settled:
        _log_http_bridge_event(
            "durable_circuit_settle_failed",
            session.key,
            account_id=session.account.id,
            model=session.request_model,
            detail=detail,
            cache_key_family=session.key.affinity_kind,
            model_class=_extract_model_class(session.request_model) if session.request_model else None,
        )
    if circuit_settled and abandonment_settled_detail is not None and session.durable_session_id:
        # The pre-settle re-read closes most of the window, but a sibling
        # registration can still land between that read and the settle
        # write — and its own tombstone cleanup ran BEFORE this settle
        # wrote a new one. Re-read once more after the write and erase the
        # tombstone this settle left when fresh continuity now exists; the
        # fenced detail-only rewrite defers to any newer write, and both
        # sides reconciling after their own writes makes every
        # interleaving converge.
        try:
            reconcile_continuity = await service._durable_bridge.session_latest_continuity(
                session_id=session.durable_session_id
            )
        except Exception:
            reconcile_continuity = None
        if _continuity_is_fresh(reconcile_continuity):
            await service._http_bridge_reconcile_transitional_tombstone(session)
    return True


async def _invalidate_denied_http_bridge_anchor(
    service: Any,
    session: "_HTTPBridgeSession",
    *,
    denied_response_id: str | None,
) -> bool:
    """Retire an anchor upstream has explicitly denied.

    ``previous_response_not_found`` against an anchor the proxy injected is a
    verdict, not a symptom: the id came from this proxy's own durable record,
    no client asked for it, and upstream says it does not exist. The poison
    counter cannot act on that verdict because it only scores reader failures
    (see ``_HTTP_BRIDGE_ANCHOR_POISON_DETAILS``), so the dead id survives at
    any threshold and is re-injected into the following turn, where the
    store-context trim strips the resent history against it and upstream never
    emits ``response.created``.

    Clearing costs nothing that is not already lost. The next turn simply
    dispatches unanchored with the history the client sends, which is the
    client's own replay rather than a server-side one, so no forked child
    response can be created against a parent this proxy cannot see.

    The durable clear is conditional on the denied id still being the durable
    latest response, and removes only that response alias. The in-memory clear
    is unconditional for the same id even when the durable write is fenced,
    because it strictly removes one way for the denied id to come back. A
    durable row that survives re-injects the id on a later turn, which is denied
    in turn and re-enters this path, so the clear is re-attempted rather than
    lost.

    ``closed`` only fences new admissions. Requests admitted before a session
    closed can still deliver a terminal denial and must publish its provenance
    and finish the same cleanup.
    """
    if denied_response_id is None:
        return False
    sibling_advanced = False
    async with session.lifecycle_lock:
        # Serialize publication with the submitter's final tombstone check and
        # upstream send. A sibling completion can advance the current carrier
        # while an already-prepared request still holds the denied id; that
        # request must remain fenced even when there is no current anchor left
        # to clear.
        session.denied_proxy_injected_anchor_generation += 1
        # Retain denial provenance after the session-local tombstone is retired.
        # A request that began on an absent canonical session otherwise receives
        # a successor with no local generation and can redispatch this id.
        durable_session_id = session.durable_session_id
        durable_owner_epoch = session.durable_owner_epoch
        durable_api_key_id = session.key.api_key_id
        durable_instance_id = _service_get_settings().http_responses_session_bridge_instance_id
        owner_key = durable_session_id if durable_session_id is not None else f"local:{id(session)}"
        recorded_generation = _record_http_bridge_denied_anchor_fence(
            service,
            denied_response_id,
            owner_key=owner_key,
            owner_epoch=durable_owner_epoch,
        )
        current_fence = _http_bridge_denied_anchor_fence_current_map(service).get(owner_key)
        recorded_entry = _http_bridge_denied_anchor_fence_entry(service, denied_response_id)
        record_won_owner_slot = (
            current_fence == denied_response_id
            and recorded_entry is not None
            and recorded_entry.owner_key == owner_key
            and recorded_entry.generation == recorded_generation
        )
        # Keep one current session-local tombstone.  Displaced ids remain
        # fenced in the process ledger while any prepared request pins them;
        # retaining every historical id here would make the session carrier
        # grow without bound and duplicate that ledger's ownership fence.  A
        # stale detached predecessor must not erase a successor's tombstone,
        # so only replace the set when this publication owns the current slot.
        if record_won_owner_slot:
            session.denied_proxy_injected_anchor_ids.clear()
            session.denied_proxy_injected_anchor_ids.add(denied_response_id)
        elif not session.denied_proxy_injected_anchor_ids:
            # A detached predecessor may still have a request pinned to its
            # own session object. Keep that one local tombstone without
            # growing a second historical slot beside a successor's entry.
            session.denied_proxy_injected_anchor_ids.add(denied_response_id)
        # Another request may have completed and advanced the anchor between
        # the denied dispatch and this frame. Only retire the id that was
        # refused.
        if session.last_completed_response_id != denied_response_id:
            sibling_advanced = True
        elif hasattr(session, "denied_proxy_injected_anchor_cleanup_pending") and recorded_entry is not None:
            # Only the current anchor needs durable/alias cleanup. A sibling
            # that already advanced the carrier leaves a historical fence for
            # any pinned request, but has no unresolved cleanup to preserve at
            # session close.
            session.denied_proxy_injected_anchor_cleanup_pending.add(denied_response_id)
    cleared = False
    no_durable_owner = durable_session_id is None or durable_owner_epoch is None
    if sibling_advanced:
        if no_durable_owner:
            _forget_http_bridge_denied_anchor_fence(
                service,
                denied_response_id,
                owner_key=owner_key,
                owner_epoch=durable_owner_epoch,
            )
        getattr(session, "denied_proxy_injected_anchor_cleanup_pending", set()).discard(denied_response_id)
        return False
    retry_durable_clear = False
    unregister_succeeded = False
    owner_matches_for_cleanup = False
    unregister_error: BaseException | None = None
    durable_error: BaseException | None = None
    try:
        try:
            if not no_durable_owner:
                lookup = await service._durable_bridge.clear_live_session_response_anchor_if_matches(
                    session_id=durable_session_id,
                    api_key_id=durable_api_key_id,
                    instance_id=durable_instance_id,
                    owner_epoch=durable_owner_epoch,
                    response_id=denied_response_id,
                )
                cleared = lookup is not None
                # ``None`` is a clean fenced no-match (the owner epoch or
                # latest response changed), not a durable failure.  Preserve
                # the local alias and tombstone for the newer owner, but do
                # not schedule background retries; raised failures below are
                # the retryable case.
        except Exception:
            retry_durable_clear = True
            logger.warning("Failed to clear denied HTTP bridge response anchor", exc_info=True)
        finally:
            try:
                if cleared or no_durable_owner:
                    async with session.lifecycle_lock:
                        owner_matches_for_cleanup = (
                            session.durable_session_id == durable_session_id
                            and session.durable_owner_epoch == durable_owner_epoch
                        )
                        if owner_matches_for_cleanup:
                            try:
                                unregister_result = await service._unregister_http_bridge_previous_response_id(
                                    session,
                                    denied_response_id,
                                    expected_durable_session_id=durable_session_id,
                                    expected_durable_owner_epoch=durable_owner_epoch,
                                )
                                unregister_succeeded = unregister_result is not False
                            except asyncio.CancelledError as exc:
                                unregister_error = exc
                            except Exception as exc:
                                unregister_error = exc
                                retry_durable_clear = True
            finally:
                async with session.lifecycle_lock:
                    if session.last_completed_response_id == denied_response_id:
                        session.last_completed_response_id = None
                        session.last_completed_response_account_id = None
                        session.last_completed_input_count = 0
                        session.last_completed_input_prefix_fingerprint = None
                        session.last_completed_output_items = ()
                        session.last_completed_output_response_id = None
                        session.last_pending_tool_calls.clear()
                    if owner_matches_for_cleanup and (cleared or no_durable_owner) and unregister_succeeded:
                        session.denied_proxy_injected_anchor_ids.discard(denied_response_id)
                        session.denied_proxy_injected_anchor_cleanup_pending.discard(denied_response_id)
                        session.denied_proxy_injected_anchor_generation += 1
                        _forget_http_bridge_denied_anchor_fence(
                            service,
                            denied_response_id,
                            owner_key=durable_session_id if durable_session_id is not None else f"local:{id(session)}",
                            owner_epoch=durable_owner_epoch,
                        )
                if retry_durable_clear:
                    _schedule_denied_http_bridge_anchor_clear_retry(
                        service,
                        session,
                        response_id=denied_response_id,
                        session_id=durable_session_id,
                        api_key_id=durable_api_key_id,
                        instance_id=durable_instance_id,
                        owner_epoch=durable_owner_epoch,
                        durable_cleared=cleared,
                    )
    except asyncio.CancelledError as exc:
        durable_error = exc
    if unregister_error is not None:
        raise unregister_error
    if durable_error is not None:
        raise durable_error
    return cleared


def _denied_proxy_injected_anchor_id(
    request_states: Iterable["_WebSocketRequestState"],
) -> str | None:
    """Choose the anchor a denial may retire, if any.

    Only an anchor shared exclusively by requests that codex-lb injected onto
    full-resend-shaped payloads can be retired. A client-supplied or delta-only
    sibling has no other way to convey prior context once its anchor is gone,
    which is the same rule the expired-anchor path applies before clearing
    durable continuity.
    """
    requests_by_anchor: dict[str, list[_WebSocketRequestState]] = {}
    for request_state in request_states:
        previous_response_id = request_state.previous_response_id
        if previous_response_id is not None:
            requests_by_anchor.setdefault(previous_response_id, []).append(request_state)

    safely_retirable_anchors = [
        previous_response_id
        for previous_response_id, grouped_request_states in requests_by_anchor.items()
        if all(
            request_state.proxy_injected_previous_response_id
            and request_state.proxy_injected_anchor_had_full_resend_payload
            for request_state in grouped_request_states
        )
    ]
    if len(safely_retirable_anchors) == 1:
        return safely_retirable_anchors[0]
    return None


async def _retire_denied_http_bridge_anchor(
    service: Any,
    session: "_HTTPBridgeSession",
    *,
    request_states: Iterable["_WebSocketRequestState"],
) -> None:
    """Best-effort retirement of an anchor upstream denied.

    Retirement is bookkeeping. It must never change how the denial itself is
    delivered downstream, so a failure here is logged and swallowed rather than
    escaping into terminal-event handling.
    """
    denied_response_id = _denied_proxy_injected_anchor_id(request_states)
    if denied_response_id is None:
        return
    try:
        await _invalidate_denied_http_bridge_anchor(
            service,
            session,
            denied_response_id=denied_response_id,
        )
    except Exception:
        logger.warning("Failed to retire a denied proxy-injected HTTP bridge anchor", exc_info=True)


def _is_request_input_error(event_type: str | None, payload: dict[str, JsonValue] | None) -> bool:
    """True when upstream refused the create for its input, so no reply follows.

    ``invalid_response`` is about the reply, not the input: upstream has been
    seen to answer the request after it.
    """
    code = _websocket_event_error_code(event_type, payload)
    return (
        _websocket_event_error_type(event_type, payload) == "invalid_request_error"
        and code is not None
        and code != "invalid_response"
    )


class _HTTPBridgeUpstreamEventsMixin:
    def _spawn_http_bridge_upstream_reader(self: Any, session: "_HTTPBridgeSession") -> asyncio.Task[None]:
        """Start the per-session upstream reader on the owner's scheduler."""

        return scheduler_for(self).create_task(self._relay_http_bridge_upstream_messages(session))

    async def _cancel_http_bridge_previous_reader(self: Any, old_reader: asyncio.Task[Any]) -> bool:
        """Cancel and drain a replaced upstream reader before a reconnect."""
        # The caller has committed to handoff; do not let the old reader parse another frame.
        old_reader.cancel()

        return await _await_cancelled_task(
            old_reader,
            label="http bridge upstream reader",
            cancel=False,
            cleanup_tasks=self._background_cleanup_tasks,
            scheduler=scheduler_for(self),
        )

    async def _await_http_bridge_registry_wait(self: Any, future: asyncio.Future[T], *, timeout: float) -> T:
        """Await a shared inflight/capacity registry future with a bounded timeout.

        Not ``wait_for(shield(...))``: shield attaches per-waiter callbacks to
        the shared registry future, which livelocks the event loop under mass
        timeout (see shared_future.py). The timed wait runs on the owner's
        scheduler so virtual time can expire it.
        """

        return await wait_on_shared_future(future, timeout=timeout, scheduler=scheduler_for(self))

    async def _fail_http_bridge_reader_and_maybe_retire(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        error_code: str,
        error_message: str,
        penalize_account: bool = True,
        retire_detail: str | None = None,
        force_retire: bool = False,
        upstream_close_code: int | None = None,
        response_events_seen: int | None = None,
        transport_classification: str | None = None,
        retry_circuit_attempt_selection: _HTTPBridgeRetryCircuitAttemptSelection | None = None,
        account_neutral_transport_drop: bool = False,
        failed_account: Any = None,
    ) -> bool:
        # Reconnect may have swapped session.account to a replacement that never
        # received the request; settlement and health stay with the failed socket.
        failed_account = failed_account if failed_account is not None else session.account
        scheduler = scheduler_for(self)
        session.closed = True
        async with session.pending_lock:
            failed_pending_count = sum(
                1
                for request_state in session.pending_requests
                if _http_bridge_request_counts_against_queue(request_state)
            )
            session.queued_request_count = max(0, session.queued_request_count - failed_pending_count)
            observed_response_events = max(
                (getattr(request_state, "response_event_count", 0) for request_state in session.pending_requests),
                default=0,
            )
            pending_request_states = list(session.pending_requests)
            if error_code == "payload_too_large" and upstream_close_code is not None:
                if len(pending_request_states) == 1 and _websocket_unacknowledged_dispatch(pending_request_states[0]):
                    error_message = _upstream_websocket_payload_too_large_message()
                else:
                    error_code = "stream_incomplete"
            if error_code != "payload_too_large":
                for request_state in pending_request_states:
                    if getattr(request_state, "response_create_max_bytes_override", None) is not None and (
                        _http_bridge_image_send_is_ambiguous(request_state)
                    ):
                        request_state.error_message_override = (
                            _http_bridge_eventless_timeout_message(0, ambiguous_image_send=True)
                            if retire_detail == _HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL
                            else _http_bridge_ambiguous_image_warning(
                                request_state.error_message_override or error_message
                            )
                        )
        upstream_output_seen = any(
            getattr(request_state, "upstream_model_output_seen", False) for request_state in pending_request_states
        )
        if retry_circuit_attempt_selection is None:
            retry_circuit_attempt_selection = _http_bridge_retry_circuit_attempt_selection_for_pending_requests(
                pending_request_states
            )
        retry_circuit_attempt_kwargs = {
            "retry_circuit_attempt_selection": retry_circuit_attempt_selection,
        }
        # The #1534 wedge shape: a reattached stream that streamed response
        # events whose ``response.created`` was never assigned. The eventless
        # watchdog and the durable-anchor clear both key on
        # ``response_event_count == 0`` and never trip on it, so quarantine
        # the session here so later requests stop re-attaching to it.
        _record_http_bridge_quarantine_wedged_pending(self, session, pending_request_states)
        observed_close_code = (
            upstream_close_code if upstream_close_code is not None else session.last_upstream_close_code
        )
        observed_response_events = (
            response_events_seen if response_events_seen is not None else observed_response_events
        )
        close_classification = (
            _classify_upstream_close(observed_close_code, response_events_seen=observed_response_events)
            if observed_close_code is not None
            else None
        )
        termination_detail = (
            "payload_too_large" if close_classification == "payload_too_large" else retire_detail or error_code
        )
        _log_http_bridge_event(
            "reader_failure",
            session.key,
            account_id=failed_account.id,
            model=session.request_model,
            pending_count=failed_pending_count,
            detail=error_code,
            error_message=_truncate_identifier(error_message),
            upstream_close_code=observed_close_code,
            response_events_seen=observed_response_events,
            transport_classification=transport_classification
            or (
                f"websocket_close_{close_classification}"
                if close_classification is not None
                else "websocket_transport_error"
            ),
            cache_key_family=session.key.affinity_kind,
            model_class=_extract_model_class(session.request_model) if session.request_model else None,
        )
        # Draining-only requests no longer count against the queue, but their
        # event-batcher contexts still belong to the disconnected operation
        # and must be discarded just like ordinary pending requests.
        operation_states: list[Any] = [
            request_state for request_state in pending_request_states if getattr(request_state, "operation_id", None)
        ]
        # Remove the disconnected attempt's in-memory spool before publishing
        # UNKNOWN/ACKNOWLEDGED state. A same-replica reconnect may reclaim the
        # operation as soon as that state is visible; discarding afterward
        # could then delete the replacement attempt's events.
        discard_operation = getattr(
            getattr(self, "_http_bridge_operation_event_batcher", None),
            "discard_operation",
            None,
        )
        if callable(discard_operation):
            for request_state in operation_states:
                operation_id = getattr(request_state, "operation_id", None)
                if operation_id:
                    await discard_operation(operation_id=operation_id)
        for request_state in operation_states:
            # A shared websocket can carry several logical response.create
            # requests. Classify each operation from its own event count;
            # using the session-wide maximum would mark an eventless
            # sibling as safely retryable after another request streamed.
            operation_state = (
                "acknowledged"
                if getattr(request_state, "response_event_count", 0) > 0
                or getattr(request_state, "upstream_model_output_seen", False)
                else "unknown"
            )
            if (
                error_code == "payload_too_large"
                and upstream_close_code is not None
                and close_classification == "payload_too_large"
                and len(pending_request_states) == 1
                and _websocket_unacknowledged_dispatch(
                    request_state,
                    send_attempted=getattr(request_state, "response_create_attempt_count", 0) > 0,
                )
                and request_state.operation_dispatched
                and session.durable_session_id is not None
                and session.durable_owner_epoch is not None
            ):
                # A peer rejection can be attributed only to a lone,
                # unacknowledged dispatch.
                try:
                    rejected = await self._durable_bridge.mark_operation_rejected(
                        operation_id=request_state.operation_id,
                        session_id=session.durable_session_id,
                        instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                        owner_epoch=session.durable_owner_epoch,
                        recovery_checkpoint=_http_bridge_unclaimed_recovery_checkpoint(request_state),
                    )
                except Exception:
                    logger.warning(
                        "Failed to persist rejected HTTP bridge operation operation_id=%s",
                        request_state.operation_id,
                        exc_info=True,
                    )
                else:
                    if rejected:
                        continue
            await _update_http_bridge_operation_state(
                self,
                session,
                request_state,
                state=operation_state,
            )
        if force_retire and retire_detail:
            _log_http_bridge_event(
                retire_detail,
                session.key,
                account_id=session.account.id,
                model=session.request_model,
                pending_count=failed_pending_count,
                detail=retire_detail,
                cache_key_family=session.key.affinity_kind,
                model_class=_extract_model_class(session.request_model) if session.request_model else None,
            )
        try:
            reservations_settled = await self._fail_pending_websocket_requests(
                account=failed_account,
                account_id_value=failed_account.id,
                pending_requests=session.pending_requests,
                pending_lock=session.pending_lock,
                error_code=error_code,
                error_message=error_message,
                api_key=None,
                response_create_gate=session.response_create_gate,
                penalize_account=penalize_account,
            )
            if (
                failed_pending_count > 0
                and reservations_settled is not False
                and observed_response_events == 0
                and not upstream_output_seen
                and (
                    retire_detail == _HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL
                    or account_neutral_transport_drop
                )
            ):
                # Only penalize the account after pending-request cleanup has
                # settled its API-key reservations. A failed release must not
                # be hidden behind an already-recorded timeout health signal.
                # Account-neutral abrupt drops share the same windowed signal:
                # one drop is infrastructure noise, but repeated eventless
                # drops on the same account remain evidence of an account-side
                # fault and must still drain it (issue #1754).
                await _record_http_bridge_account_timeout_signal(
                    self,
                    session,
                    account=failed_account,
                    detail=(
                        "eventless_transport_drop"
                        if account_neutral_transport_drop
                        else _HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL
                    ),
                )
        finally:
            originating_reader = asyncio.current_task()
            cleanup_tasks = getattr(self, "_background_cleanup_tasks", None)

            def track_deferred_retirement(task: asyncio.Task[Any]) -> None:
                if isinstance(cleanup_tasks, set):
                    cleanup_tasks.add(task)
                    task.add_done_callback(cleanup_tasks.discard)

            if session.admission_waiter_count > 0 and not force_retire:
                retry_circuit_detail = None
                if close_classification == "clean":
                    retry_circuit_detail = "clean_close"
                elif observed_response_events == 0 and close_classification != "payload_too_large":
                    retry_circuit_detail = next(
                        (
                            detail
                            for detail in (retire_detail, error_code)
                            if detail in {"stream_incomplete", "stream_idle_timeout", "upstream_keepalive_timeout"}
                        ),
                        None,
                    )
                # Mirror the terminal, grouped, and direct-retirement paths:
                # a failed request that still holds a verified safe replay is
                # about to re-dispatch and claim the circuit generation, so it
                # must not strike the circuit or reach the poison clear here
                # either. A pre-drain handoff with no states keeps striking.
                pending_states_present = [state for state in pending_request_states if state is not None]
                reader_strike_eligible = not pending_states_present or any(
                    not _http_bridge_request_state_holds_safe_replay(state) for state in pending_states_present
                )
                reader_retired = False
                reader_cancellation: asyncio.CancelledError | None = None
                if failed_pending_count > 0 and retry_circuit_detail is not None and reader_strike_eligible:
                    reader_strike_detail = retry_circuit_detail

                    async def _reader_strike_and_clear() -> bool:
                        consecutive_failures = (
                            await self._record_http_bridge_retry_circuit_failure_for_attempt_selection(
                                session,
                                detail=reader_strike_detail,
                                selection=retry_circuit_attempt_selection,
                            )
                        )
                        poison_candidate_detail = await self._http_bridge_effective_anchor_poison_detail(
                            session, reader_strike_detail
                        )
                        poison_episode = None
                        poison_expected_anchor: object = _POISON_ANCHOR_CAPTURE_UNAVAILABLE
                        if poison_candidate_detail is not None and observed_response_events == 0:
                            # The consult returns the exact episode it
                            # validated; the marker below scopes to it.
                            poison_episode, poison_expected_anchor = await self._http_bridge_poison_anchor_clear_owed(
                                session,
                                consecutive_failures=consecutive_failures,
                            )
                        if poison_candidate_detail is None or poison_episode is None:
                            return False
                        durable_cleared = await _abandon_durable_http_bridge_continuity(
                            self,
                            session,
                            detail=poison_candidate_detail,
                            settle_circuit=_http_bridge_abandonment_may_settle_circuit(pending_request_states),
                            expected_continuity=poison_expected_anchor,
                            authorized_episode=poison_episode,
                        )
                        if not durable_cleared:
                            _log_http_bridge_event(
                                "durable_anchor_poison_clear_failed",
                                session.key,
                                account_id=session.account.id,
                                model=session.request_model,
                                pending_count=session.admission_waiter_count,
                                detail=poison_candidate_detail,
                                cache_key_family=session.key.affinity_kind,
                                model_class=(
                                    _extract_model_class(session.request_model) if session.request_model else None
                                ),
                            )
                            return False
                        await self._http_bridge_mark_poison_anchor_cleared(session, episode=poison_episode)
                        if session.upstream_reader is originating_reader:
                            session.upstream_reader = None
                        await self._retire_stale_pending_http_bridge_session(
                            session,
                            detail=poison_candidate_detail,
                            response_events_seen=observed_response_events,
                            # Reader-failure retirement must never revive: the
                            # pending turns were already terminally failed and
                            # this reader is condemned, so a post-suspension
                            # liveness signal (which durable-anchor
                            # rehydration can spoof without upstream evidence)
                            # would only leave a readerless session registered.
                            allow_liveness_revive=False,
                            **retry_circuit_attempt_kwargs,
                        )
                        return True

                    # The failed requests are already drained and finalized,
                    # so a cancellation escaping the strike, the episode
                    # consult, or the rebind would leave an at-threshold
                    # poisoned anchor stored with no retirement left to retry
                    # the abandonment. Defer cancellation across the whole
                    # settlement like the grouped path, then re-raise it.
                    reader_settlement_task = scheduler.create_task(
                        _reader_strike_and_clear(),
                        name=f"http-bridge-reader-poison-settlement-{session.durable_session_id}",
                    )
                    track_deferred_retirement(reader_settlement_task)
                    reader_retired, reader_cancellation = await _await_task_deferring_cancellation(
                        reader_settlement_task
                    )
                if reader_retired is True:
                    force_retire = True
                    if reader_cancellation is not None:
                        raise reader_cancellation
                else:
                    if reader_cancellation is not None:
                        raise reader_cancellation
                    _log_http_bridge_event(
                        "retire_deferred_for_admission_waiter",
                        session.key,
                        account_id=session.account.id,
                        model=session.request_model,
                        pending_count=session.admission_waiter_count,
                        detail=termination_detail,
                        cache_key_family=session.key.affinity_kind,
                        model_class=_extract_model_class(session.request_model) if session.request_model else None,
                    )
            else:
                if close_classification == "clean" and failed_pending_count > 0:
                    waiterless_retirement = self._retire_stale_pending_http_bridge_session(
                        session,
                        detail=error_code,
                        retry_circuit_detail="clean_close",
                        response_events_seen=observed_response_events,
                        retired_request_count=failed_pending_count,
                        retired_request_states=pending_request_states,
                        # See the poison branch above: reader-failure
                        # retirement never revives a condemned session.
                        allow_liveness_revive=False,
                        **retry_circuit_attempt_kwargs,
                    )
                else:
                    waiterless_retirement = self._retire_stale_pending_http_bridge_session(
                        session,
                        detail=termination_detail,
                        response_events_seen=observed_response_events,
                        # ``_fail_pending_websocket_requests`` has already
                        # claimed and drained these states. Carry the count
                        # and the pre-drain state snapshot sampled under
                        # ``pending_lock`` across that ownership transfer, so
                        # normal reader failures still consume one strike and
                        # a drained safe-replay holder still blocks the
                        # settlement. The deferred/poison branch records its
                        # own strike above and intentionally does not pass it.
                        retired_request_count=failed_pending_count,
                        retired_request_states=pending_request_states,
                        # See the poison branch above: reader-failure
                        # retirement never revives a condemned session.
                        allow_liveness_revive=False,
                        **retry_circuit_attempt_kwargs,
                    )
                # The failed requests are already drained and finalized, so a
                # relay cancellation escaping this direct retirement would
                # skip the waiterless strike, the episode consult, the
                # poisoned-anchor abandonment, and the detach/close work with
                # no remaining request lifecycle to retry them. Defer
                # cancellation across the whole retirement like the
                # admission-waiter branch above, then re-raise it.
                waiterless_retirement_task = scheduler.create_task(
                    waiterless_retirement,
                    name=f"http-bridge-waiterless-retirement-{session.durable_session_id}",
                )
                track_deferred_retirement(waiterless_retirement_task)
                if session.upstream_reader is originating_reader:
                    session.upstream_reader = None
                _waiterless_result, waiterless_cancellation = await _await_task_deferring_cancellation(
                    waiterless_retirement_task
                )
                if waiterless_cancellation is not None:
                    raise waiterless_cancellation
        return force_retire or session.admission_waiter_count == 0

    async def _relay_http_bridge_upstream_messages(
        self: Any,
        session: "_HTTPBridgeSession",
    ) -> None:
        scheduler = scheduler_for(self)
        clock = clock_for(self)
        runtime_settings = _service_get_settings()
        relay_upstream = session.upstream
        receive_task: asyncio.Task[tuple[UpstreamWebSocketMessage, str | None]] | None = None
        wakeup_task: asyncio.Task[bool] | None = None
        reader_failure_retry_circuit_attempt_selection: _HTTPBridgeRetryCircuitAttemptSelection | None = None
        reader_settled_states: list[_WebSocketRequestState] = []

        def claim_reader_terminal_settlement_locked() -> None:
            for pending_state in session.pending_requests:
                if not pending_state.pending_reader_terminal_settlement:
                    pending_state.pending_reader_terminal_settlement = True
                    reader_settled_states.append(pending_state)

        def clear_reader_terminal_settlement() -> None:
            for settled_state in reader_settled_states:
                settled_state.pending_reader_terminal_settlement = False
            reader_settled_states.clear()

        async def receive_terminal_message() -> tuple[UpstreamWebSocketMessage, str | None]:
            try:
                return await session.upstream.receive(), None
            except UpstreamWebSocketTransportError as exc:
                error_message = str(exc)
                return (
                    UpstreamWebSocketMessage(
                        kind="error", error=error_message, error_code=exc.error_code, transport_ended=True
                    ),
                    error_message,
                )

        try:
            while True:
                reader_failure_retry_circuit_attempt_selection = None
                # Clear before taking the deadline snapshot. A send before the
                # clear is represented by its timestamp; a send after it leaves
                # the event set and wakes the persistent receive wait below.
                session.upstream_reader_wakeup.clear()
                # The wakeup waiter is reused across iterations while it is
                # still pending. A set() that landed while the previous
                # message was being processed completed it; that send is
                # already represented in the snapshot below, so consume the
                # fired waiter here without awaiting and re-arm it before the
                # next wait.
                if wakeup_task is not None and wakeup_task.done():
                    wakeup_task.result()
                    wakeup_task = None
                receive_timeout = await self._next_websocket_receive_timeout(
                    session.pending_requests,
                    pending_lock=session.pending_lock,
                    proxy_request_budget_seconds=_http_bridge_request_budget_seconds(runtime_settings),
                    stream_idle_timeout_seconds=runtime_settings.stream_idle_timeout_seconds,
                )
                stuck_gate_retire_after_seconds = float(
                    _http_bridge_helpers.HTTP_BRIDGE_STUCK_GATE_RETIRE_AFTER_SECONDS
                )
                receive_timeout = await _http_bridge_receive_timeout_with_eventless_deadline(
                    session,
                    receive_timeout,
                    now=clock.monotonic(),
                    stuck_gate_retire_after_seconds=stuck_gate_retire_after_seconds,
                )
                if receive_task is None:
                    receive_task = scheduler.create_task(receive_terminal_message())

                message: UpstreamWebSocketMessage | None = None
                receive_error_message: str | None = None
                timed_out = False
                if receive_task.done():
                    message, receive_error_message = receive_task.result()
                    receive_task = None
                elif receive_timeout is not None and receive_timeout.timeout_seconds <= 0:
                    timed_out = True
                else:
                    # Event.wait() waiters are level-triggered: a waiter
                    # registered before clear() still fires on the next set(),
                    # so a pending waiter stays valid across iterations and is
                    # only re-created after it fires. Cancelling it per
                    # message cost a create_task + sleep(0) + cancel + timed
                    # asyncio.wait round trip; the finally below cancels the
                    # long-lived waiter once at loop exit.
                    if wakeup_task is None:
                        wakeup_task = scheduler.create_task(session.upstream_reader_wakeup.wait())
                    done, _pending = await scheduler.wait(
                        (receive_task, wakeup_task),
                        timeout=receive_timeout.timeout_seconds if receive_timeout is not None else None,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if receive_task in done:
                        message, receive_error_message = receive_task.result()
                        receive_task = None
                    elif wakeup_task in done:
                        wakeup_task.result()
                        wakeup_task = None
                        continue
                    else:
                        timed_out = True

                if timed_out:
                    if receive_timeout is None:
                        raise RuntimeError("HTTP bridge reader timed out without a timeout contract")
                    if receive_timeout.error_code == _HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL:
                        if receive_task is not None and receive_task.done():
                            continue
                        async with session.lifecycle_lock:
                            # Send-failure cleanup marks the session closed and
                            # disarms the timestamp while holding this lock.
                            # Do not race that caller's terminal settlement.
                            if session.closed:
                                continue
                            now = clock.monotonic()
                            async with session.pending_lock:
                                if receive_task is not None and receive_task.done():
                                    continue
                                expired_request_states = [
                                    request_state
                                    for request_state in session.pending_requests
                                    if (
                                        deadline := _http_bridge_eventless_precreated_deadline(
                                            request_state,
                                            stuck_gate_retire_after_seconds=stuck_gate_retire_after_seconds,
                                        )
                                    )
                                    is not None
                                    and deadline <= now
                                ]
                                if not expired_request_states:
                                    continue
                                expired_retry_circuit_attempt_selection = (
                                    _http_bridge_retry_circuit_attempt_selection_for_pending_requests(
                                        expired_request_states
                                    )
                                )
                                reader_failure_retry_circuit_attempt_selection = expired_retry_circuit_attempt_selection
                                pending_count = len(session.pending_requests)
                                # A delta-only request has no other way to
                                # convey prior context once its anchor is
                                # cleared, so only clear anchors codex-lb
                                # injected onto a full-resend-shaped payload.
                                expired_proxy_injected_anchor = any(
                                    request_state.proxy_injected_previous_response_id
                                    and request_state.proxy_injected_anchor_had_full_resend_payload
                                    for request_state in expired_request_states
                                )

                            # Do not mutate durable continuity while a receive
                            # may still deliver the response event that proves
                            # this timeout stale. The non-cancellable branch
                            # remains fail-closed, so it clears immediately
                            # before its forced retirement.
                            force_retire = False
                            if receive_task is not None:
                                receive_cancelled = await _cancel_http_bridge_reader_child(
                                    receive_task,
                                    label="HTTP bridge upstream receive after missing response.created",
                                    cleanup_tasks=self._background_cleanup_tasks,
                                    scheduler_owner=self,
                                )
                                if receive_task.done() and not receive_task.cancelled():
                                    # A response (or a typed receive failure)
                                    # won the race with timeout handling. Let
                                    # the normal reader path settle it.
                                    continue
                                force_retire = not receive_cancelled and not receive_task.cancelled()
                                if not force_retire:
                                    receive_task = None
                            async with session.pending_lock:
                                for request_state in session.pending_requests:
                                    if request_state.failure_phase_override is None:
                                        request_state.failure_phase_override = "upstream"
                                    if request_state.failure_detail_override is None:
                                        request_state.failure_detail_override = (
                                            _HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL
                                        )
                            if force_retire:
                                # Do not reconnect while the old receive task
                                # still owns the superseded socket. The ordinary
                                # timeout path takes the same fail-closed branch;
                                # retain the explicit account-neutral timeout
                                # classification rather than routing through the
                                # generic reader-crash account penalty path.
                                if expired_proxy_injected_anchor:
                                    await _clear_durable_http_bridge_response_anchor(self, session)
                                _record_http_bridge_quarantine_eventless_timeout(self, session)
                                session.closed = True
                                await self._fail_http_bridge_reader_and_maybe_retire(
                                    session,
                                    error_code="upstream_request_timeout",
                                    error_message=receive_timeout.error_message,
                                    penalize_account=False,
                                    retire_detail=_HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL,
                                    force_retire=True,
                                    retry_circuit_attempt_selection=expired_retry_circuit_attempt_selection,
                                )
                                break
                            # A successfully cancelled receive cannot deliver
                            # a late response event, so this is the safe point
                            # to persist the durable-anchor invalidation.
                            if expired_proxy_injected_anchor:
                                await _clear_durable_http_bridge_response_anchor(self, session)
                            # Count the eventless retire toward the repeated-
                            # wedge quarantine; the first strike still goes
                            # through the bounded pre-created recovery below.
                            _record_http_bridge_quarantine_eventless_timeout(self, session)
                            _record_http_bridge_stuck_retire(
                                reason=_HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL,
                                session=session,
                            )
                            _log_http_bridge_event(
                                "missing_response_created_timeout",
                                session.key,
                                account_id=session.account.id,
                                model=session.request_model,
                                pending_count=pending_count,
                                detail=_HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL,
                                cache_key_family=session.key.affinity_kind,
                                model_class=(
                                    _extract_model_class(session.request_model) if session.request_model else None
                                ),
                            )
                            # A fresh, self-contained hard request can use the
                            # same bounded pre-created recovery as the idle
                            # timeout path. Keep the session open until the
                            # recovery routine claims the handoff; otherwise
                            # its retry gate would reject the request as
                            # already retired. Continuity-bound requests still
                            # fail closed in _retry_http_bridge_precreated_request.
                            failed_socket_account = session.account
                            retried = await self._retry_http_bridge_precreated_request(session)
                            if retried:
                                continue
                            session.closed = True
                            await self._fail_http_bridge_reader_and_maybe_retire(
                                session,
                                failed_account=failed_socket_account,
                                error_code="upstream_request_timeout",
                                error_message=receive_timeout.error_message,
                                penalize_account=False,
                                retire_detail=_HTTP_BRIDGE_MISSING_RESPONSE_CREATED_TIMEOUT_DETAIL,
                                force_retire=True,
                                retry_circuit_attempt_selection=expired_retry_circuit_attempt_selection,
                            )
                        break

                    async with session.pending_lock:
                        retry_circuit_attempt_selection = (
                            _http_bridge_retry_circuit_attempt_selection_for_pending_requests(
                                tuple(session.pending_requests)
                            )
                        )
                        reader_failure_retry_circuit_attempt_selection = retry_circuit_attempt_selection
                    if receive_task is not None:
                        receive_cancelled = await _cancel_http_bridge_reader_child(
                            receive_task,
                            label="HTTP bridge upstream receive after timeout",
                            cleanup_tasks=self._background_cleanup_tasks,
                            scheduler_owner=self,
                        )
                        if not receive_cancelled:
                            raise RuntimeError("HTTP bridge upstream receive did not cancel after timeout")
                        receive_task = None
                    failed_socket_account = session.account
                    retried = await self._retry_http_bridge_precreated_request(session)
                    if retried:
                        continue
                    async with session.lifecycle_lock:
                        if session.send_settlement_claimed:
                            break
                        await self._fail_http_bridge_reader_and_maybe_retire(
                            session,
                            failed_account=failed_socket_account,
                            error_code=receive_timeout.error_code,
                            error_message=receive_timeout.error_message,
                            retry_circuit_attempt_selection=retry_circuit_attempt_selection,
                        )
                    break

                if message is None:
                    raise RuntimeError("HTTP bridge upstream receive completed without a message")
                if message.kind == "text" and message.text is not None:
                    session.last_upstream_close_code = None
                    if EVENT_MARKER in message.text:
                        publish_live_usage(
                            parse_rate_limit_event_text(message.text),
                            account_id=session.account.id,
                            chatgpt_account_id=session.account.chatgpt_account_id,
                        )
                    await self._process_http_bridge_upstream_text(
                        session,
                        message.text,
                        message=message,
                        scheduler=scheduler,
                        clock=clock,
                    )
                    if session.reply_ledger().orphaned:
                        # Output frames carry no response id, so the ownerless
                        # response cannot be told apart from any other stream
                        # on this socket. Stop reading before it is delivered.
                        async with session.lifecycle_lock:
                            await self._fail_http_bridge_reader_and_maybe_retire(
                                session,
                                error_code="stream_incomplete",
                                error_message="Upstream answered a request that is no longer waiting",
                                penalize_account=False,
                                retire_detail="ownerless_response",
                                force_retire=True,
                            )
                        break
                    if await self._retire_http_bridge_after_drain_if_ready(session):
                        break
                    continue

                local_close_initiated = bool(getattr(message, "local_close_initiated", False))
                async with session.pending_lock:
                    claim_reader_terminal_settlement_locked()
                    archive_request_state = session.pending_requests[0] if len(session.pending_requests) == 1 else None
                    attributed_peer_1009_rejection = (
                        archive_request_state is not None
                        and not local_close_initiated
                        and _websocket_unacknowledged_dispatch(
                            archive_request_state,
                            send_attempted=getattr(archive_request_state, "response_create_attempt_count", 0) > 0,
                        )
                    )
                    response_events_seen = max(
                        (request_state.response_event_count for request_state in session.pending_requests),
                        default=0,
                    )
                    accepted_response_pending = any(
                        request_state.response_id is not None and not request_state.awaiting_response_created
                        for request_state in session.pending_requests
                    )
                    reader_failure_retry_circuit_attempt_selection = (
                        _http_bridge_retry_circuit_attempt_selection_for_pending_requests(
                            tuple(session.pending_requests)
                        )
                    )
                _archive_http_bridge_upstream_message(session, message, archive_request_state)
                session.last_upstream_close_generation += 1
                session.last_upstream_close_code = message.close_code
                retried = False
                # A replay reconnect can swap session.account before refusing
                # on the deadline; attribute this socket's failure to the
                # account that owned it.
                failed_socket_account = session.account
                account_neutral = is_account_neutral_websocket_error_code(message.error_code)
                terminal_transport_loss = message.kind == "close" or (
                    message.kind == "error" and message.transport_ended
                )
                close_classification = (
                    _classify_upstream_close(message.close_code, response_events_seen=response_events_seen)
                    if message.close_code is not None
                    else None
                )
                # A peer 1009 ends this transport without replay. Settlement
                # attributes the rejection only when one unacknowledged send
                # received a peer-initiated close rather than a local close reply.
                payload_too_large_close = (
                    message.kind in ("close", "error")
                    and close_classification == "payload_too_large"
                    and attributed_peer_1009_rejection
                )
                replay_allowed = not account_neutral and close_classification != "payload_too_large"
                failure_code = (
                    "stream_incomplete"
                    if message.error_code == UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE
                    else "payload_too_large"
                    if payload_too_large_close
                    else message.error_code or "stream_incomplete"
                )
                # Socket loss permits one fresh connection only before any
                # response event or buffered output. Continuity and durable
                # acknowledgement guards remain owned by the retry path.
                if (
                    terminal_transport_loss
                    and replay_allowed
                    and archive_request_state is not None
                    and response_events_seen == 0
                    and not getattr(archive_request_state, "upstream_model_output_seen", False)
                    and session.send_settlement_claimed is None
                ):
                    if archive_request_state.replay_count > 0 and failure_code == "upstream_unavailable":
                        failure_code = "stream_incomplete"
                    retried = await self._retry_http_bridge_precreated_request(session, zero_event_replay=True)
                elif not terminal_transport_loss and replay_allowed and not accepted_response_pending:
                    retried = await self._retry_http_bridge_precreated_request(session)
                if retried:
                    async with session.pending_lock:
                        clear_reader_terminal_settlement()
                    continue
                # A missing close frame is transport evidence, not account
                # evidence. Response progress still blocks replay, but does not
                # make a frame-less socket loss account-attributable. Only
                # genuinely eventless drops feed the windowed account signal
                # inside the failure path.
                # Only terminal transport messages qualify: a protocol-invalid
                # binary frame also carries no close code but did not end the
                # socket, so it keeps the existing penalty semantics.
                account_neutral_transport_drop = (
                    terminal_transport_loss
                    and not account_neutral
                    and _is_account_neutral_transport_drop(
                        message.close_code,
                        close_frame_received=message.close_frame_received,
                    )
                )
                async with session.lifecycle_lock:
                    if session.send_settlement_claimed:
                        # A submitter publishes this dedicated claim beside the
                        # failing send while holding lifecycle_lock. ``closed``
                        # alone is only an admission/retirement state and must
                        # never suppress settlement of still-pending siblings.
                        break
                    await self._fail_http_bridge_reader_and_maybe_retire(
                        session,
                        failed_account=failed_socket_account,
                        error_code=failure_code,
                        error_message=(
                            receive_error_message
                            if receive_error_message is not None
                            else _upstream_websocket_disconnect_message(message)
                        ),
                        upstream_close_code=message.close_code,
                        response_events_seen=response_events_seen,
                        transport_classification=(
                            f"websocket_close_{close_classification}"
                            if close_classification is not None
                            else "websocket_transport_error"
                        ),
                        retry_circuit_attempt_selection=reader_failure_retry_circuit_attempt_selection,
                        penalize_account=(
                            close_classification != "payload_too_large"
                            and not account_neutral
                            and not account_neutral_transport_drop
                            and not (message.kind == "close" and close_classification == "clean")
                        ),
                        account_neutral_transport_drop=account_neutral_transport_drop,
                        **(
                            # An admission waiter must not inherit a socket whose
                            # heartbeat already proved it dead. Other failures
                            # preserve the existing deferred-retirement handoff.
                            {"force_retire": True}
                            if message.error_code == UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE
                            else {}
                        ),
                    )
                break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            async with session.pending_lock:
                claim_reader_terminal_settlement_locked()
                if reader_failure_retry_circuit_attempt_selection is None:
                    # A receive/processing exception can jump here before the
                    # ordinary timeout or close branches publish their snapshot.
                    # Capture before waiting for lifecycle ownership so a
                    # concurrent recovery cannot replace the failed physical send.
                    reader_failure_retry_circuit_attempt_selection = (
                        _http_bridge_retry_circuit_attempt_selection_for_pending_requests(
                            tuple(session.pending_requests)
                        )
                    )
            logger.warning(
                "HTTP bridge upstream reader crashed account_id=%s bridge_kind=%s",
                session.account.id,
                session.key.affinity_kind,
                exc_info=True,
            )
            error_code = exc.error_code if isinstance(exc, UpstreamWebSocketTransportError) else "stream_incomplete"
            account_neutral = is_account_neutral_websocket_error_code(error_code)
            async with session.lifecycle_lock:
                if not session.send_settlement_claimed:
                    # Match the message path above when receive() raises while
                    # a concurrent send failure already owns settlement.
                    await self._fail_http_bridge_reader_and_maybe_retire(
                        session,
                        error_code=error_code,
                        error_message=(
                            str(exc)
                            if isinstance(exc, UpstreamWebSocketTransportError)
                            else "HTTP bridge upstream reader crashed before response.completed"
                        ),
                        penalize_account=not account_neutral,
                        retry_circuit_attempt_selection=reader_failure_retry_circuit_attempt_selection,
                        # Preserve ordinary crash handoff behavior, but never hand
                        # a heartbeat-expired socket to an admission waiter.
                        **({"force_retire": True} if error_code == UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE else {}),
                    )
        finally:
            # Mark the socket this reader owned closed before the child
            # cancellations below suspend: the persistent wakeup waiter is
            # normally still pending here, and a recovery that replaces the
            # socket during that suspension clears the flag itself after
            # swapping ``session.upstream``.
            if session.upstream is relay_upstream:
                session.closed = True
            clear_reader_terminal_settlement()
            await _cancel_http_bridge_reader_child(
                wakeup_task,
                label="HTTP bridge reader wakeup wait",
                cleanup_tasks=self._background_cleanup_tasks,
                scheduler_owner=self,
            )
            await _cancel_http_bridge_reader_child(
                receive_task,
                label="HTTP bridge upstream receive",
                cleanup_tasks=self._background_cleanup_tasks,
                scheduler_owner=self,
            )

    async def _process_http_bridge_upstream_text(
        self: Any,
        session: "_HTTPBridgeSession",
        text: str,
        *,
        message: UpstreamWebSocketMessage | None = None,
        scheduler: Scheduler | None = None,
        clock: Clock | None = None,
    ) -> None:
        # The relay loop resolves the collaborators once per session and passes
        # them down; the fallback only serves direct callers (tests).
        if scheduler is None:
            scheduler = scheduler_for(self)
        if clock is None:
            clock = clock_for(self)
        # A websocket text frame is one JSON document, including pretty JSON.
        # SSE data-line extraction would discard its unprefixed continuation lines.
        if message is not None and message.responses_interpreted and message.payload is not None:
            if message.payload_has_finite_numbers is False:
                payload = None
            elif message.payload_has_finite_numbers is True:
                payload = message.payload
            else:
                payload = message.payload if websocket_event_payload_has_finite_numbers(message.payload) else None
            event_type = message.event_type
            routing = message.routing
        else:
            payload = parse_websocket_event_payload(text)
            event_type = classify_event_type(payload)
            routing = None
        if payload is None:
            # Rejected JSON is diagnostic data, never a raw downstream SSE event.
            async with session.pending_lock:
                archive_request_state = session.pending_requests[0] if len(session.pending_requests) == 1 else None
                _archive_http_bridge_upstream_text(session, text, archive_request_state)
            return
        event_block = format_sse_event_from_text(payload, text)
        event = parse_sse_event_payload(payload) if event_type in _LIFECYCLE_EVENT_TYPES else None
        completed_delivery_scope = _HTTPBridgeCompletedDeliveryScope() if event_type == "response.completed" else None
        claimed_terminal_request_states: list[_WebSocketRequestState] = []
        try:
            await self._process_parsed_http_bridge_upstream_event(
                session,
                text=text,
                event_block=event_block,
                payload=payload,
                event=event,
                event_type=event_type,
                response_id=_websocket_response_id(event, payload, routing=routing),
                completed_delivery_scope=completed_delivery_scope,
                claimed_terminal_request_states=claimed_terminal_request_states,
                scheduler=scheduler,
                clock=clock,
            )
        except BaseException:
            # Includes CancelledError. A terminal request popped from
            # session.pending_requests is owned exclusively by this
            # bookkeeping continuation: the reader's failure path and the
            # downstream detach backstop only settle requests still in
            # pending ownership, so an abort here would otherwise leak the
            # API-key reservation and its heartbeat forever (issue #1594).
            await self._settle_aborted_http_bridge_terminal_states(
                session,
                claimed_terminal_request_states,
            )
            raise
        else:
            for claimed_request_state in claimed_terminal_request_states:
                claimed_request_state.terminal_settlement_phase = None
        finally:
            try:
                if completed_delivery_scope is not None:

                    async def cleanup_completed_delivery_scope() -> None:
                        async with session.pending_lock:
                            completed_delivery_scope.active = False
                            if completed_delivery_scope.detach_requested:
                                # A downstream detach that raced terminal delivery
                                # leaves the producer's claim intact until this
                                # continuation finishes.  Once the scope is no
                                # longer active, release the queue and its byte
                                # reservations; no consumer can still own it.
                                for request_state in claimed_terminal_request_states:
                                    if request_state.completed_delivery_scope is not completed_delivery_scope:
                                        continue
                                    event_queue = request_state.event_queue
                                    # If terminal persistence aborted before the
                                    # terminal event was published, an attached
                                    # consumer still owns this queue. Leave it live
                                    # so the stream's normal idle-timeout path can
                                    # emit a failure event; revoking it here would
                                    # turn the abort into a silent EOS. A visible
                                    # delayed consumer may still attach to a
                                    # terminal-enqueued queue; only an explicit
                                    # detach or missing terminal makes it orphaned.
                                    consumer_started = getattr(
                                        request_state,
                                        "event_queue_consumer_started",
                                        False,
                                    )
                                    consumer_detached = consumer_started and request_state.event_queue_revoked.is_set()
                                    detached_before_consumer = not consumer_started
                                    terminal_missing_without_consumer = (
                                        not completed_delivery_scope.terminal_enqueued and not consumer_started
                                    )
                                    if (
                                        consumer_detached
                                        or detached_before_consumer
                                        or terminal_missing_without_consumer
                                    ):
                                        request_state.event_queue = None
                                        request_state.event_queue_revoked.set()
                                        discard = getattr(event_queue, "discard", None)
                                        if callable(discard):
                                            discard()

                    cleanup_task = scheduler.create_task(
                        cleanup_completed_delivery_scope(),
                        name="http-bridge-completed-delivery-cleanup",
                    )
                    _, deferred_cancellation = await _await_task_deferring_cancellation(cleanup_task)
                    if deferred_cancellation is not None:
                        raise deferred_cancellation
            finally:
                if claimed_terminal_request_states:
                    session.active_terminal_settlement_count = max(
                        0,
                        session.active_terminal_settlement_count - len(claimed_terminal_request_states),
                    )

    async def _settle_aborted_http_bridge_terminal_states(
        self: Any,
        session: "_HTTPBridgeSession",
        request_states: list[_WebSocketRequestState],
    ) -> None:
        """Settle claimed-but-unfinalized terminal requests after an abort.

        Once terminal-event bookkeeping pops a request from
        ``session.pending_requests`` it is the sole owner of that request's
        reservation settlement. If the bookkeeping continuation raises or is
        cancelled before ``_finalize_websocket_request_state`` transfers the
        settlement, nothing else can reach the request: the orphaned
        reservation heartbeat would keep refreshing ``updated_at`` and defeat
        the stale-reservation janitor permanently. Settle those requests here
        under a shielded scope. Requests a retry branch restored to pending
        ownership are skipped; they are reachable by ordinary cleanup again.
        Settlement is idempotent (release only flips ``status == "reserved"``),
        so overlapping with an already-transferred finalize is safe.
        """
        if not request_states:
            return
        with anyio.CancelScope(shield=True):
            for request_state in request_states:
                if request_state.terminal_settlement_phase is None:
                    continue
                async with session.pending_lock:
                    if request_state in session.pending_requests:
                        request_state.terminal_settlement_phase = None
                        continue
                request_state.terminal_settlement_phase = "abandoned"
                try:
                    self._cancel_request_state_api_key_reservation_heartbeat(request_state)
                    await self._release_websocket_request_state_reservation(request_state)
                    request_state.api_key_reservation = None
                    request_state.terminal_settlement_phase = None
                except Exception:
                    # Leave the "abandoned" marker so the downstream detach
                    # backstop can retry the settlement later.
                    logger.warning(
                        "Failed to settle aborted HTTP bridge terminal request request_id=%s account_id=%s",
                        request_state.request_log_id or request_state.request_id,
                        session.account.id,
                        exc_info=True,
                    )
                # Revocation stops late producers, but does not release the
                # queue: a delayed consumer still owns buffered events until
                # it receives the abort marker or actually detaches.
                event_queue = request_state.event_queue
                if event_queue is not None:
                    if not getattr(request_state, "event_queue_consumer_started", False):
                        _revoke_http_bridge_event_queue(request_state)
                        _enqueue_http_bridge_abort_eos(request_state, event_queue)
                    else:
                        # A completed response can be claimed after the
                        # consumer attaches.  If terminal bookkeeping aborts
                        # before publishing its event, the active consumer
                        # normally gets the explicit stream-idle failure from
                        # its timeout path.  Keep that path when keepalives
                        # are enabled so an aborted terminal delivery is not
                        # turned into a silent EOS.  With keepalives disabled
                        # there is no timeout wakeup, so publish the bare EOS
                        # marker to finish the attached stream.
                        completed_scope = request_state.completed_delivery_scope
                        keepalive_interval = getattr(_service_get_settings(), "sse_keepalive_interval_seconds", 10.0)
                        if completed_scope is None or completed_scope.terminal_enqueued or keepalive_interval <= 0:
                            _enqueue_http_bridge_abort_eos(request_state, event_queue)

    async def _handle_or_defer_precreated_stream_health(
        self: Any,
        request_state: _WebSocketRequestState | None,
        account: Account,
        error: UpstreamError,
        code: str,
        *,
        observed_at: float | None = None,
    ) -> None:
        """Write account health now, or defer it until reservation settlement.

        Keyed pre-created retry branches run while the request's API-key
        reservation is still open. An immediate ``_handle_stream_error`` would
        mutate account health before the reservation settles, violating the
        settlement-ordering invariant (api-keys spec: the health write waits
        for settlement, and unconfirmed settlement leaves health unapplied).
        Queue the classified write on the request state instead;
        ``_drain_deferred_keyed_stream_health`` applies it after settlement or
        fallback release commits. Unkeyed requests keep the immediate write.
        ``account_health_error_handled`` is set either way so terminal
        finalization does not apply a duplicate penalty.
        """
        if request_state is not None and request_state.api_key_reservation is not None:
            request_state.deferred_keyed_stream_health.append(
                _DeferredKeyedStreamHealthPenalty(
                    account=account,
                    error=error,
                    code=code,
                    observed_at=observed_at if observed_at is not None else clock_for(self).time(),
                )
            )
        else:
            await self._handle_stream_error(account, error, code)
        if request_state is not None:
            setattr(request_state, "account_health_error_handled", True)

    async def _process_parsed_http_bridge_upstream_event(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        text: str,
        event_block: str,
        payload: dict[str, JsonValue] | None,
        event: OpenAIEvent | None,
        event_type: str | None,
        response_id: str | None,
        completed_delivery_scope: _HTTPBridgeCompletedDeliveryScope | None,
        claimed_terminal_request_states: list[_WebSocketRequestState],
        scheduler: Scheduler,
        clock: Clock,
    ) -> None:
        """Dispatch a parsed upstream frame to its pending HTTP bridge request.

        Match request ownership before retry or terminal handling. Retry health
        retains the upstream error evidence, including reset fields, through
        the existing deferred settlement path for API-key reservations.
        """
        received_at = clock.time()
        original_text = text
        error_message = _websocket_event_error_message(event_type, payload)
        is_model_not_found = _websocket_event_error_code(event_type, payload) == "model_not_found"
        is_typeless_error_event = (
            isinstance(payload, dict)
            and not isinstance(payload.get("type"), str)
            and isinstance(payload.get("error"), dict)
        )
        is_previous_response_not_found_event = _is_previous_response_not_found_error(
            code=_normalize_error_code(
                _websocket_event_error_code(event_type, payload),
                _websocket_event_error_type(event_type, payload),
            ),
            param=_websocket_event_error_param(event_type, payload),
            message=error_message,
        )
        is_missing_tool_output_event = _is_missing_tool_output_error(
            code=_normalize_error_code(
                _websocket_event_error_code(event_type, payload),
                _websocket_event_error_type(event_type, payload),
            ),
            param=_websocket_event_error_param(event_type, payload),
            message=error_message,
        )
        previous_response_id_hint = _previous_response_id_from_not_found_message(error_message)
        raw_payload = payload
        text, payload, event, event_type, event_block = rewrite_parallel_tool_call_text(
            text,
            payload,
            event_block=event_block,
            event=event,
        )

        def bridge_retry_error_code(
            request_state: _WebSocketRequestState | None, *, has_other_pending_requests: bool
        ) -> str | None:
            # Do not let the accepted capacity classifier reinterpret an exact model rejection.
            if (
                is_model_not_found
                and request_state is not None
                and request_state.response_id is not None
                and not request_state.awaiting_response_created
            ):
                return None
            return _websocket_precreated_retry_error_code(
                request_state,
                event_type=event_type,
                payload=payload,
                has_other_pending_requests=has_other_pending_requests,
            )

        completion_local_failure_fence = _http_bridge_local_failure_fence(self)
        completed_event_queue: asyncio.Queue[str | None] | None = None
        completed_event_queue_claimed = False
        async with session.pending_lock:
            matched_request_state = None
            created_request_state = None
            suppress_downstream_event = False
            deferred_reasoning_prelude_event = False
            flushed_overflow_deferred_texts: list[str] = []
            has_other_pending_requests = False
            grouped_previous_response_request_states: list[_WebSocketRequestState] = []
            anonymous_event_prefers_draining = event_type not in {"response.failed", "response.incomplete", "error"}
            if event_type == "response.created":
                response_known, matched_request_state = session.claim_created_response(response_id)
                if not response_known:
                    matched_request_state = _assign_websocket_response_id(session.pending_requests, response_id)
                created_request_state = matched_request_state
                release_create_gate = matched_request_state is not None
            elif response_id is not None:
                matched_request_state = _find_websocket_request_state_by_response_id(
                    session.pending_requests,
                    response_id,
                )
                release_create_gate = False
            elif response_id is None and _is_response_output_event(event_type) and session.output_owner()[0]:
                matched_request_state = session.output_owner()[1]
                release_create_gate = False
            elif response_id is None:
                matched_request_state = _match_websocket_request_state_for_anonymous_event(
                    session.pending_requests,
                    prefer_previous_response_not_found=is_previous_response_not_found_event
                    or is_missing_tool_output_event,
                    previous_response_id_hint=previous_response_id_hint,
                    error_message=error_message,
                    allow_unanchored_previous_response_error=is_previous_response_not_found_event,
                    prefer_draining_requests=anonymous_event_prefers_draining,
                    event_type=event_type,
                )
                release_create_gate = False
            else:
                release_create_gate = False

            _archive_http_bridge_upstream_text(session, original_text, matched_request_state)
            pending_request_count = len(session.pending_requests)

            if matched_request_state is not None:
                # The deferred reasoning prelude intentionally skips ordinary
                # response-event accounting below, but it still proves that the
                # physical response.create received an upstream response. Publish
                # that attempt transition before any later recovery await can
                # classify the send as eventless.
                _mark_response_create_attempt_observed(matched_request_state, event_type)
                # Record context participation only after a parsed upstream
                # event with a classified type confirms the request; the
                # pre-send dispatch was an ownership fence only, and prewarm
                # states never record participation.
                if (
                    event_type is not None
                    and matched_request_state.record_context_participation
                    and not matched_request_state.context_participation_recorded
                ):
                    matched_request_state.context_participation_recorded = True
                    await record_context_dispatch(
                        matched_request_state.context_dispatch, session.api_key, session.account.id
                    )
                session.last_upstream_event_generation += 1
                now = clock.monotonic()
                if matched_request_state.latency_first_upstream_event_ms is None:
                    matched_request_state.latency_first_upstream_event_ms = int(
                        max(0.0, now - matched_request_state.started_at) * 1000
                    )
                if event_type == "response.created":
                    matched_request_state.completed_output_items.clear()
                    if matched_request_state.latency_response_created_ms is None:
                        matched_request_state.latency_response_created_ms = int(
                            max(0.0, now - matched_request_state.started_at) * 1000
                        )
                actual_service_tier = _service_tier_from_event_payload(payload)
                if actual_service_tier is not None:
                    matched_request_state.actual_service_tier = actual_service_tier
                    matched_request_state.service_tier = actual_service_tier
                _record_http_bridge_tool_call_lifecycle(
                    matched_request_state,
                    event_type=event_type,
                    payload=raw_payload,
                    downstream_payload=payload,
                )
                # Gated transcript-core capture writer. The durable spool
                # stores the canonical pre-rewrite frame, so capture consumes
                # ``raw_payload``; the spool remains the completeness fence
                # for persistence. Collection also runs while the recovery
                # reader is enabled so the replay snapshot has output to
                # summarize.
                if _http_bridge_transcript_persistence_enabled():
                    _record_http_bridge_response_output(
                        matched_request_state,
                        event_type=event_type,
                        payload=raw_payload,
                    )
                completed_tool_call = _response_output_item_done_tool_call(payload)
                if completed_tool_call is not None:
                    completed_call_id, completed_call_type = completed_tool_call
                    if completed_call_id not in matched_request_state.pending_function_call_ids:
                        matched_request_state.pending_function_call_ids.append(completed_call_id)
                    matched_request_state.pending_tool_call_types[completed_call_id] = completed_call_type
                if mark_duplicate_tool_call_downstream_event(
                    payload,
                    seen_tool_call_keys=matched_request_state.seen_tool_call_keys,
                    response_id=tool_call_response_id_from_payload(payload) or matched_request_state.request_id,
                    scope_side_effects_by_response_id=False,
                ):
                    matched_request_state.suppressed_duplicate_tool_call = True
                    return
                _record_http_bridge_downstream_tool_call_identity(
                    matched_request_state,
                    event_type=event_type,
                    payload=payload,
                )
                if event_type == "response.output_item.done":
                    _record_completed_output_item_done(matched_request_state, payload)
                if event_type in _TEXT_DELTA_EVENT_TYPES:
                    matched_request_state.downstream_visible = True
                if event_type == "response.created" and matched_request_state.suppress_next_created_downstream:
                    matched_request_state.suppress_next_created_downstream = False
                    suppress_downstream_event = True
                elif (
                    event_type == "response.in_progress" and matched_request_state.suppress_next_in_progress_downstream
                ):
                    matched_request_state.suppress_next_in_progress_downstream = False
                    suppress_downstream_event = True
                if payload is not None:
                    rewritten_payload = _rewrite_websocket_downstream_response_id(payload, matched_request_state)
                    # ``text`` is the serialization ``payload`` was parsed from (or the
                    # tool-call rewrite's compact re-dump). Relaying it verbatim is
                    # only valid while nothing above mutated ``payload`` in place:
                    # ``mark_duplicate_tool_call_downstream_event`` trims partially
                    # duplicated ``multi_tool_use.parallel`` arguments on
                    # ``response.output_item.done`` items without returning a new
                    # object, so those (rare, per-item) events are always
                    # re-serialized. Every other pre-framing step is read-only.
                    if rewritten_payload is not payload or event_type == "response.output_item.done":
                        payload = rewritten_payload
                        event_block = format_sse_event(payload)
                    else:
                        # Identity fast path: nothing changed, so frame the
                        # upstream JSON text instead of serializing the dict again.
                        event_block = format_sse_event_from_text(payload, text)
                if _websocket_should_defer_reasoning_prelude(matched_request_state, event_type, payload):
                    matched_queue = matched_request_state.event_queue
                    reserve_deferred = getattr(matched_queue, "reserve_deferred_nowait", None)
                    if callable(reserve_deferred):
                        reserve_status = reserve_deferred(event_block)
                        if reserve_status == "reserved":
                            matched_request_state.deferred_reasoning_downstream_texts.append(event_block)
                        elif reserve_status in {"request_cap", "budget_exceeded"}:
                            flushed_overflow_deferred_texts = _pop_websocket_deferred_reasoning_downstream_texts(
                                matched_request_state
                            )
                            transfer_deferred = getattr(matched_queue, "transfer_deferred_nowait", None)
                            for deferred_text in flushed_overflow_deferred_texts:
                                if callable(transfer_deferred):
                                    transfer_deferred(
                                        deferred_text,
                                        allow_if_revoked=(reserve_status == "budget_exceeded"),
                                    )
                            if reserve_status == "request_cap":
                                fail_delivery = getattr(matched_queue, "fail_delivery_deadline", None)
                                if callable(fail_delivery):
                                    fail_delivery(
                                        format_sse_event(
                                            response_failed_event(
                                                "upstream_unavailable",
                                                "HTTP bridge request live event buffer is full",
                                                response_id=_websocket_downstream_response_id(matched_request_state),
                                            )
                                        )
                                    )
                            _revoke_http_bridge_event_queue(matched_request_state)
                    elif matched_queue is not None and not matched_request_state.event_queue_revoked.is_set():
                        matched_request_state.deferred_reasoning_downstream_texts.append(event_block)
                    matched_request_state.last_upstream_activity_at = now
                    matched_request_state.upstream_model_output_seen = True
                    suppress_downstream_event = True
                    deferred_reasoning_prelude_event = True
                elif event_type in _MODEL_OUTPUT_EVENT_TYPES:
                    matched_request_state.upstream_model_output_seen = True
                    if not suppress_downstream_event:
                        matched_request_state.downstream_visible = True

            terminal_request_state = None
            duplicate_settled_response_terminal = False
            if event_type in {"response.completed", "response.failed", "response.incomplete", "error"}:
                settled_terminal_response_ids = getattr(session, "settled_terminal_response_ids", None)
                duplicate_settled_response_terminal = bool(
                    response_id is not None
                    and (
                        (
                            isinstance(settled_terminal_response_ids, dict)
                            and response_id in settled_terminal_response_ids
                        )
                        or response_id == getattr(session, "last_completed_response_id", None)
                        or response_id in getattr(session, "previous_response_ids", ())
                    )
                )
                early_retry_error_code = bridge_retry_error_code(
                    matched_request_state,
                    has_other_pending_requests=any(
                        pending_request is not matched_request_state for pending_request in session.pending_requests
                    ),
                )
                reserve_terminal_for_model_capacity_retry = bool(
                    matched_request_state is not None
                    and early_retry_error_code is not None
                    and early_retry_error_code not in {_ACCOUNT_MODEL_UNSUPPORTED_ERROR_CODE, "model_not_found"}
                    and not is_previous_response_not_found_event
                    and is_upstream_model_capacity_error(error_message)
                    and _websocket_request_can_replay_before_visible_output(matched_request_state)
                    and _http_bridge_accepted_capacity_retry_allowed(matched_request_state)
                )
                if reserve_terminal_for_model_capacity_retry:
                    terminal_request_state = matched_request_state
                else:
                    terminal_request_state = _pop_terminal_websocket_request_state(
                        session.pending_requests,
                        response_id=response_id,
                        fallback_request_state=matched_request_state,
                        prefer_previous_response_not_found=is_previous_response_not_found_event
                        or is_missing_tool_output_event,
                        previous_response_id_hint=previous_response_id_hint,
                        error_message=error_message,
                        allow_unanchored_previous_response_error=is_previous_response_not_found_event,
                        allow_precreated_terminal_fallback=response_id not in session.reply_ledger().created_ids,
                        prefer_draining_requests=anonymous_event_prefers_draining,
                    )
                if terminal_request_state is not None:
                    # Upstream generation ends here; the durable alias, operation,
                    # recovery and circuit-settlement writes below and the
                    # finalizer's settlement are local and must not stretch the
                    # throughput sample's span. A later terminal for the same turn
                    # (capacity retry) replaces it; those rows are not sampled.
                    terminal_request_state.upstream_terminal_at = clock.monotonic()
                if (
                    matched_request_state is None
                    and terminal_request_state is not None
                    and response_id is not None
                    and event_type == "response.completed"
                    and terminal_request_state.response_id is None
                ):
                    terminal_request_state.response_id = response_id
                    matched_request_state = terminal_request_state
                elif (
                    matched_request_state is None
                    and terminal_request_state is not None
                    and response_id is not None
                    and terminal_request_state.response_id == response_id
                ):
                    matched_request_state = terminal_request_state
                if (
                    terminal_request_state is not None
                    and not reserve_terminal_for_model_capacity_retry
                    and _http_bridge_request_counts_against_queue(terminal_request_state)
                ):
                    session.queued_request_count = max(0, session.queued_request_count - 1)
                elif is_previous_response_not_found_event or is_missing_tool_output_event:
                    grouped_previous_response_request_states = _pop_matching_websocket_request_states(
                        session.pending_requests,
                        _matching_websocket_request_states_for_previous_response_error(
                            session.pending_requests,
                            previous_response_id_hint=previous_response_id_hint,
                            error_message=error_message,
                            allow_unanchored_previous_response_error=is_previous_response_not_found_event,
                        ),
                    )
                    if not grouped_previous_response_request_states and is_missing_tool_output_event:
                        grouped_previous_response_request_states = _pop_matching_websocket_request_states(
                            session.pending_requests,
                            _matching_websocket_request_states_for_missing_tool_output_error(
                                session.pending_requests,
                            ),
                        )
                    if grouped_previous_response_request_states:
                        grouped_counted_requests = sum(
                            1
                            for grouped_request_state in grouped_previous_response_request_states
                            if _http_bridge_request_counts_against_queue(grouped_request_state)
                        )
                        session.queued_request_count = max(
                            0,
                            session.queued_request_count - grouped_counted_requests,
                        )
                if (
                    terminal_request_state is None
                    and event_type == "error"
                    and is_typeless_error_event
                    and not grouped_previous_response_request_states
                ):
                    grouped_previous_response_request_states = list(session.pending_requests)
                    session.pending_requests.clear()
                    if grouped_previous_response_request_states:
                        grouped_counted_requests = sum(
                            1
                            for grouped_request_state in grouped_previous_response_request_states
                            if _http_bridge_request_counts_against_queue(grouped_request_state)
                        )
                        session.queued_request_count = max(
                            0,
                            session.queued_request_count - grouped_counted_requests,
                        )
                has_other_pending_requests = any(
                    pending_request is not terminal_request_state for pending_request in session.pending_requests
                )
                if (
                    event_type == "response.completed"
                    and terminal_request_state is not None
                    and terminal_request_state not in session.pending_requests
                ):
                    completed_event_queue = terminal_request_state.event_queue
                    completed_event_queue_claimed = True
                    if completed_event_queue is not None and completed_delivery_scope is not None:
                        completed_delivery_scope.active = True
                        terminal_request_state.completed_delivery_scope = completed_delivery_scope

            if event_type in {"response.completed", "response.failed", "response.incomplete"}:
                session.note_terminal(None, response_id)
            # Every request popped from pending ownership above is now owned
            # exclusively by this bookkeeping continuation. Record the claim
            # (still under pending_lock) so an abort before finalization can
            # settle the reservation instead of leaking it (issue #1594).
            for claimed_request_state in (terminal_request_state, *grouped_previous_response_request_states):
                if claimed_request_state is not None and claimed_request_state not in session.pending_requests:
                    # An event that does not name the request's own response is
                    # only a guess at its owner: the real reply may still arrive.
                    session.note_terminal(
                        claimed_request_state,
                        response_id,
                        rejected=(
                            is_previous_response_not_found_event
                            or is_missing_tool_output_event
                            or (
                                claimed_request_state.response_id is None
                                and _is_request_input_error(event_type, payload)
                            )
                        ),
                    )
                    claimed_request_state.terminal_settlement_phase = "claimed"
                    if claimed_request_state not in claimed_terminal_request_states:
                        claimed_terminal_request_states.append(claimed_request_state)
                        session.active_terminal_settlement_count += 1
            if (
                event_type in {"response.completed", "response.failed", "response.incomplete", "error"}
                and response_id is not None
                and isinstance(settled_terminal_response_ids, dict)
                and (
                    (terminal_request_state is not None and terminal_request_state not in session.pending_requests)
                    or grouped_previous_response_request_states
                )
            ):
                settled_terminal_response_ids[response_id] = None
                if len(settled_terminal_response_ids) > 1024:
                    settled_terminal_response_ids.pop(next(iter(settled_terminal_response_ids)))

        if len(grouped_previous_response_request_states) > 1:
            session.upstream_control.reconnect_requested = True
            if is_previous_response_not_found_event:
                # This branch settles every request that shared the denied
                # anchor and then returns, so the single-request retirement
                # below is never reached for a fan-out denial.
                await _retire_denied_http_bridge_anchor(
                    self,
                    session,
                    request_states=grouped_previous_response_request_states,
                )
            grouped_error_reason = (
                "previous_response_not_found"
                if is_previous_response_not_found_event
                else "missing_tool_output"
                if is_missing_tool_output_event
                else "stream_incomplete"
            )
            grouped_terminal_events = []
            for grouped_request_state in grouped_previous_response_request_states:
                grouped_request_state.error_http_status_override = 502
                (
                    _grouped_downstream_text,
                    grouped_event_block,
                    grouped_event,
                    grouped_payload,
                    grouped_event_type,
                ) = _build_stream_incomplete_terminal_event_for_request(
                    grouped_request_state,
                    reason=grouped_error_reason,
                )
                grouped_operation_state = _http_bridge_operation_state_for_event(grouped_event_type)
                grouped_terminal_events.append(
                    (
                        grouped_request_state,
                        grouped_event_block,
                        grouped_event,
                        grouped_payload,
                        grouped_event_type,
                        grouped_operation_state,
                    )
                )

            # This grouped settlement returns before the single-request
            # settlement path below, so without recording here a multi-request
            # continuity failure fails every grouped request with a synthetic
            # terminal event and never advances the circuit — leaving the anchor
            # that failed them reusable. The detail is read back off the built
            # event so it matches whatever the single-request path would have
            # recorded for the same reason, and recording precedes the persist
            # and delivery machinery below for the same reason it does there: a
            # client resending on observed completion must not outrun it.
            grouped_poison_strike_failures = 0
            grouped_poison_detail: str | None = None
            for (
                grouped_request_state,
                _grouped_terminal_block,
                grouped_terminal_event,
                _grouped_terminal_payload,
                _grouped_terminal_event_type,
                _grouped_terminal_operation_state,
            ) in grouped_terminal_events:
                # Same admission test the single-request settlement path
                # applies: a request still holding a verified full resend is
                # about to be replayed and claims the circuit generation at
                # dispatch, so charging it here would let two safely
                # replayable requests open the circuit between them and clear
                # the anchor both of them could still have used.
                if grouped_request_state.response_event_count != 0 or _http_bridge_request_state_holds_safe_replay(
                    grouped_request_state
                ):
                    continue
                if grouped_request_state.request_kind == "prewarm" or grouped_request_state.skip_request_log:
                    # Same exclusion the single-request terminal branch
                    # applies: an internal warmup probe carries no anchor
                    # and proves nothing about the key's continuity, and
                    # one warmup plus one client request must not open the
                    # circuit between them after a single real failure.
                    continue
                grouped_terminal_error = (
                    grouped_terminal_event.response.error
                    if grouped_terminal_event is not None and grouped_terminal_event.response is not None
                    else None
                )
                grouped_terminal_detail = _normalize_error_code(
                    grouped_terminal_error.code if grouped_terminal_error else None,
                    grouped_terminal_error.type if grouped_terminal_error else None,
                )
                if grouped_terminal_detail is None:
                    continue
                grouped_strike_failures = await self._record_http_bridge_retry_circuit_failure(
                    session,
                    detail=grouped_terminal_detail,
                    attempt=grouped_request_state.response_create_attempt,
                    probe_owner=grouped_request_state,
                    terminal_pre_response_frame=True,
                    proxy_continuity_provenance=bool(grouped_request_state.proxy_injected_previous_response_id),
                )
                # A fan-out carrying two or more eventless requests advances the
                # circuit through its threshold inside this loop, so the anchor
                # that failed all of them is proven dead here just as it is on
                # the single-request path. Keep the highest count and its poison
                # detail; discarding them left the grouped branch returning with
                # the durable anchor still stored.
                grouped_poison_candidate = await self._http_bridge_effective_anchor_poison_detail(
                    session, grouped_terminal_detail
                )
                if grouped_poison_candidate is not None and grouped_strike_failures is not None:
                    if grouped_strike_failures > grouped_poison_strike_failures:
                        grouped_poison_strike_failures = grouped_strike_failures
                    grouped_poison_detail = grouped_poison_candidate

            append_terminal_batch = getattr(
                getattr(self, "_http_bridge_operation_event_batcher", None),
                "append_terminal_event",
                None,
            )
            append_participants = {
                id(grouped_request_state)
                for grouped_request_state, *_rest in grouped_terminal_events
                if grouped_request_state.operation_id
                and session.durable_session_id is not None
                and session.durable_owner_epoch is not None
                and callable(append_terminal_batch)
            }
            append_ready = asyncio.Event()
            append_lock = asyncio.Lock()
            append_arrivals = 0
            if not append_participants:
                append_ready.set()

            async def await_all_grouped_appends() -> None:
                nonlocal append_arrivals
                async with append_lock:
                    append_arrivals += 1
                    if append_arrivals == len(append_participants):
                        append_ready.set()
                await append_ready.wait()

            delivery_ready = asyncio.Event()
            delivery_lock = asyncio.Lock()
            delivery_arrivals = 0

            async def await_all_grouped_deliveries() -> None:
                nonlocal delivery_arrivals
                async with delivery_lock:
                    delivery_arrivals += 1
                    if delivery_arrivals == len(grouped_terminal_events):
                        delivery_ready.set()
                await delivery_ready.wait()

            async def persist_one_grouped_terminal_event(
                grouped_terminal_event: tuple[Any, str, OpenAIEvent | None, Any, str | None, str | None],
            ) -> None:
                (
                    grouped_request_state,
                    grouped_event_block,
                    _grouped_event,
                    _grouped_payload,
                    _grouped_event_type,
                    grouped_operation_state,
                ) = grouped_terminal_event
                if id(grouped_request_state) in append_participants:
                    await _persist_http_bridge_operation_event(
                        self,
                        session,
                        grouped_request_state,
                        grouped_event_block,
                        terminal=True,
                        terminal_state=grouped_operation_state,
                        terminal_event_queue=grouped_request_state.event_queue,
                        terminal_append_barrier=await_all_grouped_appends,
                        terminal_delivery_barrier=await_all_grouped_deliveries,
                    )
                else:
                    await append_ready.wait()
                    if grouped_request_state.event_queue is not None:
                        await _enqueue_http_bridge_event(
                            grouped_request_state,
                            grouped_request_state.event_queue,
                            grouped_event_block,
                            terminal=True,
                            scheduler=scheduler,
                            clock=clock,
                        )
                    await await_all_grouped_deliveries()
                    await _persist_http_bridge_operation_event(
                        self,
                        session,
                        grouped_request_state,
                        grouped_event_block,
                        terminal=True,
                        terminal_state=grouped_operation_state,
                    )
                if grouped_operation_state is not None and grouped_operation_state != "failed":
                    await _update_http_bridge_operation_state(
                        self,
                        session,
                        grouped_request_state,
                        state=grouped_operation_state,
                        response_id=_websocket_downstream_response_id(grouped_request_state),
                    )

            async def persist_grouped_terminal_events() -> Exception | None:
                first_error: Exception | None = None
                # Spawned through the scheduler (``gather`` would ``ensure_future``
                # each coroutine into an unowned task) so a simulation owns the
                # per-request persistence work of a grouped terminal.
                persistence_results = await asyncio.gather(
                    *(
                        scheduler.create_task(
                            persist_one_grouped_terminal_event(item),
                            name=f"http-bridge-grouped-terminal-persist-{session.durable_session_id}",
                        )
                        for item in grouped_terminal_events
                    ),
                    return_exceptions=True,
                )
                for persistence_result in persistence_results:
                    if isinstance(persistence_result, Exception) and first_error is None:
                        first_error = persistence_result
                try:
                    for (
                        grouped_request_state,
                        _grouped_event_block,
                        grouped_event,
                        grouped_payload,
                        grouped_event_type,
                        _grouped_operation_state,
                    ) in grouped_terminal_events:
                        try:
                            await self._finalize_websocket_request_state(
                                grouped_request_state,
                                account=session.account,
                                account_id_value=session.account.id,
                                event=grouped_event,
                                event_type=grouped_event_type,
                                payload=grouped_payload,
                                api_key=grouped_request_state.api_key,
                                upstream_control=session.upstream_control,
                                response_create_gate=session.response_create_gate,
                            )
                        except Exception as exc:
                            if first_error is None:
                                first_error = exc
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
                try:
                    # Grouped terminal errors settle detached/abandoned requests
                    # (event_queue is None) with no downstream stream finalizer
                    # left to run, so release the now-idle session's account
                    # stream lease here just like the single terminal path below.
                    await self._maybe_release_idle_http_bridge_session_lease(session)
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
                return first_error

            grouped_settlement_task = scheduler.create_task(
                persist_grouped_terminal_events(),
                name=f"http-bridge-grouped-terminal-settlement-{session.durable_session_id}",
            )
            grouped_error, grouped_cancellation = await _await_task_deferring_cancellation(grouped_settlement_task)
            if grouped_poison_detail is not None and grouped_poison_strike_failures > 0:
                # The grouped frames have been published by here, so this mirrors
                # the single-request ordering: the strikes precede delivery, the
                # durable clear follows it.
                #
                # This runs under cancellation too. `_await_task_deferring_
                # cancellation` has already waited for every grouped frame and
                # finalization, so the requests this anchor failed are gone and
                # no later retirement can retry the clear for them; skipping it
                # here left the poisoned anchor stored for another replica or
                # for reuse once the local quarantine expired. Defer the
                # cancellation across the write the same way, then re-raise it
                # below unchanged. The clear is internally exception-safe.
                grouped_clear_detail = grouped_poison_detail
                grouped_clear_strike_failures = grouped_poison_strike_failures

                async def _consult_and_clear_grouped_anchor() -> None:
                    # The episode consult is a durable await of its own: run
                    # it inside the same cancellation-deferred task as the
                    # clear, or a reader cancellation landing mid-consult
                    # escapes with the grouped requests already finalized and
                    # no retirement left to retry the abandonment. The
                    # consult reads the live registered episode, so a
                    # sibling settle during grouped publication vetoes the
                    # clear.
                    grouped_poison_episode, grouped_expected_anchor = await self._http_bridge_poison_anchor_clear_owed(
                        session,
                        consecutive_failures=grouped_clear_strike_failures,
                    )
                    if grouped_poison_episode is None:
                        return
                    durable_cleared = await _abandon_durable_http_bridge_continuity(
                        self,
                        session,
                        detail=grouped_clear_detail,
                        expected_continuity=grouped_expected_anchor,
                        authorized_episode=grouped_poison_episode,
                        # A mixed group can hold a member with a verified safe
                        # replay whose dispatch claims the circuit generation;
                        # settling under it would remove the fence it depends
                        # on, same as the retirement funnels.
                        settle_circuit=_http_bridge_abandonment_may_settle_circuit(
                            grouped_previous_response_request_states
                        ),
                    )
                    if not durable_cleared:
                        return
                    # A mixed group's abandonment deliberately leaves the
                    # circuit alive for its safe member, so the episode
                    # survives and must remember its anchor was already
                    # cleared — one poisoned anchor is abandoned once. The
                    # marker belongs inside this owned task: a cancellation
                    # landing between the durable clear and the marker write
                    # would otherwise leave the cleared episode unmarked, and
                    # an ordinary load would re-arm quarantine from the
                    # unchanged surviving row after the safe replay had
                    # already recovered the conversation.
                    await self._http_bridge_mark_poison_anchor_cleared(session, episode=grouped_poison_episode)

                grouped_clear_task = scheduler.create_task(
                    _consult_and_clear_grouped_anchor(),
                    name=f"http-bridge-grouped-anchor-clear-{session.durable_session_id}",
                )
                _grouped_clear_result, grouped_clear_cancellation = await _await_task_deferring_cancellation(
                    grouped_clear_task
                )
                if grouped_cancellation is None:
                    grouped_cancellation = grouped_clear_cancellation
            if grouped_cancellation is not None:
                if grouped_error is not None:
                    logger.warning(
                        "Grouped HTTP bridge terminal finalization failed while preserving cancellation error=%r",
                        grouped_error,
                    )
                raise grouped_cancellation
            if grouped_error is not None:
                raise grouped_error
            return

        if len(grouped_previous_response_request_states) == 1 and terminal_request_state is None:
            terminal_request_state = grouped_previous_response_request_states[0]

        if not deferred_reasoning_prelude_event:
            if matched_request_state is terminal_request_state:
                _record_response_event(matched_request_state, event_type, now=clock.monotonic())
            else:
                _record_response_event(matched_request_state, event_type, now=clock.monotonic())
                _record_response_event(terminal_request_state, event_type, now=clock.monotonic())

        _signal_http_bridge_idle_replay_progress(matched_request_state)
        if terminal_request_state is not matched_request_state:
            _signal_http_bridge_idle_replay_progress(terminal_request_state)

        status_request_state = terminal_request_state or matched_request_state
        if status_request_state is None and is_previous_response_not_found_event:
            session.upstream_control.reconnect_requested = True
            return

        if status_request_state is None and pending_request_count:
            # The bridge multiplexes one upstream connection across pending
            # requests. An event that reaches none of them is dropped here, and
            # whatever was waiting for it waits until a timeout fires, so the
            # drop needs to be visible rather than inferred from a missing
            # downstream response.
            #
            # The frame still proves the upstream transport is alive. Nothing
            # resets the downstream pre-response silence clock from here (that
            # clock only sees matched queue items), so record the liveness as an
            # explicit marker: a later bridge_eventless_timeout with a non-zero
            # count is a local matching wedge, not a silent upstream.
            unmatched_liveness_count = _record_http_bridge_unmatched_upstream_liveness(
                session,
                event_type=event_type,
            )
            logger.warning(
                "HTTP bridge upstream event matched no pending request account_id=%s bridge_kind=%s "
                "event_type=%s has_response_id=%s pending_count=%d unmatched_upstream_liveness=%d",
                session.account.id,
                session.key.affinity_kind,
                event_type or "unknown",
                response_id is not None,
                pending_request_count,
                unmatched_liveness_count,
            )
            if _http_bridge_event_proves_upstream_liveness(event_type):
                _log_http_bridge_event(
                    "unmatched_upstream_liveness",
                    session.key,
                    account_id=session.account.id,
                    model=session.request_model,
                    pending_count=pending_request_count,
                    detail=(
                        f"event_type={event_type or 'unknown'} unmatched_upstream_liveness={unmatched_liveness_count}"
                    ),
                    cache_key_family=session.key.affinity_kind,
                    model_class=_extract_model_class(session.request_model) if session.request_model else None,
                )

        if status_request_state is not None and event_type not in {
            "response.completed",
            "response.failed",
            "response.incomplete",
            "error",
        }:
            await self._maybe_touch_request_state_api_key_reservation(
                status_request_state,
                api_key=status_request_state.api_key,
                surface="http_bridge",
            )

        continuity_persistence_failed_after_ack = False
        if (
            event_type == "response.completed"
            and terminal_request_state is not None
            and terminal_request_state.suppressed_duplicate_tool_call
        ):
            session.upstream_control.reconnect_requested = True
            session.closed = True
            try:
                await session.upstream.close()
            except Exception:
                logger.debug("Failed to close HTTP bridge upstream after suppressed duplicate tool call", exc_info=True)
            terminal_request_state.error_http_status_override = 502
            (
                event,
                payload,
                event_type,
                rewritten_text,
            ) = _rewrite_websocket_suppressed_duplicate_tool_call_completion_event(
                request_state=terminal_request_state,
            )
            event_block = f"data: {rewritten_text}\n\n"

        if (
            status_request_state is not None
            and status_request_state.previous_response_id is not None
            and is_missing_tool_output_event
        ):
            status_request_state.error_http_status_override = 502
            event, payload, event_type, rewritten_text = _rewrite_websocket_continuity_corruption_event(
                request_state=status_request_state,
                upstream_control=session.upstream_control,
                reason="missing_tool_output",
                reconnect_requested=True,
                original_text=text,
            )
            event_block = f"data: {rewritten_text}\n\n"

        if status_request_state is not None and is_previous_response_not_found_event:
            # Gated transcript-core recovery reader. The stale anchor may be
            # retried from the durable complete transcript when the operator
            # opted in; every failure leaves the fail-closed rewrite below
            # untouched. The unsafe partial-replay path is out of scope for
            # this flag.
            # The handoff reconnects the whole session but resends only the
            # selected turn, so authorize it only when no sibling request is
            # pending on the old connection: a sibling dispatched on it would
            # lose its remaining output. The fail-closed rewrite still covers
            # every request when a sibling is pending.
            if not has_other_pending_requests and await _try_complete_transcript_recovery(
                self, session, status_request_state
            ):
                return
            status_request_state.error_http_status_override = 502
            status_request_state.previous_response_not_found_rewritten = (
                response_id is None and not has_other_pending_requests
            )
            event, payload, event_type, rewritten_text = _maybe_rewrite_websocket_previous_response_not_found_event(
                request_state=status_request_state,
                event=event,
                payload=payload,
                event_type=event_type,
                upstream_control=session.upstream_control,
                original_text=text,
            )
            event_block = f"data: {rewritten_text}\n\n"
            await _retire_denied_http_bridge_anchor(
                self,
                session,
                request_states=(status_request_state,),
            )

        if (
            status_request_state is not None
            and not is_previous_response_not_found_event
            and await self._retry_http_bridge_invalid_encrypted_content_request(
                session,
                status_request_state,
                event_type=event_type,
                payload=payload,
                has_other_pending_requests=has_other_pending_requests,
            )
        ):
            return

        retry_error_code = bridge_retry_error_code(
            status_request_state,
            has_other_pending_requests=has_other_pending_requests,
        )
        auth_error_code = _websocket_precreated_auth_error_code(
            status_request_state,
            event_type=event_type,
            payload=payload,
            has_other_pending_requests=has_other_pending_requests,
        )
        owner_pinned_quota_error = _websocket_owner_pinned_quota_error_code(
            status_request_state,
            event_type=event_type,
            payload=payload,
        )
        retry_error_message = _websocket_event_error_message(event_type, payload)
        # An accepted anchored request waits only when the pre-created retry
        # can actually re-send it (proxy-injected anchor); a client-supplied
        # anchor falls through to the transparent-code branch, which forwards
        # the capacity terminal unchanged instead of staging a refused retry.
        wait_for_model_capacity_retry = bool(
            retry_error_code is not None
            and retry_error_code not in {_ACCOUNT_MODEL_UNSUPPORTED_ERROR_CODE, "model_not_found"}
            and not is_previous_response_not_found_event
            and status_request_state is not None
            and is_upstream_model_capacity_error(retry_error_message)
            and _websocket_request_can_replay_before_visible_output(status_request_state)
            and _http_bridge_accepted_capacity_retry_allowed(status_request_state)
        )
        if (
            auth_error_code is not None
            and not is_previous_response_not_found_event
            and status_request_state is not None
        ):
            auth_retry_result = await self._retry_http_bridge_precreated_auth_request(
                session,
                status_request_state,
                error_message=_websocket_event_error_message(event_type, payload),
            )
            if auth_retry_result == "retried":
                return
            if auth_retry_result == "failed":
                async with session.pending_lock:
                    if status_request_state in session.pending_requests:
                        session.note_unanswered_send(status_request_state)
                        session.pending_requests.remove(status_request_state)
                        session.queued_request_count = max(0, session.queued_request_count - 1)
                if is_http_bridge_account_neutral_replay(
                    kind=session.key.affinity_kind,
                    key=session.key.affinity_key,
                ):
                    _clear_websocket_request_error_overrides(status_request_state)
                else:
                    status_request_state.error_http_status_override = 502
                    (
                        _downstream_text,
                        event_block,
                        event,
                        payload,
                        event_type,
                    ) = _build_stream_incomplete_terminal_event_for_request(status_request_state)
        elif wait_for_model_capacity_retry and status_request_state is not None and retry_error_code is not None:
            # Reserve the terminal request again before any await so a younger
            # submit cannot claim its queue slot while account health is being
            # updated. A concurrent detach will mark this state as draining.
            retry_consumer_attached = False
            # An accepted request has already committed its response start,
            # so the pre-response startup-wait signals must not fire for it.
            accepted_lifecycle_replay = (
                status_request_state.response_id is not None and not status_request_state.awaiting_response_created
            )
            async with session.pending_lock:
                if status_request_state.event_queue is not None:
                    retry_consumer_attached = True
                    if status_request_state not in session.pending_requests:
                        session.pending_requests.appendleft(status_request_state)
                        session.queued_request_count += 1
                    if not await _stage_websocket_request_state_for_replay(
                        status_request_state,
                        create_gate=session.response_create_gate,
                        surface="http_bridge",
                        trigger="capacity_error",
                    ):
                        retry_consumer_attached = False
            if status_request_state.propagate_http_errors and not accepted_lifecycle_replay:
                _signal_http_bridge_capacity_startup_wait(status_request_state)
            await self._handle_or_defer_precreated_stream_health(
                status_request_state,
                session.account,
                _websocket_event_upstream_error(event_type, payload),
                retry_error_code,
                observed_at=received_at,
            )
            retry_consumer_attached = (
                retry_consumer_attached
                and status_request_state.event_queue is not None
                and not status_request_state.draining_until_terminal
            )
            if retry_consumer_attached:
                wait_request_had_event_queue = True
                if (
                    status_request_state.response_create_admission is not None
                    or status_request_state.account_response_create_lease is not None
                ):
                    await _release_http_bridge_model_capacity_retry_admission(status_request_state)
                    status_request_state.awaiting_response_created = True
                retry_after_wait = await _wait_before_http_bridge_model_capacity_retry(
                    status_request_state,
                    emit_keepalives=not status_request_state.propagate_http_errors,
                    error_message=retry_error_message,
                    cancel_when_detached=True,
                    signal_startup_wait=not accepted_lifecycle_replay,
                    scheduler=scheduler,
                    clock=clock,
                )
                if wait_request_had_event_queue and status_request_state.event_queue is None:
                    retry_after_wait = False
                suppress_capacity_keepalives_until_retry_finishes = (
                    status_request_state.account_capacity_wait_suppress_keepalive
                )
                try:
                    retried = retry_after_wait and await self._retry_http_bridge_precreated_request(
                        session,
                        request_state=status_request_state,
                    )
                    if retried:
                        if not accepted_lifecycle_replay:
                            _signal_http_bridge_model_capacity_retry_ready(
                                status_request_state,
                                waited_for_model_capacity_retry=True,
                                retried=True,
                            )
                        return
                finally:
                    if suppress_capacity_keepalives_until_retry_finishes:
                        status_request_state.account_capacity_wait_suppress_keepalive = False
                async with session.pending_lock:
                    _relinquish_http_bridge_capacity_wait_ownership(
                        session, status_request_state, claimed_terminal_request_states
                    )
                if retry_after_wait or not status_request_state.propagate_http_errors:
                    status_request_state.error_http_status_override = 502
                    (
                        _downstream_text,
                        event_block,
                        event,
                        payload,
                        event_type,
                    ) = _build_stream_incomplete_terminal_event_for_request(status_request_state)
            else:
                async with session.pending_lock:
                    _relinquish_http_bridge_capacity_wait_ownership(
                        session, status_request_state, claimed_terminal_request_states
                    )
        elif owner_pinned_quota_error is not None and not is_previous_response_not_found_event:
            await self._handle_or_defer_precreated_stream_health(
                status_request_state,
                session.account,
                _websocket_event_upstream_error(event_type, payload),
                owner_pinned_quota_error,
                observed_at=received_at,
            )
            if (
                status_request_state is not None
                and status_request_state.previous_response_id is not None
                and status_request_state.preferred_account_id is not None
            ):
                safe_request_text = _prepare_websocket_request_state_for_account_switch(status_request_state)
                if safe_request_text is not None:
                    previous_upstream_turn_state = session.upstream_turn_state
                    previous_downstream_turn_state = session.downstream_turn_state
                    session.upstream_turn_state = None
                    session.downstream_turn_state = None
                    await self._release_request_state_account_response_create_lease(status_request_state)
                    status_request_state.excluded_account_ids.add(session.account.id)
                    status_request_state.affinity_policy = replace(
                        status_request_state.affinity_policy,
                        reallocate_sticky=True,
                    )
                    status_request_state.request_text = safe_request_text
                    async with session.pending_lock:
                        if status_request_state not in session.pending_requests:
                            session.pending_requests.appendleft(status_request_state)
                            session.queued_request_count += 1
                        status_request_state.awaiting_response_created = True
                        status_request_state.response_id = None
                    status_request_state.quota_rejected_response_create_attempt = (
                        status_request_state.response_create_attempt_count
                    )
                    retried = await self._retry_http_bridge_precreated_request(session)
                    if retried:
                        return
                    session.upstream_turn_state = previous_upstream_turn_state
                    session.downstream_turn_state = previous_downstream_turn_state
                    async with session.pending_lock:
                        if status_request_state in session.pending_requests:
                            session.note_unanswered_send(status_request_state)
                            session.pending_requests.remove(status_request_state)
                            session.queued_request_count = max(0, session.queued_request_count - 1)
                    status_request_state.error_http_status_override = 502
                    (
                        _downstream_text,
                        event_block,
                        event,
                        payload,
                        event_type,
                    ) = _build_stream_incomplete_terminal_event_for_request(status_request_state)
                else:
                    status_request_state.error_http_status_override = 502
                    session.upstream_control.reconnect_requested = True
                    session.upstream_control.retire_after_drain = True
                    event, payload, event_type, rewritten_text = (
                        _rewrite_websocket_previous_response_owner_unavailable_event(
                            request_state=status_request_state,
                        )
                    )
                    event_block = f"data: {rewritten_text}\n\n"
        elif (
            retry_error_code in {_ACCOUNT_MODEL_UNSUPPORTED_ERROR_CODE, "model_not_found"}
            and not is_previous_response_not_found_event
            and status_request_state is not None
            and not (status_request_state.hard_continuity_anchor and status_request_state.previous_response_id is None)
            and not (
                status_request_state.affinity_policy.codex_session_source == "turn_state"
                and status_request_state.preferred_account_id is not None
            )
            and _websocket_auth_request_can_switch_account(status_request_state)
            and (
                retry_error_code != "model_not_found"
                or resolve_resilience_toggles(
                    await _service_get_settings_cache().get(), startup_settings=_service_get_settings()
                ).deterministic_failover_enabled
            )
        ):
            rejected_account_id = session.account.id
            status_request_state.precreated_replay_reason = _ACCOUNT_MODEL_UNSUPPORTED_ERROR_CODE
            status_request_state.precreated_replay_reason_attempt = status_request_state.response_create_attempt_count
            status_request_state.precreated_replay_account_id = rejected_account_id
            previous_upstream_turn_state = session.upstream_turn_state
            previous_downstream_turn_state = session.downstream_turn_state
            previous_headers = session.headers
            await self._release_request_state_account_response_create_lease(status_request_state)
            async with session.pending_lock:
                if status_request_state not in session.pending_requests:
                    session.pending_requests.appendleft(status_request_state)
                    session.queued_request_count += 1
                status_request_state.awaiting_response_created = True
                status_request_state.response_id = None
            retried = await self._retry_http_bridge_precreated_request(session)
            if retried:
                logger.info(
                    "Retried HTTP bridge request after account/model rejection "
                    "request_id=%s rejected_account_id=%s model=%s",
                    status_request_state.request_log_id or status_request_state.request_id,
                    rejected_account_id,
                    status_request_state.model,
                )
                return
            replacement_session_selected = session.account.id != rejected_account_id
            if not replacement_session_selected:
                session.upstream_turn_state = previous_upstream_turn_state
                session.downstream_turn_state = previous_downstream_turn_state
                session.headers = previous_headers
            async with session.pending_lock:
                if status_request_state in session.pending_requests:
                    session.note_unanswered_send(status_request_state)
                    session.pending_requests.remove(status_request_state)
                    session.queued_request_count = max(0, session.queued_request_count - 1)
            if replacement_session_selected:
                # Reconnect may have committed the session to a replacement
                # account before its replacement lease or send failed.  Never
                # graft the rejected account's turn metadata back onto that
                # socket; retire the now-unused replacement session instead.
                session.upstream_control.reconnect_requested = True
                session.upstream_control.retire_after_drain = True
                await self._retire_http_bridge_after_drain_if_ready(session)
                payload = cast(
                    dict[str, JsonValue],
                    dict(
                        response_failed_event(
                            status_request_state.error_code_override or "upstream_unavailable",
                            status_request_state.error_message_override or "HTTP bridge replacement retry failed",
                            error_type=status_request_state.error_type_override or "server_error",
                            response_id=status_request_state.request_id,
                            error_param=status_request_state.error_param_override,
                        )
                    ),
                )
                event_block = format_sse_event(payload)
                event = parse_sse_event_payload(payload)
                event_type = "response.failed"
            if status_request_state.precreated_replay_reason == _ACCOUNT_MODEL_UNSUPPORTED_ERROR_CODE:
                _clear_websocket_precreated_replay_fallback(status_request_state)
        elif (
            retry_error_code is not None
            and retry_error_code not in {_ACCOUNT_MODEL_UNSUPPORTED_ERROR_CODE, "model_not_found"}
            and not is_previous_response_not_found_event
        ):
            await self._handle_or_defer_precreated_stream_health(
                status_request_state,
                session.account,
                _websocket_event_upstream_error(event_type, payload),
                retry_error_code,
                observed_at=received_at,
            )
            # Pre-created anchored requests belong to the owner-pinned branch
            # above; an accepted anchored follow-up with a proxy-injected
            # anchor and a retry-safe fresh body is replayed here exactly as
            # the capacity-message wait branch replays it.
            if status_request_state is not None and (
                status_request_state.previous_response_id is None
                or _http_bridge_accepted_anchored_replay_candidate(status_request_state)
            ):
                async with session.pending_lock:
                    if status_request_state not in session.pending_requests:
                        session.pending_requests.appendleft(status_request_state)
                        session.queued_request_count += 1
                    staged = await _stage_websocket_request_state_for_replay(
                        status_request_state,
                        create_gate=session.response_create_gate,
                        surface="http_bridge",
                        trigger="capacity_error",
                    )
                retried = staged and await self._retry_http_bridge_precreated_request(session)
                if retried:
                    return
                async with session.pending_lock:
                    if status_request_state in session.pending_requests:
                        session.note_unanswered_send(status_request_state)
                        session.pending_requests.remove(status_request_state)
                        session.queued_request_count = max(0, session.queued_request_count - 1)
                if staged:
                    # A busy create gate forwards the upstream terminal as-is;
                    # only a replay that was attempted and failed is rewritten.
                    status_request_state.error_http_status_override = 502
                    (
                        _downstream_text,
                        event_block,
                        event,
                        payload,
                        event_type,
                    ) = _build_stream_incomplete_terminal_event_for_request(status_request_state)

        completed_usage = (
            event.response.usage if event_type == "response.completed" and event and event.response else None
        )
        completed_empty_prewarm = (
            event_type == "response.completed"
            and terminal_request_state is not None
            and terminal_request_state.request_kind == "prewarm"
            and completed_usage is not None
            and completed_usage.output_tokens == 0
        )

        # The circuit settle and quarantine clear run BEFORE the fresh
        # anchor is registered. A poison abandonment fences its continuity
        # clear on the anchor captured when its episode was validated, and
        # settle-first ordering is what makes that fence airtight: any
        # consult that runs after this settle is vetoed by the reset row,
        # and any abandonment authorized before it fences on the old anchor
        # and cannot touch the one registered below.
        completion_circuit_settlement_failed = False
        completion_quarantine_clear_fence: int | None = None
        completion_pre_settle_poison_detail: str | None = None
        completion_settles_onto_tombstone = False
        completion_expected_episode: tuple[float, int, int, int] | None = None
        completion_circuit_tombstone_stranded: list[bool] = []
        if (
            event_type == "response.completed"
            and terminal_request_state is not None
            and not terminal_request_state.suppressed_duplicate_tool_call
            and terminal_request_state.request_kind != "prewarm"
            and not terminal_request_state.skip_request_log
        ):
            # Captured before the settle and registration awaits below: a
            # concurrent request failing during those awaits arms a NEW
            # same-key quarantine whose evidence this completion does not
            # disprove, and the clear at the bottom must fence on what was
            # armed when this response proved the session healthy, not on
            # whatever owns the key by then.
            # Adopt any durable-only poison row BEFORE the fences are
            # captured: the settle's internal load would otherwise arm the
            # quarantine after the fence read (leaving a healthy key
            # suppressed for the TTL because the clear cannot match), and a
            # failed registration would find no pre-settle poison detail to
            # re-seed.
            if (
                terminal_request_state.verified_stale_anchor_retry_circuit_key == session.key
                and terminal_request_state.verified_stale_anchor_quarantine_local_failure_fence is not None
            ):
                # A same-key replay carries older authority than this terminal
                # event. Its load must not revoke post-origin local evidence.
                completion_local_failure_fence = min(
                    completion_local_failure_fence,
                    terminal_request_state.verified_stale_anchor_quarantine_local_failure_fence,
                )
            completion_pre_settle_load_succeeded = await self._load_http_bridge_retry_circuit(
                session, local_failure_fence=completion_local_failure_fence
            )
            completion_quarantine_clear_fence = _http_bridge_quarantine_clear_fence(self, session.key)
            claimed_half_open_episode = getattr(terminal_request_state, "claimed_half_open_episode", None)
            claimed_half_open_generation = getattr(terminal_request_state, "claimed_half_open_generation", 0)
            if (
                isinstance(claimed_half_open_episode, tuple)
                and len(claimed_half_open_episode) == 3
                and isinstance(claimed_half_open_generation, int)
                and claimed_half_open_generation > 0
            ):
                completion_expected_episode = (
                    claimed_half_open_episode[0],
                    claimed_half_open_episode[1],
                    claimed_half_open_episode[2],
                    claimed_half_open_generation,
                )
            async with self._http_bridge_retry_circuit_lock:
                pre_settle_state = self._http_bridge_retry_circuits.get(session.key)
                if pre_settle_state is not None:
                    if (
                        completion_expected_episode is None
                        and pre_settle_state.half_open_owner_token is terminal_request_state
                    ):
                        active_half_open_generation = pre_settle_state.half_open_lease_generation
                        if active_half_open_generation > 0:
                            completion_expected_episode = (
                                pre_settle_state.persisted_updated_at_epoch,
                                pre_settle_state.consecutive_failures,
                                pre_settle_state.persisted_admission_generation,
                                active_half_open_generation,
                            )
                    completion_pre_settle_poison_detail = (
                        pre_settle_state.last_detail
                        if (
                            pre_settle_state.consecutive_failures >= _HTTP_BRIDGE_RETRY_CIRCUIT_FAILURE_THRESHOLD
                            and _http_bridge_anchor_poison_detail(pre_settle_state.last_detail) is not None
                        )
                        else pre_settle_state.owed_poison_detail
                    )
                    # An episode already carrying the fail-closed tombstone
                    # keeps it through the settle: erasing it before the
                    # fresh anchor commits would drop the only durable
                    # marker while the registration can still fail or never
                    # run at all.
                    completion_settles_onto_tombstone = (
                        completion_pre_settle_poison_detail is not None
                        or pre_settle_state.last_detail == _HTTP_BRIDGE_RETRY_CIRCUIT_ANCHOR_ABANDONED_DETAIL
                    )
            completion_registration_possible = (
                response_id is not None and matched_request_state is not None and not completed_empty_prewarm
            )
            if (
                not terminal_request_state.verified_stale_anchor_replay
                and completion_settles_onto_tombstone
                and not completion_registration_possible
            ):
                # No usable response id or matched request: the registration
                # block below never runs, so settling here would replace the
                # poison row with a zero-count tombstone while the OLD
                # poisoned anchor stays stored — the next planning load
                # reads the zero count as a disproved episode, revokes the
                # quarantine, and a full resend gets the dead anchor
                # injected. Keep the episode unsettled; a completion that
                # can actually register a fresh anchor settles it.
                if completion_expected_episode is not None:
                    probe_release_task = scheduler.create_task(
                        self._release_http_bridge_retry_circuit_half_open(
                            session,
                            detail="response_completed_without_anchor",
                            probe_owner=terminal_request_state,
                            expected_half_open_generation=completion_expected_episode[3],
                        ),
                        name=f"http-bridge-completed-without-anchor-probe-release-{session.durable_session_id}",
                    )
                    _, probe_release_cancellation = await _await_task_deferring_cancellation(probe_release_task)
                    if probe_release_cancellation is not None:
                        raise probe_release_cancellation
                completion_circuit_settlement_failed = True
            elif not terminal_request_state.verified_stale_anchor_replay:
                # A completion replacing a poison episode settles with the
                # transitional tombstone: a crash or takeover between this
                # settle and the registration below would otherwise leave
                # the old poisoned anchor stored while the reset row reads
                # as disproved. The tombstone is erased once the fresh
                # anchor commits.
                circuit_settled = await _call_with_supported_optional_kwargs(
                    self._clear_http_bridge_retry_circuit,
                    session,
                    optional_kwargs={
                        "probe_owner": terminal_request_state,
                        "local_failure_fence": completion_local_failure_fence,
                        "tombstone_stranded_out": completion_circuit_tombstone_stranded,
                    },
                    settled_detail=(
                        _HTTP_BRIDGE_RETRY_CIRCUIT_ANCHOR_ABANDONED_DETAIL
                        if completion_settles_onto_tombstone
                        else None
                    ),
                    expected_episode=completion_expected_episode,
                )
                if not completion_pre_settle_load_succeeded:
                    # The fence above was captured off a failed durable read;
                    # the settle's own successful inner load may have armed
                    # the poison quarantine AFTER that capture, and the final
                    # fenced clear would then refuse to remove it — a healthy
                    # key stuck for the whole poison window despite the fresh
                    # anchor about to register. Recapture after the settle:
                    # this still precedes the registration awaits, so a
                    # quarantine armed by a genuinely concurrent strike
                    # during those awaits stays outside the fence.
                    completion_quarantine_clear_fence = _http_bridge_quarantine_clear_fence(self, session.key)
                if not circuit_settled:
                    # The old poison episode was restored. Its owed clear is
                    # suppressed only once the fresh anchor actually
                    # persists below: suppressing here and then failing the
                    # registration would leave the old poisoned anchor
                    # stored with no funnel willing to clear it after the
                    # process-local quarantine expires.
                    completion_circuit_settlement_failed = True

        # False until a fresh durable anchor actually confirms: a completed
        # event without a usable response id (or with no matched request)
        # skips the registration block entirely, and clearing the quarantine
        # then would leave the old poisoned anchor as the stored one for the
        # next reattach.
        completion_anchor_registration_confirmed = False
        registration_cancellation: asyncio.CancelledError | None = None
        if (
            response_id is not None
            and matched_request_state is not None
            and event_type == "response.completed"
            and not completed_empty_prewarm
        ):
            registered_response_id = response_id
            registered_request_state = matched_request_state
            upgraded_to_tombstone = bool(completion_circuit_tombstone_stranded)
            needs_tombstone_reconcile = not completion_circuit_settlement_failed and (
                completion_settles_onto_tombstone or upgraded_to_tombstone
            )
            needs_deferred_registration_cleanup = (
                completion_circuit_settlement_failed
                or needs_tombstone_reconcile
                or (not completion_circuit_settlement_failed and completion_pre_settle_poison_detail is not None)
            )

            async def _complete_anchor_registration() -> bool:
                anchor_advance_supersession = None
                if completion_circuit_settlement_failed:
                    # Applied BEFORE the fresh anchor is published: a concurrent
                    # funnel's consult whose continuity read lands between the
                    # publication and a later suppression would validate the old
                    # poison row and fence its rebind on the anchor just
                    # registered, deleting it. The suppression is transitional —
                    # rolled back below when the registration fails, so the old
                    # anchor never becomes uncleareable.
                    anchor_advance_supersession = await self._http_bridge_suppress_poison_clear_after_anchor_advance(
                        session
                    )
                registered = await self._register_http_bridge_previous_response_id(
                    session,
                    registered_response_id,
                    input_item_count=(
                        registered_request_state.input_item_count
                        if registered_request_state.input_item_count > 0
                        else None
                    ),
                    input_full_fingerprint=(
                        registered_request_state.input_full_fingerprint
                        if registered_request_state.input_item_count > 0
                        else None
                    ),
                    pending_tool_calls=_durable_pending_tool_call_manifest(registered_request_state, payload),
                )
                if not registered and anchor_advance_supersession is not None:
                    await self._http_bridge_restore_poison_clear_after_failed_anchor_advance(
                        session, anchor_advance_supersession
                    )
                if registered and anchor_advance_supersession is not None:
                    await self._http_bridge_promote_transitional_supersession(session, anchor_advance_supersession)
                if registered and needs_tombstone_reconcile:
                    # The fresh anchor committed: erase the transitional
                    # tombstone the settle left (whether seen pre-settle or
                    # upgraded inside ``_clear_http_bridge_retry_circuit``), fenced
                    # on the row's own values, with one reconcile round covering
                    # both a transient durable blip and a CAS miss under a sticky
                    # concurrent strike.
                    await self._http_bridge_reconcile_transitional_tombstone(session)
                if (
                    not registered
                    and not completion_circuit_settlement_failed
                    and completion_pre_settle_poison_detail is not None
                ):
                    # The settle-before-registration ordering already zeroed the
                    # durable circuit, but the registration failure means the
                    # OLD poisoned anchor is still the stored one. Without
                    # durable evidence the next planning load revokes the kept
                    # local quarantine as a disproved episode and other replicas
                    # never arm; re-seed the row so the poison protection holds
                    # everywhere until a real recovery lands.
                    await self._http_bridge_restore_poison_row_after_failed_registration(
                        session, completion_pre_settle_poison_detail
                    )
                return registered

            if needs_deferred_registration_cleanup:
                # Keep post-settle registration + tombstone reconcile/restore
                # shielded from reader cancellation: closing a session on a
                # sibling request's error cancels ``session.upstream_reader`` and
                # would otherwise leave a newly written ``anchor_abandoned`` row
                # permanently stranded behind the committed anchor. Normal
                # completions stay cancellable so aborting an idle/wedged
                # bookkeeping write still settles the API-key reservation (#1594).
                registration_task = scheduler.create_task(
                    _complete_anchor_registration(),
                    name=f"http-bridge-anchor-registration-{session.durable_session_id}",
                )
                alias_registered, registration_cancellation = await _await_task_deferring_cancellation(
                    registration_task
                )
            else:
                alias_registered = await _complete_anchor_registration()
            completion_anchor_registration_confirmed = alias_registered
            if not alias_registered and is_http_bridge_account_neutral_replay(
                kind=session.key.affinity_kind,
                key=session.key.affinity_key,
            ):
                session.upstream_control.reconnect_requested = True
                session.upstream_control.retire_after_drain = True
                matched_request_state.error_http_status_override = 502
                payload = cast(
                    dict[str, JsonValue],
                    dict(
                        response_failed_event(
                            "bridge_continuity_persistence_failed",
                            "Recovered response continuity could not be persisted; retry the request.",
                            response_id=_websocket_downstream_response_id(matched_request_state),
                        )
                    ),
                )
                event_block = format_sse_event(payload)
                event = parse_sse_event_payload(payload)
                event_type = "response.failed"
                # The upstream response was already acknowledged. The local
                # alias write failed, so expose a terminal error downstream
                # but keep the durable operation acknowledged/ambiguous to
                # prevent an identical retry from dispatching it again.
                continuity_persistence_failed_after_ack = True
                completed_usage = None
                completed_empty_prewarm = False

        if (
            event_type == "response.completed"
            and terminal_request_state is not None
            and not terminal_request_state.suppressed_duplicate_tool_call
            and terminal_request_state.request_kind != "prewarm"
            and not terminal_request_state.skip_request_log
            # A failed circuit settlement leaves the at-threshold poison row
            # standing; the quarantine keeps covering it so the surviving
            # cooldown cannot hand the next attach a poisoned injection while
            # the settle retries at the next opportunity.
            and not completion_circuit_settlement_failed
            # A durable alias write that failed leaves the OLD anchor as the
            # stored one even though this worker's completion succeeded: a
            # replica or a restart would re-inject it, and the quarantine is
            # the only protection left once the circuit was settled.
            and completion_anchor_registration_confirmed
        ):
            # The quarantine clears only after the fresh anchor persisted:
            # a failed alias write rewrites the event to response.failed
            # above, this guard then skips, and the quarantine keeps
            # covering the old anchor that is still stored. The circuit
            # settle deliberately ran before registration for the
            # abandonment fence; the quarantine surviving here is what
            # protects the partial-failure window that ordering leaves.
            _clear_http_bridge_quarantine(
                self,
                session,
                key_generation=completion_quarantine_clear_fence,
                local_failure_fence=completion_local_failure_fence,
                additional_key=terminal_request_state.verified_stale_anchor_retry_circuit_key,
                additional_key_generation=terminal_request_state.verified_stale_anchor_quarantine_generation,
                additional_local_failure_fence=terminal_request_state.verified_stale_anchor_quarantine_local_failure_fence,
            )
        if registration_cancellation is not None:
            raise registration_cancellation

        operation_state = _http_bridge_operation_state_for_event(event_type)
        if operation_state is not None:
            operation_request_states: list[Any] = []
            for candidate in (matched_request_state, terminal_request_state):
                if candidate is not None and candidate not in operation_request_states:
                    operation_request_states.append(candidate)
            for operation_request_state in operation_request_states:
                request_operation_state = operation_state
                if continuity_persistence_failed_after_ack and operation_request_state is matched_request_state:
                    request_operation_state = "acknowledged"
                if request_operation_state == "failed":
                    # Failure rows are exposed only by the terminal-event
                    # persistence path below, which appends the terminal SSE
                    # block and flips the operation state atomically.
                    continue
                await _update_http_bridge_operation_state(
                    self,
                    session,
                    operation_request_state,
                    state=request_operation_state,
                    response_id=response_id,
                )

        recovery_attempt_session_id = (
            matched_request_state.recovery_attempt_session_id
            if matched_request_state is not None and matched_request_state.recovery_attempt_session_id is not None
            else session.durable_session_id
        )
        recovery_attempt_owner_epoch = (
            matched_request_state.recovery_attempt_owner_epoch
            if matched_request_state is not None and matched_request_state.recovery_attempt_owner_epoch is not None
            else session.durable_owner_epoch
        )
        if recovery_attempt_session_id is not None and recovery_attempt_session_id == session.durable_session_id:
            successor_epoch = _http_bridge_operation_owner_epoch(session)
            if isinstance(successor_epoch, int) and (
                recovery_attempt_owner_epoch is None or successor_epoch > recovery_attempt_owner_epoch
            ):
                recovery_attempt_owner_epoch = successor_epoch

        if (
            isinstance(event_type, str)
            and (event_type.startswith("response.") or event_type == "error")
            and matched_request_state is not None
            and matched_request_state.recovery_attempt_fingerprint is not None
            and recovery_attempt_session_id is not None
            and recovery_attempt_owner_epoch is not None
            and (
                event_type in {"response.completed", "response.failed", "response.incomplete", "error"}
                or not matched_request_state.recovery_attempt_event_observed
            )
        ):
            settlement_marked = False
            for settlement_attempt in range(3):
                try:
                    marked = await self._durable_bridge.mark_recovery_attempt_replayed(
                        session_id=recovery_attempt_session_id,
                        api_key_id=session.key.api_key_id,
                        instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                        owner_epoch=recovery_attempt_owner_epoch,
                        request_fingerprint=matched_request_state.recovery_attempt_fingerprint,
                        response_id=response_id,
                    )
                    if marked:
                        settlement_marked = True
                        break
                    if settlement_attempt == 2:
                        _schedule_http_bridge_recovery_settlement_retry(
                            self,
                            session,
                            session_id=recovery_attempt_session_id,
                            api_key_id=session.key.api_key_id,
                            instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                            owner_epoch=recovery_attempt_owner_epoch,
                            origin_session_owner_epoch=getattr(session, "durable_owner_epoch", None),
                            request_fingerprint=matched_request_state.recovery_attempt_fingerprint,
                            response_id=response_id,
                            release_origin_lease=(
                                recovery_attempt_session_id != session.durable_session_id
                                and event_type
                                in {"response.completed", "response.failed", "response.incomplete", "error"}
                            ),
                        )
                except Exception:
                    if settlement_attempt == 2:
                        logger.warning("Failed to settle HTTP bridge recovery attempt", exc_info=True)
                        _schedule_http_bridge_recovery_settlement_retry(
                            self,
                            session,
                            session_id=recovery_attempt_session_id,
                            api_key_id=session.key.api_key_id,
                            instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                            owner_epoch=recovery_attempt_owner_epoch,
                            origin_session_owner_epoch=getattr(session, "durable_owner_epoch", None),
                            request_fingerprint=matched_request_state.recovery_attempt_fingerprint,
                            response_id=response_id,
                            release_origin_lease=(
                                recovery_attempt_session_id != session.durable_session_id
                                and event_type
                                in {"response.completed", "response.failed", "response.incomplete", "error"}
                            ),
                        )
                    else:
                        await scheduler.sleep(0.05 * (settlement_attempt + 1))
            if (
                settlement_marked
                and event_type in {"response.completed", "response.failed", "response.incomplete", "error"}
                and recovery_attempt_session_id != session.durable_session_id
            ):
                try:
                    await self._durable_bridge.release_live_session(
                        session_id=recovery_attempt_session_id,
                        instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                        owner_epoch=recovery_attempt_owner_epoch,
                        draining=False,
                    )
                except Exception:
                    logger.debug("Failed to release HTTP bridge recovery origin lease", exc_info=True)
            matched_request_state.recovery_attempt_event_observed = True

        if event_type == "response.completed" and terminal_request_state is not None and not completed_empty_prewarm:
            if not terminal_request_state.completed_output_items:
                _record_completed_output_items_from_response_payload(terminal_request_state, payload)
            # Record the completed response id regardless of input shape so
            # subsequent turns (including ones that never populated
            # input_item_count, e.g. string inputs) can still reuse this
            # anchor for continuity lookups.
            if response_id is not None:
                session.last_completed_response_id = response_id
                # This response was completed on the session's current account, so
                # that account owns the anchor. Record it so the anchor is only
                # replayed on the same account (never after a cross-account failover).
                session.last_completed_response_account_id = session.account.id
                # Remember which tool-call items the completed response left
                # pending so an anchored follow-up that omits their outputs
                # (interrupted turn) can receive synthetic interrupted
                # outputs instead of an upstream missing-tool-output 400.
                session.last_pending_tool_calls = dict(terminal_request_state.pending_tool_call_types)
                session.last_completed_output_items = tuple(terminal_request_state.completed_output_items)
                session.last_completed_output_response_id = response_id
            # Prefix trimming is only meaningful for list-shaped inputs, so
            # keep the input-count / fingerprint update scoped to that path.
            if terminal_request_state.input_item_count > 0:
                session.last_completed_input_count = terminal_request_state.input_item_count
                session.last_completed_input_prefix_fingerprint = terminal_request_state.input_full_fingerprint

        normalize_error_event = (
            terminal_request_state is None or terminal_request_state.enforce_openai_sdk_contract
        ) and (matched_request_state is None or matched_request_state.enforce_openai_sdk_contract)
        settlement_payload = payload
        settlement_event = event
        settlement_event_type = event_type
        if event_type == "error" and normalize_error_event:
            http_status = _http_error_status_from_payload(payload)
            if status_request_state is not None and status_request_state.error_http_status_override is None:
                status_request_state.error_http_status_override = http_status
            (
                event_block,
                payload,
                event,
                event_type,
            ) = _normalize_http_bridge_error_event(
                event=event,
                payload=payload,
                request_state=terminal_request_state or matched_request_state,
            )
            settlement_payload = payload
            settlement_event = event
            settlement_event_type = event_type
        elif event_type == "error":
            http_status = _http_error_status_from_payload(payload)
            if status_request_state is not None and status_request_state.error_http_status_override is None:
                status_request_state.error_http_status_override = http_status
            (
                _settlement_event_block,
                settlement_payload,
                settlement_event,
                settlement_event_type,
            ) = _normalize_http_bridge_error_event(
                event=event,
                payload=payload,
                request_state=terminal_request_state or matched_request_state,
            )

        if (
            settlement_event_type in {"response.failed", "error"}
            and matched_request_state is not None
            and matched_request_state.recovery_attempt_fingerprint is not None
            and recovery_attempt_session_id is not None
            and recovery_attempt_owner_epoch is not None
            and not matched_request_state.recovery_attempt_event_observed
        ):
            # An explicit deterministic failure is terminal evidence for the
            # journaled request, not an ambiguous transport outcome. Consume
            # the UNKNOWN row after normalizing top-level errors so a later
            # identical retry cannot turn it into an account-neutral replay.
            deterministic_settlement_marked = False
            for settlement_attempt in range(3):
                try:
                    marked = await self._durable_bridge.mark_recovery_attempt_replayed(
                        session_id=recovery_attempt_session_id,
                        api_key_id=session.key.api_key_id,
                        instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                        owner_epoch=recovery_attempt_owner_epoch,
                        request_fingerprint=matched_request_state.recovery_attempt_fingerprint,
                        response_id=response_id,
                    )
                    if marked:
                        deterministic_settlement_marked = True
                        break
                    if settlement_attempt == 2:
                        _schedule_http_bridge_recovery_settlement_retry(
                            self,
                            session,
                            session_id=recovery_attempt_session_id,
                            api_key_id=session.key.api_key_id,
                            instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                            owner_epoch=recovery_attempt_owner_epoch,
                            request_fingerprint=matched_request_state.recovery_attempt_fingerprint,
                            response_id=response_id,
                            release_origin_lease=recovery_attempt_session_id != session.durable_session_id,
                        )
                except Exception:
                    if settlement_attempt == 2:
                        logger.warning("Failed to settle deterministic HTTP bridge recovery attempt", exc_info=True)
                        _schedule_http_bridge_recovery_settlement_retry(
                            self,
                            session,
                            session_id=recovery_attempt_session_id,
                            api_key_id=session.key.api_key_id,
                            instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                            owner_epoch=recovery_attempt_owner_epoch,
                            request_fingerprint=matched_request_state.recovery_attempt_fingerprint,
                            response_id=response_id,
                            release_origin_lease=recovery_attempt_session_id != session.durable_session_id,
                        )
                    else:
                        await scheduler.sleep(0.05 * (settlement_attempt + 1))
            if deterministic_settlement_marked and recovery_attempt_session_id != session.durable_session_id:
                try:
                    await self._durable_bridge.release_live_session(
                        session_id=recovery_attempt_session_id,
                        instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                        owner_epoch=recovery_attempt_owner_epoch,
                        draining=False,
                    )
                except Exception:
                    logger.debug("Failed to release HTTP bridge recovery origin lease", exc_info=True)

        if event_type == "response.created" and release_create_gate and created_request_state is not None:
            await _release_websocket_response_create_gate(
                created_request_state, session.response_create_gate, scheduler=scheduler
            )

        if terminal_request_state is not None and settlement_event_type in {"response.failed", "error"}:
            if settlement_event_type == "error":
                error = settlement_event.error if settlement_event else None
            else:
                error = settlement_event.response.error if settlement_event and settlement_event.response else None
            terminal_error_code = _normalize_error_code(
                error.code if error else None,
                error.type if error else None,
            )
            terminal_error_message = error.message if error else None
            if _is_security_work_authorization_required_error(terminal_error_code, terminal_error_message):
                can_retry_security_work = (
                    not is_http_bridge_account_neutral_replay(
                        kind=session.key.affinity_kind,
                        key=session.key.affinity_key,
                    )
                    and not session.account.security_work_authorized
                    and not has_other_pending_requests
                    and terminal_request_state.response_id is None
                    and terminal_request_state.replay_count < 1
                    and bool(terminal_request_state.request_text)
                    and terminal_request_state.preferred_account_id != session.account.id
                    and _websocket_auth_request_can_switch_account(terminal_request_state)
                    and _websocket_request_can_replay_before_visible_output(terminal_request_state)
                )
                _clear_websocket_deferred_reasoning_downstream_texts(terminal_request_state)
                if terminal_request_state.event_queue is not None:
                    await _enqueue_http_bridge_event(
                        terminal_request_state,
                        terminal_request_state.event_queue,
                        format_sse_event(
                            _security_work_advisory_event(
                                code=_SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE,
                                message=(
                                    _SECURITY_WORK_RETRY_MESSAGE
                                    if can_retry_security_work
                                    else "Upstream flagged this request as possible cybersecurity work. "
                                    "codex-lb cannot safely switch accounts after this response has already started, "
                                    "so the original upstream error is being forwarded."
                                ),
                                request_id=terminal_request_state.request_log_id or terminal_request_state.request_id,
                                action=(
                                    "retry_security_work_authorized"
                                    if can_retry_security_work
                                    else "forward_original_security_work_error"
                                ),
                                account_id=session.account.id,
                            )
                        ),
                        nonblocking_preconsumer=True,
                        scheduler=scheduler,
                        clock=clock,
                    )
                if can_retry_security_work:
                    retried = await self._retry_http_bridge_security_work_request(session, terminal_request_state)
                    if retried:
                        return

        terminal_strike_failures: int | None = None
        terminal_poison_detail: str | None = None

        async def _finalize_terminal_settlement(settled_request_state: _WebSocketRequestState) -> None:
            try:
                await self._finalize_websocket_request_state(
                    settled_request_state,
                    account=session.account,
                    account_id_value=session.account.id,
                    event=settlement_event,
                    event_type=settlement_event_type,
                    payload=settlement_payload,
                    api_key=settled_request_state.api_key,
                    upstream_control=session.upstream_control,
                    response_create_gate=session.response_create_gate,
                )
            finally:
                await self._maybe_release_idle_http_bridge_session_lease(session)

        if settlement_event_type in {"response.failed", "response.incomplete", "error"}:
            error_code = None
            circuit_error_code = None
            if settlement_event_type == "error":
                error = settlement_event.error if settlement_event else None
                error_code = _normalize_error_code(error.code if error else None, error.type if error else None)
                circuit_error_code = error_code
            else:
                error = settlement_event.response.error if settlement_event and settlement_event.response else None
                if settlement_event and settlement_event.response:
                    error_code = _normalize_error_code(error.code if error else None, error.type if error else None)
                    circuit_error_code = error_code
                raw_response = settlement_payload.get("response") if isinstance(settlement_payload, dict) else None
                raw_error = raw_response.get("error") if isinstance(raw_response, dict) else None
                has_explicit_error = error is not None or raw_error is not None
                raw_incomplete_details = (
                    raw_response.get("incomplete_details") if isinstance(raw_response, dict) else None
                )
                raw_reason = raw_incomplete_details.get("reason") if isinstance(raw_incomplete_details, dict) else None
                if (
                    settlement_event_type == "response.incomplete"
                    and not has_explicit_error
                    and raw_reason == "stream_incomplete"
                    and not duplicate_settled_response_terminal
                ):
                    circuit_error_code = "stream_incomplete"
            _log_http_bridge_event(
                "terminal_error",
                session.key,
                account_id=session.account.id,
                model=session.request_model,
                detail=error_code,
                pending_count=await self._http_bridge_pending_count(session),
                cache_key_family=session.key.affinity_kind,
                model_class=_extract_model_class(session.request_model) if session.request_model else None,
            )
            if (
                circuit_error_code is not None
                and terminal_request_state is not None
                and terminal_request_state.response_event_count == 0
                # Internal warmup probes carry no anchor and prove nothing
                # about the key's continuity; charging them would open and
                # quarantine the hard key before any real turn, exactly the
                # states the completion settle already excludes.
                and terminal_request_state.request_kind != "prewarm"
                and not terminal_request_state.skip_request_log
                # Only a held safe replay excludes the strike: an unanchored
                # request with no replay is stranded like any other, and the
                # delta spec's no-response/no-safe-replay rule applies to it
                # the same way the retirement funnels apply it.
                and not _http_bridge_request_state_holds_safe_replay(terminal_request_state)
            ):
                # An upstream terminal frame that fails the request before any
                # response event is the same pre-response failure the circuit
                # measures on eventless retirements; it reaches this settlement
                # path instead of the retirement funnel, so it would otherwise
                # never count. Attempt-scoped recording keeps a later
                # retirement of the same lifecycle from double-counting, and
                # the recorder itself drops non-circuit details and soft keys.
                #
                # This runs before the terminal frame and its queue sentinel
                # reach the client: once completion is observable the client can
                # resend the same anchor immediately, and the cooldown and
                # quarantine have to already be visible to that resend rather
                # than still awaiting durable I/O. Recovery paths that retry
                # this request in place have all declined by here.
                terminal_strike_failures = await self._record_http_bridge_retry_circuit_failure(
                    session,
                    detail=circuit_error_code,
                    attempt=terminal_request_state.response_create_attempt,
                    probe_owner=terminal_request_state,
                    terminal_pre_response_frame=True,
                    proxy_continuity_provenance=bool(terminal_request_state.proxy_injected_previous_response_id),
                )
                terminal_poison_detail = await self._http_bridge_effective_anchor_poison_detail(
                    session, circuit_error_code
                )

        matched_event_queue = (
            completed_event_queue
            if completed_event_queue_claimed and matched_request_state is terminal_request_state
            else matched_request_state.event_queue
            if matched_request_state is not None
            else None
        )
        matched_deferred_texts = (
            _pop_websocket_deferred_reasoning_downstream_texts(matched_request_state)
            if matched_request_state is not None and not suppress_downstream_event
            else []
        )
        matched_terminal_state = _http_bridge_operation_state_for_event(event_type)
        if continuity_persistence_failed_after_ack and matched_request_state is not None:
            # The upstream response was already accepted. The downstream
            # failure only reports that its durable alias could not be
            # persisted, so keep the operation fenced as acknowledged while
            # retaining the failure SSE for the client.
            matched_terminal_state = "acknowledged"

        async def _publish_matched_and_terminal_frames() -> None:
            nonlocal matched_terminal_enqueued
            if matched_request_state is not None and flushed_overflow_deferred_texts:
                for deferred_text in flushed_overflow_deferred_texts:
                    await _persist_http_bridge_operation_event(
                        self,
                        session,
                        matched_request_state,
                        deferred_text,
                        terminal=False,
                    )
            if matched_request_state is not None and not suppress_downstream_event:
                for deferred_text in matched_deferred_texts:
                    await _persist_http_bridge_operation_event(
                        self,
                        session,
                        matched_request_state,
                        deferred_text,
                        terminal=False,
                    )
            if matched_request_state is not None and matched_event_queue is not None and not suppress_downstream_event:
                for deferred_text in matched_deferred_texts:
                    await _enqueue_http_bridge_deferred_event(
                        matched_request_state,
                        matched_event_queue,
                        deferred_text,
                        scheduler=scheduler,
                        clock=clock,
                    )
            elif matched_request_state is not None and matched_deferred_texts:
                release_deferred = getattr(matched_request_state.event_queue, "release_deferred_bytes", None)
                if callable(release_deferred):
                    release_deferred()
            if matched_request_state is not None and not suppress_downstream_event:
                matched_terminal_enqueued = await _persist_http_bridge_operation_event(
                    self,
                    session,
                    matched_request_state,
                    event_block,
                    terminal=event_type in {"response.completed", "response.failed", "response.incomplete", "error"},
                    terminal_state=matched_terminal_state,
                    terminal_event_queue=matched_event_queue,
                    terminal_delivery_scope=(completed_delivery_scope if completed_event_queue_claimed else None),
                )
            if (
                matched_request_state is not None
                and matched_event_queue is not None
                and not suppress_downstream_event
                and matched_terminal_enqueued is not True
            ):
                if event_type in {"response.completed", "response.failed", "response.incomplete", "error"}:
                    matched_terminal_enqueued = await _enqueue_http_bridge_event(
                        matched_request_state,
                        matched_event_queue,
                        event_block,
                        terminal=True,
                        scheduler=scheduler,
                        clock=clock,
                    )
                else:
                    await _enqueue_http_bridge_event(
                        matched_request_state, matched_event_queue, event_block, scheduler=scheduler, clock=clock
                    )

            if terminal_request_state is None:
                return

            terminal_event_queue = (
                completed_event_queue if completed_event_queue_claimed else terminal_request_state.event_queue
            )
            terminal_enqueued = matched_terminal_enqueued if terminal_request_state is matched_request_state else False
            if terminal_request_state is not matched_request_state:
                deferred_texts = _pop_websocket_deferred_reasoning_downstream_texts(terminal_request_state)
                for deferred_text in deferred_texts:
                    if not suppress_downstream_event:
                        await _persist_http_bridge_operation_event(
                            self,
                            session,
                            terminal_request_state,
                            deferred_text,
                            terminal=False,
                        )
                    if terminal_event_queue is not None:
                        await _enqueue_http_bridge_deferred_event(
                            terminal_request_state,
                            terminal_event_queue,
                            deferred_text,
                            scheduler=scheduler,
                            clock=clock,
                        )
                if not suppress_downstream_event:
                    terminal_enqueued = await _persist_http_bridge_operation_event(
                        self,
                        session,
                        terminal_request_state,
                        event_block,
                        terminal=True,
                        terminal_state=(
                            "acknowledged"
                            if continuity_persistence_failed_after_ack
                            and terminal_request_state is matched_request_state
                            else _http_bridge_operation_state_for_event(event_type)
                        ),
                        terminal_event_queue=terminal_event_queue,
                        terminal_delivery_scope=(completed_delivery_scope if completed_event_queue_claimed else None),
                    )
                if terminal_event_queue is not None and terminal_enqueued is not True:
                    terminal_enqueued = await _enqueue_http_bridge_event(
                        terminal_request_state,
                        terminal_event_queue,
                        event_block,
                        terminal=True,
                        scheduler=scheduler,
                        clock=clock,
                    )
            if terminal_event_queue is not None:
                if completed_event_queue_claimed and completed_delivery_scope is not None:
                    async with session.pending_lock:
                        # Keep the completed claim authoritative after its producer
                        # returns. A concurrent timeout may still be finishing
                        # awaited recovery work before it rechecks this scope.
                        completed_delivery_scope.terminal_enqueued = True

        matched_terminal_enqueued = False
        terminal_publication_cancellation: asyncio.CancelledError | None = None
        if terminal_poison_detail is not None and terminal_strike_failures is not None:
            # Publication and settlement share one deferral for a poison
            # terminal: a cancellation landing inside the operation
            # persistence, between the queued frame and its sentinel, or on
            # any other publication await used to escape before the owned
            # settlement task even existed — the outer abort finalized the
            # popped request and the consult, abandonment, and marker never
            # started, leaving the poisoned durable anchor reusable once the
            # process-local quarantine expired.
            terminal_publication_task = scheduler.create_task(
                _publish_matched_and_terminal_frames(),
                name=f"http-bridge-terminal-publication-{session.durable_session_id}",
            )
            _terminal_publication_result, terminal_publication_cancellation = await _await_task_deferring_cancellation(
                terminal_publication_task
            )
        else:
            await _publish_matched_and_terminal_frames()

        if terminal_request_state is None:
            return

        if terminal_poison_detail is not None and terminal_strike_failures is not None:
            # The strike above opens the circuit, but the durable anchor that
            # failed is still stored. Only the retirement and close funnels ever
            # reached the poison clear, and a terminal frame settles through
            # neither, so the dead anchor survived every cooldown and re-poisoned
            # the key on the next reattach. Quarantine suppresses the injection
            # in the meantime, but it is process-local and expires; the durable
            # row has to be cleared for the recovery to hold.
            #
            # This gates on the circuit's own threshold rather than the
            # configurable anchor-poison threshold, and fires with the same
            # evidence that already quarantines the key: one decision, the
            # in-memory half suppressing the next injection and the durable half
            # clearing the stored anchor. The configurable threshold governs the
            # retirement and close funnels, where no circuit gates first. Here it
            # is unreachable by construction, which is issue #1830/#1852 itself:
            # the circuit opens at two failures and then refuses the key for
            # 60-600s per strike, so its default of seven is tens of minutes of
            # dead conversation away.
            #
            # Unlike the strike, this runs after the terminal frame is published.
            # A resend arriving in between is already covered by the quarantine
            # armed with the strike, so there is no reason to put a fenced
            # durable write in front of the client's own failure.
            #
            # The terminal frame is already on its way to the client, so
            # these awaits must not be the last thing that runs. If the
            # reader is cancelled while the episode consult's durable lookup
            # or the fenced write is in contention, the cancellation would
            # otherwise escape before the finalization below is entered and
            # the request would never be finalized despite having been
            # answered. The consult reads the currently registered episode,
            # not the detached count captured with the strike: a multiplexed
            # sibling that completed during publication has settled the
            # circuit and persisted a fresh anchor, and this clear must not
            # delete it.
            terminal_settlement_cancellation: asyncio.CancelledError | None = None
            try:
                terminal_settlement_detail = terminal_poison_detail

                async def _terminal_consult_and_clear() -> None:
                    consult_episode, consult_expected_anchor = await self._http_bridge_poison_anchor_clear_owed(
                        session,
                        consecutive_failures=terminal_strike_failures,
                    )
                    if consult_episode is not None:
                        # A multiplexed survivor holding a verified safe
                        # replay claims the source circuit generation right
                        # before dispatch; settling under it would strip
                        # that fence, so survivors count alongside the
                        # terminal request, snapshotted at decision time.
                        async with session.pending_lock:
                            terminal_surviving_states = list(session.pending_requests)
                        durable_cleared = await _abandon_durable_http_bridge_continuity(
                            self,
                            session,
                            detail=terminal_settlement_detail,
                            settle_circuit=_http_bridge_abandonment_may_settle_circuit(
                                [terminal_request_state, *terminal_surviving_states]
                            ),
                            expected_continuity=consult_expected_anchor,
                            authorized_episode=consult_episode,
                        )
                        if durable_cleared:
                            # The abandonment succeeded even when its circuit
                            # settlement remains outstanding: without the
                            # marker, the next strike finds empty continuity,
                            # refuses another abandonment, and the restored
                            # cooldown backs off an anchor that is already
                            # gone.
                            await self._http_bridge_mark_poison_anchor_cleared(session, episode=consult_episode)

                # The terminal frame is already published and the request is
                # about to be finalized and removed: a cancellation escaping
                # the consult or the fenced rebind would leave the owed clear
                # with no lifecycle left to retry it, and once the
                # process-local quarantine expires the stored dead anchor is
                # reusable. Defer cancellation across the settlement like the
                # grouped and reader funnels, finalize regardless, then
                # re-raise.
                terminal_settlement_task = scheduler.create_task(
                    _terminal_consult_and_clear(),
                    name=f"http-bridge-terminal-poison-settlement-{session.durable_session_id}",
                )
                _terminal_result, terminal_settlement_cancellation = await _await_task_deferring_cancellation(
                    terminal_settlement_task
                )
            finally:
                await _finalize_terminal_settlement(terminal_request_state)
            if terminal_settlement_cancellation is None:
                terminal_settlement_cancellation = terminal_publication_cancellation
            if terminal_settlement_cancellation is not None:
                raise terminal_settlement_cancellation
        else:
            await _finalize_terminal_settlement(terminal_request_state)
