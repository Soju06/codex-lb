from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import re
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, replace
from typing import cast

import aiohttp

from app.core.clients.proxy import (
    _SSE_SEPARATOR_OVERLAP,
    ProxyResponseError,
    _find_sse_separator,
    _retry_after_seconds_from_header,
    _safe_retry_after_header,
    filter_inbound_headers,
)
from app.core.clock import REAL_CLOCK, REAL_SCHEDULER, Clock, Scheduler
from app.core.config.dashboard_overrides import with_dashboard_overrides
from app.core.config.settings import get_settings
from app.core.crypto import get_or_create_key
from app.core.errors import (
    SYNTHETIC_TRANSPORT_FAILURE_CODES,
    OpenAIErrorEnvelope,
    TransportRetryExhaustedSse,
    openai_error,
    response_failed_event,
)
from app.core.openai.parsing import classify_event_type
from app.core.openai.requests import ResponsesRequest, extract_input_file_ids
from app.core.types import JsonObject
from app.core.utils.json_guards import is_json_dict, is_json_mapping
from app.core.utils.request_id import get_request_id
from app.core.utils.sse import (
    format_sse_event,
    parse_sse_data_json,
    parse_sse_field,
    split_sse_lines,
    sse_event_type_from_block,
)
from app.modules.api_keys.service import ApiKeyUsageReservationData
from app.modules.proxy._service.http_bridge.helpers import _http_bridge_request_budget_seconds
from app.modules.proxy.affinity import _CODEX_SELECTION_KEY_PREFIX

# HTTP-only and hop-by-hop headers that must not be forwarded through the
# internal bridge. These headers are either illegal in WebSocket handshakes or
# carry HTTP framing semantics that the aiohttp upstream session manages itself.
# Applies on top of filter_inbound_headers (which already strips authorization,
# host, content-length, and x-forwarded-* / cf-* headers).
_BRIDGE_UNSAFE_HEADER_NAMES = frozenset(
    {
        "accept",
        "accept-encoding",
        "connection",
        "content-type",
        "cookie",
        "keep-alive",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_OWNER_FORWARD_SKIP_AUTO_HEADERS = frozenset({aiohttp.hdrs.ACCEPT, aiohttp.hdrs.ACCEPT_ENCODING})
_LEGACY_SIGNATURE_DELIMITER = "|"

HTTP_BRIDGE_INTERNAL_FORWARD_PATH = "/internal/bridge/responses"
HTTP_BRIDGE_FRAMED_SSE_MEDIA_TYPE = "application/vnd.codex-lb.owner-relay+sse"
HTTP_BRIDGE_FORWARDED_HEADER = "x-codex-bridge-forwarded"
HTTP_BRIDGE_ORIGIN_INSTANCE_HEADER = "x-codex-bridge-origin-instance"
HTTP_BRIDGE_TARGET_INSTANCE_HEADER = "x-codex-bridge-target-instance"
HTTP_BRIDGE_CODEX_AFFINITY_HEADER = "x-codex-bridge-codex-session-affinity"
HTTP_BRIDGE_RESERVATION_ID_HEADER = "x-codex-bridge-reservation-id"
HTTP_BRIDGE_RESERVATION_KEY_ID_HEADER = "x-codex-bridge-reservation-key-id"
HTTP_BRIDGE_RESERVATION_MODEL_HEADER = "x-codex-bridge-reservation-model"
HTTP_BRIDGE_TURN_STATE_SYNTHESIZED_HEADER = "x-codex-bridge-turn-state-synthesized"
HTTP_BRIDGE_TURN_STATE_PROVENANCE_SIGNATURE_HEADER = "x-codex-bridge-turn-state-provenance-signature-v1"
HTTP_BRIDGE_AFFINITY_KIND_HEADER = "x-codex-bridge-affinity-kind"
HTTP_BRIDGE_AFFINITY_KEY_HEADER = "x-codex-bridge-affinity-key"
# The proxy's own thread selection key starts with a line feed (the
# header-impossible namespace in ``affinity._CODEX_SELECTION_KEY_PREFIX``), so
# it cannot travel in ``x-codex-bridge-affinity-key`` (#2655). Such a key is
# carried here instead, as the padded URL-safe Base64 of its UTF-8 bytes. Every
# other key keeps the plain header, byte for byte as before, and the text of a
# plain key (``b64:`` included) has no special meaning. Signatures always cover
# the decoded key.
HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER = "x-codex-bridge-affinity-key-b64"
HTTP_BRIDGE_FILE_OWNER_HEADER = "x-codex-bridge-file-owner"
HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER = "x-codex-bridge-hoisted-instruction-positions"
HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER = "x-codex-bridge-original-unanchored"
HTTP_BRIDGE_SIGNATURE_VERSION_HEADER = "x-codex-bridge-signature-version"
HTTP_BRIDGE_CLIENT_IP_HEADER = "x-codex-bridge-client-ip"
HTTP_BRIDGE_CLIENT_IP_SIGNATURE_HEADER = "x-codex-bridge-client-ip-signature"
HTTP_BRIDGE_SIGNATURE_HEADER = "x-codex-bridge-signature"
# Additive tamper-proofing header (#1203): a second signature bound to the
# exact forwarding body (``model_dump_for_forwarding``) that is posted, so an
# in-transit rewrite injecting ``"tools": []`` is detected even though the
# primary signature hashes a plain ``model_dump`` that synthesizes the same
# empty list. Orthogonal to ``x-codex-bridge-signature-version`` below (which
# domain-separates the *primary* signature for unanchored parallel requests,
# #1169): this header carries its own full-context structured signature. Kept
# as a one-release rolling-upgrade shim alongside the legacy primary
# signature; see the ROLLOUT SHIM notes in ``build_owner_forward_headers`` and
# ``parse_forwarded_request``.
HTTP_BRIDGE_SIGNATURE_V2_HEADER = "x-codex-bridge-signature-v2"
_HTTP_BRIDGE_SIGNATURE_VERSION_V2 = "2"
# Response header (owner -> origin) carrying ``ProxyResponseError``
# provenance back across the forward hop. The owner's error body is an
# ordinary OpenAI envelope, so a refusal the owner raised before it sent any
# upstream frame is indistinguishable by code from a transport failure it
# observed: both end as ``stream_incomplete``. Without this marker the origin
# rebuilds the error without the provenance and its own native Codex
# transport-failure lifecycle aborts the committed body, moving issue #2364's
# empty 200 from the owner onto the origin.
HTTP_BRIDGE_LOCAL_PRE_DISPATCH_REFUSAL_HEADER = "x-codex-bridge-local-pre-dispatch-refusal"


@dataclass(frozen=True, slots=True)
class HTTPBridgeForwardContext:
    origin_instance: str
    target_instance: str
    codex_session_affinity: bool
    downstream_turn_state: str | None
    downstream_turn_state_synthesized: bool = False
    original_request_unanchored: bool = False
    original_affinity_kind: str | None = None
    original_affinity_key: str | None = None
    file_owner_account_id: str | None = None
    hoisted_instruction_positions: tuple[int, ...] = ()
    client_ip: str | None = None
    reservation: ApiKeyUsageReservationData | None = None
    signature_version: str | None = None


@dataclass(frozen=True, slots=True)
class HTTPBridgeForwardedRequest:
    context: HTTPBridgeForwardContext
    authenticated_body: bool = False


@dataclass(frozen=True, slots=True)
class _OwnerForwardReceiveTimeout:
    timeout_seconds: float
    error_code: str
    error_message: str


class _OwnerForwardStreamTimeoutError(Exception):
    def __init__(self, *, error_code: str, error_message: str) -> None:
        super().__init__(error_message)
        self.error_code = error_code
        self.error_message = error_message


@dataclass(frozen=True, slots=True)
class OwnerForwardRelayFailure(Exception):
    event_block: str


_RELAY_TERMINAL_TYPES = frozenset({"response.completed", "response.failed", "response.incomplete", "error"})


def _data_only_relay_terminal_type(data_lines: list[str]) -> str | None:
    data = "\n".join(data_lines)
    stripped = data.strip()
    if not stripped or stripped == "[DONE]":
        return None
    try:
        payload = json.loads(data)
    except ValueError:
        return None
    if not is_json_dict(payload):
        return None
    payload_type = classify_event_type(payload)
    return payload_type if payload_type in _RELAY_TERMINAL_TYPES else None


def _relay_terminal_event_type(block: str) -> str | None:
    """Extract a terminal type only from an inner SSE event that can dispatch."""
    event_type = sse_event_type_from_block(block)
    if event_type is not None and event_type != "message":
        return event_type if event_type in _RELAY_TERMINAL_TYPES else None
    event_type = None
    data_lines: list[str] = []
    # The final split element is either an unfinished line or the empty
    # remainder after a terminator. Neither is a terminated blank line.
    for line in split_sse_lines(block)[:-1]:
        if not line:
            if data_lines:
                if event_type in _RELAY_TERMINAL_TYPES:
                    return event_type
                if event_type is None or event_type == "message":
                    data_terminal_type = _data_only_relay_terminal_type(data_lines)
                    if data_terminal_type is not None:
                        return data_terminal_type
            event_type = None
            data_lines.clear()
            continue
        field, value = parse_sse_field(line)
        if field == "event":
            event_type = value or None
        elif field == "data":
            data_lines.append(value)
    return None


def encode_owner_relay_frame(block: str) -> str:
    envelope: JsonObject = {"block": block, "transport_retry_exhausted": isinstance(block, TransportRetryExhaustedSse)}
    event_type = _relay_terminal_event_type(block)
    if event_type is not None:
        envelope["type"] = event_type
    return format_sse_event(envelope)


def _validate_relay_retry_exhaustion(event_type: str | None, payload: JsonObject | None) -> None:
    if event_type != "response.failed" or payload is None or payload.get("type") != event_type:
        raise ValueError("Invalid owner relay frame")
    response = payload.get("response")
    error = response.get("error") if is_json_mapping(response) else None
    if not is_json_mapping(error):
        raise ValueError("Invalid owner relay frame")
    code, message = error.get("code"), error.get("message")
    if not isinstance(code, str) or code not in SYNTHETIC_TRANSPORT_FAILURE_CODES:
        raise ValueError("Invalid owner relay frame")
    if not isinstance(message, str) or not message:
        raise ValueError("Invalid owner relay frame")


def _decode_owner_relay_frame(frame: str) -> str:
    event_line = None
    if frame.startswith("event: "):
        event_line, separator, frame = frame.partition("\n")
        if not separator:
            raise ValueError("Invalid owner relay frame")
    if not frame.startswith("data: ") or not frame.endswith("\n\n"):
        raise ValueError("Invalid owner relay frame")
    try:
        envelope = json.loads(frame[6:-2])
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid owner relay frame") from exc
    if (
        not isinstance(envelope, dict)
        or set(envelope) not in ({"block", "transport_retry_exhausted"}, {"block", "transport_retry_exhausted", "type"})
        or not isinstance(envelope["block"], str)
        or not isinstance(envelope["transport_retry_exhausted"], bool)
    ):
        raise ValueError("Invalid owner relay frame")
    block = envelope["block"]
    event_type = envelope.get("type")
    if event_type is not None:
        if (
            not isinstance(event_type, str)
            or event_type not in _RELAY_TERMINAL_TYPES
            or event_line != f"event: {event_type}"
            or _relay_terminal_event_type(block) != event_type
        ):
            raise ValueError("Invalid owner relay frame")
    elif event_line is not None or "type" in envelope:
        raise ValueError("Invalid owner relay frame")
    if envelope["transport_retry_exhausted"]:
        _validate_relay_retry_exhaustion(event_type, parse_sse_data_json(block))
        return TransportRetryExhaustedSse(block)
    return block


_THREAD_AFFINITY_KIND = "thread_header"
_THREAD_SELECTION_KEY_PATTERN = re.compile(
    re.escape(_CODEX_SELECTION_KEY_PREFIX) + r":thread_header:(?:thread_only|process_thread):[0-9a-f]{64}"
)


def _is_thread_selection_affinity(kind: str | None, key: str | None) -> bool:
    """Return whether this is the proxy's own thread key, the only key sent encoded."""

    if kind != _THREAD_AFFINITY_KIND or key is None:
        return False
    return _THREAD_SELECTION_KEY_PATTERN.fullmatch(key) is not None


def _encode_thread_selection_key(key: str) -> str:
    return base64.urlsafe_b64encode(key.encode("utf-8")).decode("ascii")


_URL_SAFE_BASE64_PATTERN = re.compile(r"(?:[A-Za-z0-9_-]{4})*(?:[A-Za-z0-9_-]{2}==|[A-Za-z0-9_-]{3}=)?")


def _decode_thread_selection_key(value: str) -> str | None:
    """Decode the encoded header strictly: canonical padded URL-safe Base64 of UTF-8 text."""

    if not value or _URL_SAFE_BASE64_PATTERN.fullmatch(value) is None:
        return None
    try:
        raw = base64.urlsafe_b64decode(value.encode("ascii"))
        key = raw.decode("utf-8")
    except (binascii.Error, ValueError):
        return None
    if base64.urlsafe_b64encode(raw).decode("ascii") != value:
        return None
    return key


_HOISTED_INSTRUCTION_POSITIONS_PATTERN = re.compile(r"\d+(?:,\d+)*")


def _encode_hoisted_instruction_positions(positions: tuple[int, ...]) -> str:
    return ",".join(str(position) for position in positions)


def _decode_hoisted_instruction_positions(value: str) -> tuple[int, ...] | None:
    if not value or _HOISTED_INSTRUCTION_POSITIONS_PATTERN.fullmatch(value) is None:
        return None
    try:
        parsed = tuple(int(part) for part in value.split(","))
    except ValueError:
        return None
    if _encode_hoisted_instruction_positions(parsed) != value:
        return None
    if any(earlier > later for earlier, later in zip(parsed, parsed[1:])):
        return None
    return parsed


def _bridge_header_name_has_illegal_control_char(name: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in name)


def _bridge_header_value_has_illegal_control_char(value: str) -> bool:
    return any((ord(char) < 32 and char != "\t") or ord(char) == 127 for char in value)


def _bridge_header_has_illegal_control_char(name: str, value: str) -> bool:
    """Return whether reconstructed metadata is unsafe as an HTTP header."""

    return _bridge_header_name_has_illegal_control_char(name) or _bridge_header_value_has_illegal_control_char(value)


def _reject_illegal_bridge_header_value(name: str, value: str | None) -> None:
    if value is None or not _bridge_header_has_illegal_control_char(name, value):
        return
    raise ProxyResponseError(
        400,
        openai_error(
            "bridge_forward_invalid",
            "Internal bridge forward metadata is not safe to forward",
            error_type="invalid_request_error",
        ),
    )


def _validate_bridge_forward_context_headers(context: HTTPBridgeForwardContext) -> None:
    affinity_key = context.original_affinity_key
    if _is_thread_selection_affinity(context.original_affinity_kind, affinity_key):
        # Sent encoded in HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER, never raw.
        affinity_key = None
    for name, value in (
        (HTTP_BRIDGE_ORIGIN_INSTANCE_HEADER, context.origin_instance),
        (HTTP_BRIDGE_TARGET_INSTANCE_HEADER, context.target_instance),
        ("x-codex-turn-state", context.downstream_turn_state),
        (HTTP_BRIDGE_AFFINITY_KIND_HEADER, context.original_affinity_kind),
        (HTTP_BRIDGE_AFFINITY_KEY_HEADER, affinity_key),
        (HTTP_BRIDGE_FILE_OWNER_HEADER, context.file_owner_account_id),
        (HTTP_BRIDGE_CLIENT_IP_HEADER, context.client_ip),
    ):
        _reject_illegal_bridge_header_value(name, value)
    if any(pos < 0 for pos in context.hoisted_instruction_positions) or any(
        earlier > later
        for earlier, later in zip(context.hoisted_instruction_positions, context.hoisted_instruction_positions[1:])
    ):
        raise ProxyResponseError(
            400,
            openai_error(
                "bridge_forward_invalid",
                "Internal bridge forward metadata is not safe to forward",
                error_type="invalid_request_error",
            ),
        )
    if context.reservation is None:
        return
    for name, value in (
        (HTTP_BRIDGE_RESERVATION_ID_HEADER, context.reservation.reservation_id),
        (HTTP_BRIDGE_RESERVATION_KEY_ID_HEADER, context.reservation.key_id),
        (HTTP_BRIDGE_RESERVATION_MODEL_HEADER, context.reservation.model),
    ):
        _reject_illegal_bridge_header_value(name, value)


class HTTPBridgeOwnerClient:
    async def stream_responses(
        self,
        *,
        owner_endpoint: str,
        payload: ResponsesRequest,
        headers: Mapping[str, str],
        context: HTTPBridgeForwardContext,
        request_started_at: float,
        on_request_dispatched: Callable[[], None] | None = None,
        on_response_rejected: Callable[[], None] | None = None,
        on_response_wait: Callable[[], None] | None = None,
        on_response_ready: Callable[[], None] | None = None,
        scheduler: Scheduler = REAL_SCHEDULER,
        clock: Clock = REAL_CLOCK,
    ) -> AsyncIterator[str]:
        settings = with_dashboard_overrides(get_settings())
        timeout = _owner_forward_timeout(
            connect_timeout_seconds=settings.upstream_connect_timeout_seconds,
            idle_timeout_seconds=settings.stream_idle_timeout_seconds,
        )
        if on_response_wait is not None:
            on_response_wait()
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            request_url = f"{owner_endpoint}{HTTP_BRIDGE_INTERNAL_FORWARD_PATH}"
            request_payload = payload.model_dump_for_forwarding()
            request_headers = build_owner_forward_headers(headers=headers, payload=payload, context=context)
            request_headers = {key: value for key, value in request_headers.items() if key.lower() != "accept"}
            request_headers[aiohttp.hdrs.ACCEPT] = HTTP_BRIDGE_FRAMED_SSE_MEDIA_TYPE
            request_context = session.post(
                request_url,
                json=request_payload,
                headers=request_headers,
                allow_redirects=False,
                skip_auto_headers=_OWNER_FORWARD_SKIP_AUTO_HEADERS,
            )
            # I/O begins when __aenter__ is awaited. Cancellation after that
            # point can leave the receiver settling the reservation.
            transport_started = False
            observed_status = False
            try:
                transport_started = True
                async with request_context as response:
                    observed_status = True
                    if response.status != 200:
                        if on_response_rejected is not None:
                            # The receiver contract never transfers cleanup on a
                            # non-200 response, so the origin may safely release.
                            on_response_rejected()
                        if 300 <= response.status < 400:
                            raise ProxyResponseError(
                                502,
                                openai_error("bridge_owner_unreachable", "HTTP bridge owner returned a redirect"),
                                failure_phase="owner_forward_status",
                                failure_detail="owner_forward_redirect",
                                upstream_status_code=response.status,
                            )
                        payload_text = await response.text()
                        retry_after_header = _safe_retry_after_header(response.headers)
                        raise ProxyResponseError(
                            response.status,
                            _owner_forward_error_payload(status_code=response.status, payload_text=payload_text),
                            failure_phase="owner_forward_status",
                            failure_detail="owner_forward_non_200",
                            upstream_status_code=response.status,
                            # Rebuilding the error from the owner's body alone
                            # would drop the provenance the owner attached, so
                            # carry it over the hop: a non-200 by itself does
                            # not prove the owner sent no upstream frame, and
                            # only the owner knows which of its failures was a
                            # local pre-dispatch refusal (issue #2364).
                            local_pre_dispatch_refusal=_bool_header(
                                response.headers.get(HTTP_BRIDGE_LOCAL_PRE_DISPATCH_REFUSAL_HEADER)
                            ),
                            # The retry delay is also only in the owner's
                            # headers, so the origin can send it on (issue #2388).
                            retry_after_seconds=_retry_after_seconds_from_header(retry_after_header),
                            retry_after_header=retry_after_header,
                        )
                    if on_response_ready is not None:
                        on_response_ready()
                    content_type = response.headers.get(aiohttp.hdrs.CONTENT_TYPE, "")
                    framed = content_type.split(";", 1)[0].strip().lower() == HTTP_BRIDGE_FRAMED_SSE_MEDIA_TYPE
                    yielded_event = False
                    try:
                        async for event_block in _iter_sse_event_blocks(
                            response,
                            request_started_at=request_started_at,
                            proxy_request_budget_seconds=_http_bridge_request_budget_seconds(settings),
                            stream_idle_timeout_seconds=settings.stream_idle_timeout_seconds,
                            scheduler=scheduler,
                            clock=clock,
                        ):
                            decoded_block = _decode_owner_relay_frame(event_block) if framed else event_block
                            yielded_event = True
                            yield decoded_block
                    except _OwnerForwardStreamTimeoutError as exc:
                        raise OwnerForwardRelayFailure(
                            format_sse_event(
                                response_failed_event(
                                    exc.error_code,
                                    exc.error_message,
                                    response_id=get_request_id(),
                                )
                            )
                        )
                    except ValueError as exc:
                        if not framed:
                            raise
                        # Frame validation and UTF-8 decoding both raise ValueError.
                        raise ProxyResponseError(
                            503,
                            openai_error("bridge_owner_unreachable", "HTTP bridge owner request failed"),
                            failure_phase="owner_forward",
                            failure_detail="relay_decode",
                            failure_exception_type=type(exc).__name__,
                        ) from exc
                    if not yielded_event:
                        yield format_sse_event(
                            response_failed_event(
                                "stream_incomplete",
                                "Upstream websocket closed before response.completed",
                                response_id=get_request_id(),
                            )
                        )
            except aiohttp.ClientConnectorError:
                # DNS/connect refusal never delivered the reservation.
                raise
            except asyncio.CancelledError:
                if transport_started and not observed_status and on_request_dispatched is not None:
                    on_request_dispatched()
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError):
                if not observed_status and on_request_dispatched is not None:
                    # The request left local construction and may have reached
                    # the owner; origin must not release or replay.
                    on_request_dispatched()
                raise


def build_owner_forward_headers(
    *,
    headers: Mapping[str, str],
    payload: ResponsesRequest,
    context: HTTPBridgeForwardContext,
) -> dict[str, str]:
    effective_context = (
        context
        if context.hoisted_instruction_positions or not payload._codex_lb_hoisted_instruction_positions
        else replace(context, hoisted_instruction_positions=payload._codex_lb_hoisted_instruction_positions)
    )
    # WebSocket client metadata is reconstructed as a header mapping without
    # passing through an HTTP parser. Validate it before signing so aiohttp is
    # never the first component to discover illegal wire bytes.
    _validate_bridge_forward_context_headers(effective_context)
    filtered = filter_inbound_headers(headers)
    # Per the hop-by-hop contract, also drop any header named by the inbound
    # Connection header in addition to the fixed unsafe set.
    connection_value = next(
        (value for key, value in headers.items() if key.lower() == "connection"),
        "",
    )
    connection_named = {token.strip().lower() for token in connection_value.split(",") if token.strip()}
    drop = _BRIDGE_UNSAFE_HEADER_NAMES | connection_named
    # Drop any client-supplied ``x-codex-bridge-*`` header: those names are
    # reserved for the internal forward contract and are set below from the
    # trusted context. Relaying unknown bridge headers verbatim would let an
    # external client plant a spoofed ``x-codex-bridge-signature-v2`` (or any
    # other bridge header) on an honestly signed forward; upgraded origins
    # must never relay externally injected bridge headers.
    forwarded = {
        key: value
        for key, value in filtered.items()
        if key.lower() not in drop
        and not key.lower().startswith("x-codex-bridge-")
        and not _bridge_header_has_illegal_control_char(key, value)
    }
    # filter_inbound_headers strips Authorization, but the owner instance
    # re-validates the client API key from this header (see
    # _validate_internal_bridge_api_key) before swapping in its own upstream
    # access token.
    authorization = next(
        (value for key, value in headers.items() if key.lower() == "authorization"),
        None,
    )
    if authorization is not None and not _bridge_header_has_illegal_control_char("authorization", authorization):
        forwarded["authorization"] = authorization
    forwarded[HTTP_BRIDGE_FORWARDED_HEADER] = "1"
    forwarded[HTTP_BRIDGE_ORIGIN_INSTANCE_HEADER] = effective_context.origin_instance
    forwarded[HTTP_BRIDGE_TARGET_INSTANCE_HEADER] = effective_context.target_instance
    forwarded[HTTP_BRIDGE_CODEX_AFFINITY_HEADER] = "1" if effective_context.codex_session_affinity else "0"
    signature_version = _HTTP_BRIDGE_SIGNATURE_VERSION_V2 if effective_context.original_request_unanchored else None
    if signature_version is not None:
        forwarded[HTTP_BRIDGE_SIGNATURE_VERSION_HEADER] = signature_version
        forwarded[HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER] = "1"
    if effective_context.original_affinity_kind and effective_context.original_affinity_key:
        forwarded[HTTP_BRIDGE_AFFINITY_KIND_HEADER] = effective_context.original_affinity_kind
        if _is_thread_selection_affinity(
            effective_context.original_affinity_kind, effective_context.original_affinity_key
        ):
            forwarded[HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER] = _encode_thread_selection_key(
                effective_context.original_affinity_key
            )
        else:
            forwarded[HTTP_BRIDGE_AFFINITY_KEY_HEADER] = effective_context.original_affinity_key
    if effective_context.file_owner_account_id:
        # This proof is accepted only with the full-context signature below;
        # the legacy primary signature intentionally remains byte-compatible.
        forwarded[HTTP_BRIDGE_FILE_OWNER_HEADER] = effective_context.file_owner_account_id
    if effective_context.hoisted_instruction_positions:
        # Authenticated solely by HTTP_BRIDGE_SIGNATURE_V2_HEADER so a receiver
        # cannot drop or ignore late-instruction evidence via the legacy shim.
        forwarded[HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER] = _encode_hoisted_instruction_positions(
            effective_context.hoisted_instruction_positions
        )
    if effective_context.client_ip:
        forwarded[HTTP_BRIDGE_CLIENT_IP_HEADER] = effective_context.client_ip
        if not effective_context.hoisted_instruction_positions:
            forwarded[HTTP_BRIDGE_CLIENT_IP_SIGNATURE_HEADER] = _bridge_forward_signature(
                payload=payload,
                context=effective_context,
                include_client_ip=True,
                signature_version=signature_version,
            )
    if effective_context.downstream_turn_state:
        forwarded["x-codex-turn-state"] = effective_context.downstream_turn_state
    if effective_context.reservation is not None:
        forwarded[HTTP_BRIDGE_RESERVATION_ID_HEADER] = effective_context.reservation.reservation_id
        forwarded[HTTP_BRIDGE_RESERVATION_KEY_ID_HEADER] = effective_context.reservation.key_id
        forwarded[HTTP_BRIDGE_RESERVATION_MODEL_HEADER] = effective_context.reservation.model
    # ROLLOUT SHIM (#1203, remove with HTTP_BRIDGE_SIGNATURE_V2_HEADER
    # follow-up): keep sending the primary signature computed over the plain
    # ``model_dump`` (with synthesized ``"tools": []``) so owners running code
    # that predates the tamper-proofing header can still verify requests from
    # updated origins during a rolling upgrade. New-code receivers verify the
    # tamper-proofing header below first and fall back to this primary
    # signature only when the tamper-proofing header does not validate.
    # Forwards carrying hoisted-instruction positions omit the legacy shim so
    # older receivers fail closed rather than dropping the positions.
    if not effective_context.hoisted_instruction_positions:
        forwarded[HTTP_BRIDGE_SIGNATURE_HEADER] = _bridge_forward_signature(
            payload=payload,
            context=effective_context,
            include_client_ip=False,
            signature_version=signature_version,
        )
    # Additive tamper-proofing signature bound to the exact posted forwarding
    # body; covers the full authenticated context (including the unanchored /
    # signature-version domain) so it cannot be replayed against a different
    # forward. Its wire bytes stay byte-compatible with pre-provenance owners.
    tools_bound_signature = _bridge_forward_tools_bound_signature(
        payload=payload,
        context=effective_context,
        signature_version=signature_version,
    )
    forwarded[HTTP_BRIDGE_SIGNATURE_V2_HEADER] = tools_bound_signature
    return _with_bridge_turn_state_provenance(
        forwarded,
        context=context,
        authenticated_body_signature=tools_bound_signature,
    )


def parse_forwarded_request(
    headers: Mapping[str, str],
    *,
    payload: ResponsesRequest,
    current_instance: str,
) -> tuple[HTTPBridgeForwardedRequest | None, ProxyResponseError | None]:
    if headers.get(HTTP_BRIDGE_FORWARDED_HEADER) != "1":
        return None, ProxyResponseError(
            400,
            openai_error(
                "bridge_forward_invalid",
                "Internal bridge forward marker is required",
                error_type="invalid_request_error",
            ),
        )
    target_instance = headers.get(HTTP_BRIDGE_TARGET_INSTANCE_HEADER, "").strip()
    if not target_instance or target_instance != current_instance:
        return None, ProxyResponseError(
            503,
            openai_error(
                "bridge_owner_forward_failed",
                "Internal bridge forward reached a non-target instance",
                error_type="server_error",
            ),
        )
    client_ip = _optional_header(headers.get(HTTP_BRIDGE_CLIENT_IP_HEADER))
    signature_version = _optional_header(headers.get(HTTP_BRIDGE_SIGNATURE_VERSION_HEADER))
    original_unanchored_value = _optional_header(headers.get(HTTP_BRIDGE_ORIGINAL_UNANCHORED_HEADER))
    turn_state_synthesized_value = _optional_header(headers.get(HTTP_BRIDGE_TURN_STATE_SYNTHESIZED_HEADER))
    if turn_state_synthesized_value not in {None, "0", "1"}:
        return None, _invalid_bridge_forward_signature_error()
    if signature_version == _HTTP_BRIDGE_SIGNATURE_VERSION_V2:
        if original_unanchored_value not in {"0", "1"}:
            return None, _invalid_bridge_forward_signature_error()
        original_request_unanchored = original_unanchored_value == "1"
    elif signature_version is None:
        original_request_unanchored = False
    else:
        return None, _invalid_bridge_forward_signature_error()
    original_affinity_kind = _optional_header(headers.get(HTTP_BRIDGE_AFFINITY_KIND_HEADER))
    original_affinity_key, affinity_key_error = _forwarded_affinity_key(headers, affinity_kind=original_affinity_kind)
    if affinity_key_error is not None:
        return None, affinity_key_error
    raw_hoisted_positions = headers.get(HTTP_BRIDGE_HOISTED_INSTRUCTION_POSITIONS_HEADER)
    if raw_hoisted_positions is None:
        hoisted_instruction_positions: tuple[int, ...] = ()
    else:
        decoded_positions = _decode_hoisted_instruction_positions(raw_hoisted_positions.strip())
        if decoded_positions is None:
            return None, _invalid_bridge_forward_hoisted_positions_error()
        hoisted_instruction_positions = decoded_positions
    context = HTTPBridgeForwardContext(
        origin_instance=headers.get(HTTP_BRIDGE_ORIGIN_INSTANCE_HEADER, "").strip() or "unknown",
        target_instance=target_instance,
        codex_session_affinity=_bool_header(headers.get(HTTP_BRIDGE_CODEX_AFFINITY_HEADER)),
        downstream_turn_state=_optional_header(headers.get("x-codex-turn-state")),
        downstream_turn_state_synthesized=turn_state_synthesized_value == "1",
        original_request_unanchored=original_request_unanchored,
        original_affinity_kind=original_affinity_kind,
        original_affinity_key=original_affinity_key,
        file_owner_account_id=_optional_header(headers.get(HTTP_BRIDGE_FILE_OWNER_HEADER)),
        hoisted_instruction_positions=hoisted_instruction_positions,
        client_ip=client_ip,
        reservation=_reservation_from_headers(headers),
        signature_version=signature_version,
    )
    # Tamper-proofing fast path (#1203): a VALIDATING tamper-proofing
    # signature proves the received body was not rewritten in transit —
    # including an injected ``"tools": []`` that the primary plain-dump
    # signature cannot distinguish from an omitted field — and it also
    # authenticates the full forward context (structured, delimiter-safe), so
    # it accepts even when the legacy delimiter check below would bail. It is
    # authoritative only when it validates: mere header presence is not a
    # trustworthy signal, because an external client could plant a garbage
    # value on an honestly primary-signed forward, so a present-but-invalid
    # header simply falls through to the primary verification.
    tools_bound_signature = _optional_header(headers.get(HTTP_BRIDGE_SIGNATURE_V2_HEADER))
    tools_bound_valid = tools_bound_signature is not None and hmac.compare_digest(
        tools_bound_signature,
        _bridge_forward_tools_bound_signature(
            payload=payload,
            context=context,
            signature_version=signature_version,
        ),
    )
    if tools_bound_valid or context.downstream_turn_state_synthesized:
        return _authenticated_bridge_forward_result(
            headers=headers,
            context=context,
            authenticated_body_signature=tools_bound_signature if tools_bound_valid else None,
        )
    if (
        context.file_owner_account_id is not None
        or extract_input_file_ids(payload.input)
        or context.hoisted_instruction_positions
    ):
        # The rolling-upgrade primary signature does not bind the additive
        # file-owner proof or hoisted-instruction positions. Never allow a
        # stripped/forged proof to downgrade to it, and never allow payloads
        # with file references to fall back after a stripped proof made the
        # owner value look absent.
        return None, _invalid_bridge_forward_signature_error()
    # ROLLOUT SHIM (#1203, remove with HTTP_BRIDGE_SIGNATURE_V2_HEADER
    # follow-up): fall back to the primary signature (#1169's versioned /
    # legacy scheme) so owners predating the tamper-proofing header — and
    # genuinely old origins that only send the primary signature — keep
    # verifying during a rolling upgrade. Known residual until the shim is
    # removed: this fallback is exactly as strong as the pre-#1203 scheme, so
    # a body-only rewrite that injects ``"tools": []`` downgrades to the
    # plain-dump digest (which is insensitive to synthesized-vs-injected empty
    # tools) and verifies. Dropping the shim restores strict tamper-proof
    # rejection.
    if signature_version is None and _legacy_signature_context_has_ambiguous_delimiter(context):
        return None, _invalid_bridge_forward_signature_error()
    signature = _optional_header(headers.get(HTTP_BRIDGE_SIGNATURE_HEADER))
    client_ip_signature = _optional_header(headers.get(HTTP_BRIDGE_CLIENT_IP_SIGNATURE_HEADER))
    expected_signature = _bridge_forward_signature(
        payload=payload,
        context=context,
        signature_version=signature_version,
    )
    signature_without_client_ip = _bridge_forward_signature(
        payload=payload,
        context=context,
        include_client_ip=False,
        signature_version=signature_version,
    )
    primary_signature_valid = signature is not None and hmac.compare_digest(signature, expected_signature)
    signature_without_client_ip_valid = signature is not None and hmac.compare_digest(
        signature,
        signature_without_client_ip,
    )
    client_ip_signature_valid = client_ip_signature is not None and hmac.compare_digest(
        client_ip_signature,
        expected_signature,
    )
    signature_valid = primary_signature_valid or (
        signature_without_client_ip_valid and (client_ip is None or client_ip_signature_valid)
    )
    if not signature_valid:
        return None, _invalid_bridge_forward_signature_error()
    return HTTPBridgeForwardedRequest(context=context), None


def _forwarded_affinity_key(
    headers: Mapping[str, str],
    *,
    affinity_kind: str | None,
) -> tuple[str | None, ProxyResponseError | None]:
    encoded = headers.get(HTTP_BRIDGE_AFFINITY_KEY_B64_HEADER)
    if encoded is None:
        return _optional_header(headers.get(HTTP_BRIDGE_AFFINITY_KEY_HEADER)), None
    if headers.get(HTTP_BRIDGE_AFFINITY_KEY_HEADER) is not None:
        return None, _invalid_bridge_forward_affinity_key_error()
    # The decoded key keeps its leading line feed: it is never stripped.
    key = _decode_thread_selection_key(encoded.strip())
    if key is None or not _is_thread_selection_affinity(affinity_kind, key):
        return None, _invalid_bridge_forward_affinity_key_error()
    return key, None


def _invalid_bridge_forward_affinity_key_error() -> ProxyResponseError:
    return ProxyResponseError(
        400,
        openai_error(
            "bridge_forward_invalid",
            "Internal bridge forward affinity key is invalid",
            error_type="invalid_request_error",
        ),
    )


def _invalid_bridge_forward_hoisted_positions_error() -> ProxyResponseError:
    return ProxyResponseError(
        400,
        openai_error(
            "bridge_forward_invalid",
            "Internal bridge forward hoisted instruction positions are invalid",
            error_type="invalid_request_error",
        ),
    )


def _invalid_bridge_forward_signature_error() -> ProxyResponseError:
    return ProxyResponseError(
        400,
        openai_error(
            "bridge_forward_invalid",
            "Internal bridge forward signature is invalid",
            error_type="invalid_request_error",
        ),
    )


def _legacy_signature_context_has_ambiguous_delimiter(context: HTTPBridgeForwardContext) -> bool:
    """Reject legacy fields whose boundaries cannot be authenticated safely."""

    values = [
        context.origin_instance,
        context.target_instance,
        context.downstream_turn_state,
        context.original_affinity_kind,
        context.original_affinity_key,
        context.client_ip,
    ]
    if context.reservation is not None:
        values.extend(
            (
                context.reservation.reservation_id,
                context.reservation.key_id,
                context.reservation.model,
            )
        )
    return any(_LEGACY_SIGNATURE_DELIMITER in value for value in values if value is not None)


def _owner_forward_timeout(*, connect_timeout_seconds: float, idle_timeout_seconds: float) -> aiohttp.ClientTimeout:
    return aiohttp.ClientTimeout(
        total=None,
        sock_connect=connect_timeout_seconds,
        sock_read=max(0.001, idle_timeout_seconds),
    )


def _reservation_from_headers(headers: Mapping[str, str]) -> ApiKeyUsageReservationData | None:
    reservation_id = _optional_header(headers.get(HTTP_BRIDGE_RESERVATION_ID_HEADER))
    key_id = _optional_header(headers.get(HTTP_BRIDGE_RESERVATION_KEY_ID_HEADER))
    model = _optional_header(headers.get(HTTP_BRIDGE_RESERVATION_MODEL_HEADER))
    if reservation_id is None or key_id is None or model is None:
        return None
    return ApiKeyUsageReservationData(
        reservation_id=reservation_id,
        key_id=key_id,
        model=model,
    )


def _bool_header(value: str | None) -> bool:
    if value is None:
        return False
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _optional_header(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _bridge_forward_signature(
    *,
    payload: ResponsesRequest,
    context: HTTPBridgeForwardContext,
    include_client_ip: bool = True,
    signature_version: str | None = None,
) -> str:
    """Primary forward signature (#1169), computed over a plain ``model_dump``.

    Because the plain dump synthesizes ``"tools": []`` for clients that
    omitted the field, this digest cannot distinguish an omitted-tools body
    from one with an injected explicit empty list; the tamper-proof binding
    lives in ``_bridge_forward_tools_bound_signature`` (#1203). This signature
    is retained for the unanchored/legacy wire contract and rolling-upgrade
    fallback. ``signature_version is None`` uses the deployed legacy
    delimiter-joined format; the versioned path uses a canonical structured
    encoding whose object boundaries make field re-packing impossible.
    """
    body_digest = _bridge_forward_body_digest(payload.model_dump(mode="json", exclude_none=True))
    if signature_version is None:
        # Preserve the deployed legacy wire format for anchored requests during
        # rolling upgrades. Its delimiter-based encoding is intentionally not
        # reused by the versioned path because attacker-controlled affinity
        # values can contain the delimiter and make different field layouts
        # authenticate alike.
        fields = [
            context.origin_instance,
            context.target_instance,
            "1" if context.codex_session_affinity else "0",
            context.downstream_turn_state or "",
            context.original_affinity_kind or "",
            context.original_affinity_key or "",
        ]
        if include_client_ip:
            fields.append(context.client_ip or "")
        fields.extend(
            (
                context.reservation.reservation_id if context.reservation is not None else "",
                context.reservation.key_id if context.reservation is not None else "",
                context.reservation.model if context.reservation is not None else "",
                body_digest,
            )
        )
        signing_payload = _LEGACY_SIGNATURE_DELIMITER.join(fields)
    else:
        signing_payload = _structured_bridge_signing_payload(
            body_digest=body_digest,
            context=context,
            include_client_ip=include_client_ip,
            signature_version=signature_version,
            protocol="codex-lb-http-bridge-forward",
        )
    return _sign_bridge_payload(signing_payload)


def _bridge_forward_tools_bound_signature(
    *,
    payload: ResponsesRequest,
    context: HTTPBridgeForwardContext,
    signature_version: str | None = None,
) -> str:
    """Tamper-proofing signature bound to the exact posted forwarding body.

    Signs the same forwarding dump that is actually posted
    (``model_dump_for_forwarding``), not a plain ``model_dump`` that
    synthesizes ``"tools": []`` for clients that omitted the field. A plain
    dump would make the omitted-tools and explicit-``tools: []`` bodies sign
    identically, so a body rewritten in transit to inject ``"tools": []``
    would still verify on the owner instance and re-mark ``tools`` as
    explicitly set (issue #1184). Uses a distinct protocol domain so it can
    never be confused with the primary signature, and reuses the same
    canonical structured encoding (covering the full authenticated context,
    including the unanchored / signature-version domain) so the binding also
    carries #1169's isolation guarantees. Always authenticates ``client_ip``.
    """
    body_digest = _bridge_forward_body_digest(payload.model_dump_for_forwarding())
    signing_payload = _structured_bridge_signing_payload(
        body_digest=body_digest,
        context=context,
        include_client_ip=True,
        signature_version=signature_version,
        protocol="codex-lb-http-bridge-forward-tools-bound",
    )
    return _sign_bridge_payload(signing_payload)


def _bridge_forward_body_digest(payload_dump: JsonObject) -> str:
    payload_json = json.dumps(payload_dump, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload_json.encode("utf-8")).hexdigest()


def _with_bridge_turn_state_provenance(
    forwarded: dict[str, str],
    *,
    context: HTTPBridgeForwardContext,
    authenticated_body_signature: str,
) -> dict[str, str]:
    """Bind synthesized-state privilege to the emitted tools-bound body proof."""

    if not context.downstream_turn_state_synthesized:
        return forwarded
    forwarded[HTTP_BRIDGE_TURN_STATE_SYNTHESIZED_HEADER] = "1"
    forwarded[HTTP_BRIDGE_TURN_STATE_PROVENANCE_SIGNATURE_HEADER] = _bridge_forward_turn_state_provenance_signature(
        context=context,
        authenticated_body_signature=authenticated_body_signature,
    )
    return forwarded


def _authenticated_bridge_forward_result(
    *,
    headers: Mapping[str, str],
    context: HTTPBridgeForwardContext,
    authenticated_body_signature: str | None,
) -> tuple[HTTPBridgeForwardedRequest | None, ProxyResponseError | None]:
    """Grant synthesized-state privilege only for the validated body proof.

    ``authenticated_body_signature`` is the tools-bound signature this receiver
    already verified for this exact body, or ``None`` when no body proof
    validated; a synthesized marker without one fails closed.
    """

    if context.downstream_turn_state_synthesized:
        provenance_signature = _optional_header(headers.get(HTTP_BRIDGE_TURN_STATE_PROVENANCE_SIGNATURE_HEADER))
        provenance_valid = (
            provenance_signature is not None
            and authenticated_body_signature is not None
            and hmac.compare_digest(
                provenance_signature,
                _bridge_forward_turn_state_provenance_signature(
                    context=context,
                    authenticated_body_signature=authenticated_body_signature,
                ),
            )
        )
        if not provenance_valid:
            return None, _invalid_bridge_forward_signature_error()
    return HTTPBridgeForwardedRequest(
        context=context, authenticated_body=authenticated_body_signature is not None
    ), None


def _bridge_forward_turn_state_provenance_signature(
    *,
    context: HTTPBridgeForwardContext,
    authenticated_body_signature: str,
) -> str:
    """Bind generated-state privilege to body-proof bytes that already validate."""

    signing_payload = json.dumps(
        {
            "downstream_turn_state_synthesized": context.downstream_turn_state_synthesized,
            "protocol": "codex-lb-http-bridge-turn-state-provenance-v1",
            "tools_bound_signature": authenticated_body_signature,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    return _sign_bridge_payload(signing_payload)


def _structured_bridge_signing_payload(
    *,
    body_digest: str,
    context: HTTPBridgeForwardContext,
    include_client_ip: bool,
    signature_version: str | None,
    protocol: str,
) -> str:
    # Canonical structured encoding: object boundaries make field re-packing
    # impossible, the client-IP mode is itself authenticated, and ``protocol``
    # domain-separates the primary and tamper-proofing signatures.
    signing_object: dict[str, object] = {
        "body_digest": body_digest,
        "client_ip": context.client_ip if include_client_ip else None,
        "client_ip_present": context.client_ip is not None,
        "codex_session_affinity": context.codex_session_affinity,
        "downstream_turn_state": context.downstream_turn_state,
        "file_owner_account_id": context.file_owner_account_id,
        "include_client_ip": include_client_ip,
        "origin_instance": context.origin_instance,
        "original_affinity_key": context.original_affinity_key,
        "original_affinity_kind": context.original_affinity_kind,
        "original_request_unanchored": context.original_request_unanchored,
        "protocol": protocol,
        "reservation": (
            {
                "id": context.reservation.reservation_id,
                "key_id": context.reservation.key_id,
                "model": context.reservation.model,
            }
            if context.reservation is not None
            else None
        ),
        "signature_version": signature_version,
        "target_instance": context.target_instance,
    }
    if context.hoisted_instruction_positions:
        signing_object["hoisted_instruction_positions"] = list(context.hoisted_instruction_positions)
    return json.dumps(
        signing_object,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )


def _sign_bridge_payload(signing_payload: str) -> str:
    secret = get_or_create_key(get_settings().encryption_key_file)
    return hmac.new(secret, signing_payload.encode("utf-8"), hashlib.sha256).hexdigest()


async def _iter_sse_event_blocks(
    response: aiohttp.ClientResponse,
    *,
    request_started_at: float,
    proxy_request_budget_seconds: float,
    stream_idle_timeout_seconds: float,
    scheduler: Scheduler,
    clock: Clock,
) -> AsyncIterator[str]:
    buffer = bytearray()
    scanned = 0
    swallow_lf = False
    chunks = response.content.iter_chunked(65536)
    while True:
        receive_timeout = _owner_forward_receive_timeout(
            request_started_at=request_started_at,
            proxy_request_budget_seconds=proxy_request_budget_seconds,
            stream_idle_timeout_seconds=stream_idle_timeout_seconds,
            now=clock.monotonic(),
        )
        try:
            chunk = await scheduler.wait_for(chunks.__anext__(), timeout=receive_timeout.timeout_seconds)
        except StopAsyncIteration:
            break
        except asyncio.TimeoutError as exc:
            raise _OwnerForwardStreamTimeoutError(
                error_code=receive_timeout.error_code,
                error_message=receive_timeout.error_message,
            ) from exc
        if not chunk:
            continue
        buffer.extend(chunk)
        if swallow_lf:
            swallow_lf = False
            if buffer[0] == 0x0A:
                # The prior chunk's trailing CR already dispatched the event.
                del buffer[0]
        while True:
            separator = _find_sse_separator(buffer, max(0, scanned - _SSE_SEPARATOR_OVERLAP))
            if separator is None:
                scanned = len(buffer)
                break
            index, separator_len = separator
            event_end = index + separator_len
            raw_block = bytes(buffer[:event_end])
            del buffer[:event_end]
            swallow_lf = raw_block.endswith(b"\r") and not buffer
            scanned = 0
            if raw_block.strip():
                yield raw_block.decode("utf-8", errors="replace")
    if buffer.strip():
        yield buffer.decode("utf-8", errors="replace")


def _owner_forward_receive_timeout(
    *,
    request_started_at: float,
    proxy_request_budget_seconds: float,
    stream_idle_timeout_seconds: float,
    now: float,
) -> _OwnerForwardReceiveTimeout:
    idle_timeout_seconds = max(0.001, stream_idle_timeout_seconds)
    remaining_budget = max(0.0, request_started_at + proxy_request_budget_seconds - now)
    idle_timeout_matches_request_budget = idle_timeout_seconds == max(0.001, proxy_request_budget_seconds)
    if remaining_budget <= 0 and idle_timeout_matches_request_budget:
        return _OwnerForwardReceiveTimeout(
            timeout_seconds=0.0,
            error_code="stream_idle_timeout",
            error_message="Upstream stream idle timeout",
        )
    if idle_timeout_matches_request_budget and remaining_budget >= idle_timeout_seconds:
        return _OwnerForwardReceiveTimeout(
            timeout_seconds=remaining_budget,
            error_code="stream_idle_timeout",
            error_message="Upstream stream idle timeout",
        )
    if remaining_budget <= 0:
        return _OwnerForwardReceiveTimeout(
            timeout_seconds=0.0,
            error_code="upstream_request_timeout",
            error_message="Proxy request budget exhausted",
        )
    if idle_timeout_seconds <= remaining_budget:
        return _OwnerForwardReceiveTimeout(
            timeout_seconds=idle_timeout_seconds,
            error_code="stream_idle_timeout",
            error_message="Upstream stream idle timeout",
        )
    return _OwnerForwardReceiveTimeout(
        timeout_seconds=remaining_budget,
        error_code="upstream_request_timeout",
        error_message="Proxy request budget exhausted",
    )


def _owner_forward_error_payload(*, status_code: int, payload_text: str) -> OpenAIErrorEnvelope:
    try:
        payload = json.loads(payload_text)
    except json.JSONDecodeError:
        payload = None
    if is_json_mapping(payload) and is_json_mapping(payload.get("error")):
        return cast(OpenAIErrorEnvelope, payload)
    return openai_error(
        "bridge_owner_forward_failed",
        payload_text or f"HTTP bridge owner request failed with status {status_code}",
        error_type="server_error",
    )
