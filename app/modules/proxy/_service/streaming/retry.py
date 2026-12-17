# pyright: reportGeneralTypeIssues=false
from __future__ import annotations

import asyncio
import json
import logging
import sys
from dataclasses import replace
from typing import Any, AsyncGenerator, AsyncIterator, Mapping, cast

import aiohttp

from app.core.auth.refresh import RefreshError, is_transient_refresh_contention, refresh_contention_kind
from app.core.balancer import failover_decision
from app.core.balancer.logic import (
    BURST_SAME_ACCOUNT_MAX_RETRIES,
    BURST_SURFACE_RETRY_AFTER_SECONDS,
    burst_same_account_backoff_seconds,
)
from app.core.balancer.types import ClassifiedFailure, UpstreamError
from app.core.clients.proxy import (
    ProxyResponseError,
    _is_native_codex_request,
    _resolve_stream_transport,
    is_confirmed_pre_dispatch_transport_error,
    pop_stream_timeout_overrides,
)
from app.core.clients.thread_cache_identity import (
    ThreadCacheIdentity,
    cache_scope_payload_overhead_bytes,
)
from app.core.clients.thread_cache_identity import (
    effective_thread_cache_identity_mode as _effective_thread_cache_identity_mode,
)
from app.core.clock import REAL_CLOCK, REAL_SCHEDULER, Clock, Scheduler, clock_for, scheduler_for
from app.core.config.dashboard_overrides import with_dashboard_overrides
from app.core.errors import (
    PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_CODE,
    PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_MESSAGE,
    SYNTHETIC_TRANSPORT_FAILURE_CODES,
    ResponseFailedEvent,
    TransportRetryExhaustedSse,
    openai_error,
    synthetic_transport_failure_event,
)
from app.core.errors import (
    response_failed_event as _plain_response_failed_event,
)
from app.core.errors import (
    synthetic_stream_failure_event as response_failed_event,
)
from app.core.openai.requests import ResponsesRequest, extract_input_file_ids
from app.core.resilience.network_recovery import (
    NetworkRecoveryDecision,
    ProcessNetworkRecovery,
)
from app.core.resilience.toggles import bind_resilience_toggles, set_resilience_toggles
from app.core.upstream_proxy import UpstreamProxyRouteError
from app.core.usage.refresh_activity import track_refresh_requests
from app.core.utils.request_id import ensure_request_id
from app.core.utils.retry import backoff_seconds
from app.core.utils.shared_future import _await_task_deferring_cancellation
from app.core.utils.sse import format_sse_event
from app.db.models import Account
from app.modules.api_keys.service import ApiKeyData, ApiKeyUsageReservationData
from app.modules.proxy._load_balancer.overload_backoff import (
    UPSTREAM_OVERLOAD_CODES,
    record_upstream_burst_rejection,
)
from app.modules.proxy._load_balancer.quarantine import quarantine_permanent_failure
from app.modules.proxy._service.observability import (
    _maybe_log_proxy_request_shape,
    _record_continuity_fail_closed,
    _record_upstream_transport_decision,
    record_http_bridge_routing,
)
from app.modules.proxy._service.streaming.protocol import _StreamingServiceProtocol
from app.modules.proxy._service.support import (
    _ACCOUNT_MODEL_UNSUPPORTED_ERROR_CODE,
    _ACCOUNT_SELECTION_RECOVERY_HEARTBEAT_SECONDS,
    _LOCAL_ACCOUNT_CAP_ERROR_CODES,
    _account_capacity_wait_payload,
    _account_selection_recovery_sleep_seconds,
    _request_log_client_fields,
    _RetryableStreamError,
    _signal_propagated_capacity_startup_wait,
    _signal_propagated_responses_service_cleanup_ready,
    _stream_settlement_error_payload,
    _StreamSettlement,
    _TerminalStreamError,
    _TransientStreamError,
    _WebSocketUpstreamControl,
    configured_upstream_stream_transport,
    upstream_websocket_transport_recently_failed,
)
from app.modules.proxy._service.websocket.helpers import (
    _websocket_input_items_are_self_contained_fresh_replay,
)
from app.modules.proxy.affinity import (
    _is_synthesized_turn_state,
    _owner_lookup_session_id_from_headers,
    _prompt_cache_key_from_request_model,
    _sticky_key_for_responses_request,
    _sticky_key_from_turn_state_header,
    _turn_state_header_present,
    _websocket_continuity_key_from_headers,
)
from app.modules.proxy.affinity_observation import AffinityObservation
from app.modules.proxy.api_key_usage import estimate_api_key_request_usage
from app.modules.proxy.continuity import resolve_required_account_id
from app.modules.proxy.helpers import (
    _apply_error_metadata,
    _is_account_model_unsupported_error,
    _is_finite_number,
    _normalize_error_code,
    _parse_openai_error,
    _upstream_error_from_openai,
    classify_upstream_failure,
    is_message_derived_usage_limit_rejection,
    is_upstream_burst_rejection,
    is_upstream_model_capacity_error,
    keeps_account_in_the_walk,
)
from app.modules.proxy.http_continuation import http_continuation_signal
from app.modules.proxy.load_balancer import (
    SECURITY_WORK_AUTHORIZED_ACCOUNTS_EXHAUSTED,
    AccountLease,
    AccountSelection,
)
from app.modules.proxy.replay_safety import (
    project_responses_input_for_account_neutral_fresh_replay,
    project_responses_input_retaining_prior_output,
    responses_input_suffix_retains_prior_output,
    responses_payload_is_account_neutral_fresh_replay,
    sanitize_responses_input_for_emergency_cross_account_failover,
)
from app.modules.proxy.request_policy import client_reasoning_effort_for_log
from app.modules.proxy.selection_errors import (
    USAGE_LIMIT_REACHED,
    UnattemptedSelectorError,
    UnattemptedSelectorEvent,
    selection_failure_response,
)

_REQUEST_TRANSPORT_HTTP = "http"
_REQUEST_TRANSPORT_WEBSOCKET = "websocket"
_HTTP_DOWNSTREAM_TRANSPORT_POLICY_DEFAULT = "smart"
_HTTP_DOWNSTREAM_TRANSPORT_POLICIES = frozenset({"smart", "always_http", "always_websocket", "pinned"})
logger = logging.getLogger(__name__)


def _facade() -> Any:
    return sys.modules["app.modules.proxy.service"]


def _http_downstream_request_is_sticky(payload: ResponsesRequest, headers: Mapping[str, str]) -> bool:
    return http_continuation_signal(payload, headers) is not None


_POST_REFRESH_TRANSIENT_EXHAUSTED_ATTR = "_codex_lb_post_refresh_transient_exhausted"
# Set on a surfaced pre-visible ``ProxyResponseError`` whose account health was
# already written where the failover decision was made, so the outer terminal
# handler does not write it a second time. Exactly-once matters most for an
# exhausted owner-bound burst 429 (its same-account retries engage only the
# replica-local burst cooldown, never ``record_error``), but every surfaced
# pre-visible failure is penalized once by construction.
_STREAM_HEALTH_RECORDED_ATTR = "_codex_lb_stream_health_recorded"


def _response_failed_event_from_upstream_error(
    code: str,
    error: UpstreamError,
    *,
    error_type: str = "server_error",
    response_id: str | None,
    synthetic: bool = True,
) -> ResponseFailedEvent:
    """Build a terminal event without dropping the upstream reset timestamp."""
    message = str(error.get("message") or "Upstream error")
    builder = response_failed_event if synthetic else _plain_response_failed_event
    event = builder(code, message, error_type=error_type, response_id=response_id)
    resets_at = error.get("resets_at")
    if _is_finite_number(resets_at):
        event["response"]["error"]["resets_at"] = resets_at
    return event


def _resolve_http_downstream_transport(policy: str, *, payload: ResponsesRequest, headers: Mapping[str, str]) -> str:
    normalized_policy = policy.strip().lower()
    if normalized_policy not in _HTTP_DOWNSTREAM_TRANSPORT_POLICIES:
        raise ValueError(f"Unsupported HTTP downstream transport policy: {policy}")
    if normalized_policy in ("always_http", "pinned"):
        return "http"
    if normalized_policy == "always_websocket":
        return "websocket"
    return "websocket" if _http_downstream_request_is_sticky(payload, headers) else "http"


def _verified_cross_transport_fresh_replay(
    proxy: _StreamingServiceProtocol,
    *,
    payload: ResponsesRequest,
    headers: Mapping[str, str],
    api_key: ApiKeyData | None,
) -> ResponsesRequest | None:
    """Return an unanchored body only when local WS continuity proves its prefix."""
    previous_response_id = payload.previous_response_id
    input_value = payload.input
    if previous_response_id is None or not isinstance(input_value, list):
        return None
    if extract_input_file_ids(input_value):
        return None
    input_items = cast(list[Any], input_value)
    if not _websocket_input_items_are_self_contained_fresh_replay(input_items):
        return None
    session_id = _websocket_continuity_key_from_headers(headers)
    if session_id is None:
        return None
    api_key_id = api_key.id if api_key is not None else None
    continuity_state = proxy._websocket_continuity_index.get((session_id, api_key_id))
    if continuity_state is None or continuity_state.last_completed_response_id != previous_response_id:
        # HTTP and WebSocket entry points synthesize different turn-state
        # headers. The response id remains globally specific within the API-key
        # scope, so use its unique retained state when the direct key differs.
        matching_states = [
            state
            for (_continuity_key, continuity_api_key_id), state in proxy._websocket_continuity_index.items()
            if continuity_api_key_id == api_key_id and state.last_completed_response_id == previous_response_id
        ]
        if len(matching_states) != 1:
            return None
        continuity_state = matching_states[0]
    if not _facade()._input_prefix_matches_stored_context(
        input_value,
        stored_count=continuity_state.last_completed_input_count,
        stored_fingerprint=continuity_state.last_completed_input_prefix_fingerprint,
    ):
        return None
    fresh_payload = payload.model_copy(update={"previous_response_id": None})
    if not responses_payload_is_account_neutral_fresh_replay(fresh_payload.to_replay_safety_payload()):
        return None
    return fresh_payload


def _project_unanchored_account_neutral_replay(payload: ResponsesRequest) -> ResponsesRequest | None:
    """Strip response-owned bookkeeping from an otherwise self-contained request."""

    if payload.previous_response_id not in (None, "") or payload.conversation not in (None, ""):
        return None
    input_value = payload.input
    if not isinstance(input_value, list) or not input_value or extract_input_file_ids(input_value):
        return None
    projection = project_responses_input_retaining_prior_output(cast(list[Any], input_value))
    if projection is None:
        return None
    projected = payload.model_copy(update={"input": projection.input_items})
    serialized_payload = projected.to_replay_safety_payload()
    if not responses_payload_is_account_neutral_fresh_replay(serialized_payload):
        return None
    serialized_input = serialized_payload.get("input")
    if not isinstance(serialized_input, list) or not responses_input_suffix_retains_prior_output(
        serialized_input,
        stored_count=projection.stored_prefix_count,
        canonical_lite_developer_index=projection.canonical_lite_developer_index,
    ):
        return None
    return projected


def _effective_http_downstream_transport_policy(
    api_key: ApiKeyData | None,
    dashboard_settings: Any,
) -> tuple[str, bool]:
    override = getattr(api_key, "transport_policy_override", None) if api_key is not None else None
    if override is not None:
        return override, True
    dashboard_policy = getattr(dashboard_settings, "http_downstream_transport_policy", None)
    if isinstance(dashboard_policy, str) and dashboard_policy:
        return dashboard_policy, False
    return _HTTP_DOWNSTREAM_TRANSPORT_POLICY_DEFAULT, False


def _resolved_configured_stream_transport(dashboard_settings: Any) -> tuple[str, bool]:
    configured = configured_upstream_stream_transport(dashboard_settings)
    return configured, configured in ("http", "websocket")


def _http_bridge_allowed_by_transport_policy(
    payload: ResponsesRequest,
    headers: Mapping[str, str],
    *,
    api_key: ApiKeyData | None,
    dashboard_settings: Any,
    base_settings: Any,
) -> bool:
    """Apply ordinary HTTP transport precedence before entering the WS bridge."""

    configured_transport, explicit_transport = _resolved_configured_stream_transport(dashboard_settings)
    if upstream_websocket_transport_recently_failed():
        reason, allowed = "recent_ws_failure", False
    elif explicit_transport:
        reason, allowed = f"explicit_{configured_transport}", configured_transport == "websocket"
    else:
        policy, _override_applied = _effective_http_downstream_transport_policy(api_key, dashboard_settings)
        allowed = _resolve_http_downstream_transport(policy, payload=payload, headers=headers) == "websocket"
        signal = http_continuation_signal(payload, headers)
        reason = f"smart_{signal or 'single_turn'}" if policy == "smart" else policy
    record_http_bridge_routing(stage="admission", reason=reason)
    return allowed


async def _iter_account_capacity_recovery_wait(
    *,
    request_id: str,
    model: str | None,
    account_id: str | None,
    error_message: str | None,
    recovery_sleep_seconds: float,
    remaining_budget_seconds: float,
    emit_keepalives: bool,
    stage: str,
    scheduler: Scheduler = REAL_SCHEDULER,
    clock: Clock = REAL_CLOCK,
) -> AsyncIterator[str]:
    # ``remaining_budget_seconds`` is sampled by the caller through the owner's
    # budget seam (``proxy._remaining_budget_seconds``), so this owner-less
    # helper never reads a clock of its own for budget math; ``clock`` only
    # stamps the wait start and ``scheduler`` owns the heartbeat sleeps.
    if not emit_keepalives:
        _signal_propagated_capacity_startup_wait()
    if remaining_budget_seconds <= 0:
        return
    wait_started_at = clock.monotonic()
    remaining_sleep_seconds = min(recovery_sleep_seconds, remaining_budget_seconds)
    _facade().logger.info(
        "Waiting for account capacity before retrying stream request_id=%s model=%s account_id=%s "
        "stage=%s sleep_seconds=%.1f recovery_hint_seconds=%.1f error=%s",
        request_id,
        model,
        account_id,
        stage,
        remaining_sleep_seconds,
        recovery_sleep_seconds,
        error_message,
    )
    while remaining_sleep_seconds > 0:
        if emit_keepalives:
            yield format_sse_event(
                cast(
                    Mapping[str, Any],
                    _account_capacity_wait_payload(
                        None,
                        request_id=request_id,
                        reason=error_message,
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


def _retry_after_kwargs(retry_after_seconds: float | None) -> dict[str, float]:
    """Forward upstream ``Retry-After`` to ``_handle_stream_error`` only when one was sent.

    The kw-only ``retry_after_seconds`` is additive; omitting it when there is
    nothing to convey keeps partial doubles with the historical positional
    signature (``account, error, code, http_status``) working.
    """
    return {} if retry_after_seconds is None else {"retry_after_seconds": retry_after_seconds}


def _payload_size_estimate_bytes(payload: ResponsesRequest) -> int:
    return len(json.dumps(payload.to_payload(), ensure_ascii=True, separators=(",", ":")).encode("utf-8"))


def _transient_retry_error_code(tex: BaseException) -> str:
    """Error code the same-account transient retry loop aggregates under.

    Stream-framed failures keep their own code. HTTP-status failures used to
    collapse to ``server_error``; an upstream 5xx whose body says the account
    is overloaded keeps that code so the health write after retry exhaustion
    still counts as an admission rejection (the overload backoff feeds on the
    code, and ``server_is_overloaded`` classifies as the same transient class).
    """
    if isinstance(tex, _TransientStreamError):
        return tex.code
    payload = getattr(tex, "payload", None)
    if isinstance(payload, Mapping):
        parsed = _parse_openai_error(payload)
        if parsed is not None and isinstance(parsed.code, str) and parsed.code in UPSTREAM_OVERLOAD_CODES:
            return parsed.code
    return "server_error"


class _StreamingRetryMixin:
    async def _stream_with_retry(
        self,
        payload: ResponsesRequest,
        headers: Mapping[str, str],
        *,
        codex_session_affinity: bool,
        propagate_http_errors: bool,
        openai_cache_affinity: bool,
        api_key: ApiKeyData | None,
        api_key_reservation: ApiKeyUsageReservationData | None,
        suppress_text_done_events: bool,
        request_transport: str,
        rewritten_file_account_id: str | None = None,
        file_account_resolution_complete: bool = False,
        upstream_stream_transport_override: str | None = None,
        synthesized_turn_state: str | None = None,
        client_ip: str | None = None,
        enforce_openai_sdk_contract: bool = True,
        bridge_required_account_id: str | None = None,
    ) -> AsyncIterator[str]:
        proxy = cast(_StreamingServiceProtocol, self)
        scheduler = scheduler_for(proxy)
        clock = clock_for(proxy)
        useragent, useragent_group, conversation_id = _request_log_client_fields(headers)
        request_id = ensure_request_id()
        start = clock.monotonic()
        base_settings = _facade().get_settings()
        settings = await _facade().get_settings_cache().get()
        # C2-3 resilience toggles: resolved from this request's snapshot and
        # bound to the task so the upstream client gates its breaker the same
        # way; rebound before every upstream attempt because a keepalive yield
        # can move this generator to another task (ContextVars follow tasks).
        resilience = bind_resilience_toggles(settings, startup_settings=base_settings)
        concurrency_caps = _facade().effective_account_concurrency_caps(settings)
        deadline = start + _facade()._stream_request_budget_seconds(
            base_settings,
            request_transport=request_transport,
        )
        prefer_earlier_reset = settings.prefer_earlier_reset_accounts
        # Resolved once per request: the API-key override wins, then the fleet
        # value. ``shared`` is a strict no-op downstream. The fleet value is read
        # off the *overlaid* settings, not the raw dashboard row: the row's column
        # is NULL until an operator sets it, so reading it directly would keep the
        # proxy on ``shared`` while ``GET /api/settings`` reported the environment
        # value as effective. ``DASHBOARD_MODE_SETTINGS`` puts the column back on
        # top where it belongs -- dashboard over environment over default.
        thread_cache_identity_mode, thread_cache_identity_from_key = _effective_thread_cache_identity_mode(
            api_key, with_dashboard_overrides(base_settings)
        )
        upstream_transport_policy_label = "explicit" if upstream_stream_transport_override is not None else "configured"
        upstream_transport_sticky = _http_downstream_request_is_sticky(payload, headers)
        preserve_native_failure_lifecycle = not enforce_openai_sdk_contract and _is_native_codex_request(headers)

        def _must_abort_native_transport_failure(
            exc: ProxyResponseError,
            *,
            downstream_visible: bool,
        ) -> bool:
            if not preserve_native_failure_lifecycle or downstream_visible:
                return False
            error = _parse_openai_error(exc.payload)
            error_code = _normalize_error_code(
                error.code if error else None,
                error.type if error else None,
            )
            return error_code in SYNTHETIC_TRANSPORT_FAILURE_CODES

        upstream_stream_transport = upstream_stream_transport_override
        if upstream_stream_transport is None:
            configured_transport, explicit_transport = _resolved_configured_stream_transport(settings)
            # ``has_image_generation_tool`` means exactly that: folding
            # ``input_image`` into it pinned every image turn to upstream HTTP
            # from inside _resolve_stream_transport, where no log or counter
            # records the decision (#2363). An ``input_image`` request is pinned
            # only by the narrow predicate below.
            image_generation_bypass = _facade()._responses_request_uses_image_generation(payload)
            payload_size_estimate = _payload_size_estimate_bytes(payload)
            resolved_base_transport = _resolve_stream_transport(
                transport=configured_transport,
                transport_override=None,
                model=payload.model,
                headers=headers,
                has_image_generation_tool=image_generation_bypass,
                # Include what isolated mode will inject: that choice is passed
                # down as an explicit override, which short-circuits the
                # post-injection size check, so a request just under the
                # websocket budget has to be measured at its egress size here.
                payload_size_estimate_bytes=(
                    payload_size_estimate + cache_scope_payload_overhead_bytes(thread_cache_identity_mode)
                ),
            )
            upstream_stream_transport = resolved_base_transport
            if not explicit_transport and (
                image_generation_bypass
                or _facade()._input_image_request_requires_http_upstream(
                    payload, payload_size_estimate_bytes=payload_size_estimate
                )
            ):
                upstream_stream_transport = "http"
            if (
                not explicit_transport
                and request_transport == _REQUEST_TRANSPORT_HTTP
                and upstream_stream_transport == "websocket"
            ):
                sticky = upstream_transport_sticky
                if upstream_websocket_transport_recently_failed():
                    policy = "recent_ws_failure"
                    override_applied = False
                    upstream_transport_policy_label = policy
                    upstream_stream_transport = "http"
                else:
                    policy, override_applied = _effective_http_downstream_transport_policy(api_key, settings)
                    upstream_transport_policy_label = policy
                    policy_transport = _resolve_http_downstream_transport(policy, payload=payload, headers=headers)
                    upstream_stream_transport = "http" if policy_transport == "http" else configured_transport
                logger.info(
                    "http_downstream_transport_decision policy=%s override_applied=%s sticky=%s "
                    "upstream_stream_transport=%s request_id=%s",
                    policy,
                    override_applied,
                    sticky,
                    upstream_stream_transport,
                    request_id,
                )
        elif request_transport == _REQUEST_TRANSPORT_HTTP:
            logger.info(
                "http_downstream_transport_decision policy=explicit override_applied=%s sticky=%s "
                "upstream_stream_transport=%s request_id=%s",
                False,
                _http_downstream_request_is_sticky(payload, headers),
                upstream_stream_transport,
                request_id,
            )
        if request_transport == _REQUEST_TRANSPORT_HTTP and upstream_websocket_transport_recently_failed():
            upstream_stream_transport = "http"
            upstream_transport_policy_label = "recent_ws_failure"
        if rewritten_file_account_id is None and not file_account_resolution_complete:
            proxy._raise_for_unsupported_input_image_references(payload)
            rewritten_file_account_id = await proxy._resolve_file_account_for_responses(payload, headers)
        affinity = _sticky_key_for_responses_request(
            payload,
            headers,
            codex_session_affinity=codex_session_affinity,
            openai_cache_affinity=openai_cache_affinity,
            openai_cache_affinity_max_age_seconds=settings.openai_cache_affinity_max_age_seconds,
            sticky_threads_enabled=settings.sticky_threads_enabled,
            api_key=api_key,
            synthesized_turn_state=synthesized_turn_state,
        )
        turn_state_owner_account_id: str | None = payload._codex_lb_turn_state_owner_account_id
        turn_state_owner_lookup_completed = payload._codex_lb_turn_state_owner_lookup_completed
        turn_state_header_present = _turn_state_header_present(headers)
        turn_state = _sticky_key_from_turn_state_header(headers)
        turn_state_is_synthesized = turn_state is not None and _is_synthesized_turn_state(turn_state)
        if turn_state is not None and not turn_state_owner_lookup_completed:
            # HTTP and WebSocket transports share the bridge turn-state index;
            # treating this as ordinary sticky input would cross replicas or
            # accounts when the token was minted by an HTTP bridge session.
            allow_missing_turn_state_owner = turn_state_is_synthesized or (
                payload.previous_response_id is None
                and rewritten_file_account_id is None
                and responses_payload_is_account_neutral_fresh_replay(payload.to_replay_safety_payload())
            )
            turn_state_owner_account_id = await proxy._resolve_compact_turn_state_owner(
                turn_state=turn_state,
                api_key=api_key,
                # Synthetic markers are compatibility placeholders when their
                # bridge alias is unavailable; non-synthetic and blank client
                # values remain hard continuity constraints unless unanchored
                # account-neutral replay recovery applies.
                fail_on_missing=not allow_missing_turn_state_owner,
            )
        affinity_observation = AffinityObservation.from_policy(affinity)
        _maybe_log_proxy_request_shape(
            "stream",
            payload,
            headers,
            sticky_kind=affinity_observation.kind,
            sticky_key_source=affinity_observation.source,
            derivation_outcome=affinity.prompt_cache_derivation_outcome,
            prompt_cache_key_set=_prompt_cache_key_from_request_model(payload) is not None,
            thread_cache_identity_mode=thread_cache_identity_mode,
            thread_cache_identity_from_key=thread_cache_identity_from_key,
        )
        routing_strategy = _facade()._routing_strategy(settings)
        max_attempts = _facade()._STREAM_MAX_ACCOUNT_ATTEMPTS
        settled = False
        any_attempt_logged = False
        # Selecting any account retires proof before freshness work can contact upstream.
        selector_proof_unattempted = True
        upstream_transport_metric_status: str | None = None
        upstream_transport_metric_recorded = False
        network_recovery = ProcessNetworkRecovery(transport="stream", request_id=request_id)
        settlement = _StreamSettlement()
        last_transient_exc: ProxyResponseError | None = None
        last_pre_dispatch_transport_error: ProxyResponseError | None = None
        last_account_model_rejection: ProxyResponseError | None = None
        last_account_model_rejection_account_id: str | None = None
        account_model_replacement_account_id: str | None = None
        account_model_replay_attempted = False
        current_account_lease: AccountLease | None = None
        last_security_work_retry_error: _RetryableStreamError | None = None
        excluded_account_ids: set[str] = set()
        transient_failed_account_id: str | None = None
        hard_affinity_same_owner_retry_attempted = False
        # Owner-bound burst 429 same-account retries; reset when the counter's
        # account differs from the one being retried (see the closures below).
        burst_same_account_retries = 0
        burst_same_account_retry_account_id: str | None = None
        deferred_capacity_account: Account | None = None
        deferred_capacity_lease: AccountLease | None = None
        preferred_account_id: str | None = None
        payload_replay_required_account_id: str | None = None
        file_preferred_account_id: str | None = rewritten_file_account_id
        require_preferred_account = False
        last_retryable_stream_error: _RetryableStreamError | None = None
        last_permanent_refresh_error: RefreshError | None = None
        last_permanent_refresh_error_account_id: str | None = None
        last_retryable_error_is_transport = False
        # (account, error, code, http_status, extra_ordinary_errors,
        #  extra_capacity_errors, retry_after_seconds, burst_cooldown_recorded):
        # a queued keyed health write. The burst cooldown is replica-local
        # runtime state with no reservation-ordering dependency, so it is
        # engaged at rejection time and the flag stops the deferred write from
        # re-engaging it after the stream settled.
        pending_post_refresh_transient_penalties: list[
            tuple[Account, UpstreamError, str, int | None, int, int, float | None, bool]
        ] = []
        deferred_health_write_failed = False
        deferred_account_error_backoffs: dict[str, Account] = {}
        post_refresh_transient_replacement_selected = False
        require_security_work_authorized = False
        account_leases: list[AccountLease] = []
        estimated_lease_tokens = _facade()._estimated_lease_tokens_from_request_usage_budget(
            estimate_api_key_request_usage(payload)
        )
        verified_fresh_replay_payload = (
            None
            if bridge_required_account_id is not None
            else _verified_cross_transport_fresh_replay(
                proxy,
                payload=payload,
                headers=headers,
                api_key=api_key,
            )
        )

        async def _release_tracked_stream_lease(lease: AccountLease | None) -> None:
            if lease is None:
                return
            try:
                account_leases.remove(lease)
            except ValueError:
                pass
            await proxy._load_balancer.release_account_lease(lease)

        def _render_dispatch_transport_error(exc: ProxyResponseError) -> str:
            # Terminal render of the preserved sanitized transport failure:
            # the client sees the original upstream-unavailable error instead
            # of a misleading generated ``no_accounts`` response.
            error = _parse_openai_error(exc.payload)
            error_code = (
                _normalize_error_code(
                    error.code if error else None,
                    error.type if error else None,
                )
                or "upstream_unavailable"
            )
            error_message = error.message if error and error.message else "Upstream transport failed"
            event = response_failed_event(
                error_code,
                error_message,
                error_type=(error.type if error else None) or "server_error",
                response_id=request_id,
                error_param=error.param_state if error else None,
            )
            _apply_error_metadata(event["response"]["error"], error)
            return format_sse_event(event)

        async def _render_permanent_refresh_error(exc: RefreshError, *, account_id: str | None) -> str:
            message = exc.message or "Authentication token is no longer valid; re-login required."
            await proxy._write_stream_preflight_error(
                account_id=account_id,
                api_key=api_key,
                request_id=request_id,
                model=payload.model,
                start=start,
                error_code=exc.code,
                error_message=message,
                reasoning_effort=payload.reasoning.effort if payload.reasoning else None,
                service_tier=payload.service_tier,
                transport=request_transport,
                upstream_transport=upstream_stream_transport,
                useragent=useragent,
                useragent_group=useragent_group,
                conversation_id=conversation_id,
                client_ip=client_ip,
            )
            if propagate_http_errors:
                raise ProxyResponseError(
                    401,
                    openai_error(
                        exc.code,
                        message,
                        error_type="authentication_error",
                    ),
                ) from exc
            return format_sse_event(
                response_failed_event(
                    exc.code,
                    message,
                    error_type="authentication_error",
                    response_id=request_id,
                )
            )

        async def _flush_pending_post_refresh_penalties() -> None:
            nonlocal deferred_health_write_failed
            # Consume one queued penalty at a time only after that entry's
            # health write finishes (success or logged failure). Clearing the
            # whole queue first would drop later accounts if one write raises
            # or cancellation lands on an await (compact flush isolates entries
            # the same way). Each entry runs in an owned cancellation-deferring
            # task so CancelledError mid-write cannot leave a half-applied
            # tuple for cleanup to replay (double error_count).
            while pending_post_refresh_transient_penalties:
                (
                    failed_account,
                    transient_error_payload,
                    transient_error_code,
                    transient_http_status,
                    transient_extra_ordinary_errors,
                    transient_extra_capacity_errors,
                    transient_retry_after_seconds,
                    transient_burst_cooldown_recorded,
                ) = pending_post_refresh_transient_penalties[0]

                async def _apply_deferred_penalty(
                    account: Account = failed_account,
                    error_payload: UpstreamError = transient_error_payload,
                    error_code: str = transient_error_code,
                    http_status: int | None = transient_http_status,
                    extra_ordinary_errors: int = transient_extra_ordinary_errors,
                    extra_capacity_errors: int = transient_extra_capacity_errors,
                    retry_after_seconds: float | None = transient_retry_after_seconds,
                    burst_cooldown_recorded: bool = transient_burst_cooldown_recorded,
                ) -> bool:
                    try:
                        await proxy._handle_stream_error(
                            account,
                            error_payload,
                            error_code,
                            http_status=http_status,
                            **_retry_after_kwargs(retry_after_seconds),
                            **({"burst_cooldown_recorded": True} if burst_cooldown_recorded else {}),
                        )
                        await _record_remaining_transient_errors(
                            account,
                            extra_ordinary_errors=extra_ordinary_errors,
                            extra_capacity_errors=extra_capacity_errors,
                        )
                    except Exception:
                        logger.warning(
                            "Failed to flush deferred keyed stream health account_id=%s request_id=%s",
                            account.id,
                            request_id,
                            exc_info=True,
                        )
                        return False
                    return True

                apply_task = scheduler.create_task(
                    _apply_deferred_penalty(),
                    name=f"flush-deferred-keyed-stream-health-{failed_account.id}-{request_id}",
                )
                applied, cancellation = await _await_task_deferring_cancellation(apply_task)
                deferred_health_write_failed |= not applied
                del pending_post_refresh_transient_penalties[0]
                if cancellation is not None:
                    raise cancellation

        async def _flush_or_schedule_pending_post_refresh_penalties() -> None:
            if not pending_post_refresh_transient_penalties:
                return
            flush_coro = _flush_pending_post_refresh_penalties()
            current_task = asyncio.current_task()
            if current_task is not None and current_task.cancelling():
                proxy._schedule_cancel_safe_cleanup(
                    flush_coro,
                    action="flush_deferred_keyed_stream_health",
                    request_id=request_id,
                )
                return
            await flush_coro

        async def _record_remaining_transient_errors(
            account: Account,
            *,
            extra_ordinary_errors: int,
            extra_capacity_errors: int,
        ) -> None:
            if extra_capacity_errors > 0:
                await proxy._load_balancer.record_model_capacity_errors(account, extra_capacity_errors)
            if extra_ordinary_errors > 0:
                await proxy._load_balancer.record_errors(account, extra_ordinary_errors)

        async def _settle_stream_usage_before_pending_penalty(
            current_settlement: _StreamSettlement,
            *,
            settlement_order_required: bool = False,
        ) -> bool:
            nonlocal settled
            apply_pending_penalty = post_refresh_transient_replacement_selected and bool(
                pending_post_refresh_transient_penalties
            )
            wait_for_health_write = (
                settlement_order_required
                or current_settlement.settlement_order_required
                or apply_pending_penalty
                or bool(deferred_account_error_backoffs)
            )
            settle_kwargs = {"wait_for_settlement": True} if wait_for_health_write else {}
            settled_result = await proxy._settle_stream_api_key_usage(
                api_key,
                api_key_reservation,
                current_settlement,
                request_id,
                **settle_kwargs,
            )
            if not settled_result:
                return False
            # Commit settlement visibility before any cancellable health flush.
            # CancelledError during flush must not leave ``settled`` false while
            # ``usage_settlement_transferred`` is already true — that combination
            # skips both reservation cleanup and retained-queue flush.
            settled = True
            try:
                await proxy._drain_deferred_account_error_backoffs(deferred_account_error_backoffs)
            finally:
                # Route backoffs and queued stream penalties have independent
                # ownership after settlement. A failed backoff write must not
                # orphan the penalty queue in detached cancellation cleanup.
                if apply_pending_penalty:
                    await _flush_pending_post_refresh_penalties()
            return settled_result

        async def _record_or_defer_confirmed_route_backoff(account: Account) -> None:
            if api_key is not None and api_key_reservation is not None:
                deferred_account_error_backoffs.setdefault(account.id, account)
                return
            await proxy._load_balancer.record_error_backoff(account)

        async def _handle_or_defer_keyed_stream_health(
            failed_account: Account,
            failed_error: UpstreamError,
            failed_code: str,
            *,
            http_status: int | None = None,
            extra_ordinary_errors: int = 0,
            extra_capacity_errors: int = 0,
            retry_after_seconds: float | None = None,
        ) -> ClassifiedFailure:
            """Classify and either write health now or defer until after settle.

            Keyed streams keep a shared ``api_key_reservation`` open across
            mid-loop failover ``continue``/``break`` paths. Immediate
            ``_handle_stream_error`` / ``record_errors`` on those paths would
            run while the reservation is still open; queue into
            ``pending_post_refresh_transient_penalties`` instead so
            ``_settle_stream_usage_before_pending_penalty`` flushes health
            after settlement (same ordering as compact keyed mid-loop health).
            """
            if api_key is not None and api_key_reservation is not None:
                if failed_code == "token_revoked":
                    # Publish a guarded, reason-only quarantine now. The
                    # REAUTH_REQUIRED health/status write remains owned by the
                    # post-settlement path.
                    await quarantine_permanent_failure(proxy._load_balancer, failed_account, failed_code)
                classified = classify_upstream_failure(
                    error_code=failed_code,
                    error=failed_error,
                    http_status=http_status,
                    phase="first_event",
                )
                burst_cooldown_recorded = not keeps_account_in_the_walk(classified) and is_upstream_burst_rejection(
                    failure_class=classified["failure_class"],
                    http_status=http_status,
                )
                if burst_cooldown_recorded:
                    # Replica-local runtime state only (no DB write, no
                    # reservation ordering): engage it now so other requests
                    # are steered away during the burst, not after settlement.
                    await record_upstream_burst_rejection(
                        proxy._load_balancer,
                        failed_account,
                        retry_after_seconds=retry_after_seconds,
                    )
                pending_post_refresh_transient_penalties.append(
                    (
                        failed_account,
                        failed_error,
                        failed_code,
                        http_status,
                        extra_ordinary_errors,
                        extra_capacity_errors,
                        retry_after_seconds,
                        burst_cooldown_recorded,
                    )
                )
                return classified
            classified = await proxy._handle_stream_error(
                failed_account,
                failed_error,
                failed_code,
                http_status=http_status,
                **_retry_after_kwargs(retry_after_seconds),
            )
            await _record_remaining_transient_errors(
                failed_account,
                extra_ordinary_errors=extra_ordinary_errors,
                extra_capacity_errors=extra_capacity_errors,
            )
            return classified

        def _stream_owner_bound_to(account: Account) -> bool:
            """True when this request cannot move off ``account``.

            Mirrors the loop's ``can_try_other_account`` predicates: single-account
            routing, a payload already dispatched to the account (account-bound
            items such as ``reasoning``), a required previous-response /
            turn-state owner, or an input-file owner. A required owner whose
            locally verified full-input replay may still move
            (``_move_verified_fresh_replay_from_owner``) is *not* bound.
            """
            if routing_strategy == "single_account":
                return True
            if (
                require_preferred_account
                and preferred_account_id == account.id
                and verified_fresh_replay_payload is not None
            ):
                return False
            return (
                payload_replay_required_account_id == account.id
                or (require_preferred_account and preferred_account_id == account.id)
                or account.id == file_preferred_account_id
                or turn_state_owner_account_id is not None
            )

        def _burst_same_account_retry_available(account: Account, *, burst: bool) -> bool:
            if not burst:
                return False
            retries = burst_same_account_retries if burst_same_account_retry_account_id == account.id else 0
            return retries < BURST_SAME_ACCOUNT_MAX_RETRIES and proxy._remaining_budget_seconds(deadline) > 0

        def _next_burst_same_account_retry(account: Account) -> int:
            nonlocal burst_same_account_retries, burst_same_account_retry_account_id
            if burst_same_account_retry_account_id != account.id:
                burst_same_account_retry_account_id = account.id
                burst_same_account_retries = 0
            burst_same_account_retries += 1
            return burst_same_account_retries

        def _stamp_surfaced_retry_after(exc: ProxyResponseError) -> None:
            # A surfaced 429 that carried no upstream Retry-After still tells
            # the client when to come back (api.py emits the header).
            if exc.retry_after_seconds is None:
                exc.retry_after_seconds = BURST_SURFACE_RETRY_AFTER_SECONDS

        def _surfaced_429_owes_a_retry_hint(classified: ClassifiedFailure, *, burst: bool) -> bool:
            # A burst rejection and a 429 whose usage limit is proven only by
            # its message are the same envelope as far as the client is
            # concerned: no upstream ``Retry-After``, no ``error.resets_at``.
            # Reading the limit off the message must not cost the client the
            # only wait guidance the rejection carries.
            return burst or is_message_derived_usage_limit_rejection(classified)

        async def _drain_pending_post_refresh_penalty_on_terminal(
            current_settlement: _StreamSettlement,
            *,
            settlement_order_required: bool = False,
        ) -> bool:
            nonlocal post_refresh_transient_replacement_selected, settled
            if pending_post_refresh_transient_penalties or deferred_account_error_backoffs:
                # A failed replacement selection still ends the request. Mark
                # it as terminal so the deferred failure is settled and
                # recorded before this path returns or re-raises.
                if pending_post_refresh_transient_penalties:
                    post_refresh_transient_replacement_selected = True
                settled = await _settle_stream_usage_before_pending_penalty(current_settlement)
                return settled
            if settlement_order_required and not settled:
                return await _settle_stream_usage_before_pending_penalty(
                    current_settlement, settlement_order_required=True
                )
            return True

        async def _write_post_terminal_health(
            account: Account,
            error: UpstreamError,
            code: str,
            *,
            http_status: int | None = None,
            upstream_http_status: int | None = None,
        ) -> bool:
            try:
                if upstream_http_status is not None:
                    await proxy._handle_stream_error(account, error, code, upstream_http_status=upstream_http_status)
                elif http_status is None:
                    await proxy._handle_stream_error(account, error, code)
                else:
                    await proxy._handle_stream_error(account, error, code, http_status=http_status)
            except Exception:
                logger.warning(
                    "Failed to write post-terminal stream health account_id=%s request_id=%s",
                    account.id,
                    request_id,
                    exc_info=True,
                )
                return False
            return True

        def _record_retryable_stream_error(
            error: _RetryableStreamError,
            *,
            is_transport: bool,
        ) -> None:
            nonlocal last_retryable_stream_error, last_retryable_error_is_transport, last_security_work_retry_error
            last_retryable_stream_error = error
            last_retryable_error_is_transport = is_transport
            last_security_work_retry_error = None

        def _record_security_work_retry_error(error: _RetryableStreamError) -> None:
            nonlocal last_security_work_retry_error, last_retryable_stream_error, last_retryable_error_is_transport
            last_security_work_retry_error = error
            last_retryable_stream_error = None
            last_retryable_error_is_transport = False

        def _is_confirmed_native_exhaustion() -> bool:
            return (
                preserve_native_failure_lifecycle
                and last_retryable_error_is_transport
                and last_retryable_stream_error is not None
                and last_retryable_stream_error.code in SYNTHETIC_TRANSPORT_FAILURE_CODES
                and last_account_model_rejection is None
                and last_security_work_retry_error is None
                and last_permanent_refresh_error is None
                and not (propagate_http_errors and last_transient_exc is not None)
                and last_pre_dispatch_transport_error is None
            )

        async def _render_retryable_exhaustion_terminal(
            retryable_error: _RetryableStreamError,
            *,
            confirmed_native_exhaustion: bool,
            settled_at_exhaustion: bool,
            write_request_log: bool,
        ) -> str | None:
            is_synthetic_transport = retryable_error.code in SYNTHETIC_TRANSPORT_FAILURE_CODES and not (
                retryable_error.code == "stream_idle_timeout" and not retryable_error.is_local
            )
            event = _response_failed_event_from_upstream_error(
                retryable_error.code,
                retryable_error.error,
                error_type=("authentication_error" if retryable_error.code == "token_revoked" else "server_error"),
                response_id=request_id,
                synthetic=is_synthetic_transport,
            )
            if confirmed_native_exhaustion:
                saved_error = retryable_error.error
                for field in ("resets_at", "resets_in_seconds"):
                    value = saved_error.get(field)
                    if _is_finite_number(value):
                        event["response"]["error"][field] = value
            retries_exhausted_msg = str(retryable_error.error.get("message") or "Upstream error")
            if is_synthetic_transport:
                event = synthetic_transport_failure_event(event)
            # Native consumers can close at the terminal yield. Record any
            # missing attempt log before the event leaves this generator.
            if write_request_log:
                await proxy._write_request_log(
                    affinity_observation=affinity_observation,
                    account_id=None,
                    api_key=api_key,
                    request_id=request_id,
                    model=payload.model,
                    latency_ms=int((clock.monotonic() - start) * 1000),
                    status="error",
                    error_code=retryable_error.code,
                    error_message=retries_exhausted_msg,
                    reasoning_effort=client_reasoning_effort_for_log(payload),
                    transport=request_transport,
                    upstream_transport=upstream_stream_transport,
                    service_tier=payload.service_tier,
                    requested_service_tier=payload.service_tier,
                    useragent=useragent,
                    useragent_group=useragent_group,
                    conversation_id=conversation_id,
                    client_ip=client_ip,
                )
            block = format_sse_event(event)
            if confirmed_native_exhaustion:
                if not settled_at_exhaustion or deferred_health_write_failed:
                    return None
                block = TransportRetryExhaustedSse(block)
            return block

        async def _render_security_work_exhaustion_terminal(
            security_error: _RetryableStreamError,
            *,
            write_request_log: bool,
        ) -> str:
            message = security_error.error.get("message") or "Security work authorization is required"
            event = response_failed_event(
                security_error.code,
                message,
                response_id=request_id,
            )
            block = format_sse_event(event)
            if write_request_log:
                await proxy._write_request_log(
                    affinity_observation=affinity_observation,
                    account_id=None,
                    api_key=api_key,
                    request_id=request_id,
                    model=payload.model,
                    latency_ms=int((clock.monotonic() - start) * 1000),
                    status="error",
                    error_code=security_error.code,
                    error_message=message,
                    reasoning_effort=client_reasoning_effort_for_log(payload),
                    transport=request_transport,
                    upstream_transport=upstream_stream_transport,
                    service_tier=payload.service_tier,
                    requested_service_tier=payload.service_tier,
                    useragent=useragent,
                    useragent_group=useragent_group,
                    conversation_id=conversation_id,
                    client_ip=client_ip,
                )
            return block

        async def _finalize_terminal_settlement_after_downstream_close(
            current_settlement: _StreamSettlement,
            account: Account,
            *,
            settlement_order_required: bool = False,
            upstream_http_status: int | None = None,
        ) -> None:
            """Settle usage then write account health after the client went away.

            ``_StreamSettlement`` has no HTTP-status field, so a caller that
            reached here from an HTTP-coded failure must pass
            ``upstream_http_status`` for the soft-overload window to see that
            the settlement's ``error_code`` was HTTP-derived rather than a
            status-less stream terminal.
            """
            nonlocal settled

            async def _finalize() -> None:
                nonlocal settled
                if not settled:
                    settled = await _settle_stream_usage_before_pending_penalty(
                        current_settlement,
                        settlement_order_required=settlement_order_required,
                    )
                if not settled:
                    return
                if current_settlement.account_health_error:
                    await _write_post_terminal_health(
                        account,
                        _stream_settlement_error_payload(current_settlement),
                        current_settlement.error_code or "upstream_error",
                        upstream_http_status=upstream_http_status,
                    )
                elif current_settlement.record_success:
                    await proxy._load_balancer.record_success(account)

            finalize_task = scheduler.create_task(_finalize(), name=f"stream-terminal-settlement-{request_id}")
            _, cancellation = await _await_task_deferring_cancellation(finalize_task)
            if cancellation is not None:
                raise cancellation

        async def _wait_for_process_network_recovery(
            account: Account,
            *,
            error_code: str | None,
            retryable_same_contract: bool,
            failed_session: aiohttp.ClientSession | None = None,
        ) -> NetworkRecoveryDecision:
            network_recovery.account_id = account.id
            return await network_recovery.wait(
                error_code=error_code,
                retryable_same_contract=retryable_same_contract,
                deadline=deadline,
                rotate_shared_client=True,
                failed_session=failed_session,
            )

        async def _settle_process_network_budget_exhaustion(
            account: Account,
            settlement: _StreamSettlement,
        ) -> None:
            nonlocal settled
            settlement.status = "error"
            settlement.record_success = False
            settlement.account_health_error = False
            settlement.error_code = "upstream_request_timeout"
            settlement.error_message = "Proxy request budget exhausted"
            settlement.error = {"message": "Proxy request budget exhausted"}
            await proxy._write_stream_preflight_error(
                affinity_observation=affinity_observation,
                account_id=account.id,
                api_key=api_key,
                request_id=request_id,
                model=payload.model,
                start=start,
                error_code="upstream_request_timeout",
                error_message="Proxy request budget exhausted",
                reasoning_effort=client_reasoning_effort_for_log(payload),
                service_tier=payload.service_tier,
                transport=request_transport,
                upstream_transport=upstream_stream_transport,
                useragent=useragent,
                useragent_group=useragent_group,
                conversation_id=conversation_id,
                client_ip=client_ip,
            )
            settled = await _settle_stream_usage_before_pending_penalty(settlement)

        def _authorize_payload_dispatch(account: Account) -> bool:
            required_account_id = payload_replay_required_account_id
            if required_account_id is not None and required_account_id != account.id:
                raise ProxyResponseError(
                    502,
                    openai_error(
                        "previous_response_owner_unavailable",
                        "Request payload owner account is unavailable; retry later.",
                        error_type="server_error",
                    ),
                )
            return required_account_id is None and not responses_payload_is_account_neutral_fresh_replay(
                payload.to_replay_safety_payload()
            )

        def _move_verified_fresh_replay_from_owner(*, account_id: str, outcome: str) -> bool:
            # Only a proxy-injected owner anchor with locally verified full
            # input may move; the failed owner stays excluded so sticky
            # selection cannot immediately loop back to it.
            nonlocal affinity, payload, payload_replay_required_account_id
            nonlocal preferred_account_id, require_preferred_account, verified_fresh_replay_payload
            if not (
                require_preferred_account
                and preferred_account_id == account_id
                and verified_fresh_replay_payload is not None
            ):
                return False
            if not responses_payload_is_account_neutral_fresh_replay(
                verified_fresh_replay_payload.to_replay_safety_payload()
            ):
                return False
            payload = verified_fresh_replay_payload
            payload_replay_required_account_id = None
            verified_fresh_replay_payload = None
            excluded_account_ids.add(account_id)
            preferred_account_id = None
            require_preferred_account = False
            affinity = replace(affinity, reallocate_sticky=True)
            logger.info(
                "cross_transport_verified_fresh_replay request_id=%s outcome=%s account_id=%s",
                request_id,
                outcome,
                account_id,
            )
            return True

        def _move_previsible_account_rejection_from_dispatch_owner(*, account_id: str, outcome: str) -> bool:
            """Move a rejected first-turn body after upstream rejected this account.

            A non-neutral body is pinned once dispatched because an ambiguous
            transport failure may have created account-owned state.  A
            pre-visible permanent account rejection is different: upstream
            rejected the credential/account before it could execute the turn.
            For an otherwise unanchored first turn, remove only the known
            response-owned bookkeeping and require the resulting wire body to
            pass the shared account-neutral replay gate before moving it.
            """

            nonlocal affinity, payload, payload_replay_required_account_id
            if (
                require_preferred_account
                or preferred_account_id is not None
                or file_preferred_account_id is not None
                or turn_state_owner_account_id is not None
                or routing_strategy == "single_account"
                or payload.previous_response_id is not None
                or payload_replay_required_account_id not in (None, account_id)
            ):
                return False

            replay_payload = payload
            replay_safety_payload = replay_payload.to_replay_safety_payload()
            if not responses_payload_is_account_neutral_fresh_replay(replay_safety_payload):
                input_items = replay_payload.input
                if not isinstance(input_items, list) or not input_items:
                    return False
                projection = project_responses_input_for_account_neutral_fresh_replay(
                    input_items,
                    stored_count=len(input_items),
                )
                if projection is None:
                    return False
                replay_payload = replay_payload.model_copy(update={"input": projection.input_items})
                if not responses_payload_is_account_neutral_fresh_replay(replay_payload.to_replay_safety_payload()):
                    return False

            payload = replay_payload
            payload_replay_required_account_id = None
            excluded_account_ids.add(account_id)
            affinity = replace(affinity, reallocate_sticky=True)
            logger.info(
                "previsible_account_rejection_replay request_id=%s outcome=%s account_id=%s",
                request_id,
                outcome,
                account_id,
            )
            return True

        def _move_previsible_quota_rejection_from_soft_owner(*, account_id: str, outcome: str) -> bool:
            """Make a rejected full resend portable without crossing hard ownership."""

            nonlocal affinity, payload, payload_replay_required_account_id
            if (
                payload_replay_required_account_id != account_id
                or require_preferred_account
                or file_preferred_account_id is not None
                or turn_state_owner_account_id is not None
                or routing_strategy == "single_account"
            ):
                return False
            projected = _project_unanchored_account_neutral_replay(payload)
            if projected is None:
                return False
            payload = projected
            payload_replay_required_account_id = None
            affinity = replace(affinity, reallocate_sticky=True)
            logger.info(
                "previsible_quota_account_neutral_replay request_id=%s outcome=%s account_id=%s",
                request_id,
                outcome,
                account_id,
            )
            return True

        async def _stream_post_refresh_with_capacity_recovery(
            account: Account,
            *,
            settlement: _StreamSettlement,
            can_try_other_account: bool,
            tool_call_dedupe: _WebSocketUpstreamControl,
        ) -> AsyncGenerator[str, None]:
            nonlocal last_transient_exc
            transient_retries = 0
            transient_ordinary_retry_errors = 0
            transient_capacity_retry_errors = 0

            async def _iter_stream_once() -> AsyncGenerator[str, None]:
                inner_stream = proxy._stream_once(
                    account,
                    payload,
                    headers,
                    request_id,
                    False,
                    request_started_at=start,
                    affinity_observation=affinity_observation,
                    allow_transient_retry=True,
                    api_key=api_key,
                    api_key_reservation=api_key_reservation,
                    settlement=settlement,
                    suppress_text_done_events=suppress_text_done_events,
                    upstream_stream_transport=upstream_stream_transport,
                    request_transport=request_transport,
                    concurrency_caps=concurrency_caps,
                    useragent=useragent,
                    useragent_group=useragent_group,
                    conversation_id=conversation_id,
                    client_ip=client_ip,
                    tool_call_dedupe=tool_call_dedupe,
                    enforce_openai_sdk_contract=enforce_openai_sdk_contract,
                    thread_cache_identity=ThreadCacheIdentity(thread_cache_identity_mode, account.id),
                )
                try:
                    try:
                        async for line in inner_stream:
                            yield line
                    finally:
                        close_task = scheduler.create_task(
                            inner_stream.aclose(),
                            name=f"stream-post-refresh-inner-close-{request_id}",
                        )
                        _, close_cancellation = await _await_task_deferring_cancellation(close_task)
                        if close_cancellation is not None:
                            raise close_cancellation
                except ProxyResponseError as exc:
                    if is_confirmed_pre_dispatch_transport_error(exc):
                        # Keep dispatch provenance intact for the outer account
                        # failover handler. Converting this into the generic
                        # transient wrapper would authorize same-account replay
                        # and lose the confirmed dead-route backoff semantics.
                        raise
                    error = _parse_openai_error(exc.payload)
                    error_code = _normalize_error_code(
                        error.code if error else None,
                        error.type if error else None,
                    )
                    error_message = error.message if error else None
                    retryable_connect_failure = bool(
                        exc.failure_phase == "connect"
                        and _facade()._should_retry_transient_stream_error(error_code, error_message)
                    )
                    retryable_capacity_rejection = bool(
                        is_upstream_model_capacity_error(error_message)
                        and _facade()._should_retry_transient_stream_error(error_code, error_message)
                    )
                    if retryable_connect_failure or retryable_capacity_rejection:
                        raise _TransientStreamError(
                            error_code or "upstream_error",
                            _upstream_error_from_openai(error),
                            account_health_error=retryable_connect_failure,
                        ) from exc
                    raise

            while True:
                settlement.reset()
                # Rebind per attempt: a capacity keepalive may have handed this
                # generator to another task since the request-entry binding.
                set_resilience_toggles(resilience)
                stream_timeout_tokens = _facade()._push_stream_attempt_timeout_overrides(
                    proxy._remaining_budget_seconds(deadline)
                )
                try:
                    attempt_stream = _iter_stream_once()
                    try:
                        try:
                            async for line in attempt_stream:
                                yield line
                        finally:
                            close_task = scheduler.create_task(
                                attempt_stream.aclose(),
                                name=f"stream-post-refresh-close-{request_id}",
                            )
                            _, close_cancellation = await _await_task_deferring_cancellation(close_task)
                            if close_cancellation is not None:
                                raise close_cancellation
                    except (asyncio.CancelledError, GeneratorExit):
                        # A terminal frame may already have been yielded when
                        # downstream cancellation is delivered on the next
                        # generator resume. Finalize that terminal usage and
                        # health result before propagating cancellation so the
                        # reservation is not released as abandoned.
                        if settlement.status in {"success", "error"} and not settled:
                            await _finalize_terminal_settlement_after_downstream_close(
                                settlement,
                                account,
                                settlement_order_required=True,
                            )
                        raise
                    network_recovery.log_recovered()
                    return
                except _TerminalStreamError:
                    # `_stream_once()` has already yielded the terminal event.
                    # Returning preserves fail-closed delivery: replaying here
                    # could duplicate a request that reached the upstream.
                    return
                except _TransientStreamError as exc:
                    recovery_decision = await _wait_for_process_network_recovery(
                        account,
                        error_code=exc.code,
                        retryable_same_contract=False,
                        failed_session=None,
                    )
                    if recovery_decision == "retry":
                        continue
                    if recovery_decision == "exhausted":
                        raise ProxyResponseError(
                            502,
                            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
                        ) from exc
                    transient_retries += 1
                    if (
                        transient_retries < _facade()._MAX_TRANSIENT_SAME_ACCOUNT_RETRIES
                        and proxy._remaining_budget_seconds(deadline) > 0
                        and not settlement.downstream_visible
                    ):
                        attempt_classified = classify_upstream_failure(
                            error_code=exc.code,
                            error=exc.error,
                            http_status=502,
                            phase="first_event",
                        )
                        if keeps_account_in_the_walk(attempt_classified):
                            transient_capacity_retry_errors += 1
                        else:
                            transient_ordinary_retry_errors += 1
                        delay = backoff_seconds(transient_retries)
                        _facade().logger.info(
                            "Transient post-refresh stream error, retrying same account "
                            "request_id=%s account_id=%s retry=%s/%s delay=%.2fs code=%s",
                            request_id,
                            account.id,
                            transient_retries,
                            _facade()._MAX_TRANSIENT_SAME_ACCOUNT_RETRIES,
                            delay,
                            exc.code,
                        )
                        await scheduler.sleep(delay)
                        continue
                    error_message = str(exc.error.get("message") or "Upstream error")
                    settlement.record_success = False
                    settlement.error_code = exc.code
                    settlement.error_message = error_message
                    settlement.error = exc.error
                    settlement.account_health_error = (
                        _facade()._should_penalize_stream_error(exc.code, error_message)
                        or is_upstream_model_capacity_error(error_message)
                        or exc.account_health_error
                    )
                    if settlement.account_health_error:
                        pending_post_refresh_transient_penalties.append(
                            (
                                account,
                                _stream_settlement_error_payload(settlement),
                                settlement.error_code or "upstream_error",
                                502,
                                transient_ordinary_retry_errors,
                                transient_capacity_retry_errors,
                                None,
                                False,
                            )
                        )
                    if can_try_other_account:
                        retry_exc = ProxyResponseError(502, openai_error(exc.code, error_message))
                        setattr(retry_exc, _POST_REFRESH_TRANSIENT_EXHAUSTED_ATTR, True)
                        raise retry_exc from exc
                    yield format_sse_event(
                        _response_failed_event_from_upstream_error(
                            exc.code,
                            exc.error,
                            response_id=settlement.response_id or request_id,
                        )
                    )
                    return
                except ProxyResponseError as exc:
                    if _must_abort_native_transport_failure(
                        exc,
                        downstream_visible=settlement.downstream_visible,
                    ):
                        raise
                    error = _parse_openai_error(exc.payload)
                    error_code = _normalize_error_code(
                        error.code if error else None,
                        error.type if error else None,
                    )
                    recovery_decision = await _wait_for_process_network_recovery(
                        account,
                        error_code=error_code,
                        retryable_same_contract=exc.retryable_same_contract,
                        failed_session=exc.failed_session,
                    )
                    if recovery_decision == "retry":
                        continue
                    if recovery_decision == "exhausted":
                        raise ProxyResponseError(
                            502,
                            openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
                        ) from exc
                    if error_code != "account_response_create_cap":
                        raise
                    last_transient_exc = exc
                    if can_try_other_account:
                        raise
                    recovery_sleep_seconds = _account_selection_recovery_sleep_seconds(
                        AccountSelection(
                            account=None,
                            error_message=error.message if error else None,
                            error_code=error_code,
                        )
                    )
                    if recovery_sleep_seconds is None or proxy._remaining_budget_seconds(deadline) <= 0:
                        raise
                    async for wait_event in _iter_account_capacity_recovery_wait(
                        request_id=request_id,
                        model=payload.model,
                        account_id=account.id,
                        error_message=error.message if error else None,
                        recovery_sleep_seconds=recovery_sleep_seconds,
                        remaining_budget_seconds=proxy._remaining_budget_seconds(deadline),
                        emit_keepalives=not propagate_http_errors or not enforce_openai_sdk_contract,
                        stage="post_refresh_response_create",
                        scheduler=scheduler,
                        clock=clock,
                    ):
                        yield wait_event
                    if proxy._remaining_budget_seconds(deadline) <= 0:
                        raise
                finally:
                    pop_stream_timeout_overrides(stream_timeout_tokens)

        def _record_upstream_transport_metric_once(status: str) -> None:
            nonlocal upstream_transport_metric_recorded
            if upstream_transport_metric_recorded:
                return
            upstream_transport_metric_recorded = True
            _record_upstream_transport_decision(
                downstream_transport=request_transport,
                upstream_transport=upstream_stream_transport,
                policy=upstream_transport_policy_label,
                sticky=upstream_transport_sticky,
                status=status,
            )

        async def _render_account_model_rejection(
            exc: ProxyResponseError,
            *,
            account_id: str | None,
        ) -> str:
            error = _parse_openai_error(exc.payload)
            error_code = (
                _normalize_error_code(
                    error.code if error else None,
                    error.type if error else None,
                )
                or "invalid_request_error"
            )
            error_message = error.message if error and error.message else "Upstream rejected the requested model"
            event = response_failed_event(
                error_code,
                error_message,
                error_type=(error.type if error else None) or "invalid_request_error",
                response_id=request_id,
                error_param=error.param_state if error else None,
            )
            _apply_error_metadata(event["response"]["error"], error)
            if not any_attempt_logged:
                await proxy._write_request_log(
                    affinity_observation=affinity_observation,
                    account_id=account_id,
                    api_key=api_key,
                    request_id=request_id,
                    model=payload.model,
                    latency_ms=int((clock.monotonic() - start) * 1000),
                    status="error",
                    error_code=error_code,
                    error_message=error_message,
                    reasoning_effort=client_reasoning_effort_for_log(payload),
                    transport=request_transport,
                    upstream_transport=upstream_stream_transport,
                    service_tier=payload.service_tier,
                    requested_service_tier=payload.service_tier,
                    useragent=useragent,
                    useragent_group=useragent_group,
                    conversation_id=conversation_id,
                    client_ip=client_ip,
                )
            return format_sse_event(event)

        async def _retry_account_model_rejection(
            exc: ProxyResponseError,
            account: Account,
            *,
            outcome: str,
        ) -> bool | None:
            nonlocal affinity, current_account_lease
            nonlocal account_model_replay_attempted
            nonlocal last_account_model_rejection, last_account_model_rejection_account_id
            error = _parse_openai_error(exc.payload)
            error_code = _normalize_error_code(
                error.code if error else None,
                error.type if error else None,
            )
            if not _is_account_model_unsupported_error(
                code=error_code,
                message=error.message if error else None,
                model=payload.model,
            ):
                return None
            can_move_verified_owner = bool(
                require_preferred_account
                and preferred_account_id == account.id
                and verified_fresh_replay_payload is not None
            )
            can_try_other_account = bool(
                not account_model_replay_attempted
                and attempt < max_attempts - 1
                and (
                    can_move_verified_owner
                    or (not require_preferred_account and account.id != file_preferred_account_id)
                )
            )
            if not can_try_other_account:
                return False
            logger.info(
                "Retrying stream after account/model rejection request_id=%s account_id=%s model=%s phase=%s reason=%s",
                request_id,
                account.id,
                payload.model,
                outcome,
                _ACCOUNT_MODEL_UNSUPPORTED_ERROR_CODE,
            )
            account_model_replay_attempted = True
            last_account_model_rejection = exc
            last_account_model_rejection_account_id = account.id
            await _release_tracked_stream_lease(current_account_lease)
            current_account_lease = None
            if not _move_verified_fresh_replay_from_owner(
                account_id=account.id,
                outcome=outcome,
            ):
                excluded_account_ids.add(account.id)
                affinity = replace(affinity, reallocate_sticky=True)
            return True

        try:
            # From this exact point the service finalizer below owns reservation
            # settlement/release. Preflight failures before this boundary are
            # still owned by the originating API startup guard.
            _signal_propagated_responses_service_cleanup_ready()
            previous_response_owner_account_id: str | None = None
            if (
                payload.previous_response_id is None
                and turn_state_header_present
                and turn_state_owner_account_id is None
                and rewritten_file_account_id is None
                and responses_payload_is_account_neutral_fresh_replay(payload.to_replay_safety_payload())
            ):
                # Stale x-codex-turn-state (synthesized or real) with no stored
                # previous_response_id on an account-neutral body: strip it instead of
                # permanently failing closed with 502.
                headers = {k: v for k, v in headers.items() if k.lower() != "x-codex-turn-state"}
                turn_state = None
                turn_state_header_present = False
                turn_state_is_synthesized = False
                if affinity.kind == "turn_state":
                    affinity = replace(
                        affinity, key=None, kind=None, reallocate_sticky=True, legacy_codex_session_key=None
                    )
                    affinity_observation = AffinityObservation.retaining_source(affinity_observation.source, affinity)
            owner_miss_continuation = payload.previous_response_id is not None or (
                turn_state_is_synthesized
                and turn_state != synthesized_turn_state
                and turn_state_owner_account_id is None
                and rewritten_file_account_id is None
                and not responses_payload_is_account_neutral_fresh_replay(payload.to_replay_safety_payload())
            )
            if owner_miss_continuation:
                previous_response_lookup_session_id = _owner_lookup_session_id_from_headers(headers)
                if payload.previous_response_id is not None:
                    preferred_account_id = await proxy._resolve_websocket_previous_response_owner(
                        previous_response_id=payload.previous_response_id,
                        api_key=api_key,
                        session_id=previous_response_lookup_session_id,
                        surface="http_stream",
                    )
                    previous_response_owner_account_id = preferred_account_id
                require_preferred_account = preferred_account_id is not None
                # `previous_response_id` is a stored-object continuation, so it
                # remains hard owner-bound even when the request also carries a
                # soft prompt-cache affinity key. A different account may have a
                # warmer cache, but it cannot safely resolve the stored response.
                if preferred_account_id is None and turn_state_owner_account_id is None:
                    # File pins and unresolved client turn-state are hard
                    # continuity boundaries. A physically blank header still
                    # counts as client input, while a synthetic-shaped marker
                    # may use the compatibility fallback.
                    if rewritten_file_account_id is not None or (
                        turn_state_header_present and not turn_state_is_synthesized
                    ):
                        selection_candidates: tuple[Account, ...] = ()
                    else:
                        # Preserve the compatibility fallback for an owner miss
                        # when exactly one subscription account is in scope.
                        # Routing eligibility cannot identify a missing owner.
                        try:
                            selection_candidates = await proxy._load_balancer.list_continuity_owner_candidates(
                                account_ids=(
                                    api_key.assigned_account_ids
                                    if api_key is not None and api_key.account_assignment_scope_enabled
                                    else None
                                ),
                            )
                        except Exception:
                            logger.exception(
                                "Failed to list HTTP stream owner-miss candidates request_id=%s",
                                request_id,
                            )
                            selection_candidates = ()
                    if len(selection_candidates) != 1:
                        message = PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_MESSAGE
                        _record_continuity_fail_closed(
                            surface="http_stream",
                            reason="owner_account_unavailable",
                            previous_response_id=payload.previous_response_id,
                            session_id=previous_response_lookup_session_id,
                            upstream_error_code="owner_lookup_miss",
                        )
                        event = response_failed_event(
                            PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_CODE,
                            message,
                            response_id=request_id,
                        )
                        await proxy._write_request_log(
                            affinity_observation=affinity_observation,
                            account_id=None,
                            api_key=api_key,
                            request_id=request_id,
                            model=payload.model,
                            latency_ms=int((clock.monotonic() - start) * 1000),
                            status="error",
                            error_code=PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_CODE,
                            error_message=message,
                            reasoning_effort=client_reasoning_effort_for_log(payload),
                            transport=request_transport,
                            upstream_transport=upstream_stream_transport,
                            service_tier=payload.service_tier,
                            requested_service_tier=payload.service_tier,
                            useragent=useragent,
                            useragent_group=useragent_group,
                            conversation_id=conversation_id,
                            client_ip=client_ip,
                        )
                        if propagate_http_errors:
                            raise ProxyResponseError(
                                502,
                                openai_error(PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_CODE, message),
                            )
                        yield format_sse_event(event)
                        return
                    preferred_account_id = selection_candidates[0].id
                    require_preferred_account = True
            # File and previous-response ownership are peers, not fallback
            # preferences. Resolve both before selection so a conflict cannot
            # be hidden by whichever source happened to run first. A hard turn
            # state is checked against this required owner by the balancer.
            try:
                preferred_account_id = resolve_required_account_id(
                    ("bridge owner", bridge_required_account_id),
                    ("turn state", turn_state_owner_account_id),
                    ("previous response", preferred_account_id),
                    ("input file", rewritten_file_account_id),
                )
                require_preferred_account = (
                    require_preferred_account
                    or turn_state_owner_account_id is not None
                    or bridge_required_account_id is not None
                )
            except ProxyResponseError:
                if (
                    payload.previous_response_id is not None
                    or rewritten_file_account_id is not None
                    or verified_fresh_replay_payload is None
                ):
                    raise
                # Full-history unanchored request with verified portable replay whose
                # turn-state/bridge sources drifted across an earlier account rotation:
                # clear stale affinity and switch to verified payload instead of failing closed.
                headers = {k: v for k, v in headers.items() if k.lower() != "x-codex-turn-state"}
                payload = verified_fresh_replay_payload
                verified_fresh_replay_payload = None
                turn_state = None
                turn_state_header_present = False
                turn_state_is_synthesized = False
                turn_state_owner_account_id = None
                bridge_required_account_id = None
                preferred_account_id = None
                require_preferred_account = False
                if affinity.kind == "turn_state":
                    affinity = replace(
                        affinity,
                        key=None,
                        kind=None,
                        reallocate_sticky=True,
                        legacy_codex_session_key=None,
                    )
                else:
                    affinity = replace(affinity, reallocate_sticky=True, legacy_codex_session_key=None)
                affinity_observation = AffinityObservation.retaining_source(affinity_observation.source, affinity)
                logger.info(
                    "continuity_conflict_resolved_preflight request_id=%s outcome=reallocate_to_healthy_account",
                    request_id,
                )
            file_required_preferred_account = rewritten_file_account_id is not None
            for attempt in range(max_attempts):
                remaining_budget = proxy._remaining_budget_seconds(deadline)
                if remaining_budget <= 0:
                    await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                    _facade().logger.warning(
                        "Proxy request budget exhausted before retry request_id=%s attempt=%s",
                        request_id,
                        attempt + 1,
                    )
                    await proxy._write_stream_preflight_error(
                        affinity_observation=affinity_observation,
                        account_id=None,
                        api_key=api_key,
                        request_id=request_id,
                        model=payload.model,
                        start=start,
                        error_code="upstream_request_timeout",
                        error_message="Proxy request budget exhausted",
                        reasoning_effort=client_reasoning_effort_for_log(payload),
                        service_tier=payload.service_tier,
                        transport=request_transport,
                        upstream_transport=upstream_stream_transport,
                        useragent=useragent,
                        useragent_group=useragent_group,
                        conversation_id=conversation_id,
                        client_ip=client_ip,
                    )
                    if preserve_native_failure_lifecycle:
                        return
                    yield format_sse_event(_facade()._proxy_request_timeout_event(request_id))
                    return
                while True:
                    effective_preferred_account_id = resolve_required_account_id(
                        ("continuation", preferred_account_id),
                        ("dispatched payload", payload_replay_required_account_id),
                    )
                    effective_require_preferred_account = (
                        require_preferred_account or payload_replay_required_account_id is not None
                    )
                    try:
                        with track_refresh_requests() as refresh_activity:
                            selection = await proxy._select_account_with_budget_compatible(
                                deadline,
                                request_id=request_id,
                                kind="stream",
                                api_key=api_key,
                                affinity_policy=affinity,
                                prefer_earlier_reset_accounts=prefer_earlier_reset,
                                prefer_earlier_reset_window=_facade()._prefer_earlier_reset_window(settings),
                                routing_strategy=routing_strategy,
                                model=payload.model,
                                service_tier=payload.service_tier,
                                exclude_account_ids=excluded_account_ids,
                                preferred_account_id=effective_preferred_account_id,
                                preferred_account_is_continuity_owner=(
                                    previous_response_owner_account_id is not None
                                    and effective_preferred_account_id == previous_response_owner_account_id
                                ),
                                require_security_work_authorized=require_security_work_authorized,
                                lease_kind="stream",
                                estimated_lease_tokens=estimated_lease_tokens,
                                # Keep stored-object and file ownership strict. The
                                # verified-fresh replay branch below removes its
                                # anchor before it permits cross-account movement.
                                fallback_on_preferred_account_unavailable=not (
                                    effective_require_preferred_account or file_required_preferred_account
                                ),
                            )
                    except ProxyResponseError as exc:
                        await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                        error = _parse_openai_error(exc.payload)
                        error_code = _normalize_error_code(error.code if error else None, error.type if error else None)
                        error_message = error.message if error else None
                        if _facade()._is_proxy_budget_exhausted_error(exc):
                            await proxy._write_stream_preflight_error(
                                affinity_observation=affinity_observation,
                                account_id=None,
                                api_key=api_key,
                                request_id=request_id,
                                model=payload.model,
                                start=start,
                                error_code="upstream_request_timeout",
                                error_message="Proxy request budget exhausted",
                                reasoning_effort=client_reasoning_effort_for_log(payload),
                                service_tier=payload.service_tier,
                                transport=request_transport,
                                upstream_transport=upstream_stream_transport,
                                useragent=useragent,
                                useragent_group=useragent_group,
                                conversation_id=conversation_id,
                                client_ip=client_ip,
                            )
                            if preserve_native_failure_lifecycle:
                                return
                            yield format_sse_event(_facade()._proxy_request_timeout_event(request_id))
                            return
                        event = response_failed_event(
                            error_code,
                            error_message or "Upstream unavailable",
                            error_type=(error.type or "server_error") if error else "server_error",
                            response_id=request_id,
                        )
                        _apply_error_metadata(event["response"]["error"], error)
                        yield format_sse_event(event)
                        return
                    account = selection.account
                    if account is not None or refresh_activity.requested:
                        selector_proof_unattempted = False
                    current_account_lease = selection.lease
                    if selection.lease is not None:
                        account_leases.append(selection.lease)
                    if (
                        not account
                        and require_security_work_authorized
                        and selection.error_code
                        in (
                            _facade()._NO_SECURITY_WORK_AUTHORIZED_ACCOUNTS_CODE,
                            SECURITY_WORK_AUTHORIZED_ACCOUNTS_EXHAUSTED,
                        )
                    ):
                        _facade().logger.info(
                            "No security-work-authorized account available for stream retry; "
                            "continuing normal account failover request_id=%s",
                            request_id,
                        )
                        yield format_sse_event(
                            _facade()._security_work_advisory_event(
                                code=_facade()._NO_SECURITY_WORK_AUTHORIZED_ACCOUNTS_CODE,
                                message=_facade()._SECURITY_WORK_NO_AUTHORIZED_ACCOUNTS_MESSAGE,
                                request_id=request_id,
                                action="continue_normal_selection",
                            )
                        )
                        require_security_work_authorized = False
                        continue
                    if not account and deferred_capacity_account is not None:
                        deferred_error = _parse_openai_error(last_transient_exc.payload) if last_transient_exc else None
                        recovery_sleep_seconds = _account_selection_recovery_sleep_seconds(
                            AccountSelection(
                                account=None,
                                error_message=deferred_error.message if deferred_error else None,
                                error_code="account_response_create_cap",
                            )
                        )
                        if recovery_sleep_seconds is not None:
                            remaining_budget_seconds = proxy._remaining_budget_seconds(deadline)
                            if remaining_budget_seconds <= 0:
                                if propagate_http_errors and last_transient_exc is not None:
                                    raise last_transient_exc
                                event = response_failed_event(
                                    "account_response_create_cap",
                                    (deferred_error.message if deferred_error else None)
                                    or "Account response-create concurrency limit reached",
                                    error_type=(deferred_error.type if deferred_error else None) or "server_error",
                                    response_id=request_id,
                                )
                                yield format_sse_event(event)
                                return
                            capacity_account = deferred_capacity_account
                            capacity_account_id = capacity_account.id
                            excluded_account_ids.discard(capacity_account_id)
                            async for wait_event in _iter_account_capacity_recovery_wait(
                                request_id=request_id,
                                model=payload.model,
                                account_id=capacity_account_id,
                                error_message=deferred_error.message if deferred_error else None,
                                recovery_sleep_seconds=recovery_sleep_seconds,
                                remaining_budget_seconds=proxy._remaining_budget_seconds(deadline),
                                emit_keepalives=not propagate_http_errors or not enforce_openai_sdk_contract,
                                stage="response_create_no_alternate",
                                scheduler=scheduler,
                                clock=clock,
                            ):
                                yield wait_event
                            if proxy._remaining_budget_seconds(deadline) <= 0:
                                if propagate_http_errors and last_transient_exc is not None:
                                    raise last_transient_exc
                                event = response_failed_event(
                                    "account_response_create_cap",
                                    (deferred_error.message if deferred_error else None)
                                    or "Account response-create concurrency limit reached",
                                    error_type=(deferred_error.type if deferred_error else None) or "server_error",
                                    response_id=request_id,
                                )
                                yield format_sse_event(event)
                                return
                            account = capacity_account
                            current_account_lease = deferred_capacity_lease
                            deferred_capacity_account = None
                            deferred_capacity_lease = None
                    if account is not None and deferred_capacity_account is not None:
                        await _release_tracked_stream_lease(deferred_capacity_lease)
                        deferred_capacity_account = None
                        deferred_capacity_lease = None
                    if (
                        not account
                        and selection.error_code == "hard_affinity_saturated"
                        and payload.previous_response_id is None
                        and rewritten_file_account_id is None
                        and (affinity.key is not None or preferred_account_id is not None)
                    ):
                        # Dead hard-affinity owner on a full-history request: break
                        # sticky binding immediately (<1ms) and fail over to another
                        # healthy account instead of spinning in the capacity-wait loop.
                        if preferred_account_id is not None:
                            excluded_account_ids.add(preferred_account_id)
                        headers = {k: v for k, v in headers.items() if k.lower() != "x-codex-turn-state"}
                        turn_state_owner_account_id = None
                        preferred_account_id = None
                        require_preferred_account = False
                        affinity = replace(affinity, key=None, kind=None, reallocate_sticky=True)
                        affinity_observation = AffinityObservation.retaining_source(
                            affinity_observation.source, affinity
                        )
                        _facade().logger.info(
                            "hard_affinity_saturated_failover request_id=%s outcome=reallocate_immediately",
                            request_id,
                        )
                        continue
                    if (
                        not account
                        and selection.error_code == "hard_affinity_saturated"
                        and transient_failed_account_id is not None
                        and transient_failed_account_id in excluded_account_ids
                        and not hard_affinity_same_owner_retry_attempted
                    ):
                        # A hard CODEX_SESSION row can resolve only to its owner.
                        # If the transport just excluded that same account after
                        # a pre-visible transient failure, alternate selection is
                        # impossible by construction. Retry the known owner once
                        # without weakening or rebinding the durable affinity.
                        excluded_account_ids.discard(transient_failed_account_id)
                        hard_affinity_same_owner_retry_attempted = True
                        _facade().logger.info(
                            "Retrying transient stream failure on hard affinity owner request_id=%s account_id=%s",
                            request_id,
                            transient_failed_account_id,
                        )
                        continue
                    if (
                        not account
                        and selection.error_code != USAGE_LIMIT_REACHED
                        and (
                            selection.error_code in _LOCAL_ACCOUNT_CAP_ERROR_CODES
                            or not (propagate_http_errors and last_transient_exc is not None)
                        )
                        and (
                            selection.error_code in _LOCAL_ACCOUNT_CAP_ERROR_CODES
                            # A preserved confirmed pre-dispatch failure is
                            # terminal for this request: waiting for capacity
                            # recovery cannot resurrect the dead proxy route.
                            or last_pre_dispatch_transport_error is None
                        )
                        and (
                            selection.error_code in _LOCAL_ACCOUNT_CAP_ERROR_CODES
                            or (last_retryable_stream_error is None and last_security_work_retry_error is None)
                        )
                    ):
                        recovery_sleep_seconds = _account_selection_recovery_sleep_seconds(selection)
                        if recovery_sleep_seconds is not None:
                            remaining_budget_seconds = proxy._remaining_budget_seconds(deadline)
                            if remaining_budget_seconds <= 0:
                                break
                            async for wait_event in _iter_account_capacity_recovery_wait(
                                request_id=request_id,
                                model=payload.model,
                                account_id=None,
                                error_message=selection.error_message,
                                recovery_sleep_seconds=recovery_sleep_seconds,
                                remaining_budget_seconds=remaining_budget_seconds,
                                emit_keepalives=not propagate_http_errors or not enforce_openai_sdk_contract,
                                stage="selection",
                                scheduler=scheduler,
                                clock=clock,
                            ):
                                yield wait_event
                            if proxy._remaining_budget_seconds(deadline) <= 0:
                                break
                            continue
                    break
                if not account:
                    if last_account_model_rejection is not None:
                        await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                        if propagate_http_errors:
                            raise last_account_model_rejection
                        yield await _render_account_model_rejection(
                            last_account_model_rejection,
                            account_id=last_account_model_rejection_account_id,
                        )
                        return
                    if last_pre_dispatch_transport_error is not None:
                        # No eligible replacement exists: preserve the original
                        # sanitized upstream-unavailable failure instead of
                        # generating a misleading ``no_accounts`` response.
                        await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                        if propagate_http_errors:
                            raise last_pre_dispatch_transport_error
                        yield _render_dispatch_transport_error(last_pre_dispatch_transport_error)
                        return
                    if last_permanent_refresh_error is not None:
                        await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                        yield await _render_permanent_refresh_error(
                            last_permanent_refresh_error,
                            account_id=last_permanent_refresh_error_account_id,
                        )
                        return
                    if selection.error_code == USAGE_LIMIT_REACHED:
                        await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                        no_accounts_msg = selection.error_message or "Usage limit reached"
                        status_code, error_payload = selection_failure_response(selection)
                        await proxy._write_request_log(
                            affinity_observation=affinity_observation,
                            account_id=None,
                            api_key=api_key,
                            request_id=request_id,
                            model=payload.model,
                            latency_ms=int((clock.monotonic() - start) * 1000),
                            status="error",
                            error_code=USAGE_LIMIT_REACHED,
                            error_message=no_accounts_msg,
                            reasoning_effort=client_reasoning_effort_for_log(payload),
                            transport=request_transport,
                            upstream_transport=upstream_stream_transport,
                            service_tier=payload.service_tier,
                            requested_service_tier=payload.service_tier,
                            useragent=useragent,
                            useragent_group=useragent_group,
                            client_ip=client_ip,
                        )
                        if propagate_http_errors:
                            raise (UnattemptedSelectorError if selector_proof_unattempted else ProxyResponseError)(
                                status_code, error_payload
                            )
                        event = format_sse_event(
                            response_failed_event(
                                USAGE_LIMIT_REACHED,
                                no_accounts_msg,
                                error_type=USAGE_LIMIT_REACHED,
                                response_id=request_id,
                                resets_at=selection.resets_at,
                            )
                        )
                        yield UnattemptedSelectorEvent(event) if selector_proof_unattempted else event
                        return
                    if selection.error_code in _LOCAL_ACCOUNT_CAP_ERROR_CODES:
                        await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                        no_accounts_msg = selection.error_message or "Local account capacity is exhausted"
                        error_code = selection.error_code
                        event = response_failed_event(
                            error_code,
                            no_accounts_msg,
                            error_type="rate_limit_error",
                            response_id=request_id,
                        )
                        await proxy._write_request_log(
                            affinity_observation=affinity_observation,
                            account_id=None,
                            api_key=api_key,
                            request_id=request_id,
                            model=payload.model,
                            latency_ms=int((clock.monotonic() - start) * 1000),
                            status="error",
                            error_code=error_code,
                            error_message=no_accounts_msg,
                            reasoning_effort=client_reasoning_effort_for_log(payload),
                            transport=request_transport,
                            upstream_transport=upstream_stream_transport,
                            service_tier=payload.service_tier,
                            requested_service_tier=payload.service_tier,
                            useragent=useragent,
                            useragent_group=useragent_group,
                            conversation_id=conversation_id,
                            client_ip=client_ip,
                        )
                        if propagate_http_errors:
                            raise (UnattemptedSelectorError if selector_proof_unattempted else ProxyResponseError)(
                                429,
                                openai_error(
                                    error_code,
                                    no_accounts_msg,
                                    error_type="rate_limit_error",
                                ),
                            )
                        line = format_sse_event(event)
                        yield UnattemptedSelectorEvent(line) if selector_proof_unattempted else line
                        return
                    if (
                        require_preferred_account
                        and (preferred_account_id is not None or selection.error_code == "continuity_owner_conflict")
                        and payload.previous_response_id is None
                        and rewritten_file_account_id is None
                        and verified_fresh_replay_payload is not None
                    ):
                        if preferred_account_id is not None and selection.error_code != "continuity_owner_conflict":
                            excluded_account_ids.add(preferred_account_id)
                        headers = {k: v for k, v in headers.items() if k.lower() != "x-codex-turn-state"}
                        payload = verified_fresh_replay_payload
                        verified_fresh_replay_payload = None
                        turn_state_owner_account_id = None
                        bridge_required_account_id = None
                        preferred_account_id = None
                        require_preferred_account = False
                        if affinity.kind == "turn_state":
                            affinity = replace(
                                affinity,
                                key=None,
                                kind=None,
                                reallocate_sticky=True,
                                legacy_codex_session_key=None,
                            )
                        else:
                            affinity = replace(affinity, reallocate_sticky=True, legacy_codex_session_key=None)
                        affinity_observation = AffinityObservation.retaining_source(
                            affinity_observation.source, affinity
                        )
                        logger.info(
                            "preferred_account_failover request_id=%s reason=%s outcome=reallocate_to_healthy_account",
                            request_id,
                            selection.error_code or "owner_unavailable",
                        )
                        continue
                    if (
                        not require_preferred_account
                        and preferred_account_id is not None
                        and payload.previous_response_id is None
                        and rewritten_file_account_id is None
                    ):
                        candidate_payload: ResponsesRequest | None = None
                        if verified_fresh_replay_payload is not None:
                            candidate_payload = verified_fresh_replay_payload
                            verified_fresh_replay_payload = None
                        elif responses_payload_is_account_neutral_fresh_replay(payload.to_replay_safety_payload()):
                            candidate_payload = payload
                        elif isinstance(payload.input, list) and payload.input:
                            sanitized_items = sanitize_responses_input_for_emergency_cross_account_failover(
                                cast(list[Any], payload.input)
                            )
                            if sanitized_items:
                                sanitized_candidate = payload.model_copy(update={"input": sanitized_items})
                                if responses_payload_is_account_neutral_fresh_replay(
                                    sanitized_candidate.to_replay_safety_payload()
                                ):
                                    candidate_payload = sanitized_candidate
                        if candidate_payload is not None:
                            if preferred_account_id is not None and selection.error_code != "continuity_owner_conflict":
                                excluded_account_ids.add(preferred_account_id)
                            headers = {k: v for k, v in headers.items() if k.lower() != "x-codex-turn-state"}
                            payload = candidate_payload
                            turn_state_owner_account_id = None
                            preferred_account_id = None
                            require_preferred_account = False
                            if affinity.kind == "turn_state":
                                affinity = replace(
                                    affinity,
                                    key=None,
                                    kind=None,
                                    reallocate_sticky=True,
                                    legacy_codex_session_key=None,
                                )
                            else:
                                affinity = replace(affinity, reallocate_sticky=True, legacy_codex_session_key=None)
                            affinity_observation = AffinityObservation.retaining_source(
                                affinity_observation.source, affinity
                            )
                            logger.info(
                                "preferred_account_failover request_id=%s reason=%s "
                                "outcome=reallocate_to_healthy_account",
                                request_id,
                                selection.error_code or "owner_unavailable",
                            )
                            continue
                    if (
                        require_preferred_account
                        and preferred_account_id is not None
                        and verified_fresh_replay_payload is not None
                    ):
                        excluded_account_ids.add(preferred_account_id)
                        payload = verified_fresh_replay_payload
                        verified_fresh_replay_payload = None
                        turn_state_owner_account_id = None
                        bridge_required_account_id = None
                        preferred_account_id = None
                        require_preferred_account = False
                        affinity = replace(affinity, reallocate_sticky=True)
                        affinity_observation = AffinityObservation.retaining_source(
                            affinity_observation.source, affinity
                        )
                        logger.info(
                            "cross_transport_verified_fresh_replay request_id=%s outcome=owner_unavailable",
                            request_id,
                        )
                        continue
                    confirmed_native_exhaustion = _is_confirmed_native_exhaustion()
                    settled_at_exhaustion = await _drain_pending_post_refresh_penalty_on_terminal(
                        settlement, settlement_order_required=confirmed_native_exhaustion
                    )
                    if propagate_http_errors and last_transient_exc is not None:
                        raise last_transient_exc
                    if last_retryable_stream_error is not None:
                        block = await _render_retryable_exhaustion_terminal(
                            last_retryable_stream_error,
                            confirmed_native_exhaustion=confirmed_native_exhaustion,
                            settled_at_exhaustion=settled_at_exhaustion,
                            write_request_log=True,
                        )
                        if block is not None:
                            yield block
                        return
                    if require_preferred_account and preferred_account_id is not None:
                        error_code = PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_CODE
                        message = PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_MESSAGE
                        reason = "owner_account_unavailable"
                        upstream_error_code = "no_accounts"
                        if selection.error_code == "continuity_owner_conflict":
                            error_code = "continuity_owner_conflict"
                            message = (
                                selection.error_message
                                or "Account-owned continuity sources conflict; retry the logical turn"
                            )
                            reason = "owner_conflict"
                            upstream_error_code = selection.error_code
                        _record_continuity_fail_closed(
                            surface="http_stream",
                            reason=reason,
                            previous_response_id=payload.previous_response_id,
                            session_id=headers.get("x-codex-turn-state") or headers.get("session_id"),
                            upstream_error_code=upstream_error_code,
                        )
                        await proxy._write_request_log(
                            affinity_observation=affinity_observation,
                            account_id=preferred_account_id,
                            api_key=api_key,
                            request_id=request_id,
                            model=payload.model,
                            latency_ms=int((clock.monotonic() - start) * 1000),
                            status="error",
                            error_code=error_code,
                            error_message=message,
                            reasoning_effort=client_reasoning_effort_for_log(payload),
                            transport=request_transport,
                            upstream_transport=upstream_stream_transport,
                            service_tier=payload.service_tier,
                            requested_service_tier=payload.service_tier,
                            useragent=useragent,
                            useragent_group=useragent_group,
                            conversation_id=conversation_id,
                            client_ip=client_ip,
                        )
                        # Native Codex clients consume terminal SSE events on
                        # the backend route. Preserve the established
                        # continuity-conflict event shape there, while HTTP
                        # compatibility callers still receive the 502
                        # response required for preferred-owner failures.
                        if (
                            propagate_http_errors
                            and bridge_required_account_id is None
                            and (error_code != "continuity_owner_conflict" or enforce_openai_sdk_contract)
                        ):
                            raise ProxyResponseError(502, openai_error(error_code, message))
                        event = response_failed_event(
                            error_code,
                            message,
                            response_id=request_id,
                        )
                        yield format_sse_event(event)
                        return
                    # If a prior attempt stored a transient 500 and the caller
                    # expects HTTP error propagation, re-raise the original error
                    # instead of returning a generic no_accounts event.
                    if propagate_http_errors and last_transient_exc is not None:
                        raise last_transient_exc
                    if last_security_work_retry_error is not None:
                        yield await _render_security_work_exhaustion_terminal(
                            last_security_work_retry_error,
                            write_request_log=True,
                        )
                        return
                    no_accounts_msg = selection.error_message or "No active accounts available"
                    error_code = selection.error_code or "no_accounts"
                    event = response_failed_event(
                        error_code,
                        no_accounts_msg,
                        error_type="rate_limit_error"
                        if error_code in _LOCAL_ACCOUNT_CAP_ERROR_CODES
                        else "server_error",
                        response_id=request_id,
                    )
                    line = format_sse_event(event)
                    yield UnattemptedSelectorEvent(line) if selector_proof_unattempted else line
                    await proxy._write_request_log(
                        affinity_observation=affinity_observation,
                        account_id=None,
                        api_key=api_key,
                        request_id=request_id,
                        model=payload.model,
                        latency_ms=int((clock.monotonic() - start) * 1000),
                        status="error",
                        error_code=error_code,
                        error_message=no_accounts_msg,
                        reasoning_effort=client_reasoning_effort_for_log(payload),
                        transport=request_transport,
                        upstream_transport=upstream_stream_transport,
                        service_tier=payload.service_tier,
                        requested_service_tier=payload.service_tier,
                        useragent=useragent,
                        useragent_group=useragent_group,
                        conversation_id=conversation_id,
                        client_ip=client_ip,
                    )
                    return

                if (
                    last_permanent_refresh_error_account_id is not None
                    and account.id != last_permanent_refresh_error_account_id
                ):
                    # A legal replacement is now authoritative. Its eventual
                    # result must supersede the retired account's refresh error.
                    last_permanent_refresh_error = None
                    last_permanent_refresh_error_account_id = None
                if pending_post_refresh_transient_penalties:
                    post_refresh_transient_replacement_selected = True

                account_id_value = account.id
                if last_pre_dispatch_transport_error is not None:
                    # The preserved connect failure is only authoritative when
                    # replacement selection is empty. Once another account is
                    # actually attempted, its terminal outcome takes precedence.
                    if last_transient_exc is last_pre_dispatch_transport_error:
                        last_transient_exc = None
                    last_pre_dispatch_transport_error = None
                if last_account_model_rejection is not None and account.id != last_account_model_rejection_account_id:
                    # The original 400 is only the fallback when account
                    # selection cannot produce a replacement. Once this
                    # replacement attempt starts, its own failure is the one
                    # that must reach the client. Keep the separate replay
                    # budget so another account/model rejection cannot trigger
                    # a second transparent replay.
                    account_model_replacement_account_id = account.id
                    last_account_model_rejection = None
                    last_account_model_rejection_account_id = None
                if (
                    require_preferred_account
                    and preferred_account_id is not None
                    and account.id != preferred_account_id
                ):
                    if verified_fresh_replay_payload is not None:
                        payload = verified_fresh_replay_payload
                        verified_fresh_replay_payload = None
                        excluded_account_ids.add(preferred_account_id)
                        preferred_account_id = None
                        require_preferred_account = False
                        affinity = replace(affinity, reallocate_sticky=True, legacy_codex_session_key=None)
                        logger.info(
                            "cross_transport_verified_fresh_replay request_id=%s outcome=alternate_selected",
                            request_id,
                        )
                    elif payload.previous_response_id is None and rewritten_file_account_id is None:
                        headers = {k: v for k, v in headers.items() if k.lower() != "x-codex-turn-state"}
                        if isinstance(payload.input, list) and payload.input:
                            sanitized_items = sanitize_responses_input_for_emergency_cross_account_failover(
                                cast(list[Any], payload.input)
                            )
                            if sanitized_items:
                                payload = payload.model_copy(update={"input": sanitized_items})
                        preferred_account_id = None
                        require_preferred_account = False
                        affinity = replace(affinity, reallocate_sticky=True, legacy_codex_session_key=None)
                        logger.info(
                            "cross_transport_sanitized_fresh_replay request_id=%s outcome=alternate_selected",
                            request_id,
                        )
                    else:
                        error_code = PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_CODE
                        message = PREVIOUS_RESPONSE_OWNER_UNAVAILABLE_MESSAGE
                        reason = "owner_account_unavailable"
                        upstream_error_code = "upstream_unavailable"
                        if selection.error_code == "continuity_owner_conflict":
                            error_code = "continuity_owner_conflict"
                            message = (
                                selection.error_message
                                or "Account-owned continuity sources conflict; retry the logical turn"
                            )
                            reason = "owner_conflict"
                            upstream_error_code = selection.error_code
                        _record_continuity_fail_closed(
                            surface="http_stream",
                            reason=reason,
                            previous_response_id=payload.previous_response_id,
                            session_id=headers.get("x-codex-turn-state") or headers.get("session_id"),
                            upstream_error_code=upstream_error_code,
                        )
                        await proxy._write_request_log(
                            affinity_observation=affinity_observation,
                            account_id=preferred_account_id,
                            api_key=api_key,
                            request_id=request_id,
                            model=payload.model,
                            latency_ms=int((clock.monotonic() - start) * 1000),
                            status="error",
                            error_code=error_code,
                            error_message=message,
                            reasoning_effort=client_reasoning_effort_for_log(payload),
                            transport=request_transport,
                            upstream_transport=upstream_stream_transport,
                            service_tier=payload.service_tier,
                            requested_service_tier=payload.service_tier,
                            useragent=useragent,
                            useragent_group=useragent_group,
                            conversation_id=conversation_id,
                            client_ip=client_ip,
                        )
                        # Native Codex clients consume terminal SSE events on
                        # the backend route. Preserve the established
                        # continuity-conflict event shape there, while HTTP
                        # compatibility callers still receive the 502
                        # response required for preferred-owner failures.
                        if (
                            propagate_http_errors
                            and bridge_required_account_id is None
                            and (error_code != "continuity_owner_conflict" or enforce_openai_sdk_contract)
                        ):
                            raise ProxyResponseError(502, openai_error(error_code, message))
                        event = response_failed_event(
                            error_code,
                            message,
                            response_id=request_id,
                        )
                        yield format_sse_event(event)
                        return
                try:
                    remaining_budget = proxy._remaining_budget_seconds(deadline)
                    if remaining_budget <= 0:
                        _facade().logger.warning(
                            "Proxy request budget exhausted before freshness check "
                            "request_id=%s attempt=%s account_id=%s",
                            request_id,
                            attempt + 1,
                            account.id,
                        )
                        await proxy._write_stream_preflight_error(
                            affinity_observation=affinity_observation,
                            account_id=account.id,
                            api_key=api_key,
                            request_id=request_id,
                            model=payload.model,
                            start=start,
                            error_code="upstream_request_timeout",
                            error_message="Proxy request budget exhausted",
                            reasoning_effort=client_reasoning_effort_for_log(payload),
                            service_tier=payload.service_tier,
                            transport=request_transport,
                            upstream_transport=upstream_stream_transport,
                            useragent=useragent,
                            useragent_group=useragent_group,
                            conversation_id=conversation_id,
                            client_ip=client_ip,
                        )
                        if preserve_native_failure_lifecycle:
                            return
                        yield format_sse_event(_facade()._proxy_request_timeout_event(request_id))
                        return
                    try:
                        account = await proxy._ensure_fresh_with_budget(account, timeout_seconds=remaining_budget)
                    except UpstreamProxyRouteError as exc:
                        message = f"Upstream proxy route unavailable: {exc.reason}"
                        await proxy._write_stream_preflight_error(
                            affinity_observation=affinity_observation,
                            account_id=account.id,
                            api_key=api_key,
                            request_id=request_id,
                            model=payload.model,
                            start=start,
                            error_code="upstream_proxy_unavailable",
                            error_message=message,
                            reasoning_effort=client_reasoning_effort_for_log(payload),
                            service_tier=payload.service_tier,
                            transport=request_transport,
                            upstream_transport=upstream_stream_transport,
                            upstream_proxy_fail_closed_reason=exc.reason,
                            useragent=useragent,
                            useragent_group=useragent_group,
                            conversation_id=conversation_id,
                            client_ip=client_ip,
                        )
                        event = response_failed_event(
                            "upstream_proxy_unavailable",
                            message,
                            response_id=request_id,
                        )
                        yield format_sse_event(event)
                        return
                    except (RefreshError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                        selected_account_model_replacement = account.id == account_model_replacement_account_id
                        if isinstance(exc, RefreshError):
                            if exc.is_permanent:
                                if exc.code == "token_revoked":
                                    last_permanent_refresh_error = exc
                                    last_permanent_refresh_error_account_id = account.id
                                await proxy._load_balancer.mark_permanent_failure(account, exc.code)
                                # Keep the warning account routable for later
                                # requests, but do not immediately reselect it in
                                # this request after its refresh material failed.
                                # Release its stream slot before failover too.
                                await _release_tracked_stream_lease(current_account_lease)
                                current_account_lease = None
                                if not selected_account_model_replacement:
                                    excluded_account_ids.add(account.id)
                                    continue
                            if is_transient_refresh_contention(exc):
                                # Transient CROSS-REPLICA refresh contention: benign
                                # claim contention (the account's refresh claim is
                                # held by another replica) OR a post-exchange
                                # persist/status CAS conflict. This is NOT a genuine
                                # ``transport_error`` OAuth failure — the account's
                                # credentials are healthy — so fail over WITHOUT an
                                # account-health penalty (no ``_handle_stream_error``);
                                # the genuine transport failure handled below keeps
                                # its penalty. A post-exchange persist conflict is
                                # logged distinctly (rarer, more-serious race).
                                if refresh_contention_kind(exc) == "persist_conflict":
                                    logger.warning(
                                        "Stream freshness-check refresh post-exchange persist conflict "
                                        "code=%s account_id=%s",
                                        exc.code,
                                        account.id,
                                    )
                                if (
                                    not selected_account_model_replacement
                                    and not require_preferred_account
                                    and preferred_account_id is None
                                ):
                                    # Movable request: release the stream lease and
                                    # fail over to a different account instead of
                                    # reselecting the same one until attempts are
                                    # exhausted. Record a retryable
                                    # upstream_unavailable so that if EVERY candidate
                                    # hits the held-claim condition, exhaustion
                                    # surfaces upstream_unavailable instead of a
                                    # misleading generic no_accounts response.
                                    await _release_tracked_stream_lease(current_account_lease)
                                    current_account_lease = None
                                    excluded_account_ids.add(account.id)
                                    _record_retryable_stream_error(
                                        _RetryableStreamError(
                                            "upstream_unavailable",
                                            {
                                                "message": (
                                                    exc.message
                                                    or "Account refresh is temporarily unavailable; "
                                                    "no healthy account could be reached."
                                                )
                                            },
                                            exclude_account=True,
                                        ),
                                        is_transport=False,
                                    )
                                    continue
                                # PINNED request (``previous_response_id`` /
                                # ``input_file.file_id``): must not cross accounts.
                                # Reselecting the same pinned account until attempts
                                # are exhausted is pointless (it would leak the held
                                # stream lease each iteration and then surface a
                                # misleading ``no_accounts`` result). Stay on the
                                # owner account, release the lease, and surface a
                                # retryable ``upstream_unavailable`` promptly so the
                                # client can retry once the claim clears.
                                await _release_tracked_stream_lease(current_account_lease)
                                current_account_lease = None
                                message = exc.message or "Account refresh is temporarily unavailable; retry later."
                                await proxy._write_stream_preflight_error(
                                    affinity_observation=affinity_observation,
                                    account_id=account.id,
                                    api_key=api_key,
                                    request_id=request_id,
                                    model=payload.model,
                                    start=start,
                                    error_code="upstream_unavailable",
                                    error_message=message,
                                    reasoning_effort=client_reasoning_effort_for_log(payload),
                                    service_tier=payload.service_tier,
                                    transport=request_transport,
                                    upstream_transport=upstream_stream_transport,
                                    useragent=useragent,
                                    useragent_group=useragent_group,
                                    conversation_id=conversation_id,
                                    client_ip=client_ip,
                                )
                                event = response_failed_event(
                                    "upstream_unavailable",
                                    message,
                                    response_id=request_id,
                                )
                                yield format_sse_event(event)
                                return
                            if not exc.transport_error and not selected_account_model_replacement:
                                # Non-transport, non-permanent RefreshError: release
                                # the stream lease and reselect (its prior behavior).
                                await _release_tracked_stream_lease(current_account_lease)
                                current_account_lease = None
                                continue
                            # A GENUINE OAuth transport failure
                            # (``code == "transport_error"``): the account/route is
                            # at fault, so it falls through to the shared
                            # transport-failure handling below — identical to a raw
                            # aiohttp/connect failure — which records the
                            # account-health penalty (``_handle_stream_error``) so
                            # the broken account backs off instead of being kept
                            # healthy and reselected on the next request.
                        _facade().logger.warning(
                            "Stream refresh/connect failed request_id=%s attempt=%s account_id=%s",
                            request_id,
                            attempt + 1,
                            account.id,
                            exc_info=True,
                        )
                        message = getattr(exc, "message", None) or str(exc) or "Request to upstream timed out"
                        if (
                            not selected_account_model_replacement
                            and _facade()._should_retry_transient_stream_error("upstream_unavailable", message)
                            and attempt + 1 < max_attempts
                            and _move_verified_fresh_replay_from_owner(
                                account_id=account.id,
                                outcome="owner_refresh_connect_failure",
                            )
                        ):
                            await _handle_or_defer_keyed_stream_health(
                                account,
                                {"message": message},
                                "upstream_unavailable",
                            )
                            await _release_tracked_stream_lease(current_account_lease)
                            current_account_lease = None
                            _record_retryable_stream_error(
                                _RetryableStreamError(
                                    "upstream_unavailable",
                                    {"message": message},
                                    exclude_account=True,
                                ),
                                is_transport=True,
                            )
                            continue
                        if (
                            not selected_account_model_replacement
                            and not require_preferred_account
                            and preferred_account_id is None
                            and _facade()._should_retry_transient_stream_error("upstream_unavailable", message)
                            and attempt + 1 < max_attempts
                        ):
                            await _handle_or_defer_keyed_stream_health(
                                account,
                                {"message": message},
                                "upstream_unavailable",
                            )
                            _record_retryable_stream_error(
                                _RetryableStreamError(
                                    "upstream_unavailable",
                                    {"message": message},
                                    exclude_account=True,
                                ),
                                is_transport=True,
                            )
                            # The account keeps its health penalty above and is now
                            # excluded from reselection, but its stream-concurrency
                            # slot is still occupied by the lease appended at
                            # selection. Release it before the failover ``continue``
                            # (matching the claim-contention and permanent branches)
                            # so the dead account's slot is freed immediately instead
                            # of being held for the entire duration of the
                            # replacement stream.
                            await _release_tracked_stream_lease(current_account_lease)
                            current_account_lease = None
                            excluded_account_ids.add(account.id)
                            continue
                        await proxy._write_stream_preflight_error(
                            affinity_observation=affinity_observation,
                            account_id=account.id,
                            api_key=api_key,
                            request_id=request_id,
                            model=payload.model,
                            start=start,
                            error_code="upstream_unavailable",
                            error_message=message,
                            reasoning_effort=client_reasoning_effort_for_log(payload),
                            service_tier=payload.service_tier,
                            transport=request_transport,
                            upstream_transport=upstream_stream_transport,
                            useragent=useragent,
                            useragent_group=useragent_group,
                            conversation_id=conversation_id,
                            client_ip=client_ip,
                        )
                        event = response_failed_event(
                            "upstream_unavailable",
                            message,
                            response_id=request_id,
                        )
                        yield format_sse_event(event)
                        return
                    any_attempt_logged = True
                    settlement = _StreamSettlement()
                    tool_call_dedupe = _WebSocketUpstreamControl()
                    effective_attempt_timeout = proxy._remaining_budget_seconds(deadline)
                    if effective_attempt_timeout <= 0:
                        _facade().logger.warning(
                            "Proxy request budget exhausted before stream attempt "
                            "request_id=%s attempt=%s account_id=%s",
                            request_id,
                            attempt + 1,
                            account.id,
                        )
                        await proxy._write_stream_preflight_error(
                            affinity_observation=affinity_observation,
                            account_id=account.id,
                            api_key=api_key,
                            request_id=request_id,
                            model=payload.model,
                            start=start,
                            error_code="upstream_request_timeout",
                            error_message="Proxy request budget exhausted",
                            reasoning_effort=client_reasoning_effort_for_log(payload),
                            service_tier=payload.service_tier,
                            transport=request_transport,
                            upstream_transport=upstream_stream_transport,
                            useragent=useragent,
                            useragent_group=useragent_group,
                            conversation_id=conversation_id,
                            client_ip=client_ip,
                        )
                        if preserve_native_failure_lifecycle:
                            return
                        yield format_sse_event(_facade()._proxy_request_timeout_event(request_id))
                        return
                    transient_retries = 0
                    transient_ordinary_retry_errors = 0
                    transient_capacity_retry_errors = 0
                    allow_retry_flag = attempt < max_attempts - 1
                    while True:
                        set_resilience_toggles(resilience)  # rebind per attempt (task handoff)
                        stream_timeout_tokens = _facade()._push_stream_attempt_timeout_overrides(
                            proxy._remaining_budget_seconds(deadline),
                        )
                        try:
                            settlement = _StreamSettlement()
                            register_payload_owner = _authorize_payload_dispatch(account)
                            inner_stream = proxy._stream_once(
                                account,
                                payload,
                                headers,
                                request_id,
                                allow_retry_flag,
                                request_started_at=start,
                                affinity_observation=affinity_observation,
                                allow_transient_retry=(
                                    transient_retries < _facade()._MAX_TRANSIENT_SAME_ACCOUNT_RETRIES - 1
                                    or allow_retry_flag
                                ),
                                api_key=api_key,
                                api_key_reservation=api_key_reservation,
                                settlement=settlement,
                                suppress_text_done_events=suppress_text_done_events,
                                upstream_stream_transport=upstream_stream_transport,
                                request_transport=request_transport,
                                concurrency_caps=concurrency_caps,
                                useragent=useragent,
                                useragent_group=useragent_group,
                                conversation_id=conversation_id,
                                client_ip=client_ip,
                                # Let the retry path observe a pre-visible
                                # account-recovery error only for the one case
                                # where this owner anchor has a locally
                                # verified, unanchored replacement body.  All
                                # other continuations retain the normal
                                # fail-closed owner-error rewrite.
                                preferred_account_id=(
                                    None
                                    if (
                                        require_preferred_account
                                        and preferred_account_id == account.id
                                        and verified_fresh_replay_payload is not None
                                    )
                                    else preferred_account_id
                                ),
                                tool_call_dedupe=tool_call_dedupe,
                                enforce_openai_sdk_contract=enforce_openai_sdk_contract,
                                thread_cache_identity=ThreadCacheIdentity(thread_cache_identity_mode, account.id),
                            )
                            try:
                                try:
                                    async for line in inner_stream:
                                        if register_payload_owner:
                                            payload_replay_required_account_id = account.id
                                            register_payload_owner = False
                                        yield line
                                    if register_payload_owner:
                                        payload_replay_required_account_id = account.id
                                except BaseException as exc:
                                    if register_payload_owner and not (
                                        isinstance(exc, ProxyResponseError)
                                        and is_confirmed_pre_dispatch_transport_error(exc)
                                    ):
                                        payload_replay_required_account_id = account.id
                                    raise
                            finally:
                                close_task = scheduler.create_task(
                                    inner_stream.aclose(),
                                    name=f"stream-inner-close-{request_id}",
                                )
                                _, close_cancellation = await _await_task_deferring_cancellation(close_task)
                                if close_cancellation is not None:
                                    raise close_cancellation
                        except (asyncio.CancelledError, GeneratorExit):
                            # A terminal frame may already have been yielded when
                            # downstream cancellation is delivered on the next
                            # generator resume. Finalize that terminal usage and
                            # health result before propagating cancellation so the
                            # reservation is not released as abandoned.
                            if settlement.status in {"success", "error"} and not settled:
                                await _finalize_terminal_settlement_after_downstream_close(settlement, account)
                            raise
                        except (_TransientStreamError, ProxyResponseError) as tex:
                            if isinstance(tex, ProxyResponseError) and _must_abort_native_transport_failure(
                                tex,
                                downstream_visible=settlement.downstream_visible,
                            ):
                                raise
                            if account.id == account_model_replacement_account_id:
                                # Account/model routing gets exactly one selected
                                # replacement.  Its own pre-visible 5xx/transport
                                # failure is terminal; allowing the normal
                                # transient path here would silently select a third
                                # account.  Re-raise into the outer terminal
                                # renderer to retain the replacement details.
                                if isinstance(tex, ProxyResponseError):
                                    raise
                                raise ProxyResponseError(
                                    502,
                                    openai_error(
                                        tex.code,
                                        str(tex.error.get("message") or "Upstream error"),
                                        error_type="server_error",
                                    ),
                                ) from tex
                            if settlement.downstream_visible:
                                failed_response_id = settlement.response_id or request_id
                                if isinstance(tex, ProxyResponseError):
                                    error = _parse_openai_error(tex.payload)
                                    error_code = _normalize_error_code(
                                        error.code if error else None,
                                        error.type if error else None,
                                    )
                                    error_message = error.message if error else "Upstream error"
                                    error_type = error.type if error else None
                                    error_param = error.param_state if error else None
                                    event = response_failed_event(
                                        error_code or "upstream_error",
                                        error_message or "Upstream error",
                                        error_type=error_type or "server_error",
                                        response_id=failed_response_id,
                                        error_param=error_param,
                                    )
                                    _apply_error_metadata(event["response"]["error"], error)
                                else:
                                    error_code = tex.code
                                    error_message = str(tex.error.get("message") or "Upstream error")
                                    event = response_failed_event(
                                        error_code or "upstream_error",
                                        error_message,
                                        response_id=failed_response_id,
                                    )
                                if isinstance(tex, ProxyResponseError):
                                    # Downstream visibility forbids replay, but a
                                    # concrete shared HTTP/WebSocket generation
                                    # carrying a process-network failure must still
                                    # be retired before later callers lease it.
                                    await _wait_for_process_network_recovery(
                                        account,
                                        error_code=error_code,
                                        retryable_same_contract=False,
                                        failed_session=tex.failed_session,
                                    )
                                _facade().logger.warning(
                                    "Surfacing mid-stream upstream failure without replay "
                                    "request_id=%s account_id=%s code=%s",
                                    request_id,
                                    account.id,
                                    error_code,
                                )
                                settlement.record_success = False
                                settlement.error_code = error_code
                                settlement.error_message = error_message
                                if isinstance(tex, ProxyResponseError):
                                    settlement.error = _upstream_error_from_openai(error)
                                else:
                                    settlement.error = tex.error
                                settlement.account_health_error = _facade()._should_penalize_stream_error(
                                    error_code, error_message
                                )
                                transient_upstream_http_status = (
                                    tex.status_code if isinstance(tex, ProxyResponseError) else None
                                )
                                block = format_sse_event(event)
                                confirmed_native_failure = (
                                    preserve_native_failure_lifecycle
                                    and error_code in SYNTHETIC_TRANSPORT_FAILURE_CODES
                                    and not (isinstance(tex, ProxyResponseError) and tex.local_pre_dispatch_refusal)
                                )
                                if confirmed_native_failure:
                                    block = TransportRetryExhaustedSse(block)
                                else:
                                    try:
                                        yield block
                                    except (asyncio.CancelledError, GeneratorExit):
                                        await _finalize_terminal_settlement_after_downstream_close(
                                            settlement,
                                            account,
                                            upstream_http_status=transient_upstream_http_status,
                                        )
                                        raise
                                settled = await _settle_stream_usage_before_pending_penalty(
                                    settlement,
                                    settlement_order_required=confirmed_native_failure,
                                )
                                health_write_ok = True
                                if settled and settlement.account_health_error:
                                    health_write_ok = await _write_post_terminal_health(
                                        account,
                                        _stream_settlement_error_payload(settlement),
                                        settlement.error_code or "upstream_error",
                                        # Evidence only. ``_TransientStreamError``
                                        # carries no status, which is correct:
                                        # those are the genuinely status-less
                                        # transients.
                                        upstream_http_status=transient_upstream_http_status,
                                    )
                                if (
                                    confirmed_native_failure
                                    and settled
                                    and health_write_ok
                                    and not deferred_health_write_failed
                                ):
                                    yield block
                                return
                            if isinstance(tex, ProxyResponseError) and tex.status_code != 500:
                                error = _parse_openai_error(tex.payload)
                                code = _normalize_error_code(
                                    error.code if error else None,
                                    error.type if error else None,
                                )
                                error_message = error.message if error else None
                                account_model_retry = await _retry_account_model_rejection(
                                    tex,
                                    account,
                                    outcome="previsible",
                                )
                                if account_model_retry is not None:
                                    if not account_model_retry:
                                        raise
                                    # Leaving the same-account loop reaches
                                    # the outer account-selection ``continue``
                                    # below, where the rejected account is
                                    # already excluded by the helper.
                                    break
                                if _facade()._is_security_work_authorization_required_error(code, error_message):
                                    if (
                                        account.security_work_authorized
                                        or account.id == file_preferred_account_id
                                        or require_preferred_account
                                        or attempt >= max_attempts - 1
                                    ):
                                        raise
                                    _facade().logger.info(
                                        "Retrying on security-work-authorized account request_id=%s account_id=%s",
                                        request_id,
                                        account.id,
                                    )
                                    yield format_sse_event(
                                        _facade()._security_work_advisory_event(
                                            code=_facade()._SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE,
                                            message=_facade()._SECURITY_WORK_RETRY_MESSAGE,
                                            request_id=request_id,
                                            action="retry_security_work_authorized",
                                            account_id=account.id,
                                        )
                                    )
                                    await _release_tracked_stream_lease(current_account_lease)
                                    current_account_lease = None
                                    excluded_account_ids.add(account.id)
                                    require_security_work_authorized = True
                                    _record_security_work_retry_error(
                                        _RetryableStreamError(
                                            _facade()._SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE,
                                            _upstream_error_from_openai(error),
                                        )
                                    )
                                    last_transient_exc = tex
                                    break
                                if code == "account_response_create_cap":
                                    last_transient_exc = tex
                                    recovery_sleep_seconds = _account_selection_recovery_sleep_seconds(
                                        AccountSelection(
                                            account=None,
                                            error_message=error_message,
                                            error_code=code,
                                        )
                                    )
                                    if recovery_sleep_seconds is not None:
                                        can_try_other_account = (
                                            not require_preferred_account
                                            and account.id != file_preferred_account_id
                                            and attempt < max_attempts - 1
                                        )
                                        if can_try_other_account:
                                            deferred_capacity_account = account
                                            deferred_capacity_lease = current_account_lease
                                            excluded_account_ids.add(account.id)
                                            break
                                        remaining_budget_seconds = proxy._remaining_budget_seconds(deadline)
                                        if remaining_budget_seconds <= 0:
                                            raise
                                        async for wait_event in _iter_account_capacity_recovery_wait(
                                            request_id=request_id,
                                            model=payload.model,
                                            account_id=account.id,
                                            error_message=error_message,
                                            recovery_sleep_seconds=recovery_sleep_seconds,
                                            remaining_budget_seconds=remaining_budget_seconds,
                                            emit_keepalives=not propagate_http_errors
                                            or not enforce_openai_sdk_contract,
                                            stage="response_create",
                                            scheduler=scheduler,
                                            clock=clock,
                                        ):
                                            yield wait_event
                                        if proxy._remaining_budget_seconds(deadline) <= 0:
                                            raise
                                        continue
                                    last_transient_exc = tex
                                    await _release_tracked_stream_lease(current_account_lease)
                                    current_account_lease = None
                                    excluded_account_ids.add(account.id)
                                    break
                                recovery_decision = await _wait_for_process_network_recovery(
                                    account,
                                    error_code=code,
                                    retryable_same_contract=tex.retryable_same_contract,
                                    failed_session=tex.failed_session,
                                )
                                if recovery_decision == "retry":
                                    continue
                                if recovery_decision == "exhausted":
                                    _facade()._raise_proxy_budget_exhausted()
                                if _facade()._is_account_neutral_error_code(code):
                                    raise
                                if is_confirmed_pre_dispatch_transport_error(tex):
                                    # The transport proved the request never
                                    # dispatched: this account's proxy route is
                                    # dead. Release the account's stream lease
                                    # before recording health so its slot never
                                    # outlives the failed route, then jump
                                    # straight to the bounded transient backoff
                                    # floor so independent requests stop
                                    # rediscovering the dead route one generic
                                    # error at a time.
                                    await _release_tracked_stream_lease(current_account_lease)
                                    current_account_lease = None
                                    await _record_or_defer_confirmed_route_backoff(account)
                                    # A confirmed pre-dispatch connect failure
                                    # guarantees zero upstream bytes, so a
                                    # locally verified full-resend replay is
                                    # safe to move off the dead owner before
                                    # the hard-ownership raise (same file/
                                    # turn-state/single-account guards as the
                                    # post-visible failover path below).
                                    verified_owner_replay_moved = False
                                    if (
                                        attempt < max_attempts - 1
                                        and routing_strategy != "single_account"
                                        and file_preferred_account_id is None
                                        and turn_state_owner_account_id is None
                                    ):
                                        verified_owner_replay_moved = _move_verified_fresh_replay_from_owner(
                                            account_id=account.id,
                                            outcome="owner_pre_dispatch_proxy_connect_failure",
                                        )
                                    can_try_other_account = verified_owner_replay_moved or (
                                        not require_preferred_account
                                        and account.id != file_preferred_account_id
                                        and attempt < max_attempts - 1
                                    )
                                    if not can_try_other_account:
                                        # Hard account ownership or exhausted
                                        # attempts: fail closed on the original
                                        # sanitized failure without crossing
                                        # accounts.
                                        raise
                                    last_transient_exc = tex
                                    last_pre_dispatch_transport_error = tex
                                    transient_failed_account_id = account.id
                                    excluded_account_ids.add(account.id)
                                    if not verified_owner_replay_moved:
                                        affinity = replace(affinity, reallocate_sticky=True)
                                    _facade().logger.info(
                                        "Retrying stream after confirmed pre-dispatch proxy connect failure "
                                        "request_id=%s account_id=%s attempt=%d",
                                        request_id,
                                        account.id,
                                        attempt + 1,
                                    )
                                    break
                                classified = classify_upstream_failure(
                                    error_code=code,
                                    error=_upstream_error_from_openai(error),
                                    http_status=tex.status_code,
                                    phase="first_event",
                                )
                                permanent_account_rejection_replay = False
                                if (
                                    resilience.deterministic_failover_enabled
                                    and not settlement.downstream_visible
                                    and code == "token_revoked"
                                    and attempt < max_attempts - 1
                                ):
                                    permanent_account_rejection_replay = _move_verified_fresh_replay_from_owner(
                                        account_id=account.id,
                                        outcome="owner_previsible_permanent_account_rejection",
                                    ) or _move_previsible_account_rejection_from_dispatch_owner(
                                        account_id=account.id,
                                        outcome="owner_previsible_permanent_account_rejection",
                                    )
                                burst = is_upstream_burst_rejection(
                                    failure_class=classified["failure_class"],
                                    http_status=tex.status_code,
                                )
                                if resilience.deterministic_failover_enabled:
                                    if (
                                        not settlement.downstream_visible
                                        and attempt < max_attempts - 1
                                        and classified["failure_class"] in ("rate_limit", "quota")
                                    ):
                                        _move_previsible_quota_rejection_from_soft_owner(
                                            account_id=account.id,
                                            outcome="owner_previsible_status_quota_rejection",
                                        )
                                    action = (
                                        "failover_next"
                                        if permanent_account_rejection_replay
                                        else failover_decision(
                                            failure_class=classified["failure_class"],
                                            downstream_visible=settlement.downstream_visible,
                                            candidates_remaining=max_attempts - attempt - 1,
                                            owner_bound=_stream_owner_bound_to(account),
                                            same_account_retry_available=_burst_same_account_retry_available(
                                                account, burst=burst
                                            ),
                                        )
                                    )
                                else:
                                    action = "surface"
                                _facade().logger.info(
                                    "Failover decision request_id=%s transport=stream account_id=%s "
                                    "attempt=%d failure_class=%s action=%s",
                                    request_id,
                                    account.id,
                                    attempt + 1,
                                    classified["failure_class"],
                                    action,
                                )
                                if action == "retry_same_account":
                                    # Owner-bound burst 429: the request cannot
                                    # move, so back off briefly on the owner and
                                    # redispatch. Only the replica-local burst
                                    # cooldown is engaged per retry (steering
                                    # *other* unbound requests away at rejection
                                    # time, keyed or not); the transient error
                                    # penalty is written once, when the failure
                                    # is finally surfaced, so a bursting owner
                                    # is not pushed into selection error backoff
                                    # and a success is never followed by a
                                    # deferred penalty. The account is neither
                                    # excluded nor released from its dispatch
                                    # anchor, and the stream lease is kept so the
                                    # redispatch stays inside the admitted slot.
                                    if not keeps_account_in_the_walk(classified):
                                        await record_upstream_burst_rejection(
                                            proxy._load_balancer,
                                            account,
                                            retry_after_seconds=tex.retry_after_seconds,
                                        )
                                    retry_index = _next_burst_same_account_retry(account)
                                    delay = burst_same_account_backoff_seconds(
                                        retry_index,
                                        retry_after_seconds=tex.retry_after_seconds,
                                    )
                                    _facade().logger.info(
                                        "Burst 429 on owner-bound stream, retrying same account "
                                        "request_id=%s account_id=%s retry=%s/%s delay=%.2fs retry_after_seconds=%s",
                                        request_id,
                                        account.id,
                                        retry_index,
                                        BURST_SAME_ACCOUNT_MAX_RETRIES,
                                        delay,
                                        tex.retry_after_seconds,
                                    )
                                    async for wait_event in _iter_account_capacity_recovery_wait(
                                        request_id=request_id,
                                        model=payload.model,
                                        account_id=account.id,
                                        error_message=error_message,
                                        recovery_sleep_seconds=delay,
                                        remaining_budget_seconds=proxy._remaining_budget_seconds(deadline),
                                        # The wait is bounded (<= 10 s) so no
                                        # keepalive is needed; on the propagating
                                        # route a keepalive frame would commit
                                        # 200/SSE and make the surfaced 429
                                        # unreachable as an HTTP status.
                                        emit_keepalives=not propagate_http_errors,
                                        stage="burst_backoff",
                                        scheduler=scheduler,
                                        clock=clock,
                                    ):
                                        yield wait_event
                                    if proxy._remaining_budget_seconds(deadline) > 0:
                                        continue
                                    # Budget spent during the wait: surface the
                                    # original rejection below (one health write).
                                if action == "failover_next":
                                    keep_account_in_walk = keeps_account_in_the_walk(classified)
                                    # Health and walk-exclusion are separate
                                    # decisions: the classified health result is
                                    # recorded either way, and keep_account_in_walk
                                    # only answers the exclusion question below.
                                    await _handle_or_defer_keyed_stream_health(
                                        account,
                                        _upstream_error_from_openai(error),
                                        code,
                                        http_status=tex.status_code,
                                        extra_ordinary_errors=transient_ordinary_retry_errors,
                                        extra_capacity_errors=transient_capacity_retry_errors,
                                        retry_after_seconds=tex.retry_after_seconds,
                                    )
                                    if _surfaced_429_owes_a_retry_hint(classified, burst=burst):
                                        _stamp_surfaced_retry_after(tex)
                                    last_transient_exc = tex
                                    transient_failed_account_id = account.id
                                    await _release_tracked_stream_lease(current_account_lease)
                                    current_account_lease = None
                                    if not keep_account_in_walk:
                                        excluded_account_ids.add(account.id)
                                    verified_owner_replay_moved = _move_verified_fresh_replay_from_owner(
                                        account_id=account.id,
                                        outcome="owner_previsible_failure",
                                    )
                                    if not verified_owner_replay_moved and classified["failure_class"] in (
                                        "rate_limit",
                                        "quota",
                                    ):
                                        _move_previsible_quota_rejection_from_soft_owner(
                                            account_id=account.id,
                                            outcome="owner_previsible_quota_rejection",
                                        )
                                    break
                                # Workspace failures are terminal for this
                                # owner; defer keyed health until settlement.
                                # Preserve the existing policy for other codes.
                                if classified["failure_class"] == "account_unavailable":
                                    await _handle_or_defer_keyed_stream_health(
                                        account,
                                        _upstream_error_from_openai(error),
                                        code,
                                        http_status=tex.status_code,
                                        extra_ordinary_errors=transient_ordinary_retry_errors,
                                        extra_capacity_errors=transient_capacity_retry_errors,
                                        retry_after_seconds=tex.retry_after_seconds,
                                    )
                                else:
                                    await proxy._handle_stream_error(
                                        account,
                                        _upstream_error_from_openai(error),
                                        code,
                                        http_status=tex.status_code,
                                        **_retry_after_kwargs(tex.retry_after_seconds),
                                    )
                                    await _record_remaining_transient_errors(
                                        account,
                                        extra_ordinary_errors=transient_ordinary_retry_errors,
                                        extra_capacity_errors=transient_capacity_retry_errors,
                                    )
                                setattr(tex, _STREAM_HEALTH_RECORDED_ATTR, True)
                                if _surfaced_429_owes_a_retry_hint(classified, burst=burst):
                                    _stamp_surfaced_retry_after(tex)
                                raise
                            error_payload: UpstreamError = (
                                tex.error
                                if isinstance(tex, _TransientStreamError)
                                else _upstream_error_from_openai(_parse_openai_error(tex.payload))
                            )
                            error_code = _transient_retry_error_code(tex)
                            error_message = str(error_payload.get("message") or "")
                            recovery_decision = await _wait_for_process_network_recovery(
                                account,
                                error_code=error_code,
                                retryable_same_contract=(
                                    isinstance(tex, ProxyResponseError) and tex.retryable_same_contract
                                ),
                                failed_session=tex.failed_session if isinstance(tex, ProxyResponseError) else None,
                            )
                            if recovery_decision == "retry":
                                continue
                            if recovery_decision == "exhausted":
                                await _settle_process_network_budget_exhaustion(account, settlement)
                                if preserve_native_failure_lifecycle:
                                    return
                                yield format_sse_event(_facade()._proxy_request_timeout_event(request_id))
                                return
                            transient_retries += 1
                            if (
                                transient_retries < _facade()._MAX_TRANSIENT_SAME_ACCOUNT_RETRIES
                                and proxy._remaining_budget_seconds(deadline) > 0
                                and not settlement.downstream_visible
                            ):
                                attempt_classified = classify_upstream_failure(
                                    error_code=error_code,
                                    error=error_payload,
                                    http_status=tex.status_code if isinstance(tex, ProxyResponseError) else None,
                                    phase="first_event",
                                )
                                if keeps_account_in_the_walk(attempt_classified):
                                    transient_capacity_retry_errors += 1
                                else:
                                    transient_ordinary_retry_errors += 1
                                delay = backoff_seconds(transient_retries)
                                _facade().logger.info(
                                    "Transient stream error, retrying same account "
                                    "request_id=%s account_id=%s retry=%s/%s delay=%.2fs code=%s",
                                    request_id,
                                    account.id,
                                    transient_retries,
                                    _facade()._MAX_TRANSIENT_SAME_ACCOUNT_RETRIES,
                                    delay,
                                    error_code,
                                )
                                await scheduler.sleep(delay)
                                continue  # inner loop: retry same account
                            # Exhausted same-account retries — penalize and failover
                            _facade().logger.warning(
                                "Transient retries exhausted for account "
                                "request_id=%s account_id=%s retries=%s code=%s",
                                request_id,
                                account.id,
                                transient_retries,
                                error_code,
                            )
                            transient_http_status = tex.status_code if isinstance(tex, ProxyResponseError) else None
                            classified = classify_upstream_failure(
                                error_code=error_code,
                                error=error_payload,
                                http_status=transient_http_status,
                                phase="first_event",
                            )
                            keep_account_in_walk = keeps_account_in_the_walk(classified)
                            # The classified health result is recorded even when
                            # the account stays in the walk: the health write and
                            # the exclusion answer are separate decisions.
                            await _handle_or_defer_keyed_stream_health(
                                account,
                                error_payload,
                                error_code,
                                http_status=transient_http_status,
                                extra_ordinary_errors=transient_ordinary_retry_errors,
                                extra_capacity_errors=transient_capacity_retry_errors,
                            )
                            # Preserve last ProxyResponseError for propagate_http_errors path.
                            if isinstance(tex, ProxyResponseError):
                                last_transient_exc = tex
                            if isinstance(tex, _TransientStreamError) and (
                                tex.preserve_on_selection_exhausted or error_code == "stream_incomplete"
                            ):
                                _record_retryable_stream_error(
                                    _RetryableStreamError(
                                        error_code,
                                        error_payload,
                                        exclude_account=True,
                                    ),
                                    is_transport=True,
                                )
                            await _release_tracked_stream_lease(current_account_lease)
                            current_account_lease = None
                            # The lease goes back either way -- this attempt is
                            # over -- but a rejection that describes the model
                            # rather than the account must not take the account
                            # out of the walk: the next selection would then be
                            # forced onto a sibling that cannot serve the model
                            # either, and so on through the pool. An HTTP 500
                            # reaches this exhaustion tail without passing the
                            # pre-visible classification above, so it is the one
                            # place the decision has to be made again.
                            if not keep_account_in_walk:
                                excluded_account_ids.add(account.id)
                            break  # outer loop: select different account
                        finally:
                            pop_stream_timeout_overrides(stream_timeout_tokens)
                        if settlement.settlement_order_required:
                            await _finalize_terminal_settlement_after_downstream_close(
                                settlement,
                                account,
                                settlement_order_required=True,
                            )
                        else:
                            settled = await _settle_stream_usage_before_pending_penalty(settlement)
                            if settled and settlement.account_health_error:
                                await _write_post_terminal_health(
                                    account,
                                    _stream_settlement_error_payload(settlement),
                                    settlement.error_code or "upstream_error",
                                )
                            elif settled and settlement.record_success:
                                await proxy._load_balancer.record_success(account)
                        network_recovery.log_recovered()
                        upstream_transport_metric_status = settlement.status
                        _record_upstream_transport_metric_once(settlement.status)
                        return
                    continue  # outer loop: account failover after transient exhaustion
                except _RetryableStreamError as exc:
                    if _facade()._is_security_work_authorization_required_error(exc.code, exc.error.get("message")):
                        if (
                            account.security_work_authorized
                            or account.id == file_preferred_account_id
                            or require_preferred_account
                            or attempt >= max_attempts - 1
                        ):
                            event = response_failed_event(
                                exc.code,
                                exc.error.get("message") or "Security work authorization is required",
                                response_id=request_id,
                            )
                            yield format_sse_event(event)
                            return
                        _facade().logger.info(
                            "Retrying on security-work-authorized account request_id=%s account_id=%s",
                            request_id,
                            account.id,
                        )
                        yield format_sse_event(
                            _facade()._security_work_advisory_event(
                                code=_facade()._SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE,
                                message=_facade()._SECURITY_WORK_RETRY_MESSAGE,
                                request_id=request_id,
                                action="retry_security_work_authorized",
                                account_id=account.id,
                            )
                        )
                        await _release_tracked_stream_lease(current_account_lease)
                        current_account_lease = None
                        excluded_account_ids.add(account.id)
                        require_security_work_authorized = True
                        _record_security_work_retry_error(exc)
                        continue
                    await _handle_or_defer_keyed_stream_health(
                        account,
                        exc.error,
                        exc.code,
                        extra_ordinary_errors=transient_ordinary_retry_errors,
                        extra_capacity_errors=transient_capacity_retry_errors,
                    )
                    _record_retryable_stream_error(
                        exc,
                        is_transport=exc.is_local if exc.code == "stream_idle_timeout" else True,
                    )
                    if exc.exclude_account:
                        await _release_tracked_stream_lease(current_account_lease)
                        current_account_lease = None
                        excluded_account_ids.add(account.id)
                    failure_class = classify_upstream_failure(
                        error_code=exc.code,
                        error=exc.error,
                        http_status=None,
                        phase="first_event",
                    )["failure_class"]
                    replay_moved = _move_verified_fresh_replay_from_owner(
                        account_id=account.id,
                        outcome="owner_previsible_retryable_failure",
                    )
                    if exc.code == "token_revoked" and not replay_moved:
                        replay_moved = _move_previsible_account_rejection_from_dispatch_owner(
                            account_id=account.id,
                            outcome="owner_previsible_permanent_account_rejection",
                        )
                    if exc.code == "token_revoked" and not replay_moved:
                        # The account is now retired, but this body could not be
                        # proven safe to move. Preserve the real authentication
                        # failure instead of replacing it with the misleading
                        # preferred-account-unavailable selector error.
                        yield format_sse_event(
                            response_failed_event(
                                exc.code,
                                str(exc.error.get("message") or "Upstream account is unavailable"),
                                error_type="authentication_error",
                                response_id=request_id,
                            )
                        )
                        return
                    if (
                        not replay_moved
                        and resilience.deterministic_failover_enabled
                        and failure_class in ("rate_limit", "quota")
                    ):
                        _move_previsible_quota_rejection_from_soft_owner(
                            account_id=account.id,
                            outcome="owner_previsible_retryable_quota_rejection",
                        )
                    continue
                except _TerminalStreamError:
                    if settlement.settlement_order_required:
                        await _finalize_terminal_settlement_after_downstream_close(
                            settlement,
                            account,
                            settlement_order_required=True,
                        )
                    else:
                        health_write_allowed = await _settle_stream_usage_before_pending_penalty(settlement)
                        if health_write_allowed and settlement.account_health_error:
                            await _write_post_terminal_health(
                                account,
                                _stream_settlement_error_payload(settlement),
                                settlement.error_code or "upstream_error",
                            )
                    return
                except ProxyResponseError as exc:
                    if _must_abort_native_transport_failure(
                        exc,
                        downstream_visible=settlement.downstream_visible,
                    ):
                        # A native Codex transport failure is ambiguous once the
                        # helper may have dispatched the request. Re-raising the
                        # original exception aborts the downstream stream without
                        # replaying side effects on this or another account.
                        await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                        raise
                    if _facade()._is_proxy_budget_exhausted_error(exc):
                        await _settle_process_network_budget_exhaustion(account, settlement)
                        if preserve_native_failure_lifecycle:
                            return
                        yield format_sse_event(_facade()._proxy_request_timeout_event(request_id))
                        return
                    account_model_retry = await _retry_account_model_rejection(
                        exc,
                        account,
                        outcome="outer_proxy_error",
                    )
                    if account_model_retry:
                        continue
                    if account_model_retry is False:
                        await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                        if propagate_http_errors:
                            raise
                        yield await _render_account_model_rejection(exc, account_id=account.id)
                        return
                    if exc.status_code == 401:
                        remaining_budget = proxy._remaining_budget_seconds(deadline)
                        if remaining_budget <= 0:
                            _facade().logger.warning(
                                "Proxy request budget exhausted before forced refresh retry "
                                "request_id=%s attempt=%s account_id=%s",
                                request_id,
                                attempt + 1,
                                account.id,
                            )
                            await proxy._write_stream_preflight_error(
                                affinity_observation=affinity_observation,
                                account_id=account.id,
                                api_key=api_key,
                                request_id=request_id,
                                model=payload.model,
                                start=start,
                                error_code="upstream_request_timeout",
                                error_message="Proxy request budget exhausted",
                                reasoning_effort=client_reasoning_effort_for_log(payload),
                                service_tier=payload.service_tier,
                                transport=request_transport,
                                upstream_transport=upstream_stream_transport,
                                useragent=useragent,
                                useragent_group=useragent_group,
                                conversation_id=conversation_id,
                                client_ip=client_ip,
                            )
                            if preserve_native_failure_lifecycle:
                                return
                            yield format_sse_event(_facade()._proxy_request_timeout_event(request_id))
                            return
                        try:
                            account = await proxy._ensure_fresh_with_budget(
                                account,
                                force=True,
                                timeout_seconds=remaining_budget,
                            )
                        except (RefreshError, aiohttp.ClientError, asyncio.TimeoutError) as refresh_exc:
                            if isinstance(refresh_exc, RefreshError):
                                if refresh_exc.is_permanent:
                                    if refresh_exc.code == "token_revoked":
                                        last_permanent_refresh_error = refresh_exc
                                        last_permanent_refresh_error_account_id = account.id
                                    await _handle_or_defer_keyed_stream_health(
                                        account,
                                        {"message": refresh_exc.message},
                                        refresh_exc.code,
                                    )
                                    # Keep the warning account routable for later
                                    # requests, but exclude it from this request's
                                    # retry pool after upstream rejected its token.
                                    await _release_tracked_stream_lease(current_account_lease)
                                    current_account_lease = None
                                    if not settlement.downstream_visible:
                                        replay_moved = _move_verified_fresh_replay_from_owner(
                                            account_id=account.id,
                                            outcome="owner_forced_refresh_permanent_failure",
                                        )
                                        if not replay_moved:
                                            _move_previsible_account_rejection_from_dispatch_owner(
                                                account_id=account.id,
                                                outcome="owner_forced_refresh_permanent_failure",
                                            )
                                    excluded_account_ids.add(account.id)
                                    continue
                                if is_transient_refresh_contention(refresh_exc):
                                    # Transient CROSS-REPLICA refresh contention on
                                    # the post-401 forced refresh: benign claim
                                    # contention OR a post-exchange persist/status
                                    # CAS conflict. This is NOT a genuine
                                    # ``transport_error`` OAuth failure — the
                                    # account's credentials are healthy — so fail
                                    # over WITHOUT an account-health penalty (no
                                    # ``_handle_stream_error``); the genuine
                                    # transport failure handled below keeps its
                                    # penalty. A post-exchange persist conflict is
                                    # logged distinctly (rarer, more-serious race).
                                    if refresh_contention_kind(refresh_exc) == "persist_conflict":
                                        logger.warning(
                                            "Stream post-401 forced-refresh post-exchange persist conflict "
                                            "code=%s account_id=%s",
                                            refresh_exc.code,
                                            account.id,
                                        )
                                    if not require_preferred_account and preferred_account_id is None:
                                        # Movable request: release the skipped
                                        # account's stream lease and fail over to a
                                        # different account. Record a retryable
                                        # upstream_unavailable so exhaustion surfaces
                                        # upstream_unavailable instead of a
                                        # misleading generic no_accounts response.
                                        await _release_tracked_stream_lease(current_account_lease)
                                        current_account_lease = None
                                        excluded_account_ids.add(account.id)
                                        _record_retryable_stream_error(
                                            _RetryableStreamError(
                                                "upstream_unavailable",
                                                {
                                                    "message": (
                                                        refresh_exc.message
                                                        or "Account refresh is temporarily unavailable; "
                                                        "no healthy account could be reached."
                                                    )
                                                },
                                                exclude_account=True,
                                            ),
                                            is_transport=False,
                                        )
                                        continue
                                    # PINNED request: must not cross accounts. Stay
                                    # on the owner account, release the lease, and
                                    # surface a retryable ``upstream_unavailable``
                                    # promptly so the client can retry once the claim
                                    # clears.
                                    await _release_tracked_stream_lease(current_account_lease)
                                    current_account_lease = None
                                    message = (
                                        refresh_exc.message
                                        or "Account refresh is temporarily unavailable; retry later."
                                    )
                                    await proxy._write_stream_preflight_error(
                                        affinity_observation=affinity_observation,
                                        account_id=account.id,
                                        api_key=api_key,
                                        request_id=request_id,
                                        model=payload.model,
                                        start=start,
                                        error_code="upstream_unavailable",
                                        error_message=message,
                                        reasoning_effort=client_reasoning_effort_for_log(payload),
                                        service_tier=payload.service_tier,
                                        transport=request_transport,
                                        upstream_transport=upstream_stream_transport,
                                        useragent=useragent,
                                        useragent_group=useragent_group,
                                        conversation_id=conversation_id,
                                        client_ip=client_ip,
                                    )
                                    event = response_failed_event(
                                        "upstream_unavailable",
                                        message,
                                        response_id=request_id,
                                    )
                                    yield format_sse_event(event)
                                    return
                                if not refresh_exc.transport_error:
                                    # Non-transport, non-permanent RefreshError:
                                    # release the stream lease and reselect.
                                    await _release_tracked_stream_lease(current_account_lease)
                                    current_account_lease = None
                                    continue
                                # A GENUINE OAuth transport failure
                                # (``code == "transport_error"``): the account/route
                                # is at fault, so it falls through to the shared
                                # transport-failure handling below — identical to a
                                # raw aiohttp/connect failure — which records the
                                # account-health penalty (``_handle_stream_error``)
                                # so the broken account backs off instead of being
                                # kept healthy and reselected on the next request.
                            _facade().logger.warning(
                                "Stream forced refresh/connect failed request_id=%s attempt=%s account_id=%s",
                                request_id,
                                attempt + 1,
                                account.id,
                                exc_info=True,
                            )
                            message = getattr(refresh_exc, "message", None) or str(refresh_exc)
                            message = message or "Request to upstream timed out"
                            if (
                                not require_preferred_account
                                and preferred_account_id is None
                                and _facade()._should_retry_transient_stream_error("upstream_unavailable", message)
                                and attempt + 1 < max_attempts
                            ):
                                await _handle_or_defer_keyed_stream_health(
                                    account,
                                    {"message": message},
                                    "upstream_unavailable",
                                )
                                _record_retryable_stream_error(
                                    _RetryableStreamError(
                                        "upstream_unavailable",
                                        {"message": message},
                                        exclude_account=True,
                                    ),
                                    is_transport=True,
                                )
                                # Release the excluded account's stream lease before
                                # the failover ``continue`` so its stream-concurrency
                                # slot is not held for the duration of the replacement
                                # stream (matching the pre-refresh transport branch and
                                # the claim-contention/permanent branches above).
                                await _release_tracked_stream_lease(current_account_lease)
                                current_account_lease = None
                                excluded_account_ids.add(account.id)
                                continue
                            await proxy._write_stream_preflight_error(
                                affinity_observation=affinity_observation,
                                account_id=account.id,
                                api_key=api_key,
                                request_id=request_id,
                                model=payload.model,
                                start=start,
                                error_code="upstream_unavailable",
                                error_message=message,
                                reasoning_effort=client_reasoning_effort_for_log(payload),
                                service_tier=payload.service_tier,
                                transport=request_transport,
                                upstream_transport=upstream_stream_transport,
                                useragent=useragent,
                                useragent_group=useragent_group,
                                conversation_id=conversation_id,
                                client_ip=client_ip,
                            )
                            event = response_failed_event(
                                "upstream_unavailable",
                                message,
                                response_id=request_id,
                            )
                            yield format_sse_event(event)
                            return
                        settlement = _StreamSettlement()
                        effective_attempt_timeout = proxy._remaining_budget_seconds(deadline)
                        if effective_attempt_timeout <= 0:
                            _facade().logger.warning(
                                "Proxy request budget exhausted before post-refresh stream attempt "
                                "request_id=%s attempt=%s account_id=%s",
                                request_id,
                                attempt + 1,
                                account.id,
                            )
                            await proxy._write_stream_preflight_error(
                                affinity_observation=affinity_observation,
                                account_id=account.id,
                                api_key=api_key,
                                request_id=request_id,
                                model=payload.model,
                                start=start,
                                error_code="upstream_request_timeout",
                                error_message="Proxy request budget exhausted",
                                reasoning_effort=client_reasoning_effort_for_log(payload),
                                service_tier=payload.service_tier,
                                transport=request_transport,
                                upstream_transport=upstream_stream_transport,
                                useragent=useragent,
                                useragent_group=useragent_group,
                                conversation_id=conversation_id,
                                client_ip=client_ip,
                            )
                            if preserve_native_failure_lifecycle:
                                return
                            yield format_sse_event(_facade()._proxy_request_timeout_event(request_id))
                            return
                        try:
                            can_try_other_account = (
                                not require_preferred_account
                                and account.id != file_preferred_account_id
                                and attempt < max_attempts - 1
                            )
                            post_refresh_stream = _stream_post_refresh_with_capacity_recovery(
                                account,
                                settlement=settlement,
                                can_try_other_account=can_try_other_account,
                                tool_call_dedupe=tool_call_dedupe,
                            )
                            try:
                                async for line in post_refresh_stream:
                                    yield line
                            finally:
                                # Closing this generator runs its internal
                                # cancellation-safe close/terminal finalization;
                                # without an owned aclose() the child would stay
                                # suspended after a downstream disconnect.
                                close_task = scheduler.create_task(
                                    post_refresh_stream.aclose(),
                                    name=f"stream-post-refresh-outer-close-{request_id}",
                                )
                                _, close_cancellation = await _await_task_deferring_cancellation(close_task)
                                if close_cancellation is not None:
                                    raise close_cancellation
                        except ProxyResponseError as retry_exc:
                            if _must_abort_native_transport_failure(
                                retry_exc,
                                downstream_visible=settlement.downstream_visible,
                            ):
                                raise
                            if _facade()._is_proxy_budget_exhausted_error(retry_exc):
                                await _settle_process_network_budget_exhaustion(account, settlement)
                                if preserve_native_failure_lifecycle:
                                    return
                                yield format_sse_event(_facade()._proxy_request_timeout_event(request_id))
                                return
                            if settlement.downstream_visible:
                                failed_response_id = settlement.response_id or request_id
                                error = _parse_openai_error(retry_exc.payload)
                                error_code = _normalize_error_code(
                                    error.code if error else None,
                                    error.type if error else None,
                                )
                                error_message = error.message if error else "Upstream error"
                                event = response_failed_event(
                                    error_code or "upstream_error",
                                    error_message or "Upstream error",
                                    error_type=(error.type if error else None) or "server_error",
                                    response_id=failed_response_id,
                                    error_param=error.param_state if error else None,
                                )
                                _apply_error_metadata(event["response"]["error"], error)
                                _facade().logger.warning(
                                    "Surfacing post-refresh stream failure without replay "
                                    "request_id=%s account_id=%s code=%s",
                                    request_id,
                                    account.id,
                                    error_code,
                                )
                                yield format_sse_event(event)
                                settlement.record_success = False
                                settlement.error_code = error_code
                                settlement.error_message = error_message
                                settlement.error = _upstream_error_from_openai(error)
                                settlement.account_health_error = _facade()._should_penalize_stream_error(
                                    error_code, error_message
                                )
                                settled = await _settle_stream_usage_before_pending_penalty(settlement)
                                if settled and settlement.account_health_error:
                                    await _write_post_terminal_health(
                                        account,
                                        _stream_settlement_error_payload(settlement),
                                        settlement.error_code or "upstream_error",
                                        http_status=retry_exc.status_code,
                                    )
                                return
                            error = _parse_openai_error(retry_exc.payload)
                            error_code = _normalize_error_code(
                                error.code if error else None,
                                error.type if error else None,
                            )
                            if getattr(retry_exc, _POST_REFRESH_TRANSIENT_EXHAUSTED_ATTR, False):
                                transient_error_payload = _stream_settlement_error_payload(settlement)
                                transient_error_code = settlement.error_code or error_code or "upstream_error"
                                classified = classify_upstream_failure(
                                    error_code=transient_error_code,
                                    error=transient_error_payload,
                                    http_status=getattr(retry_exc, "status_code", None),
                                    phase="first_event",
                                )
                                excludes_account = not keeps_account_in_the_walk(classified)
                                last_transient_exc = retry_exc
                                _record_retryable_stream_error(
                                    _RetryableStreamError(
                                        transient_error_code,
                                        transient_error_payload,
                                        exclude_account=excludes_account,
                                    ),
                                    is_transport=True,
                                )
                                await _release_tracked_stream_lease(current_account_lease)
                                current_account_lease = None
                                if excludes_account:
                                    excluded_account_ids.add(account.id)
                                continue
                            account_model_retry = await _retry_account_model_rejection(
                                retry_exc,
                                account,
                                outcome="post_refresh",
                            )
                            if account_model_retry:
                                continue
                            if account_model_retry is False:
                                await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                                if propagate_http_errors:
                                    raise
                                yield await _render_account_model_rejection(
                                    retry_exc,
                                    account_id=account.id,
                                )
                                return
                            if error_code == "account_response_create_cap":
                                last_transient_exc = retry_exc
                                if can_try_other_account:
                                    deferred_capacity_account = account
                                    deferred_capacity_lease = current_account_lease
                                    excluded_account_ids.add(account.id)
                                    continue
                                # The same-account helper only re-raises this
                                # neutral cap when recovery cannot continue
                                # within the original budget. Exit the account
                                # loop so the preserved cap is propagated or
                                # rendered below, instead of replacing it with
                                # a next-attempt timeout.
                                await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                                break
                            if _facade()._is_account_neutral_error_code(error_code):
                                await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                                raise
                            if is_confirmed_pre_dispatch_transport_error(retry_exc):
                                # This retry still failed before dispatch. Handle
                                # the proven dead route before the generic
                                # failover policy: that policy does not know
                                # about hard account ownership and may otherwise
                                # cross a previous-response, turn-state, file, or
                                # single-account boundary.
                                await _release_tracked_stream_lease(current_account_lease)
                                current_account_lease = None
                                await _record_or_defer_confirmed_route_backoff(account)
                                last_transient_exc = retry_exc
                                last_pre_dispatch_transport_error = retry_exc

                                verified_owner_replay_moved = False
                                if (
                                    attempt < max_attempts - 1
                                    and routing_strategy != "single_account"
                                    and file_preferred_account_id is None
                                    and turn_state_owner_account_id is None
                                ):
                                    verified_owner_replay_moved = _move_verified_fresh_replay_from_owner(
                                        account_id=account.id,
                                        outcome="owner_post_refresh_proxy_connect_failure",
                                    )

                                can_try_other_account = bool(
                                    attempt < max_attempts - 1
                                    and routing_strategy != "single_account"
                                    and file_preferred_account_id is None
                                    and turn_state_owner_account_id is None
                                    and not require_preferred_account
                                )
                                if can_try_other_account:
                                    excluded_account_ids.add(account.id)
                                    if not verified_owner_replay_moved:
                                        affinity = replace(affinity, reallocate_sticky=True)
                                    _facade().logger.info(
                                        "Retrying post-refresh stream after confirmed pre-dispatch proxy "
                                        "connect failure request_id=%s account_id=%s attempt=%d",
                                        request_id,
                                        account.id,
                                        attempt + 1,
                                    )
                                    continue

                                # Hard ownership or an exhausted attempt budget:
                                # stop here. The shared terminal path settles the
                                # reservation, drains the deferred backoff floor,
                                # and preserves this sanitized failure.
                                break
                            current_error_payload = _upstream_error_from_openai(error)
                            current_error_code = error_code or "upstream_error"
                            classified = classify_upstream_failure(
                                error_code=current_error_code,
                                error=current_error_payload,
                                http_status=retry_exc.status_code,
                                phase="first_event",
                            )
                            candidates_remaining = max_attempts - attempt - 1
                            burst = is_upstream_burst_rejection(
                                failure_class=classified["failure_class"],
                                http_status=retry_exc.status_code,
                            )
                            if retry_exc.status_code == 401:
                                replay_moved = _move_verified_fresh_replay_from_owner(
                                    account_id=account.id,
                                    outcome="owner_post_refresh_auth_rejection",
                                )
                                if not replay_moved:
                                    _move_previsible_account_rejection_from_dispatch_owner(
                                        account_id=account.id,
                                        outcome="owner_post_refresh_auth_rejection",
                                    )
                                action = (
                                    "failover_next"
                                    if candidates_remaining > 0 and not _stream_owner_bound_to(account)
                                    else "surface"
                                )
                            elif resilience.deterministic_failover_enabled:
                                if candidates_remaining > 0 and classified["failure_class"] in ("rate_limit", "quota"):
                                    _move_previsible_quota_rejection_from_soft_owner(
                                        account_id=account.id,
                                        outcome="owner_post_refresh_quota_rejection",
                                    )
                                action = failover_decision(
                                    failure_class=classified["failure_class"],
                                    downstream_visible=False,
                                    candidates_remaining=candidates_remaining,
                                    owner_bound=_stream_owner_bound_to(account),
                                    # The post-refresh redispatch re-enters the
                                    # attempt loop, so it also needs an attempt.
                                    same_account_retry_available=(
                                        candidates_remaining > 0
                                        and _burst_same_account_retry_available(account, burst=burst)
                                    ),
                                )
                            else:
                                action = "surface"
                            _facade().logger.info(
                                "Failover decision request_id=%s transport=stream account_id=%s "
                                "attempt=%d phase=post_refresh failure_class=%s action=%s",
                                request_id,
                                account.id,
                                attempt + 1,
                                classified["failure_class"],
                                action,
                            )
                            if action == "retry_same_account":
                                # Owner-bound burst 429 after the forced refresh:
                                # keep the dispatch anchor and let the next
                                # attempt re-select the same owner (it is not
                                # excluded) after a short backoff. As on the
                                # pre-visible path only the burst cooldown is
                                # engaged here; the transient penalty is written
                                # once if the failure is finally surfaced.
                                if not keeps_account_in_the_walk(classified):
                                    await record_upstream_burst_rejection(
                                        proxy._load_balancer,
                                        account,
                                        retry_after_seconds=retry_exc.retry_after_seconds,
                                    )
                                await _release_tracked_stream_lease(current_account_lease)
                                current_account_lease = None
                                retry_index = _next_burst_same_account_retry(account)
                                delay = burst_same_account_backoff_seconds(
                                    retry_index,
                                    retry_after_seconds=retry_exc.retry_after_seconds,
                                )
                                # A failed re-selection re-raises this exception:
                                # stamp Retry-After now (after the delay was
                                # derived from the upstream value).
                                _stamp_surfaced_retry_after(retry_exc)
                                last_transient_exc = retry_exc
                                _facade().logger.info(
                                    "Burst 429 on owner-bound stream, retrying same account "
                                    "request_id=%s account_id=%s phase=post_refresh retry=%s/%s delay=%.2fs "
                                    "retry_after_seconds=%s",
                                    request_id,
                                    account.id,
                                    retry_index,
                                    BURST_SAME_ACCOUNT_MAX_RETRIES,
                                    delay,
                                    retry_exc.retry_after_seconds,
                                )
                                async for wait_event in _iter_account_capacity_recovery_wait(
                                    request_id=request_id,
                                    model=payload.model,
                                    account_id=account.id,
                                    error_message=error.message if error else None,
                                    recovery_sleep_seconds=delay,
                                    remaining_budget_seconds=proxy._remaining_budget_seconds(deadline),
                                    emit_keepalives=not propagate_http_errors,
                                    stage="burst_backoff",
                                    scheduler=scheduler,
                                    clock=clock,
                                ):
                                    yield wait_event
                                if proxy._remaining_budget_seconds(deadline) > 0:
                                    continue
                                # Budget spent during the wait: surface the
                                # original rejection below (one health write).
                            if action == "failover_next":
                                # No model-capacity carve-out here: a capacity
                                # rejection cannot reach this decision. The
                                # post-refresh dispatch turns one into a
                                # transient stream error before it leaves the
                                # attempt (``_iter_stream_once``), so it is
                                # retried on this same account and, if that is
                                # exhausted, handled by the transient-exhausted
                                # branch above. The only capacity rejections
                                # that do arrive here carry a rate-limit or
                                # quota code, whose health write benches the
                                # account regardless.
                                await _handle_or_defer_keyed_stream_health(
                                    account,
                                    current_error_payload,
                                    current_error_code,
                                    http_status=retry_exc.status_code,
                                    retry_after_seconds=retry_exc.retry_after_seconds,
                                )
                                if _surfaced_429_owes_a_retry_hint(classified, burst=burst):
                                    _stamp_surfaced_retry_after(retry_exc)
                                last_transient_exc = retry_exc
                                await _release_tracked_stream_lease(current_account_lease)
                                current_account_lease = None
                                verified_owner_replay_moved = _move_verified_fresh_replay_from_owner(
                                    account_id=account.id,
                                    outcome="owner_post_refresh_failure",
                                )
                                if not verified_owner_replay_moved and classified["failure_class"] in (
                                    "rate_limit",
                                    "quota",
                                ):
                                    _move_previsible_quota_rejection_from_soft_owner(
                                        account_id=account.id,
                                        outcome="owner_post_refresh_quota_rejection",
                                    )
                                excluded_account_ids.add(account.id)
                                continue
                            health_write_allowed = await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                            if health_write_allowed:
                                await proxy._handle_stream_error(
                                    account,
                                    current_error_payload,
                                    current_error_code,
                                    http_status=retry_exc.status_code,
                                    **_retry_after_kwargs(retry_exc.retry_after_seconds),
                                )
                                setattr(retry_exc, _STREAM_HEALTH_RECORDED_ATTR, True)
                            if _surfaced_429_owes_a_retry_hint(classified, burst=burst):
                                _stamp_surfaced_retry_after(retry_exc)
                            if propagate_http_errors:
                                raise
                            error_message = error.message if error else None
                            event = response_failed_event(
                                error_code or "upstream_error",
                                error_message or "Upstream error",
                                error_type=(error.type if error else None) or "server_error",
                                response_id=request_id,
                                error_param=error.param_state if error else None,
                            )
                            _apply_error_metadata(event["response"]["error"], error)
                            yield format_sse_event(event)
                            return
                        current_account_penalty_queued = any(
                            failed_account is account
                            for failed_account, *_rest in pending_post_refresh_transient_penalties
                        )
                        ordered_settlement_required = bool(
                            pending_post_refresh_transient_penalties or deferred_account_error_backoffs
                        )
                        if ordered_settlement_required:
                            health_write_allowed = await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                            if (
                                health_write_allowed
                                and settlement.account_health_error
                                and not current_account_penalty_queued
                            ):
                                await _write_post_terminal_health(
                                    account,
                                    _stream_settlement_error_payload(settlement),
                                    settlement.error_code or "upstream_error",
                                )
                            elif health_write_allowed and settlement.record_success:
                                await proxy._load_balancer.record_success(account)
                        else:
                            await _finalize_terminal_settlement_after_downstream_close(
                                settlement,
                                account,
                                settlement_order_required=True,
                            )
                        upstream_transport_metric_status = settlement.status
                        _record_upstream_transport_metric_once(settlement.status)
                        return
                    error = _parse_openai_error(exc.payload)
                    error_code = _normalize_error_code(error.code if error else None, error.type if error else None)
                    error_message = error.message if error else None
                    error_type = error.type if error else None
                    error_param = error.param_state if error else None
                    if _facade()._is_security_work_authorization_required_error(error_code, error_message):
                        if (
                            not account.security_work_authorized
                            and account.id != file_preferred_account_id
                            and not require_preferred_account
                            and attempt < max_attempts - 1
                        ):
                            _facade().logger.info(
                                "Retrying on security-work-authorized account request_id=%s account_id=%s",
                                request_id,
                                account.id,
                            )
                            yield format_sse_event(
                                _facade()._security_work_advisory_event(
                                    code=_facade()._SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE,
                                    message=_facade()._SECURITY_WORK_RETRY_MESSAGE,
                                    request_id=request_id,
                                    action="retry_security_work_authorized",
                                    account_id=account.id,
                                )
                            )
                            await _release_tracked_stream_lease(current_account_lease)
                            current_account_lease = None
                            excluded_account_ids.add(account.id)
                            require_security_work_authorized = True
                            _record_security_work_retry_error(
                                _RetryableStreamError(
                                    _facade()._SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE,
                                    _upstream_error_from_openai(error),
                                )
                            )
                            continue
                    health_write_allowed = await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                    if (
                        health_write_allowed
                        and not getattr(exc, _STREAM_HEALTH_RECORDED_ATTR, False)
                        and _facade()._should_penalize_stream_error(error_code, error_message)
                    ):
                        await proxy._handle_stream_error(
                            account,
                            _upstream_error_from_openai(error),
                            error_code,
                            # Evidence only: this failure carries an upstream
                            # HTTP status, so it is not a status-less terminal
                            # and must stay out of the soft-overload window.
                            # Passing it positionally would change the neutral
                            # rejection predicates and the 429 branch too.
                            upstream_http_status=exc.status_code,
                        )
                    if propagate_http_errors:
                        raise
                    event = response_failed_event(
                        error_code,
                        error_message or "Upstream error",
                        error_type=error_type or "server_error",
                        response_id=request_id,
                        error_param=error_param,
                    )
                    _apply_error_metadata(event["response"]["error"], error)
                    yield format_sse_event(event)
                    return
                except RefreshError as exc:
                    if exc.is_permanent:
                        if exc.code == "token_revoked":
                            last_permanent_refresh_error = exc
                            last_permanent_refresh_error_account_id = account.id
                        await proxy._load_balancer.mark_permanent_failure(account, exc.code)
                        await _release_tracked_stream_lease(current_account_lease)
                        current_account_lease = None
                        excluded_account_ids.add(account.id)
                    continue
                except Exception:
                    await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                    _facade().logger.warning(
                        "Proxy streaming failed without retry account_id=%s request_id=%s",
                        account_id_value,
                        request_id,
                        exc_info=True,
                    )
                    event = response_failed_event(
                        "upstream_error",
                        "Proxy streaming failed",
                        response_id=request_id,
                    )
                    yield format_sse_event(event)
                    return
            confirmed_native_exhaustion = _is_confirmed_native_exhaustion()
            settled_at_exhaustion = await _drain_pending_post_refresh_penalty_on_terminal(
                settlement, settlement_order_required=confirmed_native_exhaustion
            )
            if last_permanent_refresh_error is not None:
                yield await _render_permanent_refresh_error(
                    last_permanent_refresh_error,
                    account_id=last_permanent_refresh_error_account_id,
                )
                return
            # When HTTP error propagation is enabled and the last failure was
            # a transient 500, re-raise to preserve the upstream status/payload.
            if last_account_model_rejection is not None:
                if propagate_http_errors:
                    raise last_account_model_rejection
                yield await _render_account_model_rejection(
                    last_account_model_rejection,
                    account_id=last_account_model_rejection_account_id,
                )
                return
            if propagate_http_errors and last_transient_exc is not None:
                raise last_transient_exc
            if last_pre_dispatch_transport_error is not None:
                # Attempt budget exhausted after confirmed pre-dispatch route
                # failures: surface the original sanitized failure rather than
                # a generated ``no_accounts`` response.
                yield _render_dispatch_transport_error(last_pre_dispatch_transport_error)
                return
            if last_retryable_stream_error is not None:
                block = await _render_retryable_exhaustion_terminal(
                    last_retryable_stream_error,
                    confirmed_native_exhaustion=confirmed_native_exhaustion,
                    settled_at_exhaustion=settled_at_exhaustion,
                    write_request_log=not any_attempt_logged,
                )
                if block is not None:
                    yield block
                return
            if last_transient_exc is not None:
                error = _parse_openai_error(last_transient_exc.payload)
                error_code = _normalize_error_code(error.code if error else None, error.type if error else None)
                if error_code == "account_response_create_cap":
                    error_message = error.message if error else None
                    event = response_failed_event(
                        error_code,
                        error_message or "Account response-create concurrency limit reached",
                        error_type=(error.type if error else None) or "server_error",
                        response_id=request_id,
                        error_param=error.param_state if error else None,
                    )
                    _apply_error_metadata(event["response"]["error"], error)
                    yield format_sse_event(event)
                    return
            if last_security_work_retry_error is not None:
                yield await _render_security_work_exhaustion_terminal(
                    last_security_work_retry_error,
                    write_request_log=not any_attempt_logged,
                )
                return

            retries_exhausted_msg = "No available accounts after retries"
            _facade().logger.warning(
                "Proxy streaming exhausted accounts request_id=%s model=%s transport=%s attempts=%s "
                "excluded_count=%s preferred_account_id=%s api_key_present=%s",
                request_id,
                payload.model,
                request_transport,
                attempt,
                len(excluded_account_ids),
                preferred_account_id,
                api_key is not None,
            )
            event = response_failed_event(
                "no_accounts",
                retries_exhausted_msg,
                response_id=request_id,
            )
            yield format_sse_event(event)
            if not any_attempt_logged:
                await proxy._write_request_log(
                    affinity_observation=affinity_observation,
                    account_id=None,
                    api_key=api_key,
                    request_id=request_id,
                    model=payload.model,
                    latency_ms=int((clock.monotonic() - start) * 1000),
                    status="error",
                    error_code="no_accounts",
                    error_message=retries_exhausted_msg,
                    reasoning_effort=client_reasoning_effort_for_log(payload),
                    transport=request_transport,
                    upstream_transport=upstream_stream_transport,
                    service_tier=payload.service_tier,
                    requested_service_tier=payload.service_tier,
                    useragent=useragent,
                    useragent_group=useragent_group,
                    conversation_id=conversation_id,
                    client_ip=client_ip,
                )
        finally:
            if not upstream_transport_metric_recorded:
                _record_upstream_transport_metric_once(upstream_transport_metric_status or "error")
            for account_lease in account_leases:
                await proxy._load_balancer.release_account_lease(account_lease)
            if (
                not settled
                and not settlement.usage_settlement_transferred
                and api_key is not None
                and api_key_reservation is not None
            ):

                async def _release_reservation_then_drain_backoffs() -> None:
                    nonlocal settled
                    if pending_post_refresh_transient_penalties:
                        # Mid-loop keyed health may already be queued. Prefer
                        # settle-then-flush so cancel cleanup still applies the
                        # deferred account penalty after the reservation closes.
                        settled = await _drain_pending_post_refresh_penalty_on_terminal(settlement)
                        if settled:
                            return
                    released = await proxy._release_unsettled_stream_api_key_usage(
                        api_key=api_key,
                        api_key_reservation=api_key_reservation,
                        request_id=request_id,
                    )
                    if released:
                        try:
                            await proxy._drain_deferred_account_error_backoffs(deferred_account_error_backoffs)
                        finally:
                            # Confirmed release owns the same independent
                            # post-settlement health lanes as confirmed settle.
                            await _flush_or_schedule_pending_post_refresh_penalties()

                release_coro = _release_reservation_then_drain_backoffs()
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling():
                    proxy._schedule_cancel_safe_cleanup(
                        release_coro,
                        action="release_stream_api_key_reservation",
                        request_id=request_id,
                    )
                else:
                    await release_coro
            elif settled and deferred_account_error_backoffs:
                try:
                    await proxy._drain_deferred_account_error_backoffs(deferred_account_error_backoffs)
                finally:
                    # A retained backoff failure must not block ownership of
                    # later penalties left by a cancelled flush.
                    await _flush_or_schedule_pending_post_refresh_penalties()
            elif settled:
                # Finish penalties left behind if a prior flush was cancelled
                # mid-loop after settlement already closed the reservation.
                await _flush_or_schedule_pending_post_refresh_penalties()
