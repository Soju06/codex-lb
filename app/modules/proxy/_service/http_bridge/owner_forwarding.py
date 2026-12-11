from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from enum import StrEnum
from typing import Any, AsyncIterator, Mapping, NoReturn, TypeVar

import aiohttp

from app.core.clients.files import create_file as core_create_file  # noqa: F401
from app.core.clients.files import finalize_file as core_finalize_file  # noqa: F401
from app.core.clients.proxy import CodexControlResponse as CodexControlResponse
from app.core.clients.proxy import (  # noqa: F401  # noqa: F401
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
from app.core.clock import clock_for, scheduler_for
from app.core.errors import (
    openai_error,
    response_failed_event,
)
from app.core.metrics.prometheus import (
    PROMETHEUS_AVAILABLE,
    bridge_forward_latency_seconds,
    bridge_owner_forward_total,
)
from app.core.openai.requests import (
    ResponsesRequest,
)
from app.core.utils.request_id import get_request_id
from app.core.utils.sse import format_sse_event, parse_sse_data_json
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
    _durable_bridge_lookup_active_owner,
    _http_bridge_endpoint_matches_current_instance,
    _http_bridge_previous_response_alias_key,
    _http_bridge_request_budget_seconds,
    _http_bridge_session_account_active,
    _http_bridge_session_allows_api_key,
    _http_bridge_session_retiring_with_visible_requests,
    _http_bridge_session_reusable_for_request,
    _http_bridge_turn_state_alias_key,
    _log_http_bridge_event,
    _normalized_http_bridge_instance_ring,
    _sticky_key_from_turn_state_header,
)
from app.modules.proxy._service.http_bridge.quarantine import (
    _http_bridge_session_key_quarantined,
)
from app.modules.proxy._service.http_bridge.service_stubs import (
    _headers_with_authorization,
    _partial_output_proxy_error_event_block,
    _record_continuity_owner_resolution,
    _service_get_settings,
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
    _HARD_HTTP_BRIDGE_AFFINITY_KINDS,  # noqa: F401
    _WEBSOCKET_FULL_REPLAY_WAIT_POLL_SECONDS,  # noqa: F401
    _event_type_from_payload,
    _HTTPBridgeOwnerForward,
    _HTTPBridgeSession,
    _HTTPBridgeSessionKey,
    _signal_propagated_capacity_startup_ready,
    _signal_propagated_capacity_startup_wait,
    _signal_propagated_responses_owner_forward_dispatched,
    _signal_propagated_responses_owner_forward_rejected,
    _signal_propagated_responses_service_cleanup_ready,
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
from app.modules.proxy.continuity import (
    HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_REBINDABLE_KINDS,
    is_http_bridge_account_neutral_replay,
    without_http_bridge_session_affinity_headers,
)
from app.modules.proxy.durable_bridge_coordinator import (
    DurableBridgeLookup,
)
from app.modules.proxy.http_bridge_forwarding import (
    HTTPBridgeForwardContext,
    OwnerForwardRelayFailure,
    _http_bridge_owner_forward_requires_shape_upgrade,
)
from app.modules.proxy.ring_membership import HTTP_BRIDGE_INPUT_SHAPE_CLASSIFIER_CAPABILITY

logger = logging.getLogger("app.modules.proxy.service")
T = TypeVar("T")


class _OwnerForwardOutcome(StrEnum):
    NOT_DISPATCHED = "not_dispatched"
    DISPATCH_AMBIGUOUS = "dispatch_ambiguous"
    RECEIVER_ACKNOWLEDGED = "receiver_acknowledged"
    RECEIVER_REJECTED = "receiver_rejected"


class _OwnerForwardRequestError(ProxyResponseError):
    def __init__(
        self,
        source: ProxyResponseError,
        *,
        outcome: _OwnerForwardOutcome,
    ) -> None:
        super().__init__(
            source.status_code,
            source.payload,
            failure_phase=source.failure_phase,
            retryable_same_contract=source.retryable_same_contract,
            failure_detail=source.failure_detail,
            failure_exception_type=source.failure_exception_type,
            upstream_status_code=source.upstream_status_code,
            upstream_error_code=source.upstream_error_code,
            failed_session=source.failed_session,
            local_pre_dispatch_refusal=source.local_pre_dispatch_refusal,
        )
        self.outcome = outcome


def _owner_forward_failure_allows_local_recovery(exc: ProxyResponseError) -> bool:
    if not isinstance(exc, _OwnerForwardRequestError):
        return True
    return exc.outcome in {
        _OwnerForwardOutcome.NOT_DISPATCHED,
        _OwnerForwardOutcome.RECEIVER_REJECTED,
    }


def _durable_recovery_supersedes_local_session(
    durable_lookup: DurableBridgeLookup | None,
    session: _HTTPBridgeSession,
) -> bool:
    if durable_lookup is None or not is_http_bridge_account_neutral_replay(
        kind=durable_lookup.canonical_kind,
        key=durable_lookup.canonical_key,
    ):
        return False
    if session.durable_session_id == durable_lookup.session_id:
        return False
    return session.key.affinity_kind in HTTP_BRIDGE_ACCOUNT_NEUTRAL_REPLAY_REBINDABLE_KINDS or (
        is_http_bridge_account_neutral_replay(
            kind=session.key.affinity_kind,
            key=session.key.affinity_key,
        )
    )


def _drop_superseded_local_recovery_aliases_locked(
    service: Any,
    session: _HTTPBridgeSession,
    *,
    incoming_turn_state: str | None,
    previous_response_id: str | None,
) -> None:
    if incoming_turn_state is not None:
        alias_key = _http_bridge_turn_state_alias_key(incoming_turn_state, session.key.api_key_id)
        if service._http_bridge_turn_state_index.get(alias_key) == session.key:
            service._http_bridge_turn_state_index.pop(alias_key, None)
            session.downstream_turn_state_aliases.discard(incoming_turn_state)
            session.turn_state_alias_registration_generations.pop(incoming_turn_state, None)
            if session.downstream_turn_state == incoming_turn_state:
                session.downstream_turn_state = None
    if previous_response_id is not None:
        alias_key = _http_bridge_previous_response_alias_key(previous_response_id, session.key.api_key_id)
        if service._http_bridge_previous_response_index.get(alias_key) == session.key:
            service._http_bridge_previous_response_index.pop(alias_key, None)
            session.previous_response_ids.discard(previous_response_id)
            session.previous_response_alias_registration_generations.pop(previous_response_id, None)


class _HTTPBridgeOwnerForwardingMixin:
    async def _http_bridge_has_live_local_session(
        self: Any,
        *,
        key: "_HTTPBridgeSessionKey",
        incoming_turn_state: str | None,
        api_key: ApiKeyData | None,
        durable_lookup: DurableBridgeLookup | None = None,
    ) -> bool:
        api_key_id = api_key.id if api_key is not None else None
        async with self._http_bridge_lock:
            candidate_keys = [key]
            if incoming_turn_state is not None:
                alias_key = self._http_bridge_turn_state_index.get(
                    _http_bridge_turn_state_alias_key(incoming_turn_state, api_key_id)
                )
                if alias_key is not None and alias_key not in candidate_keys:
                    candidate_keys.append(alias_key)
            for candidate_key in candidate_keys:
                session = self._http_bridge_sessions.get(candidate_key)
                if session is None or session.closed or not _http_bridge_session_account_active(session):
                    continue
                if _http_bridge_session_key_quarantined(self, session.key):
                    # A session under a quarantined key (#1534) is rejected and
                    # detached at lookup time, so for durable-anchor selection
                    # it must count as absent: a delta-only payload then keeps
                    # the durable anchor on the fresh session instead of
                    # silently losing its prior context. The registry verdict
                    # is authoritative for the key — a freshly created
                    # replacement session (flag still False) under a
                    # still-quarantined key counts as absent too.
                    continue
                if _durable_recovery_supersedes_local_session(durable_lookup, session):
                    _drop_superseded_local_recovery_aliases_locked(
                        self,
                        session,
                        incoming_turn_state=incoming_turn_state,
                        previous_response_id=None,
                    )
                    continue
                if not _http_bridge_session_allows_api_key(session, api_key):
                    continue
                if not _http_bridge_session_reusable_for_request(
                    session=session,
                    key=candidate_key,
                    incoming_turn_state=incoming_turn_state,
                    previous_response_id=None,
                ) and not _http_bridge_session_retiring_with_visible_requests(session):
                    continue
                return True
        return False

    async def _http_bridge_local_owner_account_id(
        self: Any,
        *,
        key: "_HTTPBridgeSessionKey",
        incoming_turn_state: str | None,
        previous_response_id: str,
        api_key: ApiKeyData | None,
        durable_lookup: DurableBridgeLookup | None = None,
    ) -> str | None:
        api_key_id = api_key.id if api_key is not None else None
        candidate_keys: list[_HTTPBridgeSessionKey] = [key]
        async with self._http_bridge_lock:
            if incoming_turn_state is not None:
                alias_key = self._http_bridge_turn_state_index.get(
                    _http_bridge_turn_state_alias_key(incoming_turn_state, api_key_id)
                )
                if alias_key is not None and alias_key not in candidate_keys:
                    candidate_keys.append(alias_key)
            previous_alias_key = _http_bridge_previous_response_alias_key(previous_response_id, api_key_id)
            previous_key = self._http_bridge_previous_response_index.get(previous_alias_key)
            if previous_key is not None and previous_key not in candidate_keys:
                candidate_keys.append(previous_key)
            resolved_owners: list[tuple[_HTTPBridgeSessionKey, str]] = []
            for candidate_key in candidate_keys:
                session = self._http_bridge_sessions.get(candidate_key)
                if session is None or session.closed or not _http_bridge_session_account_active(session):
                    continue
                if _durable_recovery_supersedes_local_session(durable_lookup, session):
                    _drop_superseded_local_recovery_aliases_locked(
                        self,
                        session,
                        incoming_turn_state=incoming_turn_state,
                        previous_response_id=previous_response_id,
                    )
                    continue
                if not _http_bridge_session_allows_api_key(session, api_key):
                    continue
                if not _http_bridge_session_reusable_for_request(
                    session=session,
                    key=candidate_key,
                    incoming_turn_state=incoming_turn_state,
                    previous_response_id=previous_response_id,
                ):
                    continue
                resolved_owners.append((candidate_key, session.account.id))
            if len(resolved_owners) > 1:
                # Distinct live sessions are distinct continuity owners even
                # when they happen to use seats from the same account.
                raise ProxyResponseError(
                    502,
                    openai_error(
                        "continuity_owner_conflict",
                        "Live continuity aliases resolve to conflicting upstream owners.",
                        error_type="server_error",
                    ),
                )
            if resolved_owners:
                _record_continuity_owner_resolution(
                    surface="http_bridge",
                    source="local_bridge_session",
                    outcome="hit",
                    previous_response_id=previous_response_id,
                    session_id=incoming_turn_state,
                )
                return resolved_owners[0][1]
        _record_continuity_owner_resolution(
            surface="http_bridge",
            source="local_bridge_session",
            outcome="miss",
            previous_response_id=previous_response_id,
            session_id=incoming_turn_state,
        )
        return None

    async def _http_bridge_can_forward_to_active_owner(
        self: Any,
        durable_lookup: DurableBridgeLookup,
    ) -> bool:
        owner_instance = _durable_bridge_lookup_active_owner(durable_lookup)
        if owner_instance is None:
            return False
        if owner_instance == _service_get_settings().http_responses_session_bridge_instance_id:
            return False
        if self._ring_membership is None:
            return False
        try:
            owner_endpoint = await self._ring_membership.resolve_endpoint(owner_instance)
        except Exception:
            logger.debug("Failed to resolve HTTP bridge owner endpoint during anchor injection decision", exc_info=True)
            return False
        if owner_endpoint is None:
            return False
        return not _http_bridge_endpoint_matches_current_instance(owner_endpoint, _service_get_settings())

    async def _forward_http_bridge_request_to_owner(
        self: Any,
        *,
        owner_forward: _HTTPBridgeOwnerForward,
        payload: ResponsesRequest,
        headers: Mapping[str, str],
        api_key_reservation: ApiKeyUsageReservationData | None,
        codex_session_affinity: bool,
        downstream_turn_state: str | None,
        downstream_turn_state_synthesized: bool = False,
        request_started_at: float,
        proxy_api_authorization: str | None,
        file_owner_account_id: str | None = None,
        client_ip: str | None = None,
    ) -> AsyncIterator[str]:
        current_instance, _ = _normalized_http_bridge_instance_ring(_service_get_settings())
        incoming_turn_state = _sticky_key_from_turn_state_header(headers)
        recovery_forward = is_http_bridge_account_neutral_replay(
            kind=owner_forward.key.affinity_kind,
            key=owner_forward.key.affinity_key,
        )
        if recovery_forward:
            headers = without_http_bridge_session_affinity_headers(headers)
            incoming_turn_state = None
        forwarded_turn_state = incoming_turn_state or downstream_turn_state
        # file_owner_account_id is an origin-side ownership proof, not a route
        # hint. The forwarding signer binds it before another replica may skip
        # its own process-local file-pin lookup.
        forward_context = HTTPBridgeForwardContext(
            origin_instance=current_instance,
            target_instance=owner_forward.owner_instance,
            reservation=api_key_reservation,
            codex_session_affinity=codex_session_affinity,
            downstream_turn_state=forwarded_turn_state,
            downstream_turn_state_synthesized=(
                incoming_turn_state is None and downstream_turn_state is not None and downstream_turn_state_synthesized
            ),
            original_request_unanchored=(
                recovery_forward
                or (
                    owner_forward.key.affinity_kind
                    in {"session_header", "thread_header", "internal_unanchored_parallel"}
                    and incoming_turn_state is None
                    and payload.previous_response_id is None
                )
            ),
            original_affinity_kind=owner_forward.key.affinity_kind,
            original_affinity_key=owner_forward.key.affinity_key,
            file_owner_account_id=file_owner_account_id,
            client_ip=client_ip,
        )
        forward_headers = _headers_with_authorization(headers, proxy_api_authorization)
        clock = clock_for(self)
        scheduler = scheduler_for(self)
        start = clock.monotonic()
        _log_http_bridge_event(
            "owner_forward_start",
            owner_forward.key,
            account_id=None,
            model=payload.model,
            detail=(
                f"owner_instance={owner_forward.owner_instance}, current_instance={current_instance}, "
                f"owner_endpoint={owner_forward.owner_endpoint}"
            ),
            cache_key_family=owner_forward.key.affinity_kind,
            model_class=_extract_model_class(payload.model) if payload.model else None,
            owner_check_applied=True,
        )

        forward_outcome = _OwnerForwardOutcome.NOT_DISPATCHED
        forwarded_any = False
        forwarded_response_id: str | None = None

        def owner_response_ready() -> None:
            nonlocal forward_outcome
            forward_outcome = _OwnerForwardOutcome.RECEIVER_ACKNOWLEDGED
            _signal_propagated_capacity_startup_ready()
            if api_key_reservation is not None:
                # A receiver carrying the origin reservation delays its 200
                # response until its settlement finalizer is active. Mirror
                # that explicit handoff into the origin's startup guard.
                _signal_propagated_responses_service_cleanup_ready()

        def owner_request_dispatched() -> None:
            nonlocal forward_outcome
            forward_outcome = _OwnerForwardOutcome.DISPATCH_AMBIGUOUS
            if api_key_reservation is not None:
                _signal_propagated_responses_owner_forward_dispatched()

        def owner_response_rejected() -> None:
            nonlocal forward_outcome
            forward_outcome = _OwnerForwardOutcome.RECEIVER_REJECTED
            if api_key_reservation is not None:
                _signal_propagated_responses_owner_forward_rejected()

        request_deadline = request_started_at + _http_bridge_request_budget_seconds(_service_get_settings())

        def raise_pre_dispatch_timeout() -> NoReturn:
            error = ProxyResponseError(
                502,
                openai_error("upstream_request_timeout", "Proxy request budget exhausted"),
                failure_phase="owner_forward",
                failure_detail="owner_forward_budget_exhausted",
            )
            raise _OwnerForwardRequestError(error, outcome=_OwnerForwardOutcome.NOT_DISPATCHED)

        owner_supports_input_shape_classifier = False
        if (
            _http_bridge_owner_forward_requires_shape_upgrade(payload)
            and self._ring_membership is not None
            and owner_forward.owner_process_epoch is not None
        ):
            remaining_budget = request_deadline - clock.monotonic()
            if remaining_budget <= 0:
                raise_pre_dispatch_timeout()
            try:
                with scheduler.fail_after(remaining_budget):
                    owner_supports_input_shape_classifier = await self._ring_membership.owner_supports_capability(
                        owner_forward.owner_instance,
                        owner_process_epoch=owner_forward.owner_process_epoch,
                        capability=HTTP_BRIDGE_INPUT_SHAPE_CLASSIFIER_CAPABILITY,
                    )
            except TimeoutError:
                raise_pre_dispatch_timeout()
            except Exception:
                logger.debug(
                    "Failed to prove HTTP bridge owner input-shape capability",
                    exc_info=True,
                )
            if clock.monotonic() >= request_deadline:
                raise_pre_dispatch_timeout()

        if owner_supports_input_shape_classifier:
            forward_context = replace(
                forward_context,
                expected_owner_process_epoch=owner_forward.owner_process_epoch,
            )

        try:
            async for event_block in self._http_bridge_owner_client.stream_responses(
                owner_endpoint=owner_forward.owner_endpoint,
                payload=payload,
                headers=forward_headers,
                context=forward_context,
                request_started_at=request_started_at,
                owner_supports_input_shape_classifier=owner_supports_input_shape_classifier,
                on_request_dispatched=owner_request_dispatched,
                on_response_rejected=owner_response_rejected,
                on_response_wait=_signal_propagated_capacity_startup_wait,
                on_response_ready=owner_response_ready,
                scheduler=scheduler,
                clock=clock,
            ):
                forwarded_any = True
                event_payload = parse_sse_data_json(event_block)
                event_type = _event_type_from_payload(None, event_payload)
                forwarded_response_id = _websocket_response_id(None, event_payload) or forwarded_response_id
                if event_type == "response.failed" and forwarded_response_id is None:
                    forwarded_response_id = get_request_id()
                yield event_block
        except OwnerForwardRelayFailure as exc:
            if PROMETHEUS_AVAILABLE and bridge_owner_forward_total is not None:
                bridge_owner_forward_total.labels(outcome="fail").inc()
            _log_http_bridge_event(
                "owner_forward_fail",
                owner_forward.key,
                account_id=None,
                model=payload.model,
                detail=(
                    f"owner_instance={owner_forward.owner_instance}, current_instance={current_instance}, "
                    "error=relay_failure"
                ),
                cache_key_family=owner_forward.key.affinity_kind,
                model_class=_extract_model_class(payload.model) if payload.model else None,
                owner_check_applied=True,
            )
            if forwarded_any:
                yield exc.event_block
                return
            error = ProxyResponseError(
                503,
                openai_error(
                    "bridge_owner_unreachable",
                    "HTTP bridge owner relay timed out",
                    error_type="server_error",
                ),
                failure_phase="owner_forward",
                failure_detail="relay_timeout",
                failure_exception_type=type(exc).__name__,
            )
            raise _OwnerForwardRequestError(error, outcome=forward_outcome) from exc
        except ProxyResponseError as exc:
            if PROMETHEUS_AVAILABLE and bridge_owner_forward_total is not None:
                bridge_owner_forward_total.labels(outcome="fail").inc()
            _log_http_bridge_event(
                "owner_forward_fail",
                owner_forward.key,
                account_id=None,
                model=payload.model,
                detail=f"owner_instance={owner_forward.owner_instance}, current_instance={current_instance}",
                cache_key_family=owner_forward.key.affinity_kind,
                model_class=_extract_model_class(payload.model) if payload.model else None,
                owner_check_applied=True,
            )
            if forwarded_any:
                terminal_response_id = forwarded_response_id or get_request_id() or "unknown"
                yield _partial_output_proxy_error_event_block(
                    exc,
                    response_id=terminal_response_id,
                    previous_response_id=payload.previous_response_id,
                    preferred_account_id=None,
                    default_code="bridge_owner_unreachable",
                    default_message="HTTP bridge owner request failed",
                )
                return
            raise _OwnerForwardRequestError(exc, outcome=forward_outcome) from exc
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if PROMETHEUS_AVAILABLE and bridge_owner_forward_total is not None:
                bridge_owner_forward_total.labels(outcome="fail").inc()
            _log_http_bridge_event(
                "owner_forward_fail",
                owner_forward.key,
                account_id=None,
                model=payload.model,
                detail=(
                    f"owner_instance={owner_forward.owner_instance}, current_instance={current_instance}, error={exc}"
                ),
                cache_key_family=owner_forward.key.affinity_kind,
                model_class=_extract_model_class(payload.model) if payload.model else None,
                owner_check_applied=True,
            )
            if forwarded_any:
                terminal_response_id = forwarded_response_id or get_request_id() or "unknown"
                yield format_sse_event(
                    response_failed_event(
                        "bridge_owner_unreachable",
                        "HTTP bridge owner request failed",
                        response_id=terminal_response_id,
                    )
                )
                return
            error = ProxyResponseError(
                503,
                openai_error(
                    "bridge_owner_unreachable",
                    "HTTP bridge owner request failed",
                    error_type="server_error",
                ),
                failure_phase="owner_forward",
                failure_detail=str(exc) or "owner_forward_request_failed",
                failure_exception_type=type(exc).__name__,
            )
            raise _OwnerForwardRequestError(error, outcome=forward_outcome) from exc
        else:
            if PROMETHEUS_AVAILABLE and bridge_owner_forward_total is not None:
                bridge_owner_forward_total.labels(outcome="success").inc()
            _log_http_bridge_event(
                "owner_forward_success",
                owner_forward.key,
                account_id=None,
                model=payload.model,
                detail=f"owner_instance={owner_forward.owner_instance}, current_instance={current_instance}",
                cache_key_family=owner_forward.key.affinity_kind,
                model_class=_extract_model_class(payload.model) if payload.model else None,
                owner_check_applied=True,
            )
        finally:
            if PROMETHEUS_AVAILABLE and bridge_forward_latency_seconds is not None:
                bridge_forward_latency_seconds.observe(max(clock.monotonic() - start, 0.0))
