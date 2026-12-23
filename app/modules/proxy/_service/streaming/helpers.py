from __future__ import annotations

import inspect
import json
import sys
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, AsyncIterator, Literal, Mapping, TypedDict, cast

from app.core.balancer import (
    PERMANENT_FAILURE_CODES,
    permanent_failure_code_blocks_routing,
    reauth_reason_blocks_routing,
)
from app.core.balancer.types import ClassifiedFailure, UpstreamError
from app.core.clients import proxy_websocket as core_proxy_websocket
from app.core.clients.files import create_file as core_create_file  # noqa: F401
from app.core.clients.files import finalize_file as core_finalize_file  # noqa: F401
from app.core.clients.http import lease_http_session as lease_http_session  # noqa: F401
from app.core.clients.proxy import (  # noqa: F401  # noqa: F401
    _RESPONSE_CREATE_PASS2_PRESERVE_TAIL,
    ImageFetchSession,
    ProxyResponseError,
    UpstreamProxyRouteTrace,
    _agent_control_tool_output_occurrences,
    _as_image_fetch_session,
    _inline_content_images,
    _inline_input_image_urls,
    _response_create_allows_pass2_slimming,
    _ws_transport_payload_budget_bytes,
    filter_inbound_headers,
    pop_compact_timeout_overrides,
    pop_stream_timeout_overrides,
    pop_transcribe_timeout_overrides,
    push_compact_timeout_overrides,
    push_stream_timeout_overrides,
    push_transcribe_timeout_overrides,
)
from app.core.clients.proxy import CodexControlRequestPrivacyPolicy as CodexControlRequestPrivacyPolicy
from app.core.clients.proxy import CodexControlResponse as CodexControlResponse
from app.core.clients.proxy import codex_control_request as core_codex_control_request  # noqa: F401
from app.core.clients.proxy import compact_responses as core_compact_responses  # noqa: F401
from app.core.clients.proxy import transcribe_audio as core_transcribe_audio  # noqa: F401
from app.core.clients.proxy_websocket import (
    UpstreamWebSocket,
)
from app.core.clock import Clock
from app.core.errors import (
    PREVIOUS_RESPONSE_MALFORMED_PARAM_REASON,
    PREVIOUS_RESPONSE_STREAM_INCOMPLETE_MESSAGE,
    SYNTHETIC_TRANSPORT_FAILURE_CODES,
    SYNTHETIC_TRANSPORT_FAILURE_MARKER,
    OpenAIErrorParam,
    openai_error,
    response_failed_event,
    synthetic_stream_failure_event,
    synthetic_transport_failure_event,
)
from app.core.errors import (
    PREVIOUS_RESPONSE_NOT_FOUND_CODE as PREVIOUS_RESPONSE_NOT_FOUND_CODE,
)
from app.core.errors import (
    PREVIOUS_RESPONSE_NOT_FOUND_MESSAGE as PREVIOUS_RESPONSE_NOT_FOUND_MESSAGE,
)
from app.core.openai.models import OpenAIError, OpenAIEvent, OpenAIResponsePayload, ResponseUsage
from app.core.openai.parsing import classify_event_type, parse_sse_event
from app.core.openai.requests import ResponsesRequest
from app.core.resilience.network_recovery import (
    PROCESS_NETWORK_UNAVAILABLE_CODE,
)
from app.core.types import JsonValue
from app.core.upstream_proxy import ResolvedUpstreamRoute, UpstreamProxyRouteError
from app.core.upstream_proxy.cache import get_upstream_route_cache
from app.core.utils.request_id import get_request_id
from app.core.utils.sse import CODEX_KEEPALIVE_FRAME as CODEX_KEEPALIVE_FRAME  # noqa: F401
from app.core.utils.sse import ParsedSseBlock, extract_sse_event_type, format_sse_event, parse_sse_data_json
from app.core.utils.time import utcnow as utcnow
from app.db.models import (
    Account,
    AccountStatus,  # noqa: F401
)
from app.modules.api_keys.service import ApiKeyData
from app.modules.proxy._load_balancer.overload_backoff import (
    UPSTREAM_OVERLOAD_CODES,
    UPSTREAM_SOFT_OVERLOAD_CODES,
    record_upstream_burst_rejection,
    record_upstream_overload,
)
from app.modules.proxy._service.api_key_usage import (
    _API_KEY_RESERVATION_HEARTBEAT_SECONDS as _API_KEY_RESERVATION_HEARTBEAT_SECONDS,
)
from app.modules.proxy._service.compact import (
    _service_tier_from_compact_payload as _service_tier_from_compact_payload,
)
from app.modules.proxy._service.compact import (
    _sticky_key_for_compact_request as _sticky_key_for_compact_request,
)
from app.modules.proxy._service.compact import (
    _sticky_key_from_compact_payload as _sticky_key_from_compact_payload,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _active_http_bridge_instance_ring as _active_http_bridge_instance_ring,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _build_http_bridge_prewarm_text as _build_http_bridge_prewarm_text,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _durable_bridge_lookup_active_owner as _durable_bridge_lookup_active_owner,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _durable_bridge_lookup_allows_local_reuse as _durable_bridge_lookup_allows_local_reuse,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _effective_http_bridge_idle_ttl_seconds as _effective_http_bridge_idle_ttl_seconds,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _forwarded_http_bridge_session_key as _forwarded_http_bridge_session_key,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _has_http_bridge_response_output_marker as _has_http_bridge_response_output_marker,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_allow_durable_takeover as _http_bridge_allow_durable_takeover,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_can_local_recover_without_ring as _http_bridge_can_local_recover_without_ring,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_can_recover_during_drain as _http_bridge_can_recover_during_drain,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_continuity_lost_error_envelope as _http_bridge_continuity_lost_error_envelope,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_durable_lease_ttl_seconds as _http_bridge_durable_lease_ttl_seconds,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_endpoint_matches_current_instance as _http_bridge_endpoint_matches_current_instance,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_eviction_priority as _http_bridge_eviction_priority,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_has_durable_recovery_anchor as _http_bridge_has_durable_recovery_anchor,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_input_item_type as _http_bridge_input_item_type,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_is_context_overflow_error as _http_bridge_is_context_overflow_error,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_is_previous_response_owner_unavailable as _http_bridge_is_previous_response_owner_unavailable,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_key_strength as _http_bridge_key_strength,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_owner_check_required as _http_bridge_owner_check_required,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_owner_instance as _http_bridge_owner_instance,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_owner_lookup_unavailable_error_envelope as _http_bridge_owner_lookup_unavailable_error_envelope,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_payload_looks_like_full_resend as _http_bridge_payload_looks_like_full_resend,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_payload_without_previous_response_id as _http_bridge_payload_without_previous_response_id,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_precreated_retry_failure_error as _http_bridge_precreated_retry_failure_error,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_previous_response_alias_key as _http_bridge_previous_response_alias_key,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_previous_response_error_envelope as _http_bridge_previous_response_error_envelope,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_request_counts_against_queue as _http_bridge_request_counts_against_queue,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_request_stage as _http_bridge_request_stage,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_requires_cluster_registration as _http_bridge_requires_cluster_registration,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_runtime_config as _http_bridge_runtime_config,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_session_allows_api_key as _http_bridge_session_allows_api_key,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_session_has_visible_requests as _http_bridge_session_has_visible_requests,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_session_matches_preferred_account as _http_bridge_session_matches_preferred_account,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_session_retiring_with_visible_requests as _http_bridge_session_retiring_with_visible_requests,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_session_reusable_for_request as _http_bridge_session_reusable_for_request,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_should_attempt_local_bootstrap_rebind as _http_bridge_should_attempt_local_bootstrap_rebind,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_should_attempt_local_previous_response_recovery,  # noqa: F401
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_should_attempt_soft_affinity_reroute as _http_bridge_should_attempt_soft_affinity_reroute,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_should_rollover_after_context_overflow as _http_bridge_should_rollover_after_context_overflow,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_should_wait_for_registration as _http_bridge_should_wait_for_registration,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_startup_wait_timeout_error as _http_bridge_startup_wait_timeout_error,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _http_bridge_turn_state_alias_key as _http_bridge_turn_state_alias_key,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _is_http_bridge_previous_response_output_item as _is_http_bridge_previous_response_output_item,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _is_missing_durable_bridge_table_error as _is_missing_durable_bridge_table_error,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _log_http_bridge_event as _log_http_bridge_event,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _log_http_bridge_startup_wait_timeout as _log_http_bridge_startup_wait_timeout,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _make_http_bridge_session_key as _make_http_bridge_session_key,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _normalize_http_bridge_error_event as _normalize_http_bridge_error_event,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _normalized_http_bridge_instance_ring as _normalized_http_bridge_instance_ring,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _preferred_http_bridge_reconnect_turn_state as _preferred_http_bridge_reconnect_turn_state,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _record_bridge_drain_recovery_allowed as _record_bridge_drain_recovery_allowed,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _record_bridge_first_turn_timeout as _record_bridge_first_turn_timeout,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _record_bridge_reattach as _record_bridge_reattach,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _trim_http_bridge_previous_response_input_items as _trim_http_bridge_previous_response_input_items,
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
    _is_reasoning_replay_rejection as _is_reasoning_replay_rejection,
)
from app.modules.proxy._service.observability import (
    _maybe_log_proxy_request_payload as _maybe_log_proxy_request_payload,
)
from app.modules.proxy._service.observability import (
    _maybe_log_proxy_request_shape as _maybe_log_proxy_request_shape,
)
from app.modules.proxy._service.observability import (
    _maybe_log_proxy_service_tier_trace as _maybe_log_proxy_service_tier_trace,
)
from app.modules.proxy._service.observability import (
    _observe_terminal_stream_error_frame as _observe_terminal_stream_error_frame,
)
from app.modules.proxy._service.observability import (
    _record_continuity_fail_closed as _record_continuity_fail_closed,
)
from app.modules.proxy._service.observability import (
    _record_continuity_owner_resolution as _record_continuity_owner_resolution,
)
from app.modules.proxy._service.observability import (
    _record_upstream_reasoning_replay_rejection as _record_upstream_reasoning_replay_rejection,
)
from app.modules.proxy._service.observability import (
    _summarize_input as _summarize_input,
)
from app.modules.proxy._service.observability import (
    _tools_hash as _tools_hash,
)
from app.modules.proxy._service.observability import (
    _truncate_identifier as _truncate_identifier,
)
from app.modules.proxy._service.streaming.protocol import _StreamingServiceProtocol
from app.modules.proxy._service.support import (
    _HARD_HTTP_BRIDGE_AFFINITY_KINDS,  # noqa: F401
    _REQUEST_TRANSPORT_WEBSOCKET,  # noqa: F401
    _WEBSOCKET_FULL_REPLAY_WAIT_MIN_ITEMS,  # noqa: F401
    _WEBSOCKET_FULL_REPLAY_WAIT_POLL_SECONDS,  # noqa: F401
    _event_type_from_payload,
    _finalize_ttft_latency_ms,
    _RequestLogFailureMetadata,
    _signal_propagated_capacity_startup_ready,
    _StreamSettlement,
    _TTFTReasoningDeltaState,
    _verbatim_relay_event_type,
    _WebSocketRequestState,
)
from app.modules.proxy._service.support import (
    _HTTPBridgeOwnerForward as _HTTPBridgeOwnerForward,
)
from app.modules.proxy._service.support import (
    _record_websocket_route_metadata as _record_websocket_route_metadata,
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
from app.modules.proxy._service.websocket.helpers import (
    _app_error_to_websocket_event,  # noqa: F401
    _assign_websocket_response_id,  # noqa: F401
    _draining_websocket_request_states,  # noqa: F401
    _find_websocket_request_state_by_response_id,  # noqa: F401
    _is_websocket_previous_response_output_item,  # noqa: F401
    _is_websocket_response_create,  # noqa: F401
    _match_websocket_request_state_for_anonymous_event,  # noqa: F401
    _match_websocket_request_state_for_precreated_terminal_event,  # noqa: F401
    _match_websocket_request_state_for_previous_response_error,  # noqa: F401
    _matching_websocket_request_states_for_missing_tool_output_error,  # noqa: F401
    _matching_websocket_request_states_for_previous_response_error,  # noqa: F401
    _maybe_rewrite_websocket_previous_response_not_found_event,  # noqa: F401
    _parse_websocket_payload,  # noqa: F401
    _pop_matching_websocket_request_states,  # noqa: F401
    _pop_replayable_precreated_websocket_request_state,  # noqa: F401
    _pop_terminal_websocket_request_state,  # noqa: F401
    _prepare_websocket_request_state_for_auth_replay,  # noqa: F401
    _prepare_websocket_request_state_for_visible_output_replay,  # noqa: F401
    _record_websocket_continuity_completion,  # noqa: F401
    _refresh_websocket_request_input_fingerprint_from_text,  # noqa: F401
    _release_websocket_response_create_gate,  # noqa: F401
    _rewrite_websocket_continuity_corruption_event,  # noqa: F401
    _rewrite_websocket_downstream_response_id,  # noqa: F401
    _rewrite_websocket_previous_response_owner_unavailable_event,  # noqa: F401
    _rewrite_websocket_suppressed_duplicate_tool_call_completion_event,  # noqa: F401
    _sanitize_websocket_connect_failure,  # noqa: F401
    _sanitize_websocket_previous_response_error,  # noqa: F401
    _sanitize_websocket_terminal_error_fields,  # noqa: F401
    _serialize_websocket_error_event,  # noqa: F401
    _trim_websocket_previous_response_input_items,  # noqa: F401
    _upstream_websocket_disconnect_message,  # noqa: F401
    _websocket_auth_failure_permanent_code,  # noqa: F401
    _websocket_auth_failure_requires_reauth,  # noqa: F401
    _websocket_auth_request_can_switch_account,  # noqa: F401
    _websocket_client_previous_response_full_resend_is_retry_safe,  # noqa: F401
    _websocket_connect_deadline,  # noqa: F401
    _websocket_continuity_anchor_for_payload,  # noqa: F401
    _websocket_continuity_error_fields,  # noqa: F401
    _websocket_continuity_response_ids,  # noqa: F401
    _websocket_downstream_response_id,  # noqa: F401
    _websocket_event_error_code,  # noqa: F401
    _websocket_event_error_message,  # noqa: F401
    _websocket_event_error_param,  # noqa: F401
    _websocket_event_error_payload,  # noqa: F401
    _websocket_event_error_type,  # noqa: F401
    _websocket_full_resend_conflicts_with_visible_pending,  # noqa: F401
    _websocket_input_item_type,  # noqa: F401
    _websocket_owner_pinned_quota_error_code,  # noqa: F401
    _websocket_precreated_auth_error_code,  # noqa: F401
    _websocket_precreated_retry_error_code,  # noqa: F401
    _websocket_receive_timeout_for_pending_requests,  # noqa: F401
    _websocket_response_id,  # noqa: F401
    _websocket_top_level_error_payload,  # noqa: F401
    _wrapped_websocket_error_event,  # noqa: F401
)
from app.modules.proxy.affinity import (
    _sticky_key_from_session_header,  # noqa: F401
)
from app.modules.proxy.affinity_observation import AffinityObservation
from app.modules.proxy.durable_bridge_coordinator import (
    DurableBridgeLookup as DurableBridgeLookup,
)
from app.modules.proxy.helpers import (
    _normalize_error_code,
    classify_upstream_failure,
    is_account_neutral_safety_policy_rejection,
    is_model_scoped_upstream_rejection,
    is_upstream_model_capacity_error,
    is_upstream_usage_limit_rejection,
    keeps_account_in_the_walk,
)
from app.modules.proxy.http_bridge_forwarding import (
    HTTPBridgeForwardContext as HTTPBridgeForwardContext,
)
from app.modules.proxy.http_bridge_forwarding import (
    OwnerForwardRelayFailure as OwnerForwardRelayFailure,
)
from app.modules.proxy.load_balancer import AccountSelection
from app.modules.usage.updater import UsageUpdater


class _HTTPPhaseLogFields(TypedDict):
    latency_first_token_ms: int | None
    latency_first_upstream_event_ms: int | None
    latency_response_created_ms: int | None


@dataclass(slots=True)
class _HTTPPhaseLatencies:
    first_token_ms: int | None = None
    first_upstream_event_ms: int | None = None
    response_created_ms: int | None = None

    def parse_event(
        self,
        line: str,
        started_at: float,
        observed_at: Callable[[], float],
        pending_reasoning_deltas: dict[tuple[str | None, int | None, int | None], _TTFTReasoningDeltaState],
    ) -> tuple[dict[str, JsonValue] | None, str | None, bool]:
        """Observe pending phases before authorizing a frame's verbatim relay."""
        verbatim_type = _verbatim_relay_event_type(line, self.first_token_ms, pending_reasoning_deltas)
        # A relay header cannot rule out created in the payload. Unicode escapes
        # can encode its key or value, so those candidates still need parsing.
        if (
            self.first_upstream_event_ms is not None
            and verbatim_type is not None
            and (self.response_created_ms is not None or ("response.created" not in line and "\\u" not in line))
        ):
            return None, verbatim_type, True
        payload = parse_sse_data_json(line)
        event_type = classify_event_type(payload)
        if (
            payload is not None
            and event_type != "codex.keepalive"
            and not (isinstance(line, ParsedSseBlock) and (line.is_local or line.is_upstream_keepalive))
            and payload.get(SYNTHETIC_TRANSPORT_FAILURE_MARKER) is not True
            and (
                self.first_upstream_event_ms is None
                or (self.response_created_ms is None and event_type == "response.created")
            )
            and extract_sse_event_type(line) != "codex.keepalive"
        ):
            elapsed_ms = max(0, int((observed_at() - started_at) * 1000))
            if self.first_upstream_event_ms is None:
                self.first_upstream_event_ms = elapsed_ms
            if self.response_created_ms is None and event_type == "response.created":
                self.response_created_ms = elapsed_ms
        if verbatim_type is not None:
            return None, verbatim_type, True
        return payload, event_type, False

    def log_fields(self) -> _HTTPPhaseLogFields:
        return {
            "latency_first_token_ms": self.first_token_ms,
            "latency_first_upstream_event_ms": self.first_upstream_event_ms,
            "latency_response_created_ms": self.response_created_ms,
        }


def _facade() -> Any:
    return sys.modules["app.modules.proxy.service"]


def _canonical_background_ack(
    event_payload: dict[str, JsonValue] | None,
    event_type: str | None,
) -> tuple[str, OpenAIResponsePayload] | None:
    if event_type not in {"response.queued", "response.in_progress"}:
        return None
    response = event_payload.get("response") if event_payload is not None else None
    response_id = response.get("id") if isinstance(response, dict) else None
    if not (
        isinstance(response, dict)
        and response.get("object") == "response"
        and isinstance(response_id, str)
        and bool(response_id)
        and response_id == response_id.strip()
        and response.get("status") == event_type.removeprefix("response.")
        and response.get("output") == []
    ):
        return None
    # The relayed payload model drops known submodels that fail validation
    # instead of raising, so a malformed `usage` or `error` would otherwise be
    # discarded silently on a response classified as successful.
    payload = OpenAIResponsePayload.model_validate(response)
    if (response.get("usage") is None) != (payload.usage is None):
        return None
    if (response.get("error") is None) != (payload.error is None):
        return None
    return response_id, payload


def _canonical_background_ack_response_id(
    event_payload: dict[str, JsonValue] | None,
    event_type: str | None,
) -> str | None:
    canonical_ack = _canonical_background_ack(event_payload, event_type)
    return canonical_ack[0] if canonical_ack is not None else None


def _is_background_json_ack(
    stream: bool | None,
    event_payload: dict[str, JsonValue] | None,
    event_type: str | None,
) -> bool:
    return stream is False and _canonical_background_ack_response_id(event_payload, event_type) is not None


def _publish_http_response_owner(
    proxy: _StreamingServiceProtocol,
    event: OpenAIEvent | None,
    event_payload: dict[str, JsonValue] | None,
    block: str,
    account_id: str,
    api_key: ApiKeyData | None,
    session_id: str | None,
) -> None:
    if event is None or event.response is None or not event.response.id or event_payload is None:
        return
    if isinstance(block, ParsedSseBlock) and (block.is_local or block.response_id_is_local):
        return
    if event_payload.get(SYNTHETIC_TRANSPORT_FAILURE_MARKER):
        return
    proxy._remember_websocket_previous_response_owner(
        previous_response_id=event.response.id,
        api_key_id=api_key.id if api_key is not None else None,
        account_id=account_id,
        session_id=session_id,
    )


def _settle_background_ack(
    settlement: _StreamSettlement,
    payload: ResponsesRequest,
    event_payload: dict[str, JsonValue] | None,
    response_id: str,
) -> tuple[bool, str, ResponseUsage | None]:
    """Treat a canonical background acknowledgement as the terminal event of a `stream: false` request."""
    top_level_response_id = event_payload.get("response_id") if event_payload is not None else None
    if not isinstance(top_level_response_id, str) or not top_level_response_id:
        top_level_response_id = None
    canonical_ack = (
        _canonical_background_ack(event_payload, classify_event_type(event_payload))
        if payload.stream is False
        else None
    )
    if canonical_ack is None:
        if top_level_response_id is not None:
            response_id = top_level_response_id
            settlement.response_id = response_id
        return False, response_id, None
    ack_response_id, ack_payload = canonical_ack
    response_id = top_level_response_id or ack_response_id
    settlement.response_id = response_id
    return True, response_id, ack_payload.usage


def _stream_iterator_after_capacity_admission(
    stream: AsyncIterator[str],
) -> AsyncIterator[str]:
    """Expose a slow stream once local response-create admission has succeeded."""
    _signal_propagated_capacity_startup_ready()
    return stream.__aiter__()


_REQUEST_TRANSPORT_HTTP = "http"


def _should_penalize_stream_error(code: str | None, message: str | None = None) -> bool:
    """Whether this stream failure owes the account a health write.

    ``message`` is the sentence the failure carried, and every caller that
    reads an upstream-authored one passes it: the code table cannot answer for
    the serialized usage-limit rejection, which upstream sends with no error
    code at all. That frame normalizes to ``upstream_error``, which is in
    neither code set, so an account that just said its subscription window is
    spent would be left ACTIVE and handed the next request -- while the
    identical coded frame benches it.

    Callers whose message is proxy-authored rather than upstream's own (the
    WebSocket terminal-cleanup path, whose codes and sentences are this
    proxy's: ``client_disconnected``, ``stream_incomplete``, an idle timeout)
    pass no message and keep the pure code answer, because there is nothing of
    upstream's there to read.
    """
    if code is None:
        return False
    should_penalize = (
        code in _facade()._ACCOUNT_RECOVERY_RETRY_CODES
        or code in _facade()._TRANSIENT_RETRY_CODES
        or is_upstream_usage_limit_rejection(error_code=code, message=message)
    )
    if not should_penalize and _is_account_neutral_request_rejection(
        code=code,
        http_status=None,
        message=message,
    ):
        _facade().logger.info(
            "Skipped account error penalty for account-neutral request rejection code=%s request_id=%s",
            code,
            get_request_id(),
        )
    return should_penalize


_MODEL_CAPACITY_LIMIT_CODES = {
    "rate_limit_exceeded",
    "usage_limit_reached",
    "insufficient_quota",
    "usage_not_included",
    "quota_exceeded",
}


def _should_retry_transient_stream_error(
    code: str | None,
    message: str | None,
    *,
    response_id: str | None = None,
) -> bool:
    if code is None or code == "stream_idle_timeout":
        return False
    if code == PROCESS_NETWORK_UNAVAILABLE_CODE:
        # Serialized terminal events arrive only after upstream dispatch. The
        # stable code keeps settlement account-neutral, but cannot prove that
        # replaying the POST is safe.
        return False
    if response_id is not None:
        return False
    if code in _facade()._TRANSIENT_RETRY_CODES:
        return True
    if is_upstream_model_capacity_error(message):
        if code in _MODEL_CAPACITY_LIMIT_CODES:
            return False
        return True
    if code != "upstream_unavailable" or not message:
        return False
    normalized_message = message.lower()
    if any(marker in normalized_message for marker in _facade()._UPSTREAM_UNAVAILABLE_NON_TRANSIENT_MESSAGE_MARKERS):
        return False
    return any(marker in normalized_message for marker in _facade()._UPSTREAM_UNAVAILABLE_TRANSIENT_MESSAGE_MARKERS)


# Close-code 1009 (message too big) is terminal payload evidence about the
# request, not transport/account evidence: it must surface as the
# non-retryable client error ``payload_too_large`` (see the
# allow-bounded-inline-images-on-bridge openspec change) rather than
# ``stream_incomplete``. The constant and predicate live in
# ``app.core.clients.proxy_websocket`` so relay helpers can share them
# without a circular import; the classification is close-code-exact:
# 1006/None (generic disconnect) and 1000 (clean) keep their semantics.
UPSTREAM_WEBSOCKET_MESSAGE_TOO_BIG_CLOSE_CODE = core_proxy_websocket.UPSTREAM_WEBSOCKET_MESSAGE_TOO_BIG_CLOSE_CODE


def _is_upstream_payload_too_large_close(close_code: int | None) -> bool:
    """Whether an upstream websocket close code proves a too-large message."""
    return core_proxy_websocket.is_upstream_message_too_big_close_code(close_code)


def _classify_upstream_close(
    close_code: int | None,
    *,
    response_events_seen: int,
) -> Literal["clean", "transient", "payload_too_large"]:
    if _is_upstream_payload_too_large_close(close_code):
        # Message-too-big is deterministic payload evidence; replaying the
        # identical frame on another socket or account can only repeat it.
        return "payload_too_large"
    if close_code == 1000 and response_events_seen == 0:
        # A clean websocket close before response.created does not prove that
        # the request was invalid.  The upstream can close a socket during a
        # handoff, so the caller may safely recreate the socket and replay the
        # still-unstarted request once.
        return "clean"
    return "transient"


def _is_account_neutral_transport_drop(
    close_code: int | None,
    *,
    close_frame_received: bool = False,
) -> bool:
    """Return whether an upstream websocket ending is account-neutral evidence.

    An abrupt transport drop that carries no close frame is not account-scoped
    evidence, regardless of request progress. Valid response events before the
    loss prove that authentication and application-layer processing worked;
    they make replay unsafe rather than making the transport loss attributable
    to the account. Any upstream-authored close frame keeps the existing
    penalty semantics.

    Close code 1006 (abnormal closure) is reserved by RFC 6455 and can never
    appear in an actual close frame: adapters synthesize it locally when the
    socket dies without one (aiohttp stores 1006 on ``close_code`` for an
    abnormal CLOSED), so it counts as frame-less here.
    """

    # aiohttp may report EOF as CLOSED with a synthesized normal code even
    # though no close frame was received. Explicit frame provenance remains
    # authoritative for that compatibility shape.
    return not close_frame_received and close_code in (None, 1000, 1006)


def _should_infer_upstream_status_from_proxy_error(exc: ProxyResponseError, upstream_error_code: str | None) -> bool:
    if exc.failure_phase == "status":
        return True
    if exc.failure_phase is not None:
        return False
    return upstream_error_code not in _facade()._LOCAL_PROXY_ERROR_CODES


def _rewrite_previous_response_stream_error(
    *,
    previous_response_id: str | None,
    preferred_account_id: str | None,
    error_code: str | None,
    error_type: str | None,
    error_message: str | None,
    error_param: OpenAIErrorParam | JsonValue,
) -> tuple[str, str, str | None] | None:
    if previous_response_id is None:
        return None
    if _facade()._is_previous_response_not_found_error(
        code=error_code,
        param=error_param,
        message=error_message,
    ):
        _record_continuity_fail_closed(
            surface="http_stream",
            reason="previous_response_not_found",
            previous_response_id=previous_response_id,
            upstream_error_code=error_code,
        )
        return (
            "stream_incomplete",
            PREVIOUS_RESPONSE_STREAM_INCOMPLETE_MESSAGE,
            None,
        )
    if _facade()._is_missing_tool_output_error(
        code=error_code,
        param=error_param,
        message=error_message,
    ):
        _record_continuity_fail_closed(
            surface="http_stream",
            reason="missing_tool_output",
            previous_response_id=previous_response_id,
            upstream_error_code=error_code,
        )
        return (
            "stream_incomplete",
            PREVIOUS_RESPONSE_STREAM_INCOMPLETE_MESSAGE,
            None,
        )
    if _facade()._is_previous_response_not_found_public_shape(
        code=error_code,
        param=error_param,
        message=error_message,
    ):
        # Preserve masking when malformed ``param`` metadata makes the
        # recovery classifier fail closed. This branch never authorizes
        # replay or account switching.
        _record_continuity_fail_closed(
            surface="http_stream",
            reason=PREVIOUS_RESPONSE_MALFORMED_PARAM_REASON,
            previous_response_id=previous_response_id,
            upstream_error_code=error_code,
        )
        return (
            "stream_incomplete",
            PREVIOUS_RESPONSE_STREAM_INCOMPLETE_MESSAGE,
            None,
        )
    normalized_code = _normalize_error_code(error_code, error_type)
    if (
        preferred_account_id is not None
        and normalized_code != "token_revoked"
        and normalized_code in _facade()._ACCOUNT_RECOVERY_RETRY_CODES
    ):
        _record_continuity_fail_closed(
            surface="http_stream",
            reason="owner_account_unavailable",
            previous_response_id=previous_response_id,
            upstream_error_code=normalized_code,
        )
        return (
            "previous_response_owner_unavailable",
            "Previous response owner account is unavailable; retry later.",
            normalized_code,
        )
    return None


def _raw_stream_error_fields(
    event_type: str | None,
    event_payload: dict[str, JsonValue] | None,
) -> tuple[str | None, str | None, OpenAIErrorParam | None, str]:
    raw_error_type = _websocket_event_error_type(event_type, event_payload)
    raw_error_message = _websocket_event_error_message(event_type, event_payload)
    raw_error_param = _websocket_event_error_param(event_type, event_payload)
    raw_error_code = _websocket_event_error_code(event_type, event_payload)
    if raw_error_code == "model_not_found" and raw_error_type is None:
        raw_error_type = "invalid_request_error"
    return (
        raw_error_type,
        raw_error_message,
        raw_error_param,
        _normalize_error_code(raw_error_code, raw_error_type),
    )


def _openai_error_fields(
    error: OpenAIError | None,
) -> tuple[str | None, str | None, OpenAIErrorParam | None]:
    if error is None:
        return None, None, None
    return error.type, error.message, error.param_state


def _raw_stream_error_code_or_upstream(
    event_type: str | None,
    event_payload: dict[str, JsonValue] | None,
    error_code: str,
) -> str:
    if (
        event_type == "error"
        and error_code == "error"
        and _websocket_event_error_code(event_type, event_payload) is None
    ):
        return "upstream_error"
    return error_code


def _classify_terminal_stream_error_frame(
    event_type: str | None,
    event_payload: dict[str, JsonValue] | None,
    error_code: str,
    error_message: str | None,
) -> str:
    """Resolve a terminal frame's error code and record its observability in one step.

    ``streaming/mixin.py`` sits at its line ceiling, so the two parsed
    terminal-frame sites resolve the code (``_raw_stream_error_code_or_upstream``)
    and observe the frame (``_observe_terminal_stream_error_frame``) through
    this single call instead of one statement each.
    """
    resolved_code = _raw_stream_error_code_or_upstream(event_type, event_payload, error_code)
    _observe_terminal_stream_error_frame(resolved_code, error_message)
    return resolved_code


def _mark_stream_settlement_interrupted(
    settlement: _StreamSettlement,
    *,
    status: str,
    error_code: str,
    error_message: str,
    failure_phase: Literal["upstream", "downstream"],
    failure_detail: str,
    account_health_error: bool,
) -> tuple[str, str, str, _RequestLogFailureMetadata]:
    settlement.record_success = False
    settlement.account_health_error = account_health_error
    settlement.error = {"message": error_message}
    return (
        status,
        error_code,
        error_message,
        _RequestLogFailureMetadata(failure_phase=failure_phase, failure_detail=failure_detail),
    )


def _stamp_terminal(settlement: _StreamSettlement, event_type: str | None, clock: Clock) -> bool:
    """Return whether ``event_type`` is an upstream terminal frame, stamping its parse instant on the settlement.

    Called at the HTTP stream's terminal-detection sites before the frame is
    yielded downstream, so the throughput cohort sample's span ends when the
    upstream finished generating, not when a slow downstream consumer drained
    the frame or the upstream connection finally closed.
    """
    if event_type not in {"response.completed", "response.failed", "response.incomplete", "error"}:
        return False
    settlement.upstream_terminal_at = clock.monotonic()
    return True


def _upstream_terminal_latency_ms(settlement: _StreamSettlement, started_at: float) -> int | None:
    """Attempt-start-to-upstream-terminal latency for the request-log funnel; ``None`` without a terminal stamp."""
    if settlement.upstream_terminal_at is None:
        return None
    return max(0, int((settlement.upstream_terminal_at - started_at) * 1000))


def _mark_upstream_stream_incomplete(
    settlement: _StreamSettlement,
) -> tuple[str, str, str, _RequestLogFailureMetadata]:
    return _mark_stream_settlement_interrupted(
        settlement,
        status="error",
        error_code="stream_incomplete",
        error_message="Upstream stream ended before response.completed",
        failure_phase="upstream",
        failure_detail="upstream_eof_before_terminal_event",
        account_health_error=True,
    )


def _mark_downstream_stream_cancelled(
    settlement: _StreamSettlement,
) -> tuple[str, str, str, _RequestLogFailureMetadata]:
    return _mark_stream_settlement_interrupted(
        settlement,
        status="cancelled",
        error_code="client_disconnected",
        error_message="Downstream client disconnected before response.completed",
        failure_phase="downstream",
        failure_detail="client_disconnected_before_terminal_event",
        account_health_error=False,
    )


def _rewrite_malformed_stream_error_event(
    *,
    enforce_openai_sdk_contract: bool,
    event: OpenAIEvent | None,
    event_type: str | None,
    event_payload: dict[str, JsonValue] | None,
    response_id: str,
) -> tuple[str, OpenAIEvent | None, dict[str, JsonValue] | None, str | None] | None:
    """Normalize incomplete failure envelopes for public SDK streams.

    An upstream ID on a failed frame belongs in its nested response for SDK consumers.

    A malformed frame like ``{"type":"error","message":"..."}`` classifies as
    ``error`` but carries no error envelope (``event`` is None or has no
    ``error``), so it must become a terminal ``response.failed`` instead of
    leaking the raw frame with a success settlement. Returns None when the
    frame is not a malformed error (well-formed errors keep their
    envelope-driven handling).
    """
    if not enforce_openai_sdk_contract or not isinstance(event_payload, dict):
        return None
    if event_type == "response.failed":
        response = event_payload.get("response")
        upstream_id = event_payload.get("response_id")
        if isinstance(response, dict) and not response.get("id") and isinstance(upstream_id, str) and upstream_id:
            normalized = {**event_payload, "response": {**response, "id": upstream_id}}
            block = format_sse_event(normalized)
            return block, parse_sse_event(block), normalized, event_type
        return None
    if event_type != "error":
        return None
    if event is not None and event.error is not None:
        return None
    if event_payload.get("code") == "model_not_found":
        error = {key: event_payload[key] for key in ("code", "message", "param") if key in event_payload}
        error["type"] = "invalid_request_error"
        normalized = {**event_payload, "error": error}
        block = format_sse_event(normalized)
        return block, parse_sse_event(block), normalized, event_type
    message_value = event_payload.get("message")
    message = message_value.strip() if isinstance(message_value, str) and message_value.strip() else "Upstream error"
    return _build_rewritten_stream_response_failed_event(
        response_id=response_id,
        error_code="upstream_error",
        error_message=message,
    )


def _build_rewritten_stream_response_failed_event(
    *,
    response_id: str,
    error_code: str,
    error_message: str,
) -> tuple[str, OpenAIEvent | None, dict[str, JsonValue] | None, str | None]:
    rewritten_event_payload = response_failed_event(
        error_code,
        error_message,
        error_type="server_error",
        response_id=response_id,
    )
    if error_code in SYNTHETIC_TRANSPORT_FAILURE_CODES:
        rewritten_event_payload = synthetic_transport_failure_event(rewritten_event_payload)
    rewritten_event_block = format_sse_event(rewritten_event_payload)
    rewritten_payload = parse_sse_data_json(rewritten_event_block)
    rewritten_event = parse_sse_event(rewritten_event_block)
    rewritten_event_type = _event_type_from_payload(rewritten_event, rewritten_payload)
    return rewritten_event_block, rewritten_event, rewritten_payload, rewritten_event_type


def _stream_transport_failure_event_or_raise(
    error_code: str,
    error_message: str,
    *,
    response_id: str,
    preserve_native_failure_lifecycle: bool,
) -> str:
    if preserve_native_failure_lifecycle:
        raise ProxyResponseError(
            502,
            openai_error(error_code, error_message),
            failure_phase="upstream",
        )
    return format_sse_event(synthetic_stream_failure_event(error_code, error_message, response_id=response_id))


def _build_stream_incomplete_terminal_event_for_request(
    request_state: _WebSocketRequestState,
    *,
    reason: str = "stream_incomplete",
) -> tuple[str, str, OpenAIEvent | None, dict[str, JsonValue] | None, str | None]:
    error_code, error_message = _websocket_continuity_error_fields(
        reason=reason,
        expose_stale_previous_response_classifier=request_state.expose_stale_previous_response_classifier,
    )
    event_block, event, payload, event_type = _build_rewritten_stream_response_failed_event(
        response_id=_websocket_downstream_response_id(request_state),
        error_code=error_code,
        error_message=error_message,
    )
    if payload is None:  # pragma: no cover - formatter/parser contract
        raise RuntimeError("rewritten stream failure event did not contain a JSON payload")
    downstream_text = json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return downstream_text, event_block, event, payload, event_type


def _slim_response_create_payload_for_upstream(
    payload: dict[str, JsonValue],
    *,
    max_bytes: int,
    protected_agent_control_output_occurrences: Mapping[tuple[str, str], tuple[bool, ...]] | None = None,
) -> tuple[dict[str, JsonValue], dict[str, int] | None]:
    input_value = payload.get("input")
    if not isinstance(input_value, list) or not input_value:
        return payload, None

    input_items = cast(list[JsonValue], deepcopy(input_value))
    preserve_from = _facade()._response_create_recent_suffix_start(input_items)
    historical = input_items[:preserve_from]
    recent = input_items[preserve_from:]

    tool_outputs_slimmed = 0
    images_slimmed = 0
    if protected_agent_control_output_occurrences is None:
        protected_agent_control_output_occurrences = _agent_control_tool_output_occurrences(input_items)
    agent_control_output_counts: dict[tuple[str, str], int] = {}

    slimmed_historical: list[JsonValue] = []
    for item in historical:
        (
            slimmed_item,
            item_tool_outputs_slimmed,
            item_images_slimmed,
        ) = _facade()._slim_historical_response_input_item(
            item,
            protected_agent_control_output_occurrences=protected_agent_control_output_occurrences,
            agent_control_output_counts=agent_control_output_counts,
        )
        tool_outputs_slimmed += item_tool_outputs_slimmed
        images_slimmed += item_images_slimmed
        slimmed_historical.append(slimmed_item)

    candidate_payload = dict(payload)
    candidate_payload["input"] = slimmed_historical + recent

    if len(recent) > _RESPONSE_CREATE_PASS2_PRESERVE_TAIL and _response_create_allows_pass2_slimming(
        payload, input_items
    ):
        candidate_bytes = len(json.dumps(candidate_payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8"))
        if candidate_bytes > max_bytes:
            older_recent = recent[:-_RESPONSE_CREATE_PASS2_PRESERVE_TAIL]
            tail_recent = recent[-_RESPONSE_CREATE_PASS2_PRESERVE_TAIL:]
            slimmed_older_recent: list[JsonValue] = []
            for item in older_recent:
                (
                    slimmed_item,
                    item_tool_outputs_slimmed,
                    item_images_slimmed,
                ) = _facade()._slim_historical_response_input_item(
                    item,
                    protected_agent_control_output_occurrences=protected_agent_control_output_occurrences,
                    agent_control_output_counts=agent_control_output_counts,
                    slim_media=False,
                )
                tool_outputs_slimmed += item_tool_outputs_slimmed
                images_slimmed += item_images_slimmed
                slimmed_older_recent.append(slimmed_item)
            candidate_payload["input"] = slimmed_historical + slimmed_older_recent + tail_recent

    if tool_outputs_slimmed == 0 and images_slimmed == 0:
        return payload, None

    return candidate_payload, {
        "historical_tool_outputs_slimmed": tool_outputs_slimmed,
        "historical_images_slimmed": images_slimmed,
    }


def _call_stream_with_supported_optional_kwargs(
    func: Callable[..., AsyncIterator[str]],
    /,
    *args: Any,
    optional_kwargs: Mapping[str, Any],
    **required_kwargs: Any,
) -> AsyncIterator[str]:
    return func(*args, **_facade()._supported_optional_kwargs(func, optional_kwargs, required_kwargs))


def _stream_request_budget_seconds(settings: object, *, request_transport: str) -> float:
    del request_transport
    budget = getattr(settings, "http_responses_stream_request_budget_seconds", None)
    if budget is not None:
        return float(budget)
    return float(getattr(settings, "proxy_request_budget_seconds"))


async def _resolve_upstream_route_for_account(
    proxy: Any,
    account: Account,
    *,
    operation: str,
) -> ResolvedUpstreamRoute | None:
    # Outcomes (route / direct-egress None / fail-closed error) are cached
    # verbatim, so a hit can never change the degradation path the resolver
    # chose; errors re-raise with their original reason.
    cache = get_upstream_route_cache()
    cached = cache.get(account.id)
    if cached is not None:
        return cached.unwrap(account.id)
    generation = cache.generation
    async with _facade().SessionLocal() as session:
        try:
            route = await _facade().resolve_upstream_route(
                session,
                account_id=account.id,
                operation=operation,
                scope="account",
                encryptor=proxy._encryptor,
            )
        except UpstreamProxyRouteError as exc:
            cache.store_error(account.id, exc, generation=generation)
            raise
    cache.store_route(account.id, route, generation=generation)
    return route


async def _select_account_with_budget_for_stream(proxy: Any, deadline: float, **kwargs: Any) -> AccountSelection:
    selector = proxy._select_account_with_budget_compatible
    optional_kwargs = (
        "require_security_work_authorized",
        "lease_kind",
        "estimated_lease_tokens",
        "fallback_on_preferred_account_unavailable",
        "preferred_account_is_continuity_owner",
        "preferred_account_overrides_single_account_routing",
        "spill_bare_session_on_account_cap",
        "require_unambiguous_account",
    )
    if any(name in kwargs for name in optional_kwargs):
        try:
            signature = inspect.signature(selector)
        except (TypeError, ValueError):
            signature = None
        accepts_var_keyword = signature is not None and any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in signature.parameters.values()
        )
        if signature is not None and not accepts_var_keyword:
            kwargs = dict(kwargs)
            for name in optional_kwargs:
                if name not in signature.parameters:
                    kwargs.pop(name, None)
    return await selector(deadline, **kwargs)


def _is_account_neutral_request_rejection(
    *,
    code: str,
    http_status: int | None,
    message: str | None,
) -> bool:
    """Return whether upstream rejected the request payload, not the account.

    An account-neutral request rejection reproduces identically on every
    account, so it must never mutate one account's health: otherwise a single
    client looping on a rejected conversation drives its serving accounts into
    ``error_count`` backoff and starves unrelated tenants.

    Keep this set narrow: membership is decided by the specific classified
    code and message, never by a broad HTTP status alone. The model-entitlement
    rejection is deliberately not a member -- it is handled by
    ``_is_model_scoped_rejection`` below, which likewise keeps the account's
    health untouched but still lets failover try accounts whose entitlements
    may differ.
    """
    if http_status is not None and http_status != 400:
        return False
    if is_account_neutral_safety_policy_rejection(code=code, http_status=http_status, message=message):
        return True
    return code == "invalid_request_error" and bool(_facade()._is_missing_tool_output_message(message))


def _is_model_scoped_rejection(
    *,
    code: str,
    http_status: int | None,
    message: str | None,
) -> bool:
    """Return whether upstream rejected the requested model, not the account.

    The ChatGPT model-entitlement rejection is scoped to the model named in the
    message. It proves nothing about the account's ability to serve the models
    it *is* entitled to, so it must never move that account's ``error_count``:
    otherwise one client looping on a model no account can serve drives every
    serving account into ``ERROR_BACKOFF_THRESHOLD`` backoff and starves all
    unrelated traffic on those accounts -- the exact failure mode when a model
    reaches subscription selection because its OpenAI-compatible model source
    is disabled or unreachable.

    Failover is deliberately untouched: the classified failure is still
    returned, so the caller keeps trying other accounts, whose entitlements may
    differ.

    ``model_not_found`` is authoritative. Code-less legacy rejections still
    need the exact message shape because their streaming frames normalize to
    ``upstream_error``; other non-400 errors remain account-scoped.
    """
    if code != "model_not_found" and http_status is not None and http_status != 400:
        return False
    return is_model_scoped_upstream_rejection(message, error_code=code)


def _request_usage_refresh(proxy: Any, account_id: str) -> None:
    """Schedule a tracked, coalesced usage refresh after a streamed usage-limit rejection.

    The pool-exhaustion predicate reads a >= 100 % usage row that would
    otherwise wait for the next scheduler tick, so the refresh brings the
    persisted rows into line with what upstream just said. It is debounced and
    runs on its own background session, so it can only ever help *later*
    requests: nothing in the rejecting request may wait on it to learn that the
    pool is spent. A message-derived usage limit is the same rejection as a
    coded one and gets the same refresh.
    """
    schedule = getattr(proxy, "_schedule_cancel_safe_cleanup", None)
    if schedule is None:
        return
    refresh = UsageUpdater.request_refresh(account_id)
    if refresh is None:
        return
    schedule(refresh, action="request_usage_refresh", request_id=get_request_id() or "unknown")


def _credential_rotated(encryptor: Any, previous: bytes | None, current: bytes | None) -> bool:
    if not previous or not current:
        return False
    if encryptor is not None:
        try:
            return encryptor.decrypt(previous) != encryptor.decrypt(current)
        except Exception:
            pass
    return previous != current


async def _clear_revoked_routing_block_if_repaired(
    proxy: Any,
    account: Account,
    error_code: str = "token_revoked",
) -> None:
    from app.modules.proxy._load_balancer.quarantine import read_latest_account
    from app.modules.proxy.account_cache import (
        account_routing_block_generation,
        account_routing_repair_generation,
        clear_account_routing_unavailable_if_unblocked,
        mark_account_routing_unavailable_if_unrepaired,
    )

    repo_factory = getattr(proxy._load_balancer, "_repo_factory", None)
    if repo_factory is None:
        return
    repair_gen = account_routing_repair_generation(account.id)
    block_gen = account_routing_block_generation(account.id)
    async with repo_factory() as repos:
        latest = await read_latest_account(repos.accounts, account.id)
        if latest is None:
            return
        # Snapshot ORM attributes before the session closes and detaches `latest`.
        latest_delete_requested_at = getattr(latest, "delete_requested_at", None)
        latest_status = latest.status
        latest_reason = getattr(latest, "deactivation_reason", None)
        latest_refresh = getattr(latest, "refresh_token_encrypted", None)
        latest_access = getattr(latest, "access_token_encrypted", None)
        latest_reset_at = getattr(latest, "reset_at", None)
        latest_blocked_at = getattr(latest, "blocked_at", None)

    if latest_delete_requested_at is not None:
        return
    if latest_status in (AccountStatus.PAUSED, AccountStatus.DEACTIVATED) or reauth_reason_blocks_routing(
        latest_reason
    ):
        mark_account_routing_unavailable_if_unrepaired(
            account.id,
            repair_gen,
            notify_on_mismatch=True,
        )
        return
    encryptor = getattr(proxy, "_encryptor", None) or getattr(proxy._load_balancer, "_encryptor", None)
    repaired_credentials = _credential_rotated(
        encryptor,
        getattr(account, "refresh_token_encrypted", None),
        latest_refresh,
    ) or _credential_rotated(
        encryptor,
        getattr(account, "access_token_encrypted", None),
        latest_access,
    )
    if latest_status == AccountStatus.REAUTH_REQUIRED and not repaired_credentials:
        # Forced refresh can mark a row `refresh_token_invalidated` before the 401
        # stream rejection settles; upgrade unchanged rows to `token_revoked` so
        # subsequent selections stop routing to the dead access token.
        cas_repair_gen = account_routing_repair_generation(account.id)
        target_reason = PERMANENT_FAILURE_CODES.get(error_code, PERMANENT_FAILURE_CODES["token_revoked"])
        updated = False
        try:
            async with repo_factory() as repos:
                update_if_current = getattr(repos.accounts, "update_status_if_current", None)
                if update_if_current is not None:
                    updated = await update_if_current(
                        account.id,
                        AccountStatus.REAUTH_REQUIRED,
                        target_reason,
                        latest_reset_at,
                        blocked_at=latest_blocked_at,
                        expected_status=latest_status,
                        expected_deactivation_reason=latest_reason,
                        expected_reset_at=latest_reset_at,
                        expected_blocked_at=latest_blocked_at,
                        expected_refresh_token_encrypted=latest_refresh,
                    )
        finally:
            if updated:
                mark_account_routing_unavailable_if_unrepaired(
                    account.id,
                    cas_repair_gen,
                    notify_on_mismatch=True,
                )
                cache = getattr(proxy._load_balancer, "_selection_inputs_cache", None)
                if cache is not None:
                    cache.invalidate()
        return
    if (
        latest_status in (AccountStatus.ACTIVE, AccountStatus.RATE_LIMITED, AccountStatus.QUOTA_EXCEEDED)
        and latest_reason is None
        and repaired_credentials
    ):
        clear_account_routing_unavailable_if_unblocked(account.id, block_gen)


async def _handle_stream_error(
    proxy: Any,
    account: Account,
    error: UpstreamError,
    code: str,
    http_status: int | None = None,
    *,
    privacy_policy: CodexControlRequestPrivacyPolicy = CodexControlRequestPrivacyPolicy.STANDARD,
    retry_after_seconds: float | None = None,
    burst_cooldown_recorded: bool = False,
    upstream_http_status: int | None = None,
) -> ClassifiedFailure:
    """Write account health for a stream failure and return its classification.

    ``burst_cooldown_recorded`` is set by a keyed stream whose health write was
    deferred until after usage settlement: the replica-local burst cooldown
    was already engaged at rejection time, so the deferred write must not
    re-engage it (that would bench an account that has since succeeded).

    ``upstream_http_status`` is evidence-only: it lets a caller that knows the
    upstream HTTP status of this failure say so WITHOUT taking any of the
    ``http_status`` side effects. It is read by the soft-overload gate below
    and by nothing else -- never by ``classify_upstream_failure``, the
    reasoning-replay metric, the account-neutral / model-scoped rejection
    predicates, or the HTTP 429 burst-cooldown branch. Callers that want those
    behaviours must pass the positional ``http_status`` instead.
    """
    classified = classify_upstream_failure(
        error_code=code,
        error=error,
        http_status=http_status,
        phase="first_event",
    )
    # Terminal frames are counted where they are classified
    # (``_observe_terminal_stream_error_frame``); only HTTP status rejections
    # reach the counter from here, so a failure is never counted twice.
    if http_status is not None and _is_reasoning_replay_rejection(
        code=code, http_status=http_status, message=error.get("message")
    ):
        _record_upstream_reasoning_replay_rejection()
    if _facade()._is_account_neutral_error_code(code):
        return classified
    if _is_account_neutral_request_rejection(
        code=code,
        http_status=http_status,
        message=error.get("message"),
    ):
        _facade().logger.info(
            "Skipped account error penalty for account-neutral request rejection account_id=%s request_id=%s code=%s",
            "<redacted>" if privacy_policy.redacts_sensitive_details else account.id,
            get_request_id(),
            code,
        )
        return classified
    if _is_model_scoped_rejection(
        code=code,
        http_status=http_status,
        message=error.get("message"),
    ):
        _facade().logger.info(
            "Skipped account error penalty for model-scoped upstream rejection account_id=%s request_id=%s code=%s",
            "<redacted>" if privacy_policy.redacts_sensitive_details else account.id,
            get_request_id(),
            code,
        )
        return classified
    if keeps_account_in_the_walk(classified):
        await proxy._load_balancer.record_model_capacity_errors(account)
        return classified
    if classified["failure_class"] == "rate_limit":
        await proxy._load_balancer.mark_rate_limit(account, error)
        # The refresh is owed to the account whose window is spent, and the
        # literal code is the one piece of that evidence upstream omits at will:
        # the serialized terminal frame asserts the same limit in its message
        # alone. Reading only the code leaves the pool's usage picture stale for
        # exactly the accounts it most needs to be current about. Plain
        # throttling still asks for nothing.
        if is_upstream_usage_limit_rejection(error_code=code, message=error.get("message")):
            _request_usage_refresh(proxy, account.id)
    elif classified["failure_class"] == "quota":
        await proxy._load_balancer.mark_quota_exceeded(account, error)
    elif code in PERMANENT_FAILURE_CODES:
        downgraded = await proxy._load_balancer.mark_permanent_failure(account, code)
        if permanent_failure_code_blocks_routing(code) and not downgraded:
            await _clear_revoked_routing_block_if_repaired(proxy, account, error_code=code)
    else:
        await proxy._load_balancer.record_error(account)
        _facade().logger.info(
            "Recorded transient account error account_id=%s request_id=%s code=%s",
            "<redacted>" if privacy_policy.redacts_sensitive_details else account.id,
            get_request_id(),
            code,
        )
        hard_overload = code in UPSTREAM_OVERLOAD_CODES
        # A bare ``server_error`` *stream terminal* is the same observable
        # condition as an explicit overload: upstream admitted the turn and then
        # refused to run it. The terminal shape is what makes it an admission
        # rejection, so it is keyed on the absence of an HTTP status. A coded
        # HTTP failure carrying the same string is an ordinary transient error
        # (and an HTTP 429 is a burst rejection with its own cooldown branch
        # below); neither may deprioritize an otherwise healthy account.
        #
        # Two status keywords are checked because several callers KNOW the
        # upstream status yet deliberately do not forward it as ``http_status``:
        # doing so would also flip the account-neutral / model-scoped predicates
        # above from "skip the penalty" to "record it", arm the 429 branch below,
        # and double-count the reasoning-replay metric for a frame already
        # counted at ``_observe_terminal_stream_error_frame``. They pass
        # ``upstream_http_status`` instead, which gates this window only. A
        # status from EITHER keyword means the failure was not a status-less
        # terminal and so must stay out of the soft window.
        soft_overload = code in UPSTREAM_SOFT_OVERLOAD_CODES and http_status is None and upstream_http_status is None
        if hard_overload or soft_overload:
            # Overload is an admission rejection that successes on the same
            # account's warm sessions keep masking from ``error_count``; feed
            # the dedicated sliding window so fresh selection can deprioritize.
            # Soft observations count at a fractional weight, so a sustained
            # refusal still trips the window while a lone fault never does.
            await record_upstream_overload(
                proxy._load_balancer,
                account,
                redact_account_id=privacy_policy.redacts_sensitive_details,
                soft=not hard_overload,
            )
        elif http_status == 429 and not burst_cooldown_recorded:
            # A code-less HTTP 429 (rate_limit / quota classes returned above)
            # is a per-account burst/concurrency rejection: keyed on the status
            # so ``server_error`` rewrites and ``detail``-parsed bodies are
            # covered. Short replica-local cooldown only -- never
            # ``mark_rate_limit`` / persisted RATE_LIMITED.
            await record_upstream_burst_rejection(
                proxy._load_balancer,
                account,
                retry_after_seconds=retry_after_seconds,
                redact_account_id=privacy_policy.redacts_sensitive_details,
            )
    return classified


def _push_stream_attempt_timeout_overrides(
    timeout_seconds: float,
) -> tuple[float | None, float | None, float | None]:
    return _facade().push_stream_timeout_overrides(
        connect_timeout_seconds=timeout_seconds,
        idle_timeout_seconds=timeout_seconds,
        total_timeout_seconds=timeout_seconds,
    )


def _should_retry_stream_error(
    code: str, message: str | None = None, settlement: _StreamSettlement | None = None
) -> bool:
    """Whether a pre-visible terminal frame may retry on a sibling account.

    The code allowlist cannot answer this for the serialized form of the
    usage-limit rejection: upstream sends that frame with no error code, which
    normalizes to ``upstream_error`` and is in no transport retry list. The
    frame's sentence is the only evidence that a status-less rejection is an
    account usage limit. Model rejection replay also needs per-attempt state;
    require an unaccepted response and no downstream output.
    """
    return (
        code in _facade()._ACCOUNT_RECOVERY_RETRY_CODES
        or is_upstream_usage_limit_rejection(error_code=code, message=message)
        or (
            settlement is not None
            and settlement.model_rejection_retry_allowed
            and not is_upstream_model_capacity_error(message)
            and code == "model_not_found"
            and settlement.response_id is None
            and not settlement.downstream_visible
        )
    )


def _upstream_turn_state_from_socket(upstream: UpstreamWebSocket | None) -> str | None:
    if upstream is None:
        return None
    getter = getattr(upstream, "response_header", None)
    if not callable(getter):
        return None
    value = getter("x-codex-turn-state")
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


async def _finalize_stream_request_log(
    *,
    proxy: Any,
    affinity_observation: AffinityObservation | None,
    account_id_value: str,
    api_key: ApiKeyData | None,
    request_id: str,
    response_id: str,
    model: str | None,
    attempt_started_at: float,
    status: str,
    error_code: str | None,
    error_message: str | None,
    usage: ResponseUsage | None,
    settlement: _StreamSettlement,
    service_tier: str | None,
    requested_service_tier: str | None,
    actual_service_tier: str | None,
    latencies: _HTTPPhaseLatencies,
    latency_queue_ms: int,
    ttft_reasoning_deltas: dict[tuple[str | None, int | None, int | None], Any],
    clock: Clock,
    session_id: str | None,
    failure_metadata: _RequestLogFailureMetadata,
    route_trace: UpstreamProxyRouteTrace,
    route: ResolvedUpstreamRoute | None,
    useragent: str | None,
    useragent_group: str | None,
    conversation_id: str | None,
    client_ip: str | None,
    request_transport: str,
    upstream_stream_transport: str | None,
    reasoning_effort: Any,
    route_fail_closed_reason: str | None,
) -> None:
    """Derive usage/token totals, stamp the settlement, and emit the stream request log."""
    input_tokens = usage.input_tokens if usage else None
    output_tokens = usage.output_tokens if usage else None
    input_details = usage.input_tokens_details if usage else None
    reasoning_tokens = usage.output_tokens_details.reasoning_tokens if usage and usage.output_tokens_details else None
    if latencies.first_token_ms is None:
        latencies.first_token_ms = _finalize_ttft_latency_ms(
            ttft_reasoning_deltas, attempt_started_at, now=clock.monotonic()
        )
    settlement.status = status
    settlement.service_tier = service_tier
    settlement.input_tokens = input_tokens
    settlement.output_tokens = output_tokens
    settlement.cached_input_tokens = input_details.cached_tokens if input_details else None
    settlement.cache_write_input_tokens = input_details.cache_write_tokens if input_details else None
    if settlement.error_code is None:
        settlement.error_code = error_code
    settlement.error_message = error_message
    if route_trace.endpoint_id is not None:
        upstream_proxy_fallback_used = route_trace.fallback_used
    elif route is not None:
        upstream_proxy_fallback_used = False
    else:
        upstream_proxy_fallback_used = None
    await proxy._write_request_log(
        affinity_observation=affinity_observation,
        account_id=account_id_value,
        api_key=api_key,
        request_id=response_id,
        archive_request_id=request_id,
        model=model,
        latency_ms=int((clock.monotonic() - attempt_started_at) * 1000),
        status=status,
        error_code=error_code,
        error_message=error_message,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=settlement.cached_input_tokens,
        cache_write_input_tokens=settlement.cache_write_input_tokens,
        reasoning_tokens=reasoning_tokens,
        reasoning_effort=reasoning_effort,
        transport=request_transport,
        upstream_transport=upstream_stream_transport,
        service_tier=service_tier,
        requested_service_tier=requested_service_tier,
        actual_service_tier=actual_service_tier,
        **latencies.log_fields(),
        latency_queue_ms=latency_queue_ms,
        latency_upstream_send_ms=0,
        latency_upstream_terminal_ms=_upstream_terminal_latency_ms(settlement, attempt_started_at),
        session_id=session_id,
        failure_phase=failure_metadata.failure_phase,
        failure_detail=failure_metadata.failure_detail,
        failure_exception_type=failure_metadata.failure_exception_type,
        upstream_status_code=failure_metadata.upstream_status_code,
        upstream_error_code=failure_metadata.upstream_error_code,
        bridge_stage=failure_metadata.bridge_stage,
        upstream_proxy_route_mode=route_trace.mode or (route.mode if route is not None else None),
        upstream_proxy_pool_id=route_trace.pool_id or (route.pool_id if route is not None else None),
        upstream_proxy_endpoint_id=route_trace.endpoint_id or (route.endpoint_id if route else None),
        upstream_proxy_fallback_used=upstream_proxy_fallback_used,
        upstream_proxy_fail_closed_reason=route_fail_closed_reason,
        useragent=useragent,
        useragent_group=useragent_group,
        conversation_id=conversation_id,
        client_ip=client_ip,
    )
