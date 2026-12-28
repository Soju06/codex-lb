from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import math
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from typing import Any, AsyncIterator, Literal, Mapping, TypeVar, cast, get_args
from uuid import uuid4

import anyio

from app.core.clients.files import create_file as core_create_file  # noqa: F401
from app.core.clients.files import finalize_file as core_finalize_file  # noqa: F401
from app.core.clients.proxy import CodexControlResponse as CodexControlResponse
from app.core.clients.proxy import (  # noqa: F401
    ImageFetchSession,
    ProxyResponseError,
    UpstreamProxyRouteTrace,
    _as_image_fetch_session,
    _client_metadata_uses_responses_lite,
    _inline_content_images,
    _inline_input_image_urls,
    _response_create_too_large_error_envelope,
    _ws_transport_payload_budget_bytes,
    filter_inbound_headers,
    is_confirmed_pre_dispatch_transport_error,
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
from app.core.clients.proxy_websocket import UpstreamWebSocketTransportError
from app.core.clock import REAL_SCHEDULER, Clock, Scheduler, clock_for, scheduler_for
from app.core.errors import (
    PREVIOUS_RESPONSE_STREAM_INCOMPLETE_MESSAGE,
    openai_error,
    response_failed_event,
)
from app.core.metrics.prometheus import (
    PROMETHEUS_AVAILABLE,
    bridge_durable_recover_total,
    http_bridge_retry_circuit_total,
    stream_idle_timeout_total,
    stream_keepalive_sent_total,
)
from app.core.openai.requests import (
    ResponsesRequest,
)
from app.core.types import JsonObject, JsonValue
from app.core.utils.request_id import ensure_request_id, ensure_request_scope_id
from app.core.utils.sse import format_sse_event, parse_sse_data_json, sse_block_with_payload
from app.core.utils.time import utcnow
from app.db.models import (
    HttpBridgeSessionState,
    StickySessionKind,
)
from app.modules.api_keys.service import (
    ApiKeyData,
    ApiKeyUsageReservationData,
)
from app.modules.proxy._service.api_key_usage import (
    _API_KEY_RESERVATION_HEARTBEAT_SECONDS as _API_KEY_RESERVATION_HEARTBEAT_SECONDS,
)
from app.modules.proxy._service.compact import (
    _sticky_key_for_compact_request as _sticky_key_for_compact_request,
)
from app.modules.proxy._service.compact import (
    _sticky_key_from_compact_payload as _sticky_key_from_compact_payload,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _HTTP_BRIDGE_COOLDOWN_SUPPRESSION_ATTR,
    _HTTP_BRIDGE_EVENTLESS_COOLDOWN_MESSAGE,
    _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
    _HTTP_BRIDGE_INLINE_IMAGE_ADMITTED,
    _HTTP_BRIDGE_INLINE_IMAGE_IMAGE_TOO_LARGE,
    _HTTP_BRIDGE_INLINE_IMAGE_MAX_DECODED_BYTES,
    _HTTP_BRIDGE_INLINE_IMAGE_UNSUPPORTED,
    _HTTP_BRIDGE_LOCAL_RESET_MESSAGE,
    _HTTP_BRIDGE_OWNER_BOUND_RESEND_ATTR,
    _HTTP_BRIDGE_PRE_SUBMIT_FAILURE_ATTR,
    _HTTP_BRIDGE_PREPARED_ANCHOR_ATTR,
    _await_task_deferring_cancellation,
    _bind_http_bridge_proxy_injected_anchor,
    _capture_http_bridge_denied_anchor_fence,
    _detach_http_bridge_session_retiring_locked,
    _effective_http_bridge_idle_ttl_seconds,
    _http_bridge_abandonment_may_settle_circuit,
    _http_bridge_ambiguous_image_warning,
    _http_bridge_continuity_bound_without_safe_replay,
    _http_bridge_durable_lookup_allows_turn_state_takeover,
    _http_bridge_error_code,
    _http_bridge_eventless_budget_seconds,
    _http_bridge_eventless_cooldown_message,
    _http_bridge_eventless_max_keepalive_count,
    _http_bridge_eventless_timeout_message,
    _http_bridge_idle_replay_has_progress,
    _http_bridge_image_request_max_frame_bytes,
    _http_bridge_image_send_is_ambiguous,
    _http_bridge_is_context_overflow_error,
    _http_bridge_is_continuity_owner_policy_conflict,
    _http_bridge_is_explicit_previous_response_rejection,
    _http_bridge_is_previous_response_owner_unavailable,
    _http_bridge_local_turn_state_alias_is_synthesized_locked,
    _http_bridge_models_compatible,
    _http_bridge_owner_lookup_unavailable_error_envelope,
    _http_bridge_payload_for_recovery_journal,
    _http_bridge_payload_looks_like_full_resend,
    _http_bridge_payload_without_previous_response_id,
    _http_bridge_previous_response_error_envelope,
    _http_bridge_previous_response_owner_unavailable_error,
    _http_bridge_request_budget_seconds,
    _http_bridge_request_needs_unanchored_handoff,
    _http_bridge_request_stage,
    _http_bridge_requires_cluster_registration,
    _http_bridge_retry_circuit_attempt_selection_for_pending_requests,
    _http_bridge_runtime_config,
    _http_bridge_should_attempt_local_bootstrap_rebind,
    _http_bridge_should_attempt_local_previous_response_recovery,
    _http_bridge_should_attempt_soft_affinity_reroute,
    _http_bridge_should_rollover_after_context_overflow,
    _http_bridge_turn_state_alias_key,
    _http_bridge_turn_state_anchor_for_owner_failure,
    _HTTPBridgeInlineImageAdmission,
    _inline_image_too_large_error_envelope,
    _inline_input_image_request_admission,
    _is_missing_durable_bridge_table_error,
    _log_http_bridge_event,
    _make_http_bridge_session_header_fallback_key,
    _make_http_bridge_session_key,
    _proxy_admission_wait_timeout_seconds,
    _record_bridge_reattach,
    _record_continuity_fail_closed,
    _record_continuity_replay_rejected,
    _release_http_bridge_denied_anchor_fences,
    _release_http_bridge_unanchored_handoff,
    _release_http_bridge_unanchored_handoffs_for_request,
    _reserve_http_bridge_unanchored_handoff,
    _trim_http_bridge_previous_response_input_items,
    _turn_keys,
)
from app.modules.proxy._service.http_bridge.owner_forwarding import (
    _owner_forward_failure_allows_local_recovery,
    _owner_forward_failure_was_pre_dispatch,
)
from app.modules.proxy._service.http_bridge.owner_replay import retains_owner_bound_tool_context
from app.modules.proxy._service.http_bridge.quarantine import (
    _http_bridge_local_failure_fence,
    _http_bridge_quarantine_clear_fence,
    _http_bridge_session_key_has_poisoned_anchor,
    _http_bridge_session_key_has_unretained_poison,
    _http_bridge_session_key_quarantined,
)
from app.modules.proxy._service.http_bridge.retry_circuit import (
    _HTTP_BRIDGE_RETRY_CIRCUIT_ANCHOR_ABANDONED_DETAIL,
    _http_bridge_retry_circuit_suppression_message,
    _HTTPBridgeRetryCircuitKeyProbe,
)
from app.modules.proxy._service.http_bridge.service_stubs import (
    _build_rewritten_stream_response_failed_event,
    _codex_keepalive_frame,
    _fingerprint_input_items,
    _header_value_case_insensitive,
    _http_bridge_startup_keepalive_grace_seconds,
    _inject_missing_interrupted_function_call_outputs,
    _input_image_request_requires_http_upstream,
    _input_prefix_matches_stored_context,
    _is_previous_response_not_found_error,
    _maybe_log_proxy_request_payload,
    _maybe_log_proxy_request_shape,
    _missing_function_call_outputs_for_previous_response,
    _normalize_service_tier_value,
    _normalize_session_id,
    _openai_error_envelope_from_response_failed_payload,
    _partial_output_proxy_error_event_block,
    _response_create_client_metadata,
    _responses_request_contains_input_image,
    _responses_request_requires_image_bridge_bypass,
    _responses_request_uses_image_generation,
    _service_get_settings,
    _service_get_settings_cache,
    _stream_keepalive_max_count,
    _websocket_downstream_response_id,
    _websocket_event_error_code,
    _websocket_event_error_message,
    _websocket_event_error_param,
    _websocket_event_error_type,
)
from app.modules.proxy._service.http_bridge.upstream_events import (
    _abandon_durable_http_bridge_continuity,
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
from app.modules.proxy._service.observability import (
    record_http_bridge_routing,
)
from app.modules.proxy._service.support import (
    _ACCOUNT_SELECTION_RECOVERY_HEARTBEAT_SECONDS,
    _HARD_HTTP_BRIDGE_AFFINITY_KINDS,  # noqa: F401
    _WEBSOCKET_FULL_REPLAY_WAIT_POLL_SECONDS,  # noqa: F401
    _account_capacity_wait_payload,
    _account_selection_recovery_sleep_seconds_from_message,
    _call_with_supported_optional_kwargs,
    _DeferredAccountBackoffLifecycle,
    _DeferredAccountBackoffTracker,
    _event_type_from_payload,
    _HTTPBridgeOwnerForward,
    _HTTPBridgeRetryCircuitAttemptSelection,
    _HTTPBridgeSession,
    _HTTPBridgeSessionKey,
    _is_local_account_cap_code,
    _request_log_client_fields,
    _revoke_http_bridge_event_queue,
    _signal_propagated_capacity_startup_ready,
    _signal_propagated_capacity_startup_wait,
    _signal_propagated_responses_service_cleanup_ready,
    _trim_replayed_completed_output_prefix,
    _ttft_event_visible_at,
    _WebSocketRequestState,
    configured_upstream_stream_transport,
    mark_upstream_websocket_transport_failure,
    upstream_websocket_transport_recently_failed,
    websocket_connect_transport_failure_code,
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
    _AffinityPolicy,
    _codex_backend_identity,
    _extract_model_class,
    _is_synthesized_turn_state,
    _prompt_cache_key_from_request_model,
    _request_allows_bare_session_cap_spillover,
    _sticky_key_for_responses_request,
    _sticky_key_from_session_header,
    _sticky_key_from_turn_state_header,
    _turn_state_header_present,
)
from app.modules.proxy.affinity_observation import AffinityObservation
from app.modules.proxy.api_key_usage import estimate_api_key_request_usage
from app.modules.proxy.continuity import (
    is_http_bridge_account_neutral_replay,
    make_http_bridge_account_neutral_replay_key,
    resolve_required_account_id,
    without_http_bridge_session_affinity_headers,
)
from app.modules.proxy.durable_bridge_coordinator import DurableBridgeLookup
from app.modules.proxy.durable_bridge_repository import durable_bridge_hash
from app.modules.proxy.durable_bridge_runtime import http_bridge_owner_process_epoch
from app.modules.proxy.helpers import (
    _normalize_error_code,
)
from app.modules.proxy.replay_safety import (
    AccountNeutralReplayProjection,
    project_responses_input_for_account_neutral_fresh_replay,
    responses_input_suffix_has_response_owned_prefix_settling_output_ids,
    responses_payload_is_account_neutral_fresh_replay,
    responses_replay_projection_retains_required_context,
    responses_suffix_has_response_owned_prefix_settling_output_ids,
    responses_untrimmed_suffix_has_same_owner_full_history_context,
)
from app.modules.proxy.request_policy import (
    client_reasoning_effort_for_log,
    retain_configuration_update_effort,
)
from app.modules.proxy.selection_errors import USAGE_LIMIT_REACHED

logger = logging.getLogger("app.modules.proxy.service")
T = TypeVar("T")


class _HTTPBridgeLiveEventQueueBudgetExceeded(RuntimeError):
    """Raised to wake an attached stream when live queue retention fails."""


async def _next_http_bridge_event_block(
    event_queue: asyncio.Queue[str | None],
    *,
    timeout: float | None,
    scheduler: Scheduler = REAL_SCHEDULER,
) -> str | None:
    """Consume in the reader task so a cancelled wait cannot lose an event."""

    budget_exceeded = getattr(event_queue, "budget_exceeded", None)
    if budget_exceeded is None:
        if timeout is None:
            return await event_queue.get()
        return await scheduler.wait_for(event_queue.get(), timeout=timeout)
    if not event_queue.empty():
        return event_queue.get_nowait()

    try:
        if timeout is None:
            event_block = await event_queue.get()
        else:
            async with scheduler.timeout(timeout):
                event_block = await event_queue.get()
    except TimeoutError:
        # No child consumes on our behalf. A producer racing the deadline
        # leaves its event queued, so reconciliation needs no task or grace.
        if not event_queue.empty() or getattr(event_queue, "terminal_pending", False):
            event_block = event_queue.get_nowait()
        elif getattr(event_queue, "terminal_budget_exceeded", False):
            raise _HTTPBridgeLiveEventQueueBudgetExceeded from None
        else:
            raise
    if event_block is None and getattr(event_queue, "terminal_budget_exceeded", False):
        raise _HTTPBridgeLiveEventQueueBudgetExceeded
    return event_block


_REQUEST_TRANSPORT_HTTP = "http"

_RESPONSE_CREATE_GATE_RETRY_SLEEP_SECONDS = 10.0

# Why a cross-account replay of an unavailable owner's turn was refused. The
# recovery gate is a conjunction of independent proofs, so a bare ``False``
# cannot say which one held; these name them for
# ``owner_unavailable_replay_rejected``.
_AccountNeutralReplayRejection = Literal[
    "file_bound",
    "no_durable_lookup",
    "payload_not_full_resend",
    "anchor_metadata_missing",
    "prefix_fingerprint_mismatch",
    "input_not_itemized",
    "missing_prior_output",
    "account_scoped_input",
]
ACCOUNT_NEUTRAL_REPLAY_REJECTIONS: frozenset[str] = frozenset(
    get_args(_AccountNeutralReplayRejection),
)
# Bridge pre-submit failures that name an account-scoped continuity owner. These
# get a request-log row; other pre-submit codes keep their existing behaviour.
_HTTP_BRIDGE_CONTINUITY_OWNER_ERROR_CODES = frozenset(
    {
        "previous_response_owner_unavailable",
        "continuity_owner_conflict",
    }
)


_DEAD_CLIENT_ANCHOR_CODE = "bridge_previous_response_not_found"
_DEAD_CLIENT_ANCHOR_MESSAGE = (
    "The account that owns this conversation is no longer available; "
    "resend the full conversation history or start a new conversation."
)


class _DeadClientAnchorError(ProxyResponseError):
    def __init__(self) -> None:
        super().__init__(404, openai_error(_DEAD_CLIENT_ANCHOR_CODE, _DEAD_CLIENT_ANCHOR_MESSAGE))


def _durable_full_resend_anchor_rejection(
    payload: ResponsesRequest,
    lookup: DurableBridgeLookup,
    *,
    payload_looks_like_full_resend: bool,
) -> _AccountNeutralReplayRejection | None:
    """Return which stored-anchor proof refuses this body, or None when all hold.

    Each of these clears the anchor fields, which downstream cannot tell apart
    even though they call for different fixes: a client that never sends full
    history, a durable row written before the anchor metadata existed, and a
    body whose prefix diverged from the stored turn.
    """
    if not payload_looks_like_full_resend:
        return "payload_not_full_resend"
    stored_count = lookup.latest_input_item_count
    if stored_count is None:
        return "anchor_metadata_missing"
    if not _input_prefix_matches_stored_context(
        payload.input,
        stored_count=stored_count,
        stored_fingerprint=lookup.latest_input_full_fingerprint,
    ):
        return "prefix_fingerprint_mismatch"
    if not isinstance(payload.input, list):
        return "input_not_itemized"
    return None


def _http_bridge_verified_stale_anchor_replay_is_operation_fenced(
    session: _HTTPBridgeSession,
    request_state: _WebSocketRequestState,
) -> bool:
    """Return whether anchor removal can preserve durable single settlement."""
    return bool(
        request_state.operation_registered
        and request_state.operation_id is not None
        and session.durable_session_id is not None
        and session.durable_owner_epoch is not None
    )


class _VerifiedDurableFullResend:
    """Immutable proof that one payload contains a durable turn's complete context."""

    _durable_session_id: str
    _full_input_fingerprint: str
    _latest_response_id: str
    _owner_account_id: str
    _pending_tool_calls: tuple[tuple[str, str], ...] | None
    _stored_input_fingerprint: str
    _stored_input_item_count: int
    __slots__ = (
        "_durable_session_id",
        "_full_input_fingerprint",
        "_latest_response_id",
        "_owner_account_id",
        "_pending_tool_calls",
        "_stored_input_fingerprint",
        "_stored_input_item_count",
    )
    __construction_token = object()

    def __init__(
        self,
        *,
        _token: object,
        durable_session_id: str,
        owner_account_id: str,
        latest_response_id: str,
        stored_input_item_count: int,
        stored_input_fingerprint: str,
        full_input_fingerprint: str,
        pending_tool_calls: tuple[tuple[str, str], ...] | None,
    ) -> None:
        if _token is not self.__construction_token:
            raise TypeError("verified durable full resend proofs are created only by the verifier")
        object.__setattr__(self, "_durable_session_id", durable_session_id)
        object.__setattr__(self, "_owner_account_id", owner_account_id)
        object.__setattr__(self, "_latest_response_id", latest_response_id)
        object.__setattr__(self, "_stored_input_item_count", stored_input_item_count)
        object.__setattr__(self, "_stored_input_fingerprint", stored_input_fingerprint)
        object.__setattr__(self, "_full_input_fingerprint", full_input_fingerprint)
        object.__setattr__(self, "_pending_tool_calls", pending_tool_calls)

    def __setattr__(self, _name: str, _value: object) -> None:
        raise AttributeError("verified durable full resend proofs are immutable")

    def __copy__(self) -> "_VerifiedDurableFullResend":
        return self

    def __deepcopy__(self, _memo: dict[int, object]) -> "_VerifiedDurableFullResend":
        return self

    def __reduce_ex__(self, _protocol: object) -> str | tuple[Any, ...]:
        raise TypeError("verified durable full resend proofs cannot be serialized")

    @property
    def owner_account_id(self) -> str:
        return self._owner_account_id

    @property
    def stored_input_item_count(self) -> int:
        return self._stored_input_item_count

    def matches(
        self,
        payload: ResponsesRequest,
        durable_lookup: DurableBridgeLookup | None,
    ) -> bool:
        input_items = payload.input
        return (
            isinstance(input_items, list)
            and durable_lookup is not None
            and durable_lookup.session_id == self._durable_session_id
            and durable_lookup.account_id == self._owner_account_id
            and durable_lookup.latest_response_id == self._latest_response_id
            and durable_lookup.latest_input_item_count == self._stored_input_item_count
            and durable_lookup.latest_input_full_fingerprint == self._stored_input_fingerprint
            and _pending_tool_calls_identity(durable_lookup.latest_pending_tool_calls) == self._pending_tool_calls
            and _fingerprint_input_items(cast(list[JsonValue], input_items)) == self._full_input_fingerprint
        )

    @classmethod
    def _verify(
        cls,
        payload: ResponsesRequest,
        durable_lookup: DurableBridgeLookup,
    ) -> "_VerifiedDurableFullResend | None":
        owner_account_id = durable_lookup.account_id
        latest_response_id = durable_lookup.latest_response_id
        stored_count = durable_lookup.latest_input_item_count
        stored_fingerprint = durable_lookup.latest_input_full_fingerprint
        if (
            owner_account_id is None
            or latest_response_id is None
            or stored_count is None
            or stored_fingerprint is None
            or not _http_bridge_payload_looks_like_full_resend(payload)
            or not isinstance(payload.input, list)
            or not _input_prefix_matches_stored_context(
                payload.input,
                stored_count=stored_count,
                stored_fingerprint=stored_fingerprint,
            )
        ):
            return None
        input_items = cast(list[JsonValue], payload.input)
        replay_input_items = cast(list[JsonValue], payload.replay_safety_input())
        pending_tool_calls = durable_lookup.latest_pending_tool_calls
        raw_prefix_settling_rejected = responses_input_suffix_has_response_owned_prefix_settling_output_ids(
            replay_input_items,
            stored_count=stored_count,
            pending_tool_calls=pending_tool_calls,
        )
        safe_fresh_context = False
        if not raw_prefix_settling_rejected:
            replay_projection = project_responses_input_for_account_neutral_fresh_replay(
                input_items,
                stored_count=stored_count,
                strip_encrypted_client_tool_calls=True,
                # Classification only, mirroring classify_durable_full_resend:
                # inline Responses-Lite developer IDs must remain visible until
                # the exact-manifest check rejects response-owned messages.
                preserve_developer_message_ids=True,
                hoisted_instruction_positions=payload._codex_lb_hoisted_instruction_positions,
            )
            if replay_projection is not None:
                safe_fresh_context = _durable_full_resend_suffix_has_safe_context(
                    replay_projection,
                    pending_tool_calls=pending_tool_calls,
                )
        if not safe_fresh_context and (
            responses_suffix_has_response_owned_prefix_settling_output_ids(
                replay_input_items,
                stored_count=stored_count,
                pending_tool_calls=pending_tool_calls,
            )
            or not retains_owner_bound_tool_context(
                input_items, stored_count=stored_count, pending_tool_calls=pending_tool_calls
            )
        ):
            return None
        return cls(
            _token=cls.__construction_token,
            durable_session_id=durable_lookup.session_id,
            owner_account_id=owner_account_id,
            latest_response_id=latest_response_id,
            stored_input_item_count=stored_count,
            stored_input_fingerprint=stored_fingerprint,
            full_input_fingerprint=_fingerprint_input_items(input_items),
            pending_tool_calls=_pending_tool_calls_identity(pending_tool_calls),
        )


def _durable_full_resend_suffix_has_safe_context(
    replay_projection: AccountNeutralReplayProjection,
    *,
    pending_tool_calls: Mapping[str, str] | None,
) -> bool:
    return responses_replay_projection_retains_required_context(
        replay_projection,
        pending_tool_calls=pending_tool_calls,
        allow_same_owner_agent_messages=True,
    )


def _pending_tool_calls_identity(
    pending_tool_calls: Mapping[str, str] | None,
) -> tuple[tuple[str, str], ...] | None:
    return None if pending_tool_calls is None else tuple(sorted(pending_tool_calls.items()))


def _verify_durable_full_resend(
    payload: ResponsesRequest,
    durable_lookup: DurableBridgeLookup | None,
) -> _VerifiedDurableFullResend | None:
    if durable_lookup is None or durable_lookup.account_id is None or durable_lookup.latest_response_id is None:
        return None
    return _VerifiedDurableFullResend._verify(payload, durable_lookup)


_HTTP_BRIDGE_DEAD_OWNER_NOT_FOUND_DETAIL = "The previous bridge owner is no longer available."


def _http_bridge_dead_owner_previous_response_not_found_terminal(
    *,
    previous_response_id: str,
    response_id: str,
) -> dict[str, JsonValue]:
    """Return the standard not-found terminal for an unreplayable dead owner."""

    error = cast(
        dict[str, JsonValue],
        _http_bridge_previous_response_error_envelope(
            previous_response_id,
            _HTTP_BRIDGE_DEAD_OWNER_NOT_FOUND_DETAIL,
        )["error"],
    )
    return cast(
        dict[str, JsonValue],
        response_failed_event(
            cast(str, error["code"]),
            cast(str, error["message"]),
            error_type=cast(str, error["type"]),
            response_id=response_id,
            error_param=cast(str | None, error["param"]),
        ),
    )


def _http_bridge_dead_owner_previous_response_not_found_proxy_error(
    *,
    previous_response_id: str,
) -> ProxyResponseError:
    return ProxyResponseError(
        400,
        _http_bridge_previous_response_error_envelope(
            previous_response_id,
            _HTTP_BRIDGE_DEAD_OWNER_NOT_FOUND_DETAIL,
        ),
    )


def _http_bridge_dead_owner_previous_response_id(request_state: _WebSocketRequestState) -> str:
    return request_state.previous_response_id or _websocket_downstream_response_id(request_state)


def _http_bridge_durable_owner_is_dead(
    lookup: DurableBridgeLookup,
    *,
    current_instance: str,
    current_process_epoch: str,
) -> bool:
    """Classify an anchored durable lookup whose owner cannot be live now."""

    previous_process_epoch = lookup.owner_process_epoch
    owner_instance_is_dead = lookup.owner_instance_id is not None and lookup.owner_instance_id != current_instance
    process_epoch_is_dead = previous_process_epoch is not None and previous_process_epoch != current_process_epoch
    return owner_instance_is_dead or process_epoch_is_dead or not lookup.lease_is_active(now=utcnow())


def _http_bridge_payload_is_account_neutral_fresh_replay(payload: ResponsesRequest) -> bool:
    return responses_payload_is_account_neutral_fresh_replay(payload.to_replay_safety_payload())


def _apply_http_bridge_downstream_turn_state(
    request_state: _WebSocketRequestState,
    *,
    downstream_turn_state: str | None,
    incoming_turn_state_header: str | None,
) -> None:
    if downstream_turn_state is None:
        return
    request_state.session_id = _normalize_session_id(downstream_turn_state)
    if incoming_turn_state_header is not None or request_state.previous_response_id is not None:
        request_state.hard_continuity_anchor = True


def _proxy_error_code_message(exc: ProxyResponseError) -> tuple[str | None, str | None]:
    error = exc.payload.get("error") if isinstance(exc.payload, dict) else None
    if not isinstance(error, dict):
        return None, None
    code = error.get("code")
    message = error.get("message")
    return (str(code) if code is not None else None, str(message) if message is not None else None)


_HTTP_BRIDGE_AMBIGUOUS_RECOVERY_ERROR_CODES = frozenset(
    {
        "stream_incomplete",
        "stream_idle_timeout",
        "upstream_request_timeout",
        # Pre-response bridge timeouts replaced the upstream_request_timeout
        # code that startup cooldown fail-closed used to raise; they leave
        # upstream acceptance exactly as unknown as it was before.
        _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
    }
)


def _http_bridge_error_is_ambiguous_transport(exc: ProxyResponseError) -> bool:
    """Return whether an error leaves upstream acceptance genuinely unknown."""

    code, _message = _proxy_error_code_message(exc)
    return code in _HTTP_BRIDGE_AMBIGUOUS_RECOVERY_ERROR_CODES


def _http_bridge_account_capacity_wait_seconds(exc: ProxyResponseError) -> float | None:
    code, message = _proxy_error_code_message(exc)
    if code == "capacity_exhausted_active_sessions":
        return None
    if code == USAGE_LIMIT_REACHED:
        # Pool-wide usage exhaustion is terminal: never re-derive a recovery
        # wait from the selector's capped retry hint that accompanies it.
        return None
    if code == "response_create_gate_timeout":
        # Per-session response-create gate contention is recoverable: the
        # in-flight turn releases the gate when it completes, so queued
        # same-session work must wait within the bridge request budget
        # instead of failing at the first admission-timeout expiry. Each
        # retry re-attempts acquisition for proxy_admission_wait_timeout
        # seconds, so the sleep only covers the window between attempts.
        return _RESPONSE_CREATE_GATE_RETRY_SLEEP_SECONDS
    return _account_selection_recovery_sleep_seconds_from_message(
        message,
        error_code=code,
    )


def _http_bridge_unanchored_fork_can_spill_on_cap(
    *,
    error_code: str | None,
    affinity_kind: str,
    original_request_unanchored: bool,
    payload: ResponsesRequest,
    preferred_account_id: str | None,
) -> bool:
    return (
        _is_local_account_cap_code(error_code)
        and affinity_kind == "internal_unanchored_parallel"
        and original_request_unanchored
        and preferred_account_id is not None
        and payload.previous_response_id is None
        and _request_allows_bare_session_cap_spillover(payload)
    )


def _http_bridge_capacity_wait_plan(
    exc: ProxyResponseError,
    *,
    request_deadline: float,
    now: float,
) -> tuple[float, float, str | None] | None:
    account_capacity_wait_seconds = _http_bridge_account_capacity_wait_seconds(exc)
    if account_capacity_wait_seconds is None:
        return None
    remaining_budget_seconds = max(0.0, request_deadline - now)
    if remaining_budget_seconds <= 0:
        return None
    code, message = _proxy_error_code_message(exc)
    bounded_wait_seconds = min(account_capacity_wait_seconds, remaining_budget_seconds)
    if code == "response_create_gate_timeout":
        # Reserve the tail of the request budget for one final gate
        # acquisition attempt instead of sleeping it away: a same-session
        # turn may release the gate during those last seconds.
        attempt_reserve_seconds = _proxy_admission_wait_timeout_seconds()
        bounded_wait_seconds = min(
            bounded_wait_seconds,
            max(0.0, remaining_budget_seconds - attempt_reserve_seconds),
        )
    return bounded_wait_seconds, account_capacity_wait_seconds, message


def _http_bridge_request_state_is_clean_pre_submit(
    request_state: _WebSocketRequestState,
    *,
    request_was_enqueued: bool,
) -> bool:
    return (
        not request_was_enqueued
        and request_state.request_text is not None
        and request_state.event_queue is not None
        and request_state.response_id is None
        and request_state.response_event_count == 0
        and request_state.last_downstream_sequence_number is None
        and not request_state.downstream_visible
        and not request_state.awaiting_response_created
        and request_state.response_create_gate is None
        and not request_state.response_create_gate_acquired
        and not request_state.operation_dispatched
        and not request_state.recovery_attempt_dispatched
    )


def _http_bridge_can_replace_retired_gate_session(
    exc: ProxyResponseError,
    *,
    session: "_HTTPBridgeSession",
    request_state: _WebSocketRequestState,
    request_was_enqueued: bool,
) -> bool:
    # A gate timeout happens before this waiter is appended or sent.  Once the
    # stale owner has retired the session, only that fully cleaned pre-submit
    # state is safe to carry to a replacement; any response/downstream marker
    # makes the upstream acceptance boundary ambiguous. replay_count is
    # incremented at proxy-side resubmission points too, not only on client
    # reconnects, so it says nothing about upstream progress on *this* bridge
    # attempt either way; it's the other, definitively-unsubmitted markers
    # below that establish the boundary is unambiguous, so replay_count must
    # not disqualify replacement on its own.
    code, _message = _proxy_error_code_message(exc)
    return (
        code == "response_create_gate_timeout"
        and session.closed
        and session.key.strength == "hard"
        and _http_bridge_request_state_is_clean_pre_submit(
            request_state,
            request_was_enqueued=request_was_enqueued,
        )
    )


def _http_bridge_can_replace_retiring_pre_submit_session(
    exc: ProxyResponseError,
    *,
    session: "_HTTPBridgeSession",
    request_state: _WebSocketRequestState,
    request_was_enqueued: bool,
) -> bool:
    # A concurrent turn cancellation can mark a hard-affinity session
    # ``retire_after_drain`` or ``closed`` right after a mid-turn steer
    # checked it out and before the steer was enqueued or sent. That local
    # pre-dispatch refusal is unambiguous to replay on a fresh replacement
    # session while preserving account affinity.
    code, _message = _proxy_error_code_message(exc)
    return (
        code == "upstream_unavailable"
        and exc.local_pre_dispatch_refusal
        and (session.upstream_control.retire_after_drain or session.closed)
        and session.key.strength == "hard"
        and _http_bridge_request_state_is_clean_pre_submit(
            request_state,
            request_was_enqueued=request_was_enqueued,
        )
    )


async def _iter_account_capacity_wait_sse(
    *,
    request_id: str,
    reason: str | None,
    sleep_seconds: float,
    emit_keepalives: bool,
    request_state: _WebSocketRequestState | None = None,
    scheduler: Scheduler,
    clock: Clock,
) -> AsyncIterator[str]:
    if not emit_keepalives:
        if request_state is not None and request_state.capacity_startup_ready_event is not None:
            request_state.capacity_startup_ready_event.clear()
        if request_state is not None and request_state.capacity_startup_wait_event is not None:
            request_state.capacity_startup_wait_event.set()
        _signal_propagated_capacity_startup_wait()
    wait_started_at = clock.monotonic()
    remaining_sleep_seconds = sleep_seconds
    while remaining_sleep_seconds > 0:
        if emit_keepalives:
            yield format_sse_event(
                cast(
                    Mapping[str, JsonValue],
                    _account_capacity_wait_payload(
                        None,
                        request_id=request_id,
                        reason=reason,
                        retry_after_seconds=remaining_sleep_seconds,
                        started_at=wait_started_at,
                        now=clock.monotonic(),
                    ),
                )
            )
        chunk_seconds = min(
            remaining_sleep_seconds,
            _ACCOUNT_SELECTION_RECOVERY_HEARTBEAT_SECONDS,
        )
        await scheduler.sleep(chunk_seconds)
        remaining_sleep_seconds -= chunk_seconds


def _http_bridge_interrupted_tool_outputs_input(
    session: _HTTPBridgeSession,
    *,
    payload: ResponsesRequest,
    request_id: str,
) -> list[JsonValue] | None:
    """Return ``payload.input`` with synthetic interrupted tool outputs prepended.

    When the session's last completed response left tool-call items pending
    (the turn was interrupted before their outputs were sent) and the outgoing
    request anchors on that response id without supplying those outputs,
    upstream rejects it with ``No tool output found for ... call_``. Mirror
    the direct WebSocket route by injecting synthetic outputs of the matching
    item type into the payload *before* it is prepared, so the slim/size
    guard, the stored input context, and the usage budget all observe the
    upstream-shaped input. Returns ``None`` when no injection is needed.
    """
    if not session.last_pending_tool_calls or session.last_completed_response_id is None:
        return None
    if payload.previous_response_id != session.last_completed_response_id:
        return None
    input_items = payload.input
    if not isinstance(input_items, list):
        return None
    input_item_list = cast(list[JsonValue], input_items)
    missing_call_ids = _missing_function_call_outputs_for_previous_response(
        input_item_list,
        pending_call_ids=list(session.last_pending_tool_calls),
    )
    if not missing_call_ids:
        return None
    logger.warning(
        "http_bridge_interrupted_tool_outputs_injected request_id=%s previous_response_id=%s missing_call_count=%s",
        request_id,
        session.last_completed_response_id,
        len(missing_call_ids),
    )
    return cast(
        list[JsonValue],
        _inject_missing_interrupted_function_call_outputs(
            input_item_list,
            missing_call_ids=missing_call_ids,
            pending_call_types=session.last_pending_tool_calls,
        ),
    )


def _legacy_forward_upgrade_required_error() -> ProxyResponseError:
    return ProxyResponseError(
        409,
        openai_error(
            "bridge_forward_upgrade_required",
            "Legacy owner forwarding requires a registered turn-state continuity anchor",
            error_type="server_error",
        ),
    )


async def _legacy_forward_anchor_lookup(
    *,
    durable_bridge: Any,
    bridge_session_key: _HTTPBridgeSessionKey,
    turn_state: str | None,
    api_key: ApiKeyData | None,
    previous_response_id: str | None,
    forwarded_request: bool,
    forwarded_legacy_signature: bool,
) -> DurableBridgeLookup | None:
    if not (
        forwarded_request
        and forwarded_legacy_signature
        and bridge_session_key.affinity_kind == "session_header"
        and previous_response_id is None
    ):
        return None

    return await _registered_turn_state_anchor_lookup(
        durable_bridge=durable_bridge,
        bridge_session_key=bridge_session_key,
        turn_state=turn_state,
        api_key=api_key,
    )


async def _current_origin_legacy_owner_anchor_lookup(
    *,
    durable_bridge: Any,
    bridge_session_key: _HTTPBridgeSessionKey,
    turn_state: str | None,
    api_key: ApiKeyData | None,
    previous_response_id: str | None,
    forwarded_request: bool,
) -> DurableBridgeLookup | None:
    """Prove a current-origin turn state before using legacy owner forwarding."""

    if (
        forwarded_request
        or bridge_session_key.affinity_kind != "session_header"
        or turn_state is None
        or previous_response_id is not None
    ):
        return None
    return await _registered_turn_state_anchor_lookup(
        durable_bridge=durable_bridge,
        bridge_session_key=bridge_session_key,
        turn_state=turn_state,
        api_key=api_key,
    )


async def _registered_turn_state_anchor_lookup(
    *,
    durable_bridge: Any,
    bridge_session_key: _HTTPBridgeSessionKey,
    turn_state: str | None,
    api_key: ApiKeyData | None,
) -> DurableBridgeLookup:
    if turn_state is None:
        raise _legacy_forward_upgrade_required_error()
    try:
        lookup = await durable_bridge.lookup_turn_state_target(
            turn_state=turn_state,
            api_key_id=api_key.id if api_key is not None else None,
        )
    except Exception as exc:
        logger.warning("Legacy owner-forward turn-state proof lookup failed", exc_info=True)
        raise _legacy_forward_upgrade_required_error() from exc
    if (
        lookup is None
        or lookup.canonical_kind != bridge_session_key.affinity_kind
        or lookup.canonical_key != bridge_session_key.affinity_key
    ):
        raise _legacy_forward_upgrade_required_error()
    return lookup


async def _resolve_http_bridge_durable_targets(
    service: Any,
    *,
    payload: ResponsesRequest,
    headers: Mapping[str, str],
    api_key: ApiKeyData | None,
    bridge_session_key: _HTTPBridgeSessionKey,
    affinity: _AffinityPolicy,
    incoming_turn_state_header: str | None,
    incoming_session_header: str | None,
    explicit_prompt_cache_key: str | None,
    downstream_turn_state: str | None = None,
    forwarded_request: bool = False,
    forwarded_legacy_signature: bool = False,
) -> tuple[
    DurableBridgeLookup | None,
    _HTTPBridgeSessionKey | None,
    str | None,
    str | None,
    DurableBridgeLookup | None,
]:
    durable_lookup_turn_state = (
        downstream_turn_state
        if forwarded_request
        and is_http_bridge_account_neutral_replay(
            kind=bridge_session_key.affinity_kind,
            key=bridge_session_key.affinity_key,
        )
        else incoming_turn_state_header
    )
    session_header_fallback_key = (
        _make_http_bridge_session_header_fallback_key(
            headers=headers,
            api_key=api_key,
            explicit_prompt_cache_key=explicit_prompt_cache_key,
        )
        if not forwarded_request
        else None
    )
    durable_session_header_alias = (
        None
        if _codex_backend_identity(headers).thread_id is not None
        else session_header_fallback_key.affinity_key
        if explicit_prompt_cache_key is not None and session_header_fallback_key is not None
        else incoming_session_header
    )
    legacy_anchor_lookup = await _legacy_forward_anchor_lookup(
        durable_bridge=service._durable_bridge,
        bridge_session_key=bridge_session_key,
        turn_state=_sticky_key_from_turn_state_header(headers),
        api_key=api_key,
        previous_response_id=payload.previous_response_id,
        forwarded_request=forwarded_request,
        forwarded_legacy_signature=forwarded_legacy_signature,
    )
    if legacy_anchor_lookup is not None:
        incoming_turn_state_header = _sticky_key_from_turn_state_header(headers)
        durable_lookup: DurableBridgeLookup | None = legacy_anchor_lookup
    else:
        try:
            durable_lookup = await service._durable_bridge.lookup_request_targets(
                session_key_kind=bridge_session_key.affinity_kind,
                session_key_value=bridge_session_key.affinity_key,
                api_key_id=bridge_session_key.api_key_id,
                turn_state=durable_lookup_turn_state,
                # A raw process alias is ambiguous when thread-id exists.
                # Exact turn/response aliases remain independent inputs.
                session_header=durable_session_header_alias,
                previous_response_id=payload.previous_response_id,
            )
        except ProxyResponseError:
            # Conflicting durable aliases are a continuity decision, not a
            # metadata outage. Never soften that fail-closed result into a
            # non-durable first-match fallback.
            raise
        except Exception as exc:
            missing_durable_tables = _is_missing_durable_bridge_table_error(exc)
            hard_continuity_lookup = (
                bridge_session_key.strength == "hard"
                or incoming_turn_state_header is not None
                or payload.previous_response_id is not None
            )
            if hard_continuity_lookup:
                _record_continuity_fail_closed(
                    surface="http_bridge",
                    reason="owner_metadata_unavailable",
                    previous_response_id=payload.previous_response_id,
                    session_id=incoming_turn_state_header or incoming_session_header,
                    upstream_error_code="durable_lookup_failed",
                )
                logger.warning("Durable bridge continuity lookup failed; failing closed", exc_info=True)
                raise ProxyResponseError(
                    502,
                    _http_bridge_owner_lookup_unavailable_error_envelope(),
                ) from exc
            if missing_durable_tables:
                logger.warning(
                    "Durable bridge tables missing; using ordinary in-memory bridge fallback",
                    exc_info=True,
                )
            else:
                logger.warning(
                    "Durable bridge lookup failed; falling back to non-durable request handling",
                    exc_info=True,
                )
            durable_lookup = None
    if affinity.abandon_unavailable_legacy_owner:
        durable_lookup = None
    return (
        durable_lookup,
        session_header_fallback_key,
        durable_session_header_alias,
        incoming_turn_state_header,
        legacy_anchor_lookup,
    )


async def _resolve_http_bridge_marker_bypass_owner(
    service: Any,
    *,
    payload: ResponsesRequest,
    headers: Mapping[str, str],
    codex_session_affinity: bool,
    openai_cache_affinity: bool,
    dashboard_settings: Any,
    api_key: ApiKeyData | None,
    request_id: str,
    forwarded_request: bool,
) -> str | None:
    if (
        forwarded_request
        or payload.previous_response_id is not None
        or _http_bridge_payload_is_account_neutral_fresh_replay(payload)
    ):
        return None
    incoming_turn_state_header = _sticky_key_from_turn_state_header(headers)
    incoming_session_header = _sticky_key_from_session_header(headers)
    explicit_prompt_cache_key = _prompt_cache_key_from_request_model(payload)
    affinity = _sticky_key_for_responses_request(
        payload,
        headers,
        codex_session_affinity=codex_session_affinity,
        openai_cache_affinity=openai_cache_affinity,
        openai_cache_affinity_max_age_seconds=dashboard_settings.openai_cache_affinity_max_age_seconds,
        sticky_threads_enabled=dashboard_settings.sticky_threads_enabled,
        api_key=api_key,
    )
    bridge_session_key = _make_http_bridge_session_key(
        payload,
        headers=headers,
        affinity=affinity,
        api_key=api_key,
        request_id=request_id,
        explicit_prompt_cache_key=explicit_prompt_cache_key,
        allow_forwarded_affinity_headers=False,
        forwarded_affinity_kind=None,
        forwarded_affinity_key=None,
    )
    durable_lookup, _, _, _, _ = await _resolve_http_bridge_durable_targets(
        service,
        payload=payload,
        headers=headers,
        api_key=api_key,
        bridge_session_key=bridge_session_key,
        affinity=affinity,
        incoming_turn_state_header=incoming_turn_state_header,
        incoming_session_header=incoming_session_header,
        explicit_prompt_cache_key=explicit_prompt_cache_key,
    )
    proof = _verify_durable_full_resend(payload, durable_lookup)
    if proof is not None:
        return proof.owner_account_id
    if durable_lookup is not None and bridge_session_key.strength == "hard":
        if durable_lookup.account_id is None and not durable_lookup.continuity_abandoned:
            raise _http_bridge_previous_response_owner_unavailable_error()
        return durable_lookup.account_id
    return None


class _HTTPBridgeStreamingMixin:
    async def validate_http_bridge_legacy_forward_anchor(
        self: Any,
        *,
        original_affinity_kind: str | None,
        original_affinity_key: str | None,
        downstream_turn_state: str | None,
        previous_response_id: str | None,
        api_key: ApiKeyData | None,
    ) -> DurableBridgeLookup | None:
        """Prove a legacy forwarded anchor before any compact or fallback branch."""

        return await _legacy_forward_anchor_lookup(
            durable_bridge=self._durable_bridge,
            bridge_session_key=_HTTPBridgeSessionKey(
                original_affinity_kind or "",
                original_affinity_key or "",
                api_key.id if api_key is not None else None,
            ),
            turn_state=downstream_turn_state,
            api_key=api_key,
            previous_response_id=previous_response_id,
            forwarded_request=True,
            forwarded_legacy_signature=True,
        )

    def stream_http_responses(
        self: Any,
        payload: ResponsesRequest,
        headers: Mapping[str, str],
        *,
        codex_session_affinity: bool = False,
        propagate_http_errors: bool = False,
        openai_cache_affinity: bool = False,
        api_key: ApiKeyData | None = None,
        api_key_reservation: ApiKeyUsageReservationData | None = None,
        suppress_text_done_events: bool = False,
        downstream_turn_state: str | None = None,
        downstream_turn_state_synthesized: bool | None = None,
        forwarded_request: bool = False,
        forwarded_original_request_unanchored: bool = False,
        forwarded_legacy_signature: bool = False,
        forwarded_affinity_kind: str | None = None,
        forwarded_affinity_key: str | None = None,
        forwarded_file_owner_account_id: str | None = None,
        client_ip: str | None = None,
        enforce_openai_sdk_contract: bool = True,
        http_bridge_active: bool | None = None,
        capacity_startup_wait_event: asyncio.Event | None = None,
        capacity_startup_ready_event: asyncio.Event | None = None,
    ) -> AsyncIterator[str]:
        _maybe_log_proxy_request_payload("stream_http", payload, headers)
        proxy_api_authorization = _header_value_case_insensitive(headers, "authorization")
        filtered = filter_inbound_headers(headers)
        return self._stream_http_bridge_or_retry(
            payload,
            filtered,
            codex_session_affinity=codex_session_affinity,
            propagate_http_errors=propagate_http_errors,
            openai_cache_affinity=openai_cache_affinity,
            api_key=api_key,
            api_key_reservation=api_key_reservation,
            suppress_text_done_events=suppress_text_done_events,
            downstream_turn_state=downstream_turn_state,
            downstream_turn_state_synthesized=downstream_turn_state_synthesized,
            forwarded_request=forwarded_request,
            forwarded_original_request_unanchored=forwarded_original_request_unanchored,
            forwarded_legacy_signature=forwarded_legacy_signature,
            proxy_api_authorization=proxy_api_authorization,
            forwarded_affinity_kind=forwarded_affinity_kind,
            forwarded_affinity_key=forwarded_affinity_key,
            forwarded_file_owner_account_id=forwarded_file_owner_account_id,
            client_ip=client_ip,
            enforce_openai_sdk_contract=enforce_openai_sdk_contract,
            http_bridge_active=http_bridge_active,
            capacity_startup_wait_event=capacity_startup_wait_event,
            capacity_startup_ready_event=capacity_startup_ready_event,
        )

    async def _stream_http_bridge_or_retry(
        self: Any,
        payload: ResponsesRequest,
        headers: Mapping[str, str],
        *,
        codex_session_affinity: bool,
        propagate_http_errors: bool,
        openai_cache_affinity: bool,
        api_key: ApiKeyData | None,
        api_key_reservation: ApiKeyUsageReservationData | None,
        suppress_text_done_events: bool,
        downstream_turn_state: str | None = None,
        downstream_turn_state_synthesized: bool | None = None,
        forwarded_request: bool = False,
        forwarded_original_request_unanchored: bool = False,
        forwarded_legacy_signature: bool = False,
        proxy_api_authorization: str | None = None,
        forwarded_affinity_kind: str | None = None,
        forwarded_affinity_key: str | None = None,
        forwarded_file_owner_account_id: str | None = None,
        client_ip: str | None = None,
        enforce_openai_sdk_contract: bool = True,
        http_bridge_active: bool | None = None,
        capacity_startup_wait_event: asyncio.Event | None = None,
        capacity_startup_ready_event: asyncio.Event | None = None,
    ) -> AsyncIterator[str]:
        dashboard_settings = await _service_get_settings_cache().get()
        fallback_synthesized_turn_state = (
            downstream_turn_state
            if (
                downstream_turn_state_synthesized
                if downstream_turn_state_synthesized is not None
                else (not forwarded_request and not _turn_state_header_present(headers))
            )
            else None
        )
        runtime_config = _http_bridge_runtime_config(dashboard_settings, _service_get_settings())
        bridge_configured_enabled = runtime_config.enabled
        if http_bridge_active is False:
            runtime_config = dataclasses.replace(runtime_config, enabled=False)
        request_id = ensure_request_id()
        self._raise_for_unsupported_input_image_references(payload)
        # This dump is shared with the bridge attempt below (``bridge_payload``);
        # the size gate itself must stay here, ahead of the bridge/WS decision.
        bridge_payload = payload.to_payload()
        payload_size_estimate_bytes = len(
            json.dumps(bridge_payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        )
        rewritten_file_account_id = await self._resolve_forwarded_file_account_for_responses(
            payload,
            headers,
            forwarded_file_owner_account_id=forwarded_file_owner_account_id,
            require_forwarded_file_owner=forwarded_request,
        )
        ws_payload_budget_bytes = _ws_transport_payload_budget_bytes()
        image_request = _responses_request_contains_input_image(payload)
        image_generation_request = _responses_request_uses_image_generation(payload)
        # Inline-image bridge contract (default ON; see the
        # allow-bounded-inline-images-on-bridge openspec change): the blanket
        # image bypass below frees bridge pending slots (#903) but also costs
        # every image-bearing thread its bridge connection and cache reuse.
        # By default a request whose EVERY input_image part is an inline
        # data:image/(jpeg|png|webp);base64 URL within the per-image decoded
        # budget keeps using the bridge. Admission is fail-closed for shapes:
        # any external URL, file_id/sediment shape, malformed part — nested
        # anywhere or mixed with admissible images — and every
        # image_generation request keep the bypass below, as does every image
        # request under the explicit ``false`` rollback. The verdict is
        # computed BEFORE the payload-size bypass, because size alone must
        # never select the bypass: a shape-admissible request with an
        # over-budget image flows to the explicit payload_too_large gate
        # below (after the pin and transport-health gates) instead of
        # silently rerouting to raw HTTP.
        # Image-ness gates first: a text request must never read the
        # inline-image config fields, so a runtime config that predates the
        # feature still serves text traffic unchanged.
        inline_image_admission = (
            _inline_input_image_request_admission(payload)
            if image_request
            and not image_generation_request
            and runtime_config.enabled
            and runtime_config.inline_images_enabled
            else _HTTPBridgeInlineImageAdmission(_HTTP_BRIDGE_INLINE_IMAGE_UNSUPPORTED, 0)
        )
        inline_image_request_admitted = inline_image_admission.verdict == _HTTP_BRIDGE_INLINE_IMAGE_ADMITTED
        # Both legal and oversized inline shapes belong to the image budget
        # contract. A stock size bypass must not hide the later explicit 400.
        inline_image_shape_supported = inline_image_admission.verdict in (
            _HTTP_BRIDGE_INLINE_IMAGE_ADMITTED,
            _HTTP_BRIDGE_INLINE_IMAGE_IMAGE_TOO_LARGE,
        )
        if (
            runtime_config.enabled
            and not inline_image_shape_supported
            and payload_size_estimate_bytes > ws_payload_budget_bytes
        ):
            record_http_bridge_routing(stage="bypass", reason="payload_size")
            logger.info(
                "stream_responses bypassing http bridge for large payload size=%s budget=%s request_id=%s",
                payload_size_estimate_bytes,
                ws_payload_budget_bytes,
                request_id,
            )
            runtime_config = dataclasses.replace(runtime_config, enabled=False)
        # The bridge bypass below is about bridge pending slots; it must not also
        # decide the upstream transport. An inline ``data:`` image rides the
        # upstream websocket unchanged, so only the two websocket-specific
        # hazards keep the pin (#2363). ``image_request`` gates the predicate
        # because the predicate's own first check is that same walk of the whole
        # input, and this runs on every request on the hot path. An admitted
        # image request is exempt from the size-only leg of that pin: its
        # payload may legitimately sit between the stock frame budget and the
        # 64 MiB image frame cap, and pinning it "http" here would mislabel
        # the raw fallback and block the recent-WS-failure gate below, which
        # runs only while no override is set. The external-URL leg cannot
        # apply to an admitted request (every part is inline by admission).
        force_upstream_stream_transport = (
            "http"
            if image_request
            and not inline_image_shape_supported
            and _input_image_request_requires_http_upstream(
                payload, payload_size_estimate_bytes=payload_size_estimate_bytes
            )
            else None
        )
        if runtime_config.enabled and (
            (
                image_request
                and (
                    (
                        runtime_config.inline_images_enabled
                        and not inline_image_request_admitted
                        # An over-budget (shape-valid) image request never takes the
                        # image bypass: it flows toward the explicit payload_too_large
                        # gate below (after the pin/health gates).
                        and inline_image_admission.verdict != _HTTP_BRIDGE_INLINE_IMAGE_IMAGE_TOO_LARGE
                    )
                    or (
                        not runtime_config.inline_images_enabled
                        and _responses_request_requires_image_bridge_bypass(payload)
                    )
                )
            )
            or image_generation_request
        ):
            record_http_bridge_routing(stage="bypass", reason="image")
            logger.info(
                "stream_responses bypassing http bridge for image-capable request input_image=%s "
                "image_generation=%s request_id=%s",
                image_request,
                image_generation_request,
                request_id,
            )
            runtime_config = dataclasses.replace(runtime_config, enabled=False)
        # The bridge exists to hold upstream websocket sessions, so a pinned
        # "http" upstream transport must bypass it; without this gate the
        # dashboard pin is silently ignored for bridged follow-up turns.
        if runtime_config.enabled and configured_upstream_stream_transport(dashboard_settings) == "http":
            record_http_bridge_routing(stage="bypass", reason="explicit_http")
            logger.info(
                "stream_responses bypassing http bridge for pinned http upstream transport request_id=%s",
                request_id,
            )
            force_upstream_stream_transport = "http"
            runtime_config = dataclasses.replace(runtime_config, enabled=False)
        # While the websocket transport-failure marker is armed, every
        # responses path must degrade to the HTTP upstream: the bridge would
        # stall on its websocket session creation, and the raw path's "smart"
        # policy can resolve a sticky follow-up straight back to the
        # unavailable websocket upstream.
        bridge_required_account_id: str | None = None
        if force_upstream_stream_transport is None and upstream_websocket_transport_recently_failed():
            if runtime_config.enabled:
                record_http_bridge_routing(stage="bypass", reason="recent_ws_failure")
                logger.info(
                    "stream_responses bypassing http bridge for recent upstream websocket transport failure "
                    "request_id=%s",
                    request_id,
                )
                runtime_config = dataclasses.replace(runtime_config, enabled=False)
            if (
                bridge_configured_enabled
                and payload_size_estimate_bytes <= ws_payload_budget_bytes
                and not (image_request or image_generation_request)
                and configured_upstream_stream_transport(dashboard_settings) != "http"
            ):
                bridge_required_account_id = await _resolve_http_bridge_marker_bypass_owner(
                    self,
                    payload=payload,
                    headers=headers,
                    codex_session_affinity=codex_session_affinity,
                    openai_cache_affinity=openai_cache_affinity,
                    dashboard_settings=dashboard_settings,
                    api_key=api_key,
                    request_id=request_id,
                    forwarded_request=forwarded_request,
                )
            force_upstream_stream_transport = "http"
        # Inline-image explicit budget gates, deliberately AFTER the operator
        # HTTP pin and the transport-health fallback above: those two paths
        # keep their documented raw behavior (logged bypasses; the raw HTTP
        # path has its own 128 MiB ingress budget), and only a request that
        # would actually be dispatched on the bridge fails here with the
        # explicit 400 payload_too_large anti-retry error — never a silent
        # size-driven fallback. The per-image gate fires for a shape-valid
        # request with any image decoding above 5,000,000 bytes; the frame
        # gate is the early advisory estimate of the 64 MiB complete-frame
        # budget (the exact final frame, metadata included, is measured again
        # at prepare and at the final send).
        if (
            runtime_config.enabled
            and image_request
            and inline_image_admission.verdict
            in (
                _HTTP_BRIDGE_INLINE_IMAGE_ADMITTED,
                _HTTP_BRIDGE_INLINE_IMAGE_IMAGE_TOO_LARGE,
            )
        ):
            if inline_image_admission.verdict == _HTTP_BRIDGE_INLINE_IMAGE_IMAGE_TOO_LARGE:
                raise ProxyResponseError(
                    400,
                    _inline_image_too_large_error_envelope(inline_image_admission.max_decoded_image_bytes),
                    failure_phase="validation",
                    failure_detail=(
                        f"inline_image_decoded_bytes={inline_image_admission.max_decoded_image_bytes}"
                        f" budget={_HTTP_BRIDGE_INLINE_IMAGE_MAX_DECODED_BYTES}"
                    ),
                )
            image_frame_budget_bytes = _http_bridge_image_request_max_frame_bytes()
            if payload_size_estimate_bytes > image_frame_budget_bytes:
                raise ProxyResponseError(
                    400,
                    _response_create_too_large_error_envelope(
                        payload_size_estimate_bytes,
                        image_frame_budget_bytes,
                    ),
                    failure_phase="validation",
                    failure_detail=f"response_create_estimate_bytes={payload_size_estimate_bytes}",
                )
        if not runtime_config.enabled:
            stream_with_retry = cast(Callable[..., AsyncGenerator[str, None]], self._stream_with_retry)
            retry_kwargs: dict[str, Any] = {}
            if bridge_required_account_id is not None:
                retry_kwargs["bridge_required_account_id"] = bridge_required_account_id
            retry_stream = stream_with_retry(
                payload,
                headers,
                codex_session_affinity=codex_session_affinity,
                propagate_http_errors=propagate_http_errors,
                openai_cache_affinity=openai_cache_affinity,
                api_key=api_key,
                api_key_reservation=api_key_reservation,
                suppress_text_done_events=suppress_text_done_events,
                request_transport=_REQUEST_TRANSPORT_HTTP,
                rewritten_file_account_id=rewritten_file_account_id,
                file_account_resolution_complete=True,
                upstream_stream_transport_override=force_upstream_stream_transport,
                synthesized_turn_state=fallback_synthesized_turn_state,
                client_ip=client_ip,
                enforce_openai_sdk_contract=enforce_openai_sdk_contract,
                **retry_kwargs,
            )
            async with aclosing(retry_stream):
                async for line in retry_stream:
                    yield line
            return

        request_scope_id = ensure_request_scope_id()
        deferred_account_backoff_tracker = _DeferredAccountBackoffTracker()
        bridge_yielded_any = False
        bridge_transport_unavailable = False
        bridge_attempt_started_at = clock_for(self).monotonic()
        try:
            try:
                bridge_stream = self._stream_via_http_bridge(
                    payload,
                    headers,
                    codex_session_affinity=codex_session_affinity,
                    propagate_http_errors=propagate_http_errors,
                    openai_cache_affinity=openai_cache_affinity,
                    api_key=api_key,
                    api_key_reservation=api_key_reservation,
                    suppress_text_done_events=suppress_text_done_events,
                    idle_ttl_seconds=runtime_config.idle_ttl_seconds,
                    codex_idle_ttl_seconds=runtime_config.codex_idle_ttl_seconds,
                    max_sessions=runtime_config.max_sessions,
                    queue_limit=runtime_config.queue_limit,
                    prompt_cache_idle_ttl_seconds=runtime_config.prompt_cache_idle_ttl_seconds,
                    downstream_turn_state=downstream_turn_state,
                    downstream_turn_state_synthesized=downstream_turn_state_synthesized,
                    forwarded_request=forwarded_request,
                    forwarded_original_request_unanchored=forwarded_original_request_unanchored,
                    forwarded_legacy_signature=forwarded_legacy_signature,
                    proxy_api_authorization=proxy_api_authorization,
                    forwarded_affinity_kind=forwarded_affinity_kind,
                    forwarded_affinity_key=forwarded_affinity_key,
                    rewritten_file_account_id=rewritten_file_account_id,
                    client_ip=client_ip,
                    enforce_openai_sdk_contract=enforce_openai_sdk_contract,
                    capacity_startup_wait_event=capacity_startup_wait_event,
                    capacity_startup_ready_event=capacity_startup_ready_event,
                    deferred_account_backoff_tracker=deferred_account_backoff_tracker,
                    bridge_payload=bridge_payload,
                    inline_image_request=inline_image_request_admitted,
                )
                async with aclosing(bridge_stream):
                    async for line in bridge_stream:
                        bridge_yielded_any = True
                        yield line
            except ProxyResponseError as exc:
                # A transient failure to establish the bridge's upstream
                # websocket session must not fail the turn while the plain
                # HTTP upstream path is healthy. The replay is safe only for
                # failures carrying pre-submit session-creation provenance —
                # a post-dispatch ``upstream_unavailable`` (for example a
                # submit whose request already holds upstream response
                # events) must propagate, or the raw-HTTP retry dispatches
                # the same turn twice. It is also confined to the
                # subscription path: API-key reservations are settled by the
                # finally block below, so re-entering streaming with the
                # same reservation would double-settle it. The
                # ``failure_phase == "connect"`` requirement confines the
                # replay to websocket-open transport evidence: an exhausted
                # token-refresh loop surfaces the same 502
                # ``upstream_unavailable`` envelope from this pre-submit
                # stage, but it is account evidence — retrying it over raw
                # HTTP re-runs the same failing refresh and buries the
                # actionable error under ``no_accounts``.
                # Classify by the connect-site transport provenance, never by
                # the sanitized code: the responses policy preserves the
                # upstream handshake body, so a direct 5xx bridge connect
                # surfaces as ``upstream_error`` or whatever the edge
                # returned. The provenance also subsumes the phase and status
                # gates — refresh transport errors, routed handshakes and
                # credential-scoped rejections never carry it, so they keep
                # their own handling instead of being replayed over raw HTTP.
                transport_failure_code = websocket_connect_transport_failure_code(
                    exc,
                    confirmed_pre_dispatch=is_confirmed_pre_dispatch_transport_error(exc),
                )
                # The bridge retry circuit's own cooldown suppression is
                # generated locally, so it carries no connect provenance. It
                # is admitted on the marker the pre-dispatch submission gate
                # attaches once the request is proved replay-safe, and it is
                # bridge-scoped rather than websocket transport evidence.
                # The marker, never the error code: an ordinary pre-submit
                # budget exhaustion emits the same ``upstream_request_timeout``
                # from ``_raise_proxy_budget_exhausted`` and collects the same
                # pre-submit provenance, but it is admission-queue or
                # host-network evidence. Replaying it would double every
                # request exactly when the instance is saturated, and would
                # feed a doomed raw-HTTP attempt into its own recovery wait.
                cooldown_suppression = getattr(exc, _HTTP_BRIDGE_COOLDOWN_SUPPRESSION_ATTR, False)
                if (
                    bridge_yielded_any
                    or api_key_reservation is not None
                    or not getattr(exc, _HTTP_BRIDGE_PRE_SUBMIT_FAILURE_ATTR, False)
                    or getattr(exc, _HTTP_BRIDGE_PREPARED_ANCHOR_ATTR, False)
                    or getattr(exc, _HTTP_BRIDGE_OWNER_BOUND_RESEND_ATTR, False)
                    or (transport_failure_code is None and not cooldown_suppression)
                ):
                    # Continuity-owner failures are raised out of bridge session
                    # creation, the one proxy surface with no request-log write
                    # of its own: the direct-websocket and raw-HTTP surfaces
                    # both log this code, so a bridged thread's outage was
                    # visible only in a rotating container log. Record it on the
                    # propagating path only — the branch below hands the turn to
                    # the raw-HTTP upstream, which settles its own outcome, and
                    # an error row for a turn that then succeeded would corrupt
                    # the very error rate this row exists to show.
                    bridge_error_code, bridge_error_message = _proxy_error_code_message(exc)
                    if bridge_error_code in _HTTP_BRIDGE_CONTINUITY_OWNER_ERROR_CODES or isinstance(
                        exc, _DeadClientAnchorError
                    ):
                        useragent, useragent_group, conversation_id = _request_log_client_fields(headers)
                        await self._write_stream_preflight_error(
                            account_id=None,
                            api_key=api_key,
                            request_id=request_id,
                            model=payload.model,
                            start=bridge_attempt_started_at,
                            error_code=bridge_error_code,
                            error_message=bridge_error_message or "Continuity owner account is unavailable",
                            reasoning_effort=client_reasoning_effort_for_log(payload),
                            service_tier=payload.service_tier,
                            useragent=useragent,
                            useragent_group=useragent_group,
                            conversation_id=conversation_id,
                            client_ip=client_ip,
                        )
                    raise
                if transport_failure_code is not None:
                    # Bridge session creation runs its own pre-dispatch
                    # failover, which never reaches the websocket failover
                    # decision, so this is the only place bridge-only traffic
                    # can arm the marker. Without it every later HTTP request
                    # re-attempts the dead websocket bridge before falling
                    # back, and the next downstream handshake is accepted
                    # instead of denied with 426.
                    mark_upstream_websocket_transport_failure()
                from .connect_diagnostics import exception_metadata

                logger.warning(
                    "http_bridge_connect_fallback request_id=%s attempt_elapsed_ms=%d exceptions=%s",
                    request_id,
                    max(0, int((clock_for(self).monotonic() - bridge_attempt_started_at) * 1000)),
                    exception_metadata(exc),
                )
                bridge_transport_unavailable = True
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    lifecycle = deferred_account_backoff_tracker.current_lifecycle
                    if lifecycle is not None:
                        pending_backoffs = lifecycle.pending_backoffs
                        if lifecycle.settlement_confirmed:
                            await self._drain_deferred_account_error_backoffs(pending_backoffs)
                        elif not lifecycle.settlement_owned and (
                            pending_backoffs or lifecycle.reservation != api_key_reservation
                        ):
                            # Session creation can fail before the request is
                            # submitted. Until submit returns, this wrapper owns
                            # the current lifecycle and may release exactly that
                            # reservation. Once ownership transfers, the request
                            # finalizer is the only safe settlement owner.
                            try:
                                await self._release_websocket_reservation(lifecycle.reservation)
                            except Exception:
                                logger.warning(
                                    "Failed to release HTTP bridge API key reservation before deferred backoff",
                                    exc_info=True,
                                )
                            else:
                                lifecycle.settlement_confirmed = True
                                await self._drain_deferred_account_error_backoffs(pending_backoffs)
                finally:
                    await _release_http_bridge_unanchored_handoffs_for_request(
                        self,
                        request_scope_id=request_scope_id,
                    )
        if not bridge_transport_unavailable:
            return
        logger.warning(
            "stream_responses http bridge upstream unavailable; retrying over http upstream transport request_id=%s",
            request_id,
        )
        stream_with_retry = cast(Callable[..., AsyncGenerator[str, None]], self._stream_with_retry)
        retry_stream = stream_with_retry(
            payload,
            headers,
            codex_session_affinity=codex_session_affinity,
            propagate_http_errors=propagate_http_errors,
            openai_cache_affinity=openai_cache_affinity,
            api_key=api_key,
            api_key_reservation=api_key_reservation,
            suppress_text_done_events=suppress_text_done_events,
            request_transport=_REQUEST_TRANSPORT_HTTP,
            rewritten_file_account_id=rewritten_file_account_id,
            file_account_resolution_complete=True,
            upstream_stream_transport_override="http",
            synthesized_turn_state=fallback_synthesized_turn_state,
            client_ip=client_ip,
            enforce_openai_sdk_contract=enforce_openai_sdk_contract,
        )
        async with aclosing(retry_stream):
            async for line in retry_stream:
                yield line

    async def _stream_via_http_bridge_impl(
        self: Any,
        payload: ResponsesRequest,
        headers: Mapping[str, str],
        *,
        codex_session_affinity: bool,
        propagate_http_errors: bool,
        openai_cache_affinity: bool,
        api_key: ApiKeyData | None,
        api_key_reservation: ApiKeyUsageReservationData | None,
        suppress_text_done_events: bool,
        idle_ttl_seconds: float,
        codex_idle_ttl_seconds: float,
        max_sessions: int,
        queue_limit: int,
        prompt_cache_idle_ttl_seconds: float | None = None,
        downstream_turn_state: str | None = None,
        downstream_turn_state_synthesized: bool | None = None,
        forwarded_request: bool = False,
        forwarded_original_request_unanchored: bool = False,
        forwarded_legacy_signature: bool = False,
        proxy_api_authorization: str | None = None,
        forwarded_affinity_kind: str | None = None,
        forwarded_affinity_key: str | None = None,
        rewritten_file_account_id: str | None = None,
        client_ip: str | None = None,
        enforce_openai_sdk_contract: bool = True,
        capacity_startup_wait_event: asyncio.Event | None = None,
        capacity_startup_ready_event: asyncio.Event | None = None,
        deferred_account_backoff_tracker: _DeferredAccountBackoffTracker | None = None,
        bridge_payload: JsonObject | None = None,
        inline_image_request: bool = False,
        _denied_anchor_request_id: str | None = None,
    ) -> AsyncIterator[str]:
        scheduler = scheduler_for(self)
        clock = clock_for(self)
        del suppress_text_done_events
        dead_owner_anchor = False
        dead_owner_process_epoch_mismatch = False
        request_id = _denied_anchor_request_id or ensure_request_id()
        retain_configuration_update_effort(payload)
        dashboard_settings = await _service_get_settings_cache().get()
        runtime_config = _http_bridge_runtime_config(dashboard_settings, _service_get_settings())
        # Whole-frame budget for admitted inline-image requests (decided in
        # ``_stream_http_bridge_or_retry``): the 64 MiB complete-frame cap of
        # the default-on inline-image contract. The override travels on the
        # request state so every response.create size guard — prepare,
        # installation stamping, URL inlining and the exact final send after
        # operation/cache-identity stamping — measures the complete
        # serialized frame against it, and historical slimming never runs for
        # these requests. ``None`` keeps the stock global cap (with slimming)
        # for every non-image request.
        bridge_response_create_max_bytes = (
            _http_bridge_image_request_max_frame_bytes() if inline_image_request else None
        )
        if deferred_account_backoff_tracker is None:
            deferred_account_backoff_tracker = _DeferredAccountBackoffTracker()
        if bridge_payload is None:
            # ``_stream_http_bridge_or_retry`` passes its size-gate dump of this
            # same ``payload``; direct callers fall back to a fresh dump.
            bridge_payload = payload.to_payload()
        bridge_client_metadata = _response_create_client_metadata(
            bridge_payload,
            headers=headers,
            preserve_existing_responses_lite=forwarded_request,
        )
        bridge_uses_responses_lite = bridge_client_metadata is not None and _client_metadata_uses_responses_lite(
            bridge_client_metadata
        )
        if bridge_client_metadata is not None or "client_metadata" in bridge_payload:
            payload = payload.model_copy(update={"client_metadata": bridge_client_metadata})

        def begin_bridge_lifecycle(
            reservation: ApiKeyUsageReservationData | None,
        ) -> _DeferredAccountBackoffLifecycle:
            previous_lifecycle = deferred_account_backoff_tracker.current_lifecycle
            same_reservation = bool(
                previous_lifecycle is not None
                and (
                    previous_lifecycle.reservation is reservation
                    or (
                        previous_lifecycle.reservation is not None
                        and reservation is not None
                        and previous_lifecycle.reservation.reservation_id == reservation.reservation_id
                    )
                )
            )
            pending_backoffs = (
                previous_lifecycle.pending_backoffs
                if previous_lifecycle is not None and not previous_lifecycle.settlement_owned and same_reservation
                else {}
            )
            lifecycle = _DeferredAccountBackoffLifecycle(
                reservation=reservation,
                pending_backoffs=pending_backoffs,
            )
            deferred_account_backoff_tracker.current_lifecycle = lifecycle
            return lifecycle

        durable_full_resend_requires_bridge_owner = False

        def prepare_bridge_request(
            request_payload: ResponsesRequest,
            *,
            reservation: ApiKeyUsageReservationData | None = api_key_reservation,
        ) -> tuple[_WebSocketRequestState, str]:
            # The complete-frame budget applies to image-bearing requests
            # only. A text request keeps the stock global cap, so the optional
            # kwarg is omitted entirely instead of being passed as None:
            # prepare-time doubles and older overrides that model the
            # pre-image contract keep working unchanged.
            frame_budget_kwargs: dict[str, int] = (
                {}
                if bridge_response_create_max_bytes is None
                else {"response_create_max_bytes": bridge_response_create_max_bytes}
            )
            if bridge_uses_responses_lite:
                request_state, text_data = self._prepare_http_bridge_request(
                    request_payload,
                    headers,
                    api_key=api_key,
                    api_key_reservation=reservation,
                    request_id=request_id,
                    client_ip=client_ip,
                    preserve_responses_lite_client_metadata=True,
                    **frame_budget_kwargs,
                )
            else:
                request_state, text_data = self._prepare_http_bridge_request(
                    request_payload,
                    headers,
                    api_key=api_key,
                    api_key_reservation=reservation,
                    request_id=request_id,
                    client_ip=client_ip,
                    **frame_budget_kwargs,
                )
            request_state.downstream_turn_state_synthesized = downstream_turn_state_synthesized
            request_state.capacity_startup_wait_event = capacity_startup_wait_event
            request_state.capacity_startup_ready_event = capacity_startup_ready_event
            lifecycle = begin_bridge_lifecycle(request_state.api_key_reservation)
            request_state.deferred_account_error_backoffs = lifecycle.pending_backoffs
            request_state.deferred_account_backoff_tracker = deferred_account_backoff_tracker
            request_state.deferred_account_backoff_lifecycle = lifecycle
            request_state.durable_owner_dead = dead_owner_anchor
            request_state.durable_owner_bound_full_resend = durable_full_resend_requires_bridge_owner
            return request_state, text_data

        recovery_journal_fingerprint: str | None = None

        def canonical_recovery_journal_fingerprint() -> str:
            nonlocal recovery_journal_fingerprint
            if recovery_journal_fingerprint is None:
                _, journal_text = prepare_bridge_request(_http_bridge_payload_for_recovery_journal(payload))
                recovery_journal_fingerprint = durable_bridge_hash(journal_text)
            return recovery_journal_fingerprint

        async def release_unowned_bridge_lifecycle(
            lifecycle: _DeferredAccountBackoffLifecycle | None,
            request_state: _WebSocketRequestState | None,
        ) -> None:
            if lifecycle is None or lifecycle.settlement_owned:
                return
            if request_state is not None:
                await self._release_websocket_request_state_reservation(request_state)
                return
            await self._release_websocket_reservation(lifecycle.reservation)
            lifecycle.settlement_confirmed = True
            await self._drain_deferred_account_error_backoffs(lifecycle.pending_backoffs)

        raw_incoming_turn_state_header = _sticky_key_from_turn_state_header(headers)
        incoming_turn_state_header = raw_incoming_turn_state_header if not forwarded_request else None
        incoming_session_header = _sticky_key_from_session_header(headers) if not forwarded_request else None
        if downstream_turn_state_synthesized is None:
            # Single owner of origin-side provenance: a turn-state minted for
            # this request (no client header) is generated; a client-echoed
            # value is generated only when the local alias records it so.
            # Forwarded requests arrive with the signed flag already set.
            downstream_turn_state_synthesized = (
                downstream_turn_state is not None and not forwarded_request and incoming_turn_state_header is None
            )
            if (
                downstream_turn_state is not None
                and not downstream_turn_state_synthesized
                and incoming_turn_state_header == downstream_turn_state
            ):
                async with self._http_bridge_lock:
                    downstream_turn_state_synthesized = _http_bridge_local_turn_state_alias_is_synthesized_locked(
                        self,
                        downstream_turn_state,
                        api_key.id if api_key is not None else None,
                    )
        synthesized_turn_state = (
            downstream_turn_state
            if downstream_turn_state_synthesized and (forwarded_request or incoming_turn_state_header is None)
            else None
        )
        explicit_prompt_cache_key = _prompt_cache_key_from_request_model(payload)
        affinity = _sticky_key_for_responses_request(
            payload,
            headers,
            codex_session_affinity=codex_session_affinity,
            openai_cache_affinity=openai_cache_affinity,
            openai_cache_affinity_max_age_seconds=dashboard_settings.openai_cache_affinity_max_age_seconds,
            sticky_threads_enabled=dashboard_settings.sticky_threads_enabled,
            api_key=api_key,
            synthesized_turn_state=synthesized_turn_state,
        )
        inbound_affinity_observation = AffinityObservation.from_policy(affinity)
        _maybe_log_proxy_request_shape(
            "stream_http_bridge",
            payload,
            headers,
            sticky_kind=inbound_affinity_observation.kind,
            sticky_key_source=inbound_affinity_observation.source,
            derivation_outcome=affinity.prompt_cache_derivation_outcome,
            prompt_cache_key_set=_prompt_cache_key_from_request_model(payload) is not None,
        )

        bridge_session_key = _make_http_bridge_session_key(
            payload,
            headers=headers,
            affinity=affinity,
            api_key=api_key,
            request_id=request_id,
            explicit_prompt_cache_key=explicit_prompt_cache_key,
            allow_forwarded_affinity_headers=forwarded_request,
            forwarded_affinity_kind=forwarded_affinity_kind,
            forwarded_affinity_key=forwarded_affinity_key,
            synthesized_turn_state=downstream_turn_state if downstream_turn_state_synthesized else None,
        )
        (
            durable_lookup,
            session_header_fallback_key,
            durable_session_header_alias,
            incoming_turn_state_header,
            legacy_anchor_lookup,
        ) = await _resolve_http_bridge_durable_targets(
            self,
            payload=payload,
            headers=headers,
            api_key=api_key,
            bridge_session_key=bridge_session_key,
            affinity=affinity,
            incoming_turn_state_header=incoming_turn_state_header,
            incoming_session_header=incoming_session_header,
            explicit_prompt_cache_key=explicit_prompt_cache_key,
            downstream_turn_state=downstream_turn_state,
            forwarded_request=forwarded_request,
            forwarded_legacy_signature=forwarded_legacy_signature,
        )
        original_request_unanchored = _http_bridge_request_needs_unanchored_handoff(
            bridge_session_key,
            _sticky_key_from_turn_state_header(headers),
            payload.previous_response_id,
            forwarded_request,
            forwarded_original_request_unanchored,
        )
        if durable_lookup is not None and durable_lookup.latest_response_id is not None:
            current_instance = _service_get_settings().http_responses_session_bridge_instance_id
            current_process_epoch = http_bridge_owner_process_epoch()
            dead_owner_process_epoch_mismatch = (
                durable_lookup.owner_instance_id == current_instance
                and durable_lookup.owner_process_epoch is not None
                and durable_lookup.owner_process_epoch != current_process_epoch
            )
            dead_owner_anchor = _http_bridge_durable_owner_is_dead(
                durable_lookup,
                current_instance=current_instance,
                current_process_epoch=current_process_epoch,
            )
        effective_payload = payload
        untrimmed_effective_payload = payload
        proxy_injected_previous_response_id = False
        fresh_upstream_request_text: str | None = None
        client_full_resend_fresh_upstream_request_text: str | None = None
        previous_response_trimmed_input_count: int | None = None
        previous_response_trimmed_input_fingerprint: str | None = None
        durable_full_resend_anchor_count: int | None = None
        durable_full_resend_anchor_fingerprint: str | None = None
        durable_full_resend_fresh_payload: ResponsesRequest | None = None
        durable_full_resend_is_account_neutral: bool | None = None
        durable_full_resend_has_safe_fresh_context = False
        # Set only when a durable lookup existed but failed one of the anchor
        # proofs; ``no_durable_lookup`` covers the absent-lookup case instead.
        durable_full_resend_anchor_reason: _AccountNeutralReplayRejection | None = None
        # Why the folded anchor/prior-output proof last refused, so the
        # classifier can report it without re-deriving the conjunction.
        durable_full_resend_context_rejection: _AccountNeutralReplayRejection | None = None
        durable_full_resend_retains_required_context_cache: bool | None = None
        # Set when the raw response-owned-output guard refused a prefix-settling
        # suffix. That refusal is authoritative and must survive every
        # account-crossing recovery path, including owner retirement.
        durable_full_resend_raw_response_owned_rejection = False
        durable_full_resend_proof = _verify_durable_full_resend(payload, durable_lookup)
        durable_full_resend_fresh_bridge_proof: _VerifiedDurableFullResend | None = None
        same_owner_quarantined_resend_requires_bridge_owner = False
        force_local_recovery_creation = False
        projected_client_history_checkpoint = False
        payload_looks_like_full_resend = _http_bridge_payload_looks_like_full_resend(payload)
        # First-touch circuit load before any anchor planning: an expired
        # at-threshold poison row recorded by another replica arms this
        # worker's quarantine here, so the suppression checks below see it
        # instead of planning the poisoned anchor into the probe's payload.
        await self._ensure_http_bridge_retry_circuit_loaded_for_key(
            bridge_session_key,
            request_model=payload.model,
        )
        first_touch_circuit_key = bridge_session_key
        # Set when the quarantine check below suppresses the durable-anchor
        # injection for a full-resend payload; the session hydration and the
        # session-level anchor injection further down must honor it so the
        # dispatch genuinely goes unanchored instead of rebuilding the same
        # wedged reattach through the session-state side door.
        fresh_reattach_anchor_suppressed_quarantined = False

        def replay_projection_retains_required_context(
            replay_projection: AccountNeutralReplayProjection,
            lookup: DurableBridgeLookup,
        ) -> bool:
            return _durable_full_resend_suffix_has_safe_context(
                replay_projection,
                pending_tool_calls=lookup.latest_pending_tool_calls,
            )

        def classify_durable_full_resend(
            lookup: DurableBridgeLookup,
        ) -> tuple[int | None, str | None, bool, _AccountNeutralReplayRejection | None]:
            nonlocal durable_full_resend_raw_response_owned_rejection
            anchor_rejection = _durable_full_resend_anchor_rejection(
                payload,
                lookup,
                payload_looks_like_full_resend=payload_looks_like_full_resend,
            )
            stored_count = lookup.latest_input_item_count
            if anchor_rejection is not None or stored_count is None or not isinstance(payload.input, list):
                return None, None, False, anchor_rejection or "anchor_metadata_missing"
            raw_input_items = cast(list[JsonValue], payload.input)
            replay_input_items = cast(list[JsonValue], payload.replay_safety_input())
            if responses_input_suffix_has_response_owned_prefix_settling_output_ids(
                replay_input_items,
                stored_count=stored_count,
                pending_tool_calls=lookup.latest_pending_tool_calls,
            ):
                durable_full_resend_raw_response_owned_rejection = True
            if durable_full_resend_raw_response_owned_rejection:
                return stored_count, lookup.latest_input_full_fingerprint, False, None
            replay_projection = project_responses_input_for_account_neutral_fresh_replay(
                raw_input_items,
                stored_count=stored_count,
                strip_encrypted_client_tool_calls=True,
                # Classification only: inline Responses-Lite developer IDs
                # must remain visible until the exact-manifest check rejects
                # response-owned messages. Cross-account replay uses the
                # default ID-stripping projection below.
                preserve_developer_message_ids=True,
                hoisted_instruction_positions=payload._codex_lb_hoisted_instruction_positions,
            )
            safe_fresh_context = False
            if replay_projection is not None:
                safe_fresh_context = replay_projection_retains_required_context(replay_projection, lookup)
            return stored_count, lookup.latest_input_full_fingerprint, safe_fresh_context, None

        if durable_lookup is not None:
            (
                durable_full_resend_anchor_count,
                durable_full_resend_anchor_fingerprint,
                durable_full_resend_has_safe_fresh_context,
                durable_full_resend_anchor_reason,
            ) = classify_durable_full_resend(durable_lookup)
        if (
            durable_full_resend_has_safe_fresh_context
            and durable_full_resend_anchor_count is not None
            and isinstance(payload.input, list)
        ):
            durable_full_resend_retains_required_context_cache = durable_full_resend_has_safe_fresh_context
            replay_projection = project_responses_input_for_account_neutral_fresh_replay(
                cast(list[JsonValue], payload.input),
                stored_count=durable_full_resend_anchor_count,
                strip_encrypted_client_tool_calls=True,
            )
            if replay_projection is not None:
                durable_full_resend_fresh_payload = _http_bridge_payload_without_previous_response_id(
                    payload
                ).model_copy(update={"input": replay_projection.input_items})
                durable_full_resend_is_account_neutral = _http_bridge_payload_is_account_neutral_fresh_replay(
                    durable_full_resend_fresh_payload
                )
                if durable_lookup is not None:
                    try:
                        existing_attempt = await self._durable_bridge.lookup_recovery_attempt(
                            session_id=durable_lookup.session_id,
                            request_fingerprint=canonical_recovery_journal_fingerprint(),
                        )
                        if existing_attempt is not None and (
                            durable_lookup.state != HttpBridgeSessionState.ACTIVE
                            or not durable_lookup.lease_is_active(now=utcnow())
                        ):
                            raise ProxyResponseError(
                                502,
                                openai_error(
                                    "bridge_continuity_persistence_failed",
                                    "A prior HTTP response outcome is ambiguous; retry after its recovery "
                                    "state settles.",
                                ),
                            )
                    except ProxyResponseError:
                        raise
                    except Exception:
                        logger.warning("Failed to inspect HTTP bridge recovery attempt", exc_info=True)
                        raise ProxyResponseError(
                            502,
                            openai_error(
                                "bridge_continuity_persistence_failed",
                                "HTTP responses recovery state could not be claimed; retry the request.",
                            ),
                        )
        durable_anchor_trimmable = durable_full_resend_anchor_count is not None
        durable_model_transition_lookup = (
            durable_lookup
            if durable_lookup is not None and not _http_bridge_models_compatible(durable_lookup.model, payload.model)
            else None
        )
        durable_model_transition_requires_owner = durable_model_transition_lookup is not None and (
            payload.previous_response_id is not None
            or bridge_session_key.strength == "hard"
            or (
                bridge_session_key.affinity_kind == "prompt_cache"
                and _http_bridge_request_stage(
                    headers=headers,
                    payload=payload,
                    durable_lookup=durable_model_transition_lookup,
                )
                == "follow_up"
                and durable_model_transition_lookup.latest_turn_state is not None
            )
        )
        if durable_model_transition_lookup is not None:
            _log_http_bridge_event(
                "model_transition_isolated",
                bridge_session_key,
                account_id=durable_model_transition_lookup.account_id,
                model=payload.model,
                detail=f"previous_model={durable_model_transition_lookup.model}",
                cache_key_family=bridge_session_key.affinity_kind,
                model_class=_extract_model_class(payload.model) if payload.model else None,
                owner_check_applied=durable_model_transition_requires_owner,
            )
            if is_http_bridge_account_neutral_replay(
                kind=durable_model_transition_lookup.canonical_kind,
                key=durable_model_transition_lookup.canonical_key,
            ):
                replay_kind, replay_key = make_http_bridge_account_neutral_replay_key(uuid4().hex)
                bridge_session_key = _HTTPBridgeSessionKey(
                    replay_kind,
                    replay_key,
                    bridge_session_key.api_key_id,
                )
                force_local_recovery_creation = True
            durable_lookup = None
            dead_owner_anchor = False
        if durable_lookup is not None:
            bridge_session_key = _HTTPBridgeSessionKey(
                durable_lookup.canonical_kind,
                durable_lookup.canonical_key,
                bridge_session_key.api_key_id,
                synthesized_turn_state=(
                    bridge_session_key.synthesized_turn_state
                    and bridge_session_key.affinity_kind == durable_lookup.canonical_kind
                    and bridge_session_key.affinity_key == durable_lookup.canonical_key
                ),
            )
            if bridge_session_key != first_touch_circuit_key:
                # Continuity resolved through a turn-state, previous-response,
                # or session alias whose canonical key differs from the
                # incoming one: the poison row lives under the canonical key,
                # so the pre-planning load runs again for it before the
                # suppression checks below consult its quarantine.
                await self._ensure_http_bridge_retry_circuit_loaded_for_key(
                    bridge_session_key,
                    request_model=payload.model,
                )
            live_local_session_exists = await self._http_bridge_has_live_local_session(
                key=bridge_session_key,
                incoming_turn_state=incoming_turn_state_header,
                api_key=api_key,
                durable_lookup=durable_lookup,
            )
            forwards_to_active_owner = await self._http_bridge_can_forward_to_active_owner(durable_lookup)
            fresh_reattach_can_use_durable_anchor = (
                not live_local_session_exists
                and not forwards_to_active_owner
                and payload.previous_response_id is None
                and not payload.conversation
                and bridge_session_key.strength == "hard"
                and durable_lookup.latest_response_id is not None
                and (not payload_looks_like_full_resend or durable_anchor_trimmable)
            )
            anchor_planning_keys = {bridge_session_key}
            if (
                payload_looks_like_full_resend
                and not forwarded_request
                and bridge_session_key.affinity_kind == "turn_state_header"
                and incoming_turn_state_header is not None
                and incoming_turn_state_header.startswith("http_turn_")
                and not is_http_bridge_account_neutral_replay(
                    kind=bridge_session_key.affinity_kind, key=bridge_session_key.affinity_key
                )
            ):
                # Acquisition can resolve an absent local turn-state alias to
                # the thread/session fallback, even when durable lookup found
                # an older turn-state row. Honor that destination's fence
                # before injecting and trimming against the older anchor, but
                # only when acquisition would actually select the fallback.
                api_key_id = api_key.id if api_key is not None else None
                async with self._http_bridge_lock:
                    turn_state_alias_key = self._http_bridge_turn_state_index.get(
                        _http_bridge_turn_state_alias_key(incoming_turn_state_header, api_key_id)
                    )
                if turn_state_alias_key is None:
                    _, fallback_key = _turn_keys(headers, api_key, bridge_session_key, session_header_fallback_key)
                    if fallback_key is not None and fallback_key not in anchor_planning_keys:
                        await self._ensure_http_bridge_retry_circuit_loaded_for_key(
                            fallback_key, request_model=payload.model
                        )
                        anchor_planning_keys.add(fallback_key)
                elif turn_state_alias_key not in anchor_planning_keys and (
                    _http_bridge_session_key_quarantined(self, turn_state_alias_key)
                    or _http_bridge_session_key_has_unretained_poison(self, turn_state_alias_key)
                ):
                    anchor_planning_keys.add(turn_state_alias_key)
            fresh_reattach_anchor_quarantined = payload_looks_like_full_resend and any(
                _http_bridge_session_key_quarantined(self, key)
                or _http_bridge_session_key_has_unretained_poison(self, key)
                for key in anchor_planning_keys
            )
            fresh_reattach_anchor_tombstoned = False
            if payload_looks_like_full_resend and not fresh_reattach_anchor_quarantined:
                # A transitional abandonment tombstone fences the stored
                # anchor the same way a quarantine does: a crash between a
                # poison settle and its registration leaves the old
                # poisoned anchor stored behind a zero-count tombstone that
                # arms no quarantine, and injecting it here would defeat
                # the crash-safe settle-to-registration transition.
                async with self._http_bridge_retry_circuit_lock:
                    fresh_reattach_anchor_tombstoned = any(
                        (state := self._http_bridge_retry_circuits.get(key)) is not None
                        and state.last_detail == _HTTP_BRIDGE_RETRY_CIRCUIT_ANCHOR_ABANDONED_DETAIL
                        for key in anchor_planning_keys
                    )
            durable_full_resend_matched_proof = (
                durable_full_resend_proof
                if durable_full_resend_proof is not None and durable_full_resend_proof.matches(payload, durable_lookup)
                else None
            )
            replay_safety_input_items = payload.replay_safety_input()
            same_owner_quarantined_full_history = (
                durable_anchor_trimmable
                and durable_full_resend_anchor_count is not None
                and isinstance(replay_safety_input_items, list)
                and responses_untrimmed_suffix_has_same_owner_full_history_context(
                    cast(list[JsonValue], replay_safety_input_items),
                    stored_count=durable_full_resend_anchor_count,
                    pending_tool_calls=durable_lookup.latest_pending_tool_calls,
                )
            )
            if (
                payload_looks_like_full_resend
                and payload.previous_response_id is None
                and not payload.conversation
                and not durable_full_resend_has_safe_fresh_context
                and durable_full_resend_matched_proof is None
                and not same_owner_quarantined_full_history
                and durable_lookup.latest_response_id is not None
                and (fresh_reattach_anchor_quarantined or fresh_reattach_anchor_tombstoned)
            ):
                # A cumulative payload that omits both the prior output and
                # the exact pending-tool manifest cannot replace the dead
                # anchor with a context-free fresh turn. Keep the request
                # fail-closed so the client can resend the actual history.
                _log_http_bridge_event(
                    "previous_response_poisoned_anchor_fail_fast",
                    bridge_session_key,
                    account_id=durable_lookup.account_id,
                    model=payload.model,
                    detail="outcome=incomplete_full_resend_fail_closed",
                    cache_key_family=bridge_session_key.affinity_kind,
                    model_class=_extract_model_class(payload.model) if payload.model else None,
                    owner_check_applied=True,
                )
                raise ProxyResponseError(
                    404,
                    openai_error(
                        "bridge_previous_response_not_found",
                        "The reattached anchor for this session was proven dead; resend the full conversation.",
                    ),
                )
            if (
                payload_looks_like_full_resend
                and (
                    durable_full_resend_has_safe_fresh_context
                    or durable_full_resend_matched_proof is not None
                    or same_owner_quarantined_full_history
                )
                and (fresh_reattach_anchor_quarantined or fresh_reattach_anchor_tombstoned)
            ):
                # The previous attach on this key proved silent/wedged
                # (#1534). The client's own payload already carries the full
                # conversation, so send it unanchored on the fresh path instead
                # of rebuilding the same reattach. An incomplete cumulative
                # payload must keep the anchor and fail closed below: removing
                # it would submit a request that cannot carry the context it
                # depends on. Delta-only payloads keep the anchor: it is their
                # only way to convey prior context (same boundary as the fenced
                # anchor clear).
                # Evaluated independently of the fresh-reattach eligibility
                # above: even when that gate is already false (for example a
                # conversation-scoped payload, a live alias session, or an
                # active-owner forward that later falls back to a local
                # rebind), the suppression must still reach the session
                # hydration, session-level injection, and recovery injection
                # paths below.
                fresh_reattach_can_use_durable_anchor = False
                fresh_reattach_anchor_suppressed_quarantined = True
                if durable_full_resend_matched_proof is not None:
                    durable_full_resend_fresh_bridge_proof = durable_full_resend_matched_proof
                elif not durable_full_resend_has_safe_fresh_context and same_owner_quarantined_full_history:
                    same_owner_quarantined_resend_requires_bridge_owner = True
                _log_http_bridge_event(
                    "fresh_reattach_anchor_skipped_quarantined",
                    bridge_session_key,
                    account_id=durable_lookup.account_id,
                    model=payload.model,
                    detail=f"response_id={durable_lookup.latest_response_id}",
                    cache_key_family=bridge_session_key.affinity_kind,
                    model_class=_extract_model_class(payload.model) if payload.model else None,
                )
            if (
                fresh_reattach_can_use_durable_anchor
                and payload_looks_like_full_resend
                and durable_full_resend_proof is not None
            ):
                if durable_full_resend_proof is not None and durable_full_resend_proof.matches(payload, durable_lookup):
                    durable_full_resend_fresh_bridge_proof = durable_full_resend_proof
                    # The client already supplied a proved complete fresh
                    # request. Adding a durable anchor here can strand it on
                    # the new WebSocket.
                    _log_http_bridge_event(
                        "fresh_reattach_full_resend_preserved",
                        bridge_session_key,
                        account_id=durable_lookup.account_id,
                        model=payload.model,
                        detail="outcome=client_unanchored_full_resend",
                        cache_key_family=bridge_session_key.affinity_kind,
                        model_class=_extract_model_class(payload.model) if payload.model else None,
                    )
                else:
                    effective_payload = payload.model_copy(
                        update={"previous_response_id": durable_lookup.latest_response_id}
                    )
                    proxy_injected_previous_response_id = True
                    _fresh_request_state, fresh_upstream_request_text = prepare_bridge_request(
                        _http_bridge_payload_without_previous_response_id(payload)
                    )
                    del _fresh_request_state
                    _log_http_bridge_event(
                        "fresh_reattach_anchor_injected",
                        bridge_session_key,
                        account_id=None,
                        model=payload.model,
                        detail=f"response_id={durable_lookup.latest_response_id}",
                        cache_key_family=bridge_session_key.affinity_kind,
                        model_class=_extract_model_class(payload.model) if payload.model else None,
                    )
            elif fresh_reattach_can_use_durable_anchor:
                effective_payload = payload.model_copy(
                    update={"previous_response_id": durable_lookup.latest_response_id}
                )
                proxy_injected_previous_response_id = True
                _fresh_request_state, fresh_upstream_request_text = prepare_bridge_request(
                    _http_bridge_payload_without_previous_response_id(payload)
                )
                del _fresh_request_state
                _log_http_bridge_event(
                    "fresh_reattach_anchor_injected",
                    bridge_session_key,
                    account_id=None,
                    model=payload.model,
                    detail=f"response_id={durable_lookup.latest_response_id}",
                    cache_key_family=bridge_session_key.affinity_kind,
                    model_class=_extract_model_class(payload.model) if payload.model else None,
                )
        account_neutral_recovery = is_http_bridge_account_neutral_replay(
            kind=bridge_session_key.affinity_kind,
            key=bridge_session_key.affinity_key,
        )
        if account_neutral_recovery:
            affinity = _AffinityPolicy()
            incoming_turn_state_header = None
            session_header_fallback_key = None
            durable_session_header_alias = None
        owner_bound_full_resend_ignores_broad_session = (
            not forwarded_request
            and durable_full_resend_fresh_bridge_proof is not None
            and durable_full_resend_fresh_bridge_proof.matches(payload, durable_lookup)
            and affinity.codex_session_source == "session_header"
        )
        if owner_bound_full_resend_ignores_broad_session:
            # The durable owner remains required through request_state below.
            # Remove only the broad client alias that can resolve a stale raw
            # compatibility row; keep CODEX_SESSION semantics so the new
            # bridge can anchor later incremental turns to its fresh response.
            affinity = _AffinityPolicy(kind=StickySessionKind.CODEX_SESSION)
            incoming_session_header = None
            session_header_fallback_key = None
            durable_session_header_alias = None
            _log_http_bridge_event(
                "fresh_reattach_broad_session_owner_ignored",
                bridge_session_key,
                account_id=durable_lookup.account_id if durable_lookup is not None else None,
                model=payload.model,
                detail=(f"stored_items={durable_full_resend_fresh_bridge_proof.stored_input_item_count}"),
                cache_key_family=bridge_session_key.affinity_kind,
                model_class=_extract_model_class(payload.model) if payload.model else None,
                owner_check_applied=True,
            )
        if effective_payload.previous_response_id is not None and isinstance(effective_payload.input, list):
            previous_response_input_items = cast(list[JsonValue], effective_payload.input)
            trimmed_input_items = _trim_http_bridge_previous_response_input_items(previous_response_input_items)
            if trimmed_input_items != previous_response_input_items:
                previous_response_trimmed_input_count = len(previous_response_input_items)
                previous_response_trimmed_input_fingerprint = _fingerprint_input_items(previous_response_input_items)
                effective_payload = effective_payload.model_copy(update={"input": trimmed_input_items})
        request_state, text_data = prepare_bridge_request(effective_payload)
        if proxy_injected_previous_response_id and request_state.previous_response_id is not None:
            # Capture denial provenance before owner lookups below can suspend
            # while a detached predecessor rejects the same durable anchor.
            _bind_http_bridge_proxy_injected_anchor(
                self,
                request_state,
                response_id=request_state.previous_response_id,
                fence_request_id=request_id,
            )
        request_state.enforce_openai_sdk_contract = enforce_openai_sdk_contract
        request_state.affinity_policy = affinity
        request_state.affinity_observation = AffinityObservation.retaining_source(
            inbound_affinity_observation.source, affinity
        )
        _apply_http_bridge_downstream_turn_state(
            request_state,
            downstream_turn_state=downstream_turn_state,
            incoming_turn_state_header=incoming_turn_state_header,
        )
        request_state.downstream_turn_state_synthesized = downstream_turn_state_synthesized
        if previous_response_trimmed_input_count is not None:
            request_state.input_item_count = previous_response_trimmed_input_count
            request_state.input_full_fingerprint = previous_response_trimmed_input_fingerprint
            trimmed_to = (
                len(cast(list[JsonValue], effective_payload.input))
                if isinstance(effective_payload.input, list)
                else None
            )
            if trimmed_to != previous_response_trimmed_input_count:
                # Stripping replayed tool-search ids keeps the item count; only a
                # real prefix trim is worth an operator-visible log line.
                logger.info(
                    "http_bridge_previous_response_input_trimmed request_id=%s original_items=%s trimmed_to=%s "
                    "previous_response_id=%s",
                    request_state.request_id,
                    previous_response_trimmed_input_count,
                    trimmed_to,
                    effective_payload.previous_response_id,
                )
        request_state.transport = _REQUEST_TRANSPORT_HTTP
        if (
            bool(
                getattr(
                    _service_get_settings(),
                    "http_responses_session_bridge_complete_transcript_recovery_enabled",
                    False,
                )
            )
            and durable_lookup is not None
            and durable_lookup.latest_response_id is not None
            and request_state.previous_response_id is None
            and (request_state.hard_continuity_anchor or bridge_session_key.strength == "hard")
            and isinstance(effective_payload.input, list)
            and effective_payload.input
        ):
            # A hard Codex request may carry a complete local history without
            # previous_response_id. Preserve the durable predecessor even when
            # the stored full-input fingerprint no longer matches (for
            # example, after client compaction); the gated transcript recovery
            # path proves and sanitizes the replay before dispatching it.
            # The recovery trigger reads ``complete_transcript_recovery_anchor``
            # and ``session.key.strength``; do NOT set
            # ``hard_continuity_anchor`` here because that flag also suppresses
            # account-model failover for unanchored hard requests, which must
            # keep its ordinary behaviour outside the gated recovery path.
            request_state.complete_transcript_recovery_anchor = durable_lookup.latest_response_id
            _log_http_bridge_event(
                "complete_transcript_root_recovery_armed",
                bridge_session_key,
                account_id=durable_lookup.account_id,
                model=effective_payload.model,
                detail=f"response_id={durable_lookup.latest_response_id}",
                cache_key_family=bridge_session_key.affinity_kind,
                model_class=_extract_model_class(effective_payload.model) if effective_payload.model else None,
                owner_check_applied=True,
            )
        request_state.request_stage = _http_bridge_request_stage(
            headers=headers,
            payload=effective_payload,
            durable_lookup=durable_lookup,
        )
        continuity_preferred_account_id = (
            durable_lookup.account_id
            if (
                durable_lookup is not None
                and (
                    request_state.previous_response_id is not None
                    or bridge_session_key.strength == "hard"
                    or (
                        bridge_session_key.affinity_kind == "prompt_cache"
                        and request_state.request_stage == "follow_up"
                        and durable_lookup.latest_turn_state is not None
                    )
                )
            )
            else request_state.preferred_account_id
        )
        durable_full_resend_requires_bridge_owner = (
            durable_full_resend_proof is not None or same_owner_quarantined_resend_requires_bridge_owner
        ) and durable_full_resend_is_account_neutral is not True
        request_state.durable_owner_bound_full_resend = durable_full_resend_requires_bridge_owner
        durable_proof_owner_account_id = (
            durable_full_resend_proof.owner_account_id
            if durable_full_resend_requires_bridge_owner and durable_full_resend_proof is not None
            else durable_lookup.account_id
            if durable_full_resend_requires_bridge_owner and durable_lookup is not None
            else None
        )
        if (
            continuity_preferred_account_id is None
            and durable_model_transition_lookup is not None
            and durable_model_transition_requires_owner
        ):
            continuity_preferred_account_id = durable_model_transition_lookup.account_id
        request_state.preferred_account_id = resolve_required_account_id(
            ("durable proof", durable_proof_owner_account_id),
            ("durable bridge", continuity_preferred_account_id),
        )
        local_previous_response_owner: str | None = None
        indexed_previous_response_owner: str | None = None
        if request_state.previous_response_id is not None:
            local_previous_response_owner = await self._http_bridge_local_owner_account_id(
                key=bridge_session_key,
                incoming_turn_state=incoming_turn_state_header,
                previous_response_id=request_state.previous_response_id,
                api_key=api_key,
                durable_lookup=durable_lookup,
            )
            indexed_previous_response_owner = await self._resolve_websocket_previous_response_owner(
                previous_response_id=request_state.previous_response_id,
                api_key=api_key,
                session_id=request_state.session_id,
                surface="http_bridge",
            )
            try:
                request_state.preferred_account_id = resolve_required_account_id(
                    ("durable bridge", request_state.preferred_account_id),
                    ("live bridge", local_previous_response_owner),
                    ("previous-response index", indexed_previous_response_owner),
                )
            except ProxyResponseError:
                # The request-log owner cache is intentionally only a fast
                # path. If it conflicts with a durable anchor, re-read the
                # authoritative request-log row once before failing closed;
                # this repairs stale in-process pins without adding a DB read
                # to the normal continuation path.
                if durable_lookup is None or indexed_previous_response_owner is None:
                    raise
                indexed_previous_response_owner = await self._resolve_websocket_previous_response_owner(
                    previous_response_id=request_state.previous_response_id,
                    api_key=api_key,
                    session_id=request_state.session_id,
                    surface="http_bridge",
                    force_request_log_lookup=True,
                )
                request_state.preferred_account_id = resolve_required_account_id(
                    ("durable bridge", request_state.preferred_account_id),
                    ("live bridge", local_previous_response_owner),
                    ("previous-response index", indexed_previous_response_owner),
                )
            continuity_preferred_account_id = request_state.preferred_account_id
        durable_lookup_requires_owner = durable_lookup is not None and (
            request_state.previous_response_id is not None
            or bridge_session_key.strength == "hard"
            or (
                bridge_session_key.affinity_kind == "prompt_cache"
                and request_state.request_stage == "follow_up"
                and durable_lookup.latest_turn_state is not None
            )
        )
        # A retired owner is not a missing one. Failing closed is right when a
        # row should name an account and does not — that is lost state. But a
        # retirement marker is positive proof that the owner was deliberately
        # abandoned because it could not come back, so the correct response is
        # to pick a fresh owner, exactly as the sticky selector does when it
        # sees its own tombstone. Without this exemption, retiring an owner
        # would convert one 502 into a different 502.
        durable_owner_missing = (
            durable_lookup is not None
            and durable_lookup_requires_owner
            and durable_lookup.account_id is None
            and not durable_lookup.continuity_abandoned
        )
        model_transition_owner_missing = (
            durable_model_transition_lookup is not None
            and durable_model_transition_requires_owner
            and durable_model_transition_lookup.account_id is None
            and not durable_model_transition_lookup.continuity_abandoned
        )
        owner_miss_continuation = request_state.previous_response_id is not None
        if (
            request_state.previous_response_id is None
            and raw_incoming_turn_state_header is not None
            and raw_incoming_turn_state_header != synthesized_turn_state
            and _is_synthesized_turn_state(raw_incoming_turn_state_header)
        ):
            # The API may have resolved a live alias absent from durable lookup.
            # Direct service callers must resolve that same registered owner.
            turn_state_owner_account_id = payload._codex_lb_turn_state_owner_account_id
            payload_is_account_neutral = _http_bridge_payload_is_account_neutral_fresh_replay(payload)
            if not payload._codex_lb_turn_state_owner_lookup_completed and request_state.preferred_account_id is None:
                if not forwarded_request and payload_is_account_neutral:
                    # Non-forwarded requests already queried the durable turn-state
                    # alias in ``_resolve_http_bridge_durable_targets``. Check the
                    # live in-memory alias index without issuing a second DB read.
                    api_key_id = api_key.id if api_key is not None else None
                    async with self._http_bridge_lock:
                        live_key = self._http_bridge_turn_state_index.get((raw_incoming_turn_state_header, api_key_id))
                        live_session = self._http_bridge_sessions.get(live_key) if live_key is not None else None
                        live_account = getattr(live_session, "account", None)
                        live_account_id = getattr(live_account, "id", None)
                        if isinstance(live_account_id, str) and live_account_id.strip():
                            turn_state_owner_account_id = live_account_id
                else:
                    turn_state_owner_account_id = await self._resolve_compact_turn_state_owner(
                        turn_state=raw_incoming_turn_state_header,
                        api_key=api_key,
                        fail_on_missing=payload._codex_lb_turn_state_owner_required,
                        allow_retired_owner_recovery=True,
                    )
            request_state.preferred_account_id = resolve_required_account_id(
                ("bridge", request_state.preferred_account_id),
                ("registered turn state", turn_state_owner_account_id),
            )
            # Echoed placeholders can precede any upstream dispatch. A
            # complete account-neutral body needs no missing owner recovered.
            owner_miss_continuation = rewritten_file_account_id is None and not payload_is_account_neutral
        required_continuity_owner_missing = (
            (owner_miss_continuation and request_state.preferred_account_id is None)
            or durable_owner_missing
            or model_transition_owner_missing
        )
        # Existing bridge/response ownership and file ownership are equally
        # hard. Merge them before transport creation; source ordering must not
        # turn a conflict into an implicit account switch.
        request_state.preferred_account_id = resolve_required_account_id(
            ("previous response or bridge", request_state.preferred_account_id),
            ("input file", rewritten_file_account_id),
        )
        preferred_account_has_continuity_provenance = (
            continuity_preferred_account_id is not None
            and request_state.preferred_account_id == continuity_preferred_account_id
        )
        file_required_preferred_account = rewritten_file_account_id is not None
        owner_miss_fallback_account_id: str | None = None
        if (
            required_continuity_owner_missing
            and owner_miss_continuation
            and request_state.preferred_account_id is None
            and rewritten_file_account_id is None
            and not durable_owner_missing
            and not model_transition_owner_missing
            and (
                not _turn_state_header_present(headers)
                or (
                    raw_incoming_turn_state_header is not None
                    and _is_synthesized_turn_state(raw_incoming_turn_state_header)
                )
            )
        ):
            selection_account_ids = (
                api_key.assigned_account_ids
                if api_key is not None and api_key.account_assignment_scope_enabled
                else None
            )
            try:
                selection_candidates = await self._load_balancer.list_continuity_owner_candidates(
                    account_ids=selection_account_ids,
                )
            except Exception:
                logger.exception(
                    "Failed to list HTTP bridge owner-miss candidates request_id=%s",
                    request_id,
                )
                selection_candidates = ()
            if len(selection_candidates) == 1:
                owner_miss_fallback_account_id = selection_candidates[0].id
                request_state.preferred_account_id = owner_miss_fallback_account_id
                required_continuity_owner_missing = False
        if proxy_injected_previous_response_id:
            request_state.proxy_injected_previous_response_id = True
            request_state.proxy_injected_anchor_had_full_resend_payload = payload_looks_like_full_resend
            request_state.fresh_upstream_request_text = fresh_upstream_request_text or text_data
            # Durable-anchor injection runs when the incoming payload is
            # *not* a full resend, or when a full resend failed the sealed
            # owner-bound proof (missing owner metadata or fingerprint), so
            # the captured unanchored text cannot be assumed to carry the
            # complete conversational context the anchor was pointing at.
            # Only the trim branch below (which verifies the stored prefix
            # fingerprint) is allowed to flip this flag to ``True``.
            request_state.fresh_upstream_request_is_retry_safe = False
        elif (
            effective_payload.previous_response_id is not None
            and payload_looks_like_full_resend
            and durable_full_resend_anchor_count is not None
            and durable_full_resend_has_safe_fresh_context
        ):
            # A client-provided full resend carries the same proof as a
            # proxy-injected anchor: the stored prefix matches and the fresh
            # suffix retains the prior output/tool context. Capture the
            # verified anchor-free body so a retry can use it without sending
            # previous_response_id again.
            client_full_resend_payload = _http_bridge_payload_without_previous_response_id(untrimmed_effective_payload)
            _fresh_state, client_full_resend_fresh_upstream_request_text = prepare_bridge_request(
                client_full_resend_payload
            )
            del _fresh_state
            request_state.fresh_upstream_request_text = client_full_resend_fresh_upstream_request_text
            request_state.fresh_upstream_request_is_retry_safe = True
        settings = _service_get_settings()
        request_deadline = request_state.started_at + _http_bridge_request_budget_seconds(settings)
        session_creation_headers = (
            without_http_bridge_session_affinity_headers(headers)
            if account_neutral_recovery or owner_bound_full_resend_ignores_broad_session
            else dict(headers)
        )
        fresh_replay_excluded_account_ids: set[str] = set()
        model_transition_owner_conflict_fork_attempted = False
        unanchored_fork_spill_attempted = False
        owner_retirement_attempted = False
        verified_stale_anchor_generation_captured = False
        verified_stale_anchor_circuit_key: _HTTPBridgeSessionKey | None = None
        verified_stale_anchor_generation: tuple[int, float, int, float, int, float, float] | None = None
        verified_stale_anchor_quarantine_generation: int | None = None
        verified_stale_anchor_quarantine_local_failure_fence: int | None = None

        def raw_fallback_requires_bridge_owner() -> bool:
            # Raw HTTP retries the original payload, even when only a projection
            # of it would be safe on another account.
            return (
                payload.previous_response_id is None
                and durable_full_resend_proof is not None
                and not _http_bridge_payload_is_account_neutral_fresh_replay(payload)
            )

        def durable_full_resend_retains_required_context() -> bool:
            nonlocal durable_full_resend_retains_required_context_cache
            nonlocal durable_full_resend_context_rejection

            if durable_full_resend_anchor_count is None or durable_full_resend_anchor_fingerprint is None:
                # Either no durable row was supplied, or classification already
                # cleared the anchor fields and named its own reason.
                durable_full_resend_context_rejection = durable_full_resend_anchor_reason or "no_durable_lookup"
                return False
            if not isinstance(payload.input, list):
                durable_full_resend_context_rejection = "input_not_itemized"
                return False
            if durable_full_resend_raw_response_owned_rejection:
                durable_full_resend_context_rejection = "account_scoped_input"
                return False
            if durable_full_resend_retains_required_context_cache is None:
                eligibility_projection = project_responses_input_for_account_neutral_fresh_replay(
                    cast(list[JsonValue], payload.input),
                    stored_count=durable_full_resend_anchor_count,
                    strip_encrypted_client_tool_calls=True,
                    preserve_developer_message_ids=True,
                    hoisted_instruction_positions=payload._codex_lb_hoisted_instruction_positions,
                )
                if eligibility_projection is None or durable_lookup is None:
                    # A body the projection cannot rebuild carries state that
                    # is not ours to move; a missing lookup is the pinned-owner
                    # case. They are different fixes, so keep them distinct.
                    durable_full_resend_context_rejection = (
                        "account_scoped_input" if durable_lookup is not None else "no_durable_lookup"
                    )
                    return False
                durable_full_resend_retains_required_context_cache = replay_projection_retains_required_context(
                    eligibility_projection,
                    durable_lookup,
                )
            if not durable_full_resend_retains_required_context_cache:
                durable_full_resend_context_rejection = "missing_prior_output"
                return False
            return True

        def classify_account_neutral_replay_rejection() -> _AccountNeutralReplayRejection | None:
            """Return why this turn cannot move accounts, or None when it can.

            Evaluation order matches the conjunction this replaces, so the
            reported reason is the first proof that refused.
            """
            nonlocal durable_full_resend_fresh_payload
            nonlocal durable_full_resend_is_account_neutral

            if rewritten_file_account_id is not None:
                return "file_bound"
            if not durable_full_resend_retains_required_context():
                return durable_full_resend_context_rejection or "no_durable_lookup"
            if durable_full_resend_fresh_payload is None:
                if not isinstance(payload.input, list) or durable_full_resend_anchor_count is None:
                    # Unreachable while the proof above holds; kept explicit so
                    # a future caller cannot turn it into an AssertionError.
                    return "no_durable_lookup"
                replay_projection = project_responses_input_for_account_neutral_fresh_replay(
                    cast(list[JsonValue], payload.input),
                    stored_count=durable_full_resend_anchor_count,
                    strip_encrypted_client_tool_calls=True,
                )
                if replay_projection is None:
                    return "account_scoped_input"
                durable_full_resend_fresh_payload = _http_bridge_payload_without_previous_response_id(
                    payload
                ).model_copy(update={"input": replay_projection.input_items})
            if durable_full_resend_is_account_neutral is None:
                durable_full_resend_is_account_neutral = _http_bridge_payload_is_account_neutral_fresh_replay(
                    durable_full_resend_fresh_payload
                )
            return None if durable_full_resend_is_account_neutral else "account_scoped_input"

        def durable_full_resend_allows_account_neutral_replay() -> bool:
            return classify_account_neutral_replay_rejection() is None

        def record_account_neutral_replay_rejection(
            rejection: _AccountNeutralReplayRejection,
        ) -> None:
            _record_continuity_replay_rejected(surface="http_bridge", reason=rejection)
            _log_http_bridge_event(
                "owner_unavailable_replay_rejected",
                bridge_session_key,
                account_id=request_state.preferred_account_id,
                model=payload.model,
                detail=f"reason={rejection}",
                cache_key_family=bridge_session_key.affinity_kind,
                model_class=_extract_model_class(payload.model) if payload.model else None,
                owner_check_applied=True,
            )

        def apply_client_history_checkpoint(state: _WebSocketRequestState) -> None:
            nonlocal projected_client_history_checkpoint

            if isinstance(payload.input, list) and payload.input:
                client_items = cast(list[JsonValue], payload.input)
                state.input_item_count = len(client_items)
                state.input_full_fingerprint = _fingerprint_input_items(client_items)
                projected_client_history_checkpoint = True

        def switch_model_transition_to_account_neutral_fork(exc: ProxyResponseError) -> bool:
            nonlocal account_neutral_recovery
            nonlocal affinity
            nonlocal bridge_session_key
            nonlocal downstream_turn_state
            nonlocal force_local_recovery_creation
            nonlocal incoming_turn_state_header
            nonlocal model_transition_owner_conflict_fork_attempted
            nonlocal preferred_account_has_continuity_provenance
            nonlocal request_state
            nonlocal session_creation_headers
            nonlocal session_header_fallback_key

            error_code, _error_message = _proxy_error_code_message(exc)
            if (
                durable_model_transition_lookup is None
                or error_code != "continuity_owner_conflict"
                or model_transition_owner_conflict_fork_attempted
                or forwarded_request
                or durable_full_resend_requires_bridge_owner
                or not _http_bridge_payload_is_account_neutral_fresh_replay(effective_payload)
                or request_state.previous_response_id is not None
                or rewritten_file_account_id is not None
            ):
                return False
            reused_parent_turn_state = (
                incoming_turn_state_header is not None and downstream_turn_state == incoming_turn_state_header
            )
            failed_owner_id = request_state.preferred_account_id
            _log_http_bridge_event(
                "model_transition_owner_conflict_fork",
                bridge_session_key,
                account_id=failed_owner_id,
                model=effective_payload.model,
                detail="outcome=retry_without_previous_model_owner",
                cache_key_family=bridge_session_key.affinity_kind,
                model_class=_extract_model_class(effective_payload.model) if effective_payload.model else None,
                owner_check_applied=True,
            )
            if failed_owner_id is not None:
                fresh_replay_excluded_account_ids.add(failed_owner_id)
            session_creation_headers = without_http_bridge_session_affinity_headers(session_creation_headers)
            incoming_turn_state_header = None
            session_header_fallback_key = None
            affinity = _AffinityPolicy()
            replay_kind, replay_key = make_http_bridge_account_neutral_replay_key(uuid4().hex)
            bridge_session_key = _HTTPBridgeSessionKey(
                replay_kind,
                replay_key,
                bridge_session_key.api_key_id,
                strength="hard",
            )
            account_neutral_recovery = True
            force_local_recovery_creation = True
            model_transition_owner_conflict_fork_attempted = True
            request_state.affinity_policy = affinity
            request_state.hard_continuity_anchor = False
            request_state.preferred_account_id = None
            request_state.excluded_account_ids.update(fresh_replay_excluded_account_ids)
            preferred_account_has_continuity_provenance = False
            if reused_parent_turn_state:
                request_state.session_id = None
                downstream_turn_state = None
            return True

        async def retire_unavailable_continuity_owner(exc: ProxyResponseError) -> bool:
            """Retire an owner that cannot return in time, so this turn can rebind.

            The scheduled sweep frees a thread six hours after its last turn.
            That is right for a dormant thread but not for the one a user is
            waiting on, so ask the narrower question here: can this owner come
            back before this request's own budget runs out? ``reset_at``
            answers it for a rate or quota limit; paused, re-auth-blocked and
            deactivated owners carry no horizon, so the answer is always no.

            Only for an anchor the proxy injected. A client that supplied its
            own ``previous_response_id`` named upstream state that lived on
            this account, and dropping it here would silently change what the
            client asked for.
            """
            nonlocal durable_lookup
            nonlocal effective_payload
            nonlocal owner_retirement_attempted
            nonlocal preferred_account_has_continuity_provenance
            nonlocal proxy_injected_previous_response_id
            nonlocal request_state
            nonlocal text_data

            if owner_retirement_attempted:
                return False
            # A policy-excluded owner is retired on the same terms: the
            # repository only writes when the owner itself is unavailable and
            # cannot return in time, so a healthy excluded owner stays put.
            if not (
                _http_bridge_is_previous_response_owner_unavailable(exc)
                or _http_bridge_is_continuity_owner_policy_conflict(exc)
            ):
                return False
            if payload.previous_response_id is not None or rewritten_file_account_id is not None:
                return False
            if durable_full_resend_requires_bridge_owner:
                # This unanchored body is authorized only for its durable
                # owner. Account-neutral recovery has its own projection
                # and eligibility check; retirement cannot bypass them.
                return False
            retiring_account_id = request_state.preferred_account_id
            if durable_lookup is None or retiring_account_id is None:
                # Nothing durable to retire: the owner came from the
                # request-log index or the in-process registry, which is the
                # ``no_durable_lookup`` shape tracked separately.
                return False
            if durable_lookup.account_id != retiring_account_id:
                return False
            # A raw response-owned-output refusal is authoritative: the body
            # must not be rebuilt and retried on another account, so the
            # owner-retirement rebind is closed to it too.
            if durable_full_resend_raw_response_owned_rejection:
                return False
            # Releasing the owner also releases its conversation anchor. Only a
            # context-preserving client resend can stand alone on its replacement.
            if not durable_full_resend_allows_account_neutral_replay():
                return False
            assert durable_full_resend_fresh_payload is not None
            owner_retirement_attempted = True
            retired = await self._durable_bridge.retire_continuity_owner_if_unavailable(
                session_id=durable_lookup.session_id,
                expected_account_id=retiring_account_id,
                # ``request_deadline`` is monotonic and ``reset_at`` is wall
                # clock, so project the remaining budget onto the epoch the
                # account row uses rather than comparing the two directly.
                recovery_deadline_epoch=int(
                    clock.time() + max(0.0, request_deadline - clock.monotonic()),
                ),
            )
            if not retired:
                return False
            _log_http_bridge_event(
                "owner_retired_on_request",
                bridge_session_key,
                account_id=retiring_account_id,
                model=payload.model,
                detail="outcome=rebind_without_anchor",
                cache_key_family=bridge_session_key.affinity_kind,
                model_class=_extract_model_class(payload.model) if payload.model else None,
                owner_check_applied=True,
            )
            effective_payload = durable_full_resend_fresh_payload
            proxy_injected_previous_response_id = False
            request_state, text_data = prepare_bridge_request(effective_payload)
            apply_client_history_checkpoint(request_state)
            request_state.enforce_openai_sdk_contract = enforce_openai_sdk_contract
            request_state.affinity_policy = affinity
            request_state.transport = _REQUEST_TRANSPORT_HTTP
            request_state.preferred_account_id = None
            if downstream_turn_state is not None:
                request_state.session_id = _normalize_session_id(downstream_turn_state)
            preferred_account_has_continuity_provenance = False
            durable_lookup = None
            return True

        async def retire_dead_client_anchor(exc: ProxyResponseError) -> ProxyResponseError | None:
            """Retire a dead client anchor when the request lacks a verified owner-bound resend."""
            nonlocal owner_retirement_attempted

            if owner_retirement_attempted:
                return None
            if not _http_bridge_is_previous_response_owner_unavailable(exc):
                return None
            client_anchor = payload.previous_response_id
            if client_anchor is None or rewritten_file_account_id is not None:
                return None
            retiring_account_id = request_state.preferred_account_id
            anchor_lookup = durable_lookup or durable_model_transition_lookup
            if anchor_lookup is None or retiring_account_id is None:
                return None
            if anchor_lookup.account_id != retiring_account_id:
                return None
            if classify_account_neutral_replay_rejection() == "account_scoped_input":
                # This verified resend can only continue on its original owner.
                # Keep the anchor usable when that account becomes available.
                return None
            owner_retirement_attempted = True
            # Same horizon rule as the proxy-injected path: an owner returning
            # inside this request's budget is worth waiting for, and rejecting
            # its anchor would throw away recoverable continuity.
            if not await self._durable_bridge.retire_continuity_owner_if_unavailable(
                session_id=anchor_lookup.session_id,
                expected_account_id=retiring_account_id,
                recovery_deadline_epoch=int(
                    clock.time() + max(0.0, request_deadline - clock.monotonic()),
                ),
            ):
                return None
            _log_http_bridge_event(
                "dead_anchor_owner_retired",
                bridge_session_key,
                account_id=retiring_account_id,
                model=payload.model,
                detail="outcome=report_bridge_previous_response_not_found",
                cache_key_family=bridge_session_key.affinity_kind,
                model_class=_extract_model_class(payload.model) if payload.model else None,
                owner_check_applied=True,
            )
            return _DeadClientAnchorError()

        def owner_unavailable_allows_account_neutral_replay(exc: ProxyResponseError) -> bool:
            if not _http_bridge_is_previous_response_owner_unavailable(exc):
                return False
            rejection = classify_account_neutral_replay_rejection()
            if rejection is None:
                return True
            record_account_neutral_replay_rejection(rejection)
            anchor_lookup = durable_lookup or durable_model_transition_lookup
            if (
                rejection == "account_scoped_input"
                and anchor_lookup is not None
                and anchor_lookup.account_id is not None
                and anchor_lookup.account_id == request_state.preferred_account_id
            ):
                exc.payload["error"]["message"] = (
                    "The previous response owner is unavailable and this turn cannot be moved. "
                    "Wait for the owner to become available (for example, after a quota reset), "
                    "or start a new thread by forking the conversation."
                )
            return False

        def switch_to_account_neutral_replay(
            *,
            event: str = "owner_unavailable_fresh_resend",
            detail: str = "outcome=projected_plaintext_full_resend_without_anchor",
            preserve_operation: bool = False,
        ) -> None:
            nonlocal account_neutral_recovery
            nonlocal affinity
            nonlocal bridge_session_key
            nonlocal dead_owner_anchor
            nonlocal dead_owner_process_epoch_mismatch
            nonlocal durable_full_resend_anchor_count
            nonlocal durable_full_resend_anchor_fingerprint
            nonlocal durable_full_resend_anchor_reason
            nonlocal durable_full_resend_context_rejection
            nonlocal durable_full_resend_fresh_payload
            nonlocal durable_full_resend_is_account_neutral
            nonlocal durable_lookup
            nonlocal effective_payload
            nonlocal file_required_preferred_account
            nonlocal force_local_recovery_creation
            nonlocal client_full_resend_fresh_upstream_request_text
            nonlocal fresh_upstream_request_text
            nonlocal incoming_turn_state_header
            nonlocal previous_response_trimmed_input_count
            nonlocal previous_response_trimmed_input_fingerprint
            nonlocal proxy_injected_previous_response_id
            nonlocal request_state
            nonlocal session_creation_headers
            nonlocal session_header_fallback_key
            nonlocal text_data
            nonlocal untrimmed_effective_payload

            preserve_operation_identity = preserve_operation
            prior_operation_id = request_state.operation_id if preserve_operation_identity else None
            prior_operation_fingerprint = request_state.operation_fingerprint if preserve_operation_identity else None
            prior_operation_parent_response_id = (
                request_state.operation_parent_response_id or request_state.previous_response_id
                if preserve_operation_identity
                else None
            )
            prior_operation_registered = request_state.operation_registered if preserve_operation_identity else False
            prior_operation_session_id = request_state.operation_session_id if preserve_operation_identity else None
            prior_operation_owner_epoch = request_state.operation_owner_epoch if preserve_operation_identity else None
            prior_operation_persisted_response_id = (
                request_state.operation_persisted_response_id if preserve_operation_identity else None
            )
            failed_owner_id = request_state.preferred_account_id
            _log_http_bridge_event(
                event,
                bridge_session_key,
                account_id=failed_owner_id,
                model=payload.model,
                detail=detail,
                cache_key_family=bridge_session_key.affinity_kind,
                model_class=_extract_model_class(payload.model) if payload.model else None,
            )
            if failed_owner_id is not None:
                fresh_replay_excluded_account_ids.add(failed_owner_id)
            session_creation_headers = without_http_bridge_session_affinity_headers(session_creation_headers)
            incoming_turn_state_header = None
            session_header_fallback_key = None
            affinity = _AffinityPolicy()
            replay_kind, replay_key = make_http_bridge_account_neutral_replay_key(uuid4().hex)
            bridge_session_key = _HTTPBridgeSessionKey(replay_kind, replay_key, bridge_session_key.api_key_id)
            account_neutral_recovery = True
            force_local_recovery_creation = True
            fresh_payload = durable_full_resend_fresh_payload
            if fresh_payload is None:
                raise RuntimeError("account-neutral replay projection missing after eligibility check")
            request_state, text_data = prepare_bridge_request(fresh_payload)
            apply_client_history_checkpoint(request_state)
            if preserve_operation_identity:
                request_state.operation_id = prior_operation_id
                request_state.operation_fingerprint = prior_operation_fingerprint
                request_state.operation_parent_response_id = prior_operation_parent_response_id
                request_state.operation_registered = prior_operation_registered
                request_state.operation_session_id = prior_operation_session_id
                request_state.operation_owner_epoch = prior_operation_owner_epoch
                request_state.operation_persisted_response_id = prior_operation_persisted_response_id
                request_state.operation_rebind_required = True
            request_state.enforce_openai_sdk_contract = enforce_openai_sdk_contract
            request_state.affinity_policy = affinity
            request_state.affinity_observation = AffinityObservation.retaining_source(
                inbound_affinity_observation.source, affinity
            )
            request_state.excluded_account_ids.update(fresh_replay_excluded_account_ids)
            if downstream_turn_state is not None:
                request_state.session_id = _normalize_session_id(downstream_turn_state)
            request_state.downstream_turn_state_synthesized = downstream_turn_state_synthesized
            request_state.transport = _REQUEST_TRANSPORT_HTTP
            request_state.request_stage = _http_bridge_request_stage(
                headers=headers,
                payload=fresh_payload,
                durable_lookup=None,
            )
            request_state.preferred_account_id = None
            effective_payload = fresh_payload
            untrimmed_effective_payload = fresh_payload
            proxy_injected_previous_response_id = False
            fresh_upstream_request_text = None
            client_full_resend_fresh_upstream_request_text = None
            previous_response_trimmed_input_count = None
            previous_response_trimmed_input_fingerprint = None
            durable_full_resend_anchor_count = None
            durable_full_resend_anchor_fingerprint = None
            durable_full_resend_anchor_reason = None
            durable_full_resend_context_rejection = None
            durable_full_resend_fresh_payload = None
            durable_full_resend_is_account_neutral = None
            durable_lookup = None
            dead_owner_anchor = False
            dead_owner_process_epoch_mismatch = False
            file_required_preferred_account = False

        if (
            dead_owner_anchor
            and durable_lookup is not None
            and durable_lookup.state == HttpBridgeSessionState.ACTIVE
            and dead_owner_process_epoch_mismatch
            and durable_full_resend_allows_account_neutral_replay()
        ):
            _log_http_bridge_event(
                "dead_owner_fresh_resend",
                bridge_session_key,
                account_id=request_state.preferred_account_id,
                model=payload.model,
                detail="outcome=projected_plaintext_full_resend_without_anchor",
                cache_key_family=bridge_session_key.affinity_kind,
                model_class=_extract_model_class(payload.model) if payload.model else None,
                owner_check_applied=True,
            )
            switch_to_account_neutral_replay()

        anchor_lookup = durable_lookup or durable_model_transition_lookup
        if (
            payload.previous_response_id is not None
            and anchor_lookup is not None
            and anchor_lookup.continuity_abandoned
            and continuity_preferred_account_id in (None, anchor_lookup.retired_account_id)
            and rewritten_file_account_id is None
        ):
            _log_http_bridge_event(
                "dead_anchor_owner_already_retired",
                bridge_session_key,
                account_id=request_state.preferred_account_id,
                model=payload.model,
                detail="outcome=report_bridge_previous_response_not_found",
                cache_key_family=bridge_session_key.affinity_kind,
                model_class=_extract_model_class(payload.model) if payload.model else None,
                owner_check_applied=True,
            )
            _record_continuity_fail_closed(
                surface="http_bridge",
                reason="dead_anchor_already_retired",
                previous_response_id=request_state.previous_response_id,
                session_id=request_state.session_id,
                upstream_error_code="owner_lookup_abandoned",
            )
            raise _DeadClientAnchorError()

        if required_continuity_owner_missing:
            owner_unavailable = ProxyResponseError(
                502,
                openai_error(
                    "previous_response_owner_unavailable",
                    "Previous response owner account is unavailable; retry later.",
                ),
            )
            _record_continuity_fail_closed(
                surface="http_bridge",
                reason="owner_account_unavailable",
                previous_response_id=request_state.previous_response_id,
                session_id=request_state.session_id,
                upstream_error_code="owner_lookup_miss",
            )
            # This exit has no exception to classify, so the funnel in
            # ``owner_unavailable_allows_account_neutral_replay`` never sees it.
            # Attribute it here for the same reason: a refusal that names no
            # proof cannot be acted on.
            replay_rejection = classify_account_neutral_replay_rejection()
            if replay_rejection is not None:
                record_account_neutral_replay_rejection(replay_rejection)
            raise owner_unavailable

        while True:
            try:
                session_or_forward = await _call_with_supported_optional_kwargs(
                    self._get_or_create_http_bridge_session,
                    bridge_session_key,
                    headers=dict(session_creation_headers),
                    affinity=affinity,
                    api_key=api_key,
                    request_model=effective_payload.model,
                    request_service_tier=request_state.requested_service_tier,
                    idle_ttl_seconds=_effective_http_bridge_idle_ttl_seconds(
                        affinity=affinity,
                        idle_ttl_seconds=idle_ttl_seconds,
                        codex_idle_ttl_seconds=codex_idle_ttl_seconds,
                        prompt_cache_idle_ttl_seconds=prompt_cache_idle_ttl_seconds,
                    ),
                    max_sessions=max_sessions,
                    previous_response_id=request_state.previous_response_id,
                    gateway_safe_mode=runtime_config.gateway_safe_mode,
                    allow_forward_to_owner=(
                        not fresh_replay_excluded_account_ids
                        and not force_local_recovery_creation
                        and not affinity.abandon_unavailable_legacy_owner
                    ),
                    # A single-instance restart can leave an anchored durable
                    # row owned by the previous process epoch. Once the old
                    # owner is proven dead, let the initial continuation
                    # rebind locally; clustered deployments still route or
                    # fail closed through the normal owner path. A verified
                    # sole-candidate owner miss can also create its first
                    # session, without dropping the incoming response anchor.
                    allow_previous_response_recovery_rebind=(
                        request_state.previous_response_id is not None
                        and (
                            (dead_owner_anchor and not _http_bridge_requires_cluster_registration(settings))
                            or (
                                owner_miss_fallback_account_id is not None
                                and request_state.preferred_account_id == owner_miss_fallback_account_id
                            )
                        )
                    ),
                    forwarded_request=forwarded_request,
                    forwarded_original_request_unanchored=original_request_unanchored,
                    forwarded_affinity_kind=forwarded_affinity_kind,
                    forwarded_affinity_key=forwarded_affinity_key,
                    durable_lookup=durable_lookup,
                    request_stage=request_state.request_stage,
                    preferred_account_id=request_state.preferred_account_id,
                    preferred_account_has_continuity_provenance=preferred_account_has_continuity_provenance,
                    fallback_on_preferred_account_unavailable=not (
                        file_required_preferred_account or durable_full_resend_requires_bridge_owner
                    ),
                    request_usage_budget=request_state.request_usage_budget,
                    request_deadline=request_deadline,
                    session_header_fallback_key=session_header_fallback_key,
                    exclude_account_ids=fresh_replay_excluded_account_ids or None,
                    deferred_account_backoff_lifecycle=request_state.deferred_account_backoff_lifecycle,
                    defer_account_health_writes=request_state.api_key_reservation is not None,
                    optional_kwargs={
                        "replace_busy_codex_session": bool(
                            payload.previous_response_id is None
                            and effective_payload.previous_response_id is None
                            and not effective_payload.conversation
                            and payload_looks_like_full_resend
                        ),
                    },
                )
            except ProxyResponseError as exc:
                # Session creation failed before the turn was submitted
                # upstream; record that provenance so the outer wrapper knows
                # a raw-HTTP replay cannot dispatch the turn twice.
                if (
                    websocket_connect_transport_failure_code(
                        exc, confirmed_pre_dispatch=is_confirmed_pre_dispatch_transport_error(exc)
                    )
                    is not None
                    and raw_fallback_requires_bridge_owner()
                ):
                    mark_upstream_websocket_transport_failure()
                    raise _http_bridge_previous_response_owner_unavailable_error() from exc
                setattr(exc, _HTTP_BRIDGE_PRE_SUBMIT_FAILURE_ATTR, True)
                # A bridge-injected anchor lives only on ``effective_payload``:
                # the raw path recovers the owner from the turn-state header
                # but never injects a response anchor, so replaying the
                # incoming payload would send the new turn alone and silently
                # drop the prior conversation. Only a payload that already
                # carries its own continuity is a safe fresh raw-HTTP replay.
                if effective_payload.previous_response_id != payload.previous_response_id:
                    setattr(exc, _HTTP_BRIDGE_PREPARED_ANCHOR_ATTR, True)
                if durable_full_resend_requires_bridge_owner:
                    setattr(exc, _HTTP_BRIDGE_OWNER_BOUND_RESEND_ATTR, True)
                if switch_model_transition_to_account_neutral_fork(exc):
                    continue
                if not owner_unavailable_allows_account_neutral_replay(exc):
                    if await retire_unavailable_continuity_owner(exc):
                        continue
                    dead_anchor_error = await retire_dead_client_anchor(exc)
                    if dead_anchor_error is not None:
                        # Deliberately not marked as a pre-submit failure: that
                        # provenance is what admits a failure to the raw-HTTP
                        # replay, and this is a terminal answer to the client
                        # rather than a transport problem to route around.
                        raise dead_anchor_error
                    exc_code, _exc_message = _proxy_error_code_message(exc)
                    if not unanchored_fork_spill_attempted and _http_bridge_unanchored_fork_can_spill_on_cap(
                        error_code=exc_code,
                        affinity_kind=bridge_session_key.affinity_kind,
                        original_request_unanchored=original_request_unanchored,
                        payload=effective_payload,
                        preferred_account_id=request_state.preferred_account_id,
                    ):
                        unanchored_fork_spill_attempted = True
                        _log_http_bridge_event(
                            "unanchored_fork_cap_spill",
                            bridge_session_key,
                            account_id=request_state.preferred_account_id,
                            model=effective_payload.model,
                            detail=f"reason={exc_code}, outcome=retry_without_preferred_account",
                            cache_key_family=bridge_session_key.affinity_kind,
                            model_class=_extract_model_class(effective_payload.model)
                            if effective_payload.model
                            else None,
                        )
                        request_state.preferred_account_id = None
                        preferred_account_has_continuity_provenance = False
                        continue
                    wait_plan = _http_bridge_capacity_wait_plan(
                        exc, request_deadline=request_deadline, now=clock.monotonic()
                    )
                    if wait_plan is not None:
                        bounded_wait_seconds, account_capacity_wait_seconds, message = wait_plan
                        logger.info(
                            "Waiting for an account to recover before retrying HTTP bridge session creation "
                            "request_id=%s model=%s sleep_seconds=%.1f recovery_hint_seconds=%.1f error=%s",
                            request_id,
                            effective_payload.model,
                            bounded_wait_seconds,
                            account_capacity_wait_seconds,
                            message,
                        )
                        async for line in _iter_account_capacity_wait_sse(
                            request_id=request_id,
                            reason=message,
                            sleep_seconds=bounded_wait_seconds,
                            emit_keepalives=not propagate_http_errors,
                            request_state=request_state,
                            scheduler=scheduler,
                            clock=clock,
                        ):
                            yield line
                        if clock.monotonic() >= request_deadline:
                            raise
                        continue
                    raise
                _log_http_bridge_event(
                    "owner_unavailable_fresh_resend",
                    bridge_session_key,
                    account_id=request_state.preferred_account_id,
                    model=payload.model,
                    detail="outcome=fresh_full_resend_without_anchor",
                    cache_key_family=bridge_session_key.affinity_kind,
                    model_class=_extract_model_class(payload.model) if payload.model else None,
                )
                switch_to_account_neutral_replay()
                continue
            break

        suppress_durable_anchor_rehydration = False
        if isinstance(session_or_forward, _HTTPBridgeSession):
            if getattr(session_or_forward, "skip_durable_anchor_rehydration_once", False):
                session_or_forward.skip_durable_anchor_rehydration_once = False
                suppress_durable_anchor_rehydration = True
            elif (
                session_or_forward.last_completed_response_id is not None
                and durable_lookup is not None
                and durable_lookup.latest_response_id != session_or_forward.last_completed_response_id
                and (
                    payload.previous_response_id is None
                    or payload.previous_response_id == session_or_forward.last_completed_response_id
                )
                and (
                    session_or_forward.durable_session_id is None
                    or session_or_forward.durable_session_id == durable_lookup.session_id
                )
            ):
                # A live reused bridge session updates its in-memory anchor
                # synchronously on response.completed, whereas durable SQLite
                # persistence runs asynchronously. Never let a lagging durable
                # lookup roll the live session's anchor backwards, without
                # discarding replay-safety evidence or overriding an explicit
                # client previous_response_id.
                suppress_durable_anchor_rehydration = True

        async def reject_abandoned_delta(
            session: _HTTPBridgeSession | None,
            key: _HTTPBridgeSessionKey,
            candidate: ResponsesRequest,
            has_previous_response_id: bool,
        ) -> None:
            if has_previous_response_id or _http_bridge_payload_looks_like_full_resend(candidate):
                return
            # A delta-only payload with no anchor anywhere relies on server
            # memory this proxy may have just abandoned. When the key's
            # poison quarantine is active — or the durable circuit row still
            # records the poison episode, which is what another replica or a
            # restarted worker sees — dispatching it unanchored would start a
            # new conversation and silently drop the prior context, which
            # the delta-only contract forbids. Fail closed instead so the
            # client resends its full history.
            delta_fence_keys = {key}
            if (
                incoming_turn_state_header is not None
                and incoming_turn_state_header.startswith("http_turn_")
                and not candidate.conversation
                and not is_http_bridge_account_neutral_replay(kind=key.affinity_kind, key=key.affinity_key)
            ):
                _, fallback_key = _turn_keys(headers, api_key, key, session_header_fallback_key)
                if fallback_key is not None and fallback_key not in delta_fence_keys:
                    await self._ensure_http_bridge_retry_circuit_loaded_for_key(
                        fallback_key, request_model=candidate.model
                    )
                    delta_fence_keys.add(fallback_key)
            unanchored_delta_poisoned = any(
                _http_bridge_session_key_has_poisoned_anchor(self, fence_key) for fence_key in delta_fence_keys
            )
            if not unanchored_delta_poisoned:
                circuit_target: Any = (
                    session
                    if session is not None and session.key == key
                    else _HTTPBridgeRetryCircuitKeyProbe(key=key, request_model=candidate.model)
                )
                await self._load_http_bridge_retry_circuit(circuit_target)
                unanchored_delta_poisoned = any(
                    _http_bridge_session_key_has_poisoned_anchor(self, fence_key) for fence_key in delta_fence_keys
                )
            if not unanchored_delta_poisoned:
                # A settled abandonment leaves neither a quarantine nor a
                # poison row; the tombstone detail on the zeroed circuit row
                # is the durable record a restarted worker or another
                # replica reads before dispatching a delta as a brand-new
                # conversation.
                async with self._http_bridge_retry_circuit_lock:
                    unanchored_delta_poisoned = any(
                        (state := self._http_bridge_retry_circuits.get(fence_key)) is not None
                        and state.last_detail == _HTTP_BRIDGE_RETRY_CIRCUIT_ANCHOR_ABANDONED_DETAIL
                        for fence_key in delta_fence_keys
                    )
            if unanchored_delta_poisoned:
                _log_http_bridge_event(
                    "previous_response_poisoned_anchor_fail_fast",
                    key,
                    account_id=None,
                    model=candidate.model,
                    detail="outcome=unanchored_delta_fail_closed",
                    cache_key_family=key.affinity_kind,
                    model_class=_extract_model_class(candidate.model) if candidate.model else None,
                    owner_check_applied=True,
                )
                raise ProxyResponseError(
                    404,
                    openai_error(
                        "bridge_previous_response_not_found",
                        "The conversation state this request relies on was abandoned "
                        "after repeated upstream failures; resend the full "
                        "conversation history or start a new conversation.",
                    ),
                )

        if isinstance(session_or_forward, _HTTPBridgeOwnerForward):
            await _current_origin_legacy_owner_anchor_lookup(
                durable_bridge=self._durable_bridge,
                bridge_session_key=session_or_forward.key,
                turn_state=incoming_turn_state_header,
                api_key=api_key,
                previous_response_id=effective_payload.previous_response_id,
                forwarded_request=forwarded_request,
            )
            forwarded_any = False
            try:
                owner_stream = self._forward_http_bridge_request_to_owner(
                    owner_forward=session_or_forward,
                    payload=effective_payload,
                    headers=session_creation_headers,
                    api_key_reservation=api_key_reservation,
                    codex_session_affinity=codex_session_affinity,
                    downstream_turn_state=downstream_turn_state,
                    downstream_turn_state_synthesized=downstream_turn_state_synthesized,
                    file_owner_account_id=rewritten_file_account_id,
                    request_started_at=request_state.started_at,
                    proxy_api_authorization=proxy_api_authorization,
                    client_ip=client_ip,
                )
                async with aclosing(owner_stream):
                    async for line in owner_stream:
                        forwarded_any = True
                        yield line
                return
            except ProxyResponseError as exc:
                if not _owner_forward_failure_allows_local_recovery(exc):
                    raise
                if forwarded_any:
                    yield _partial_output_proxy_error_event_block(
                        exc,
                        response_id=request_state.response_id or request_id,
                        previous_response_id=request_state.previous_response_id,
                        preferred_account_id=request_state.preferred_account_id,
                        default_code="bridge_owner_unreachable",
                        default_message="HTTP bridge owner request failed",
                    )
                    return
                if exc.status_code == 404 and _proxy_error_code_message(exc) == (
                    _DEAD_CLIENT_ANCHOR_CODE,
                    _DEAD_CLIENT_ANCHOR_MESSAGE,
                ):
                    raise
                owner_forward_fresh_replay = owner_unavailable_allows_account_neutral_replay(exc)
                if owner_forward_fresh_replay:
                    switch_to_account_neutral_replay()
                should_attempt_previous_response_recovery = not owner_forward_fresh_replay and (
                    effective_payload.previous_response_id is not None
                    and _http_bridge_should_attempt_local_previous_response_recovery(exc)
                )
                drain_refusal = _http_bridge_error_code(
                    exc
                ) == "bridge_drain_active" and _owner_forward_failure_was_pre_dispatch(exc)
                rebind_key = session_or_forward.key if drain_refusal else bridge_session_key

                def can_rebind(error: ProxyResponseError, lookup: DurableBridgeLookup | None) -> bool:
                    return _http_bridge_should_attempt_local_bootstrap_rebind(
                        error,
                        owner_pre_dispatch=drain_refusal,
                        key=rebind_key,
                        headers=headers,
                        payload=effective_payload,
                        previous_response_id=effective_payload.previous_response_id,
                        durable_lookup=lookup,
                    )

                if (
                    drain_refusal
                    and rebind_key == bridge_session_key
                    and durable_lookup is not None
                    and not can_rebind(exc, durable_lookup)
                    and can_rebind(exc, None)
                ):
                    try:
                        refreshed_lookup = await self._durable_bridge.lookup_request_targets(
                            session_key_kind=rebind_key.affinity_kind,
                            session_key_value=rebind_key.affinity_key,
                            api_key_id=rebind_key.api_key_id,
                            turn_state=None,
                            session_header=durable_session_header_alias,
                            previous_response_id=None,
                        )
                    except Exception as lookup_error:
                        raise exc from lookup_error
                    # Only the lease may have changed. The recovery decisions
                    # above still depend on the original continuity metadata.
                    if refreshed_lookup is not None:
                        continuity_snapshot = dataclasses.replace(
                            refreshed_lookup,
                            owner_instance_id=durable_lookup.owner_instance_id,
                            owner_process_epoch=durable_lookup.owner_process_epoch,
                            owner_epoch=durable_lookup.owner_epoch,
                            lease_expires_at=durable_lookup.lease_expires_at,
                            state=durable_lookup.state,
                        )
                        if continuity_snapshot != durable_lookup:
                            raise
                    elif durable_lookup.latest_response_id is not None:
                        raise
                    durable_lookup = refreshed_lookup
                should_attempt_bootstrap_rebind = (
                    not owner_forward_fresh_replay
                    and (not drain_refusal or rebind_key == bridge_session_key)
                    and can_rebind(exc, durable_lookup)
                )
                should_attempt_turn_state_takeover = False
                if (
                    not owner_forward_fresh_replay
                    and not should_attempt_previous_response_recovery
                    and not should_attempt_bootstrap_rebind
                ):
                    takeover_turn_state = _http_bridge_turn_state_anchor_for_owner_failure(
                        exc,
                        headers=headers,
                        previous_response_id=effective_payload.previous_response_id,
                    )
                    if takeover_turn_state is not None:
                        # Reuse the routing lookup semantics (alias resolution
                        # plus the latest-turn-state fallback) so a row that was
                        # originally found without a registered alias remains
                        # takeover-eligible; an alias-only lookup would return
                        # None and lose the durable anchor for the local retry.
                        try:
                            fresh_turn_state_lookup = await self._durable_bridge.lookup_request_targets(
                                session_key_kind=bridge_session_key.affinity_kind,
                                session_key_value=bridge_session_key.affinity_key,
                                api_key_id=bridge_session_key.api_key_id,
                                turn_state=takeover_turn_state,
                                session_header=durable_session_header_alias,
                                previous_response_id=effective_payload.previous_response_id,
                            )
                        except Exception:
                            logger.warning(
                                "Turn-state takeover lookup failed after owner forward failure; failing closed",
                                exc_info=True,
                            )
                        else:
                            if durable_full_resend_raw_response_owned_rejection and (
                                durable_lookup is None
                                or durable_lookup.account_id is None
                                or fresh_turn_state_lookup is None
                                or fresh_turn_state_lookup.account_id != durable_lookup.account_id
                            ):
                                record_account_neutral_replay_rejection("account_scoped_input")
                                raise
                            if _http_bridge_durable_lookup_allows_turn_state_takeover(fresh_turn_state_lookup):
                                durable_lookup = fresh_turn_state_lookup
                                # The refreshed lookup can name a different required tool batch or prefix.
                                durable_full_resend_context_rejection = None
                                durable_full_resend_retains_required_context_cache = None
                                durable_full_resend_fresh_payload = None
                                durable_full_resend_is_account_neutral = None
                                if fresh_turn_state_lookup is None:
                                    durable_full_resend_anchor_count = None
                                    durable_full_resend_anchor_fingerprint = None
                                    durable_full_resend_has_safe_fresh_context = False
                                    durable_full_resend_anchor_reason = None
                                else:
                                    (
                                        durable_full_resend_anchor_count,
                                        durable_full_resend_anchor_fingerprint,
                                        durable_full_resend_has_safe_fresh_context,
                                        durable_full_resend_anchor_reason,
                                    ) = classify_durable_full_resend(fresh_turn_state_lookup)
                                    continuity_preferred_account_id = resolve_required_account_id(
                                        ("durable proof", durable_proof_owner_account_id),
                                        (
                                            "refreshed previous response or bridge",
                                            fresh_turn_state_lookup.account_id,
                                        ),
                                    )
                                    request_state.preferred_account_id = resolve_required_account_id(
                                        (
                                            "refreshed previous response or bridge",
                                            continuity_preferred_account_id,
                                        ),
                                        ("input file", rewritten_file_account_id),
                                    )
                                    preferred_account_has_continuity_provenance = (
                                        continuity_preferred_account_id is not None
                                        and request_state.preferred_account_id == continuity_preferred_account_id
                                    )
                                refreshed_continuity_routable = (
                                    fresh_turn_state_lookup is None
                                    or fresh_turn_state_lookup.latest_response_id is None
                                    or fresh_turn_state_lookup.account_id is not None
                                )
                                should_attempt_turn_state_takeover = refreshed_continuity_routable and (
                                    not payload_looks_like_full_resend
                                    or (
                                        fresh_turn_state_lookup is not None
                                        and fresh_turn_state_lookup.account_id is not None
                                        and durable_full_resend_anchor_count is not None
                                        and (
                                            durable_full_resend_has_safe_fresh_context
                                            or fresh_turn_state_lookup.latest_response_id is not None
                                        )
                                    )
                                )
                if (
                    not owner_forward_fresh_replay
                    and not should_attempt_previous_response_recovery
                    and not should_attempt_bootstrap_rebind
                    and not should_attempt_turn_state_takeover
                ):
                    raise
                if PROMETHEUS_AVAILABLE and bridge_durable_recover_total is not None:
                    if owner_forward_fresh_replay:
                        recover_path = "owner_forward_fresh_replay"
                    elif should_attempt_previous_response_recovery:
                        recover_path = "owner_forward_fail"
                    elif should_attempt_turn_state_takeover:
                        recover_path = "owner_forward_turn_state"
                    else:
                        recover_path = "owner_forward_bootstrap"
                    bridge_durable_recover_total.labels(path=recover_path).inc()
                if owner_forward_fresh_replay:
                    recover_event = "owner_unavailable_fresh_resend"
                    recover_detail = "outcome=local_fresh_replay_after_forward_failure"
                elif should_attempt_previous_response_recovery:
                    recover_event = "previous_response_recover_local"
                    recover_detail = "outcome=local_rebind_after_forward_failure"
                elif should_attempt_turn_state_takeover:
                    recover_event = "turn_state_takeover_local"
                    recover_detail = "outcome=local_takeover_after_forward_failure"
                else:
                    recover_event = "bootstrap_rebind_local"
                    recover_detail = "outcome=local_bootstrap_after_forward_failure"
                _log_http_bridge_event(
                    recover_event,
                    bridge_session_key,
                    account_id=None,
                    model=effective_payload.model,
                    detail=recover_detail,
                    cache_key_family=bridge_session_key.affinity_kind,
                    model_class=_extract_model_class(effective_payload.model) if effective_payload.model else None,
                    owner_check_applied=True,
                )
                if should_attempt_bootstrap_rebind and drain_refusal:
                    await reject_abandoned_delta(
                        None, rebind_key, effective_payload, effective_payload.previous_response_id is not None
                    )
                while True:
                    try:
                        session = await self._get_or_create_http_bridge_session(
                            bridge_session_key,
                            headers=dict(session_creation_headers),
                            affinity=affinity,
                            api_key=api_key,
                            request_model=effective_payload.model,
                            request_service_tier=request_state.requested_service_tier,
                            idle_ttl_seconds=_effective_http_bridge_idle_ttl_seconds(
                                affinity=affinity,
                                idle_ttl_seconds=idle_ttl_seconds,
                                codex_idle_ttl_seconds=codex_idle_ttl_seconds,
                                prompt_cache_idle_ttl_seconds=prompt_cache_idle_ttl_seconds,
                            ),
                            max_sessions=max_sessions,
                            previous_response_id=request_state.previous_response_id,
                            gateway_safe_mode=runtime_config.gateway_safe_mode,
                            allow_forward_to_owner=False,
                            forwarded_request=False,
                            allow_previous_response_recovery_rebind=(
                                should_attempt_previous_response_recovery and not owner_forward_fresh_replay
                            ),
                            allow_bootstrap_owner_rebind=(
                                (should_attempt_bootstrap_rebind or should_attempt_turn_state_takeover)
                                and not owner_forward_fresh_replay
                            ),
                            drain_recovery_rebind=should_attempt_bootstrap_rebind and drain_refusal,
                            durable_lookup=durable_lookup,
                            request_stage=(
                                request_state.request_stage
                                if owner_forward_fresh_replay
                                else (
                                    "reattach"
                                    if should_attempt_previous_response_recovery or should_attempt_turn_state_takeover
                                    else "bootstrap_rebind"
                                )
                            ),
                            preferred_account_id=request_state.preferred_account_id,
                            preferred_account_has_continuity_provenance=preferred_account_has_continuity_provenance,
                            fallback_on_preferred_account_unavailable=not file_required_preferred_account,
                            request_usage_budget=request_state.request_usage_budget,
                            session_header_fallback_key=session_header_fallback_key,
                            request_deadline=request_deadline,
                            exclude_account_ids=request_state.excluded_account_ids or None,
                            deferred_account_backoff_lifecycle=request_state.deferred_account_backoff_lifecycle,
                            defer_account_health_writes=request_state.api_key_reservation is not None,
                        )
                    except ProxyResponseError as capacity_exc:
                        if (
                            should_attempt_bootstrap_rebind
                            and drain_refusal
                            and _http_bridge_error_code(capacity_exc) == "bridge_instance_mismatch"
                        ):
                            # The claim lost a race to a live foreign lease:
                            # surface the owner's retryable drain rejection
                            # rather than the local ownership conflict.
                            raise exc from capacity_exc
                        if owner_unavailable_allows_account_neutral_replay(capacity_exc):
                            switch_to_account_neutral_replay()
                            owner_forward_fresh_replay = True
                            continue
                        dead_anchor_error = await retire_dead_client_anchor(capacity_exc)
                        if dead_anchor_error is not None:
                            raise dead_anchor_error from capacity_exc
                        wait_plan = _http_bridge_capacity_wait_plan(
                            capacity_exc, request_deadline=request_deadline, now=clock.monotonic()
                        )
                        if wait_plan is None:
                            raise
                        bounded_wait_seconds, account_capacity_wait_seconds, message = wait_plan
                        logger.info(
                            "Waiting for an account to recover before retrying HTTP bridge recovery session creation "
                            "request_id=%s model=%s sleep_seconds=%.1f recovery_hint_seconds=%.1f path=%s error=%s",
                            request_id,
                            effective_payload.model,
                            bounded_wait_seconds,
                            account_capacity_wait_seconds,
                            "owner_forward_fail"
                            if should_attempt_previous_response_recovery
                            else "owner_forward_bootstrap",
                            message,
                        )
                        async for line in _iter_account_capacity_wait_sse(
                            request_id=request_id,
                            reason=message,
                            sleep_seconds=bounded_wait_seconds,
                            emit_keepalives=not propagate_http_errors,
                            request_state=request_state,
                            scheduler=scheduler,
                            clock=clock,
                        ):
                            yield line
                        if clock.monotonic() >= request_deadline:
                            raise
                        continue
                    break
                _record_bridge_reattach(
                    path=(
                        "owner_forward_fresh_replay"
                        if owner_forward_fresh_replay
                        else (
                            "owner_forward_fail"
                            if should_attempt_previous_response_recovery
                            else "owner_forward_bootstrap"
                        )
                    ),
                    outcome="success",
                )
                # Best-effort synthetic interrupted-output injection for the
                # local recovery request. The pending tool-call metadata lives
                # in the owning instance's in-memory session state, so after an
                # owner-forward failure it is only available when the rebound
                # local session still carries it (for example when ownership
                # flapped back to this instance). A fresh local rebind cannot
                # know the interrupted call ids; in that case the anchored
                # request is resubmitted unmodified (matching pre-injection
                # behavior) and an upstream missing-tool-output error is
                # classified and masked as a retryable continuity failure.
                recovery_payload = effective_payload
                recovery_anchor_input_count: int | None = None
                recovery_anchor_input_fingerprint: str | None = None
                recovery_anchor_fence_generation: int | None = None
                recovery_anchor_fence_was_already_denied = False
                recovery_anchor_fence_response_id: str | None = None
                if (
                    not owner_forward_fresh_replay
                    # The quarantine skip (#1534) applies to the local recovery
                    # rebind as well: re-injecting the suppressed anchor here
                    # would rebuild the same wedged reattach.
                    and not fresh_reattach_anchor_suppressed_quarantined
                    and not durable_full_resend_has_safe_fresh_context
                    and not (
                        durable_full_resend_proof is not None
                        and durable_full_resend_proof.matches(payload, durable_lookup)
                        and durable_lookup is not None
                        and durable_lookup.account_id == session.account.id
                    )
                    and recovery_payload.previous_response_id is None
                    and durable_lookup is not None
                    and durable_lookup.latest_response_id is not None
                    and durable_full_resend_anchor_count is not None
                    and durable_full_resend_anchor_fingerprint is not None
                    and isinstance(recovery_payload.input, list)
                    and len(recovery_payload.input) > durable_full_resend_anchor_count
                ):
                    # The recovery rebind above is allowed to bind this session to
                    # an account other than the durable owner. A previous_response_id
                    # is account-scoped upstream, so replaying the durable anchor on
                    # a different account sends an anchor upstream cannot resolve
                    # with the history trimmed away: no response.created arrives and
                    # the per-bridge response-create gate wedges. Resend the full
                    # history on the serving account instead.
                    if durable_lookup.account_id != session.account.id:
                        _log_http_bridge_event(
                            "cross_account_anchor_declined",
                            bridge_session_key,
                            account_id=session.account.id,
                            model=recovery_payload.model,
                            detail=(
                                "site=owner_forward_recovery, "
                                f"response_id={durable_lookup.latest_response_id}, "
                                f"anchor_account_id={durable_lookup.account_id}, "
                                "outcome=full_history_resend"
                            ),
                            cache_key_family=bridge_session_key.affinity_kind,
                            model_class=_extract_model_class(recovery_payload.model)
                            if recovery_payload.model
                            else None,
                            owner_check_applied=True,
                        )
                    else:
                        recovery_input = cast(list[JsonValue], recovery_payload.input)
                        recovery_anchor_input_count = len(recovery_input)
                        recovery_anchor_input_fingerprint = _fingerprint_input_items(recovery_input)
                        recovery_suffix = recovery_input[durable_full_resend_anchor_count:]
                        if (
                            session.last_completed_output_items
                            and session.last_completed_output_response_id == durable_lookup.latest_response_id
                            and durable_lookup.latest_response_id == session.last_completed_response_id
                        ):
                            recovery_suffix = _trim_replayed_completed_output_prefix(
                                recovery_suffix,
                                session.last_completed_output_items,
                            )
                        recovery_payload = recovery_payload.model_copy(
                            update={
                                "previous_response_id": durable_lookup.latest_response_id,
                                "input": recovery_suffix,
                            }
                        )
                        recovery_anchor_fence_response_id = durable_lookup.latest_response_id
                        assert recovery_anchor_fence_response_id is not None
                        (
                            recovery_anchor_fence_generation,
                            recovery_anchor_fence_was_already_denied,
                        ) = _capture_http_bridge_denied_anchor_fence(
                            self,
                            recovery_anchor_fence_response_id,
                            request_id,
                        )
                        if durable_lookup.latest_response_id != session.last_completed_response_id:
                            session.last_pending_tool_calls = {}
                            session.last_completed_output_items = ()
                            session.last_completed_output_response_id = None
                        session.last_completed_response_id = durable_lookup.latest_response_id
                        session.last_completed_response_account_id = durable_lookup.account_id
                        session.last_completed_input_count = durable_full_resend_anchor_count
                        session.last_completed_input_prefix_fingerprint = durable_full_resend_anchor_fingerprint
                        _log_http_bridge_event(
                            "owner_forward_recovery_anchor_injected",
                            bridge_session_key,
                            account_id=durable_lookup.account_id,
                            model=recovery_payload.model,
                            detail=f"response_id={durable_lookup.latest_response_id}",
                            cache_key_family=bridge_session_key.affinity_kind,
                            model_class=_extract_model_class(recovery_payload.model)
                            if recovery_payload.model
                            else None,
                        )
                if should_attempt_bootstrap_rebind and drain_refusal:
                    await reject_abandoned_delta(
                        session, rebind_key, recovery_payload, recovery_payload.previous_response_id is not None
                    )
                recovery_injected_input = _http_bridge_interrupted_tool_outputs_input(
                    session,
                    payload=recovery_payload,
                    request_id=request_id,
                )
                if recovery_injected_input is not None:
                    recovery_payload = recovery_payload.model_copy(update={"input": recovery_injected_input})
                owner_recovery_scope_id = ensure_request_scope_id() if original_request_unanchored else None
                if owner_recovery_scope_id is not None:
                    _reserve_http_bridge_unanchored_handoff(
                        session,
                        request_scope_id=owner_recovery_scope_id,
                    )
                retry_request_state: _WebSocketRequestState | None = None
                retry_api_key_reservation = request_state.api_key_reservation
                retry_reservation_reacquired = False
                retry_unowned_lifecycle: _DeferredAccountBackoffLifecycle | None = None
                try:
                    retry_request_state, retry_text_data = prepare_bridge_request(
                        recovery_payload,
                        # The owner rejected before dispatch, so the origin's
                        # reservation is transferred to the local request.
                        # Reacquiring here would consume quota twice and leave
                        # the original hold without its lifecycle owner.
                        reservation=request_state.api_key_reservation,
                    )
                    retry_request_state.enforce_openai_sdk_contract = enforce_openai_sdk_contract
                    retry_request_state.affinity_policy = affinity
                    retry_request_state.affinity_observation = AffinityObservation.retaining_source(
                        inbound_affinity_observation.source, affinity
                    )
                    _apply_http_bridge_downstream_turn_state(
                        retry_request_state,
                        downstream_turn_state=downstream_turn_state,
                        incoming_turn_state_header=incoming_turn_state_header,
                    )
                    retry_request_state.downstream_turn_state_synthesized = downstream_turn_state_synthesized
                    retry_request_state.transport = _REQUEST_TRANSPORT_HTTP
                    retry_request_state.request_stage = (
                        request_state.request_stage if owner_forward_fresh_replay else "reattach"
                    )
                    retry_request_state.preferred_account_id = request_state.preferred_account_id
                    retry_request_state.file_required_preferred_account = file_required_preferred_account
                    retry_request_state.excluded_account_ids.update(request_state.excluded_account_ids)
                    if projected_client_history_checkpoint and recovery_anchor_input_count is None:
                        apply_client_history_checkpoint(retry_request_state)
                    if recovery_anchor_input_count is not None:
                        retry_request_state.input_item_count = recovery_anchor_input_count
                        retry_request_state.input_full_fingerprint = recovery_anchor_input_fingerprint
                        retry_request_state.proxy_injected_previous_response_id = True
                        retry_request_state.denied_proxy_injected_anchor_fence_generation_at_prepare = (
                            recovery_anchor_fence_generation
                            if recovery_anchor_fence_generation is not None
                            else request_state.denied_proxy_injected_anchor_fence_generation_at_prepare
                        )
                        retry_request_state.denied_proxy_injected_anchor_fence_was_already_denied = (
                            recovery_anchor_fence_was_already_denied
                            or request_state.denied_proxy_injected_anchor_fence_was_already_denied
                        )
                        retry_request_state.denied_proxy_injected_anchor_fence_response_id = (
                            recovery_anchor_fence_response_id
                            if recovery_anchor_fence_response_id is not None
                            else request_state.denied_proxy_injected_anchor_fence_response_id
                        )
                        retry_request_state.denied_proxy_injected_anchor_fence_request_id = (
                            request_id
                            if recovery_anchor_fence_response_id is not None
                            else request_state.denied_proxy_injected_anchor_fence_request_id
                        )
                        # ``recovery_anchor_input_count`` is only set when
                        # ``durable_full_resend_anchor_count`` is not None,
                        # which itself requires the incoming payload to have
                        # classified as a full resend (see
                        # ``classify_durable_full_resend`` above).
                        retry_request_state.proxy_injected_anchor_had_full_resend_payload = True
                        retry_request_state.fresh_upstream_request_is_retry_safe = False

                    owner_recovery_events = self._stream_http_bridge_session_events(
                        session,
                        request_state=retry_request_state,
                        text_data=retry_text_data,
                        queue_limit=queue_limit,
                        propagate_http_errors=propagate_http_errors,
                        downstream_turn_state=downstream_turn_state,
                        request_deadline=request_deadline,
                    )
                    try:
                        async for event_block in owner_recovery_events:
                            yield event_block
                    finally:
                        await owner_recovery_events.aclose()
                except BaseException:
                    if retry_reservation_reacquired and retry_api_key_reservation is not None:
                        retry_lifecycle = (
                            retry_request_state.deferred_account_backoff_lifecycle
                            if retry_request_state is not None
                            else retry_unowned_lifecycle
                        )
                        try:
                            await release_unowned_bridge_lifecycle(retry_lifecycle, retry_request_state)
                        except Exception:
                            logger.warning(
                                "Failed to release owner-recovery HTTP bridge reservation",
                                exc_info=True,
                            )
                    raise
                finally:
                    if owner_recovery_scope_id is not None:
                        _release_http_bridge_unanchored_handoff(
                            session,
                            request_scope_id=owner_recovery_scope_id,
                        )
                    if retry_request_state is not None:
                        with anyio.CancelScope(shield=True):
                            await self._detach_http_bridge_request(session, request_state=retry_request_state)
                            session.last_used_at = clock.monotonic()
                return
        session = session_or_forward
        async with session.lifecycle_lock:
            if (
                # A quarantine-suppressed anchor (#1534) must not be rehydrated
                # into the session either: doing so would let the session-level
                # injection below re-add the exact anchor the quarantine skipped
                # and trim the prefix, rebuilding the wedged reattach.
                not fresh_reattach_anchor_suppressed_quarantined
                and not suppress_durable_anchor_rehydration
                and not durable_full_resend_has_safe_fresh_context
                and not (
                    durable_full_resend_proof is not None
                    and durable_full_resend_proof.matches(payload, durable_lookup)
                    and durable_lookup is not None
                    and durable_lookup.account_id == session.account.id
                )
                and durable_full_resend_anchor_count is not None
                and durable_full_resend_anchor_fingerprint is not None
                and durable_lookup is not None
                and durable_lookup.latest_response_id is not None
            ):
                if durable_lookup.latest_response_id != session.last_completed_response_id:
                    # The pending tool calls were recorded for the session's own
                    # last completed response; a durable anchor pointing elsewhere
                    # must not trigger interrupted-output injection.
                    session.last_pending_tool_calls = {}
                session.last_completed_response_id = durable_lookup.latest_response_id
                # The durable anchor is owned by the durable session's account, which
                # may differ from this session's account after a failover. Record the
                # owner so the session-anchor injection below can refuse to replay a
                # cross-account previous_response_id (upstream cannot resolve it and
                # would stall with no response.created — a wedged response-create gate).
                session.last_completed_response_account_id = durable_lookup.account_id
                session.last_completed_input_count = durable_full_resend_anchor_count
                session.last_completed_input_prefix_fingerprint = durable_full_resend_anchor_fingerprint
            stored_response_id = session.last_completed_response_id
            stored_response_account_id = session.last_completed_response_account_id
            session_stored_count = session.last_completed_input_count
            session_stored_fingerprint = session.last_completed_input_prefix_fingerprint
            stored_pending_tool_calls = (
                dict(session.last_pending_tool_calls)
                if stored_response_id is not None and session.last_pending_tool_calls is not None
                else None
            )
        # --- Session-level previous_response_id injection ---
        # If the client didn't send previous_response_id and the durable
        # lookup didn't inject one, but this bridge session is carrying
        # Codex-style conversational continuity and has already completed a
        # request on this logical conversation, inject the session's last
        # completed response ID so the trim branch below can strip the
        # already-stored prefix.
        #
        # Correctness guards:
        # - Soft affinity reuse (for example prompt cache / sticky-thread
        #   sharing) must stay self-contained, so only true Codex
        #   continuity sessions opt in.
        # - Injecting an anchor when the incoming payload is a full-resend
        #   whose prefix cannot be safely trimmed (non-list input, prefix
        #   mismatch, or shorter-than-stored history) would send both the
        #   full history *and* the anchor upstream, which duplicates
        #   context and distorts output/cost. Gate injection so it only
        #   fires when the trim branch below would actually succeed.
        incoming_input_preview = effective_payload.input
        session_anchor_trimmable = _input_prefix_matches_stored_context(
            incoming_input_preview,
            stored_count=session_stored_count,
            stored_fingerprint=session_stored_fingerprint,
        )
        # A previous_response_id is account-scoped upstream: only the account that
        # created the response can resume it. If this session's serving account is
        # not the anchor's owner (e.g. the session failed over after the durable
        # owner became unavailable), injecting the anchor sends an unresolvable
        # previous_response_id upstream with the history trimmed away — upstream
        # then never emits response.created and the response-create gate wedges
        # ("idle timeout waiting for SSE"). Fall through to a full-history resend.
        session_anchor_account_owned = (
            stored_response_account_id is not None and stored_response_account_id == session.account.id
        )
        recovery_session_can_anchor = is_http_bridge_account_neutral_replay(
            kind=session.key.affinity_kind,
            key=session.key.affinity_key,
        ) and (not _http_bridge_payload_looks_like_full_resend(effective_payload) or session_anchor_trimmable)
        session_anchor_candidate = (
            session.codex_session
            # Honor the quarantine decision end to end: the durable anchor
            # skipped above must not come back as a session-level injection.
            and not fresh_reattach_anchor_suppressed_quarantined
            and not proxy_injected_previous_response_id
            and effective_payload.previous_response_id is None
            and not effective_payload.conversation
            and stored_response_id is not None
            and (session_anchor_trimmable or recovery_session_can_anchor)
        )
        if session_anchor_candidate and not session_anchor_account_owned:
            _log_http_bridge_event(
                "cross_account_anchor_declined",
                session.key,
                account_id=session.account.id,
                model=effective_payload.model,
                detail=(
                    "site=session_anchor, "
                    f"response_id={stored_response_id}, "
                    f"anchor_account_id={stored_response_account_id}, "
                    "outcome=full_history_resend"
                ),
                cache_key_family=session.key.affinity_kind,
                model_class=_extract_model_class(effective_payload.model) if effective_payload.model else None,
                owner_check_applied=True,
            )
        if session_anchor_candidate and session_anchor_account_owned:
            fresh_payload = _http_bridge_payload_without_previous_response_id(effective_payload)
            if fresh_payload is effective_payload:
                fresh_upstream_request_text = text_data
            else:
                _, fresh_upstream_request_text = prepare_bridge_request(fresh_payload)
            session_level_payload_looks_like_full_resend = _http_bridge_payload_looks_like_full_resend(
                effective_payload
            )
            effective_payload = effective_payload.model_copy(update={"previous_response_id": stored_response_id})
            proxy_injected_previous_response_id = True
            request_state, text_data = prepare_bridge_request(effective_payload)
            request_state.enforce_openai_sdk_contract = enforce_openai_sdk_contract
            request_state.affinity_policy = affinity
            request_state.affinity_observation = AffinityObservation.retaining_source(
                inbound_affinity_observation.source, affinity
            )
            request_state.transport = _REQUEST_TRANSPORT_HTTP
            request_state.request_stage = _http_bridge_request_stage(
                headers=headers,
                payload=effective_payload,
                durable_lookup=durable_lookup,
            )
            request_state.preferred_account_id = durable_lookup.account_id if durable_lookup is not None else None
            request_state.excluded_account_ids.update(fresh_replay_excluded_account_ids)
            request_state.proxy_injected_previous_response_id = True
            request_state.proxy_injected_anchor_had_full_resend_payload = session_level_payload_looks_like_full_resend
            request_state.fresh_upstream_request_text = fresh_upstream_request_text
            if request_state.previous_response_id is not None:
                _bind_http_bridge_proxy_injected_anchor(
                    self,
                    request_state,
                    response_id=request_state.previous_response_id,
                    fence_request_id=request_id,
                )
            # Session-level anchor injection may be attached to a payload
            # that relied on the anchor for context (for example a
            # single-item follow-up turn whose prior history is only
            # represented by ``previous_response_id``). Replaying without
            # the anchor would silently turn it into a fresh turn and drop
            # conversational context, so opt this path out of fresh-upstream
            # fresh-turn replay.
            request_state.fresh_upstream_request_is_retry_safe = False
            logger.info(
                "session_anchor_injected request_id=%s response_id=%s",
                request_id,
                stored_response_id,
            )
        # Trim already-stored prefix when previous_response_id anchors context.
        has_previous_response_id = (
            proxy_injected_previous_response_id or effective_payload.previous_response_id is not None
        )
        await reject_abandoned_delta(session, bridge_session_key, effective_payload, has_previous_response_id)
        raw_incoming_input = untrimmed_effective_payload.input
        incoming_input = effective_payload.input
        if (
            proxy_injected_previous_response_id
            and not suppress_durable_anchor_rehydration
            and durable_full_resend_anchor_count is not None
            and durable_full_resend_anchor_fingerprint is not None
        ):
            stored_count = durable_full_resend_anchor_count
            stored_fingerprint = durable_full_resend_anchor_fingerprint
        else:
            stored_count = session.last_completed_input_count
            stored_fingerprint = session.last_completed_input_prefix_fingerprint
        submit_payload = effective_payload
        store_context_trim_applied = False
        if (
            effective_payload.previous_response_id is not None
            and durable_lookup is not None
            and durable_lookup.latest_response_id == effective_payload.previous_response_id
            and durable_full_resend_anchor_count is not None
            and durable_full_resend_anchor_fingerprint is not None
        ):
            stored_count = durable_full_resend_anchor_count
            stored_fingerprint = durable_full_resend_anchor_fingerprint
        elif (
            effective_payload.previous_response_id is not None
            and stored_response_id is not None
            and stored_response_id == effective_payload.previous_response_id
        ):
            stored_count = session_stored_count
            stored_fingerprint = session_stored_fingerprint
        else:
            stored_count = 0
            stored_fingerprint = None
        store_context_original_count = 0
        store_context_original_fingerprint: str | None = None
        if (
            has_previous_response_id
            and stored_count > 0
            and stored_fingerprint is not None
            and isinstance(raw_incoming_input, list)
            and isinstance(incoming_input, list)
            and len(raw_incoming_input) == len(incoming_input)
            and len(raw_incoming_input) > stored_count
        ):
            incoming_input_list = cast(list[JsonValue], raw_incoming_input)
            submit_input_list = cast(list[JsonValue], incoming_input)
            incoming_prefix_fingerprint = _fingerprint_input_items(incoming_input_list[:stored_count])
            if incoming_prefix_fingerprint == stored_fingerprint:
                store_context_trim_applied = True
                store_context_original_count = len(incoming_input_list)
                store_context_original_fingerprint = _fingerprint_input_items(incoming_input_list)
                submit_payload = effective_payload.model_copy(update={"input": submit_input_list[stored_count:]})
                logger.info(
                    "store_context_input_trimmed request_id=%s original_items=%s trimmed_to=%s previous_response_id=%s",
                    request_id,
                    store_context_original_count,
                    store_context_original_count - stored_count,
                    effective_payload.previous_response_id,
                )
                if isinstance(submit_payload.input, list):
                    trimmed_suffix = cast(list[JsonValue], submit_payload.input)
                    if (
                        session.last_completed_output_items
                        and session.last_completed_output_response_id == effective_payload.previous_response_id
                        and effective_payload.previous_response_id == session.last_completed_response_id
                    ):
                        trimmed_suffix = _trim_replayed_completed_output_prefix(
                            trimmed_suffix,
                            session.last_completed_output_items,
                        )
                    if trimmed_suffix != submit_payload.input:
                        submit_payload = submit_payload.model_copy(update={"input": trimmed_suffix})
                        logger.info(
                            "store_context_replayed_outputs_trimmed request_id=%s "
                            "trimmed_to=%s previous_response_id=%s",
                            request_id,
                            len(trimmed_suffix),
                            effective_payload.previous_response_id,
                        )
            else:
                logger.warning(
                    "store_context_input_trim_skipped_prefix_mismatch request_id=%s incoming_items=%s "
                    "stored_items=%s previous_response_id=%s",
                    request_id,
                    len(incoming_input_list),
                    stored_count,
                    effective_payload.previous_response_id,
                )
        raw_input_count = store_context_original_count if store_context_trim_applied else request_state.input_item_count
        raw_input_fingerprint = (
            store_context_original_fingerprint if store_context_trim_applied else request_state.input_full_fingerprint
        )
        injected_input_items = _http_bridge_interrupted_tool_outputs_input(
            session,
            payload=submit_payload,
            request_id=request_id,
        )
        if injected_input_items is not None:
            submit_payload = submit_payload.model_copy(update={"input": injected_input_items})
        store_context_trimmed_prefix_count = stored_count if store_context_trim_applied else 0
        if store_context_trim_applied or injected_input_items is not None:
            # Re-prepare from the final upstream-shaped payload (post-trim,
            # post-injection) so the serialized request text, the slim/size
            # guard, the stored input context, and the usage budget all
            # observe the input actually sent upstream.
            previous_request_state = request_state
            request_state, text_data = prepare_bridge_request(submit_payload)
            request_state.enforce_openai_sdk_contract = enforce_openai_sdk_contract
            request_state.affinity_policy = affinity
            request_state.affinity_observation = AffinityObservation.retaining_source(
                inbound_affinity_observation.source, affinity
            )
            _apply_http_bridge_downstream_turn_state(
                request_state,
                downstream_turn_state=downstream_turn_state,
                incoming_turn_state_header=incoming_turn_state_header,
            )
            request_state.downstream_turn_state_synthesized = downstream_turn_state_synthesized
            request_state.transport = _REQUEST_TRANSPORT_HTTP
            request_state.request_stage = _http_bridge_request_stage(
                headers=headers,
                payload=submit_payload,
                durable_lookup=durable_lookup,
            )
            request_state.preferred_account_id = previous_request_state.preferred_account_id
            request_state.excluded_account_ids.update(previous_request_state.excluded_account_ids)
            if store_context_trim_applied:
                # Store the full incoming client input as the session context
                # so the client's next full resend can prefix-match it.
                request_state.input_item_count = store_context_original_count
                request_state.input_full_fingerprint = store_context_original_fingerprint
            elif previous_response_trimmed_input_count is not None:
                request_state.input_item_count = previous_response_trimmed_input_count
                request_state.input_full_fingerprint = previous_response_trimmed_input_fingerprint
            if proxy_injected_previous_response_id:
                request_state.proxy_injected_previous_response_id = True
                request_state.denied_proxy_injected_anchor_fence_response_id = (
                    previous_request_state.denied_proxy_injected_anchor_fence_response_id
                )
                request_state.denied_proxy_injected_anchor_fence_request_id = (
                    previous_request_state.denied_proxy_injected_anchor_fence_request_id
                )
                request_state.denied_proxy_injected_anchor_fence_generation_at_prepare = (
                    previous_request_state.denied_proxy_injected_anchor_fence_generation_at_prepare
                )
                request_state.denied_proxy_injected_anchor_fence_was_already_denied = (
                    previous_request_state.denied_proxy_injected_anchor_fence_was_already_denied
                )
                # Unlike ``fresh_upstream_request_is_retry_safe`` below, this
                # flag only asks whether the client's payload looked like a
                # full resend, which cannot change between the original
                # injection and this re-prepare: ``store_context_trim_applied``
                # requires ``len(incoming_input) > stored_count > 0``, which
                # already implies a full-resend-shaped payload, so a plain
                # carry-forward is sufficient.
                request_state.proxy_injected_anchor_had_full_resend_payload = (
                    previous_request_state.proxy_injected_anchor_had_full_resend_payload
                )
                request_state.fresh_upstream_request_text = fresh_upstream_request_text
                # The trim branch only fires when the untrimmed payload
                # is a true full resend whose prefix exactly matches the
                # already-stored context, so the unanchored request text
                # is a safe fresh-turn replay target regardless of
                # whether the anchor came from the durable or
                # session-level injection path. Injection-only re-prepares
                # keep the replay-safety decision made when the anchor was
                # injected.
                request_state.fresh_upstream_request_is_retry_safe = (
                    (durable_full_resend_anchor_count is None or durable_full_resend_has_safe_fresh_context)
                    if store_context_trim_applied
                    else previous_request_state.fresh_upstream_request_is_retry_safe
                )
            elif client_full_resend_fresh_upstream_request_text is not None:
                request_state.fresh_upstream_request_text = client_full_resend_fresh_upstream_request_text
                request_state.fresh_upstream_request_is_retry_safe = True
        journal_fingerprint = None
        if request_state.fresh_upstream_request_is_retry_safe:
            request_state.input_item_count = raw_input_count
            request_state.input_full_fingerprint = raw_input_fingerprint
            request_state.fresh_upstream_request_preserves_client_history = True
            journal_fingerprint = canonical_recovery_journal_fingerprint()
        initial_handoff_session = session
        initial_handoff_scope_id = ensure_request_scope_id() if original_request_unanchored else None
        if initial_handoff_scope_id is not None:
            _reserve_http_bridge_unanchored_handoff(
                initial_handoff_session,
                request_scope_id=initial_handoff_scope_id,
            )
        session_events: AsyncGenerator[str, None] = self._stream_http_bridge_session_events(
            session,
            request_state=request_state,
            text_data=text_data,
            queue_limit=queue_limit,
            propagate_http_errors=propagate_http_errors,
            downstream_turn_state=downstream_turn_state,
            request_deadline=request_deadline,
            **({"recovery_journal_fingerprint": journal_fingerprint} if journal_fingerprint is not None else {}),
        )
        request_state.file_required_preferred_account = file_required_preferred_account
        request_state.bridge_soft_capacity_reroute_allowed = (
            bridge_session_key.strength == "soft"
            and request_state.previous_response_id is None
            and not file_required_preferred_account
            and not durable_full_resend_requires_bridge_owner
        )
        try:
            yielded_any = False

            async def reset_previous_response_recovery_operation_spool(
                recovery_session: "_HTTPBridgeSession",
                recovery_request_state: _WebSocketRequestState,
                *,
                required: bool = True,
            ) -> None:
                if not _http_bridge_verified_stale_anchor_replay_is_operation_fenced(
                    recovery_session,
                    recovery_request_state,
                ):
                    if not required:
                        return
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "HTTP response recovery operation fence is unavailable; retry the request.",
                        ),
                    )

                def spool_reset_failure() -> ProxyResponseError:
                    return ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "HTTP response recovery spool could not be reset; retry the request.",
                        ),
                    )

                reset_operation_event_spool = getattr(self._durable_bridge, "reset_operation_event_spool", None)
                if not callable(reset_operation_event_spool):
                    if not required:
                        return
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "HTTP response recovery spool reset is unavailable; retry the request.",
                        ),
                    )
                assert recovery_request_state.operation_id is not None
                assert recovery_session.durable_session_id is not None
                assert recovery_session.durable_owner_epoch is not None
                try:
                    reset_ok = await reset_operation_event_spool(
                        operation_id=recovery_request_state.operation_id,
                        session_id=recovery_session.durable_session_id,
                        instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                        owner_epoch=recovery_session.durable_owner_epoch,
                    )
                except Exception as reset_exc:
                    if not required:
                        logger.warning(
                            "Best-effort HTTP bridge recovery spool reset failed request_id=%s operation_id=%s",
                            recovery_request_state.request_id,
                            recovery_request_state.operation_id,
                            exc_info=True,
                        )
                        return
                    logger.warning(
                        "Required HTTP bridge recovery spool reset failed request_id=%s operation_id=%s",
                        recovery_request_state.request_id,
                        recovery_request_state.operation_id,
                        exc_info=True,
                    )
                    raise spool_reset_failure() from reset_exc
                if not reset_ok:
                    if not required:
                        logger.warning(
                            "Best-effort HTTP bridge recovery spool reset declined request_id=%s operation_id=%s",
                            recovery_request_state.request_id,
                            recovery_request_state.operation_id,
                        )
                        return
                    logger.warning(
                        "Required HTTP bridge recovery spool reset declined request_id=%s operation_id=%s",
                        recovery_request_state.request_id,
                        recovery_request_state.operation_id,
                    )
                    raise spool_reset_failure()

            async def capture_verified_stale_anchor_circuit_generation(
                recovery_session: "_HTTPBridgeSession",
            ) -> None:
                nonlocal verified_stale_anchor_generation
                nonlocal verified_stale_anchor_generation_captured
                nonlocal verified_stale_anchor_circuit_key

                load_succeeded, generation = await self._http_bridge_retry_circuit_generation(recovery_session)
                if not load_succeeded:
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "HTTP response recovery circuit generation is unavailable; retry the request.",
                        ),
                    )
                verified_stale_anchor_generation = generation
                verified_stale_anchor_generation_captured = True
                verified_stale_anchor_circuit_key = recovery_session.key

            def capture_verified_stale_anchor_quarantine_generation(
                recovery_session: "_HTTPBridgeSession",
            ) -> None:
                nonlocal verified_stale_anchor_quarantine_generation
                nonlocal verified_stale_anchor_quarantine_local_failure_fence
                verified_stale_anchor_quarantine_local_failure_fence = _http_bridge_local_failure_fence(self)

                # Provenance-aware capture: the completion's clear fences a
                # poison entry on its poison provenance, so capturing the raw
                # generation here would mismatch whenever a weaker fence
                # bumped it before this replay began, refusing the clear for
                # a source the replay just recovered.
                verified_stale_anchor_quarantine_generation = _http_bridge_quarantine_clear_fence(
                    self,
                    recovery_session.key,
                )

            async def clear_denied_proxy_anchor_on_replacement_session(
                recovery_session: "_HTTPBridgeSession",
                recovery_request_state: _WebSocketRequestState,
            ) -> None:
                if (
                    not recovery_request_state.proxy_injected_previous_response_id
                    or recovery_request_state.previous_response_id is None
                    or recovery_session.durable_session_id is None
                    or recovery_session.durable_owner_epoch is None
                    or recovery_session.last_completed_response_id is not None
                ):
                    return
                clear_anchor = getattr(self._durable_bridge, "clear_live_session_response_anchor_if_matches", None)
                if not callable(clear_anchor):
                    return
                try:
                    await clear_anchor(
                        session_id=recovery_session.durable_session_id,
                        api_key_id=recovery_session.key.api_key_id,
                        instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                        owner_epoch=recovery_session.durable_owner_epoch,
                        response_id=recovery_request_state.previous_response_id,
                    )
                except Exception:
                    logger.warning(
                        "Failed to clear denied proxy-injected anchor on replacement session",
                        exc_info=True,
                    )

            initial_replay_count = request_state.replay_count
            pre_submit_replacement_attempted = False
            replacement_create_error: ProxyResponseError | None = None
            while True:
                try:
                    async for event_block in session_events:
                        yield event_block
                        yielded_any = True
                    return
                except ProxyResponseError as exc:
                    if yielded_any:
                        yield _partial_output_proxy_error_event_block(
                            exc,
                            response_id=request_state.response_id or request_id,
                            previous_response_id=request_state.previous_response_id,
                            preferred_account_id=request_state.preferred_account_id,
                            default_code="upstream_error",
                            default_message="Upstream error",
                        )
                        return
                    async with session.pending_lock:
                        request_was_enqueued = request_state in session.pending_requests
                    replace_retiring_pre_submit = (
                        not pre_submit_replacement_attempted
                        and _http_bridge_can_replace_retiring_pre_submit_session(
                            exc,
                            session=session,
                            request_state=request_state,
                            request_was_enqueued=request_was_enqueued,
                        )
                    )
                    replace_retired_gate = (
                        not replace_retiring_pre_submit
                        and _http_bridge_can_replace_retired_gate_session(
                            exc,
                            session=session,
                            request_state=request_state,
                            request_was_enqueued=request_was_enqueued,
                        )
                    )
                    if not (replace_retiring_pre_submit or replace_retired_gate):
                        raise
                    model_class = _extract_model_class(effective_payload.model) if effective_payload.model else None
                    if replace_retiring_pre_submit:
                        pre_submit_replacement_attempted = True
                        retiring_reason = (
                            "retire_after_drain" if session.upstream_control.retire_after_drain else "session_closed"
                        )
                        _log_http_bridge_event(
                            "replace_retiring_pre_submit",
                            session.key,
                            account_id=session.account.id,
                            model=effective_payload.model,
                            detail=f"reason={retiring_reason}",
                            cache_key_family=session.key.affinity_kind,
                            model_class=model_class,
                            owner_check_applied=True,
                        )
                        replacement_preferred_account_id = request_state.preferred_account_id or session.account.id
                        if initial_handoff_scope_id is not None:
                            _release_http_bridge_unanchored_handoff(
                                initial_handoff_session,
                                request_scope_id=initial_handoff_scope_id,
                            )
                        detached_session: _HTTPBridgeSession | None = None
                        retiring_with_visible_requests = False
                        bridge_lock = getattr(self, "_http_bridge_lock", None)
                        if bridge_lock is not None and callable(
                            getattr(self, "_detach_http_bridge_session_locked", None)
                        ):
                            async with bridge_lock:
                                detached_session, retiring_with_visible_requests = (
                                    _detach_http_bridge_session_retiring_locked(
                                        self,
                                        session.key,
                                        expected_session=session,
                                    )
                                )
                        if detached_session is not None and not retiring_with_visible_requests:
                            schedule_closes = getattr(self, "_schedule_http_bridge_session_closes", None)
                            if callable(schedule_closes):
                                schedule_closes([detached_session], reason="registry_detach")
                        if session.upstream_control.retire_after_drain and not session.upstream_close_attempted:
                            retire_after_drain = getattr(self, "_retire_http_bridge_after_drain_if_ready", None)
                            if callable(retire_after_drain):
                                await retire_after_drain(session)
                        if request_state.response_create_attempt_count == 0:
                            request_state.replay_count = initial_replay_count
                        if not request_state.recovery_attempt_dispatched:
                            request_state.recovery_attempt_fingerprint = None
                            request_state.recovery_attempt_session_id = None
                            request_state.recovery_attempt_owner_epoch = None
                    else:
                        _log_http_bridge_event(
                            "replace_retired_gate",
                            session.key,
                            account_id=session.account.id,
                            model=effective_payload.model,
                            detail="reason=response_create_gate_timeout_stuck_pending",
                            cache_key_family=session.key.affinity_kind,
                            model_class=model_class,
                            owner_check_applied=True,
                        )
                        replacement_preferred_account_id = request_state.preferred_account_id
                        if request_state.previous_response_id is not None and replacement_preferred_account_id is None:
                            replacement_preferred_account_id = session.account.id
                        elif replacement_preferred_account_id is None:
                            # The retired owner already proved stuck; a "replacement"
                            # that could legally reselect that same account isn't a
                            # replacement at all. An already-pinned waiter (continuity
                            # owner resolved above, or a file-pinned account) must
                            # stay pinned instead — excluding its required account
                            # here would make that account's own replacement
                            # impossible (fallback_on_preferred_account_unavailable is
                            # False for exactly this pinned case below) and would
                            # keep poisoning every later recovery call on this
                            # request, since excluded_account_ids persists on
                            # request_state.
                            request_state.excluded_account_ids.add(session.account.id)
                    while True:
                        try:
                            replacement_session = await self._get_or_create_http_bridge_session(
                                bridge_session_key,
                                headers=dict(session_creation_headers),
                                affinity=affinity,
                                api_key=api_key,
                                request_model=effective_payload.model,
                                request_service_tier=request_state.requested_service_tier,
                                idle_ttl_seconds=_effective_http_bridge_idle_ttl_seconds(
                                    affinity=affinity,
                                    idle_ttl_seconds=idle_ttl_seconds,
                                    codex_idle_ttl_seconds=codex_idle_ttl_seconds,
                                    prompt_cache_idle_ttl_seconds=prompt_cache_idle_ttl_seconds,
                                ),
                                max_sessions=max_sessions,
                                previous_response_id=request_state.previous_response_id,
                                gateway_safe_mode=runtime_config.gateway_safe_mode,
                                allow_forward_to_owner=False,
                                forwarded_request=forwarded_request,
                                forwarded_original_request_unanchored=original_request_unanchored,
                                durable_lookup=durable_lookup,
                                request_stage=request_state.request_stage,
                                preferred_account_id=replacement_preferred_account_id,
                                preferred_account_has_continuity_provenance=preferred_account_has_continuity_provenance,
                                fallback_on_preferred_account_unavailable=not (
                                    file_required_preferred_account
                                    or request_state.previous_response_id is not None
                                    or durable_full_resend_requires_bridge_owner
                                ),
                                allow_previous_response_recovery_rebind=request_state.previous_response_id is not None,
                                request_usage_budget=request_state.request_usage_budget,
                                request_deadline=request_deadline,
                                session_header_fallback_key=session_header_fallback_key,
                                exclude_account_ids=request_state.excluded_account_ids or None,
                                deferred_account_backoff_lifecycle=request_state.deferred_account_backoff_lifecycle,
                                defer_account_health_writes=request_state.api_key_reservation is not None,
                            )
                        except ProxyResponseError as capacity_exc:
                            wait_plan = _http_bridge_capacity_wait_plan(
                                capacity_exc, request_deadline=request_deadline, now=clock.monotonic()
                            )
                            if wait_plan is None:
                                replacement_create_error = capacity_exc
                                raise
                            bounded_wait_seconds, account_capacity_wait_seconds, message = wait_plan
                            logger.info(
                                "Waiting for an account to recover before replacing retired HTTP bridge session "
                                "request_id=%s model=%s sleep_seconds=%.1f recovery_hint_seconds=%.1f error=%s",
                                request_id,
                                effective_payload.model,
                                bounded_wait_seconds,
                                account_capacity_wait_seconds,
                                message,
                            )
                            async for line in _iter_account_capacity_wait_sse(
                                request_id=request_id,
                                reason=message,
                                sleep_seconds=bounded_wait_seconds,
                                emit_keepalives=not propagate_http_errors,
                                request_state=request_state,
                                scheduler=scheduler,
                                clock=clock,
                            ):
                                yield line
                            if clock.monotonic() >= request_deadline:
                                replacement_create_error = capacity_exc
                                raise
                            continue
                        break
                    if initial_handoff_scope_id is not None:
                        _release_http_bridge_unanchored_handoff(
                            initial_handoff_session,
                            request_scope_id=initial_handoff_scope_id,
                        )
                        _reserve_http_bridge_unanchored_handoff(
                            replacement_session,
                            request_scope_id=initial_handoff_scope_id,
                        )
                        initial_handoff_session = replacement_session
                    try:
                        await session_events.aclose()
                    except Exception:
                        pass
                    session = replacement_session
                    if (request_state.operation_id is not None or request_state.operation_registered) and (
                        not request_state.operation_registered
                        or request_state.operation_session_id != replacement_session.durable_session_id
                        or request_state.operation_owner_epoch != replacement_session.durable_owner_epoch
                    ):
                        request_state.operation_registered = False
                        request_state.operation_created = False
                        request_state.operation_rebound = False
                        request_state.operation_rebind_required = True
                    text_data = request_state.request_text or text_data
                    session_events = self._stream_http_bridge_session_events(
                        replacement_session,
                        request_state=request_state,
                        text_data=text_data,
                        queue_limit=queue_limit,
                        propagate_http_errors=propagate_http_errors,
                        downstream_turn_state=downstream_turn_state,
                        request_deadline=request_deadline,
                    )
                    if replace_retiring_pre_submit:
                        continue
                    try:
                        async for event_block in session_events:
                            yield event_block
                    finally:
                        try:
                            await session_events.aclose()
                        except Exception:
                            pass
                    return
        except ProxyResponseError as exc:
            if exc is replacement_create_error:
                raise
            if getattr(exc, _HTTP_BRIDGE_COOLDOWN_SUPPRESSION_ATTR, False) and raw_fallback_requires_bridge_owner():
                raise _http_bridge_previous_response_owner_unavailable_error() from exc
            if request_state.bridge_soft_capacity_reroute_allowed and _http_bridge_should_attempt_soft_affinity_reroute(
                exc,
                key=bridge_session_key,
                previous_response_id=effective_payload.previous_response_id,
            ):
                _log_http_bridge_event(
                    "internal_soft_affinity_reroute",
                    bridge_session_key,
                    account_id=session.account.id,
                    model=effective_payload.model,
                    detail="reason=bridge_local_pressure",
                    cache_key_family=bridge_session_key.affinity_kind,
                    model_class=_extract_model_class(effective_payload.model) if effective_payload.model else None,
                    owner_check_applied=False,
                )
                reroute_key = _HTTPBridgeSessionKey(
                    "internal_soft_affinity_reroute",
                    f"{bridge_session_key.affinity_kind}:{uuid4().hex}",
                    bridge_session_key.api_key_id,
                    strength="soft",
                )
                while True:
                    try:
                        reroute_session = await self._get_or_create_http_bridge_session(
                            reroute_key,
                            headers=dict(session_creation_headers),
                            affinity=_AffinityPolicy(),
                            api_key=api_key,
                            request_model=effective_payload.model,
                            idle_ttl_seconds=_effective_http_bridge_idle_ttl_seconds(
                                affinity=_AffinityPolicy(),
                                idle_ttl_seconds=idle_ttl_seconds,
                                codex_idle_ttl_seconds=codex_idle_ttl_seconds,
                                prompt_cache_idle_ttl_seconds=prompt_cache_idle_ttl_seconds,
                            ),
                            max_sessions=max_sessions,
                            previous_response_id=None,
                            gateway_safe_mode=runtime_config.gateway_safe_mode,
                            request_service_tier=request_state.requested_service_tier,
                            allow_forward_to_owner=False,
                            forwarded_request=forwarded_request,
                            durable_lookup=None,
                            request_stage=request_state.request_stage,
                            preferred_account_id=None,
                            request_usage_budget=request_state.request_usage_budget,
                            request_deadline=request_deadline,
                            exclude_account_ids=request_state.excluded_account_ids or None,
                            deferred_account_backoff_lifecycle=request_state.deferred_account_backoff_lifecycle,
                            defer_account_health_writes=request_state.api_key_reservation is not None,
                        )
                    except ProxyResponseError as capacity_exc:
                        wait_plan = _http_bridge_capacity_wait_plan(
                            capacity_exc, request_deadline=request_deadline, now=clock.monotonic()
                        )
                        if wait_plan is None:
                            raise
                        bounded_wait_seconds, account_capacity_wait_seconds, message = wait_plan
                        logger.info(
                            "Waiting for an account to recover before retrying HTTP bridge soft reroute session "
                            "request_id=%s model=%s sleep_seconds=%.1f recovery_hint_seconds=%.1f error=%s",
                            request_id,
                            effective_payload.model,
                            bounded_wait_seconds,
                            account_capacity_wait_seconds,
                            message,
                        )
                        async for line in _iter_account_capacity_wait_sse(
                            request_id=request_id,
                            reason=message,
                            sleep_seconds=bounded_wait_seconds,
                            emit_keepalives=not propagate_http_errors,
                            request_state=request_state,
                            scheduler=scheduler,
                            clock=clock,
                        ):
                            yield line
                        if clock.monotonic() >= request_deadline:
                            raise
                        continue
                    break
                retry_events: AsyncGenerator[str, None] = self._stream_http_bridge_session_events(
                    reroute_session,
                    request_state=request_state,
                    text_data=text_data,
                    queue_limit=queue_limit,
                    propagate_http_errors=propagate_http_errors,
                    downstream_turn_state=downstream_turn_state,
                    request_deadline=request_deadline,
                )
                request_state.bridge_soft_capacity_reroute_allowed = False
                try:
                    async for event_block in retry_events:
                        yield event_block
                finally:
                    try:
                        await retry_events.aclose()
                    except Exception:
                        pass
                return
            explicit_previous_response_rejection = (
                effective_payload.previous_response_id is not None or request_state.previous_response_id is not None
            ) and _http_bridge_is_explicit_previous_response_rejection(exc)
            if explicit_previous_response_rejection and (
                request_state.replay_count > 0
                or request_state.response_event_count > 0
                or request_state.downstream_visible
            ):
                raise ProxyResponseError(
                    502,
                    openai_error(
                        "bridge_continuity_persistence_failed",
                        "A prior HTTP response replay has an ambiguous outcome; retry later.",
                    ),
                ) from exc
            verified_stale_anchor_operation_fenced = _http_bridge_verified_stale_anchor_replay_is_operation_fenced(
                session, request_state
            )
            is_context_overflow = _http_bridge_is_context_overflow_error(exc)
            should_rollover_after_context_overflow = _http_bridge_should_rollover_after_context_overflow(
                exc,
                key=bridge_session_key,
            )
            should_attempt_previous_response_recovery = (
                effective_payload.previous_response_id is not None or request_state.previous_response_id is not None
            ) and _http_bridge_should_attempt_local_previous_response_recovery(exc)
            untrimmed_replay_safety_input = untrimmed_effective_payload.replay_safety_input()
            rejected_anchor_id = request_state.previous_response_id
            rejected_anchor_pending_tool_calls: Mapping[str, str] | None = None
            rejected_anchor_manifest_resolved = False
            rejected_anchor_stored_count = store_context_trimmed_prefix_count
            rejected_anchor_prefix_valid = True
            if (
                explicit_previous_response_rejection
                and request_state.proxy_injected_previous_response_id
                and not request_state.anchor_advanced_from_completed_operation
                and payload.previous_response_id is None
                and not request_state.downstream_visible
                and store_context_trim_applied
                and rejected_anchor_id is not None
            ):
                if (
                    durable_lookup is not None
                    and durable_lookup.latest_response_id is not None
                    and durable_lookup.latest_response_id == rejected_anchor_id
                ):
                    rejected_anchor_pending_tool_calls = durable_lookup.latest_pending_tool_calls
                    rejected_anchor_manifest_resolved = True
                elif stored_response_id is not None and stored_response_id == rejected_anchor_id:
                    rejected_anchor_pending_tool_calls = stored_pending_tool_calls
                    rejected_anchor_manifest_resolved = True
                else:
                    lookup_targets = getattr(self._durable_bridge, "lookup_request_targets", None)
                    if callable(lookup_targets):
                        try:
                            refreshed_anchor_lookup = await lookup_targets(
                                session_key_kind=bridge_session_key.affinity_kind,
                                session_key_value=bridge_session_key.affinity_key,
                                api_key_id=bridge_session_key.api_key_id,
                                turn_state=None,
                                session_header=None,
                                previous_response_id=rejected_anchor_id,
                            )
                        except Exception:
                            logger.warning(
                                "Failed to refresh durable pending tool manifest after anchor rebind",
                                exc_info=True,
                            )
                            refreshed_anchor_lookup = None
                        if (
                            refreshed_anchor_lookup is not None
                            and refreshed_anchor_lookup.latest_response_id == rejected_anchor_id
                            and refreshed_anchor_lookup.account_id in (None, session.account.id)
                        ):
                            rejected_anchor_pending_tool_calls = refreshed_anchor_lookup.latest_pending_tool_calls
                            rejected_anchor_manifest_resolved = True
                            if refreshed_anchor_lookup.latest_input_item_count is not None:
                                rejected_anchor_stored_count = refreshed_anchor_lookup.latest_input_item_count
                                if refreshed_anchor_lookup.latest_input_full_fingerprint is not None:
                                    rejected_anchor_prefix_valid = _input_prefix_matches_stored_context(
                                        untrimmed_replay_safety_input,
                                        stored_count=rejected_anchor_stored_count,
                                        stored_fingerprint=refreshed_anchor_lookup.latest_input_full_fingerprint,
                                    )
            proxy_injected_same_owner_full_history = bool(
                request_state.proxy_injected_previous_response_id
                and not request_state.anchor_advanced_from_completed_operation
                and payload.previous_response_id is None
                and not request_state.downstream_visible
                and store_context_trim_applied
                and rejected_anchor_manifest_resolved
                and rejected_anchor_prefix_valid
                and isinstance(untrimmed_replay_safety_input, list)
                and responses_untrimmed_suffix_has_same_owner_full_history_context(
                    cast(list[JsonValue], untrimmed_replay_safety_input),
                    stored_count=rejected_anchor_stored_count,
                    pending_tool_calls=rejected_anchor_pending_tool_calls,
                )
            )
            previous_response_rejected_same_owner_full_resend = bool(
                explicit_previous_response_rejection
                and verified_stale_anchor_operation_fenced
                and not request_state.anchor_advanced_from_completed_operation
                and request_state.response_event_count == 0
                and request_state.replay_count == 0
                and (
                    durable_full_resend_retains_required_context()
                    or proxy_injected_same_owner_full_history
                    or (
                        durable_full_resend_proof is not None
                        and durable_full_resend_proof.matches(payload, durable_lookup)
                        and durable_lookup is not None
                        and durable_lookup.account_id == session.account.id
                    )
                )
            )
            previous_response_rejected_full_resend = (
                explicit_previous_response_rejection
                and verified_stale_anchor_operation_fenced
                and not request_state.anchor_advanced_from_completed_operation
                and request_state.response_event_count == 0
                and request_state.replay_count == 0
                and durable_full_resend_allows_account_neutral_replay()
            )
            previous_response_rejected_full_resend_without_operation_fence = bool(
                explicit_previous_response_rejection
                and not verified_stale_anchor_operation_fenced
                and not request_state.anchor_advanced_from_completed_operation
                and request_state.response_event_count == 0
                and request_state.replay_count == 0
                and (
                    durable_full_resend_retains_required_context()
                    or proxy_injected_same_owner_full_history
                    or (
                        durable_full_resend_proof is not None
                        and durable_full_resend_proof.matches(payload, durable_lookup)
                        and durable_lookup is not None
                        and durable_lookup.account_id == session.account.id
                    )
                )
            )
            should_attempt_context_overflow_fresh_turn_recovery = (
                is_context_overflow
                and (
                    effective_payload.previous_response_id is not None or request_state.previous_response_id is not None
                )
                and bridge_session_key.strength != "hard"
            )
            if (
                not should_attempt_previous_response_recovery
                and not should_rollover_after_context_overflow
                and not should_attempt_context_overflow_fresh_turn_recovery
            ):
                if is_context_overflow:
                    _log_http_bridge_event(
                        "context_overflow_no_rollover",
                        bridge_session_key,
                        account_id=None,
                        model=effective_payload.model,
                        detail="outcome=preserve_hard_affinity_session",
                        cache_key_family=bridge_session_key.affinity_kind,
                        model_class=_extract_model_class(effective_payload.model) if effective_payload.model else None,
                        owner_check_applied=True,
                    )
                raise

            if previous_response_rejected_full_resend_without_operation_fence:
                raise ProxyResponseError(
                    502,
                    openai_error(
                        "bridge_continuity_persistence_failed",
                        "HTTP response recovery operation fence is unavailable; retry the request.",
                    ),
                ) from exc
            if should_attempt_context_overflow_fresh_turn_recovery:
                if PROMETHEUS_AVAILABLE and bridge_durable_recover_total is not None:
                    bridge_durable_recover_total.labels(path="context_overflow_fresh_turn").inc()
                _log_http_bridge_event(
                    "context_overflow_fresh_turn_recover",
                    bridge_session_key,
                    account_id=None,
                    model=effective_payload.model,
                    detail="outcome=retry_without_previous_response_id",
                    cache_key_family=bridge_session_key.affinity_kind,
                    model_class=_extract_model_class(effective_payload.model) if effective_payload.model else None,
                    owner_check_applied=True,
                )
                await self._reset_http_bridge_session_after_local_terminal_error(
                    session,
                    error_code="stream_incomplete",
                    error_message=_HTTP_BRIDGE_LOCAL_RESET_MESSAGE,
                    preserve_error=exc,
                )
                recovery_path = "context_overflow_fresh_turn"
                retry_payload = _http_bridge_payload_without_previous_response_id(untrimmed_effective_payload)
                retry_previous_response_id = None
                retry_request_stage = "context_overflow_recover"
                retry_preferred_account_id = None
                allow_previous_response_recovery_rebind = False
            elif should_rollover_after_context_overflow:
                _log_http_bridge_event(
                    "context_overflow_rollover",
                    bridge_session_key,
                    account_id=None,
                    model=effective_payload.model,
                    detail="outcome=close_session_after_context_length_exceeded",
                    cache_key_family=bridge_session_key.affinity_kind,
                    model_class=_extract_model_class(effective_payload.model) if effective_payload.model else None,
                    owner_check_applied=True,
                )
                await self._reset_http_bridge_session_after_local_terminal_error(
                    session,
                    error_code="stream_incomplete",
                    error_message=_HTTP_BRIDGE_LOCAL_RESET_MESSAGE,
                    preserve_error=exc,
                )
                raise
            elif previous_response_rejected_full_resend:
                await capture_verified_stale_anchor_circuit_generation(session)
                capture_verified_stale_anchor_quarantine_generation(session)
                await reset_previous_response_recovery_operation_spool(session, request_state)
                await clear_denied_proxy_anchor_on_replacement_session(session, request_state)
                await self._reset_http_bridge_session_after_local_terminal_error(
                    session,
                    error_code="stream_incomplete",
                    error_message=_HTTP_BRIDGE_LOCAL_RESET_MESSAGE,
                    probe_owner=request_state,
                    preserve_error=exc,
                    # Only a proxy-injected anchor is proxy continuity
                    # evidence. A client-supplied stale anchor must not
                    # release the active probe lease or alter circuit state.
                    proxy_continuity_loss_detail=(
                        "previous_response_not_found" if request_state.proxy_injected_previous_response_id else None
                    ),
                )
                switch_to_account_neutral_replay(
                    event="previous_response_recover_fresh_resend",
                    detail="outcome=stale_anchor_rejected_account_neutral_replay",
                    preserve_operation=True,
                )
                recovery_path = "local_previous_response_fresh_replay"
                retry_payload = effective_payload
                retry_previous_response_id = None
                retry_request_stage = "stale_anchor_recover"
                retry_preferred_account_id = None
                allow_previous_response_recovery_rebind = False
            elif previous_response_rejected_same_owner_full_resend:
                # The owner-pinned replacement does not bypass the source
                # circuit: its unique internal key avoids that admission path.
                # Retain the origin key only for independent quarantine cleanup.
                verified_stale_anchor_circuit_key = session.key
                capture_verified_stale_anchor_quarantine_generation(session)
                if PROMETHEUS_AVAILABLE and bridge_durable_recover_total is not None:
                    bridge_durable_recover_total.labels(path="local_previous_response_same_owner_fresh_replay").inc()
                _log_http_bridge_event(
                    "previous_response_recover_same_owner_fresh_resend",
                    bridge_session_key,
                    account_id=session.account.id,
                    model=effective_payload.model,
                    detail="outcome=stale_anchor_rejected_same_owner_unanchored_replay",
                    cache_key_family=bridge_session_key.affinity_kind,
                    model_class=_extract_model_class(effective_payload.model) if effective_payload.model else None,
                    owner_check_applied=True,
                )
                retry_payload = _http_bridge_payload_without_previous_response_id(untrimmed_effective_payload)
                retry_injected_input = _http_bridge_interrupted_tool_outputs_input(
                    session,
                    payload=retry_payload,
                    request_id=request_id,
                )
                if retry_injected_input is not None:
                    retry_payload = retry_payload.model_copy(update={"input": retry_injected_input})
                retry_preferred_account_id = request_state.preferred_account_id or session.account.id
                bridge_session_key = _HTTPBridgeSessionKey(
                    "internal_request_parallel",
                    f"stale-owner-replay:{uuid4().hex}",
                    bridge_session_key.api_key_id,
                )
                await reset_previous_response_recovery_operation_spool(session, request_state)
                await clear_denied_proxy_anchor_on_replacement_session(session, request_state)
                await self._reset_http_bridge_session_after_local_terminal_error(
                    session,
                    error_code="stream_incomplete",
                    error_message=_HTTP_BRIDGE_LOCAL_RESET_MESSAGE,
                    probe_owner=request_state,
                    preserve_error=exc,
                    # Preserve raw/client-supplied rejection provenance. Only
                    # an anchor injected by this bridge may return a probe as
                    # proxy-side continuity loss.
                    proxy_continuity_loss_detail=(
                        "previous_response_not_found" if request_state.proxy_injected_previous_response_id else None
                    ),
                )
                recovery_path = "local_previous_response_same_owner_fresh_replay"
                retry_previous_response_id = None
                retry_request_stage = "stale_anchor_recover"
                allow_previous_response_recovery_rebind = False
            else:
                if PROMETHEUS_AVAILABLE and bridge_durable_recover_total is not None:
                    bridge_durable_recover_total.labels(path="local_previous_response_error").inc()
                await reset_previous_response_recovery_operation_spool(
                    session,
                    request_state,
                    required=False,
                )
                _log_http_bridge_event(
                    "previous_response_recover_local",
                    bridge_session_key,
                    account_id=None,
                    model=effective_payload.model,
                    detail="outcome=local_rebind_after_local_error",
                    cache_key_family=bridge_session_key.affinity_kind,
                    model_class=_extract_model_class(effective_payload.model) if effective_payload.model else None,
                    owner_check_applied=True,
                )
                await self._reset_http_bridge_session_after_local_terminal_error(
                    session,
                    error_code="stream_incomplete",
                    error_message=_HTTP_BRIDGE_LOCAL_RESET_MESSAGE,
                    preserve_error=exc,
                )
                recovery_path = "local_previous_response_error"
                retry_previous_response_id = request_state.previous_response_id
                retry_payload = effective_payload
                if retry_payload.previous_response_id != retry_previous_response_id:
                    if retry_previous_response_id is None:
                        raise ProxyResponseError(
                            502,
                            openai_error(
                                "bridge_continuity_persistence_failed",
                                "HTTP response recovery anchor mismatch; retry the request.",
                            ),
                        ) from exc
                    retry_payload = retry_payload.model_copy(
                        update={"previous_response_id": retry_previous_response_id}
                    )
                # The failed session object still carries the pending
                # tool-call state recorded for its last completed response,
                # so re-run synthetic interrupted-output injection for the
                # anchored recovery payload; ``effective_payload`` alone
                # would drop the outputs injected into ``submit_payload``
                # and reintroduce the upstream missing-tool-output failure.
                retry_injected_input = _http_bridge_interrupted_tool_outputs_input(
                    session,
                    payload=retry_payload,
                    request_id=request_id,
                )
                if retry_injected_input is not None:
                    retry_payload = retry_payload.model_copy(update={"input": retry_injected_input})
                if explicit_previous_response_rejection and _http_bridge_session_key_has_poisoned_anchor(
                    self, bridge_session_key
                ):
                    # An explicit rejection alone does not prove the anchor is
                    # dead: it can mean this session simply was not its owner,
                    # which is why #1830's recovery rebinds and deliberately
                    # retries the SAME anchor on the fresh session. Only once
                    # the retry circuit has opened on repeated eventless
                    # poison-class failures and quarantined the key is the
                    # anchor proven dead rather than merely mis-bound. The
                    # quarantine registry is shared with the wedged-reattach
                    # and repeated-eventless fences, which say nothing about
                    # the anchor, so this asks for the poison reason and not
                    # merely for an active window.
                    #
                    # At that point re-attaching guarantees the retry repeats
                    # the rejection — live, a reattach loop against a dead
                    # anchor and a burst of client-visible 503s. But every
                    # request shape that reaches this fallthrough has already
                    # failed the proven full-resend and operation-fence
                    # checks of the branches above, so its payload does not
                    # retain the anchor's context: stripping the anchor here
                    # would replay a delta-only continuation as a
                    # context-free request, which the responses-api-compat
                    # spec forbids ("a genuine delta-only continuation MUST
                    # still receive the durable anchor"), and the durable
                    # layer stores input fingerprints, not items, so the
                    # proxy cannot rebuild the context either. The only
                    # honest terminal is the upstream's own explicit
                    # rejection: surface it, let the funnels settle the
                    # circuit (an explicit rejection is not poison-class, so
                    # this cannot re-open it), and leave recovery to the
                    # client, which is the only party holding the history.
                    _log_http_bridge_event(
                        "previous_response_poisoned_anchor_fail_fast",
                        bridge_session_key,
                        account_id=None,
                        model=effective_payload.model,
                        detail="outcome=explicit_rejection_propagated",
                        cache_key_family=bridge_session_key.affinity_kind,
                        model_class=_extract_model_class(effective_payload.model) if effective_payload.model else None,
                        owner_check_applied=True,
                    )
                    raise ProxyResponseError(
                        exc.status_code if 400 <= exc.status_code < 500 else 404,
                        openai_error(
                            "bridge_previous_response_not_found",
                            "The previous response referenced by this request no longer "
                            "exists upstream; resend the full conversation history or "
                            "start a new conversation.",
                        ),
                    ) from exc
                retry_previous_response_id = request_state.previous_response_id
                retry_request_stage = "reattach"
                retry_preferred_account_id = request_state.preferred_account_id
                allow_previous_response_recovery_rebind = True

            try:
                while True:
                    try:
                        session = await self._get_or_create_http_bridge_session(
                            bridge_session_key,
                            headers=dict(session_creation_headers),
                            affinity=affinity,
                            api_key=api_key,
                            request_model=retry_payload.model,
                            request_service_tier=request_state.requested_service_tier,
                            idle_ttl_seconds=_effective_http_bridge_idle_ttl_seconds(
                                affinity=affinity,
                                idle_ttl_seconds=idle_ttl_seconds,
                                codex_idle_ttl_seconds=codex_idle_ttl_seconds,
                                prompt_cache_idle_ttl_seconds=prompt_cache_idle_ttl_seconds,
                            ),
                            max_sessions=max_sessions,
                            previous_response_id=retry_previous_response_id,
                            gateway_safe_mode=runtime_config.gateway_safe_mode,
                            allow_forward_to_owner=False,
                            forwarded_request=False,
                            allow_previous_response_recovery_rebind=allow_previous_response_recovery_rebind,
                            session_header_fallback_key=session_header_fallback_key,
                            durable_lookup=durable_lookup,
                            request_stage=retry_request_stage,
                            preferred_account_id=retry_preferred_account_id,
                            preferred_account_has_continuity_provenance=preferred_account_has_continuity_provenance,
                            fallback_on_preferred_account_unavailable=not (
                                file_required_preferred_account
                                or (
                                    recovery_path == "local_previous_response_same_owner_fresh_replay"
                                    and retry_preferred_account_id is not None
                                )
                            ),
                            request_usage_budget=estimate_api_key_request_usage(retry_payload),
                            request_deadline=request_deadline,
                            exclude_account_ids=request_state.excluded_account_ids or None,
                            deferred_account_backoff_lifecycle=request_state.deferred_account_backoff_lifecycle,
                            defer_account_health_writes=request_state.api_key_reservation is not None,
                        )
                    except ProxyResponseError as capacity_exc:
                        wait_plan = _http_bridge_capacity_wait_plan(
                            capacity_exc, request_deadline=request_deadline, now=clock.monotonic()
                        )
                        if wait_plan is None:
                            raise
                        bounded_wait_seconds, account_capacity_wait_seconds, message = wait_plan
                        logger.info(
                            "Waiting for an account to recover before retrying HTTP bridge local recovery session "
                            "request_id=%s model=%s sleep_seconds=%.1f recovery_hint_seconds=%.1f path=%s error=%s",
                            request_id,
                            retry_payload.model,
                            bounded_wait_seconds,
                            account_capacity_wait_seconds,
                            recovery_path,
                            message,
                        )
                        async for line in _iter_account_capacity_wait_sse(
                            request_id=request_id,
                            reason=message,
                            sleep_seconds=bounded_wait_seconds,
                            emit_keepalives=not propagate_http_errors,
                            request_state=request_state,
                            scheduler=scheduler,
                            clock=clock,
                        ):
                            yield line
                        if clock.monotonic() >= request_deadline:
                            raise
                        continue
                    break
            except BaseException:
                raise
            _record_bridge_reattach(path=recovery_path, outcome="success")

            local_recovery_scope_id = ensure_request_scope_id() if original_request_unanchored else None
            if local_recovery_scope_id is not None:
                _reserve_http_bridge_unanchored_handoff(
                    session,
                    request_scope_id=local_recovery_scope_id,
                )
            retry_request_state: _WebSocketRequestState | None = None
            retry_unowned_lifecycle: _DeferredAccountBackoffLifecycle | None = None
            try:
                retry_api_key_reservation = api_key_reservation
                retry_reservation_reacquired = False
                if api_key is not None and api_key_reservation is not None:
                    retry_api_key_reservation = await self._reserve_websocket_api_key_usage(
                        api_key,
                        request_model=retry_payload.model,
                        request_service_tier=_normalize_service_tier_value(
                            dict(retry_payload.to_payload()).get("service_tier"),
                        ),
                        request_usage_budget=estimate_api_key_request_usage(retry_payload),
                    )
                    retry_reservation_reacquired = True
                    retry_unowned_lifecycle = begin_bridge_lifecycle(retry_api_key_reservation)

                retry_request_state, retry_text_data = prepare_bridge_request(
                    retry_payload,
                    reservation=retry_api_key_reservation,
                )
                if projected_client_history_checkpoint:
                    apply_client_history_checkpoint(retry_request_state)
                if recovery_path == "local_previous_response_same_owner_fresh_replay":
                    # Completion must remember the client's full history, not the sanitized retry input.
                    retry_request_state.input_item_count = raw_input_count
                    retry_request_state.input_full_fingerprint = raw_input_fingerprint
                local_previous_response_recovery = recovery_path in {
                    "local_previous_response_error",
                    "local_previous_response_fresh_replay",
                    "local_previous_response_same_owner_fresh_replay",
                }
                # A recovery request is the one bounded server-side replay;
                # prevent a second cooldown bypass if this fresh socket also
                # fails before response.created.
                if local_previous_response_recovery:
                    retry_request_state.replay_count = max(1, request_state.replay_count + 1)
                retry_request_state.verified_stale_anchor_replay = recovery_path in {
                    "local_previous_response_fresh_replay",
                    "local_previous_response_same_owner_fresh_replay",
                }
                if retry_request_state.verified_stale_anchor_replay:
                    retry_request_state.verified_stale_anchor_retry_circuit_generation_captured = (
                        verified_stale_anchor_generation_captured
                    )
                    retry_request_state.verified_stale_anchor_retry_circuit_key = verified_stale_anchor_circuit_key
                    retry_request_state.verified_stale_anchor_retry_circuit_generation = (
                        verified_stale_anchor_generation
                    )
                    retry_request_state.verified_stale_anchor_quarantine_generation = (
                        verified_stale_anchor_quarantine_generation
                    )
                    retry_request_state.verified_stale_anchor_quarantine_local_failure_fence = (
                        verified_stale_anchor_quarantine_local_failure_fence
                    )
                # Keep the durable operation identity attached to the
                # server-owned recovery attempt. Re-registering the same
                # fingerprint would be interpreted as an already-dispatched
                # unknown operation and suppress the intended one-shot replay.
                retry_request_state.operation_id = request_state.operation_id
                retry_request_state.operation_fingerprint = request_state.operation_fingerprint
                retry_request_state.operation_parent_response_id = request_state.operation_parent_response_id
                retry_request_state.operation_registered = request_state.operation_registered
                retry_request_state.operation_session_id = request_state.operation_session_id
                retry_request_state.operation_owner_epoch = request_state.operation_owner_epoch
                retry_request_state.operation_persisted_response_id = request_state.operation_persisted_response_id
                retry_request_state.operation_rebind_required = request_state.operation_rebind_required
                # An anchored recovery replays the proxy's own anchor, so the
                # retry inherits its provenance. Without this the retry looks
                # client-anchored: diagnostics report
                # ``previous_response_source=client_supplied`` for an id no
                # client sent, ``_http_bridge_request_state_wedged_reattach``
                # cannot recognise the reattach, and an upstream denial of the
                # anchor is not attributable to this proxy. The anchor-free
                # recovery paths carry no anchor at all, so the flag stays
                # false there and cannot describe an id the retry never sends.
                retry_request_state.proxy_injected_previous_response_id = (
                    request_state.proxy_injected_previous_response_id and retry_previous_response_id is not None
                )
                retry_request_state.anchor_advanced_from_completed_operation = (
                    request_state.anchor_advanced_from_completed_operation and retry_previous_response_id is not None
                )
                retry_request_state.denied_proxy_injected_anchor_fence_generation_at_prepare = (
                    request_state.denied_proxy_injected_anchor_fence_generation_at_prepare
                    if retry_request_state.proxy_injected_previous_response_id
                    else None
                )
                retry_request_state.denied_proxy_injected_anchor_fence_was_already_denied = (
                    request_state.denied_proxy_injected_anchor_fence_was_already_denied
                    if retry_request_state.proxy_injected_previous_response_id
                    else False
                )
                retry_request_state.denied_proxy_injected_anchor_fence_response_id = (
                    request_state.denied_proxy_injected_anchor_fence_response_id
                    if retry_request_state.proxy_injected_previous_response_id
                    else None
                )
                retry_request_state.denied_proxy_injected_anchor_fence_request_id = (
                    request_state.denied_proxy_injected_anchor_fence_request_id
                    if retry_request_state.proxy_injected_previous_response_id
                    else None
                )
                # Carried with the flag above, not separately: the anchor's
                # retirability depends on whether the payload it was injected
                # onto was full-resend shaped, and a retry that replays the
                # anchor replays that shape too.
                retry_request_state.proxy_injected_anchor_had_full_resend_payload = (
                    request_state.proxy_injected_anchor_had_full_resend_payload
                    and retry_request_state.proxy_injected_previous_response_id
                )
                if local_previous_response_recovery:
                    # The prior response.failed/error made the operation
                    # terminal. Re-enter record_operation so its owner fence
                    # atomically moves it back to submitted before send.
                    retry_request_state.operation_rebind_required = True
                retry_request_state.enforce_openai_sdk_contract = enforce_openai_sdk_contract
                retry_request_state.affinity_observation = AffinityObservation.retaining_source(
                    inbound_affinity_observation.source, affinity
                )
                _apply_http_bridge_downstream_turn_state(
                    retry_request_state,
                    downstream_turn_state=downstream_turn_state,
                    incoming_turn_state_header=incoming_turn_state_header,
                )
                retry_request_state.downstream_turn_state_synthesized = downstream_turn_state_synthesized
                retry_request_state.transport = _REQUEST_TRANSPORT_HTTP
                retry_request_state.request_stage = retry_request_stage
                retry_request_state.preferred_account_id = retry_preferred_account_id
                retry_request_state.excluded_account_ids.update(request_state.excluded_account_ids)

                if retry_request_state.previous_response_id != retry_previous_response_id:
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "HTTP response recovery anchor mismatch; retry the request.",
                        ),
                    )
                try:
                    parsed_retry_body = json.loads(retry_text_data)
                except (TypeError, json.JSONDecodeError) as parse_exc:
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "HTTP response recovery payload is invalid; retry the request.",
                        ),
                    ) from parse_exc
                if not isinstance(parsed_retry_body, dict) or (
                    "previous_response_id" in parsed_retry_body
                    and parsed_retry_body.get("previous_response_id") != retry_previous_response_id
                ):
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "HTTP response recovery anchor mismatch; retry the request.",
                        ),
                    )

                retry_events: AsyncGenerator[str, None] = self._stream_http_bridge_session_events(
                    session,
                    request_state=retry_request_state,
                    text_data=retry_text_data,
                    queue_limit=queue_limit,
                    propagate_http_errors=propagate_http_errors,
                    downstream_turn_state=downstream_turn_state,
                    request_deadline=request_deadline,
                )
                try:
                    async for event_block in retry_events:
                        yield event_block
                finally:
                    try:
                        await retry_events.aclose()
                    except Exception:
                        pass
            except BaseException:
                if retry_reservation_reacquired and retry_api_key_reservation is not None:
                    retry_lifecycle = (
                        retry_request_state.deferred_account_backoff_lifecycle
                        if retry_request_state is not None
                        else retry_unowned_lifecycle
                    )
                    try:
                        await release_unowned_bridge_lifecycle(retry_lifecycle, retry_request_state)
                    except Exception:
                        logger.warning(
                            "Failed to release local-recovery HTTP bridge reservation",
                            exc_info=True,
                        )
                raise
            finally:
                if local_recovery_scope_id is not None:
                    _release_http_bridge_unanchored_handoff(
                        session,
                        request_scope_id=local_recovery_scope_id,
                    )
        finally:
            if initial_handoff_scope_id is not None:
                _release_http_bridge_unanchored_handoff(
                    initial_handoff_session,
                    request_scope_id=initial_handoff_scope_id,
                )
            try:
                await session_events.aclose()
            except Exception:
                pass

    async def _stream_via_http_bridge(
        self: Any,
        *args: Any,
        **kwargs: Any,
    ) -> AsyncGenerator[str, None]:
        """Run one bridge request and release its process-level anchor pins."""
        request_id = ensure_request_id()
        inner_stream = self._stream_via_http_bridge_impl(
            *args,
            _denied_anchor_request_id=request_id,
            **kwargs,
        )
        try:
            async for event_block in inner_stream:
                yield event_block
        finally:
            try:
                await inner_stream.aclose()
            finally:
                _release_http_bridge_denied_anchor_fences(self, request_id)

    async def _reset_http_bridge_session_after_local_terminal_error(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        error_code: str,
        error_message: str,
        preserve_durable_lease: bool = False,
        probe_owner: object | None = None,
        proxy_continuity_loss_detail: str | None = None,
        preserve_error: BaseException | None = None,
    ) -> None:
        async def cleanup() -> None:
            cleanup_error: BaseException | None = None

            async def run_step(label: str, operation: Awaitable[Any]) -> bool:
                """Keep reset teardown moving after a best-effort step fails."""
                nonlocal cleanup_error
                try:
                    await operation
                    return True
                except (asyncio.CancelledError, Exception) as exc:
                    if cleanup_error is None:
                        cleanup_error = exc
                    logger.warning(
                        "HTTP bridge local reset cleanup step failed step=%s bridge_key=%s",
                        label,
                        _hash_identifier(session.key.affinity_key),
                        exc_info=True,
                    )
                    return False

            async def detach_session() -> None:
                session.closed = True
                async with self._http_bridge_lock:
                    # Pending settlement below may block or fail before
                    # resource close starts. Transfer canonical routing into
                    # detached lifecycle ownership first so capacity,
                    # invalidation, and shutdown continue to see the live
                    # socket and leases throughout that interval.
                    self._detach_http_bridge_session_locked(session.key, expected_session=session)

            async def disarm_pending() -> None:
                async with session.pending_lock:
                    session.queued_request_count = 0
                    if proxy_continuity_loss_detail is not None:
                        for pending_request_state in session.pending_requests:
                            pending_attempt = getattr(pending_request_state, "response_create_attempt", None)
                            if pending_attempt is not None:
                                pending_attempt.disarmed = True

            async def release_probe() -> None:
                await self._release_http_bridge_retry_circuit_half_open(
                    session,
                    detail=proxy_continuity_loss_detail or "continuity_reset",
                    probe_owner=probe_owner,
                    expected_half_open_until=(
                        getattr(probe_owner, "claimed_half_open_until", None) if probe_owner is not None else None
                    ),
                    expected_half_open_generation=(
                        getattr(probe_owner, "claimed_half_open_generation", None) if probe_owner is not None else None
                    ),
                )

            async def detach_disarm_and_release() -> None:
                # A submitter may append an attempt until it observes the same
                # lifecycle state. Keep ownership across detach/disarm/release so
                # reset cannot leave a late undisarmed send behind. Continue
                # cleanup after errors, but return the probe only when both
                # routing detachment and attempt disarming succeeded.
                async with session.lifecycle_lock:
                    detached = await run_step("detach", detach_session())
                    disarmed = await run_step("disarm", disarm_pending())
                    if detached and disarmed and proxy_continuity_loss_detail is not None:
                        await run_step("probe_release", release_probe())

            await run_step("lifecycle_transition", detach_disarm_and_release())

            # Settlement and socket close can await user-facing queues and
            # transport cleanup. They intentionally run after lifecycle
            # ownership is released, but remain inside this shielded cleanup
            # task so cancellation cannot strand the detached session or lease.
            await run_step(
                "pending_settlement",
                self._fail_pending_websocket_requests(
                    account=session.account,
                    account_id_value=session.account.id,
                    pending_requests=session.pending_requests,
                    pending_lock=session.pending_lock,
                    error_code=error_code,
                    error_message=error_message,
                    api_key=None,
                    response_create_gate=session.response_create_gate,
                    penalize_account=False,
                ),
            )
            await run_step(
                "session_close",
                self._close_http_bridge_session(session, release_durable_session=not preserve_durable_lease),
            )
            if cleanup_error is not None:
                raise cleanup_error

        cleanup_task = scheduler_for(self).create_task(
            cleanup(),
            name=f"http-bridge-local-reset-{_hash_identifier(session.key.affinity_key)}",
        )
        try:
            _, cancellation = await _await_task_deferring_cancellation(cleanup_task)
        except BaseException as cleanup_error:
            if preserve_error is None:
                raise
            logger.warning(
                "HTTP bridge local reset cleanup failed; preserving primary error bridge_key=%s",
                _hash_identifier(session.key.affinity_key),
                exc_info=True,
            )
            raise preserve_error from cleanup_error
        if cancellation is not None:
            if preserve_error is not None:
                logger.warning(
                    "HTTP bridge local reset cleanup was cancelled; preserving primary error bridge_key=%s",
                    _hash_identifier(session.key.affinity_key),
                )
                raise preserve_error from cancellation
            raise cancellation

    async def _stream_http_bridge_session_events(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        request_state: _WebSocketRequestState,
        text_data: str,
        queue_limit: int,
        propagate_http_errors: bool,
        downstream_turn_state: str | None,
        request_deadline: float | None = None,
        recovery_journal_fingerprint: str | None = None,
    ) -> AsyncGenerator[str, None]:
        request_state.event_queue_consumer_attaching = True
        scheduler = scheduler_for(self)
        clock = clock_for(self)
        if request_deadline is None:
            request_deadline = request_state.started_at + _http_bridge_request_budget_seconds(_service_get_settings())
        request_state.bridge_request_deadline = request_deadline
        account_neutral_recovery = is_http_bridge_account_neutral_replay(
            kind=session.key.affinity_kind,
            key=session.key.affinity_key,
        )
        request_state.propagate_http_errors = propagate_http_errors

        async def wait_for_reader_close_replay(
            *,
            downstream_response_id: str,
            previous_close_generation: int | None = None,
        ) -> tuple[bool, str | None]:
            # Keep the consumer attached while the reader reconnects, resends,
            # or finishes settling a terminal close.
            while request_state.pending_close_replay or request_state.pending_reader_terminal_settlement:
                if clock.monotonic() >= request_deadline:
                    if request_state.pending_close_replay:
                        recovery = "clean-close" if request_state.pending_close_replay == "clean" else "transport"
                        detail_message = (
                            f"HTTP responses session bridge {recovery} recovery exceeded the request budget"
                        )
                    else:
                        detail_message = "HTTP responses session bridge terminal settlement exceeded the request budget"
                    return (
                        False,
                        format_sse_event(
                            cast(
                                Mapping[str, JsonValue],
                                response_failed_event(
                                    _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
                                    detail_message,
                                    response_id=downstream_response_id,
                                ),
                            )
                        ),
                    )
                await scheduler.sleep(0.01)
            if (
                previous_close_generation is not None
                and request_state.close_replay_generation == previous_close_generation
            ):
                return False, None
            return request_state.close_replay_result is True, None

        async def retry_precreated_for_idle_recovery(
            *,
            downstream_response_id: str,
            after_circuit_cooldown: bool = False,
        ) -> tuple[bool, str | None]:
            if request_state.pending_close_replay:
                retried, terminal_event = await wait_for_reader_close_replay(
                    downstream_response_id=downstream_response_id,
                )
                if retried or terminal_event is not None:
                    return retried, terminal_event
            close_generation = request_state.close_replay_generation
            try:
                retried = await self._retry_http_bridge_precreated_request(session, restart_reader=True)
                # The durable check can yield while the reader claims this close
                # or terminal settlement. Do not mistake an older replay for it.
                if not retried and (
                    request_state.pending_close_replay
                    or request_state.pending_reader_terminal_settlement
                    or request_state.close_replay_generation != close_generation
                ):
                    return await wait_for_reader_close_replay(
                        downstream_response_id=downstream_response_id,
                        previous_close_generation=close_generation,
                    )
                return retried, None
            except UpstreamWebSocketTransportError as exc:
                if PROMETHEUS_AVAILABLE and stream_idle_timeout_total is not None:
                    stream_idle_timeout_total.labels(surface="http_bridge_eventless").inc()
                logger.info(
                    "HTTP bridge eventless recovery retry%s failed with transport error request_id=%s error_code=%s",
                    " after circuit cooldown" if after_circuit_cooldown else "",
                    request_state.request_id,
                    exc.error_code,
                )
                mark_bridge_eventless_failure()
                await record_bridge_eventless_timeout_failure()
                eventless_message = _http_bridge_eventless_timeout_message(
                    session.unmatched_upstream_liveness_count,
                    ambiguous_image_send=_http_bridge_image_send_is_ambiguous(request_state),
                )
                return (
                    False,
                    format_sse_event(
                        cast(
                            Mapping[str, JsonValue],
                            response_failed_event(
                                _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
                                eventless_message,
                                response_id=downstream_response_id,
                            ),
                        )
                    ),
                )

        def continuity_bound_without_safe_replay() -> bool:
            """Do not hold a client stream through a cooldown we cannot use."""
            return _http_bridge_continuity_bound_without_safe_replay(request_state)

        def mark_bridge_eventless_failure() -> None:
            """Record the pre-response-start classification on the request log.

            ``stream_idle_timeout`` describes a stream that started and then
            went quiet for ``stream_idle_timeout_seconds``. Nothing about this
            phase matches that, and stamping request logs with it hid every
            eventless bridge handoff wedge behind an upstream-shaped label.
            """

            if request_state.failure_phase_override is None:
                request_state.failure_phase_override = "bridge"
            if request_state.failure_detail_override is None:
                request_state.failure_detail_override = _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL

        async def record_bridge_eventless_timeout_failure(
            selection: _HTTPBridgeRetryCircuitAttemptSelection | None = None,
        ) -> None:
            if selection is None:
                selection = _http_bridge_retry_circuit_attempt_selection_for_pending_requests((request_state,))
            consecutive_failures = await self._record_http_bridge_retry_circuit_failure_for_attempt_selection(
                session,
                detail=_HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
                selection=selection,
            )
            observed_response_events = max(
                request_state.response_event_count,
                int(
                    request_state.response_id is not None
                    or request_state.latency_response_created_ms is not None
                    or request_state.downstream_visible
                ),
            )
            if observed_response_events > 0 or consecutive_failures is None:
                return

            # Same fenced flow as the idle-recovery exhaustion: the consult
            # applies the circuit threshold and captures the continuity the
            # abandonment fences on, so this retry-transport funnel can
            # neither wait past the opened circuit nor erase continuity a
            # sibling registered during the window. Only the strike above
            # runs before publication; the consult and abandonment run as
            # an owned settlement task the stream finalizer awaits, so a
            # slow durable store never delays the client-visible terminal
            # and a cancellation cannot skip the cleanup.
            async def _transport_consult_and_clear() -> None:
                poison_detail = await self._http_bridge_effective_anchor_poison_detail(
                    session, _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL
                )
                if poison_detail is None:
                    return
                (
                    poison_episode,
                    poison_expected_anchor,
                ) = await self._http_bridge_poison_anchor_clear_owed(
                    session,
                    consecutive_failures=consecutive_failures,
                )
                if poison_episode is None:
                    return
                async with session.pending_lock:
                    eventless_pending_states = list(session.pending_requests)
                durable_cleared = await _abandon_durable_http_bridge_continuity(
                    self,
                    session,
                    detail=poison_detail,
                    settle_circuit=_http_bridge_abandonment_may_settle_circuit(
                        [request_state, *eventless_pending_states]
                    ),
                    expected_continuity=poison_expected_anchor,
                    authorized_episode=poison_episode,
                )
                if durable_cleared:
                    await self._http_bridge_mark_poison_anchor_cleared(session, episode=poison_episode)
                    await self._retire_stale_pending_http_bridge_session(
                        session,
                        detail="repeated_zero_event_idle_timeout",
                        response_events_seen=0,
                        retired_request_count=0,
                    )

            nonlocal idle_settlement_task
            idle_settlement_task = scheduler.create_task(
                _transport_consult_and_clear(),
                name=f"http-bridge-eventless-poison-settlement-{session.durable_session_id}",
            )
            transport_cleanup_tasks = getattr(self, "_background_cleanup_tasks", None)
            if transport_cleanup_tasks is not None:
                transport_cleanup_tasks.add(idle_settlement_task)
                idle_settlement_task.add_done_callback(transport_cleanup_tasks.discard)

        async def startup_continuity_cooldown_terminal_event() -> str | None:
            if (
                session.key.strength != "hard"
                or not continuity_bound_without_safe_replay()
                or request_state.verified_stale_anchor_replay
                or request_state.response_id is not None
                or request_state.response_event_count > 0
            ):
                return None
            retry_cooldown_seconds = await self._http_bridge_precreated_retry_cooldown_seconds(session)
            if retry_cooldown_seconds <= 0:
                return None
            if PROMETHEUS_AVAILABLE and stream_idle_timeout_total is not None:
                stream_idle_timeout_total.labels(surface="http_bridge_eventless").inc()
            _record_continuity_fail_closed(
                surface="http_bridge",
                reason="retry_circuit_cooldown_continuity_bound",
                previous_response_id=request_state.previous_response_id,
                session_id=downstream_turn_state or request_state.session_id,
            )
            mark_bridge_eventless_failure()
            logger.info(
                "HTTP bridge eventless timeout fail-closed before submit without safe replay "
                "request_id=%s retry_after_seconds=%.1f",
                request_state.request_id,
                retry_cooldown_seconds,
            )
            # Session creation precedes this startup admission check (issue
            # #1943).  Retire the opened bridge before returning the terminal
            # cooldown result so no later request reuses its socket — unless
            # another turn (an admitted probe, pending work, a handoff owner)
            # owns it, in which case that owner's lifecycle governs it.  A
            # continuity-bound request never holds the unanchored handoff.
            await self._retire_idle_http_bridge_session_on_cooldown_suppression(
                session,
                owned_unanchored_handoff=False,
            )
            # This path returns before the request is submitted, so the normal
            # detach/finally cleanup cannot settle an API-key reservation.
            # Release it before handing the synthetic terminal event to the
            # non-streaming collector.
            await self._release_websocket_request_state_reservation(request_state)
            request_state.api_key_reservation = None
            if propagate_http_errors:
                if request_state.durable_owner_dead:
                    raise _http_bridge_dead_owner_previous_response_not_found_proxy_error(
                        previous_response_id=_http_bridge_dead_owner_previous_response_id(request_state),
                    )
                block_seconds, block_reason = await self._http_bridge_precreated_retry_block(session)
                suppressed_retry_after = max(1, math.ceil(max(block_seconds, retry_cooldown_seconds)))
                raise ProxyResponseError(
                    503,
                    openai_error(
                        _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
                        # Upstream's honest eventless detail, with the
                        # truthful suppression message naming the timer that
                        # actually refuses the submission.
                        _http_bridge_retry_circuit_suppression_message(block_reason, suppressed_retry_after),
                        error_type="server_error",
                    ),
                    retry_after_seconds=suppressed_retry_after,
                )
            return format_sse_event(
                cast(
                    Mapping[str, JsonValue],
                    _http_bridge_dead_owner_previous_response_not_found_terminal(
                        previous_response_id=_http_bridge_dead_owner_previous_response_id(request_state),
                        response_id=_websocket_downstream_response_id(request_state),
                    )
                    if request_state.durable_owner_dead
                    else response_failed_event(
                        _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
                        _HTTP_BRIDGE_EVENTLESS_COOLDOWN_MESSAGE,
                        response_id=_websocket_downstream_response_id(request_state),
                    ),
                )
            )

        async def detach_downstream_request(*, abandon_upstream: bool = True) -> None:
            with anyio.CancelScope(shield=True):
                request_state.event_queue_consumer_attaching = False
                # The stream is no longer an owner once its generator is
                # closing.  Mark the queue revoked before preserving a raced
                # completed-delivery claim so terminal cleanup can discard
                # unread bytes if terminal bookkeeping aborts.
                _revoke_http_bridge_event_queue(request_state)
                if abandon_upstream:
                    await self._detach_http_bridge_request(session, request_state=request_state)
                else:
                    await self._release_overflowed_http_bridge_downstream_queue(session, request_state=request_state)
                session.last_used_at = clock.monotonic()
                await self._maybe_release_idle_http_bridge_session_lease(session)

        while True:
            startup_terminal_event = await startup_continuity_cooldown_terminal_event()
            if startup_terminal_event is not None:
                yield startup_terminal_event
                return
            try:
                if account_neutral_recovery:
                    await self._submit_http_bridge_request(
                        session,
                        request_state=request_state,
                        text_data=text_data,
                        queue_limit=queue_limit,
                        recovery_turn_state=downstream_turn_state,
                        **(
                            {"recovery_journal_fingerprint": recovery_journal_fingerprint}
                            if recovery_journal_fingerprint is not None
                            else {}
                        ),
                    )
                else:
                    await self._submit_http_bridge_request(
                        session,
                        request_state=request_state,
                        text_data=text_data,
                        queue_limit=queue_limit,
                        **(
                            {"recovery_journal_fingerprint": recovery_journal_fingerprint}
                            if recovery_journal_fingerprint is not None
                            else {}
                        ),
                    )
                lifecycle = request_state.deferred_account_backoff_lifecycle
                if lifecycle is not None:
                    lifecycle.settlement_owned = True
                _signal_propagated_responses_service_cleanup_ready()
            except ProxyResponseError as exc:
                if request_state.bridge_soft_capacity_reroute_allowed:
                    raise
                wait_plan = _http_bridge_capacity_wait_plan(
                    exc, request_deadline=request_deadline, now=clock.monotonic()
                )
                if wait_plan is None:
                    raise
                bounded_wait_seconds, account_capacity_wait_seconds, message = wait_plan
                exc_code, _exc_message = _proxy_error_code_message(exc)
                gate_contention = exc_code == "response_create_gate_timeout"
                if gate_contention and session.closed:
                    # The timed-out attempt retired the session (stuck
                    # pending work); retrying a closed session would commit
                    # a stream and then surface upstream_unavailable. Fail
                    # the startup cleanly instead.
                    raise
                if gate_contention:
                    # A sleeping gate waiter keeps occupying its bridge
                    # queue slot so per-session pending work stays bounded
                    # by the queue limit across retries.
                    async with session.pending_lock:
                        if session.queued_request_count >= queue_limit:
                            raise ProxyResponseError(
                                429,
                                openai_error(
                                    "bridge_queue_full",
                                    "HTTP responses session bridge queue is full",
                                    error_type="rate_limit_error",
                                ),
                            )
                        session.queued_request_count += 1
                logger.info(
                    "Waiting for account capacity before retrying HTTP bridge submit request_id=%s model=%s "
                    "account_id=%s sleep_seconds=%.1f recovery_hint_seconds=%.1f error=%s",
                    request_state.request_id,
                    request_state.model,
                    session.account.id,
                    bounded_wait_seconds,
                    account_capacity_wait_seconds,
                    message,
                )
                try:
                    async for line in _iter_account_capacity_wait_sse(
                        request_id=request_state.request_id,
                        reason=message,
                        sleep_seconds=bounded_wait_seconds,
                        emit_keepalives=not propagate_http_errors,
                        request_state=request_state,
                        scheduler=scheduler,
                        clock=clock,
                    ):
                        yield line
                finally:
                    if gate_contention:
                        async with session.pending_lock:
                            session.queued_request_count = max(0, session.queued_request_count - 1)
                if clock.monotonic() >= request_deadline:
                    raise
                if gate_contention and session.closed:
                    raise
                # Durable hard-turn admission may rewrite the request state
                # with a completed predecessor before a pre-dispatch capacity
                # failure.  Retry the exact rewritten body rather than the
                # stale outer-loop payload, or the next attempt could lose the
                # injected previous_response_id and its continuity anchor.
                text_data = request_state.request_text or text_data
                continue
            except BaseException:
                await detach_downstream_request()
                raise
            break
        try:
            # Terminal cleanup may revoke and detach a pre-consumer queue
            # between submission and this handoff. Keep the assertion inside
            # the cleanup funnel so that race still releases the request
            # ownership before the failure is propagated.
            event_queue = request_state.event_queue
            if event_queue is None:
                if request_state.event_queue_revoked.is_set():
                    await detach_downstream_request()
                    return
                raise AssertionError("HTTP bridge stream reached handoff without an event queue")
            initial_retry_cooldown_seconds = await self._http_bridge_precreated_retry_cooldown_seconds(session)
        except BaseException:
            await detach_downstream_request()
            raise
        if (
            initial_retry_cooldown_seconds > 0
            and session.key.strength == "hard"
            and continuity_bound_without_safe_replay()
            and not request_state.verified_stale_anchor_replay
            and not _http_bridge_idle_replay_has_progress(request_state)
        ):
            if PROMETHEUS_AVAILABLE and stream_idle_timeout_total is not None:
                stream_idle_timeout_total.labels(surface="http_bridge_eventless").inc()
            _record_continuity_fail_closed(
                surface="http_bridge",
                reason="retry_circuit_cooldown_continuity_bound",
                previous_response_id=request_state.previous_response_id,
                session_id=downstream_turn_state or request_state.session_id,
            )
            mark_bridge_eventless_failure()
            logger.info(
                "HTTP bridge eventless timeout fail-closed at startup without safe replay "
                "request_id=%s retry_after_seconds=%.1f",
                request_state.request_id,
                initial_retry_cooldown_seconds,
            )
            ambiguous_image_send = _http_bridge_image_send_is_ambiguous(request_state)
            cooldown_message = _http_bridge_eventless_cooldown_message(ambiguous_image_send=ambiguous_image_send)
            terminal_event = format_sse_event(
                cast(
                    Mapping[str, JsonValue],
                    _http_bridge_dead_owner_previous_response_not_found_terminal(
                        previous_response_id=_http_bridge_dead_owner_previous_response_id(request_state),
                        response_id=_websocket_downstream_response_id(request_state),
                    )
                    if request_state.durable_owner_dead and not ambiguous_image_send
                    else response_failed_event(
                        _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
                        cooldown_message,
                        response_id=_websocket_downstream_response_id(request_state),
                    ),
                )
            )
            # The request was submitted before the durable cooldown refresh,
            # so detach it before returning. This releases the response-create
            # gate, reservation, and pending queue entry while marking the
            # upstream handoff for retirement.
            await detach_downstream_request()
            if propagate_http_errors:
                if request_state.durable_owner_dead and not ambiguous_image_send:
                    raise _http_bridge_dead_owner_previous_response_not_found_proxy_error(
                        previous_response_id=_http_bridge_dead_owner_previous_response_id(request_state),
                    )
                if ambiguous_image_send:
                    raise ProxyResponseError(
                        503, openai_error(_HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL, cooldown_message, "server_error")
                    )
                block_seconds, block_reason = await self._http_bridge_precreated_retry_block(session)
                suppressed_retry_after = max(1, math.ceil(max(block_seconds, initial_retry_cooldown_seconds)))
                raise ProxyResponseError(
                    503,
                    openai_error(
                        _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
                        # Upstream's honest eventless detail, with the
                        # truthful suppression message naming the timer that
                        # actually refuses the submission.
                        _http_bridge_retry_circuit_suppression_message(block_reason, suppressed_retry_after),
                        error_type="server_error",
                    ),
                    retry_after_seconds=suppressed_retry_after,
                )
            yield terminal_event
            return
        idle_settlement_task: asyncio.Task[None] | None = None
        overflow_detach = False
        try:
            if downstream_turn_state is not None and not account_neutral_recovery:
                await self._register_http_bridge_turn_state(
                    session,
                    downstream_turn_state,
                    synthesized=request_state.downstream_turn_state_synthesized,
                )
            _signal_propagated_capacity_startup_ready()
            if request_state.capacity_startup_wait_event is not None:
                request_state.capacity_startup_wait_event.clear()
            if request_state.capacity_startup_ready_event is not None:
                request_state.capacity_startup_ready_event.set()
            # Submission and upstream delivery can run before this generator
            # reaches its queue consumer. Snapshot the queue and publish
            # attachment under the same pending lock used by liveness
            # settlement. A retained revoked queue still owns terminal
            # delivery: its get path waits for terminal publication before
            # returning EOS, so the delayed consumer must attach to it.
            async with session.pending_lock:
                event_queue = request_state.event_queue
                queue_revoked = request_state.event_queue_revoked.is_set()
                if event_queue is not None:
                    request_state.event_queue_consumer_started = True
                    request_state.event_queue_consumer_attaching = False
            if event_queue is None:
                # Terminal cleanup may revoke and detach a pre-consumer queue
                # while the registration/ready awaits above are in flight.
                # Treat that revoked missing queue as the expected terminal
                # handoff, just as the earlier post-submit lookup does.
                if queue_revoked:
                    await detach_downstream_request()
                    return
                raise AssertionError("HTTP bridge stream reached attachment without an event queue")

            yielded_any = False
            keepalive_sent = False
            keepalive_count = 0
            completed_delivery_suppression_logged = False
            circuit_keepalive_waiting = False
            circuit_keepalive_until: float | None = None

            async def completed_delivery_suppresses_idle_timeout(
                *,
                downstream_response_id: str,
                revoke_queue_if_inactive: bool,
                allow_reader_settlement_suppression: bool = True,
            ) -> bool:
                nonlocal completed_delivery_suppression_logged, keepalive_count

                async with session.pending_lock:
                    completed_delivery_scope = request_state.completed_delivery_scope
                    completed_delivery_owns_queue = completed_delivery_scope is not None and (
                        completed_delivery_scope.active or completed_delivery_scope.terminal_enqueued
                    )
                    current_event_queue = request_state.event_queue
                    queue_has_output = current_event_queue is not None and (
                        not current_event_queue.empty()
                        or bool(getattr(current_event_queue, "terminal_pending", False))
                        or bool(getattr(current_event_queue, "terminal_budget_exceeded", False))
                    )
                    reader_owns_settlement = (
                        revoke_queue_if_inactive
                        and allow_reader_settlement_suppression
                        and clock.monotonic() < request_deadline
                        and (
                            request_state.pending_reader_terminal_settlement or bool(request_state.pending_close_replay)
                        )
                    )
                    if completed_delivery_owns_queue or queue_has_output or reader_owns_settlement:
                        keepalive_count = 0
                    elif revoke_queue_if_inactive:
                        # The terminal idle timeout and completed queue claim
                        # share this lock. Revoking the mutable queue here
                        # prevents a later completion from claiming an
                        # orphaned downstream consumer.
                        orphaned_event_queue = request_state.event_queue
                        request_state.event_queue = None
                        request_state.event_queue_revoked.set()
                        discard = getattr(orphaned_event_queue, "discard", None)
                        if callable(discard):
                            discard()

                if completed_delivery_owns_queue and not completed_delivery_suppression_logged:
                    logger.info(
                        "HTTP bridge stream idle timeout suppressed during completed delivery "
                        "request_id=%s response_id=%s elapsed_seconds=%.2f",
                        request_state.request_id,
                        downstream_response_id,
                        max(0.0, clock.monotonic() - request_state.started_at),
                    )
                    completed_delivery_suppression_logged = True
                return completed_delivery_owns_queue or queue_has_output or reader_owns_settlement

            def stream_idle_keepalive(*, downstream_response_id: str) -> str | None:
                nonlocal keepalive_sent, yielded_any

                if (
                    not event_queue.empty()
                    or getattr(event_queue, "terminal_pending", False)
                    or getattr(event_queue, "terminal_budget_exceeded", False)
                ):
                    return None
                if propagate_http_errors and request_state.response_id is None and not circuit_keepalive_waiting:
                    return None
                keepalive_sent = True
                yielded_any = True
                if PROMETHEUS_AVAILABLE and stream_keepalive_sent_total is not None:
                    stream_keepalive_sent_total.labels(surface="http_bridge").inc()
                if request_state.response_id or request_state.replay_downstream_response_id:
                    return format_sse_event(
                        cast(
                            Mapping[str, JsonValue],
                            {
                                "type": "response.in_progress",
                                "response": {
                                    "id": downstream_response_id,
                                    "status": "in_progress",
                                },
                            },
                        )
                    )
                return _codex_keepalive_frame()

            async def budget_exhausted_terminal_event() -> str:
                """Fail closed when live-event retention cannot continue."""

                response_id = _websocket_downstream_response_id(request_state)
                message = "HTTP bridge live event queue byte budget exhausted"
                if propagate_http_errors and not yielded_any:
                    raise ProxyResponseError(
                        503,
                        openai_error("upstream_unavailable", message, error_type="server_error"),
                    )
                return format_sse_event(
                    cast(
                        Mapping[str, JsonValue],
                        response_failed_event(
                            "upstream_unavailable",
                            message,
                            response_id=response_id,
                        ),
                    )
                )

            while True:
                keepalive_interval = getattr(_service_get_settings(), "sse_keepalive_interval_seconds", 10.0)
                if keepalive_interval > 0:
                    settings = _service_get_settings()
                    stream_keepalive_max_count = _stream_keepalive_max_count()
                    stream_idle_timeout_seconds = getattr(
                        settings,
                        "stream_idle_timeout_seconds",
                        keepalive_interval * stream_keepalive_max_count,
                    )
                    response_started = _http_bridge_idle_replay_has_progress(request_state)
                    if response_started:
                        circuit_keepalive_waiting = False
                        circuit_keepalive_until = None
                    # Before response.created the downstream queue is silent by
                    # design, so stream_idle_timeout_seconds does not describe
                    # this phase. Use the named settings-derived pre-response
                    # budget (aligned with the owner-side stuck gate) instead of
                    # the implicit _STREAM_KEEPALIVE_MAX_COUNT * interval
                    # product that used to expire at ~60s under any settings.
                    eventless_budget_seconds = _http_bridge_eventless_budget_seconds(
                        settings,
                        fallback_seconds=keepalive_interval * stream_keepalive_max_count,
                    )
                    max_keepalive_count = (
                        max(
                            stream_keepalive_max_count,
                            math.ceil(max(0.001, stream_idle_timeout_seconds) / keepalive_interval),
                        )
                        if response_started
                        else _http_bridge_eventless_max_keepalive_count(
                            settings,
                            keepalive_interval_seconds=keepalive_interval,
                            floor_count=stream_keepalive_max_count,
                        )
                    )
                    wait_timeout = keepalive_interval
                    if circuit_keepalive_waiting:
                        # Once the circuit is cooling down, wake at the actual
                        # expiry instead of waiting through another full
                        # keepalive interval before checking it again.
                        max_keepalive_count = 1
                        if circuit_keepalive_until is not None:
                            wait_timeout = min(
                                wait_timeout,
                                max(0.001, circuit_keepalive_until - clock.monotonic()),
                            )
                    if not yielded_any and not keepalive_sent:
                        wait_timeout = max(wait_timeout, _http_bridge_startup_keepalive_grace_seconds())
                    try:
                        event_block = await _next_http_bridge_event_block(
                            event_queue, timeout=wait_timeout, scheduler=scheduler
                        )
                    except _HTTPBridgeLiveEventQueueBudgetExceeded:
                        overflow_detach = True
                        yield await budget_exhausted_terminal_event()
                        break
                    except asyncio.TimeoutError:
                        if request_state.account_capacity_waiting:
                            keepalive_count = 0
                            if request_state.account_capacity_wait_suppress_keepalive:
                                continue
                            keepalive_sent = True
                            yielded_any = True
                            downstream_response_id = _websocket_downstream_response_id(request_state)
                            yield format_sse_event(
                                cast(
                                    Mapping[str, JsonValue],
                                    _account_capacity_wait_payload(
                                        request_state,
                                        request_id=request_state.request_id,
                                        reason=request_state.account_capacity_wait_reason,
                                        retry_after_seconds=request_state.account_capacity_wait_retry_after_seconds,
                                        now=clock.monotonic(),
                                    ),
                                )
                            )
                            if request_state.response_id or request_state.replay_downstream_response_id:
                                yield format_sse_event(
                                    cast(
                                        Mapping[str, JsonValue],
                                        {
                                            "type": "response.in_progress",
                                            "response": {
                                                "id": downstream_response_id,
                                                "status": "in_progress",
                                            },
                                        },
                                    )
                                )
                            continue
                        downstream_response_id = _websocket_downstream_response_id(request_state)
                        completed_delivery_in_progress = await completed_delivery_suppresses_idle_timeout(
                            downstream_response_id=downstream_response_id,
                            revoke_queue_if_inactive=False,
                        )
                        if not response_started and _http_bridge_idle_replay_has_progress(request_state):
                            keepalive_count = 0
                            continue
                        if not completed_delivery_in_progress:
                            keepalive_count += 1
                        if not completed_delivery_in_progress and keepalive_count >= max_keepalive_count:
                            timed_out_retry_circuit_attempt_selection = (
                                _http_bridge_retry_circuit_attempt_selection_for_pending_requests((request_state,))
                            )
                            if not response_started:
                                retried = False
                                if not circuit_keepalive_waiting:
                                    retried, terminal_event = await retry_precreated_for_idle_recovery(
                                        downstream_response_id=downstream_response_id,
                                    )
                                    if terminal_event is not None:
                                        if await completed_delivery_suppresses_idle_timeout(
                                            downstream_response_id=downstream_response_id,
                                            revoke_queue_if_inactive=True,
                                            allow_reader_settlement_suppression=False,
                                        ):
                                            keepalive_event = stream_idle_keepalive(
                                                downstream_response_id=downstream_response_id,
                                            )
                                            if keepalive_event is not None:
                                                yield keepalive_event
                                            continue
                                        yield terminal_event
                                        break
                                    if retried:
                                        logger.info(
                                            "HTTP bridge stream idle recovery retried pre-response request_id=%s",
                                            request_state.request_id,
                                        )
                                        keepalive_count = 0
                                        keepalive_sent = False
                                        yielded_any = False
                                        continue
                                    if _http_bridge_idle_replay_has_progress(request_state):
                                        keepalive_count = 0
                                        continue
                                retry_cooldown_seconds = await self._http_bridge_precreated_retry_cooldown_seconds(
                                    session
                                )
                                if _http_bridge_idle_replay_has_progress(request_state):
                                    keepalive_count = 0
                                    continue
                                fresh_replay_is_safe = bool(
                                    request_state.fresh_upstream_request_is_retry_safe
                                    and request_state.fresh_upstream_request_text
                                )
                                continuity_bound = continuity_bound_without_safe_replay()
                                ambiguous_image_send = _http_bridge_image_send_is_ambiguous(request_state)
                                if retry_cooldown_seconds > 0 and (
                                    continuity_bound or (session.key.strength == "hard" and not fresh_replay_is_safe)
                                ):
                                    if await completed_delivery_suppresses_idle_timeout(
                                        downstream_response_id=downstream_response_id,
                                        revoke_queue_if_inactive=True,
                                    ):
                                        keepalive_event = stream_idle_keepalive(
                                            downstream_response_id=downstream_response_id,
                                        )
                                        if keepalive_event is not None:
                                            yield keepalive_event
                                        continue
                                    if PROMETHEUS_AVAILABLE and stream_idle_timeout_total is not None:
                                        stream_idle_timeout_total.labels(surface="http_bridge_eventless").inc()
                                    _record_continuity_fail_closed(
                                        surface="http_bridge",
                                        reason=(
                                            "retry_circuit_cooldown_continuity_bound"
                                            if continuity_bound
                                            else "retry_circuit_cooldown_no_safe_replay"
                                        ),
                                        previous_response_id=request_state.previous_response_id,
                                        session_id=downstream_turn_state or request_state.session_id,
                                    )
                                    mark_bridge_eventless_failure()
                                    logger.info(
                                        "HTTP bridge eventless timeout fail-closed without safe replay "
                                        "request_id=%s retry_after_seconds=%.1f continuity_bound=%s",
                                        request_state.request_id,
                                        retry_cooldown_seconds,
                                        continuity_bound,
                                    )
                                    cooldown_message = _http_bridge_eventless_cooldown_message(
                                        ambiguous_image_send=ambiguous_image_send
                                    )
                                    yield format_sse_event(
                                        cast(
                                            Mapping[str, JsonValue],
                                            _http_bridge_dead_owner_previous_response_not_found_terminal(
                                                previous_response_id=_http_bridge_dead_owner_previous_response_id(
                                                    request_state
                                                ),
                                                response_id=downstream_response_id,
                                            )
                                            if request_state.durable_owner_dead and not ambiguous_image_send
                                            else response_failed_event(
                                                _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
                                                cooldown_message,
                                                response_id=downstream_response_id,
                                            ),
                                        )
                                    )
                                    break
                                if retry_cooldown_seconds > 0:
                                    retry_cooldown_remaining_budget = max(
                                        0.0,
                                        request_deadline - clock.monotonic(),
                                    )
                                    if retry_cooldown_seconds >= retry_cooldown_remaining_budget:
                                        if await completed_delivery_suppresses_idle_timeout(
                                            downstream_response_id=downstream_response_id,
                                            revoke_queue_if_inactive=True,
                                        ):
                                            keepalive_event = stream_idle_keepalive(
                                                downstream_response_id=downstream_response_id,
                                            )
                                            if keepalive_event is not None:
                                                yield keepalive_event
                                            continue
                                        if PROMETHEUS_AVAILABLE and stream_idle_timeout_total is not None:
                                            stream_idle_timeout_total.labels(surface="http_bridge_eventless").inc()
                                        mark_bridge_eventless_failure()
                                        logger.info(
                                            "HTTP bridge eventless timeout during retry circuit cooldown "
                                            "request_id=%s retry_after_seconds=%.1f remaining_budget_seconds=%.1f",
                                            request_state.request_id,
                                            retry_cooldown_seconds,
                                            retry_cooldown_remaining_budget,
                                        )
                                        cooldown_message = (
                                            "HTTP responses session bridge retry cooldown exceeds the request budget"
                                        )
                                        yield format_sse_event(
                                            cast(
                                                Mapping[str, JsonValue],
                                                response_failed_event(
                                                    _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
                                                    _http_bridge_ambiguous_image_warning(cooldown_message)
                                                    if ambiguous_image_send
                                                    else cooldown_message,
                                                    response_id=downstream_response_id,
                                                ),
                                            )
                                        )
                                        break
                                    circuit_keepalive_waiting = True
                                    keepalive_count = 0
                                    circuit_keepalive_until = clock.monotonic() + retry_cooldown_seconds
                                    if PROMETHEUS_AVAILABLE and http_bridge_retry_circuit_total is not None:
                                        http_bridge_retry_circuit_total.labels(outcome="keepalive").inc()
                                    logger.info(
                                        "HTTP bridge stream waiting during retry circuit cooldown "
                                        "request_id=%s retry_after_seconds=%.1f",
                                        request_state.request_id,
                                        retry_cooldown_seconds,
                                    )
                                else:
                                    was_circuit_keepalive_waiting = circuit_keepalive_waiting
                                    circuit_keepalive_waiting = False
                                    circuit_keepalive_until = None
                                    if was_circuit_keepalive_waiting and not retried:
                                        retried, terminal_event = await retry_precreated_for_idle_recovery(
                                            downstream_response_id=downstream_response_id,
                                            after_circuit_cooldown=True,
                                        )
                                        if terminal_event is not None:
                                            if await completed_delivery_suppresses_idle_timeout(
                                                downstream_response_id=downstream_response_id,
                                                revoke_queue_if_inactive=True,
                                                allow_reader_settlement_suppression=False,
                                            ):
                                                keepalive_event = stream_idle_keepalive(
                                                    downstream_response_id=downstream_response_id,
                                                )
                                                if keepalive_event is not None:
                                                    yield keepalive_event
                                                continue
                                            yield terminal_event
                                            break
                                    if not retried and _http_bridge_idle_replay_has_progress(request_state):
                                        keepalive_count = 0
                                        continue
                                    if retried:
                                        logger.info(
                                            "HTTP bridge stream idle recovery retried after circuit cooldown "
                                            "request_id=%s",
                                            request_state.request_id,
                                        )
                                        keepalive_count = 0
                                        keepalive_sent = False
                                        yielded_any = False
                                        continue
                                    if not retried:
                                        if await completed_delivery_suppresses_idle_timeout(
                                            downstream_response_id=downstream_response_id,
                                            revoke_queue_if_inactive=True,
                                        ):
                                            keepalive_event = stream_idle_keepalive(
                                                downstream_response_id=downstream_response_id,
                                            )
                                            if keepalive_event is not None:
                                                yield keepalive_event
                                            continue
                                        idle_selection = timed_out_retry_circuit_attempt_selection
                                        # The strike precedes the terminal frame (its
                                        # quarantine must cover an immediate resend), but
                                        # the durable clear follows it: publishing first
                                        # keeps a slow durable store from delaying the
                                        # client-visible terminal. The recorded class is
                                        # upstream's distinguishable pre-response
                                        # eventless detail; the fenced consult flow below
                                        # replaces the legacy helper's unfenced
                                        # abandonment at this site.
                                        record_failure = (
                                            self._record_http_bridge_retry_circuit_failure_for_attempt_selection
                                        )
                                        idle_consecutive_failures = await record_failure(
                                            session,
                                            detail=_HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
                                            selection=idle_selection,
                                        )
                                        if PROMETHEUS_AVAILABLE and stream_idle_timeout_total is not None:
                                            stream_idle_timeout_total.labels(surface="http_bridge_eventless").inc()
                                        mark_bridge_eventless_failure()
                                        logger.info(
                                            "HTTP bridge eventless timeout request_id=%s keepalive_count=%s "
                                            "max_keepalive_count=%s eventless_budget_seconds=%.1f "
                                            "unmatched_upstream_liveness=%s",
                                            request_state.request_id,
                                            keepalive_count,
                                            max_keepalive_count,
                                            eventless_budget_seconds,
                                            session.unmatched_upstream_liveness_count,
                                        )
                                        eventless_message = _http_bridge_eventless_timeout_message(
                                            session.unmatched_upstream_liveness_count,
                                            ambiguous_image_send=_http_bridge_image_send_is_ambiguous(request_state),
                                        )

                                        async def _idle_consult_and_clear() -> None:
                                            from app.modules.proxy._service.http_bridge.upstream_events import (
                                                _abandon_durable_http_bridge_continuity,
                                            )

                                            poison_detail = await self._http_bridge_effective_anchor_poison_detail(
                                                session, _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL
                                            )
                                            if poison_detail is None:
                                                return
                                            (
                                                poison_episode,
                                                poison_expected_anchor,
                                            ) = await self._http_bridge_poison_anchor_clear_owed(
                                                session,
                                                consecutive_failures=idle_consecutive_failures,
                                            )
                                            if poison_episode is None:
                                                return
                                            async with session.pending_lock:
                                                idle_pending_states = list(session.pending_requests)
                                            durable_cleared = await _abandon_durable_http_bridge_continuity(
                                                self,
                                                session,
                                                detail=poison_detail,
                                                settle_circuit=_http_bridge_abandonment_may_settle_circuit(
                                                    [request_state, *idle_pending_states]
                                                ),
                                                expected_continuity=poison_expected_anchor,
                                                authorized_episode=poison_episode,
                                            )
                                            if durable_cleared:
                                                await self._http_bridge_mark_poison_anchor_cleared(
                                                    session, episode=poison_episode
                                                )

                                        # Created and registered as an owned cleanup task
                                        # BEFORE the yield: a consumer that closes the
                                        # generator after receiving the terminal frame
                                        # injects GeneratorExit at that yield, and any
                                        # cleanup only started afterwards would never run —
                                        # while the detached request leaves no lifecycle to
                                        # retry the abandonment. The task runs concurrently
                                        # (the frame is not delayed behind the durable
                                        # store) and survives the generator through the
                                        # cleanup registry.
                                        idle_settlement_task = scheduler.create_task(
                                            _idle_consult_and_clear(),
                                            name=f"http-bridge-idle-poison-settlement-{session.durable_session_id}",
                                        )
                                        idle_cleanup_tasks = getattr(self, "_background_cleanup_tasks", None)
                                        if idle_cleanup_tasks is not None:
                                            idle_cleanup_tasks.add(idle_settlement_task)
                                            idle_settlement_task.add_done_callback(idle_cleanup_tasks.discard)
                                        yield format_sse_event(
                                            cast(
                                                Mapping[str, JsonValue],
                                                response_failed_event(
                                                    _HTTP_BRIDGE_EVENTLESS_TIMEOUT_DETAIL,
                                                    eventless_message,
                                                    response_id=downstream_response_id,
                                                ),
                                            )
                                        )
                                        _idle_result, idle_cancellation = await _await_task_deferring_cancellation(
                                            idle_settlement_task
                                        )
                                        if idle_cancellation is not None:
                                            raise idle_cancellation
                                        break
                            elif response_started:
                                if await completed_delivery_suppresses_idle_timeout(
                                    downstream_response_id=downstream_response_id,
                                    revoke_queue_if_inactive=True,
                                ):
                                    keepalive_event = stream_idle_keepalive(
                                        downstream_response_id=downstream_response_id,
                                    )
                                    if keepalive_event is not None:
                                        yield keepalive_event
                                    continue
                                if PROMETHEUS_AVAILABLE and stream_idle_timeout_total is not None:
                                    stream_idle_timeout_total.labels(surface="http_bridge").inc()
                                logger.info(
                                    "HTTP bridge stream idle timeout request_id=%s keepalive_count=%s "
                                    "max_keepalive_count=%s",
                                    request_state.request_id,
                                    keepalive_count,
                                    max_keepalive_count,
                                )
                                yield format_sse_event(
                                    cast(
                                        Mapping[str, JsonValue],
                                        response_failed_event(
                                            "stream_idle_timeout",
                                            "Upstream did not respond within the keepalive window",
                                            response_id=downstream_response_id,
                                        ),
                                    )
                                )
                                break
                        keepalive_event = stream_idle_keepalive(
                            downstream_response_id=downstream_response_id,
                        )
                        if keepalive_event is not None:
                            yield keepalive_event
                        continue
                else:
                    try:
                        event_block = await _next_http_bridge_event_block(
                            event_queue, timeout=None, scheduler=scheduler
                        )
                    except _HTTPBridgeLiveEventQueueBudgetExceeded:
                        overflow_detach = True
                        yield await budget_exhausted_terminal_event()
                        break
                if event_block is None:
                    if getattr(event_queue, "delivery_deadline_exceeded", False) or getattr(
                        event_queue, "terminal_budget_exceeded", False
                    ):
                        overflow_detach = True
                    break
                keepalive_count = 0
                # A real upstream event means the stream is active again; do
                # not carry the pre-response retry-circuit wake mode into the
                # normal response-started idle timeout policy.
                circuit_keepalive_waiting = False
                circuit_keepalive_until = None
                block_payload = parse_sse_data_json(event_block)
                block_event_type = _event_type_from_payload(None, block_payload)
                if request_state.latency_first_token_ms is None:
                    ttft_visible_at = _ttft_event_visible_at(
                        block_event_type, block_payload, request_state.ttft_reasoning_deltas, now=clock.monotonic()
                    )
                    if ttft_visible_at is not None:
                        request_state.latency_first_token_ms = max(
                            0, int((ttft_visible_at - request_state.started_at) * 1000)
                        )
                if not propagate_http_errors and _is_previous_response_not_found_error(
                    code=_normalize_error_code(
                        _websocket_event_error_code(block_event_type, block_payload),
                        _websocket_event_error_type(block_event_type, block_payload),
                    ),
                    param=_websocket_event_error_param(block_event_type, block_payload),
                    message=_websocket_event_error_message(block_event_type, block_payload),
                ):
                    session.upstream_control.reconnect_requested = True
                    request_state.error_http_status_override = 502
                    (
                        event_block,
                        _event,
                        block_payload,
                        block_event_type,
                    ) = _build_rewritten_stream_response_failed_event(
                        response_id=_websocket_downstream_response_id(request_state),
                        error_code="stream_incomplete",
                        # Canonical public masking for an upstream
                        # previous_response_not_found rejection (see
                        # app.modules.proxy.api._mask_previous_response_not_found_error).
                        error_message=PREVIOUS_RESPONSE_STREAM_INCOMPLETE_MESSAGE,
                    )
                if (
                    not yielded_any
                    and propagate_http_errors
                    and block_event_type == "response.failed"
                    and request_state.error_http_status_override is not None
                    and request_state.error_http_status_override >= 400
                ):
                    if request_state.previous_response_not_found_rewritten:
                        raise ProxyResponseError(
                            request_state.error_http_status_override,
                            openai_error(
                                "bridge_previous_response_not_found",
                                PREVIOUS_RESPONSE_STREAM_INCOMPLETE_MESSAGE,
                            ),
                        )
                    raise ProxyResponseError(
                        request_state.error_http_status_override,
                        _openai_error_envelope_from_response_failed_payload(block_payload),
                    )
                if block_event_type == "response.failed" and (
                    getattr(event_queue, "delivery_deadline_exceeded", False)
                    or getattr(event_queue, "terminal_budget_exceeded", False)
                ):
                    overflow_detach = True
                # Carry the parsed payload so the API-layer normalizers reuse
                # it instead of parsing the same block again.
                yield sse_block_with_payload(event_block, block_payload)
                yielded_any = True
        finally:
            with anyio.CancelScope(shield=True):
                if idle_settlement_task is not None and not idle_settlement_task.done():
                    # A consumer closing the generator right after the
                    # terminal idle frame lands here while the settlement is
                    # still consulting. The task survives through the cleanup
                    # registry, but the retirement below releases the durable
                    # owner epoch its abandonment fences on — so the owner
                    # must outlive the settlement, not merely the task.
                    try:
                        await idle_settlement_task
                    except (Exception, asyncio.CancelledError):
                        logger.warning(
                            "HTTP bridge idle poison settlement failed during stream finalization",
                            exc_info=True,
                        )
                await detach_downstream_request(abandon_upstream=not overflow_detach)
