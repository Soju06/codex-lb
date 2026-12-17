from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import hashlib
import importlib
import io
import ipaddress
import json
import logging
import os
import re
import socket
import struct
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import (
    Any,
    AsyncContextManager,
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Final,
    Mapping,
    Protocol,
    Sequence,
    TypeAlias,
    cast,
)
from urllib.parse import ParseResult, urlparse, urlunparse

import aiohttp
from aiohttp import hdrs
from aiohttp.client_ws import DEFAULT_WS_CLIENT_TIMEOUT, WebSocketDataQueue
from aiohttp.http_websocket import WS_KEY, WebSocketReader, WebSocketWriter
from multidict import CIMultiDict

from app.core.clients.codex import (
    CodexClient,
    CodexTransportError,
    codex_transport_error_message,
    create_codex_session,
    release_codex_response,
    require_route_or_direct_egress_opt_in,
)
from app.core.clients.codex_version import get_codex_version_cache
from app.core.clients.http import acquire_http_client, lease_http_session
from app.core.clients.native_egress import (
    NativeEgressClient,
    NativeEgressError,
    NativeEgressProtocolError,
    NativeEgressRequest,
    NativeEgressResponse,
    NativeEgressTransportError,
    NativeEgressUnavailable,
    NativeResponsesEvent,
    NativeSseOptions,
    discover_native_egress_client,
)
from app.core.clients.stream_errors import StreamEventTooLargeError, StreamIdleTimeoutError
from app.core.clients.thread_cache_identity import (
    ThreadCacheIdentity,
    apply_thread_cache_identity,
    scope_session_headers,
)
from app.core.config.dashboard_overrides import with_dashboard_overrides
from app.core.config.settings import Settings, get_settings
from app.core.conversation_archive import archive_json, archive_text
from app.core.errors import (
    OpenAIErrorDetail,
    OpenAIErrorEnvelope,
    ResponseFailedEvent,
    is_upstream_usage_limit_message,
    openai_error,
    response_failed_event,
    synthetic_stream_failure_event,
    synthetic_transport_failure_event,
)
from app.core.openai.exceptions import ClientPayloadError
from app.core.openai.model_registry import get_model_registry
from app.core.openai.models import CompactResponsePayload, OpenAIError, normalize_compaction_item_id
from app.core.openai.parsing import (
    classify_event_type,
    parse_compact_response_payload,
    parse_error_payload,
)
from app.core.openai.requests import (
    ResponsesCompactRequest,
    ResponsesRequest,
    hosted_computer_screenshot_count,
    hosted_computer_screenshot_note,
    validate_compact_input_wire_budget,
)
from app.core.resilience.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerOpenError,
    _is_server_error,
    get_circuit_breaker_for_account,
)
from app.core.resilience.network_recovery import (
    PROCESS_NETWORK_UNAVAILABLE_CODE,
    is_pre_dispatch_connection_failure,
    is_process_network_failure,
    is_proxy_endpoint_failure,
    process_network_error_code,
)
from app.core.resilience.overload import (
    LOCAL_OVERLOAD_RETRY_AFTER_SECONDS,
    local_overload_error,
)
from app.core.resilience.toggles import current_resilience_toggles
from app.core.types import JsonObject, JsonValue
from app.core.upstream_proxy import ResolvedUpstreamRoute
from app.core.usage.live_hub import publish_live_usage
from app.core.usage.live_snapshots import EVENT_MARKER, parse_rate_limit_event_text, parse_rate_limit_headers
from app.core.utils.json_guards import is_json_mapping
from app.core.utils.proxy_env import resolve_http_proxy_from_env
from app.core.utils.request_id import get_request_id
from app.core.utils.shared_future import _await_cleanup_deferring_cancellation, _await_task_deferring_cancellation
from app.core.utils.sse import (
    ParsedSseBlock,
    extract_sse_event_type,
    format_local_sse_event,
    format_sse_event,
    parse_sse_data_json,
    sse_event_type_from_block,
)

CODEX_INSTALLATION_ID_HEADER = "x-codex-installation-id"
CODEX_TURN_METADATA_HEADER = "x-codex-turn-metadata"
CODEX_ROUTING_HINT_HEADER = "x-codex-routing-hint"
CODEX_LB_REQUIRED_CAPABILITY_HEADER = "x-codex-lb-required-capability"
CODEX_RESPONSES_LITE_HEADER = "x-openai-internal-codex-responses-lite"
CODEX_RESPONSES_LITE_WEBSOCKET_METADATA_KEY = "ws_request_header_x_openai_internal_codex_responses_lite"


class CodexWireTransport(Enum):
    RESPONSES_HTTP = "responses_http"
    RESPONSES_WEBSOCKET = "responses_websocket"


class CodexWirePhase(Enum):
    INITIAL = "initial"


@dataclass(frozen=True)
class CodexWireProfile:
    """Observed first-party Codex wire shape for one transport and phase."""

    observed_client_version: str
    transport: CodexWireTransport
    phase: CodexWirePhase
    standalone_installation_id_header: bool
    synthesized_turn_state_header: bool


CODEX_0150_RESPONSES_HTTP_WIRE_PROFILE: Final = CodexWireProfile(
    observed_client_version="0.150.1",
    transport=CodexWireTransport.RESPONSES_HTTP,
    phase=CodexWirePhase.INITIAL,
    standalone_installation_id_header=False,
    synthesized_turn_state_header=False,
)
CODEX_0150_RESPONSES_WEBSOCKET_WIRE_PROFILE: Final = CodexWireProfile(
    observed_client_version="0.150.1",
    transport=CodexWireTransport.RESPONSES_WEBSOCKET,
    phase=CodexWirePhase.INITIAL,
    standalone_installation_id_header=False,
    synthesized_turn_state_header=False,
)

IGNORE_INBOUND_HEADERS = {
    "authorization",
    "chatgpt-account-id",
    "content-length",
    "host",
    "forwarded",
    "x-real-ip",
    CODEX_INSTALLATION_ID_HEADER,
    CODEX_ROUTING_HINT_HEADER,
    CODEX_LB_REQUIRED_CAPABILITY_HEADER,
    "true-client-ip",
}
INTERNAL_OPENAI_UPSTREAM_HEADERS = frozenset(
    {
        CODEX_RESPONSES_LITE_HEADER,
    }
)

_ERROR_TYPE_CODE_MAP = {
    "rate_limit_exceeded": "rate_limit_exceeded",
    "usage_not_included": "usage_not_included",
    "insufficient_quota": "insufficient_quota",
    "quota_exceeded": "quota_exceeded",
}

_SSE_EVENT_TYPE_ALIASES = {
    "response.text.delta": "response.output_text.delta",
    "response.audio.delta": "response.output_audio.delta",
    "response.audio_transcript.delta": "response.output_audio_transcript.delta",
}
# Bare (unquoted) alias names gate the block-level alias normalizer: they
# match both the JSON `"type":"<alias>"` in a data line and a stale
# `event: <alias>` framing line. False positives (an alias name inside delta
# text) just take the full-parse path.
_SSE_EVENT_TYPE_ALIAS_MARKERS = tuple(_SSE_EVENT_TYPE_ALIASES)
_SSE_LINE_BOUNDARY_RE = re.compile(r"\r\n|\r|\n")
_RESPONSE_STREAM_TERMINAL_EVENT_TYPES = frozenset(
    {
        "response.completed",
        "response.failed",
        "response.incomplete",
    }
)


def _is_response_stream_terminal_event_type(event_type: str, *, enforce_openai_sdk_contract: bool) -> bool:
    if event_type in _RESPONSE_STREAM_TERMINAL_EVENT_TYPES:
        return True
    return event_type == "error" and not enforce_openai_sdk_contract


# 16 KiB reads: 1 KiB reads made a multi-MB SSE event cost thousands of
# iterations, and each iteration's separator rescan froze the event loop
# (see the scan cursor in _iter_sse_events).
_SSE_READ_CHUNK_SIZE = 16 * 1024
# Longest separator is 4 bytes; a separator can straddle a chunk boundary by
# at most 3 bytes, so rescans back up this far into already-scanned bytes.
_SSE_SEPARATOR_OVERLAP = 3
_IMAGE_INLINE_MAX_BYTES = 8 * 1024 * 1024
_IMAGE_INLINE_CHUNK_SIZE = 64 * 1024
_IMAGE_INLINE_TIMEOUT_SECONDS = 8.0
# Applies to both upstream SSE event buffering and upstream websocket message
# frames (fixed; issue #1340 / PRINCIPLES.md P2). Aligned with the common 16 MiB
# websocket ceiling so large built-in tool payloads (for example image_generation
# outputs) do not fail locally with a 1009 before upstream completion.
MAX_SSE_EVENT_BYTES: Final[int] = 16 * 1024 * 1024
_WEBSOCKET_TRANSPORT_HEADROOM_BYTES: Final[int] = 2 * 1024 * 1024
# Serialized ``response.create`` budget for the upstream websocket: one MiB
# under the 16 MiB frame ceiling so the envelope never trips the frame limit.
UPSTREAM_RESPONSE_CREATE_MAX_BYTES: Final[int] = MAX_SSE_EVENT_BYTES - 1 * 1024 * 1024
_BLOCKED_LITERAL_HOSTS = {"localhost", "localhost.localdomain"}
_UPSTREAM_RESPONSE_CREATE_MAX_BYTES = UPSTREAM_RESPONSE_CREATE_MAX_BYTES
_UPSTREAM_RESPONSE_CREATE_WARN_BYTES = int(_UPSTREAM_RESPONSE_CREATE_MAX_BYTES * 0.8)
# Aggregate cap on serialized ``response.create`` bytes held in flight across
# concurrent upstream websocket streams (issue #2688). The per-request cap
# above bounds one request at 15 MiB, but with ``backpressure`` off the proxy
# admits any number of them, so memory still grows as request size x
# concurrent requests x retries. Four max-size requests (60 MiB) leaves room
# for the transient copies one prepare makes while keeping one
# screenshot-heavy client from OOM-killing the proxy.
RESPONSE_CREATE_IN_FLIGHT_MAX_BYTES: Final[int] = 4 * UPSTREAM_RESPONSE_CREATE_MAX_BYTES
RESPONSE_CREATE_IN_FLIGHT_BUDGET_CODE = "response_create_bytes_budget_exceeded"


class _ResponseCreateInFlightBudget:
    """Process-wide ledger of serialized ``response.create`` bytes in flight.

    Methods are synchronous and contain no awaits, so check-and-update is
    atomic on the event loop without a lock. A lease is held from before the
    payload copies are made until the upstream stream ends, so the aggregate
    stays bounded even while many large requests overlap.
    """

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._in_flight_bytes = 0

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def in_flight_bytes(self) -> int:
        return self._in_flight_bytes

    def try_acquire(self, nbytes: int) -> bool:
        if nbytes < 0:
            raise ValueError("nbytes must be non-negative")
        if self._in_flight_bytes + nbytes > self._max_bytes:
            return False
        self._in_flight_bytes += nbytes
        return True

    def adjust(self, old_bytes: int, new_bytes: int) -> bool:
        """Move a held reservation from ``old_bytes`` to ``new_bytes``.

        Shrinking always succeeds; growing fails (without changing the held
        amount) when the growth would exceed the budget.
        """
        if new_bytes <= old_bytes:
            self._in_flight_bytes -= old_bytes - new_bytes
            return True
        return self.try_acquire(new_bytes - old_bytes)

    def release(self, nbytes: int) -> None:
        self._in_flight_bytes = max(0, self._in_flight_bytes - nbytes)


_RESPONSE_CREATE_IN_FLIGHT_BUDGET = _ResponseCreateInFlightBudget(RESPONSE_CREATE_IN_FLIGHT_MAX_BYTES)


class _ResponseCreateInFlightLease:
    """Holds ``nbytes`` of the in-flight budget until released.

    Mirrors ``AdmissionLease``: release is idempotent, and a lease dropped
    without release frees its bytes (with a warning) instead of leaking the
    budget for the life of the process.
    """

    __slots__ = ("_bytes", "_released")

    def __init__(self, nbytes: int) -> None:
        self._bytes = nbytes
        self._released = False

    @property
    def held_bytes(self) -> int:
        return self._bytes

    def adjust(self, nbytes: int) -> bool:
        if self._released:
            return False
        if _RESPONSE_CREATE_IN_FLIGHT_BUDGET.adjust(self._bytes, nbytes):
            self._bytes = nbytes
            return True
        return False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        _RESPONSE_CREATE_IN_FLIGHT_BUDGET.release(self._bytes)

    def __del__(self) -> None:
        if self._released:
            return
        self._released = True
        _RESPONSE_CREATE_IN_FLIGHT_BUDGET.release(self._bytes)
        logger.warning(
            "ResponseCreateInFlightLease was garbage-collected without release() — "
            "this indicates a bug in the caller request_id=%s held_bytes=%s",
            get_request_id(),
            self._bytes,
        )


# Runs of characters ``json.dumps(..., ensure_ascii=True)`` emits verbatim
# (1 byte each): printable ASCII except the two characters that must be
# escaped (``"`` and ``\\``). Scanning them with the C regex engine keeps
# the estimator allocation-free without a per-character Python loop over
# large ASCII payloads.
_JSON_SAFE_ASCII_RUN = re.compile(r"[\x20-\x21\x23-\x5b\x5d-\x7e]+")


def _estimate_json_escaped_char_bytes(char: str) -> int:
    """Escaped byte length of one character under ``ensure_ascii=True``."""
    code = ord(char)
    if code == 0x22 or code == 0x5C:  # " \
        return 2
    if code in (0x08, 0x09, 0x0A, 0x0C, 0x0D):  # \b \t \n \f \r
        return 2
    if 0x20 <= code <= 0x7E:
        return 1
    if code <= 0xFFFF:
        return 6
    return 12


def _estimate_json_string_bytes(value: str) -> int:
    """Escaped byte length of ``value`` under ``json.dumps(..., ensure_ascii=True)``.

    Counts what the encoder emits per character, without building the
    string: printable ASCII passes through (1 byte); ``"``, ``\\`` and the
    short escapes (``\\b \\t \\n \\f \\r``) take 2 bytes; every other
    character outside the printable-ASCII range becomes ``\\uXXXX``
    (6 bytes), except astral characters, which become a 12-byte surrogate
    pair. A flat per-character bound would over-reserve ordinary ASCII
    image payloads ~12x, so the count follows the actual escaping rules.

    Ordinary ASCII runs are scanned with the C regex engine instead of a
    per-character Python loop: a 13 MiB base64 image passes through this
    estimator twice per request (transport selection, then admission), and
    the loop held the event loop for ~3 s per pass. Only the characters
    between the safe runs still go through the per-character count.
    Unsafe spans are traversed by index, never sliced, so a large
    non-ASCII prefix is never copied into a second string before
    admission decides the request.
    """
    total = 0
    cursor = 0
    for match in _JSON_SAFE_ASCII_RUN.finditer(value):
        total += match.end() - match.start()
        for i in range(cursor, match.start()):
            total += _estimate_json_escaped_char_bytes(value[i])
        cursor = match.end()
    for i in range(cursor, len(value)):
        total += _estimate_json_escaped_char_bytes(value[i])
    return total


def _estimate_response_create_bytes(payload: JsonValue) -> int:
    """Estimate serialized JSON bytes without building the string.

    Exact for JSON-shaped payloads: string values and dict keys count the
    bytes ``json.dumps(..., ensure_ascii=True)`` produces, including
    escaping of non-ASCII characters, quotes, backslashes, control
    characters, and DEL. Transport selection
    (``_stream_responses_with_session``) relies on this exactness when it
    sizes the websocket payload instead of serializing it, and the exact
    size measured by ``_prepare_websocket_response_create_payload`` still
    corrects the reservation right after.
    """
    if isinstance(payload, str):
        return _estimate_json_string_bytes(payload) + 2  # surrounding quotes
    if isinstance(payload, Mapping):
        total = 2  # braces
        for key, value in payload.items():
            if isinstance(key, str):
                key_bytes = _estimate_json_string_bytes(key) + 2  # surrounding quotes
            else:  # json quotes non-string keys after rendering the scalar
                key_bytes = len(json.dumps(key, ensure_ascii=True)) + 2
            total += key_bytes + 1 + _estimate_response_create_bytes(value)  # colon
        if payload:
            total += len(payload) - 1  # commas between members
        return total
    if isinstance(payload, (list, tuple)):
        total = 2  # brackets
        for value in payload:
            total += _estimate_response_create_bytes(value)
        if payload:
            total += len(payload) - 1  # commas between items
        return total
    if payload is None:
        return 4
    if payload is True:
        return 4
    if payload is False:
        return 5
    if isinstance(payload, (int, float)):
        # json renders each number on its own (Infinity/NaN included), so
        # measure it the same way instead of str(), which differs for those.
        return len(json.dumps(payload))
    return len(str(payload))


def _acquire_response_create_in_flight_bytes(estimated_bytes: int) -> _ResponseCreateInFlightLease:
    if _RESPONSE_CREATE_IN_FLIGHT_BUDGET.try_acquire(estimated_bytes):
        return _ResponseCreateInFlightLease(estimated_bytes)
    raise _response_create_in_flight_budget_error(estimated_bytes)


def _response_create_in_flight_budget_error(requested_bytes: int) -> ProxyResponseError:
    budget = _RESPONSE_CREATE_IN_FLIGHT_BUDGET
    if requested_bytes > budget.max_bytes:
        # A retry of the same request cannot succeed: the budget is
        # evaluated on the unslimmed estimate, so tell the client to shrink
        # the request instead of retrying it unchanged.
        guidance = (
            " This single request exceeds the total in-flight budget; reduce the "
            "request (compact the thread or drop historical images) instead of "
            "retrying it unchanged."
        )
    else:
        guidance = " Retry later or reduce concurrent large requests."
    message = (
        "codex-lb is temporarily overloaded: too many response.create bytes in flight "
        f"(request ~{requested_bytes} bytes, {budget.in_flight_bytes} bytes in flight, "
        f"limit {budget.max_bytes} bytes).{guidance}"
    )
    logger.warning(
        "proxy_admission_rejected request_id=%s stage=response_create_bytes_budget status=429 "
        "requested_bytes=%s in_flight_bytes=%s limit_bytes=%s",
        get_request_id(),
        requested_bytes,
        budget.in_flight_bytes,
        budget.max_bytes,
    )
    return ProxyResponseError(
        429,
        local_overload_error(message, code=RESPONSE_CREATE_IN_FLIGHT_BUDGET_CODE),
        failure_phase="validation",
        failure_detail="response_create_in_flight_bytes_budget",
        retry_after_seconds=int(LOCAL_OVERLOAD_RETRY_AFTER_SECONDS),
        local_pre_dispatch_refusal=True,
    )


_RESPONSE_CREATE_TOOL_OUTPUT_OMISSION_NOTICE = (
    "[codex-lb omitted historical tool output ({bytes} bytes) to fit upstream websocket budget]"
)
_RESPONSE_CREATE_IMAGE_OMISSION_NOTICE = "[codex-lb omitted historical inline image to fit upstream websocket budget]"
_RESPONSE_CREATE_AUDIO_OMISSION_NOTICE = "[codex-lb omitted historical inline audio to fit upstream websocket budget]"
_RESPONSE_CREATE_FILE_OMISSION_NOTICE = "[codex-lb omitted historical inline file to fit upstream websocket budget]"
_SLIMMABLE_TOOL_CALL_OUTPUT_ITEM_TYPES = frozenset(
    {"function_call_output", "custom_tool_call_output", "apply_patch_call_output"}
)
_AGENT_CONTROL_TOOL_NAMESPACES = frozenset({"collaboration", "multi_agent_v1"})
_AGENT_CONTROL_OUTPUT_TYPE_BY_CALL_TYPE = {
    "function_call": "function_call_output",
    "custom_tool_call": "custom_tool_call_output",
}
_AGENT_CONTROL_OUTPUT_ITEM_TYPES = frozenset(_AGENT_CONTROL_OUTPUT_TYPE_BY_CALL_TYPE.values())
_UPSTREAM_TRACE_HEADER_ALLOWLIST = frozenset(
    {
        "accept",
        "chatgpt-account-id",
        "content-type",
        "request-id",
        "session-id",
        "session_id",
        "thread-id",
        "user-agent",
        "x-codex-conversation-id",
        "x-codex-session-id",
        "x-openai-client-arch",
        "x-openai-client-id",
        "x-openai-client-os",
        "x-openai-client-user-agent",
        "x-openai-client-version",
        "x-request-id",
    }
)
_NATIVE_CODEX_ORIGINATORS = frozenset(
    {
        "Codex Desktop",
        "ccodex-internal",
        "codex_atlas",
        "codex_chatgpt_desktop",
        "codex_cli_rs",
        "codex_exec",
        "codex_sdk_ts",
        "codex_vscode",
    }
)
_NATIVE_CODEX_STREAM_HEADER_KEYS = frozenset(
    {
        "x-codex-turn-state",
        "x-codex-turn-metadata",
        "x-codex-beta-features",
    }
)
_HOP_BY_HOP_HEADER_NAMES = frozenset(
    {
        "accept",
        "connection",
        "content-type",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
# ``Accept`` and ``Content-Type`` are included above because the WebSocket
# handshake policy rejects them. They are end-to-end HTTP fields, so filter
# caller supplied copies while the builder regenerates their canonical values.
_HTTP_HOP_BY_HOP_HEADER_NAMES = _HOP_BY_HOP_HEADER_NAMES - frozenset({"accept", "content-type"})
_AUTO_WEBSOCKET_HANDSHAKE_FALLBACK_STATUSES = frozenset({426})
_WEBSOCKET_RESPONSE_CREATE_EXCLUDED_FIELDS = frozenset({"background", "stream"})
_WEBSOCKET_HANDSHAKE_ERROR_HINTS = (
    ("account_deactivated", "account has been deactivated"),
    ("usage_not_included", "usage not included"),
    ("insufficient_quota", "insufficient quota"),
    ("quota_exceeded", "quota exceeded"),
)
# The generic throttling substring, kept out of the table above so the
# account-scoped usage limit -- read by ``is_upstream_usage_limit_message``, so
# the handshake and the failure classifier agree on what upstream said -- is
# tried first. It is the weaker reading of a sentence that carries both.
_WEBSOCKET_RATE_LIMIT_HINT = "rate limit"

_EDGE_CHALLENGE_BODY_MARKERS = (
    "cf-chl-",
    "challenge-platform",
    "enable javascript and cookies",
    "just a moment",
)

logger = logging.getLogger(__name__)
_STREAM_CONNECT_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "stream_connect_timeout_override",
    default=None,
)
_STREAM_IDLE_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "stream_idle_timeout_override",
    default=None,
)
_STREAM_TOTAL_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "stream_total_timeout_override",
    default=None,
)
_COMPACT_CONNECT_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "compact_connect_timeout_override",
    default=None,
)
_COMPACT_TOTAL_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "compact_total_timeout_override",
    default=None,
)
_TRANSCRIBE_CONNECT_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "transcribe_connect_timeout_override",
    default=None,
)
_TRANSCRIBE_TOTAL_TIMEOUT_OVERRIDE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "transcribe_total_timeout_override",
    default=None,
)


@dataclass(slots=True)
class UpstreamProxyRouteTrace:
    mode: str | None = None
    pool_id: str | None = None
    endpoint_id: str | None = None
    fallback_used: bool | None = None
    http_status: int | None = None

    def record(self, *, route: ResolvedUpstreamRoute, fallback_used: bool) -> None:
        self.mode = route.mode
        self.pool_id = route.pool_id
        self.endpoint_id = route.endpoint_id
        self.fallback_used = fallback_used

    def record_direct(self) -> None:
        self.mode = "direct"
        self.pool_id = None
        self.endpoint_id = None
        self.fallback_used = None


def _record_transport_error_route(
    route_trace: UpstreamProxyRouteTrace | None,
    exc: CodexTransportError,
) -> None:
    if route_trace is not None and exc.route is not None:
        route_trace.record(route=exc.route, fallback_used=bool(exc.fallback_used))


def _codex_route_transport_error_message(
    *,
    route: ResolvedUpstreamRoute | None,
    route_trace: UpstreamProxyRouteTrace | None,
    operation: str,
    exc: Exception,
) -> str:
    if route is None:
        return str(exc) or "Request to upstream failed"
    endpoint_id = route_trace.endpoint_id if route_trace is not None and route_trace.endpoint_id else route.endpoint_id
    return codex_transport_error_message(operation, endpoint_id, exc)


def _account_circuit_breaker(account_id: str | None, settings: Settings) -> CircuitBreaker | None:
    """Return the account's breaker when the dashboard toggle is on, else ``None``.

    C2-3 resilience toggles: breakers are constructed unconditionally; *use* is
    gated per request by ``circuit_breaker_enabled`` from the dashboard
    snapshot the request path bound (``settings`` is only the env fallback for
    an unbound task).
    """
    if not account_id or not current_resilience_toggles(startup_settings=settings).circuit_breaker_enabled:
        return None
    return get_circuit_breaker_for_account(account_id)


@asynccontextmanager
async def _service_circuit_breaker_context(
    cm: AsyncContextManager[aiohttp.ClientResponse],
    *,
    settings: Settings | None = None,
    account_id: str | None = None,
    deadline: asyncio.Timeout | None = None,
) -> AsyncGenerator[aiohttp.ClientResponse]:
    """Wrap an async context manager with circuit breaker protection.

    ``deadline`` is an enclosing ``asyncio.timeout`` scope. It cancels this
    block before it converts to ``TimeoutError``, so an expired scope is
    recorded here as a timeout; any other cancellation stays neutral.
    """
    effective_settings = settings or get_settings()
    cb = _account_circuit_breaker(account_id, effective_settings)
    is_probe = False
    if cb is not None:
        try:
            is_probe = await cb.pre_call_check()
        except BaseException:
            close = getattr(cm, "close", None)
            if callable(close):
                close()
            raise
    resp_ref: aiohttp.ClientResponse | None = None
    try:
        async with cm as resp:
            resp_ref = resp
            yield resp
        if cb is not None:
            if hasattr(resp, "status") and resp.status >= 500:
                await cb._record_failure(Exception(f"HTTP {resp.status}"))
            else:
                await cb._record_success()
    except CircuitBreakerOpenError:
        raise
    except asyncio.CancelledError:
        if cb is not None and deadline is not None and deadline.expired():
            await _record_account_circuit_breaker_failure(cb, asyncio.TimeoutError("Request to upstream timed out"))
        raise
    except Exception as e:
        if cb is not None:
            if (
                resp_ref is not None
                and hasattr(resp_ref, "status")
                and resp_ref.status < 500
                and not _is_server_error(e)
            ):
                await cb._record_success()
            else:
                await _record_account_circuit_breaker_failure(cb, e)
        raise
    finally:
        if is_probe and cb is not None:
            await cb.release_half_open_probe()


def _is_process_network_transport_error(exc: BaseException) -> bool:
    # A permanent lookup failure for the configured proxy hostname identifies
    # that endpoint, not a host-wide outage; transient proxy DNS remains neutral.
    return is_process_network_failure(
        exc,
        include_permanent_dns=not is_proxy_endpoint_failure(exc),
    ) or (isinstance(exc, CodexTransportError) and exc.error_code == PROCESS_NETWORK_UNAVAILABLE_CODE)


async def _record_account_circuit_breaker_failure(circuit_breaker: CircuitBreaker, exc: Exception) -> bool:
    """Record endpoint/account failures while keeping host-network loss neutral."""

    if _is_process_network_transport_error(exc):
        return False
    await circuit_breaker._record_failure(exc)
    return True


_HELD_HALF_OPEN_PROBE_FLAG = "_codex_lb_half_open_probe_held"
_HELD_HALF_OPEN_PROBE_BREAKER = "_codex_lb_half_open_probe_breaker"


def _bind_half_open_probe(
    websocket: aiohttp.ClientWebSocketResponse,
    circuit_breaker: "CircuitBreaker",
) -> None:
    setattr(websocket, _HELD_HALF_OPEN_PROBE_FLAG, True)
    setattr(websocket, _HELD_HALF_OPEN_PROBE_BREAKER, circuit_breaker)


async def _release_bound_half_open_probe(websocket: aiohttp.ClientWebSocketResponse | None) -> None:
    if websocket is None or not getattr(websocket, _HELD_HALF_OPEN_PROBE_FLAG, False):
        return
    circuit_breaker = cast("CircuitBreaker | None", getattr(websocket, _HELD_HALF_OPEN_PROBE_BREAKER, None))
    setattr(websocket, _HELD_HALF_OPEN_PROBE_FLAG, False)
    setattr(websocket, _HELD_HALF_OPEN_PROBE_BREAKER, None)
    if circuit_breaker is not None:
        await circuit_breaker.release_half_open_probe()


class ErrorResponseProtocol(Protocol):
    status: int
    reason: str | None

    async def json(self, *, content_type: str | None = None) -> JsonValue: ...

    async def text(self, *, encoding: str | None = None, errors: str = "strict") -> str: ...


ErrorResponse: TypeAlias = aiohttp.ClientResponse | ErrorResponseProtocol


class SSEContentProtocol(Protocol):
    def iter_chunked(self, size: int) -> "SSEChunkIteratorProtocol": ...


class SSEChunkIteratorProtocol(Protocol):
    def __aiter__(self) -> "SSEChunkIteratorProtocol": ...

    def __anext__(self) -> Awaitable[bytes]: ...


class SSEResponseProtocol(Protocol):
    content: SSEContentProtocol


SSEResponse: TypeAlias = aiohttp.ClientResponse | SSEResponseProtocol


class _CodexSSEContent:
    def __init__(self, response: Any) -> None:
        content = getattr(response, "content", None)
        if isinstance(content, bytes | bytearray):
            self._body: bytes | None = bytes(content)
        elif isinstance(content, str):
            # Duck-typed upstream responses may expose a decoded string body
            # (mirrors _codex_response_body); str has no iter_chunked.
            self._body = content.encode()
        else:
            self._body = None
        self._content = content

    def iter_chunked(self, size: int) -> "SSEChunkIteratorProtocol":
        if self._body is not None:
            return cast(SSEChunkIteratorProtocol, _BytesSSEChunkIterator(bytes(self._body), size))
        if self._content is None:
            raise TypeError("SSE response content is missing")
        return cast(SSEChunkIteratorProtocol, self._content.iter_chunked(size))


class _BytesSSEChunkIterator:
    def __init__(self, body: bytes, size: int) -> None:
        self._body = body
        self._size = max(1, size)
        self._offset = 0

    def __aiter__(self) -> "_BytesSSEChunkIterator":
        return self

    async def __anext__(self) -> bytes:
        if self._offset >= len(self._body):
            raise StopAsyncIteration
        end = min(len(self._body), self._offset + self._size)
        chunk = self._body[self._offset : end]
        self._offset = end
        return chunk


class _CodexSSEResponse:
    reason: str | None = None

    def __init__(self, response: Any) -> None:
        self._response = response
        self.status = _codex_response_status(response)
        self.headers = _codex_response_headers(response)
        self.content = _CodexSSEContent(response)

    async def json(self, *, content_type: str | None = None) -> JsonValue:
        return cast(JsonValue, await _codex_response_json(self._response, content_type=content_type))

    async def read(self) -> bytes:
        return await _codex_response_body(self._response)

    async def text(self, *, encoding: str | None = None, errors: str = "strict") -> str:
        del encoding, errors
        return await _codex_response_text(self._response)

    async def release(self) -> None:
        await release_codex_response(self._response)


class ProxyResponseError(Exception):
    status_code: int
    payload: OpenAIErrorEnvelope

    def __init__(
        self,
        status_code: int,
        payload: OpenAIErrorEnvelope,
        *,
        failure_phase: str | None = None,
        retryable_same_contract: bool = False,
        failure_detail: str | None = None,
        failure_exception_type: str | None = None,
        upstream_status_code: int | None = None,
        upstream_error_code: str | None = None,
        failed_session: aiohttp.ClientSession | None = None,
        retry_after_seconds: int | None = None,
        retry_after_header: str | None = None,
        reservation_released: bool = False,
        local_pre_dispatch_refusal: bool = False,
    ) -> None:
        super().__init__(f"Proxy response error ({status_code})")
        self.status_code = status_code
        self.payload = payload
        self.failure_phase = failure_phase
        self.retryable_same_contract = retryable_same_contract
        self.failure_detail = failure_detail
        self.failure_exception_type = failure_exception_type
        self.upstream_status_code = upstream_status_code
        self.upstream_error_code = upstream_error_code
        self.failed_session = failed_session
        self.retry_after_seconds = retry_after_seconds
        self.retry_after_header = retry_after_header
        self.reservation_released = reservation_released
        # True when the proxy refused the request itself before any upstream
        # frame was sent, so the failure is not an observed upstream transport
        # failure: the native Codex transport-failure lifecycle, which ends the
        # body without a terminal event, must not be applied to it (issue
        # #2364, where such a refusal reached the client as an empty 200). The
        # refusing instance may be another replica: an internal bridge forward
        # carries the provenance back so the origin reaches the same verdict.
        self.local_pre_dispatch_refusal = local_pre_dispatch_refusal


def _safe_retry_after_header(headers: Mapping[str, object] | None) -> str | None:
    """Return one bounded Retry-After value safe for downstream forwarding."""
    if headers is None:
        return None
    value: object | None = None
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter("Retry-After")
        if value is None:
            value = getter("retry-after")
    if value is None:
        for key, candidate in headers.items():
            if str(key).lower() == "retry-after":
                value = candidate
                break
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized or len(normalized) > 128 or "\r" in normalized or "\n" in normalized:
        return None
    if normalized.isdecimal():
        return normalized
    try:
        parsed_date = parsedate_to_datetime(normalized)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed_date.tzinfo is None:
        return None
    return normalized


def _retry_after_seconds_from_header(value: str | None) -> int | None:
    if value is None or not value.isdecimal():
        return None
    return min(int(value), 2_147_483_647)


def is_confirmed_pre_dispatch_transport_error(exc: ProxyResponseError) -> bool:
    """Return whether the transport proved the upstream request never dispatched.

    Only this provenance authorizes replaying a movable request on another
    account: a typed connector failure while reaching the account's routed
    proxy endpoint, before any request bytes could leave for upstream.
    Host-wide network loss (``proxy_network_unavailable``) stays on its
    account-neutral process recovery path instead of penalizing the selected
    account, and ambiguous dispatch outcomes remain non-replayable.
    """

    if not (exc.retryable_same_contract and exc.failure_phase == "connect"):
        return False
    error = exc.payload.get("error")
    error_code = error.get("code") if isinstance(error, dict) else None
    return error_code != PROCESS_NETWORK_UNAVAILABLE_CODE


def _process_network_failure_error(
    message: str,
    exc: Exception,
    *,
    retryable_same_contract: bool,
    failed_session: aiohttp.ClientSession | None,
) -> ProxyResponseError:
    """Preserve replay provenance and failed shared generation independently."""

    # Dispatch may make the request unsafe to replay, but it does not make the
    # concrete failed generation safe for subsequent requests to keep using.
    return ProxyResponseError(
        502,
        openai_error(PROCESS_NETWORK_UNAVAILABLE_CODE, message),
        failure_phase="connect" if retryable_same_contract else "upstream",
        retryable_same_contract=retryable_same_contract,
        failure_detail="process_network_connect_error" if retryable_same_contract else "transport_error",
        failure_exception_type=type(exc).__name__,
        failed_session=failed_session,
    )


def _failed_shared_session_for_process_network_error(
    error_code: str,
    session: aiohttp.ClientSession,
) -> aiohttp.ClientSession | None:
    # Replay safety answers whether this request may run again; it must not
    # decide whether later callers inherit a concrete failed generation.
    return session if error_code == PROCESS_NETWORK_UNAVAILABLE_CODE else None


@dataclass(frozen=True)
class CodexControlResponse:
    status_code: int
    body: bytes
    headers: Mapping[str, str]


class CodexControlRequestPrivacyPolicy(Enum):
    STANDARD = "standard"
    PRIVATE_REALTIME = "private_realtime"

    @property
    def redacts_sensitive_details(self) -> bool:
        return self is CodexControlRequestPrivacyPolicy.PRIVATE_REALTIME


def _should_drop_inbound_header(name: str) -> bool:
    normalized = name.lower()
    if normalized in IGNORE_INBOUND_HEADERS:
        return True
    if normalized in INTERNAL_OPENAI_UPSTREAM_HEADERS:
        return True
    if normalized.startswith("x-forwarded-"):
        return True
    if normalized.startswith("cf-"):
        return True
    return False


def filter_inbound_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in headers.items() if not _should_drop_inbound_header(key)}


def _rewrite_turn_metadata_installation_id(value: JsonValue, codex_installation_id: str | None) -> JsonValue:
    if not codex_installation_id or not isinstance(value, str):
        return value
    try:
        metadata = json.loads(value)
    except json.JSONDecodeError:
        return value
    if not isinstance(metadata, dict) or "installation_id" not in metadata:
        return value
    metadata["installation_id"] = codex_installation_id
    return json.dumps(metadata, ensure_ascii=True, separators=(",", ":"))


def apply_codex_installation_metadata(payload: dict[str, JsonValue], codex_installation_id: str | None) -> None:
    raw_metadata = payload.get("client_metadata")
    client_metadata: dict[str, JsonValue] = {}
    if is_json_mapping(raw_metadata):
        for key, value in raw_metadata.items():
            if not isinstance(key, str) or key.lower() == CODEX_INSTALLATION_ID_HEADER:
                continue
            client_metadata[key] = (
                _rewrite_turn_metadata_installation_id(value, codex_installation_id)
                if key.lower() == CODEX_TURN_METADATA_HEADER
                else value
            )
    if codex_installation_id:
        client_metadata[CODEX_INSTALLATION_ID_HEADER] = codex_installation_id
    if client_metadata:
        payload["client_metadata"] = client_metadata
    else:
        payload.pop("client_metadata", None)


def apply_codex_installation_headers(
    headers: Mapping[str, str],
    codex_installation_id: str | None,
    *,
    wire_profile: CodexWireProfile | None = None,
) -> dict[str, str]:
    """Keep selected-account identity in the locations allowed by the profile."""
    updated = dict(headers)
    has_installation_id = False
    for key, value in list(updated.items()):
        lowered = key.lower()
        if lowered == CODEX_INSTALLATION_ID_HEADER:
            if wire_profile is not None and not wire_profile.standalone_installation_id_header:
                updated.pop(key)
            elif codex_installation_id:
                updated[key] = codex_installation_id
                has_installation_id = True
        elif lowered == CODEX_TURN_METADATA_HEADER:
            rewritten = _rewrite_turn_metadata_installation_id(value, codex_installation_id)
            if isinstance(rewritten, str):
                updated[key] = rewritten
    if (
        codex_installation_id
        and not has_installation_id
        and (wire_profile is None or wire_profile.standalone_installation_id_header)
    ):
        updated[CODEX_INSTALLATION_ID_HEADER] = codex_installation_id
    return updated


_NATIVE_CODEX_USER_AGENT_PREFIXES: tuple[str, ...] = (
    "codex_cli_rs",
    "codex-tui",
    "codex_exec",
    "codex_sdk_ts",
    "codex_vscode",
    "codex desktop",
    "codex ",
)
_SDK_FINGERPRINT_HEADER_KEYS: frozenset[str] = frozenset(
    {
        "x-openai-client-version",
        "x-openai-client-os",
        "x-openai-client-arch",
        "x-openai-client-id",
        "x-openai-client-user-agent",
    }
)
# OpenAI SDKs (the Stainless-generated clients) attach an ``x-stainless-*``
# header family (os, arch, runtime, runtime-version, package-version, ...) with
# a variable suffix. The API layer treats any ``x-stainless-*`` header as an
# OpenAI SDK signal, so they must be stripped by prefix on a normalized request
# or upstream can still distinguish SDK traffic from the Codex CLI and apply the
# downgrade this change is meant to avoid.
_SDK_FINGERPRINT_HEADER_PREFIXES: tuple[str, ...] = ("x-stainless-",)
_CODEX_CLI_ORIGINATOR = "codex_cli_rs"
_CHATGPT_ACCOUNT_ID_HEADER = "ChatGPT-Account-Id"
# Fixed Codex client fingerprint (issue #1340 / PRINCIPLES.md P2). These
# values impersonate a plausible first-party Codex CLI install and are
# maintained in lockstep with ``model_registry_client_version`` bumps; they
# are not deployment tunables.
_FINGERPRINT_OS = "Mac OS 26.5.0"
_FINGERPRINT_ARCH = "arm64"
_FINGERPRINT_TERMINAL = "iTerm.app/3.6.10"


def build_codex_user_agent(version: str) -> str:
    """Build a Codex CLI ``User-Agent`` matching ``get_codex_user_agent()`` from
    ``openai/codex`` (``codex-rs/login/src/auth/default_client.rs``):
    ``codex_cli_rs/<version> (<os>; <arch>) <terminal>``.

    OS/arch/terminal are fixed fingerprint constants; the version is the live
    Codex client version resolved by the caller.
    """
    return f"{_CODEX_CLI_ORIGINATOR}/{version} ({_FINGERPRINT_OS}; {_FINGERPRINT_ARCH}) {_FINGERPRINT_TERMINAL}"


def _is_native_codex_user_agent(user_agent: str | None) -> bool:
    if not user_agent:
        return False
    lowered = user_agent.strip().lower()
    return any(lowered.startswith(prefix) for prefix in _NATIVE_CODEX_USER_AGENT_PREFIXES)


def _is_native_codex_request(headers: Mapping[str, str]) -> bool:
    """A request is native when its identity headers mark it as a first-party
    Codex client: either a native Codex ``User-Agent`` prefix, or an
    ``originator`` header whose value is in the native Codex originator set.

    Transport/continuity headers (``x-codex-turn-state`` and friends) are
    deliberately NOT treated as native signals: an HTTP SDK client replays the
    ``x-codex-turn-state`` token the upstream returns for continuity, so keying
    the exemption on those headers would let a non-native SDK follow-up skip
    normalization and reach upstream with its downgraded fingerprint intact.
    """
    user_agent = None
    originator = None
    for key, value in headers.items():
        lowered = key.lower()
        if lowered == "user-agent":
            user_agent = value
        elif lowered == "originator":
            originator = value
    if _is_native_codex_user_agent(user_agent):
        return True
    return _is_native_codex_originator(originator)


def _normalize_non_native_upstream_fingerprint(headers: dict[str, str]) -> None:
    """Rewrite a non-native request's outbound fingerprint to the Codex CLI
    persona in place: set ``User-Agent`` to a ``codex_cli_rs`` string, strip
    SDK-only ``x-openai-client-*`` and ``x-stainless-*`` headers, and replace
    any inbound ``originator`` or ``version`` with the canonical Codex values."""
    version = get_codex_version_cache().cached_version_or_default()
    codex_user_agent = build_codex_user_agent(version)
    for key in list(headers.keys()):
        lowered = key.lower()
        if (
            lowered == "user-agent"
            or lowered in _SDK_FINGERPRINT_HEADER_KEYS
            or lowered.startswith(_SDK_FINGERPRINT_HEADER_PREFIXES)
            or lowered == "originator"
            or lowered == "version"
        ):
            del headers[key]
    headers["User-Agent"] = codex_user_agent
    headers["originator"] = _CODEX_CLI_ORIGINATOR
    headers["version"] = version


def _replace_header_preserving_position(
    headers: dict[str, str],
    name: str,
    value: str,
    *,
    fallback_name: str,
) -> None:
    """Replace one case-insensitive field without moving its first spelling."""

    normalized = name.lower()
    matches = [key for key in headers if key.lower() == normalized]
    if not matches:
        headers[fallback_name] = value
        return
    first, *duplicates = matches
    headers[first] = value
    for duplicate in duplicates:
        del headers[duplicate]


def _reorder_headers_like(headers: dict[str, str], preferred_names: Sequence[str]) -> None:
    """Restore surviving/recomputed fields to a native client's decoded order."""

    remaining = dict(headers)
    ordered: dict[str, str] = {}
    for preferred_name in preferred_names:
        matching = next((key for key in remaining if key.lower() == preferred_name.lower()), None)
        if matching is not None:
            ordered[matching] = remaining.pop(matching)
    ordered.update(remaining)
    headers.clear()
    headers.update(ordered)


def _native_responses_header_order(headers: Mapping[str, str]) -> tuple[str, ...] | None:
    """Restore positions of upstream-only fields stripped at LB ingress."""

    if not _is_native_codex_request(headers):
        return None
    order = list(headers)

    def insert_after(name: str, anchor: str) -> None:
        if any(existing.lower() == name for existing in order):
            return
        anchor_index = next(
            (index for index, existing in enumerate(order) if existing.lower() == anchor),
            len(order) - 1,
        )
        order.insert(anchor_index + 1, name)

    insert_after(CODEX_RESPONSES_LITE_HEADER, CODEX_TURN_METADATA_HEADER)
    insert_after("authorization", "content-type")
    insert_after("chatgpt-account-id", "authorization")
    return tuple(order)


def _connection_named_header_names(headers: Mapping[str, str]) -> set[str]:
    """Return header names explicitly scoped to the inbound connection."""

    named: set[str] = set()
    for key, value in headers.items():
        if key.lower() != "connection" or not isinstance(value, str):
            continue
        named.update(token.strip().lower() for token in value.split(",") if token.strip())
    return named


def _build_upstream_headers(
    inbound: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    accept: str = "text/event-stream",
    routing_hint: tuple[str, str | None] | None = None,
) -> dict[str, str]:
    connection_named_header_names = _connection_named_header_names(inbound)
    blocked_header_names = _HTTP_HOP_BY_HOP_HEADER_NAMES | connection_named_header_names
    sanitized_identity_headers = {
        key: value for key, value in inbound.items() if key.lower() not in blocked_header_names
    }
    native = _is_native_codex_request(sanitized_identity_headers)
    if native:
        headers = {}
        for key, value in inbound.items():
            lowered = key.lower()
            if lowered in blocked_header_names:
                continue
            if lowered == "authorization":
                if not any(existing.lower() == lowered for existing in headers):
                    headers[key] = f"Bearer {access_token}"
            elif lowered == "chatgpt-account-id":
                if account_id and not any(existing.lower() == lowered for existing in headers):
                    headers[key] = account_id
            elif not _should_drop_inbound_header(key):
                headers[key] = value
    else:
        headers = {
            key: value
            for key, value in filter_inbound_headers(inbound).items()
            if key.lower() not in blocked_header_names
        }
    lower_keys = {key.lower() for key in headers}
    if not native and "x-request-id" not in lower_keys and "request-id" not in lower_keys:
        request_id = get_request_id()
        if request_id:
            headers["x-request-id"] = request_id
    if not native:
        _normalize_non_native_upstream_fingerprint(headers)
    if native:
        _replace_header_preserving_position(
            headers,
            "authorization",
            f"Bearer {access_token}",
            fallback_name="Authorization",
        )
        _replace_header_preserving_position(headers, "accept", accept, fallback_name="Accept")
        _replace_header_preserving_position(
            headers,
            "content-type",
            "application/json",
            fallback_name="Content-Type",
        )
    else:
        for key in list(headers):
            if key.lower() in {"authorization", "accept", "content-type"}:
                del headers[key]
        headers["Authorization"] = f"Bearer {access_token}"
        headers["Accept"] = accept
        headers["Content-Type"] = "application/json"
    if account_id:
        _replace_header_preserving_position(
            headers,
            "chatgpt-account-id",
            account_id,
            fallback_name="chatgpt-account-id" if native else _CHATGPT_ACCOUNT_ID_HEADER,
        )
    if routing_hint is not None:
        model, service_tier = routing_hint
        headers[CODEX_ROUTING_HINT_HEADER] = f"model={model}" + (
            f";tier={service_tier}" if service_tier is not None else ""
        )
    return headers


_TRANSCRIBE_FORWARD_HEADER_PREFIXES = ("x-openai-", "x-codex-")


def _build_upstream_transcribe_headers(
    inbound: Mapping[str, str],
    access_token: str,
    account_id: str | None,
) -> dict[str, str]:
    # Minimal header set matching Codex CLI ``/transcribe`` fingerprint.
    # Omit Accept, x-request-id, and bulk-forwarded inbound headers to
    # avoid upstream WAF rejection.
    headers: dict[str, str] = {}
    headers["Authorization"] = f"Bearer {access_token}"
    if account_id:
        headers["chatgpt-account-id"] = account_id
    for key, value in inbound.items():
        lower = key.lower()
        if lower == "user-agent":
            headers[key] = value
        elif lower.startswith(_TRANSCRIBE_FORWARD_HEADER_PREFIXES):
            headers[key] = value
    if not _is_native_codex_request(inbound):
        _normalize_non_native_upstream_fingerprint(headers)
    return headers


def _build_upstream_websocket_headers(
    inbound: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    routing_hint: tuple[str, str | None] | None = None,
) -> dict[str, str]:
    connected_header_tokens: set[str] = set()
    for key, value in inbound.items():
        if key.lower() != "connection":
            continue
        connected_header_tokens.update(
            token.strip().lower() for token in value.split(",") if isinstance(value, str) and token.strip()
        )
    blocked_header_names = _HOP_BY_HOP_HEADER_NAMES | connected_header_tokens
    filtered = filter_inbound_headers(inbound)
    headers = {key: value for key, value in filtered.items() if key.lower() not in blocked_header_names}
    native = _is_native_codex_request(headers)
    lower_keys = {key.lower() for key in headers}
    if not native and "x-request-id" not in lower_keys and "request-id" not in lower_keys:
        request_id = get_request_id()
        if request_id:
            headers["x-request-id"] = request_id
    # Normalize a non-native client's fingerprint regardless of transport. The
    # ``auto`` transport routes a turn-state continuity follow-up onto the
    # websocket path even for an HTTP SDK client, so this builder must apply the
    # same codex_cli_rs persona rewrite as ``_build_upstream_headers``; otherwise
    # the SDK fingerprint reaches upstream unchanged and the priority-downgrade
    # mitigation is bypassed for exactly the continuity-token scenario.
    if not native:
        _normalize_non_native_upstream_fingerprint(headers)
    elif "version" not in lower_keys:
        headers["version"] = get_codex_version_cache().cached_version_or_default()
    headers["Authorization"] = f"Bearer {access_token}"
    if account_id:
        if native:
            headers["chatgpt-account-id"] = account_id
        else:
            headers[_CHATGPT_ACCOUNT_ID_HEADER] = account_id
    if routing_hint is not None:
        model, service_tier = routing_hint
        headers[CODEX_ROUTING_HINT_HEADER] = f"model={model}" + (
            f";tier={service_tier}" if service_tier is not None else ""
        )
    return headers


def _interesting_upstream_header_keys(headers: Mapping[str, str]) -> list[str]:
    return sorted({key.lower() for key in headers if key.lower() in _UPSTREAM_TRACE_HEADER_ALLOWLIST})


def _summarize_upstream_target(url: str) -> str:
    parsed = urlparse(url)
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))


def _summarize_input_value(value: JsonValue | None) -> str:
    if value is None:
        return "0"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        if not value:
            return "0"
        type_counts: dict[str, int] = {}
        for item in value:
            type_name = type(item).__name__
            type_counts[type_name] = type_counts.get(type_name, 0) + 1
        summary = ",".join(f"{key}={type_counts[key]}" for key in sorted(type_counts))
        return f"{len(value)}({summary})"
    return type(value).__name__


def _summarize_json_payload(payload: Mapping[str, JsonValue]) -> str:
    keys = sorted(payload.keys())
    model = payload.get("model")
    stream = payload.get("stream")
    input_summary = _summarize_input_value(payload.get("input"))
    return f"model={model} stream={stream} input={input_summary} keys={keys}"


def _summarize_transcription_payload(
    *,
    filename: str,
    content_type: str | None,
    prompt: str | None,
    audio_bytes: bytes,
) -> dict[str, JsonValue]:
    return {
        "filename": filename,
        "content_type": content_type,
        "prompt_present": prompt is not None,
        "audio_bytes": len(audio_bytes),
    }


def _error_details_from_envelope(payload: OpenAIErrorEnvelope) -> tuple[str | None, str | None]:
    error = payload.get("error")
    if not isinstance(error, dict):
        return None, None
    code = error.get("code")
    message = error.get("message")
    return code if isinstance(code, str) else None, message if isinstance(message, str) else None


def _error_details_from_failed_event(payload: ResponseFailedEvent) -> tuple[str | None, str | None]:
    response = payload.get("response")
    if not isinstance(response, dict):
        return None, None
    error = response.get("error")
    if not isinstance(error, dict):
        return None, None
    code = error.get("code")
    message = error.get("message")
    return code if isinstance(code, str) else None, message if isinstance(message, str) else None


def _extract_json_object_from_text(text: str) -> JsonValue | None:
    if not text:
        return None
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        return value
    return None


def _infer_websocket_handshake_error_code(status: int | None, message: str) -> str:
    lowered = message.lower()
    for code, hint in _WEBSOCKET_HANDSHAKE_ERROR_HINTS:
        if hint in lowered:
            return code
    if is_upstream_usage_limit_message(message):
        return "usage_limit_reached"
    if _WEBSOCKET_RATE_LIMIT_HINT in lowered:
        return "rate_limit_exceeded"
    if status == 401:
        return "invalid_api_key"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limit_exceeded"
    return "upstream_error"


def _error_payload_from_websocket_handshake_error(exc: aiohttp.WSServerHandshakeError) -> OpenAIErrorEnvelope:
    message = exc.message or str(exc)
    extracted = _extract_json_object_from_text(message)
    if extracted is not None:
        error = parse_error_payload(extracted)
        if error is not None:
            return {"error": _openai_error_detail(error)}

    code = _infer_websocket_handshake_error_code(exc.status, message)
    if code == "invalid_api_key":
        return openai_error(code, message, error_type="authentication_error")
    if code == "not_found":
        return openai_error(code, message, error_type="invalid_request_error")
    if code == "rate_limit_exceeded":
        return openai_error(code, message, error_type="rate_limit_error")
    return openai_error(code, message)


def _account_id_for_upstream_log(headers: Mapping[str, str]) -> str | None:
    """Read the upstream account id from request headers case-insensitively.

    A normalized non-native request carries the id under PascalCase
    ``ChatGPT-Account-Id`` while native requests use lowercase
    ``chatgpt-account-id``; a case-sensitive lookup would log ``account_id=None``
    for normalized SDK traffic and drop the per-account diagnostics this feature
    exists to provide.
    """
    for key, value in headers.items():
        if key.lower() == "chatgpt-account-id":
            return value
    return None


def _maybe_log_upstream_request_start(
    *,
    kind: str,
    url: str,
    headers: Mapping[str, str],
    method: str,
    payload_summary: str,
    payload_json: str | None = None,
    privacy_policy: CodexControlRequestPrivacyPolicy = CodexControlRequestPrivacyPolicy.STANDARD,
) -> None:
    trace_channels = get_settings().trace_channels
    if "upstream_summary" not in trace_channels and "upstream_payload" not in trace_channels:
        return

    request_id = get_request_id()
    target = _summarize_upstream_target(url)
    account_id = _account_id_for_upstream_log(headers)
    header_keys = _interesting_upstream_header_keys(headers)

    if privacy_policy.redacts_sensitive_details:
        account_id = "<redacted>"
        payload_summary = "sensitive private payload redacted"
        payload_json = None
    if "upstream_summary" in trace_channels:
        logger.info(
            "upstream_request_start request_id=%s kind=%s method=%s target=%s account_id=%s headers=%s payload=%s",
            request_id,
            kind,
            method,
            target,
            account_id,
            header_keys,
            payload_summary,
        )
    if "upstream_payload" in trace_channels and payload_json is not None:
        _maybe_log_upstream_request_payload(
            kind=kind,
            url=url,
            payload_json=payload_json,
            privacy_policy=privacy_policy,
        )


def _maybe_log_upstream_request_payload(
    *,
    kind: str,
    url: str,
    payload_json: str | None,
    privacy_policy: CodexControlRequestPrivacyPolicy = CodexControlRequestPrivacyPolicy.STANDARD,
) -> None:
    """Log the full upstream request payload line.

    Callers decide whether the payload may be serialized yet: the
    websocket path calls this only after the in-flight byte budget admits
    the request, so a refused request never pays for the serialization.
    """
    if payload_json is None or privacy_policy.redacts_sensitive_details:
        return
    logger.info(
        "upstream_request_payload request_id=%s kind=%s target=%s payload=%s",
        get_request_id(),
        kind,
        _summarize_upstream_target(url),
        payload_json,
    )


def _maybe_log_upstream_request_complete(
    *,
    kind: str,
    url: str,
    headers: Mapping[str, str],
    method: str,
    started_at: float,
    status_code: int | None,
    error_code: str | None,
    error_message: str | None,
    failure_phase: str | None = None,
    payload_object: str | None = None,
    failure_detail: str | None = None,
    failure_exception_type: str | None = None,
    retryable_same_contract: bool | None = None,
    privacy_policy: CodexControlRequestPrivacyPolicy = CodexControlRequestPrivacyPolicy.STANDARD,
) -> None:
    if "upstream_summary" not in get_settings().trace_channels:
        return

    level = logging.INFO
    if status_code is not None and status_code >= 500:
        level = logging.ERROR
    elif (status_code is not None and status_code >= 400) or error_code is not None:
        level = logging.WARNING
    account_id = "<redacted>" if privacy_policy.redacts_sensitive_details else _account_id_for_upstream_log(headers)
    if privacy_policy.redacts_sensitive_details:
        error_code = "upstream_error" if error_code is not None else None
        error_message = "Upstream request failed" if error_message is not None else None
        payload_object = None
        failure_detail = None
        failure_exception_type = None

    logger.log(
        level,
        (
            "upstream_request_complete request_id=%s kind=%s method=%s target=%s "
            "account_id=%s status=%s duration_ms=%s error_code=%s error_message=%s "
            "failure_phase=%s payload_object=%s failure_detail=%s failure_exception_type=%s "
            "retryable_same_contract=%s"
        ),
        get_request_id(),
        kind,
        method,
        _summarize_upstream_target(url),
        account_id,
        status_code,
        int((time.monotonic() - started_at) * 1000),
        error_code,
        error_message,
        failure_phase,
        payload_object,
        failure_detail,
        failure_exception_type,
        retryable_same_contract,
    )


def _normalize_error_code(code: str | None, error_type: str | None) -> str:
    if code:
        normalized_code = code.lower()
        mapped = _ERROR_TYPE_CODE_MAP.get(normalized_code)
        return mapped or normalized_code
    normalized_type = error_type.lower() if error_type else None
    if normalized_type:
        mapped = _ERROR_TYPE_CODE_MAP.get(normalized_type)
        return mapped or normalized_type
    return "upstream_error"


def _effective_stream_timeout(configured_timeout_seconds: float, timeout_kind: str) -> float:
    if timeout_kind == "connect":
        override = _STREAM_CONNECT_TIMEOUT_OVERRIDE.get()
    elif timeout_kind == "idle":
        override = _STREAM_IDLE_TIMEOUT_OVERRIDE.get()
    else:
        override = _STREAM_TOTAL_TIMEOUT_OVERRIDE.get()
    if override is None:
        return configured_timeout_seconds
    return max(0.001, min(configured_timeout_seconds, override))


def _effective_compact_connect_timeout(configured_timeout_seconds: float) -> float:
    override = _COMPACT_CONNECT_TIMEOUT_OVERRIDE.get()
    if override is None:
        return configured_timeout_seconds
    return max(0.001, min(configured_timeout_seconds, override))


def _effective_compact_total_timeout(configured_timeout_seconds: float | None) -> float | None:
    # The per-request compact budget bounds the main path. An explicit upstream
    # cap remains an operator escape hatch and can only shorten that budget.
    override = _COMPACT_TOTAL_TIMEOUT_OVERRIDE.get()
    if configured_timeout_seconds is None:
        return None if override is None else max(0.001, override)
    if override is None:
        return configured_timeout_seconds
    return max(0.001, min(configured_timeout_seconds, override))


def _effective_transcribe_connect_timeout(configured_timeout_seconds: float) -> float:
    override = _TRANSCRIBE_CONNECT_TIMEOUT_OVERRIDE.get()
    if override is None:
        return configured_timeout_seconds
    return max(0.001, min(configured_timeout_seconds, override))


def _effective_transcribe_total_timeout(configured_timeout_seconds: float) -> float:
    override = _TRANSCRIBE_TOTAL_TIMEOUT_OVERRIDE.get()
    if override is None:
        return configured_timeout_seconds
    return max(0.001, min(configured_timeout_seconds, override))


def _remaining_total_timeout(timeout_seconds: float | None, started_at: float, now: float) -> float | None:
    if timeout_seconds is None:
        return None
    return max(0.001, timeout_seconds - max(0.0, now - started_at))


def _sse_line_ending_len(buffer: bytes | bytearray, index: int) -> int | None:
    """Return the length of an SSE line ending at ``index``, or ``None``.

    Only CR, LF, and CRLF count as line boundaries. CRLF is one ending.
    """
    if index >= len(buffer):
        return None
    if buffer[index] == 0x0D:
        if index + 1 < len(buffer) and buffer[index + 1] == 0x0A:
            return 2
        return 1
    if buffer[index] == 0x0A:
        return 1
    return None


def _find_sse_separator(buffer: bytes | bytearray, start: int = 0) -> tuple[int, int] | None:
    """Find the earliest SSE blank-line separator in ``buffer``.

    A blank line is two consecutive SSE line endings (CR / LF / CRLF), including
    mixed pairs such as ``\\n\\r`` and ``\\n\\r\\n``. Returns
    ``(index, separator_len)`` where ``index`` is the start of the first ending.

    Candidates are located with C-level ``bytes.find`` and endings are
    classified only at candidate positions, so the account-backed SSE relay
    hot path never scans byte-by-byte in Python.
    """
    length = len(buffer)
    index = max(0, start)
    # Next CR / LF position at or after ``index``: -2 not yet searched,
    # -1 absent in the rest of the buffer. Caching both keeps the scan O(n)
    # when one ending byte is frequent and the other is far away.
    cr = -2
    lf = -2
    while index < length:
        if cr != -1 and cr < index:
            cr = buffer.find(b"\r", index)
        if lf != -1 and lf < index:
            lf = buffer.find(b"\n", index)
        if cr == -1:
            candidate = lf
        elif lf == -1:
            candidate = cr
        else:
            candidate = cr if cr < lf else lf
        if candidate == -1:
            return None
        if buffer[candidate] == 0x0D and candidate + 1 < length and buffer[candidate + 1] == 0x0A:
            first = 2
        else:
            first = 1
        second = _sse_line_ending_len(buffer, candidate + first)
        if second is not None:
            return (candidate, first + second)
        index = candidate + first
    return None


def _pop_sse_event(buffer: bytearray) -> bytes | None:
    separator = _find_sse_separator(buffer)
    if separator is None:
        return None
    index, separator_len = separator
    event_end = index + separator_len
    event = bytes(buffer[:event_end])
    del buffer[:event_end]
    return event


async def _iter_sse_events(
    resp: SSEResponse,
    idle_timeout_seconds: float,
    max_event_bytes: int,
    *,
    max_stream_bytes: int | None = None,
) -> AsyncGenerator[str, None]:
    if isinstance(resp, NativeEgressResponse) and resp.sse_framed:
        # Rust owns byte framing and upstream activity deadlines for this
        # attempt; waiting for an entire event here would time out active
        # streams that deliver a large event across many partial body reads.
        stream_bytes = 0
        async with contextlib.aclosing(resp.iter_sse_events()) as events:
            async for event in events:
                if max_stream_bytes is not None:
                    stream_bytes += len(event.encode("utf-8"))
                    if stream_bytes > max_stream_bytes:
                        raise StreamEventTooLargeError(
                            stream_bytes,
                            max_stream_bytes,
                            message=f"SSE stream exceeded {max_stream_bytes} bytes (received {stream_bytes} bytes)",
                        )
                yield event
        return

    async def _next_chunk() -> bytes:
        return await iterator.__anext__()

    async def _cancel_pending_chunk(task: asyncio.Task[bytes]) -> None:
        if task.done():
            return
        task.cancel()
        try:
            # Not ``await task``: a level-cancelled caller scope would cascade
            # a fresh cancel into the chunk task on every loop iteration. The
            # canonical helper waits through a proxy future and re-raises the
            # chunk task's own cancellation, which is what is swallowed here.
            await _await_task_deferring_cancellation(task)
        except asyncio.CancelledError:
            pass

    buffer = bytearray()
    scanned = 0
    swallow_lf = False
    stream_bytes = 0
    chunk_iterator = resp.content.iter_chunked(_SSE_READ_CHUNK_SIZE)
    iterator = chunk_iterator.__aiter__()

    while True:
        next_chunk = asyncio.create_task(_next_chunk())
        try:
            done, _ = await asyncio.wait({next_chunk}, timeout=idle_timeout_seconds)
            if not done:
                await _cancel_pending_chunk(next_chunk)
                raise StreamIdleTimeoutError()
            chunk = await next_chunk
        except StopAsyncIteration:
            break
        except asyncio.CancelledError:
            await _cancel_pending_chunk(next_chunk)
            raise

        if not chunk:
            continue

        if max_stream_bytes is not None:
            stream_bytes += len(chunk)
            if stream_bytes > max_stream_bytes:
                raise StreamEventTooLargeError(
                    stream_bytes,
                    max_stream_bytes,
                    message=f"SSE stream exceeded {max_stream_bytes} bytes (received {stream_bytes} bytes)",
                )

        buffer.extend(chunk)
        if swallow_lf:
            swallow_lf = False
            if buffer and buffer[0] == 0x0A:
                # Residue of a CRLF ending whose CR closed the previous chunk:
                # the separator was already dispatched with the bare CR, so
                # this LF belongs to it, not to the next event.
                del buffer[0]
        while True:
            # `scanned` marks the prefix already known to hold no separator,
            # so each new chunk only scans the new bytes (plus the straddle
            # overlap). Without the cursor, a large event re-scanned the
            # entire accumulated buffer on every read — O(n^2) byte scanning
            # that blocked the event loop for every in-flight stream.
            separator = _find_sse_separator(buffer, max(0, scanned - _SSE_SEPARATOR_OVERLAP))
            if separator is None:
                scanned = len(buffer)
                if len(buffer) > max_event_bytes:
                    raise StreamEventTooLargeError(len(buffer), max_event_bytes)
                break
            index, separator_len = separator
            event_end = index + separator_len
            raw_event = bytes(buffer[:event_end])
            del buffer[:event_end]
            swallow_lf = raw_event.endswith(b"\r") and not buffer
            scanned = 0

            if len(raw_event) > max_event_bytes:
                raise StreamEventTooLargeError(len(raw_event), max_event_bytes)

            if raw_event.strip():
                yield raw_event.decode("utf-8", errors="replace")

    if buffer:
        if len(buffer) > max_event_bytes:
            raise StreamEventTooLargeError(len(buffer), max_event_bytes)
        yield bytes(buffer).decode("utf-8", errors="replace")


async def _compact_response_payload_from_sse(
    resp: SSEResponse, idle_timeout_seconds: float, max_event_bytes: int
) -> JsonValue:
    last_payload: dict[str, JsonValue] | None = None
    output_items: dict[int, dict[str, JsonValue]] = {}
    unindexed_output_items: list[dict[str, JsonValue]] = []
    async with contextlib.aclosing(_iter_sse_events(resp, idle_timeout_seconds, max_event_bytes)) as events:
        async for event_block in events:
            payload = parse_sse_data_json(event_block)
            if payload is None:
                continue
            last_payload = payload
            event_type = payload.get("type")
            if event_type in {"response.output_item.added", "response.output_item.done"}:
                output_index = payload.get("output_index")
                item = payload.get("item")
                if not isinstance(item, dict):
                    continue
                if isinstance(output_index, int):
                    output_items[output_index] = dict(item)
                elif event_type == "response.output_item.done":
                    # Some compatible upstream responses omit output_index on the
                    # terminal item even though response.completed has no output.
                    unindexed_output_items.append(dict(item))
            if event_type == "response.completed":
                response = payload.get("response")
                if isinstance(response, dict):
                    existing_output = response.get("output")
                    if (output_items or unindexed_output_items) and not (
                        isinstance(existing_output, list) and existing_output
                    ):
                        merged_response = dict(response)
                        merged_response["output"] = [
                            *[item for _, item in sorted(output_items.items())],
                            *unindexed_output_items,
                        ]
                        return merged_response
                    return response
                raise ValueError("response.completed event missing response object")
            if event_type in {"response.failed", "response.incomplete", "error"}:
                raise _proxy_response_error_from_compact_sse_terminal(payload, event_type)
    if last_payload is not None:
        raise ValueError("upstream SSE ended before response.completed")
    raise ValueError("empty upstream SSE response")


async def _compact_response_payload_from_success_response(
    resp: Any,
    *,
    idle_timeout_seconds: float,
    max_event_bytes: int,
) -> JsonValue:
    if isinstance(resp, NativeEgressResponse) and resp.compact_collected:
        result = await resp.compact_result()
        if not is_json_mapping(result):
            raise NativeEgressProtocolError("native compact result has an invalid envelope")
        kind = result.get("kind")
        if kind == "completed" and is_json_mapping(response := result.get("response")):
            return response
        if kind == "terminal_error" and is_json_mapping(event := result.get("event")):
            event_type = event.get("type")
            if isinstance(event_type, str) and event_type in {"response.failed", "response.incomplete", "error"}:
                raise _proxy_response_error_from_compact_sse_terminal(event, event_type)
        if kind == "invalid" and isinstance(message := result.get("message"), str):
            raise ValueError(message)
        raise NativeEgressProtocolError("native compact result has an invalid envelope")
    headers = _codex_response_headers(resp)
    content_type = next((value for key, value in headers.items() if key.lower() == "content-type"), "")
    content = getattr(resp, "content", None)
    if content_type.partition(";")[0].strip().lower() == "text/event-stream" or (
        not content_type and callable(getattr(content, "iter_chunked", None))
    ):
        return await _compact_response_payload_from_sse(cast(SSEResponse, resp), idle_timeout_seconds, max_event_bytes)
    return await _codex_response_json(resp, content_type=None)


def _normalize_compact_response_payload_shape(payload: JsonValue) -> JsonValue:
    if not is_json_mapping(payload):
        return payload
    object_value = payload.get("object")
    if isinstance(object_value, str) and object_value.startswith("response.compact"):
        return payload
    compaction_item = _compact_output_item_from_payload(payload)
    if compaction_item is None:
        return payload
    normalized: dict[str, JsonValue] = {
        "object": "response.compaction",
        "output": [compaction_item],
    }
    for key in ("id", "status", "usage", "service_tier"):
        value = payload.get(key)
        if value is not None:
            normalized[key] = value
    return normalized


def _responses_compact_payload_for_responses_endpoint(payload: ResponsesCompactRequest) -> dict[str, JsonValue]:
    payload_dict = dict(payload.to_payload())
    input_value = payload_dict.get("input")
    input_items = list(input_value) if isinstance(input_value, list) else [input_value]
    if not (input_items and is_json_mapping(input_items[-1]) and input_items[-1].get("type") == "compaction_trigger"):
        input_items.append({"type": "compaction_trigger"})
    payload_dict["input"] = input_items
    return payload_dict


def _compact_output_item_from_payload(payload: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    output = payload.get("output")
    if isinstance(output, list):
        for raw_item in output:
            if not is_json_mapping(raw_item):
                continue
            item_type = raw_item.get("type")
            if isinstance(item_type, str) and item_type in {"compaction", "compaction_summary"}:
                normalized = _normalize_compact_output_item(raw_item)
                if normalized is not None:
                    return normalized
        # Remote compaction output places the compaction summary after any
        # historical message items, so the message-shaped fallback must pick
        # the last usable message instead of leaking earlier history.
        for raw_item in reversed(output):
            if not is_json_mapping(raw_item):
                continue
            item_type = raw_item.get("type")
            if item_type == "message":
                normalized = _compact_output_item_from_message(raw_item)
                if normalized is not None:
                    return normalized
    summary = payload.get("compaction_summary")
    if is_json_mapping(summary):
        return _normalize_compact_output_item(summary)
    return None


def _compact_output_item_from_message(item: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    text = _compact_message_text(item)
    if not text:
        return None
    normalized: dict[str, JsonValue] = {
        "type": "compaction",
        "encrypted_content": text,
    }
    item_id = normalize_compaction_item_id(item.get("id"))
    if item_id is not None:
        normalized["id"] = item_id
    status = item.get("status")
    if isinstance(status, str) and status.strip():
        normalized["status"] = status
    return normalized


def _compact_message_text(item: Mapping[str, JsonValue]) -> str | None:
    direct_text = item.get("text")
    if isinstance(direct_text, str) and direct_text:
        return direct_text
    content = item.get("content")
    content_parts: list[Mapping[str, JsonValue]]
    if is_json_mapping(content):
        content_parts = [content]
    elif isinstance(content, list):
        content_parts = [part for part in content if is_json_mapping(part)]
    else:
        content_parts = []
    text_parts: list[str] = []
    for part in content_parts:
        text = part.get("text")
        if isinstance(text, str) and text:
            text_parts.append(text)
    if text_parts:
        return "".join(text_parts)
    return None


def _normalize_compact_output_item(item: Mapping[str, JsonValue]) -> dict[str, JsonValue] | None:
    encrypted_content = item.get("encrypted_content")
    if not isinstance(encrypted_content, str):
        return None
    normalized: dict[str, JsonValue] = {
        "type": "compaction",
        "encrypted_content": encrypted_content,
    }
    item_id = normalize_compaction_item_id(item.get("id"))
    if item_id is not None:
        normalized["id"] = item_id
    status = item.get("status")
    if isinstance(status, str) and status.strip():
        normalized["status"] = status
    return normalized


def _proxy_response_error_from_compact_sse_terminal(
    payload: Mapping[str, JsonValue],
    event_type: object,
) -> ProxyResponseError:
    error_payload = _compact_sse_terminal_error_payload(payload, event_type)
    error_code, error_message = _error_details_from_envelope(error_payload)
    status_code = _compact_sse_terminal_status_code(payload, error_payload=error_payload)
    return ProxyResponseError(
        status_code,
        error_payload,
        failure_phase="upstream",
        failure_detail=error_message,
        upstream_status_code=status_code,
        upstream_error_code=error_code,
    )


def _proxy_response_error_from_compact_sse_stream_exception(
    exc: StreamIdleTimeoutError | StreamEventTooLargeError,
    *,
    upstream_status_code: int | None,
) -> ProxyResponseError:
    if isinstance(exc, StreamIdleTimeoutError):
        return ProxyResponseError(
            502,
            openai_error("stream_idle_timeout", "Upstream stream idle timeout"),
            failure_phase="upstream",
            failure_detail="stream_idle_timeout",
            failure_exception_type=type(exc).__name__,
            upstream_status_code=upstream_status_code,
            upstream_error_code="stream_idle_timeout",
        )
    return ProxyResponseError(
        502,
        openai_error("stream_event_too_large", str(exc)),
        failure_phase="upstream",
        failure_detail=str(exc),
        failure_exception_type=type(exc).__name__,
        upstream_status_code=upstream_status_code,
        upstream_error_code="stream_event_too_large",
    )


def _compact_sse_terminal_error_payload(
    payload: Mapping[str, JsonValue],
    event_type: object,
) -> OpenAIErrorEnvelope:
    error = parse_error_payload(dict(payload))
    if error:
        return {"error": _openai_error_detail(error)}
    if event_type == "error":
        error_code = payload.get("code")
        error_message = payload.get("message")
        if isinstance(error_code, str) and error_code and isinstance(error_message, str) and error_message:
            error_type = payload.get("error_type")
            if not isinstance(error_type, str) or not error_type.strip():
                error_type = "server_error"
            detail: OpenAIErrorDetail = {
                "code": error_code,
                "message": error_message,
                "type": error_type,
            }
            param = payload.get("param")
            if isinstance(param, str) and param:
                detail["param"] = param
            return {"error": detail}
    response = payload.get("response")
    if is_json_mapping(response):
        response_error = parse_error_payload(dict(response))
        if response_error:
            return {"error": _openai_error_detail(response_error)}
    message = _extract_upstream_message(cast(Mapping[str, Any], payload))
    if not message and is_json_mapping(response):
        message = _extract_upstream_message(cast(Mapping[str, Any], response))
    code = "incomplete" if event_type == "response.incomplete" else "upstream_error"
    return openai_error(code, message or f"Upstream SSE terminal event: {event_type}")


def _compact_sse_terminal_status_code(
    payload: Mapping[str, JsonValue],
    *,
    error_payload: OpenAIErrorEnvelope | None = None,
) -> int:
    response = payload.get("response")
    candidates: list[JsonValue] = []
    if is_json_mapping(response):
        candidates.extend(
            [
                response.get("status_code"),
                response.get("statusCode"),
                response.get("status"),
            ]
        )
    candidates.extend([payload.get("status_code"), payload.get("statusCode"), payload.get("status")])
    for value in candidates:
        if isinstance(value, int) and not isinstance(value, bool) and 400 <= value <= 599:
            return value
    candidates_for_error: tuple[Mapping[str, JsonValue], ...] = tuple(
        candidate for candidate in (error_payload, response, payload) if is_json_mapping(candidate)
    )
    for candidate in candidates_for_error:
        error = parse_error_payload(dict(candidate))
        if error is None:
            if candidate is payload and payload.get("type") == "error":
                root_error = {key: payload[key] for key in ("code", "message", "param", "error_type") if key in payload}
                error = OpenAIError.model_validate(
                    {
                        **root_error,
                        "type": root_error.get("error_type"),
                    }
                )
            else:
                continue
        inferred_status = _status_code_from_openai_error(error)
        if inferred_status is not None:
            return inferred_status
    return 502


def _status_code_from_openai_error(error: OpenAIError) -> int | None:
    error_type = error.type
    error_code = error.code
    if error_type == "authentication_error" or error_code in {
        "invalid_api_key",
        "invalid_authentication",
        "token_invalidated",
    }:
        return 401
    if error_type == "permission_error" or error_code == "insufficient_permissions":
        return 403
    if error_code == "not_found":
        return 404
    if error_type == "rate_limit_error" or error_code in {
        "rate_limit_exceeded",
        "usage_limit_reached",
        "insufficient_quota",
    }:
        return 429
    if error_type == "invalid_request_error":
        return 400
    return None


async def _error_response_body(resp: ErrorResponse) -> tuple[object | None, str | None]:
    try:
        return await resp.json(content_type=None), None
    except Exception:
        return None, await resp.text()


def _error_event_from_response_body(
    resp: ErrorResponse,
    *,
    data: object | None,
    text: str | None,
) -> ResponseFailedEvent:
    fallback_message = f"Upstream error: HTTP {resp.status}"
    if resp.reason:
        fallback_message += f" {resp.reason}"
    if data is None:
        message = (text or "").strip() or fallback_message
        return response_failed_event("upstream_error", message, response_id=get_request_id())

    if is_json_mapping(data):
        payload_data = cast(dict[str, JsonValue], data)
        error = parse_error_payload(payload_data)
        if error:
            payload = error.model_dump(exclude_none=True)
            event = response_failed_event(
                _normalize_error_code(payload.get("code"), payload.get("type")),
                payload.get("message", fallback_message),
                error_type=payload.get("type") or "server_error",
                response_id=get_request_id(),
                error_param=payload.get("param"),
            )
            _copy_quota_error_metadata(event["response"]["error"], payload)
            return event
        message = _extract_upstream_message(payload_data)
        if message:
            return response_failed_event("upstream_error", message, response_id=get_request_id())
    return response_failed_event("upstream_error", fallback_message, response_id=get_request_id())


async def _error_event_from_response(resp: ErrorResponse) -> ResponseFailedEvent:
    data, text = await _error_response_body(resp)
    return _error_event_from_response_body(resp, data=data, text=text)


def _error_payload_from_response_body(
    resp: ErrorResponse,
    *,
    data: object | None,
    text: str | None,
) -> OpenAIErrorEnvelope:
    fallback_message = f"Upstream error: HTTP {resp.status}"
    if resp.reason:
        fallback_message += f" {resp.reason}"
    if data is None:
        message = (text or "").strip() or fallback_message
        return openai_error("upstream_error", message)

    if is_json_mapping(data):
        payload_data = cast(dict[str, JsonValue], data)
        error = parse_error_payload(payload_data)
        if error:
            return {"error": _openai_error_detail(error)}
        message = _extract_upstream_message(payload_data)
        if message:
            return openai_error("upstream_error", message)
    return openai_error("upstream_error", fallback_message)


async def _error_payload_from_response(
    resp: ErrorResponse, *, max_body_bytes: int | None = None
) -> OpenAIErrorEnvelope:
    if max_body_bytes is not None:
        body = bytearray()
        try:
            async with asyncio.timeout(_effective_stream_timeout(get_settings().stream_idle_timeout_seconds, "idle")):
                async for chunk in _CodexSSEContent(resp).iter_chunked(4096):
                    if len(body) + len(chunk) > max_body_bytes:
                        return openai_error("upstream_http_error", "Upstream rejected the request.")
                    body.extend(chunk)
        except TimeoutError:
            return openai_error("upstream_http_error", "Upstream rejected the request.")
        try:
            data = json.loads(body)
        except ValueError:
            return openai_error("upstream_http_error", "Upstream rejected the request.")
        return _error_payload_from_response_body(resp, data=data, text=None)
    data, text = await _error_response_body(resp)
    return _error_payload_from_response_body(resp, data=data, text=text)


def _openai_error_detail(error: OpenAIError) -> OpenAIErrorDetail:
    detail: OpenAIErrorDetail = {}
    if error.message is not None:
        detail["message"] = error.message
    if error.type is not None:
        detail["type"] = error.type
    if error.code is not None:
        detail["code"] = error.code
    if error.param is not None:
        detail["param"] = error.param
    if error.plan_type is not None:
        detail["plan_type"] = error.plan_type
    if error.resets_at is not None:
        detail["resets_at"] = error.resets_at
    if error.resets_in_seconds is not None:
        detail["resets_in_seconds"] = error.resets_in_seconds
    return detail


def _copy_quota_error_metadata(target: OpenAIErrorDetail, source: Mapping[str, Any]) -> None:
    plan_type = source.get("plan_type")
    if isinstance(plan_type, str):
        target["plan_type"] = plan_type
    resets_at = source.get("resets_at")
    if isinstance(resets_at, int | float) and not isinstance(resets_at, bool):
        target["resets_at"] = resets_at
    resets_in_seconds = source.get("resets_in_seconds")
    if isinstance(resets_in_seconds, int | float) and not isinstance(resets_in_seconds, bool):
        target["resets_in_seconds"] = resets_in_seconds


def _extract_upstream_message(data: Mapping[str, JsonValue]) -> str | None:
    for key in ("message", "detail", "error"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


async def _error_payload_from_raw_body(resp: ErrorResponse, body: bytes) -> OpenAIErrorEnvelope:
    try:
        data: object | None = json.loads(body)
        text = None
    except Exception:
        data = None
        text = body.decode("utf-8", errors="replace")
    return _error_payload_from_response_body(resp, data=data, text=text)


def _normalize_sse_data_line(line: str) -> str:
    if not line.startswith("data:"):
        return line
    data = line[5:].strip()
    if not data or data == "[DONE]":
        return line
    try:
        payload = json.loads(data)
    except json.JSONDecodeError:
        return line
    if not isinstance(payload, dict):
        return line
    event_type = payload.get("type")
    if isinstance(event_type, str) and event_type in _SSE_EVENT_TYPE_ALIASES:
        payload["type"] = _SSE_EVENT_TYPE_ALIASES[event_type]
        return f"data: {json.dumps(payload, ensure_ascii=True, separators=(',', ':'))}"
    return line


def _normalize_sse_event_type_line(line: str) -> str:
    if not line.startswith("event:"):
        return line
    value = line[6:]
    if value.startswith(" "):
        value = value[1:]
    normalized_type = _SSE_EVENT_TYPE_ALIASES.get(value)
    if normalized_type is None:
        return line
    return f"event: {normalized_type}"


def _normalize_multi_data_sse_block(
    event_block: str,
    lines: list[str],
    line_separator: str,
    terminator: str,
) -> str:
    # Fragments of a payload split across multiple `data:` lines are not
    # individually decodable, so alias detection must run on the combined
    # payload (the SSE spec joins data-line values with "\n"). Decode it
    # before touching the `event:` framing line so both surfaces are
    # rewritten together; if the combined payload cannot be decoded, leave
    # the whole block — framing line included — untouched rather than
    # emitting a partially rewritten frame.
    payload = parse_sse_data_json(event_block)
    if payload is None:
        return event_block

    data_replacement: str | None = None
    event_type = payload.get("type")
    if isinstance(event_type, str) and event_type in _SSE_EVENT_TYPE_ALIASES:
        payload["type"] = _SSE_EVENT_TYPE_ALIASES[event_type]
        data_replacement = f"data: {json.dumps(payload, ensure_ascii=True, separators=(',', ':'))}"

    normalized_lines: list[str] = []
    changed = False
    data_line_emitted = False
    for line in lines:
        if line.startswith("data:"):
            if data_replacement is None:
                normalized_lines.append(line)
            elif not data_line_emitted:
                # The rewritten payload re-serializes compactly, so the
                # fragments collapse into one canonical `data:` line.
                normalized_lines.append(data_replacement)
                data_line_emitted = True
                changed = True
            continue
        normalized_line = _normalize_sse_event_type_line(line)
        if normalized_line != line:
            changed = True
        normalized_lines.append(normalized_line)
    if not changed:
        return event_block

    normalized = line_separator.join(normalized_lines)
    if terminator:
        return normalized + terminator
    return normalized


def _normalize_sse_event_block(event_block: str) -> str:
    if isinstance(event_block, NativeResponsesEvent) and not event_block.python_normalization:
        return event_block
    if not event_block:
        return event_block

    if not any(marker in event_block for marker in _SSE_EVENT_TYPE_ALIAS_MARKERS):
        return event_block

    if event_block.endswith("\r\n\r\n"):
        line_separator = "\r\n"
        terminator = "\r\n\r\n"
        body = event_block[: -len(terminator)]
    elif event_block.endswith("\n\n"):
        line_separator = "\n"
        terminator = "\n\n"
        body = event_block[: -len(terminator)]
    elif event_block.endswith("\r\r"):
        line_separator = "\r"
        terminator = "\r\r"
        body = event_block[: -len(terminator)]
    else:
        line_separator = "\r\n" if "\r\n" in event_block else "\n"
        terminator = ""
        body = event_block

    lines = _SSE_LINE_BOUNDARY_RE.split(body)
    if not lines:
        return event_block

    if sum(1 for line in lines if line.startswith("data:")) > 1:
        return _normalize_multi_data_sse_block(event_block, lines, line_separator, terminator)

    normalized_lines: list[str] = []
    changed = False
    for line in lines:
        # Rewrite both surfaces of a legacy alias: the JSON payload's `type`
        # and the SSE `event:` framing line. Rewriting only the data line
        # would emit mismatched framing when the block is relayed verbatim
        # downstream instead of being re-serialized.
        normalized_line = _normalize_sse_event_type_line(_normalize_sse_data_line(line))
        if normalized_line != line:
            changed = True
        normalized_lines.append(normalized_line)
    if not changed:
        return event_block

    normalized = line_separator.join(normalized_lines)
    if terminator:
        return normalized + terminator
    return normalized


def _normalize_stream_event_payload(payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
    event_type = payload.get("type")
    if isinstance(event_type, str) and event_type in _SSE_EVENT_TYPE_ALIASES:
        normalized = dict(payload)
        normalized["type"] = _SSE_EVENT_TYPE_ALIASES[event_type]
        return normalized
    # Error-envelope schema validation is the only pydantic work on this hot
    # path: classify from the parsed dict first and validate only error-shaped
    # frames (``type == "error"`` or a top-level ``error`` envelope) so delta
    # frames never reach the pydantic adapter.
    if classify_event_type(payload) == "error" or isinstance(payload.get("error"), dict):
        error = parse_error_payload(payload)
        if error is not None:
            detail = error.model_dump(exclude_none=True)
            event = response_failed_event(
                _normalize_error_code(detail.get("code"), detail.get("type")),
                detail.get("message", "Upstream websocket error"),
                error_type=detail.get("type") or "server_error",
                response_id=get_request_id(),
                error_param=detail.get("param"),
            )
            _copy_quota_error_metadata(event["response"]["error"], detail)
            return cast(dict[str, JsonValue], event)
        if event_type == "error":
            message = _extract_upstream_message(payload) or "Upstream websocket error"
            code = payload.get("code")
            error_type = payload.get("error_type") or payload.get("type")
            normalized_code = _normalize_error_code(
                code if isinstance(code, str) else None,
                error_type if isinstance(error_type, str) else None,
            )
            if not isinstance(code, str) and normalized_code == "error":
                normalized_code = "upstream_error"
            return cast(
                dict[str, JsonValue],
                response_failed_event(
                    normalized_code,
                    message,
                    error_type=error_type if isinstance(error_type, str) and error_type != "error" else "server_error",
                    response_id=get_request_id(),
                ),
            )
    return payload


def _format_normalized_stream_event(
    payload: dict[str, JsonValue], normalized: dict[str, JsonValue], *, source_block: str | None = None
) -> str:
    block = format_sse_event(normalized)
    is_upstream_keepalive = payload.get("type") == "codex.keepalive" or (
        source_block is not None
        and (
            isinstance(source_block, ParsedSseBlock)
            and source_block.is_upstream_keepalive
            or extract_sse_event_type(source_block) == "codex.keepalive"
        )
    )
    # Error normalization creates a local response ID, but upstream activity occurred.
    response_id_is_local = normalized is not payload and normalized.get("type") == "response.failed"
    if response_id_is_local or is_upstream_keepalive:
        return ParsedSseBlock(
            block, normalized, response_id_is_local=response_id_is_local, is_upstream_keepalive=is_upstream_keepalive
        )
    return block


def _normalize_stream_payload_for_http_block(
    event_block: str,
    *,
    enforce_openai_sdk_contract: bool = True,
) -> tuple[str, str | None]:
    if isinstance(event_block, NativeResponsesEvent) and not event_block.python_normalization:
        return event_block, event_block.event_type
    # Cheap path for the dominant delta traffic: a canonically framed block
    # exposes its event type on the `event:` line, so no JSON parse is needed.
    # Full parsing remains for `error` frames and any block carrying an
    # `"error"` substring (the SDK-contract rewrite in
    # `_normalize_stream_event_payload` keys off a top-level error envelope),
    # legacy alias types (rewritten payloads), and non-canonical or data-only
    # framing (the event type then comes from the payload itself).
    cheap_event_type = sse_event_type_from_block(event_block)
    if (
        cheap_event_type is not None
        and cheap_event_type != "error"
        and cheap_event_type not in _SSE_EVENT_TYPE_ALIASES
        and '"error"' not in event_block
    ):
        return event_block, cheap_event_type
    if not enforce_openai_sdk_contract:
        payload = parse_sse_data_json(event_block)
        if payload is None:
            return event_block, None
        event_type = payload.get("type")
        return event_block, event_type if isinstance(event_type, str) else None

    payload = parse_sse_data_json(event_block)
    if payload is None:
        return event_block, None
    normalized = _normalize_stream_event_payload(payload)
    if normalized is payload:
        event_type = normalized.get("type")
        return event_block, event_type if isinstance(event_type, str) else None
    normalized_type = normalized.get("type")
    event_type = normalized_type if isinstance(normalized_type, str) else None
    return _format_normalized_stream_event(payload, normalized, source_block=event_block), event_type


def _non_streaming_response_event(payload: JsonValue) -> tuple[str, str]:
    """Adapt one HTTP JSON Response to the service's internal event contract."""
    if not is_json_mapping(payload):
        raise ProxyResponseError(
            502,
            openai_error(
                "invalid_upstream_response",
                "Upstream returned a non-object Responses payload",
                error_type="server_error",
            ),
        )
    response = dict(payload)
    status = response.get("status")
    if status == "failed":
        event_type = "response.failed"
    elif status == "incomplete":
        event_type = "response.incomplete"
    elif status in {"queued", "in_progress"}:
        event_type = f"response.{status}"
    else:
        event_type = "response.completed"
    return format_sse_event({"type": event_type, "response": response}), event_type


def _to_websocket_upstream_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme == "https":
        scheme = "wss"
    elif parsed.scheme == "http":
        scheme = "ws"
    else:
        scheme = parsed.scheme
    return urlunparse((scheme, parsed.netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))


# The upstream stream transport is dashboard-owned; the proxy service resolves
# the operator's choice and passes it as ``transport_override``. Callers that
# do not pass one (warmup probes, bridge owner forwarding) get "auto".
_DEFAULT_UPSTREAM_STREAM_TRANSPORT = "auto"


def _configured_stream_transport(
    *,
    transport: str,
    transport_override: str | None = None,
) -> str:
    return transport_override if transport_override is not None else transport


def _has_native_codex_transport_headers(headers: Mapping[str, str]) -> bool:
    normalized = {key.lower(): value for key, value in headers.items()}
    originator = normalized.get("originator")
    if _is_native_codex_originator(originator):
        return True
    return any(key in normalized for key in _NATIVE_CODEX_STREAM_HEADER_KEYS)


def _is_native_codex_originator(originator: str | None) -> bool:
    if originator is None:
        return False
    stripped = originator.strip()
    if not stripped:
        return False
    return stripped in _NATIVE_CODEX_ORIGINATORS


def _payload_uses_image_generation_tool(payload: Mapping[str, JsonValue]) -> bool:
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return False
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool_type = tool.get("type")
        if tool_type == "image_generation":
            return True
    return False


def _payload_uses_responses_lite(payload: Mapping[str, JsonValue]) -> bool:
    input_value = payload.get("input")
    if not isinstance(input_value, list):
        return False
    return any(is_json_mapping(item) and item.get("type") == "additional_tools" for item in input_value)


def _client_metadata_uses_responses_lite(client_metadata: Mapping[str, JsonValue]) -> bool:
    return any(
        key.lower() == CODEX_RESPONSES_LITE_WEBSOCKET_METADATA_KEY
        and isinstance(value, str)
        and value.strip().lower() == "true"
        for key, value in client_metadata.items()
    )


def _payload_has_responses_lite_websocket_marker(payload: Mapping[str, JsonValue]) -> bool:
    raw_metadata = payload.get("client_metadata")
    return is_json_mapping(raw_metadata) and _client_metadata_uses_responses_lite(raw_metadata)


def _finalize_responses_lite_reasoning_context(
    payload: dict[str, JsonValue],
    *,
    responses_lite: bool,
) -> None:
    if not responses_lite:
        return
    # Lite requires both all-turns reasoning and serialized tool calls.
    # Apply this only after the existing body/trusted-marker classification.
    payload["parallel_tool_calls"] = False
    raw_reasoning = payload.get("reasoning")
    if raw_reasoning is not None and not is_json_mapping(raw_reasoning):
        return
    reasoning = dict(raw_reasoning) if is_json_mapping(raw_reasoning) else {}
    reasoning["context"] = "all_turns"
    payload["reasoning"] = reasoning


def _normalize_responses_lite_websocket_client_metadata(
    payload: Mapping[str, JsonValue],
    client_metadata: Mapping[str, JsonValue],
    *,
    preserve_existing: bool = False,
) -> dict[str, JsonValue]:
    normalized = dict(client_metadata)
    existing_marker = _client_metadata_uses_responses_lite(normalized)
    for key in tuple(normalized):
        if key.lower() == CODEX_RESPONSES_LITE_WEBSOCKET_METADATA_KEY:
            del normalized[key]
    if _payload_uses_responses_lite(payload) or (preserve_existing and existing_marker):
        normalized[CODEX_RESPONSES_LITE_WEBSOCKET_METADATA_KEY] = "true"
    return normalized


def _strip_responses_lite_websocket_client_metadata(
    payload: dict[str, JsonValue],
) -> None:
    raw_metadata = payload.get("client_metadata")
    client_metadata = dict(raw_metadata) if is_json_mapping(raw_metadata) else {}
    for key in tuple(client_metadata):
        if key.lower() == CODEX_RESPONSES_LITE_WEBSOCKET_METADATA_KEY:
            del client_metadata[key]
    if client_metadata:
        payload["client_metadata"] = client_metadata
    else:
        payload.pop("client_metadata", None)


def _set_responses_lite_websocket_client_metadata(
    payload: dict[str, JsonValue],
) -> None:
    raw_metadata = payload.get("client_metadata")
    client_metadata = dict(raw_metadata) if is_json_mapping(raw_metadata) else {}
    normalized = _normalize_responses_lite_websocket_client_metadata(
        payload,
        client_metadata,
    )
    if normalized:
        payload["client_metadata"] = normalized
    else:
        payload.pop("client_metadata", None)


def _apply_responses_lite_http_header(
    headers: dict[str, str],
    payload: Mapping[str, JsonValue],
    *,
    preferred_order: Sequence[str] | None = None,
) -> None:
    if _payload_uses_responses_lite(payload):
        headers[CODEX_RESPONSES_LITE_HEADER] = "true"
    if preferred_order is not None:
        _reorder_headers_like(headers, preferred_order)


def _ws_transport_payload_budget_bytes(max_sse_event_bytes: int | None = None) -> int:
    # Subtract 2 MiB headroom for control frames + envelope.
    frame_bytes = MAX_SSE_EVENT_BYTES if max_sse_event_bytes is None else max_sse_event_bytes
    return max(1 * 1024 * 1024, frame_bytes - _WEBSOCKET_TRANSPORT_HEADROOM_BYTES)


def _resolve_stream_transport(
    *,
    transport: str,
    transport_override: str | None,
    model: str | None,
    headers: Mapping[str, str],
    has_image_generation_tool: bool = False,
    payload_size_estimate_bytes: int | None = None,
) -> str:
    configured = _configured_stream_transport(transport=transport, transport_override=transport_override)
    if configured == "websocket":
        return "websocket"
    if configured == "http":
        return "http"
    if payload_size_estimate_bytes is not None and payload_size_estimate_bytes > _ws_transport_payload_budget_bytes():
        return "http"
    if has_image_generation_tool:
        return "http"
    if _has_native_codex_transport_headers(headers):
        return "websocket"

    registry = get_model_registry()
    prefers_websockets = getattr(registry, "prefers_websockets", None)
    if callable(prefers_websockets):
        if prefers_websockets(model):
            return "websocket"
        return "http"

    snapshot = registry.get_snapshot()
    if snapshot is None or not isinstance(model, str):
        return "http"
    upstream_model = snapshot.models.get(model)
    if upstream_model and upstream_model.prefer_websockets:
        return "websocket"
    return "http"


def _should_fallback_to_http_after_websocket_handshake_error(
    transport_mode: str,
    exc: aiohttp.WSServerHandshakeError,
) -> bool:
    if transport_mode != "auto":
        return False
    if exc.status in _AUTO_WEBSOCKET_HANDSHAKE_FALLBACK_STATUSES:
        return True
    # Body evidence is transport-dependent: the raw-handshake opener in
    # ``_open_upstream_websocket`` raises with ``message`` set to the response
    # body, so the HTML challenge markers can match there, while aiohttp's own
    # ``ws_connect`` raises with a fixed handshake diagnostic (for example
    # "Invalid response status"), leaving ``cf-mitigated: challenge`` as the
    # only effective evidence on that path. Both stay fail-closed on a miss.
    return _is_upstream_edge_challenge(
        exc.status,
        headers=getattr(exc, "headers", None),
        body=exc.message or str(exc),
    )


def _should_fallback_to_http_after_websocket_status(transport_mode: str, status: int | None) -> bool:
    return transport_mode == "auto" and status in _AUTO_WEBSOCKET_HANDSHAKE_FALLBACK_STATUSES


def _should_fallback_to_http_after_codex_transport_error(transport_mode: str, exc: CodexTransportError) -> bool:
    """Whether a routed websocket handshake failure may retry over HTTP.

    The routed opener sanitizes handshake failures into ``CodexTransportError``
    but preserves the response headers and handshake diagnostic, so an
    evidence-backed Cloudflare edge challenge keeps its classification here
    instead of degrading into a terminal 403. Routed challenges stay
    in-request evidence only: they must not arm the instance-wide
    transport-failure marker because routed egress is route/account-scoped.
    """

    if _should_fallback_to_http_after_websocket_status(transport_mode, exc.status_code):
        return True
    if transport_mode != "auto":
        return False
    return _is_upstream_edge_challenge(
        exc.status_code,
        headers=exc.handshake_headers,
        body=exc.handshake_message,
    )


def _collect_lowercase_header_values(headers: Mapping[str, str] | None) -> dict[str, list[str]]:
    """Collect every value per lowercased header name, tolerating duplicates.

    The direct-connect handshake path hands us ``websockets.datastructures.Headers``,
    whose ``items()`` raises ``MultipleValuesError`` for any repeated header —
    and real Cloudflare challenge responses routinely carry multiple
    ``Set-Cookie`` values. Prefer the duplicate-safe ``raw_items()`` iterator
    when the mapping provides one; plain dicts and multidicts iterate cleanly.
    """

    if headers is None:
        return {}
    raw_items = getattr(headers, "raw_items", None)
    items = raw_items() if callable(raw_items) else headers.items()
    collected: dict[str, list[str]] = {}
    for key, value in items:
        collected.setdefault(str(key).lower(), []).append(str(value).lower())
    return collected


def _is_upstream_edge_challenge(
    status: int | None,
    *,
    headers: Mapping[str, str] | None = None,
    body: str | bytes | bytearray | None = None,
) -> bool:
    """Return whether a 403 is an explicit browser/edge challenge response.

    A bare 403 is intentionally not enough: application permission errors,
    the local IP firewall, and ordinary reverse-proxy denials must retain their
    existing fail-closed behavior. Cloudflare's ``cf-mitigated: challenge``
    marker is authoritative; the body heuristic is accepted only when the
    response also identifies Cloudflare and HTML content.
    """

    if status != 403:
        return False
    normalized_headers = _collect_lowercase_header_values(headers)
    if any(value == "challenge" for value in normalized_headers.get("cf-mitigated", ())):
        return True
    if not any("cloudflare" in value for value in normalized_headers.get("server", ())):
        return False
    if not any("html" in value for value in normalized_headers.get("content-type", ())):
        return False
    if isinstance(body, (bytes, bytearray)):
        body_text = bytes(body[: 16 * 1024]).decode("utf-8", errors="replace")
    else:
        body_text = (body or "")[: 16 * 1024]
    lowered_body = body_text.lower()
    return any(marker in lowered_body for marker in _EDGE_CHALLENGE_BODY_MARKERS)


async def _open_upstream_websocket(
    *,
    session: aiohttp.ClientSession,
    url: str,
    headers: Mapping[str, str],
    connect_timeout_seconds: float,
    max_msg_size: int,
    account_id: str | None = None,
    hold_half_open_probe: bool = False,
) -> tuple[AsyncContextManager[aiohttp.ClientWebSocketResponse], aiohttp.ClientWebSocketResponse]:
    settings = get_settings()
    circuit_breaker = _account_circuit_breaker(account_id, settings)
    is_probe = False
    if circuit_breaker is not None:
        is_probe = await circuit_breaker.pre_call_check()
    probe_transferred = False

    request_obj = getattr(session, "request", None)
    if not callable(request_obj):
        try:
            websocket_cm = session.ws_connect(
                url,
                headers=headers,
                receive_timeout=None,
                autoping=True,
                autoclose=True,
                max_msg_size=max_msg_size,
            )
            websocket = await asyncio.wait_for(websocket_cm.__aenter__(), timeout=connect_timeout_seconds)
            if hold_half_open_probe and is_probe and circuit_breaker is not None:
                _bind_half_open_probe(websocket, circuit_breaker)
                probe_transferred = True
            return websocket_cm, websocket
        except Exception as exc:
            if circuit_breaker is not None:
                await _record_account_circuit_breaker_failure(circuit_breaker, exc)
            raise
        finally:
            # Only a successfully opened websocket can own a held probe. A
            # failed connect must release it so recovery can make another try.
            if is_probe and circuit_breaker is not None and not probe_transferred:
                await circuit_breaker.release_half_open_probe()
    request = cast(Callable[..., Awaitable[aiohttp.ClientResponse]], request_obj)

    request_headers = CIMultiDict(headers)
    request_headers.setdefault(hdrs.UPGRADE, "websocket")
    request_headers.setdefault(hdrs.CONNECTION, "Upgrade")
    request_headers.setdefault(hdrs.SEC_WEBSOCKET_VERSION, "13")
    sec_key = base64.b64encode(os.urandom(16)).decode()
    request_headers[hdrs.SEC_WEBSOCKET_KEY] = sec_key

    timeout = aiohttp.ClientTimeout(total=connect_timeout_seconds, sock_connect=connect_timeout_seconds)
    try:
        try:
            resp = await request(
                hdrs.METH_GET,
                url,
                headers=request_headers,
                timeout=timeout,
                read_until_eof=False,
            )
        except Exception as exc:
            if circuit_breaker is not None:
                await _record_account_circuit_breaker_failure(circuit_breaker, exc)
            raise

        async def _raise_handshake_error(message: str) -> None:
            body_text = ""
            try:
                body_text = (await resp.text()).strip()
            except Exception:
                body_text = ""
            raise aiohttp.WSServerHandshakeError(
                resp.request_info,
                resp.history,
                message=body_text or message,
                status=resp.status,
                headers=resp.headers,
            )

        _cb_recorded = False
        try:
            if circuit_breaker is not None:
                if resp.status >= 500:
                    await circuit_breaker._record_failure(Exception(f"WebSocket handshake failed: HTTP {resp.status}"))
                    _cb_recorded = True
                elif resp.status != 101:
                    await circuit_breaker._record_success()
                    _cb_recorded = True

            if resp.status != 101:
                await _raise_handshake_error("Invalid response status")

            if resp.headers.get(hdrs.UPGRADE, "").lower() != "websocket":
                await _raise_handshake_error("Invalid upgrade header")

            if resp.headers.get(hdrs.CONNECTION, "").lower() != "upgrade":
                await _raise_handshake_error("Invalid connection header")

            response_key = resp.headers.get(hdrs.SEC_WEBSOCKET_ACCEPT, "")
            expected_key = base64.b64encode(hashlib.sha1(sec_key.encode() + WS_KEY).digest()).decode()
            if response_key != expected_key:
                await _raise_handshake_error("Invalid challenge response")

            conn = resp.connection
            assert conn is not None
            conn_proto = conn.protocol
            assert conn_proto is not None
            conn_proto.read_timeout = None

            transport = conn.transport
            assert transport is not None
            reader = WebSocketDataQueue(conn_proto, 2**16, loop=session._loop)
            parser = WebSocketReader(reader, max_msg_size, compress=False, decode_text=True)
            conn_proto.set_parser(parser, reader)
            writer = WebSocketWriter(conn_proto, transport, use_mask=True, compress=0, notakeover=False)
        except BaseException as exc:
            if circuit_breaker is not None and not _cb_recorded and isinstance(exc, Exception):
                _cb_recorded = await _record_account_circuit_breaker_failure(circuit_breaker, exc)
            resp.close()
            raise

        websocket = session._ws_response_class(
            reader,
            writer,
            None,
            resp,
            DEFAULT_WS_CLIENT_TIMEOUT,
            True,
            True,
            session._loop,
            heartbeat=None,
            compress=0,
            client_notakeover=False,
        )
        if hold_half_open_probe and is_probe and circuit_breaker is not None:
            _bind_half_open_probe(websocket, circuit_breaker)
            probe_transferred = True
        return websocket, websocket
    finally:
        if is_probe and circuit_breaker is not None and not probe_transferred:
            await circuit_breaker.release_half_open_probe()


async def _stream_websocket_events(
    websocket: aiohttp.ClientWebSocketResponse,
    *,
    idle_timeout_seconds: float,
    total_timeout_seconds: float | None,
    max_event_bytes: int,
    enforce_openai_sdk_contract: bool = True,
) -> AsyncIterator[tuple[str, str | None]]:
    """Yield ``(sse_block, event_type)`` pairs.

    The event type is extracted from the payload parsed once here so that
    downstream consumers never re-decode the formatted block.
    """
    deadline = None if total_timeout_seconds is None else time.monotonic() + total_timeout_seconds

    while True:
        timeout_seconds = idle_timeout_seconds
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            timeout_seconds = min(timeout_seconds, remaining)

        try:
            message = await asyncio.wait_for(websocket.receive(), timeout=timeout_seconds)
        except asyncio.TimeoutError as exc:
            if deadline is not None and deadline - time.monotonic() <= 0:
                raise
            raise StreamIdleTimeoutError() from exc

        if message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED}:
            break
        if message.type == aiohttp.WSMsgType.ERROR:
            exc = websocket.exception()
            if exc is None and isinstance(message.data, BaseException):
                exc = message.data
            raise exc or aiohttp.ClientError("Upstream websocket error")
        if message.type not in {aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY}:
            continue

        if message.type == aiohttp.WSMsgType.TEXT:
            text = message.data
        else:
            text = message.data.decode("utf-8", errors="replace")
        text_bytes = text.encode("utf-8")
        if len(text_bytes) > max_event_bytes:
            raise StreamEventTooLargeError(len(text_bytes), max_event_bytes)

        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        normalized = payload if not enforce_openai_sdk_contract else _normalize_stream_event_payload(payload)
        raw_event_type = normalized.get("type")
        event_type = raw_event_type if isinstance(raw_event_type, str) else None
        yield _format_normalized_stream_event(payload, normalized), event_type
        if event_type is not None and _is_response_stream_terminal_event_type(
            event_type,
            enforce_openai_sdk_contract=enforce_openai_sdk_contract,
        ):
            break


async def _stream_codex_websocket_events(
    websocket: Any,
    *,
    idle_timeout_seconds: float,
    total_timeout_seconds: float | None,
    max_event_bytes: int,
    enforce_openai_sdk_contract: bool = True,
) -> AsyncIterator[tuple[str, str | None]]:
    """Yield ``(sse_block, event_type)`` pairs; see ``_stream_websocket_events``."""
    deadline = None if total_timeout_seconds is None else time.monotonic() + total_timeout_seconds

    while True:
        timeout_seconds = idle_timeout_seconds
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError
            timeout_seconds = min(timeout_seconds, remaining)

        try:
            msg = await asyncio.wait_for(websocket.receive(), timeout=timeout_seconds)
        except asyncio.TimeoutError as exc:
            if deadline is not None and deadline - time.monotonic() <= 0:
                raise
            raise StreamIdleTimeoutError() from exc

        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
            break
        if msg.type == aiohttp.WSMsgType.ERROR:
            exc = websocket.exception()
            if exc is None and isinstance(msg.data, BaseException):
                exc = msg.data
            exc = exc or aiohttp.ClientError("Upstream websocket error")
            raise CodexTransportError(
                codex_transport_error_message("websocket stream", None, exc),
                error_code=process_network_error_code(
                    exc,
                    fallback="upstream_unavailable",
                    include_permanent_dns=False,
                ),
            ) from exc
        if msg.type == aiohttp.WSMsgType.TEXT:
            text = msg.data if isinstance(msg.data, str) else str(msg.data)
        elif msg.type == aiohttp.WSMsgType.BINARY:
            text = msg.data.decode("utf-8", errors="replace") if isinstance(msg.data, bytes) else str(msg.data)
        else:
            text = str(msg.data) if msg.data is not None else ""
        text_bytes = text.encode("utf-8")
        if len(text_bytes) > max_event_bytes:
            raise StreamEventTooLargeError(len(text_bytes), max_event_bytes)

        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        normalized = payload if not enforce_openai_sdk_contract else _normalize_stream_event_payload(payload)
        raw_event_type = normalized.get("type")
        event_type = raw_event_type if isinstance(raw_event_type, str) else None
        yield _format_normalized_stream_event(payload, normalized), event_type
        if event_type is not None and _is_response_stream_terminal_event_type(
            event_type,
            enforce_openai_sdk_contract=enforce_openai_sdk_contract,
        ):
            break


async def _close_unmanaged_websocket(websocket: Any | None) -> None:
    if websocket is None:
        return
    close = getattr(websocket, "close", None)
    if not callable(close):
        return
    result = close()
    if asyncio.iscoroutine(result):
        await result


def _compact_json_dumps(obj: JsonValue) -> str:
    """Serialize exactly what the in-flight byte budget measures.

    The estimator and ``_prepare_websocket_response_create_payload`` both
    measure compact JSON (``ensure_ascii=True``, no separator spaces); the
    send path must use the same representation or the ledger undercounts
    the bytes actually sent.
    """
    return json.dumps(obj, ensure_ascii=True, separators=(",", ":"))


async def _stream_responses_via_websocket(
    *,
    payload_dict: JsonObject,
    protected_agent_control_output_occurrences: Mapping[tuple[str, str], tuple[bool, ...]] | None = None,
    url: str,
    headers: Mapping[str, str],
    client_session: aiohttp.ClientSession,
    effective_total_timeout: float,
    effective_connect_timeout: float,
    effective_idle_timeout: float,
    max_event_bytes: int,
    raise_for_status: bool,
    account_id: str | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = True,
    enforce_openai_sdk_contract: bool = True,
    log_upstream_payload: bool = False,
) -> AsyncGenerator[tuple[str, str | None], None]:
    """Yield ``(sse_block, event_type)`` pairs from the upstream websocket."""
    websocket_url = _to_websocket_upstream_url(url)
    request_started_at = time.monotonic()
    # Bound aggregate in-flight bytes before the payload copies are made
    # (issue #2688): the per-request cap alone still lets N concurrent large
    # requests OOM the proxy. The lease is released synchronously on every
    # exit: the prepare/connect handlers below (including cancellation,
    # which is not an Exception) and the stream cleanup ``finally``, which
    # releases before any awaited cleanup runs. A lease dropped without
    # release frees its bytes on garbage collection instead.
    bytes_lease = _acquire_response_create_in_flight_bytes(_estimate_response_create_bytes(payload_dict))
    try:
        if log_upstream_payload:
            # The trace copy is made only once the request is admitted, so a
            # refused request never pays for a full serialization here: the
            # outer function no longer serializes the websocket payload
            # upfront for tracing. A failure here releases the lease in the
            # handler below instead of holding it until garbage collection.
            _maybe_log_upstream_request_payload(
                kind="responses",
                url=url,
                payload_json=json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":")),
            )
        request_payload, payload_size = _prepare_websocket_response_create_payload(
            payload_dict,
            protected_agent_control_output_occurrences=protected_agent_control_output_occurrences,
        )
        # Keep at least the unslimmed reservation while the stream retains
        # references to the original payload (``payload_dict`` here and
        # ``http_payload_dict``/``websocket_payload_dict`` in the outer
        # function). If ``prepare`` grew the payload (e.g. adding ``type``),
        # charge the larger size; if slimming shrank it, keep holding the
        # unslimmed bytes until stream exit.
        retained_bytes = max(bytes_lease.held_bytes, payload_size)
        if not bytes_lease.adjust(retained_bytes):
            raise _response_create_in_flight_budget_error(retained_bytes)
    except Exception:
        bytes_lease.release()
        raise
    websocket_cm: AsyncContextManager[aiohttp.ClientWebSocketResponse] | None = None
    websocket: aiohttp.ClientWebSocketResponse | None = None
    circuit_breaker = None
    lifecycle_recorded = False
    seen_terminal = False
    settings = get_settings()
    circuit_breaker = _account_circuit_breaker(account_id, settings)

    async def _record_lifecycle_success() -> None:
        nonlocal lifecycle_recorded
        if circuit_breaker is None or lifecycle_recorded:
            return
        await circuit_breaker._record_success()
        lifecycle_recorded = True

    async def _record_lifecycle_failure(exc: Exception) -> None:
        nonlocal lifecycle_recorded
        if circuit_breaker is None or lifecycle_recorded:
            return
        await _record_account_circuit_breaker_failure(circuit_breaker, exc)
        lifecycle_recorded = True

    connect_timeout_seconds = min(
        effective_connect_timeout,
        _remaining_total_timeout(effective_total_timeout, request_started_at, time.monotonic())
        or effective_connect_timeout,
    )
    owns_codex_client = False
    websocket_context: Any | None = None
    active_codex_client: CodexClient | None = None
    if route is not None:
        owns_codex_client = codex_client is None
        active_codex_client = codex_client or CodexClient(create_codex_session())
        try:
            opener = getattr(active_codex_client, "open_ws_with_route_metadata", None)
            if callable(opener):
                try:
                    result = await opener(
                        websocket_url,
                        route=route,
                        headers=headers,
                        timeout=connect_timeout_seconds,
                        max_msg_size=max_event_bytes,
                    )
                except CodexTransportError as exc:
                    _record_transport_error_route(route_trace, exc)
                    raise
                websocket = result.websocket
                websocket_context = result.context
                if route_trace is not None:
                    route_trace.record(route=result.route, fallback_used=result.fallback_used)
            else:
                websocket_context = await active_codex_client.ws_connect(
                    websocket_url,
                    route=route,
                    headers=headers,
                    timeout=connect_timeout_seconds,
                    max_msg_size=max_event_bytes,
                )
                websocket = (
                    await websocket_context.__aenter__()
                    if hasattr(websocket_context, "__aenter__")
                    else websocket_context
                )
                if route_trace is not None:
                    route_trace.record(route=route, fallback_used=False)
                if not hasattr(websocket_context, "__aenter__"):
                    websocket_context = None
        except Exception as exc:
            bytes_lease.release()
            await _record_lifecycle_failure(exc)
            if owns_codex_client:
                await active_codex_client.close()
            error_code = (
                exc.error_code
                if isinstance(exc, CodexTransportError) and exc.error_code is not None
                else process_network_error_code(
                    exc,
                    fallback="upstream_unavailable",
                    include_permanent_dns=False,
                )
            )
            if error_code == PROCESS_NETWORK_UNAVAILABLE_CODE and not (
                isinstance(exc, CodexTransportError) and exc.retryable_same_contract
            ):
                raise CodexTransportError(
                    codex_transport_error_message("websocket connect", route.endpoint_id, exc),
                    status_code=exc.status_code if isinstance(exc, CodexTransportError) else None,
                    error_code=error_code,
                    retryable_same_contract=True,
                ) from exc
            raise
        except BaseException:
            # CancelledError is not an Exception: without this the lease
            # would stay held until the lease is garbage-collected.
            bytes_lease.release()
            raise
    else:
        try:
            websocket_cm, websocket = await _open_upstream_websocket(
                session=client_session,
                url=websocket_url,
                headers=headers,
                connect_timeout_seconds=connect_timeout_seconds,
                max_msg_size=max_event_bytes,
                account_id=account_id,
                hold_half_open_probe=True,
            )
        except Exception as exc:
            bytes_lease.release()
            error_code = process_network_error_code(
                exc,
                fallback="upstream_unavailable",
                include_permanent_dns=not is_proxy_endpoint_failure(exc),
            )
            if error_code == PROCESS_NETWORK_UNAVAILABLE_CODE:
                raise CodexTransportError(
                    codex_transport_error_message("websocket connect", None, exc),
                    error_code=error_code,
                    retryable_same_contract=True,
                ) from exc
            raise
        except BaseException:
            # CancelledError is not an Exception: without this the lease
            # would stay held until the lease is garbage-collected.
            bytes_lease.release()
            raise

    try:
        send_json = getattr(websocket, "send_json", None)
        remaining_total_timeout = _remaining_total_timeout(
            effective_total_timeout,
            request_started_at,
            time.monotonic(),
        )
        archive_json(
            direction="codex_to_server",
            kind="responses",
            transport="websocket",
            payload=request_payload,
            account_id=account_id,
            method="GET",
            url=websocket_url,
            headers=headers,
            extra={"frame_type": "text"},
        )
        if callable(send_json):
            # Send exactly the compact serialization the budget measures:
            # aiohttp's default json.dumps adds separator spaces, so the
            # ledger would undercount the bytes actually sent.
            await asyncio.wait_for(
                cast(Callable[..., Awaitable[None]], send_json)(request_payload, dumps=_compact_json_dumps),
                timeout=remaining_total_timeout,
            )
        elif route is not None:
            payload_text = json.dumps(request_payload, ensure_ascii=True, separators=(",", ":"))
            send_str = getattr(websocket, "send_str", None)
            if callable(send_str):
                send_result = send_str(payload_text)
                if asyncio.iscoroutine(send_result):
                    await asyncio.wait_for(send_result, timeout=remaining_total_timeout)
            else:
                send_bytes = getattr(websocket, "send_bytes")
                send_result = send_bytes(payload_text.encode())
                if asyncio.iscoroutine(send_result):
                    await asyncio.wait_for(send_result, timeout=remaining_total_timeout)
        else:
            await asyncio.wait_for(
                websocket.send_str(json.dumps(request_payload, ensure_ascii=True, separators=(",", ":"))),
                timeout=remaining_total_timeout,
            )
        remaining_total_timeout = _remaining_total_timeout(
            effective_total_timeout,
            request_started_at,
            time.monotonic(),
        )
        event_iter = (
            _stream_codex_websocket_events(
                websocket,
                idle_timeout_seconds=effective_idle_timeout,
                total_timeout_seconds=remaining_total_timeout,
                max_event_bytes=max_event_bytes,
                enforce_openai_sdk_contract=enforce_openai_sdk_contract,
            )
            if route is not None
            else _stream_websocket_events(
                websocket,
                idle_timeout_seconds=effective_idle_timeout,
                total_timeout_seconds=remaining_total_timeout,
                max_event_bytes=max_event_bytes,
                enforce_openai_sdk_contract=enforce_openai_sdk_contract,
            )
        )
        async for event, event_type in event_iter:
            archive_text(
                direction="server_to_codex",
                kind="responses",
                transport="websocket",
                text=event,
                account_id=account_id,
                method="GET",
                url=websocket_url,
                headers=headers,
                extra={"event_format": "sse"},
            )
            if event_type is not None and _is_response_stream_terminal_event_type(
                event_type,
                enforce_openai_sdk_contract=enforce_openai_sdk_contract,
            ):
                seen_terminal = True
                await _record_lifecycle_success()
            yield event, event_type
        if not seen_terminal:
            await _record_lifecycle_failure(aiohttp.ClientError("Upstream websocket closed without terminal event"))
    except Exception as exc:
        await _record_lifecycle_failure(exc)
        raise
    finally:
        # Release synchronously first: the bytes are no longer held once
        # the stream is over, and the awaited socket/client cleanup below
        # can raise or be cancelled without stranding the reservation.
        bytes_lease.release()
        try:
            if websocket_context is not None:
                await websocket_context.__aexit__(None, None, None)
            elif websocket_cm is not None:
                await websocket_cm.__aexit__(None, None, None)
            else:
                await _close_unmanaged_websocket(websocket)
        finally:
            if owns_codex_client and active_codex_client is not None:
                await active_codex_client.close()
            await _release_bound_half_open_probe(websocket)


def _build_websocket_response_create_payload(payload_dict: JsonObject) -> JsonObject:
    request_payload: JsonObject = {
        key: value for key, value in payload_dict.items() if key not in _WEBSOCKET_RESPONSE_CREATE_EXCLUDED_FIELDS
    }
    request_payload["type"] = "response.create"
    return request_payload


def _prepare_websocket_response_create_payload(
    payload_dict: JsonObject,
    *,
    protected_agent_control_output_occurrences: Mapping[tuple[str, str], tuple[bool, ...]] | None = None,
) -> tuple[JsonObject, int]:
    """Build the upstream payload and return it with its exact serialized size.

    The size is measured here so callers do not re-serialize the payload to
    account its bytes.
    """
    request_payload = _build_websocket_response_create_payload(payload_dict)
    request_payload, corrupt_media_summary = sanitize_corrupt_inline_media_in_payload(request_payload)
    if corrupt_media_summary:
        logger.warning(
            "Sanitized corrupt inline media before upstream websocket connect request_id=%s %s",
            get_request_id(),
            corrupt_media_summary,
        )
    payload_text = json.dumps(request_payload, ensure_ascii=True, separators=(",", ":"))
    payload_size = len(payload_text.encode("utf-8"))
    if payload_size > _UPSTREAM_RESPONSE_CREATE_MAX_BYTES:
        slimmed_payload, slim_summary = _slim_response_create_payload_for_upstream(
            request_payload,
            max_bytes=_UPSTREAM_RESPONSE_CREATE_MAX_BYTES,
            protected_agent_control_output_occurrences=protected_agent_control_output_occurrences,
        )
        if slim_summary is not None:
            request_payload = slimmed_payload
            slimmed_text = json.dumps(request_payload, ensure_ascii=True, separators=(",", ":"))
            logger.warning(
                (
                    "Slimmed response.create before upstream websocket connect request_id=%s "
                    "original_bytes=%s slimmed_bytes=%s historical_tool_outputs_slimmed=%s "
                    "historical_images_slimmed=%s"
                ),
                get_request_id(),
                payload_size,
                len(slimmed_text.encode("utf-8")),
                slim_summary["historical_tool_outputs_slimmed"],
                slim_summary["historical_images_slimmed"],
            )
            payload_text = slimmed_text
            payload_size = len(payload_text.encode("utf-8"))
    if payload_size > _UPSTREAM_RESPONSE_CREATE_WARN_BYTES:
        previous_response_id = request_payload.get("previous_response_id")
        logger.warning(
            "Large response.create prepared request_id=%s bytes=%s previous_response_id=%s",
            get_request_id(),
            payload_size,
            previous_response_id if isinstance(previous_response_id, str) else None,
        )
    if payload_size <= _UPSTREAM_RESPONSE_CREATE_MAX_BYTES:
        return request_payload, payload_size
    # 400, not 413: the Codex client surfaces 400 immediately as a non-retryable
    # invalid request, while 413 burns five full-payload retries and then pins the
    # session to HTTP transport.
    input_value = request_payload.get("input")
    raise ProxyResponseError(
        400,
        _response_create_too_large_error_envelope(
            payload_size,
            _UPSTREAM_RESPONSE_CREATE_MAX_BYTES,
            hosted_screenshots=hosted_computer_screenshot_count(input_value) if isinstance(input_value, list) else 0,
        ),
        failure_phase="validation",
        failure_detail=f"response.create_bytes={payload_size}",
    )


def _response_create_too_large_error_envelope(
    actual_bytes: int,
    max_bytes: int,
    *,
    hosted_screenshots: int = 0,
) -> OpenAIErrorEnvelope:
    message = (
        "response.create is too large for upstream websocket "
        f"({actual_bytes} bytes > {max_bytes} bytes). "
        "Reduce historical images/screenshots or compact the thread."
    )
    if hosted_screenshots:
        # Slimming leaves hosted screenshots in place, so name them (#1950).
        note = hosted_computer_screenshot_note(hosted_screenshots, slimmer="codex-lb")
        message = f"{message} {note}"
    payload = openai_error("payload_too_large", message, error_type="invalid_request_error")
    payload["error"]["param"] = "input"
    return payload


def _slim_response_create_payload_for_upstream(
    payload: JsonObject,
    *,
    max_bytes: int,
    protected_agent_control_output_occurrences: Mapping[tuple[str, str], tuple[bool, ...]] | None = None,
) -> tuple[JsonObject, dict[str, int] | None]:
    input_value = payload.get("input")
    if not isinstance(input_value, list) or not input_value:
        return payload, None

    input_items = cast(list[JsonValue], deepcopy(input_value))
    preserve_from = _response_create_recent_suffix_start(input_items)
    historical = input_items[:preserve_from]
    recent = input_items[preserve_from:]

    tool_outputs_slimmed = 0
    images_slimmed = 0
    if protected_agent_control_output_occurrences is None:
        protected_agent_control_output_occurrences = _agent_control_tool_output_occurrences(input_items)
    agent_control_output_counts: dict[tuple[str, str], int] = {}

    slimmed_historical: list[JsonValue] = []
    for item in historical:
        slimmed_item, item_tool_outputs_slimmed, item_images_slimmed = _slim_historical_response_input_item(
            item,
            protected_agent_control_output_occurrences=protected_agent_control_output_occurrences,
            agent_control_output_counts=agent_control_output_counts,
        )
        tool_outputs_slimmed += item_tool_outputs_slimmed
        images_slimmed += item_images_slimmed
        slimmed_historical.append(slimmed_item)

    candidate_payload = dict(payload)
    candidate_payload["input"] = slimmed_historical + recent

    if (
        len(json.dumps(candidate_payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")) > max_bytes
        and len(recent) > 4
    ):
        older_recent = recent[:-4]
        tail_recent = recent[-4:]
        slimmed_older_recent: list[JsonValue] = []
        for item in older_recent:
            slimmed_item, item_to, item_img = _slim_historical_response_input_item(
                item,
                protected_agent_control_output_occurrences=protected_agent_control_output_occurrences,
                agent_control_output_counts=agent_control_output_counts,
                slim_media=False,
            )
            tool_outputs_slimmed += item_to
            images_slimmed += item_img
            slimmed_older_recent.append(slimmed_item)
        candidate_payload = dict(payload)
        candidate_payload["input"] = slimmed_historical + slimmed_older_recent + tail_recent

    if len(json.dumps(candidate_payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")) > max_bytes:
        candidate_payload, compressed_images = _compress_inline_images_to_fit_budget(
            candidate_payload,
            max_bytes=max_bytes,
        )
        images_slimmed += compressed_images

    if len(json.dumps(candidate_payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")) > max_bytes:
        candidate_payload, extra_slimmed = _emergency_slim_payload_to_fit_budget(
            candidate_payload,
            max_bytes=max_bytes,
            protected_agent_control_output_occurrences=protected_agent_control_output_occurrences,
        )
        tool_outputs_slimmed += extra_slimmed

    if tool_outputs_slimmed == 0 and images_slimmed == 0:
        return payload, None

    return candidate_payload, {
        "historical_tool_outputs_slimmed": tool_outputs_slimmed,
        "historical_images_slimmed": images_slimmed,
    }


def _response_create_recent_suffix_start(input_items: list[JsonValue]) -> int:
    last_user_index: int | None = None
    for index, item in enumerate(input_items):
        if not is_json_mapping(item):
            continue
        if item.get("role") == "user":
            last_user_index = index
    if last_user_index is not None:
        return last_user_index
    return 0


def _agent_control_tool_output_occurrences(input_items: list[JsonValue]) -> dict[tuple[str, str], tuple[bool, ...]]:
    """Map ``(output_type, call_id)`` to per-output-occurrence namespaced flags.

    A ``call_id`` can be reused across protocols and within one protocol, so
    each output pairs with its nearest preceding unmatched call for the same
    ``(protocol, call_id)`` key — the same matcher as compact's
    ``_compact_matching_tool_call_index`` — and the nth flag records whether
    the nth output's paired call is namespaced. An orphan output with no
    preceding unmatched call (for example after session-anchor trimming
    removed its call from replay) pairs with nothing, consumes no call, and
    stays eligible for normal slimming.
    """
    unmatched_call_flags: dict[tuple[str, str], list[bool]] = {}
    output_flags: dict[tuple[str, str], list[bool]] = {}
    for item in input_items:
        if not is_json_mapping(item):
            continue
        item_type = item.get("type")
        if not isinstance(item_type, str):
            continue
        call_id = item.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            continue
        call_output_type = _AGENT_CONTROL_OUTPUT_TYPE_BY_CALL_TYPE.get(item_type)
        if call_output_type is not None:
            namespace = item.get("namespace")
            unmatched_call_flags.setdefault((call_output_type, call_id), []).append(
                isinstance(namespace, str) and namespace in _AGENT_CONTROL_TOOL_NAMESPACES
            )
        elif item_type in _AGENT_CONTROL_OUTPUT_ITEM_TYPES:
            key = (item_type, call_id)
            unmatched = unmatched_call_flags.get(key)
            output_flags.setdefault(key, []).append(unmatched.pop() if unmatched else False)
    return {key: tuple(flags) for key, flags in output_flags.items() if any(flags)}


def _historical_agent_control_output_occurrences(
    input_items: list[JsonValue],
) -> dict[tuple[str, str], tuple[bool, ...]]:
    return _agent_control_tool_output_occurrences(input_items)


def _slim_historical_response_input_item(
    item: JsonValue,
    *,
    protected_agent_control_output_occurrences: Mapping[tuple[str, str], tuple[bool, ...]],
    agent_control_output_counts: dict[tuple[str, str], int],
    slim_media: bool = True,
) -> tuple[JsonValue, int, int]:
    if not is_json_mapping(item):
        return item, 0, 0

    item_mapping = dict(cast(dict[str, JsonValue], deepcopy(item)))
    tool_outputs_slimmed = 0
    images_slimmed = 0

    item_type = item_mapping.get("type")
    if isinstance(item_type, str) and item_type in _AGENT_CONTROL_OUTPUT_ITEM_TYPES:
        call_id = item_mapping.get("call_id")
        if isinstance(call_id, str) and call_id:
            key = (item_type, call_id)
            occurrence = agent_control_output_counts.get(key, 0)
            agent_control_output_counts[key] = occurrence + 1
            namespaced_flags = protected_agent_control_output_occurrences.get(key, ())
            if occurrence < len(namespaced_flags) and namespaced_flags[occurrence]:
                return item_mapping, tool_outputs_slimmed, images_slimmed
    if isinstance(item_type, str) and item_type in _SLIMMABLE_TOOL_CALL_OUTPUT_ITEM_TYPES:
        output = item_mapping.get("output")
        if isinstance(output, str):
            if _should_slim_historical_tool_output(output):
                item_mapping["output"] = _RESPONSE_CREATE_TOOL_OUTPUT_OMISSION_NOTICE.format(
                    bytes=len(output.encode("utf-8"))
                )
                tool_outputs_slimmed += 1
        elif slim_media:
            slimmed_output, output_images_slimmed = _slim_historical_response_content(output)
            if output_images_slimmed > 0:
                item_mapping["output"] = slimmed_output
                images_slimmed += output_images_slimmed

    if not slim_media:
        return item_mapping, tool_outputs_slimmed, images_slimmed

    content = item_mapping.get("content")
    slimmed_content, content_images_slimmed = _slim_historical_response_content(content)
    if content_images_slimmed > 0:
        item_mapping["content"] = slimmed_content
        images_slimmed += content_images_slimmed

    if item_type == "input_image" and _is_inline_image_reference(item_mapping.get("image_url")):
        return _response_create_inline_image_notice_item(), tool_outputs_slimmed, images_slimmed + 1

    if item_type == "input_audio" and _is_inline_audio_reference(
        item_mapping.get("audio_url"), item_mapping.get("input_audio")
    ):
        return _response_create_inline_audio_notice_item(), tool_outputs_slimmed, images_slimmed + 1

    if item_type == "input_file" and _is_inline_file_reference(item_mapping.get("file_data")):
        return _response_create_inline_file_notice_item(), tool_outputs_slimmed, images_slimmed + 1

    return item_mapping, tool_outputs_slimmed, images_slimmed


def _slim_historical_response_content(content: JsonValue) -> tuple[JsonValue, int]:
    if is_json_mapping(content):
        return _slim_historical_response_content_part(content)
    if not isinstance(content, list):
        return content, 0

    slimmed_parts: list[JsonValue] = []
    images_slimmed = 0
    for part in content:
        slimmed_part, part_images_slimmed = _slim_historical_response_content_part(part)
        slimmed_parts.append(slimmed_part)
        images_slimmed += part_images_slimmed
    return slimmed_parts, images_slimmed


def _slim_historical_response_content_part(part: JsonValue) -> tuple[JsonValue, int]:
    if not is_json_mapping(part):
        return part, 0

    part_mapping = dict(cast(dict[str, JsonValue], deepcopy(part)))
    part_type = part_mapping.get("type")
    if part_type == "input_image" and _is_inline_image_reference(part_mapping.get("image_url")):
        return _response_create_inline_image_notice_part(), 1

    if part_type == "image_url":
        image_url_value = part_mapping.get("image_url")
        if is_json_mapping(image_url_value):
            image_url = image_url_value.get("url")
        else:
            image_url = image_url_value
        if _is_inline_image_reference(image_url):
            return _response_create_inline_image_notice_part(), 1

    if part_type == "input_audio" and _is_inline_audio_reference(
        part_mapping.get("audio_url"), part_mapping.get("input_audio")
    ):
        return _response_create_inline_audio_notice_part(), 1

    if part_type == "input_file" and _is_inline_file_reference(part_mapping.get("file_data")):
        return _response_create_inline_file_notice_part(), 1

    return part_mapping, 0


def _response_create_inline_image_notice_part() -> JsonObject:
    return {"type": "input_text", "text": _RESPONSE_CREATE_IMAGE_OMISSION_NOTICE}


def _response_create_inline_image_notice_item() -> JsonObject:
    return {"role": "user", "content": [_response_create_inline_image_notice_part()]}


def _response_create_inline_audio_notice_part() -> JsonObject:
    return {"type": "input_text", "text": _RESPONSE_CREATE_AUDIO_OMISSION_NOTICE}


def _response_create_inline_audio_notice_item() -> JsonObject:
    return {"role": "user", "content": [_response_create_inline_audio_notice_part()]}


def _response_create_inline_file_notice_part() -> JsonObject:
    return {"type": "input_text", "text": _RESPONSE_CREATE_FILE_OMISSION_NOTICE}


def _response_create_inline_file_notice_item() -> JsonObject:
    return {"role": "user", "content": [_response_create_inline_file_notice_part()]}


def _is_inline_image_reference(value: JsonValue) -> bool:
    return isinstance(value, str) and value.startswith("data:image/")


def _is_inline_audio_reference(audio_url: JsonValue, input_audio: JsonValue = None) -> bool:
    if isinstance(audio_url, str) and audio_url.startswith("data:audio/"):
        return True
    if is_json_mapping(input_audio):
        audio_data = input_audio.get("data")
        if isinstance(audio_data, str) and len(audio_data) > 0:
            return True
    return False


def _is_inline_file_reference(file_data: JsonValue) -> bool:
    return isinstance(file_data, str) and len(file_data) > 64 * 1024


def _should_slim_historical_tool_output(output: str) -> bool:
    return "data:image/" in output or "data:audio/" in output or len(output.encode("utf-8")) > 32 * 1024


_CORRUPT_AUDIO_OMISSION_NOTICE = "[Audio attachment omitted: unreadable or empty audio data]"
_CORRUPT_IMAGE_OMISSION_NOTICE = "[Image attachment omitted: unreadable or empty image data]"
_CORRUPT_FILE_OMISSION_NOTICE = "[File attachment omitted: unreadable or empty file data]"

_INVALID_AUDIO_ERROR_CODES = frozenset({"invalid_audio_data", "invalid_audio", "invalid_audio_format"})
_INVALID_IMAGE_ERROR_CODES = frozenset({"invalid_image", "invalid_image_format", "invalid_image_url"})


def is_invalid_inline_media_error(
    error_code: str | None,
    error_message: str | None,
) -> str | None:
    """Return ``'audio'`` or ``'image'`` if upstream rejected an unreadable media attachment."""
    normalized_code = (error_code or "").strip().lower()
    normalized_msg = (error_message or "").strip().lower()
    if normalized_code in _INVALID_AUDIO_ERROR_CODES or (
        "couldn't read the audio" in normalized_msg
        or "could not read the audio" in normalized_msg
        or "invalid audio" in normalized_msg
        or "affected audio attachment" in normalized_msg
    ):
        return "audio"
    if normalized_code in _INVALID_IMAGE_ERROR_CODES or (
        "could not process image" in normalized_msg
        or "unsupported image" in normalized_msg
        or "invalid image" in normalized_msg
        or "affected image attachment" in normalized_msg
    ):
        return "image"
    return None


def _decode_data_url_bytes(url: str) -> tuple[str, bytes] | None:
    if not isinstance(url, str) or not url.startswith("data:") or "," not in url:
        return None
    header, encoded = url.split(",", 1)
    header_lower = header[5:].strip().lower()
    if ";base64" not in header_lower:
        return None
    mime = header_lower.split(";", 1)[0].strip()
    cleaned = "".join(encoded.split())
    if not cleaned:
        return None
    pad = (-len(cleaned)) % 4
    if pad:
        cleaned = cleaned + ("=" * pad)
    try:
        return mime, base64.b64decode(cleaned, validate=True)
    except Exception:
        return None


def _decode_raw_base64_bytes(encoded: str) -> bytes | None:
    if not isinstance(encoded, str):
        return None
    cleaned = "".join(encoded.split())
    if not cleaned:
        return None
    pad = (-len(cleaned)) % 4
    if pad:
        cleaned = cleaned + ("=" * pad)
    try:
        return base64.b64decode(cleaned, validate=True)
    except Exception:
        return None


def _has_valid_mpeg_audio_frame(raw: bytes, start: int = 0) -> bool:
    limit = min(len(raw) - 4, start + 4096)
    pos = start
    while pos <= limit:
        b0 = raw[pos]
        if b0 == 0xFF:
            b1 = raw[pos + 1]
            if (b1 & 0xE0) == 0xE0:
                version_bits = (b1 >> 3) & 0x03
                layer_bits = (b1 >> 1) & 0x03
                b2 = raw[pos + 2]
                bitrate_idx = (b2 >> 4) & 0x0F
                sr_idx = (b2 >> 2) & 0x03
                if version_bits != 1 and layer_bits != 0 and bitrate_idx != 15 and sr_idx != 3:
                    return True
        pos += 1
    return False


def _is_valid_inline_audio_bytes(raw: bytes, mime_subtype: str = "") -> bool:
    if len(raw) < 64:
        return False
    subtype = mime_subtype.lower().strip()

    # RIFF / WAVE validation
    if raw[:4] == b"RIFF" and len(raw) >= 44 and raw[8:12] == b"WAVE":
        pos = 12
        has_valid_fmt = False
        has_nonempty_data = False
        while pos + 8 <= len(raw):
            chunk_id = raw[pos : pos + 4]
            chunk_size = struct.unpack("<I", raw[pos + 4 : pos + 8])[0]
            payload_start = pos + 8
            available = max(0, len(raw) - payload_start)
            if chunk_id == b"fmt " and available >= 16:
                _afmt, channels, sample_rate = struct.unpack("<HHI", raw[payload_start : payload_start + 8])
                if channels >= 1 and sample_rate >= 1000:
                    has_valid_fmt = True
            elif chunk_id == b"data":
                effective_data_bytes = min(chunk_size, available) if chunk_size > 0 else available
                if effective_data_bytes >= 32:
                    has_nonempty_data = True
            step = 8 + chunk_size + (chunk_size & 1)
            if step <= 8:
                break
            pos += step
        return has_valid_fmt and has_nonempty_data

    if subtype in {"wav", "wave", "x-wav", "vnd.wave"}:
        return False

    # ID3v2-tagged MP3/AAC: skip stacked ID3 headers and require real audio frames after them
    if raw[:3] == b"ID3":
        pos = 0
        while pos + 10 <= len(raw) and raw[pos : pos + 3] == b"ID3":
            flags = raw[pos + 5]
            tag_size = (
                ((raw[pos + 6] & 0x7F) << 21)
                | ((raw[pos + 7] & 0x7F) << 14)
                | ((raw[pos + 8] & 0x7F) << 7)
                | (raw[pos + 9] & 0x7F)
            )
            footer = 10 if (flags & 0x10) else 0
            pos += 10 + tag_size + footer
        if pos >= len(raw) or (len(raw) - pos) < 64:
            return False
        return _has_valid_mpeg_audio_frame(raw, pos)

    # Raw MP3 / MPEG frame sync
    if _has_valid_mpeg_audio_frame(raw, 0):
        return True
    if subtype in {"mpeg", "mp3"}:
        return False

    # OGG / Opus
    if raw[:4] == b"OggS":
        return len(raw) >= 64
    # FLAC
    if raw[:4] == b"fLaC":
        return len(raw) >= 64
    # MP4 / M4A container
    if len(raw) >= 12 and raw[4:8] == b"ftyp":
        return True
    # WebM / Matroska EBML
    if raw[:4] == b"\x1a\x45\xdf\xa3":
        return True
    # AAC ADTS
    if raw[0] == 0xFF and (raw[1] & 0xF6) == 0xF0:
        return True
    return False


def _is_valid_inline_image_bytes(raw: bytes) -> bool:
    if len(raw) < 32:
        return False
    if raw[:3] == b"\xff\xd8\xff":
        return True
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if raw[:4] == b"RIFF" and len(raw) >= 12 and raw[8:12] == b"WEBP":
        return True
    if raw[:2] == b"BM":
        return True
    if len(raw) >= 12 and raw[4:8] == b"ftyp":
        return True
    return False


def _inline_audio_mapping_is_valid(mapping: Mapping[str, JsonValue]) -> bool:
    audio_url = mapping.get("audio_url")
    if isinstance(audio_url, str):
        if not audio_url.startswith("data:"):
            return bool(audio_url.strip())
        decoded = _decode_data_url_bytes(audio_url)
        if decoded is None:
            return False
        mime, raw = decoded
        subtype = mime.split("/", 1)[1] if "/" in mime else ""
        return _is_valid_inline_audio_bytes(raw, subtype)

    nested_audio = mapping.get("input_audio")
    if is_json_mapping(nested_audio):
        data_val = nested_audio.get("data")
        fmt_val = nested_audio.get("format")
        if not isinstance(data_val, str):
            return False
        raw = _decode_raw_base64_bytes(data_val)
        if raw is None:
            return False
        return _is_valid_inline_audio_bytes(raw, fmt_val if isinstance(fmt_val, str) else "")

    direct_data = mapping.get("data")
    if isinstance(direct_data, str):
        fmt_val = mapping.get("format")
        raw = _decode_raw_base64_bytes(direct_data)
        if raw is None:
            return False
        return _is_valid_inline_audio_bytes(raw, fmt_val if isinstance(fmt_val, str) else "")

    return False


def _inline_image_mapping_is_valid(mapping: Mapping[str, JsonValue]) -> bool:
    image_url_value = mapping.get("image_url")
    if is_json_mapping(image_url_value):
        image_url = image_url_value.get("url")
    else:
        image_url = image_url_value
    if not isinstance(image_url, str):
        return mapping.get("file_id") not in (None, "")
    if not image_url.startswith("data:"):
        return bool(image_url.strip())
    decoded = _decode_data_url_bytes(image_url)
    return decoded is not None and len(decoded[1]) > 0


def _inline_file_mapping_is_valid(mapping: Mapping[str, JsonValue]) -> bool:
    file_data = mapping.get("file_data")
    if file_data is None:
        return True
    if not isinstance(file_data, str) or not file_data.strip():
        return False
    if file_data.startswith("data:"):
        decoded = _decode_data_url_bytes(file_data)
        return decoded is not None and len(decoded[1]) > 0
    return True


_PROACTIVE_IMAGE_COMPRESS_THRESHOLD_CHARS = 1_500_000
_IMAGE_COMPRESSION_TIERS: tuple[tuple[int, int], ...] = (
    (2048, 85),
    (1600, 78),
    (1280, 70),
    (1024, 62),
    (768, 52),
)


def _compress_inline_image_data_url(
    image_url: str,
    *,
    max_dim: int = 2048,
    quality: int = 85,
) -> str | None:
    """Re-encode an inline data:image/... URL to crisp JPEG if smaller.

    Returns the compressed ``data:image/jpeg;base64,...`` URL, or ``None`` if
    Pillow is unavailable, decoding fails, or the output is not smaller.
    """
    decoded = _decode_data_url_bytes(image_url)
    if decoded is None:
        return None
    _mime, raw = decoded
    try:
        Image = importlib.import_module("PIL.Image")
        ImageOps = importlib.import_module("PIL.ImageOps")
    except Exception:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img = ImageOps.exif_transpose(img)
            width, height = img.size
            longest = max(width, height)
            if longest > max_dim and longest > 0:
                scale = max_dim / float(longest)
                new_size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
                resampling = getattr(Image, "Resampling", Image).LANCZOS
                img = img.resize(new_size, resampling)
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[-1])
                rgb = background
            elif img.mode != "RGB":
                rgb = img.convert("RGB")
            else:
                rgb = img
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality, optimize=True)
            compressed_bytes = buf.getvalue()
    except Exception:
        return None
    compressed_url = "data:image/jpeg;base64," + base64.b64encode(compressed_bytes).decode("ascii")
    if len(compressed_url) >= len(image_url):
        return None
    return compressed_url


def _compress_image_part_in_place(
    part: JsonValue,
    *,
    max_dim: int,
    quality: int,
    min_chars: int = 0,
) -> tuple[JsonValue, bool]:
    if not is_json_mapping(part):
        return part, False
    part_type = part.get("type")
    if part_type == "input_image":
        image_url = part.get("image_url")
        if isinstance(image_url, str) and image_url.startswith("data:image/") and len(image_url) >= min_chars:
            compressed = _compress_inline_image_data_url(image_url, max_dim=max_dim, quality=quality)
            if compressed is not None:
                updated = dict(part)
                updated["image_url"] = compressed
                return cast(JsonValue, updated), True
        return part, False
    if part_type == "image_url":
        image_url_value = part.get("image_url")
        if is_json_mapping(image_url_value):
            url_str = image_url_value.get("url")
            if isinstance(url_str, str) and url_str.startswith("data:image/") and len(url_str) >= min_chars:
                compressed = _compress_inline_image_data_url(url_str, max_dim=max_dim, quality=quality)
                if compressed is not None:
                    updated_nested = dict(image_url_value)
                    updated_nested["url"] = compressed
                    updated = dict(part)
                    updated["image_url"] = cast(JsonValue, updated_nested)
                    return cast(JsonValue, updated), True
        elif (
            isinstance(image_url_value, str)
            and image_url_value.startswith("data:image/")
            and len(image_url_value) >= min_chars
        ):
            compressed = _compress_inline_image_data_url(image_url_value, max_dim=max_dim, quality=quality)
            if compressed is not None:
                updated = dict(part)
                updated["image_url"] = compressed
                return cast(JsonValue, updated), True
    return part, False


def _compress_inline_images_in_input_items(
    input_items: list[JsonValue],
    *,
    max_dim: int,
    quality: int,
    min_chars: int = 0,
) -> tuple[list[JsonValue], int]:
    compressed_count = 0
    new_items: list[JsonValue] | None = None
    for idx, item in enumerate(input_items):
        if not is_json_mapping(item):
            if new_items is not None:
                new_items.append(item)
            continue
        item_type = item.get("type")
        replaced_item: JsonValue | None = None
        if item_type in ("input_image", "image_url"):
            new_item, changed = _compress_image_part_in_place(
                item, max_dim=max_dim, quality=quality, min_chars=min_chars
            )
            if changed:
                compressed_count += 1
                replaced_item = new_item
        else:
            item_copy: dict[str, JsonValue] | None = None
            for field in ("output", "content"):
                val = item.get(field)
                if isinstance(val, list):
                    new_parts: list[JsonValue] | None = None
                    for pi, part in enumerate(val):
                        new_part, changed = _compress_image_part_in_place(
                            part, max_dim=max_dim, quality=quality, min_chars=min_chars
                        )
                        if changed:
                            compressed_count += 1
                            if new_parts is None:
                                new_parts = list(val[:pi])
                            new_parts.append(new_part)
                        elif new_parts is not None:
                            new_parts.append(part)
                    if new_parts is not None:
                        if item_copy is None:
                            item_copy = dict(item)
                        item_copy[field] = cast(JsonValue, new_parts)
                elif is_json_mapping(val):
                    new_val, changed = _compress_image_part_in_place(
                        val, max_dim=max_dim, quality=quality, min_chars=min_chars
                    )
                    if changed:
                        compressed_count += 1
                        if item_copy is None:
                            item_copy = dict(item)
                        item_copy[field] = new_val
            if item_copy is not None:
                replaced_item = cast(JsonValue, item_copy)

        if replaced_item is not None:
            if new_items is None:
                new_items = list(input_items[:idx])
            new_items.append(replaced_item)
        elif new_items is not None:
            new_items.append(item)

    if new_items is None:
        return input_items, 0
    return new_items, compressed_count


def _compress_inline_images_to_fit_budget(
    payload: JsonObject,
    *,
    max_bytes: int,
) -> tuple[JsonObject, int]:
    """Progressively downscale/re-encode inline images until payload fits under ``max_bytes``."""
    input_value = payload.get("input")
    if not isinstance(input_value, list) or not input_value:
        return payload, 0
    current_payload = payload
    total_compressed = 0
    for max_dim, quality in _IMAGE_COMPRESSION_TIERS:
        current_items = cast(list[JsonValue], current_payload["input"])
        compressed_items, count = _compress_inline_images_in_input_items(
            current_items,
            max_dim=max_dim,
            quality=quality,
            min_chars=64 * 1024,
        )
        if count > 0:
            total_compressed += count
            updated = dict(current_payload)
            updated["input"] = cast(JsonValue, compressed_items)
            current_payload = updated
        if len(json.dumps(current_payload, ensure_ascii=True, separators=(",", ":")).encode("utf-8")) <= max_bytes:
            return current_payload, total_compressed
    return current_payload, total_compressed


def _emergency_slim_payload_to_fit_budget(
    payload: JsonObject,
    *,
    max_bytes: int,
    protected_agent_control_output_occurrences: Mapping[tuple[str, str], tuple[bool, ...]] | None = None,
) -> tuple[JsonObject, int]:
    """Last-resort slimming of oversized historical text/tool outputs so WS frame stays <= max_bytes."""
    input_value = payload.get("input")
    if not isinstance(input_value, list) or len(input_value) <= 1:
        return payload, 0
    items = cast(list[JsonValue], deepcopy(input_value))
    if protected_agent_control_output_occurrences is None:
        protected_agent_control_output_occurrences = _agent_control_tool_output_occurrences(items)
    agent_control_output_counts: dict[tuple[str, str], int] = {}
    slimmed = 0
    # Slim every item except the final item (keep the user's current turn intact)
    for idx in range(len(items) - 1):
        item = items[idx]
        if not is_json_mapping(item):
            continue
        item_dict = cast(dict[str, JsonValue], item)
        item_type = item_dict.get("type")
        is_protected_agent_output = False
        if isinstance(item_type, str) and item_type in _AGENT_CONTROL_OUTPUT_ITEM_TYPES:
            call_id = item_dict.get("call_id")
            if isinstance(call_id, str) and call_id:
                key = (item_type, call_id)
                occurrence = agent_control_output_counts.get(key, 0)
                agent_control_output_counts[key] = occurrence + 1
                namespaced_flags = protected_agent_control_output_occurrences.get(key, ())
                is_protected_agent_output = occurrence < len(namespaced_flags) and namespaced_flags[occurrence]
        output = item_dict.get("output")
        if not is_protected_agent_output and isinstance(output, str) and len(output.encode("utf-8")) > 32 * 1024:
            item_dict["output"] = output[:2048] + f"\n...[omitted {len(output) - 4096} chars]...\n" + output[-2048:]
            slimmed += 1
        elif not is_protected_agent_output and isinstance(output, list):
            for pi, part in enumerate(output):
                if is_json_mapping(part):
                    pt = part.get("type")
                    if pt in ("input_image", "image_url", "input_audio", "input_file"):
                        output[pi] = _response_create_inline_image_notice_part()
                        slimmed += 1
                    elif isinstance(part.get("text"), str) and len(cast(str, part["text"])) > 16384:
                        txt = cast(str, part["text"])
                        part_copy = dict(part)
                        part_copy["text"] = txt[:4096] + f"\n...[omitted {len(txt) - 8192} chars]...\n" + txt[-4096:]
                        output[pi] = cast(JsonValue, part_copy)
                        slimmed += 1
        content = item_dict.get("content")
        if isinstance(content, list):
            for pi, part in enumerate(content):
                if is_json_mapping(part) and isinstance(part.get("text"), str) and len(cast(str, part["text"])) > 24576:
                    txt = cast(str, part["text"])
                    part_copy = dict(part)
                    part_copy["text"] = txt[:6144] + f"\n...[omitted {len(txt) - 12288} chars]...\n" + txt[-6144:]
                    content[pi] = cast(JsonValue, part_copy)
                    slimmed += 1
    if slimmed == 0:
        return payload, 0
    updated = dict(payload)
    updated["input"] = cast(JsonValue, items)
    return updated, slimmed


def _sanitize_media_content_part(
    part: JsonValue,
    *,
    strip_all_audio: bool,
    strip_all_images: bool,
    counts: dict[str, int],
) -> tuple[JsonValue, bool]:
    if not is_json_mapping(part):
        return part, False
    part_type = part.get("type")
    if part_type == "input_audio":
        if strip_all_audio or not _inline_audio_mapping_is_valid(part):
            counts["audio_omitted"] = counts.get("audio_omitted", 0) + 1
            return {"type": "input_text", "text": _CORRUPT_AUDIO_OMISSION_NOTICE}, True
        return part, False
    if part_type in ("input_image", "image_url"):
        if strip_all_images or not _inline_image_mapping_is_valid(part):
            counts["images_omitted"] = counts.get("images_omitted", 0) + 1
            return {"type": "input_text", "text": _CORRUPT_IMAGE_OMISSION_NOTICE}, True
        compressed_part, was_compressed = _compress_image_part_in_place(
            part,
            max_dim=2048,
            quality=85,
            min_chars=_PROACTIVE_IMAGE_COMPRESS_THRESHOLD_CHARS,
        )
        if was_compressed:
            counts["images_compressed"] = counts.get("images_compressed", 0) + 1
            return compressed_part, True
        return part, False
    if part_type == "input_file":
        if not _inline_file_mapping_is_valid(part):
            counts["files_omitted"] = counts.get("files_omitted", 0) + 1
            return {"type": "input_text", "text": _CORRUPT_FILE_OMISSION_NOTICE}, True
        return part, False
    return part, False


def _sanitize_media_content_container(
    value: JsonValue,
    *,
    strip_all_audio: bool,
    strip_all_images: bool,
    counts: dict[str, int],
) -> tuple[JsonValue, bool]:
    if is_json_mapping(value):
        return _sanitize_media_content_part(
            value,
            strip_all_audio=strip_all_audio,
            strip_all_images=strip_all_images,
            counts=counts,
        )
    if not isinstance(value, list):
        return value, False
    changed = False
    new_parts: list[JsonValue] | None = None
    for idx, part in enumerate(value):
        sanitized_part, part_changed = _sanitize_media_content_part(
            part,
            strip_all_audio=strip_all_audio,
            strip_all_images=strip_all_images,
            counts=counts,
        )
        if part_changed:
            if new_parts is None:
                new_parts = list(value[:idx])
            new_parts.append(sanitized_part)
            changed = True
        elif new_parts is not None:
            new_parts.append(part)
    return (cast(JsonValue, new_parts) if new_parts is not None else value), changed


def sanitize_corrupt_inline_media_in_input_items(
    input_items: list[JsonValue],
    *,
    strip_all_audio: bool = False,
    strip_all_images: bool = False,
) -> tuple[list[JsonValue], dict[str, int]]:
    """Validate inline audio/image/file attachments and replace unreadable blobs with text notices."""
    counts: dict[str, int] = {}
    new_items: list[JsonValue] | None = None
    for idx, item in enumerate(input_items):
        if not is_json_mapping(item):
            if new_items is not None:
                new_items.append(item)
            continue
        item_type = item.get("type")
        replaced_item: JsonValue | None = None
        if item_type == "input_audio":
            if strip_all_audio or not _inline_audio_mapping_is_valid(item):
                counts["audio_omitted"] = counts.get("audio_omitted", 0) + 1
                replaced_item = {
                    "role": "user",
                    "content": [{"type": "input_text", "text": _CORRUPT_AUDIO_OMISSION_NOTICE}],
                }
        elif item_type == "input_image":
            if strip_all_images or not _inline_image_mapping_is_valid(item):
                counts["images_omitted"] = counts.get("images_omitted", 0) + 1
                replaced_item = {
                    "role": "user",
                    "content": [{"type": "input_text", "text": _CORRUPT_IMAGE_OMISSION_NOTICE}],
                }
            else:
                compressed_item, was_compressed = _compress_image_part_in_place(
                    item,
                    max_dim=2048,
                    quality=85,
                    min_chars=_PROACTIVE_IMAGE_COMPRESS_THRESHOLD_CHARS,
                )
                if was_compressed:
                    counts["images_compressed"] = counts.get("images_compressed", 0) + 1
                    replaced_item = compressed_item
        elif item_type == "input_file":
            if not _inline_file_mapping_is_valid(item):
                counts["files_omitted"] = counts.get("files_omitted", 0) + 1
                replaced_item = {
                    "role": "user",
                    "content": [{"type": "input_text", "text": _CORRUPT_FILE_OMISSION_NOTICE}],
                }
        else:
            item_copy: dict[str, JsonValue] | None = None
            for field in ("output", "content"):
                if field in item:
                    sanitized_val, field_changed = _sanitize_media_content_container(
                        item[field],
                        strip_all_audio=strip_all_audio,
                        strip_all_images=strip_all_images,
                        counts=counts,
                    )
                    if field_changed:
                        if item_copy is None:
                            item_copy = dict(item)
                        item_copy[field] = sanitized_val
            if item_copy is not None:
                replaced_item = cast(JsonValue, item_copy)

        if replaced_item is not None:
            if new_items is None:
                new_items = list(input_items[:idx])
            new_items.append(replaced_item)
        elif new_items is not None:
            new_items.append(item)

    if new_items is None:
        return input_items, counts
    return new_items, counts


def sanitize_corrupt_inline_media_in_payload(
    payload: JsonObject,
    *,
    strip_all_audio: bool = False,
    strip_all_images: bool = False,
) -> tuple[JsonObject, dict[str, int]]:
    input_value = payload.get("input")
    if not isinstance(input_value, list) or not input_value:
        return payload, {}
    sanitized_items, counts = sanitize_corrupt_inline_media_in_input_items(
        cast(list[JsonValue], input_value),
        strip_all_audio=strip_all_audio,
        strip_all_images=strip_all_images,
    )
    if not counts:
        return payload, counts
    updated = dict(payload)
    updated["input"] = cast(JsonValue, sanitized_items)
    return updated, counts


async def _inline_input_image_urls(
    payload: JsonObject,
    session: "ImageFetchSession",
    connect_timeout: float,
) -> dict[str, JsonValue]:
    payload_dict = dict(payload)
    input_value = payload_dict.get("input")
    if not isinstance(input_value, list):
        return payload_dict
    updated_input: list[JsonValue] = []
    changed = False
    for item in input_value:
        if not isinstance(item, dict):
            updated_input.append(item)
            continue
        if item.get("type") == "input_image":
            updated_item, item_changed = await _inline_content_images(item, session, connect_timeout)
            updated_input.append(updated_item)
            changed = changed or item_changed
            continue
        content = item.get("content")
        updated_content, content_changed = await _inline_content_images(content, session, connect_timeout)
        if content_changed:
            new_item = dict(item)
            new_item["content"] = updated_content
            updated_input.append(new_item)
            changed = True
        else:
            updated_input.append(item)
    if not changed:
        return payload_dict
    payload_dict["input"] = updated_input
    return payload_dict


async def _inline_content_images(
    content: JsonValue,
    session: "ImageFetchSession",
    connect_timeout: float,
) -> tuple[JsonValue, bool]:
    if content is None:
        return content, False
    parts = content if isinstance(content, list) else [content]
    updated_parts: list[JsonValue] = []
    changed = False
    for part in parts:
        if not isinstance(part, dict):
            updated_parts.append(part)
            continue
        part_type = part.get("type")
        image_url = part.get("image_url") if part_type == "input_image" else None
        if isinstance(image_url, str) and image_url.startswith(("http://", "https://")):
            data_url = await _fetch_image_data_url(session, image_url, connect_timeout)
            if data_url:
                new_part = dict(part)
                new_part["image_url"] = data_url
                updated_parts.append(new_part)
                changed = True
                continue
        updated_parts.append(part)
    if isinstance(content, list):
        return updated_parts, changed
    return (updated_parts[0] if updated_parts else ""), changed


async def _fetch_image_data_url(
    session: "ImageFetchSession",
    image_url: str,
    connect_timeout: float,
) -> str | None:
    target = await _resolve_safe_image_fetch_target(image_url, connect_timeout=connect_timeout)
    if target is None:
        return None
    timeout = aiohttp.ClientTimeout(
        total=_IMAGE_INLINE_TIMEOUT_SECONDS,
        sock_connect=connect_timeout,
        sock_read=_IMAGE_INLINE_TIMEOUT_SECONDS,
    )
    headers = {"Host": target.host_header}
    for request_url in target.request_urls:
        try:
            async with session.get(
                request_url,
                timeout=timeout,
                allow_redirects=False,
                headers=headers,
                server_hostname=target.server_hostname,
            ) as resp:
                if resp.status != 200:
                    continue
                content_type = resp.headers.get("Content-Type")
                mime_type = content_type.split(";", 1)[0].strip() if isinstance(content_type, str) else ""
                if not mime_type:
                    mime_type = "application/octet-stream"
                data = bytearray()
                async for chunk in resp.content.iter_chunked(_IMAGE_INLINE_CHUNK_SIZE):
                    if not chunk:
                        continue
                    data.extend(chunk)
                    if len(data) > _IMAGE_INLINE_MAX_BYTES:
                        return None
                if not data:
                    continue
                encoded = base64.b64encode(data).decode("ascii")
                return f"data:{mime_type};base64,{encoded}"
        except (aiohttp.ClientError, asyncio.TimeoutError):
            continue
    return None


@dataclass(slots=True, frozen=True)
class SafeImageFetchTarget:
    request_urls: tuple[str, ...]
    host_header: str
    server_hostname: str


def _build_pinned_request_url(parsed: ParseResult, resolved_ip: str) -> str:
    path = parsed.path or "/"
    ip_host = f"[{resolved_ip}]" if ":" in resolved_ip else resolved_ip
    try:
        parsed_port = parsed.port
    except ValueError:
        parsed_port = None
    netloc = f"{ip_host}:{parsed_port}" if parsed_port is not None else ip_host
    return urlunparse((parsed.scheme, netloc, path, parsed.params, parsed.query, parsed.fragment))


async def _resolve_safe_image_fetch_target(
    url: str,
    *,
    connect_timeout: float,
) -> SafeImageFetchTarget | None:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return None
    if parsed.username or parsed.password:
        return None
    hostname = parsed.hostname
    if not hostname:
        return None
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return None
    if host in _BLOCKED_LITERAL_HOSTS:
        return None

    literal_ip = _parse_ip_literal(host)
    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            return None
        resolved_ips = [literal_ip.compressed]
    else:
        resolve_timeout = min(connect_timeout, _IMAGE_INLINE_TIMEOUT_SECONDS)
        resolved_ips = await _resolve_global_ips(host, timeout_seconds=resolve_timeout)
        if not resolved_ips:
            return None

    request_urls = tuple(_build_pinned_request_url(parsed, resolved_ip) for resolved_ip in resolved_ips)
    if not request_urls:
        return None

    try:
        parsed_port = parsed.port
    except ValueError:
        return None
    host_header = host if parsed_port in (None, 443) else f"{host}:{parsed_port}"
    return SafeImageFetchTarget(
        request_urls=request_urls,
        host_header=host_header,
        server_hostname=host,
    )


async def _is_safe_image_fetch_url(url: str, *, connect_timeout: float) -> bool:
    target = await _resolve_safe_image_fetch_target(url, connect_timeout=connect_timeout)
    return target is not None


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


async def _resolve_global_ips(host: str, *, timeout_seconds: float) -> list[str] | None:
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, None, proto=socket.IPPROTO_TCP),
            timeout=timeout_seconds,
        )
    except (OSError, asyncio.TimeoutError):
        return None
    if not infos:
        return None

    resolved_ips: list[str] = []
    seen: set[str] = set()
    for info in infos:
        try:
            addr = info[4][0]
        except (IndexError, TypeError):  # resolvers can return an empty or None sockaddr despite the typeshed stub
            return None
        if not isinstance(addr, str):
            return None
        ip = _parse_ip_literal(addr)
        if ip is None:
            return None
        if _is_disallowed_ip(ip):
            return None
        normalized_ip = ip.compressed
        if normalized_ip in seen:
            continue
        seen.add(normalized_ip)
        resolved_ips.append(normalized_ip)
    return resolved_ips or None


def _is_disallowed_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if ip.is_multicast:
        return True
    return not ip.is_global


class ImageFetchContent(Protocol):
    def iter_chunked(self, size: int) -> AsyncIterator[bytes]: ...


class ImageFetchResponse(Protocol):
    status: int
    headers: Mapping[str, str]
    content: ImageFetchContent


class ImageFetchSession(Protocol):
    def get(
        self,
        url: str,
        timeout: aiohttp.ClientTimeout,
        *,
        allow_redirects: bool = False,
        headers: Mapping[str, str] | None = None,
        server_hostname: str | None = None,
    ) -> AsyncContextManager[ImageFetchResponse]: ...


def _as_image_fetch_session(session: aiohttp.ClientSession) -> ImageFetchSession:
    return cast(ImageFetchSession, session)


async def stream_responses(
    payload: ResponsesRequest,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    base_url: str | None = None,
    raise_for_status: bool = False,
    session: aiohttp.ClientSession | None = None,
    upstream_stream_transport_override: str | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = True,
    codex_installation_id: str | None = None,
    enforce_openai_sdk_contract: bool = True,
    codex_lb_account_id: str | None = None,
    suppress_live_usage: bool = False,
    native_egress_client: NativeEgressClient | None = None,
    synthesize_routing_hint: bool = False,
    thread_cache_identity: ThreadCacheIdentity | None = None,
    max_sse_event_bytes: int | None = None,
    error_body_max_bytes: int | None = None,
    max_stream_bytes: int | None = None,
) -> AsyncGenerator[str, None]:
    effective_allow_direct_egress = allow_direct_egress or (route is None and session is not None)
    # aclosing() at every hop lets a consumer's aclose() reach the upstream
    # response teardown synchronously instead of via the asyncgen finalizer.
    async with (
        lease_http_session(session) as client_session,
        contextlib.aclosing(
            _stream_responses_with_session(
                payload=payload,
                headers=headers,
                access_token=access_token,
                account_id=account_id,
                base_url=base_url,
                raise_for_status=raise_for_status,
                session=client_session,
                upstream_stream_transport_override=upstream_stream_transport_override,
                route=route,
                codex_client=codex_client,
                route_trace=route_trace,
                allow_direct_egress=effective_allow_direct_egress,
                codex_installation_id=codex_installation_id,
                enforce_openai_sdk_contract=enforce_openai_sdk_contract,
                codex_lb_account_id=codex_lb_account_id,
                suppress_live_usage=suppress_live_usage,
                native_egress_client=native_egress_client,
                synthesize_routing_hint=synthesize_routing_hint,
                thread_cache_identity=thread_cache_identity,
                max_sse_event_bytes=MAX_SSE_EVENT_BYTES if max_sse_event_bytes is None else max_sse_event_bytes,
                error_body_max_bytes=error_body_max_bytes,
                max_stream_bytes=max_stream_bytes,
            )
        ) as upstream_events,
    ):
        async for event_block in upstream_events:
            if not suppress_live_usage and (codex_lb_account_id or account_id) and EVENT_MARKER in event_block:
                publish_live_usage(
                    parse_rate_limit_event_text(event_block),
                    account_id=codex_lb_account_id,
                    chatgpt_account_id=account_id,
                )
            yield event_block


async def _stream_responses_with_session(
    payload: ResponsesRequest,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    session: aiohttp.ClientSession,
    base_url: str | None = None,
    raise_for_status: bool = False,
    upstream_stream_transport_override: str | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = True,
    codex_installation_id: str | None = None,
    enforce_openai_sdk_contract: bool = True,
    codex_lb_account_id: str | None = None,
    suppress_live_usage: bool = False,
    native_egress_client: NativeEgressClient | None = None,
    synthesize_routing_hint: bool = False,
    thread_cache_identity: ThreadCacheIdentity | None = None,
    *,
    max_sse_event_bytes: int,
    error_body_max_bytes: int | None = None,
    max_stream_bytes: int | None = None,
) -> AsyncGenerator[str, None]:
    settings = with_dashboard_overrides(get_settings())
    headers = apply_codex_installation_headers(
        headers,
        codex_installation_id,
        wire_profile=CODEX_0150_RESPONSES_HTTP_WIRE_PROFILE,
    )
    native_header_order = _native_responses_header_order(headers)
    upstream_base = (base_url or settings.upstream_base_url).rstrip("/")
    url = f"{upstream_base}/codex/responses"
    require_route_or_direct_egress_opt_in(
        route=route,
        allow_direct_egress=allow_direct_egress,
        operation="responses stream",
    )
    if route is None and route_trace is not None:
        route_trace.record_direct()
    pre_request_started_at = time.monotonic()
    # Keep a default total timeout so direct callers cannot hang forever before
    # response headers or the first SSE event. Responses streams can run much
    # longer than control calls; ProxyService stream attempts clamp this further
    # by installing per-attempt overrides from the remaining budget.
    request_total_timeout = _effective_stream_timeout(
        getattr(
            settings,
            "http_responses_stream_request_budget_seconds",
            settings.proxy_request_budget_seconds,
        ),
        "total",
    )
    effective_connect_timeout = _effective_stream_timeout(settings.upstream_connect_timeout_seconds, "connect")
    effective_idle_timeout = _effective_stream_timeout(settings.stream_idle_timeout_seconds, "idle")

    seen_terminal = False
    status_code: int | None = None
    last_stream_activity_at: float | None = None
    error_code: str | None = None
    error_message: str | None = None
    failure_phase: str | None = None
    failure_detail: str | None = None
    failure_exception_type: str | None = None
    retryable_same_contract: bool | None = None
    client_session = session
    protected_agent_control_output_occurrences = (
        _historical_agent_control_output_occurrences(cast(list[JsonValue], payload.input))
        if isinstance(payload.input, list)
        else {}
    )
    payload_dict = dict(payload.to_payload())
    apply_codex_installation_metadata(payload_dict, codex_installation_id)
    # ``shared`` (the default) returns immediately, so the bytes below are
    # unchanged. ``isolated`` must land here: above the http/websocket fork, so
    # one call covers HTTP streaming, non-streaming HTTP and ``response.create``,
    # and above ``payload_size_estimate_bytes`` so the transport decision sees
    # the size actually sent.
    apply_thread_cache_identity(payload_dict, thread_cache_identity)
    payload_dict = await _inline_input_image_urls(
        payload_dict,
        _as_image_fetch_session(client_session),
        effective_connect_timeout,
    )
    payload_dict, corrupt_media_summary = sanitize_corrupt_inline_media_in_payload(payload_dict)
    if corrupt_media_summary:
        logger.warning(
            "Sanitized corrupt inline media before upstream request request_id=%s %s",
            get_request_id(),
            corrupt_media_summary,
        )
    http_payload_dict = dict(payload_dict)
    _strip_responses_lite_websocket_client_metadata(http_payload_dict)
    _finalize_responses_lite_reasoning_context(
        http_payload_dict,
        responses_lite=_payload_uses_responses_lite(http_payload_dict),
    )
    websocket_payload_dict = dict(payload_dict)
    _set_responses_lite_websocket_client_metadata(websocket_payload_dict)
    _finalize_responses_lite_reasoning_context(
        websocket_payload_dict,
        responses_lite=_payload_has_responses_lite_websocket_marker(websocket_payload_dict),
    )
    non_streaming_http = payload.stream is False
    transport_mode = (
        "http"
        if non_streaming_http
        else _configured_stream_transport(
            transport=_DEFAULT_UPSTREAM_STREAM_TRANSPORT,
            transport_override=upstream_stream_transport_override,
        )
    )
    has_image_generation_tool = _payload_uses_image_generation_tool(payload_dict)
    payload_size_estimate_bytes = None
    if transport_mode != "http" and not (transport_mode == "auto" and has_image_generation_tool):
        # Size the websocket payload with the estimator instead of
        # serializing it: the estimator is exact for JSON payloads (see
        # _estimate_response_create_bytes), so transport selection is
        # unchanged, and a request the in-flight byte budget later refuses
        # never pays for a full serialized copy here.
        payload_size_estimate_bytes = _estimate_response_create_bytes(websocket_payload_dict)
    transport = (
        "http"
        if non_streaming_http
        else _resolve_stream_transport(
            transport=_DEFAULT_UPSTREAM_STREAM_TRANSPORT,
            transport_override=upstream_stream_transport_override,
            model=payload.model,
            headers=headers,
            has_image_generation_tool=has_image_generation_tool,
            payload_size_estimate_bytes=payload_size_estimate_bytes,
        )
    )
    payload_dict = websocket_payload_dict if transport == "websocket" else http_payload_dict
    active_native_egress_client = (
        native_egress_client or discover_native_egress_client() if route is None and transport == "http" else None
    )
    payload_json = (
        json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":"))
        if active_native_egress_client is not None
        or ("upstream_payload" in settings.trace_channels and transport != "websocket")
        else None
    )
    if transport == "websocket":
        upstream_headers = _build_upstream_websocket_headers(
            headers,
            access_token,
            account_id,
            routing_hint=(payload.model, payload.service_tier) if synthesize_routing_hint else None,
        )
        method = "GET"
    else:
        upstream_headers = _build_upstream_headers(
            headers,
            access_token,
            account_id,
            accept="application/json" if non_streaming_http else "text/event-stream",
            routing_hint=(payload.model, payload.service_tier) if synthesize_routing_hint else None,
        )
        _apply_responses_lite_http_header(
            upstream_headers,
            payload_dict,
            preferred_order=native_header_order,
        )
        method = "POST"
    upstream_headers = apply_codex_installation_headers(
        upstream_headers,
        codex_installation_id,
        wire_profile=(
            CODEX_0150_RESPONSES_WEBSOCKET_WIRE_PROFILE
            if transport == "websocket"
            else CODEX_0150_RESPONSES_HTTP_WIRE_PROFILE
        ),
    )
    scope_session_headers(
        upstream_headers,
        thread_cache_identity,
        replace=_replace_header_preserving_position,
    )
    remaining_request_timeout = _remaining_total_timeout(
        request_total_timeout,
        pre_request_started_at,
        time.monotonic(),
    )
    # sock_read carries the idle budget into the phase before response headers
    # exist. Without it, a connection that is established but never answered is
    # bounded only by the request budget, which is hours long, while it holds a
    # per-session response-create gate that later turns queue behind.
    timeout = aiohttp.ClientTimeout(
        total=remaining_request_timeout,
        sock_connect=effective_connect_timeout,
        sock_read=effective_idle_timeout,
    )
    started_at = time.monotonic()

    async def _stream_via_http(
        current_headers: Mapping[str, str],
        current_timeout: aiohttp.ClientTimeout,
    ) -> AsyncGenerator[str, None]:
        try:
            async with contextlib.aclosing(_stream_via_http_attempt(current_headers, current_timeout)) as attempt:
                async for event_block in attempt:
                    yield event_block
        except aiohttp.SocketTimeoutError as exc:
            # A socket read timeout means the connection was established and
            # then produced nothing. That is an idle stream, not a transport
            # failure, so it joins the idle-timeout path instead of being
            # reported as an unavailable upstream.
            raise StreamIdleTimeoutError() from exc

    async def _stream_via_http_attempt(
        current_headers: Mapping[str, str],
        current_timeout: aiohttp.ClientTimeout,
    ) -> AsyncGenerator[str, None]:
        nonlocal status_code, last_stream_activity_at, error_code, error_message, seen_terminal

        if route is not None:
            owns_codex_client = codex_client is None
            active_codex_client = codex_client or CodexClient(
                create_codex_session(), native_egress_client=native_egress_client
            )
            raw_resp: Any = None
            try:
                request_kwargs: dict[str, Any] = {
                    "json": payload_dict,
                    "headers": current_headers,
                    "skip_auto_headers": frozenset({aiohttp.hdrs.ACCEPT_ENCODING}),
                    "timeout": remaining_request_timeout or request_total_timeout,
                    "buffer_response": False,
                }
                if not non_streaming_http:
                    request_kwargs["native_sse"] = NativeSseOptions(
                        effective_idle_timeout, max_sse_event_bytes, interpret_responses=True
                    )
                request_with_metadata = getattr(active_codex_client, "request_with_route_metadata", None)
                if callable(request_with_metadata):
                    try:
                        result = await request_with_metadata("POST", url, route=route, **request_kwargs)
                    except CodexTransportError as exc:
                        _record_transport_error_route(route_trace, exc)
                        raise
                    raw_resp = result.response
                    if route_trace is not None:
                        route_trace.record(route=result.route, fallback_used=result.fallback_used)
                else:
                    raw_resp = await active_codex_client.request("POST", url, route=route, **request_kwargs)
                    if route_trace is not None:
                        route_trace.record(route=route, fallback_used=False)
                # Preserve the native response's framed-event interface. The
                # raw-content adapter is only needed for Python transports.
                resp = raw_resp if isinstance(raw_resp, NativeEgressResponse) else _CodexSSEResponse(raw_resp)
                status_code = resp.status
                if route_trace is not None:
                    route_trace.http_status = resp.status
                last_stream_activity_at = time.monotonic()
                # Error responses (429/403) carry the saturated-window
                # snapshot — exactly when freshness matters most — so headers
                # are ingested regardless of status.
                if not suppress_live_usage:
                    publish_live_usage(
                        parse_rate_limit_headers(getattr(raw_resp, "headers", None)),
                        account_id=codex_lb_account_id,
                        chatgpt_account_id=account_id,
                    )
                if resp.status >= 400:
                    if raise_for_status:
                        error_payload = (
                            await _error_payload_from_response(resp, max_body_bytes=error_body_max_bytes)
                            if error_body_max_bytes is not None
                            else await _error_payload_from_response(resp)
                        )
                        error_code, error_message = _error_details_from_envelope(error_payload)
                        retry_after_header = _safe_retry_after_header(getattr(raw_resp, "headers", None))
                        archive_json(
                            direction="server_to_codex",
                            kind="responses",
                            transport="http",
                            payload=error_payload,
                            account_id=account_id,
                            method="POST",
                            url=url,
                            status_code=status_code,
                            headers=current_headers,
                        )
                        raise ProxyResponseError(
                            resp.status,
                            error_payload,
                            retry_after_seconds=_retry_after_seconds_from_header(retry_after_header),
                            retry_after_header=retry_after_header,
                        )
                    event = await _error_event_from_response(resp)
                    error_code, error_message = _error_details_from_failed_event(event)
                    event_block = format_sse_event(event)
                    archive_text(
                        direction="server_to_codex",
                        kind="responses",
                        transport="http",
                        text=event_block,
                        account_id=account_id,
                        method="POST",
                        url=url,
                        status_code=status_code,
                        headers=current_headers,
                        extra={"event_format": "sse"},
                    )
                    yield event_block
                    return

                if non_streaming_http:
                    response_payload = await resp.json(content_type=None)
                    event_block, normalized_event_type = _non_streaming_response_event(response_payload)
                    seen_terminal = True
                    archive_json(
                        direction="server_to_codex",
                        kind="responses",
                        transport="http",
                        payload=response_payload,
                        account_id=account_id,
                        method="POST",
                        url=url,
                        status_code=status_code,
                        headers=current_headers,
                        extra={"event_type": normalized_event_type, "response_format": "json"},
                    )
                    yield event_block
                    return

                async with contextlib.aclosing(
                    _iter_sse_events(
                        cast(SSEResponse, resp),
                        effective_idle_timeout,
                        max_sse_event_bytes,
                        max_stream_bytes=max_stream_bytes,
                    )
                ) as routed_events:
                    async for event_block in routed_events:
                        last_stream_activity_at = time.monotonic()
                        event_block = _normalize_sse_event_block(event_block)
                        event_block, normalized_event_type = _normalize_stream_payload_for_http_block(
                            event_block,
                            enforce_openai_sdk_contract=enforce_openai_sdk_contract,
                        )
                        if isinstance(normalized_event_type, str) and (
                            normalized_event_type in _RESPONSE_STREAM_TERMINAL_EVENT_TYPES
                            or (normalized_event_type == "error" and not enforce_openai_sdk_contract)
                        ):
                            seen_terminal = True
                        archive_text(
                            direction="server_to_codex",
                            kind="responses",
                            transport="http",
                            text=event_block,
                            account_id=account_id,
                            method="POST",
                            url=url,
                            status_code=status_code,
                            headers=current_headers,
                            extra={"event_format": "sse"},
                        )
                        yield event_block
                        if seen_terminal:
                            break
                return
            finally:
                # The stream normally stops before body EOF (terminal event,
                # idle timeout, cancellation, downstream disconnect). Release the
                # response before the session goes away so the connection is
                # returned or closed now instead of being finalized by the GC
                # as "Unclosed connection".
                try:
                    if raw_resp is not None:
                        await release_codex_response(raw_resp)
                finally:
                    if owns_codex_client:
                        cancellation = await _await_cleanup_deferring_cancellation(active_codex_client.close())
                        if cancellation is not None:
                            raise cancellation

        @asynccontextmanager
        async def _direct_response_context() -> AsyncGenerator[aiohttp.ClientResponse | NativeEgressResponse]:
            if active_native_egress_client is not None:
                try:
                    native_response = await active_native_egress_client.request(
                        NativeEgressRequest(
                            method="POST",
                            url=url,
                            headers=current_headers,
                            body=cast(str, payload_json).encode("utf-8"),
                            timeout_seconds=current_timeout.total or request_total_timeout,
                            connect_timeout_seconds=current_timeout.sock_connect,
                            response_head_timeout_seconds=current_timeout.sock_read,
                            proxy_url=resolve_http_proxy_from_env(url),
                            sse=(
                                NativeSseOptions(effective_idle_timeout, max_sse_event_bytes, interpret_responses=True)
                                if not non_streaming_http
                                else None
                            ),
                        )
                    )
                except NativeEgressUnavailable:
                    pass
                else:
                    async with native_response:
                        yield native_response
                    return
            async with client_session.post(
                url,
                json=payload_dict,
                headers=current_headers,
                skip_auto_headers=frozenset({aiohttp.hdrs.ACCEPT_ENCODING}),
                timeout=current_timeout,
            ) as python_response:
                yield python_response

        async with _service_circuit_breaker_context(
            cast(AsyncContextManager[aiohttp.ClientResponse], _direct_response_context()),
            settings=settings,
            account_id=account_id,
        ) as resp:
            status_code = resp.status
            if route_trace is not None:
                route_trace.http_status = resp.status
            last_stream_activity_at = time.monotonic()
            if not suppress_live_usage:
                publish_live_usage(
                    parse_rate_limit_headers(getattr(resp, "headers", None)),
                    account_id=codex_lb_account_id,
                    chatgpt_account_id=account_id,
                )
            if resp.status >= 400:
                if raise_for_status:
                    error_payload = (
                        await _error_payload_from_response(resp, max_body_bytes=error_body_max_bytes)
                        if error_body_max_bytes is not None
                        else await _error_payload_from_response(resp)
                    )
                    error_code, error_message = _error_details_from_envelope(error_payload)
                    retry_after_header = _safe_retry_after_header(getattr(resp, "headers", None))
                    archive_json(
                        direction="server_to_codex",
                        kind="responses",
                        transport="http",
                        payload=error_payload,
                        account_id=account_id,
                        method="POST",
                        url=url,
                        status_code=status_code,
                        headers=current_headers,
                    )
                    raise ProxyResponseError(
                        resp.status,
                        error_payload,
                        retry_after_seconds=_retry_after_seconds_from_header(retry_after_header),
                        retry_after_header=retry_after_header,
                    )
                event = await _error_event_from_response(resp)
                error_code, error_message = _error_details_from_failed_event(event)
                event_block = format_sse_event(event)
                archive_text(
                    direction="server_to_codex",
                    kind="responses",
                    transport="http",
                    text=event_block,
                    account_id=account_id,
                    method="POST",
                    url=url,
                    status_code=status_code,
                    headers=current_headers,
                    extra={"event_format": "sse"},
                )
                yield event_block
                return

            if non_streaming_http:
                response_payload = cast(JsonValue, await resp.json(content_type=None))
                event_block, normalized_event_type = _non_streaming_response_event(response_payload)
                seen_terminal = True
                archive_json(
                    direction="server_to_codex",
                    kind="responses",
                    transport="http",
                    payload=response_payload,
                    account_id=account_id,
                    method="POST",
                    url=url,
                    status_code=status_code,
                    headers=current_headers,
                    extra={"event_type": normalized_event_type, "response_format": "json"},
                )
                yield event_block
                return

            async with contextlib.aclosing(
                _iter_sse_events(
                    resp,
                    effective_idle_timeout,
                    max_sse_event_bytes,
                    max_stream_bytes=max_stream_bytes,
                )
            ) as direct_events:
                async for event_block in direct_events:
                    last_stream_activity_at = time.monotonic()
                    event_block = _normalize_sse_event_block(event_block)
                    event_block, normalized_event_type = _normalize_stream_payload_for_http_block(
                        event_block,
                        enforce_openai_sdk_contract=enforce_openai_sdk_contract,
                    )
                    if isinstance(normalized_event_type, str) and (
                        normalized_event_type in _RESPONSE_STREAM_TERMINAL_EVENT_TYPES
                        or (normalized_event_type == "error" and not enforce_openai_sdk_contract)
                    ):
                        seen_terminal = True
                    archive_text(
                        direction="server_to_codex",
                        kind="responses",
                        transport="http",
                        text=event_block,
                        account_id=account_id,
                        method="POST",
                        url=url,
                        status_code=status_code,
                        headers=current_headers,
                        extra={"event_format": "sse"},
                    )
                    yield event_block
                    if seen_terminal:
                        break

    _maybe_log_upstream_request_start(
        kind="responses",
        url=url,
        headers=upstream_headers,
        method=method,
        payload_summary=_summarize_json_payload(payload_dict),
        payload_json=payload_json if "upstream_payload" in settings.trace_channels else None,
    )
    if transport == "http":
        archive_json(
            direction="codex_to_server",
            kind="responses",
            transport="http",
            payload=payload_dict,
            account_id=account_id,
            method=method,
            url=url,
            headers=upstream_headers,
        )

    async def _stream_via_http_after_websocket_rejection(
        *,
        rejection_status: int | None,
        rejection_message: str,
    ) -> AsyncGenerator[str, None]:
        nonlocal transport, upstream_headers, method, remaining_request_timeout, timeout, started_at, payload_dict
        nonlocal payload_json

        logger.warning(
            "upstream_websocket_handshake_rejected request_id=%s status=%s target=%s retrying_transport=http",
            get_request_id(),
            rejection_status,
            _summarize_upstream_target(url),
        )
        _maybe_log_upstream_request_complete(
            kind="responses",
            url=url,
            headers=upstream_headers,
            method=method,
            started_at=started_at,
            status_code=rejection_status,
            error_code="upstream_websocket_handshake_rejected",
            error_message=rejection_message,
        )

        transport = "http"
        payload_dict = http_payload_dict
        payload_json = (
            json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":"))
            if "upstream_payload" in settings.trace_channels
            else None
        )
        upstream_headers = _build_upstream_headers(
            headers,
            access_token,
            account_id,
            routing_hint=(payload.model, payload.service_tier) if synthesize_routing_hint else None,
        )
        _apply_responses_lite_http_header(
            upstream_headers,
            payload_dict,
            preferred_order=native_header_order,
        )
        upstream_headers = apply_codex_installation_headers(
            upstream_headers,
            codex_installation_id,
            wire_profile=CODEX_0150_RESPONSES_HTTP_WIRE_PROFILE,
        )
        # This fallback rebuilds the headers from the raw inbound set, which
        # drops the scoping the websocket attempt applied. The body keeps it
        # (``http_payload_dict`` was derived after ``apply_thread_cache_identity``),
        # so without this the retry would go out with a scoped body and unscoped
        # headers -- one thread presenting two identities on one account.
        scope_session_headers(
            upstream_headers,
            thread_cache_identity,
            replace=_replace_header_preserving_position,
        )
        method = "POST"
        remaining_request_timeout = _remaining_total_timeout(
            request_total_timeout,
            pre_request_started_at,
            time.monotonic(),
        )
        timeout = aiohttp.ClientTimeout(
            total=remaining_request_timeout,
            sock_connect=effective_connect_timeout,
            sock_read=effective_idle_timeout,
        )
        started_at = time.monotonic()
        _maybe_log_upstream_request_start(
            kind="responses",
            url=url,
            headers=upstream_headers,
            method=method,
            payload_summary=_summarize_json_payload(payload_dict),
            payload_json=payload_json if "upstream_payload" in settings.trace_channels else None,
        )
        archive_json(
            direction="codex_to_server",
            kind="responses",
            transport="http",
            payload=payload_dict,
            account_id=account_id,
            method=method,
            url=url,
            headers=upstream_headers,
        )
        async with contextlib.aclosing(_stream_via_http(upstream_headers, timeout)) as http_events:
            async for event_block in http_events:
                yield event_block

    try:
        if transport == "websocket":
            try:
                async with contextlib.aclosing(
                    _stream_responses_via_websocket(
                        payload_dict=payload_dict,
                        protected_agent_control_output_occurrences=protected_agent_control_output_occurrences,
                        url=url,
                        headers=upstream_headers,
                        client_session=client_session,
                        effective_total_timeout=(remaining_request_timeout or settings.proxy_request_budget_seconds),
                        effective_connect_timeout=effective_connect_timeout,
                        effective_idle_timeout=effective_idle_timeout,
                        max_event_bytes=max_sse_event_bytes,
                        raise_for_status=raise_for_status,
                        account_id=account_id,
                        route=route,
                        codex_client=codex_client,
                        route_trace=route_trace,
                        enforce_openai_sdk_contract=enforce_openai_sdk_contract,
                        log_upstream_payload="upstream_payload" in settings.trace_channels,
                    )
                ) as ws_events:
                    async for event_block, event_type in ws_events:
                        if status_code is None:
                            status_code = 101
                        if event_type is not None and _is_response_stream_terminal_event_type(
                            event_type,
                            enforce_openai_sdk_contract=enforce_openai_sdk_contract,
                        ):
                            seen_terminal = True
                        yield event_block
            except aiohttp.WSServerHandshakeError as exc:
                if not _should_fallback_to_http_after_websocket_handshake_error(transport_mode, exc):
                    error_payload = _error_payload_from_websocket_handshake_error(exc)
                    error_code, error_message = _error_details_from_envelope(error_payload)
                    status_code = exc.status
                    if error_message is None:
                        error_message = exc.message or str(exc)
                    if error_code is None:
                        error_code = "upstream_error"
                    response_error_code = cast(str, error_code)
                    response_error_message = cast(str, error_message)
                    if raise_for_status:
                        raise ProxyResponseError(exc.status, error_payload) from exc
                    yield format_local_sse_event(
                        synthetic_stream_failure_event(
                            response_error_code, response_error_message, response_id=get_request_id()
                        )
                    )
                    return

                async with contextlib.aclosing(
                    _stream_via_http_after_websocket_rejection(
                        rejection_status=exc.status,
                        rejection_message=str(exc),
                    )
                ) as fallback_events:
                    async for event_block in fallback_events:
                        yield event_block
            except CodexTransportError as exc:
                if not _should_fallback_to_http_after_codex_transport_error(transport_mode, exc):
                    raise
                async with contextlib.aclosing(
                    _stream_via_http_after_websocket_rejection(
                        rejection_status=exc.status_code,
                        rejection_message=str(exc),
                    )
                ) as fallback_events:
                    async for event_block in fallback_events:
                        yield event_block
        else:
            async with contextlib.aclosing(_stream_via_http(upstream_headers, timeout)) as http_events:
                async for event_block in http_events:
                    yield event_block
    except ProxyResponseError as exc:
        status_code = exc.status_code
        raise
    except StreamIdleTimeoutError:
        error_code = "stream_idle_timeout"
        error_message = "Upstream stream idle timeout"
        failure_phase = "upstream"
        failure_detail = "stream_idle_timeout"
        failure_exception_type = "StreamIdleTimeoutError"
        retryable_same_contract = False
        yield format_local_sse_event(
            synthetic_stream_failure_event(
                "stream_idle_timeout",
                "Upstream stream idle timeout",
                response_id=get_request_id(),
            ),
        )
        return
    except StreamEventTooLargeError as exc:
        error_code = "stream_event_too_large"
        error_message = str(exc)
        yield format_local_sse_event(
            synthetic_stream_failure_event(
                "stream_event_too_large",
                str(exc),
                response_id=get_request_id(),
            ),
        )
        return
    except CircuitBreakerOpenError:
        error_code = "upstream_unavailable"
        error_message = "Upstream circuit breaker is open"
        yield format_local_sse_event(
            synthetic_stream_failure_event(
                "upstream_unavailable",
                "Upstream circuit breaker is open",
                response_id=get_request_id(),
            ),
        )
        return
    except CodexTransportError as exc:
        routed_error_code = exc.error_code or "upstream_unavailable"
        error_code = routed_error_code
        error_message = _codex_route_transport_error_message(
            route=route,
            route_trace=route_trace,
            operation="stream",
            exc=exc,
        )
        response_error_message = cast(str, error_message)
        failure_phase = exc.failure_phase or "upstream"
        failure_detail = "transport_error"
        failure_exception_type = type(exc).__name__
        retryable_same_contract = exc.retryable_same_contract and not exc.is_tls_verification_failure
        if routed_error_code == PROCESS_NETWORK_UNAVAILABLE_CODE and retryable_same_contract:
            # Routed Codex sessions are private to this attempt, so recovery
            # legitimately has no shared HTTP generation for compare-and-swap.
            raise _process_network_failure_error(
                response_error_message,
                exc,
                retryable_same_contract=True,
                failed_session=None,
            ) from exc
        if raise_for_status and retryable_same_contract:
            raise ProxyResponseError(
                exc.status_code or 502,
                openai_error(routed_error_code, response_error_message),
                failure_phase="connect",
                retryable_same_contract=True,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
                upstream_status_code=exc.status_code,
                upstream_error_code=routed_error_code,
            ) from exc
        yield format_local_sse_event(
            synthetic_stream_failure_event(routed_error_code, response_error_message, response_id=get_request_id()),
        )
        return
    except NativeEgressTransportError as exc:
        retryable_same_contract = exc.retryable_same_contract
        native_error_code = "upstream_unavailable" if retryable_same_contract else "upstream_error"
        native_error_message = str(exc) or "Native upstream request failed"
        error_code = native_error_code
        error_message = native_error_message
        failure_phase = exc.failure_phase
        failure_detail = "native_transport_error"
        failure_exception_type = type(exc).__name__
        if raise_for_status and retryable_same_contract:
            raise ProxyResponseError(
                502,
                openai_error(native_error_code, native_error_message),
                failure_phase="connect",
                retryable_same_contract=True,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
            ) from exc
        # ``retryable_same_contract`` answers whether another account may be
        # tried safely; it does not change the fact that this terminal was
        # manufactured for a transport failure.  Preserve that provenance so
        # the native-Codex boundary can turn even ambiguous (non-retryable)
        # helper failures back into the direct-style missing-terminal
        # lifecycle instead of leaking a synthetic ``response.failed``.
        yield format_local_sse_event(
            synthetic_transport_failure_event(
                response_failed_event(
                    native_error_code,
                    native_error_message,
                    response_id=get_request_id(),
                )
            ),
        )
        return
    except (NativeEgressProtocolError, NativeEgressError) as exc:
        native_error_code = "upstream_error"
        native_error_message = str(exc) or "Native upstream protocol failed"
        error_code = native_error_code
        error_message = native_error_message
        failure_phase = "upstream"
        failure_detail = "native_protocol_error"
        failure_exception_type = type(exc).__name__
        retryable_same_contract = False
        yield format_local_sse_event(
            synthetic_transport_failure_event(
                response_failed_event(native_error_code, native_error_message, response_id=get_request_id())
            ),
        )
        return
    except aiohttp.ClientError as exc:
        error_code = process_network_error_code(
            exc,
            fallback="upstream_unavailable",
            include_permanent_dns=not is_proxy_endpoint_failure(exc),
        )
        error_message = _codex_route_transport_error_message(
            route=route,
            route_trace=route_trace,
            operation="stream",
            exc=exc,
        )
        response_error_message = cast(str, error_message)
        pre_dispatch_connection_failure = is_pre_dispatch_connection_failure(exc)
        # Typed connector failures prove that neither the HTTP request nor the
        # websocket response.create frame was dispatched. TLS verification is
        # also pre-dispatch, but it is a stable configuration failure rather
        # than a transient condition worth retrying on another account.
        retryable_same_contract = pre_dispatch_connection_failure and not isinstance(exc, aiohttp.ClientSSLError)
        failure_phase = "connect" if pre_dispatch_connection_failure else "upstream"
        failure_detail = "transport_error"
        failure_exception_type = type(exc).__name__
        # Direct HTTP streams and direct upstream WebSockets both use this
        # leased session. Transport decides replay safety above, not whether
        # the concrete failed shared generation must be retired.
        if error_code == PROCESS_NETWORK_UNAVAILABLE_CODE:
            raise _process_network_failure_error(
                response_error_message,
                exc,
                retryable_same_contract=retryable_same_contract,
                failed_session=client_session,
            ) from exc
        if raise_for_status and retryable_same_contract:
            raise ProxyResponseError(
                502,
                openai_error(error_code or "upstream_unavailable", response_error_message),
                failure_phase="connect",
                retryable_same_contract=True,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
                failed_session=client_session,
            ) from exc
        yield format_local_sse_event(
            synthetic_stream_failure_event(
                error_code or "upstream_unavailable", response_error_message, response_id=get_request_id()
            ),
        )
        return
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError as exc:
        if isinstance(exc, aiohttp.ClientError):
            error_code = "upstream_unavailable"
            error_message = (
                _codex_route_transport_error_message(
                    route=route,
                    route_trace=route_trace,
                    operation="stream",
                    exc=exc,
                )
                if route is not None
                else str(exc) or "Request to upstream timed out"
            )
            response_error_message = cast(str, error_message)
            failure_phase = "upstream"
            failure_detail = "transport_error"
            failure_exception_type = type(exc).__name__
            retryable_same_contract = is_pre_dispatch_connection_failure(exc)
            yield format_local_sse_event(
                synthetic_stream_failure_event(
                    "upstream_unavailable", response_error_message, response_id=get_request_id()
                ),
            )
            return
        now = time.monotonic()
        idle_elapsed_seconds = max(0.0, now - last_stream_activity_at) if last_stream_activity_at is not None else None
        if (
            idle_elapsed_seconds is not None
            and effective_idle_timeout <= (request_total_timeout or effective_idle_timeout)
            and idle_elapsed_seconds >= effective_idle_timeout
        ):
            error_code = "stream_idle_timeout"
            error_message = "Upstream stream idle timeout"
            failure_phase = "upstream"
            failure_detail = "stream_idle_timeout"
            failure_exception_type = type(exc).__name__
            retryable_same_contract = False
            yield format_local_sse_event(
                synthetic_stream_failure_event(
                    "stream_idle_timeout",
                    "Upstream stream idle timeout",
                    response_id=get_request_id(),
                ),
            )
            return
        total_elapsed_seconds = max(0.0, now - pre_request_started_at)
        if request_total_timeout is None or total_elapsed_seconds < request_total_timeout:
            error_code = "upstream_unavailable"
            error_message = (
                _codex_route_transport_error_message(
                    route=route,
                    route_trace=route_trace,
                    operation="stream",
                    exc=exc,
                )
                if route is not None
                else str(exc) or "Request to upstream timed out"
            )
            response_error_message = cast(str, error_message)
            failure_phase = "upstream"
            failure_detail = "transport_error"
            failure_exception_type = type(exc).__name__
            retryable_same_contract = False
            yield format_local_sse_event(
                synthetic_stream_failure_event(
                    "upstream_unavailable",
                    response_error_message,
                    response_id=get_request_id(),
                ),
            )
            return
        error_code = "upstream_request_timeout"
        error_message = "Proxy request budget exhausted"
        failure_phase = "upstream"
        failure_detail = "request_timeout"
        failure_exception_type = type(exc).__name__
        retryable_same_contract = False
        yield format_local_sse_event(
            synthetic_stream_failure_event(
                "upstream_request_timeout",
                "Proxy request budget exhausted",
                response_id=get_request_id(),
            ),
        )
        return
    except GeneratorExit:
        error_code = "client_disconnected"
        error_message = "Downstream client disconnected before response.completed"
        failure_phase = "downstream"
        failure_detail = "client_disconnected_before_terminal_event"
        failure_exception_type = "GeneratorExit"
        retryable_same_contract = False
        raise
    except OSError as exc:
        error_code = process_network_error_code(
            exc,
            fallback="upstream_unavailable",
            include_permanent_dns=not is_proxy_endpoint_failure(exc),
        )
        error_message = _codex_route_transport_error_message(
            route=route,
            route_trace=route_trace,
            operation="stream",
            exc=exc,
        )
        response_error_message = cast(str, error_message)
        retryable_same_contract = transport == "http" and is_pre_dispatch_connection_failure(exc)
        failure_phase = "connect" if retryable_same_contract else "upstream"
        failure_detail = "transport_error"
        failure_exception_type = type(exc).__name__
        if error_code == PROCESS_NETWORK_UNAVAILABLE_CODE:
            raise _process_network_failure_error(
                response_error_message,
                exc,
                retryable_same_contract=retryable_same_contract,
                failed_session=client_session,
            ) from exc
        yield format_local_sse_event(
            synthetic_stream_failure_event(
                error_code or "upstream_unavailable", response_error_message, response_id=get_request_id()
            ),
        )
        return
    except Exception as exc:
        error_code = "upstream_error"
        error_message = _codex_route_transport_error_message(
            route=route,
            route_trace=route_trace,
            operation="stream",
            exc=exc,
        )
        response_error_message = cast(str, error_message)
        yield format_local_sse_event(
            synthetic_stream_failure_event("upstream_error", response_error_message, response_id=get_request_id())
        )
        return
    else:
        if not seen_terminal:
            error_code = "stream_incomplete"
            error_message = "Upstream closed stream without completion"
            yield format_local_sse_event(
                synthetic_stream_failure_event(
                    "stream_incomplete",
                    "Upstream closed stream without completion",
                    response_id=get_request_id(),
                ),
            )
    finally:
        _maybe_log_upstream_request_complete(
            kind="responses",
            url=url,
            headers=upstream_headers,
            method=method,
            started_at=started_at,
            status_code=status_code,
            error_code=error_code,
            error_message=error_message,
            failure_phase=failure_phase,
            failure_detail=failure_detail,
            failure_exception_type=failure_exception_type,
            retryable_same_contract=retryable_same_contract,
        )


def push_stream_timeout_overrides(
    *,
    connect_timeout_seconds: float | None = None,
    idle_timeout_seconds: float | None = None,
    total_timeout_seconds: float | None = None,
) -> tuple[
    float | None,
    float | None,
    float | None,
]:
    previous = (
        _STREAM_CONNECT_TIMEOUT_OVERRIDE.get(),
        _STREAM_IDLE_TIMEOUT_OVERRIDE.get(),
        _STREAM_TOTAL_TIMEOUT_OVERRIDE.get(),
    )
    _STREAM_CONNECT_TIMEOUT_OVERRIDE.set(connect_timeout_seconds)
    _STREAM_IDLE_TIMEOUT_OVERRIDE.set(idle_timeout_seconds)
    _STREAM_TOTAL_TIMEOUT_OVERRIDE.set(total_timeout_seconds)
    return previous


def pop_stream_timeout_overrides(
    tokens: tuple[
        float | None,
        float | None,
        float | None,
    ],
) -> None:
    connect_timeout, idle_timeout, total_timeout = tokens
    _STREAM_CONNECT_TIMEOUT_OVERRIDE.set(connect_timeout)
    _STREAM_IDLE_TIMEOUT_OVERRIDE.set(idle_timeout)
    _STREAM_TOTAL_TIMEOUT_OVERRIDE.set(total_timeout)


@contextlib.contextmanager
def override_stream_timeouts(
    *,
    connect_timeout_seconds: float | None = None,
    idle_timeout_seconds: float | None = None,
    total_timeout_seconds: float | None = None,
):
    tokens = push_stream_timeout_overrides(
        connect_timeout_seconds=connect_timeout_seconds,
        idle_timeout_seconds=idle_timeout_seconds,
        total_timeout_seconds=total_timeout_seconds,
    )
    try:
        yield
    finally:
        pop_stream_timeout_overrides(tokens)


def push_compact_timeout_overrides(
    *,
    connect_timeout_seconds: float | None = None,
    total_timeout_seconds: float | None = None,
) -> tuple[contextvars.Token[float | None], contextvars.Token[float | None]]:
    return (
        _COMPACT_CONNECT_TIMEOUT_OVERRIDE.set(connect_timeout_seconds),
        _COMPACT_TOTAL_TIMEOUT_OVERRIDE.set(total_timeout_seconds),
    )


def pop_compact_timeout_overrides(
    tokens: tuple[contextvars.Token[float | None], contextvars.Token[float | None]],
) -> None:
    connect_token, total_token = tokens
    _COMPACT_CONNECT_TIMEOUT_OVERRIDE.reset(connect_token)
    _COMPACT_TOTAL_TIMEOUT_OVERRIDE.reset(total_token)


def push_transcribe_timeout_overrides(
    *,
    connect_timeout_seconds: float | None = None,
    total_timeout_seconds: float | None = None,
) -> tuple[contextvars.Token[float | None], contextvars.Token[float | None]]:
    return (
        _TRANSCRIBE_CONNECT_TIMEOUT_OVERRIDE.set(connect_timeout_seconds),
        _TRANSCRIBE_TOTAL_TIMEOUT_OVERRIDE.set(total_timeout_seconds),
    )


def pop_transcribe_timeout_overrides(
    tokens: tuple[contextvars.Token[float | None], contextvars.Token[float | None]],
) -> None:
    connect_token, total_token = tokens
    _TRANSCRIBE_CONNECT_TIMEOUT_OVERRIDE.reset(connect_token)
    _TRANSCRIBE_TOTAL_TIMEOUT_OVERRIDE.reset(total_token)


async def compact_responses(
    payload: ResponsesCompactRequest,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    session: aiohttp.ClientSession | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    chatgpt_account_id: str | None = None,
    allow_direct_egress: bool = True,
    synthesize_routing_hint: bool = False,
    thread_cache_identity: ThreadCacheIdentity | None = None,
) -> CompactResponsePayload:
    async with lease_http_session(session) as client_session:
        transport = _CompactCommandTransport(
            payload=payload,
            headers=headers,
            access_token=access_token,
            account_id=account_id,
            session=client_session,
            route=route,
            codex_client=codex_client,
            route_trace=route_trace,
            chatgpt_account_id=chatgpt_account_id,
            allow_direct_egress=allow_direct_egress,
            synthesize_routing_hint=synthesize_routing_hint,
            thread_cache_identity=thread_cache_identity,
        )
        return await transport.execute()


@dataclass(slots=True)
class _CompactCommandTransport:
    payload: ResponsesCompactRequest
    headers: Mapping[str, str]
    access_token: str
    account_id: str | None
    session: aiohttp.ClientSession
    route: ResolvedUpstreamRoute | None = None
    codex_client: CodexClient | None = None
    route_trace: UpstreamProxyRouteTrace | None = None
    chatgpt_account_id: str | None = None
    allow_direct_egress: bool = False
    synthesize_routing_hint: bool = False
    thread_cache_identity: ThreadCacheIdentity | None = None

    async def execute(self) -> CompactResponsePayload:
        settings = with_dashboard_overrides(get_settings())
        native_header_order = _native_responses_header_order(self.headers)
        upstream_base = settings.upstream_base_url.rstrip("/")
        url = f"{upstream_base}/codex/responses"
        require_route_or_direct_egress_opt_in(
            route=self.route,
            allow_direct_egress=self.allow_direct_egress,
            operation="responses compact",
        )
        if self.route is None and self.route_trace is not None:
            self.route_trace.record_direct()
        upstream_account_id = self.chatgpt_account_id or self.account_id
        upstream_headers = _build_upstream_headers(
            self.headers,
            self.access_token,
            upstream_account_id,
            accept="text/event-stream",
            routing_hint=(self.payload.model, self.payload.service_tier) if self.synthesize_routing_hint else None,
        )
        scope_session_headers(
            upstream_headers,
            self.thread_cache_identity,
            replace=_replace_header_preserving_position,
        )
        pre_request_started_at = time.monotonic()
        compact_timeout_seconds = _effective_compact_total_timeout(settings.compact_request_budget_seconds)
        compact_idle_timeout_seconds = _effective_compact_total_timeout(None) or settings.stream_idle_timeout_seconds
        effective_connect_timeout = _effective_compact_connect_timeout(settings.upstream_connect_timeout_seconds)
        payload_dict = _responses_compact_payload_for_responses_endpoint(self.payload)
        payload_dict["store"] = False
        payload_dict["stream"] = True
        payload_dict = await _inline_input_image_urls(
            payload_dict,
            _as_image_fetch_session(self.session),
            effective_connect_timeout,
        )
        _finalize_responses_lite_reasoning_context(
            payload_dict,
            responses_lite=_payload_uses_responses_lite(payload_dict),
        )
        _apply_responses_lite_http_header(
            upstream_headers,
            payload_dict,
            preferred_order=native_header_order,
        )
        # Strictly before the wire-budget check: a request sitting on the
        # response.create byte ceiling must be validated against the size it is
        # actually sent at, not the pre-injection size.
        apply_thread_cache_identity(payload_dict, self.thread_cache_identity)
        try:
            validate_compact_input_wire_budget(payload_dict)
        except ClientPayloadError as exc:
            error = openai_error(
                exc.code or "invalid_request_error",
                str(exc),
                error_type=exc.error_type or "invalid_request_error",
            )
            if exc.param is not None:
                error["error"]["param"] = exc.param
            raise ProxyResponseError(400, error) from exc
        now = time.monotonic()
        compact_timeout_seconds = _remaining_total_timeout(
            compact_timeout_seconds,
            pre_request_started_at,
            now,
        )
        effective_connect_timeout = max(
            0.001,
            _remaining_total_timeout(
                effective_connect_timeout,
                pre_request_started_at,
                now,
            )
            or effective_connect_timeout,
        )
        timeout = aiohttp.ClientTimeout(
            total=compact_timeout_seconds,
            sock_connect=effective_connect_timeout,
            sock_read=compact_timeout_seconds,
        )
        started_at = time.monotonic()
        status_code: int | None = None
        error_code: str | None = None
        error_message: str | None = None
        failure_phase: str | None = None
        payload_object: str | None = None
        failure_detail: str | None = None
        failure_exception_type: str | None = None
        retryable_same_contract: bool | None = None
        _maybe_log_upstream_request_start(
            kind="responses_compact",
            url=url,
            headers=upstream_headers,
            method="POST",
            payload_summary=_summarize_json_payload(payload_dict),
            payload_json=json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":"))
            if "upstream_payload" in settings.trace_channels
            else None,
        )
        archive_json(
            direction="codex_to_server",
            kind="compact",
            transport="http",
            payload=payload_dict,
            account_id=self.account_id,
            method="POST",
            url=url,
            headers=upstream_headers,
        )
        sse_options = NativeSseOptions(
            compact_idle_timeout_seconds,
            MAX_SSE_EVENT_BYTES,
            content_type_aware=True,
            collect_compact=True,
        )

        @asynccontextmanager
        async def _direct_response_context() -> AsyncGenerator[aiohttp.ClientResponse | NativeEgressResponse]:
            native_client = discover_native_egress_client()
            if native_client is not None:
                try:
                    native_response = await native_client.request(
                        NativeEgressRequest(
                            method="POST",
                            url=url,
                            headers=upstream_headers,
                            body=json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":")).encode("utf-8"),
                            timeout_seconds=compact_timeout_seconds,
                            connect_timeout_seconds=effective_connect_timeout,
                            response_head_timeout_seconds=compact_timeout_seconds,
                            proxy_url=resolve_http_proxy_from_env(url),
                            sse=sse_options,
                        )
                    )
                except NativeEgressUnavailable:
                    pass
                else:
                    async with native_response:
                        yield native_response
                    return
            async with self.session.post(
                url, json=payload_dict, headers=upstream_headers, timeout=timeout
            ) as python_response:
                yield python_response

        compact_deadline = asyncio.timeout(compact_timeout_seconds)

        @asynccontextmanager
        async def _response_context() -> AsyncGenerator[
            aiohttp.ClientResponse | NativeEgressResponse | _CodexSSEResponse
        ]:
            if self.route is None:
                async with _service_circuit_breaker_context(
                    cast(AsyncContextManager[aiohttp.ClientResponse], _direct_response_context()),
                    settings=settings,
                    account_id=self.account_id,
                    deadline=compact_deadline,
                ) as response:
                    yield response
                return
            owns_codex_client = self.codex_client is None
            active_codex_client = self.codex_client or CodexClient(create_codex_session())
            raw_response: Any = None
            try:
                request_kwargs: dict[str, Any] = {
                    "json": payload_dict,
                    "headers": upstream_headers,
                    "timeout": timeout,
                    "buffer_response": False,
                    "native_sse": sse_options,
                }
                request_with_metadata = getattr(active_codex_client, "request_with_route_metadata", None)
                if callable(request_with_metadata):
                    try:
                        result = await request_with_metadata("POST", url, route=self.route, **request_kwargs)
                    except CodexTransportError as exc:
                        _record_transport_error_route(self.route_trace, exc)
                        raise
                    raw_response = result.response
                    if self.route_trace is not None:
                        self.route_trace.record(route=result.route, fallback_used=result.fallback_used)
                else:
                    raw_response = await active_codex_client.request("POST", url, route=self.route, **request_kwargs)
                    if self.route_trace is not None:
                        self.route_trace.record(route=self.route, fallback_used=False)
                yield (
                    raw_response if isinstance(raw_response, NativeEgressResponse) else _CodexSSEResponse(raw_response)
                )
            finally:
                try:
                    if raw_response is not None:
                        cancellation = await _await_cleanup_deferring_cancellation(release_codex_response(raw_response))
                        if cancellation is not None:
                            raise cancellation
                finally:
                    if owns_codex_client:
                        cancellation = await _await_cleanup_deferring_cancellation(active_codex_client.close())
                        if cancellation is not None:
                            raise cancellation

        try:
            # Native-to-aiohttp and routed fallback must share the budget with response reads.
            async with compact_deadline, _response_context() as resp:
                status_code = resp.status
                if resp.status >= 400:
                    if self.route is not None:
                        error_payload = await _codex_error_payload_from_response(resp)
                    elif isinstance(resp, NativeEgressResponse):
                        error_payload = await _error_payload_from_raw_body(cast(ErrorResponse, resp), await resp.read())
                    else:
                        error_payload = await _error_payload_from_response(cast(ErrorResponse, resp))
                    archive_json(
                        direction="server_to_codex",
                        kind="compact",
                        transport="http",
                        payload=error_payload,
                        account_id=self.account_id,
                        method="POST",
                        url=url,
                        status_code=status_code,
                        headers=upstream_headers,
                    )
                    error_code, error_message = _error_details_from_envelope(error_payload)
                    failure_phase = "status"
                    failure_detail = error_message
                    retryable_same_contract = False
                    raise ProxyResponseError(
                        resp.status,
                        error_payload,
                        failure_phase=failure_phase,
                        retryable_same_contract=retryable_same_contract,
                        failure_detail=failure_detail,
                        upstream_status_code=resp.status,
                    )
                try:
                    data = await _compact_response_payload_from_success_response(
                        resp,
                        idle_timeout_seconds=compact_idle_timeout_seconds,
                        max_event_bytes=MAX_SSE_EVENT_BYTES,
                    )
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                    message = str(exc) or "Request to upstream timed out"
                    error_code = process_network_error_code(
                        exc,
                        fallback="upstream_unavailable",
                        include_permanent_dns=not is_proxy_endpoint_failure(exc),
                    )
                    error_message = message
                    failure_phase = "body_read"
                    failure_detail = message
                    failure_exception_type = type(exc).__name__
                    retryable_same_contract = False
                    raise ProxyResponseError(
                        502,
                        openai_error(error_code, message),
                        failure_phase=failure_phase,
                        retryable_same_contract=retryable_same_contract,
                        failure_detail=failure_detail,
                        failure_exception_type=failure_exception_type,
                        upstream_status_code=resp.status,
                        failed_session=_failed_shared_session_for_process_network_error(error_code, self.session),
                    ) from exc
                except (StreamIdleTimeoutError, StreamEventTooLargeError) as exc:
                    raise _proxy_response_error_from_compact_sse_stream_exception(
                        exc,
                        upstream_status_code=resp.status,
                    ) from exc
                except (ProxyResponseError, NativeEgressError):
                    raise
                except Exception as exc:
                    error_code = "upstream_error"
                    error_message = "Invalid JSON from upstream"
                    failure_phase = "parse"
                    failure_detail = str(exc) or error_message
                    failure_exception_type = type(exc).__name__
                    raise ProxyResponseError(
                        502,
                        openai_error("upstream_error", "Invalid JSON from upstream"),
                        failure_phase=failure_phase,
                        failure_detail=failure_detail,
                        failure_exception_type=failure_exception_type,
                        upstream_status_code=resp.status,
                    ) from exc
                raw_data = data
                data = _normalize_compact_response_payload_shape(data)
                parsed = parse_compact_response_payload(data)
                archive_json(
                    direction="server_to_codex",
                    kind="compact",
                    transport="http",
                    payload=raw_data,
                    account_id=self.account_id,
                    method="POST",
                    url=url,
                    status_code=status_code,
                    headers=upstream_headers,
                )
                if parsed:
                    payload_object = parsed.object
                    return parsed
                error_code = "upstream_error"
                error_message = "Unexpected upstream payload"
                failure_phase = "parse"
                failure_detail = f"payload_type={type(data).__name__}"
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_error", "Unexpected upstream payload"),
                    failure_phase=failure_phase,
                    failure_detail=failure_detail,
                    upstream_status_code=resp.status,
                )
        except ProxyResponseError as exc:
            if error_code is None and error_message is None:
                error_code, error_message = _error_details_from_envelope(exc.payload)
            failure_phase = failure_phase or exc.failure_phase
            failure_detail = failure_detail or exc.failure_detail
            failure_exception_type = failure_exception_type or exc.failure_exception_type
            if retryable_same_contract is None:
                retryable_same_contract = exc.retryable_same_contract
            raise
        except CircuitBreakerOpenError as exc:
            error_code = "upstream_unavailable"
            error_message = "Upstream circuit breaker is open"
            failure_phase = "connect"
            failure_detail = str(exc)
            failure_exception_type = type(exc).__name__
            retryable_same_contract = True
            raise ProxyResponseError(
                503,
                openai_error("upstream_unavailable", error_message),
                failure_phase=failure_phase,
                retryable_same_contract=retryable_same_contract,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
            ) from exc
        except NativeEgressError as exc:
            transport_error = exc if isinstance(exc, NativeEgressTransportError) else None
            failure_phase = (
                "body_read"
                if status_code is not None
                else (transport_error.failure_phase if transport_error is not None else "protocol")
            )
            retryable_same_contract = bool(
                status_code is None
                and transport_error is not None
                and transport_error.retryable_same_contract
                and not transport_error.is_tls_verification_failure
            )
            process_failure = transport_error is not None and transport_error.failure_phase in {
                "helper_exit",
                "helper_read",
                "helper_write",
                "shutdown",
            }
            error_code = PROCESS_NETWORK_UNAVAILABLE_CODE if process_failure else "upstream_unavailable"
            error_message = "Native compact upstream request failed"
            failure_detail = "native_transport_error"
            failure_exception_type = type(exc).__name__
            raise ProxyResponseError(
                502,
                openai_error(error_code, error_message),
                failure_phase=failure_phase,
                retryable_same_contract=retryable_same_contract,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
                upstream_status_code=status_code,
                failed_session=None,
            ) from exc
        except CodexTransportError as exc:
            error_code = exc.error_code or "upstream_unavailable"
            error_message = _codex_route_transport_error_message(
                route=self.route,
                route_trace=self.route_trace,
                operation="compact",
                exc=exc,
            )
            failure_phase = exc.failure_phase or ("connect" if exc.retryable_same_contract else "upstream")
            failure_detail = "transport_error"
            failure_exception_type = type(exc).__name__
            retryable_same_contract = exc.retryable_same_contract
            raise ProxyResponseError(
                502,
                openai_error(error_code, error_message),
                failure_phase=failure_phase,
                retryable_same_contract=retryable_same_contract,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
                failed_session=None,
            ) from exc
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            message = str(exc) or "Request to upstream timed out"
            error_code = process_network_error_code(
                exc,
                fallback="upstream_unavailable",
                include_permanent_dns=not is_proxy_endpoint_failure(exc),
            )
            error_message = message
            retryable_same_contract = status_code is None and is_pre_dispatch_connection_failure(exc)
            if status_code is not None:
                failure_phase = "body_read"
            else:
                failure_phase = "connect" if retryable_same_contract else "request"
            failure_detail = message
            failure_exception_type = type(exc).__name__
            raise ProxyResponseError(
                502,
                openai_error(error_code, message),
                failure_phase=failure_phase,
                retryable_same_contract=retryable_same_contract,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
                upstream_status_code=status_code,
                failed_session=_failed_shared_session_for_process_network_error(error_code, self.session),
            ) from exc
        except OSError as exc:
            message = str(exc) or "Request to upstream failed"
            error_code = process_network_error_code(
                exc,
                fallback="upstream_unavailable",
                include_permanent_dns=not is_proxy_endpoint_failure(exc),
            )
            error_message = message
            failure_phase = "request"
            failure_detail = message
            failure_exception_type = type(exc).__name__
            retryable_same_contract = False
            raise ProxyResponseError(
                502,
                openai_error(error_code, message),
                failure_phase=failure_phase,
                retryable_same_contract=False,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
                failed_session=_failed_shared_session_for_process_network_error(error_code, self.session),
            ) from exc
        except Exception as exc:
            if self.route is None:
                raise
            message = str(exc) or "Request to upstream failed before response"
            error_code = "upstream_unavailable"
            error_message = message
            failure_phase = "request"
            failure_detail = message
            failure_exception_type = type(exc).__name__
            retryable_same_contract = False
            raise ProxyResponseError(
                502,
                openai_error("upstream_unavailable", message),
                failure_phase=failure_phase,
                retryable_same_contract=False,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
            ) from exc
        finally:
            _maybe_log_upstream_request_complete(
                kind="responses_compact",
                url=url,
                headers=upstream_headers,
                method="POST",
                started_at=started_at,
                status_code=status_code,
                error_code=error_code,
                error_message=error_message,
                failure_phase=failure_phase,
                payload_object=payload_object,
                failure_detail=failure_detail,
                failure_exception_type=failure_exception_type,
                retryable_same_contract=retryable_same_contract,
            )


def _codex_response_status(response: Any) -> int:
    value = getattr(response, "status_code", getattr(response, "status", None))
    if value is None:
        return 0
    return int(value)


async def _codex_response_json(response: Any, *, content_type: str | None = "application/json") -> Any:
    if isinstance(response, (aiohttp.ClientResponse, _CodexSSEResponse)):
        return await response.json(content_type=content_type)
    json_method = getattr(response, "json", None)
    if callable(json_method):
        result = json_method()
        if asyncio.iscoroutine(result):
            return await result
        return result
    text = await _codex_response_text(response)
    return json.loads(text)


async def _codex_response_text(response: Any) -> str:
    text_value = getattr(response, "text", None)
    if isinstance(text_value, str):
        return text_value
    content = await _codex_response_body(response)
    return content.decode("utf-8", errors="replace")


async def _codex_response_body(response: Any) -> bytes:
    content = getattr(response, "content", None)
    if isinstance(content, bytes):
        return content
    if isinstance(content, str):
        return content.encode()
    acontent = getattr(response, "acontent", None)
    if callable(acontent):
        result = acontent()
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, bytes):
            return result
        if isinstance(result, str):
            return result.encode()
    read = getattr(response, "read", None)
    if callable(read):
        result = read()
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, bytes):
            return result
        if isinstance(result, str):
            return result.encode()
    return b""


def _codex_response_headers(response: Any) -> dict[str, str]:
    headers = getattr(response, "headers", {}) or {}
    return {str(key): str(value) for key, value in headers.items()}


async def _codex_error_payload_from_response(response: Any) -> OpenAIErrorEnvelope:
    body = await _codex_response_body(response)
    status = _codex_response_status(response)
    try:
        data: object | None = json.loads(body)
        text = None
    except Exception:
        data = None
        text = body.decode("utf-8", errors="replace")
    if is_json_mapping(data):
        payload_data = cast(dict[str, JsonValue], data)
        error = parse_error_payload(payload_data)
        if error:
            return {"error": _openai_error_detail(error)}
        message = _extract_upstream_message(payload_data)
        if message:
            return openai_error("upstream_error", message)
    message = (text or "").strip() or f"Upstream error: HTTP {status}"
    return openai_error("upstream_error", message)


async def thread_goal_request(
    operation: str,
    payload: Mapping[str, JsonValue],
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    *,
    method: str = "POST",
    timeout_seconds: float | None = None,
    base_url: str | None = None,
    session: aiohttp.ClientSession | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = True,
) -> dict[str, JsonValue]:
    settings = with_dashboard_overrides(get_settings())
    upstream_base = (base_url or settings.upstream_base_url).rstrip("/")
    url = f"{upstream_base}/codex/thread/goal/{operation}"
    upstream_headers = _build_upstream_headers(headers, access_token, account_id, accept="application/json")
    request_method = method.upper()
    total_timeout = (
        max(0.001, timeout_seconds)
        if timeout_seconds is not None
        else _effective_stream_timeout(settings.proxy_request_budget_seconds, "total")
    )
    connect_timeout = min(
        _effective_stream_timeout(settings.upstream_connect_timeout_seconds, "connect"),
        total_timeout,
    )
    timeout = aiohttp.ClientTimeout(
        total=total_timeout,
        sock_connect=connect_timeout,
        sock_read=total_timeout,
    )
    require_route_or_direct_egress_opt_in(
        route=route,
        allow_direct_egress=allow_direct_egress,
        operation=f"thread goal {operation}",
    )
    if route is None and route_trace is not None:
        route_trace.record_direct()
    if route is not None:
        lease = None
        client_session = None
    elif session is None:
        lease = await acquire_http_client()
        client_session = lease.client.session
    else:
        lease = None
        client_session = session
    started_at = time.monotonic()
    status_code: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    payload_dict = dict(payload)
    _maybe_log_upstream_request_start(
        kind=f"thread_goal_{operation}",
        url=url,
        headers=upstream_headers,
        method=request_method,
        payload_summary=_summarize_json_payload(payload_dict),
        payload_json=json.dumps(payload_dict, ensure_ascii=True, separators=(",", ":"))
        if "upstream_payload" in settings.trace_channels
        else None,
    )
    try:
        request_kwargs: dict[str, Any] = {
            "headers": upstream_headers,
            "timeout": total_timeout if route is not None else timeout,
        }
        if request_method == "GET":
            request_kwargs["params"] = {key: str(value) for key, value in payload_dict.items() if value is not None}
        else:
            request_kwargs["json"] = payload_dict
        if route is not None:
            owns_codex_client = codex_client is None
            active_codex_client = codex_client or CodexClient(create_codex_session())
            try:
                request_with_metadata = getattr(active_codex_client, "request_with_route_metadata", None)
                if callable(request_with_metadata):
                    try:
                        result = await request_with_metadata(request_method, url, route=route, **request_kwargs)
                    except CodexTransportError as exc:
                        _record_transport_error_route(route_trace, exc)
                        raise
                    response = result.response
                    if route_trace is not None:
                        route_trace.record(route=result.route, fallback_used=result.fallback_used)
                else:
                    response = await active_codex_client.request(request_method, url, route=route, **request_kwargs)
                    if route_trace is not None:
                        route_trace.record(route=route, fallback_used=False)
            finally:
                if owns_codex_client:
                    close = getattr(active_codex_client, "close", None)
                    if callable(close):
                        await close()
            status_code = _codex_response_status(response)
            if status_code >= 400:
                error_payload = await _codex_error_payload_from_response(response)
                error_code, error_message = _error_details_from_envelope(error_payload)
                raise ProxyResponseError(status_code, error_payload)
            try:
                data = await _codex_response_json(response)
            except Exception as exc:
                error_code = "upstream_error"
                error_message = "Invalid JSON from upstream"
                raise ProxyResponseError(502, openai_error("upstream_error", "Invalid JSON from upstream")) from exc
            if isinstance(data, dict):
                return cast(dict[str, JsonValue], data)
            error_code = "upstream_error"
            error_message = "Unexpected upstream payload"
            raise ProxyResponseError(502, openai_error("upstream_error", "Unexpected upstream payload"))
        assert client_session is not None
        async with _service_circuit_breaker_context(
            client_session.request(request_method, url, **request_kwargs),
            settings=settings,
            account_id=account_id,
        ) as resp:
            status_code = resp.status
            if resp.status >= 400:
                try:
                    error_payload = await _error_payload_from_response(resp)
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    message = str(exc) or "Request to upstream timed out"
                    error_code = "upstream_unavailable"
                    error_message = message
                    raise ProxyResponseError(
                        resp.status,
                        openai_error("upstream_unavailable", message),
                        failure_phase="status",
                    ) from exc
                error_code, error_message = _error_details_from_envelope(error_payload)
                raise ProxyResponseError(resp.status, error_payload, failure_phase="status")
            try:
                data = await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                message = str(exc) or "Request to upstream timed out"
                error_code = "upstream_unavailable"
                error_message = message
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_unavailable", message),
                    failure_phase="body_read",
                ) from exc
            except Exception as exc:
                error_code = "upstream_error"
                error_message = "Invalid JSON from upstream"
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_error", "Invalid JSON from upstream"),
                    failure_phase="parse",
                ) from exc
            if isinstance(data, dict):
                return cast(dict[str, JsonValue], data)
            error_code = "upstream_error"
            error_message = "Unexpected upstream payload"
            raise ProxyResponseError(
                502,
                openai_error("upstream_error", "Unexpected upstream payload"),
                failure_phase="parse",
            )
    except ProxyResponseError as exc:
        if error_code is None and error_message is None:
            error_code, error_message = _error_details_from_envelope(exc.payload)
        raise
    except CircuitBreakerOpenError as exc:
        error_code = "upstream_unavailable"
        error_message = "Upstream circuit breaker is open"
        raise ProxyResponseError(
            503,
            openai_error("upstream_unavailable", error_message),
            failure_phase="connect",
        ) from exc
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        message = str(exc) or "Request to upstream timed out"
        error_code = "upstream_unavailable"
        error_message = message
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", message),
            failure_phase="connect",
        ) from exc
    except Exception as exc:
        if route is None:
            raise
        message = str(exc) or "Request to upstream failed before response"
        error_code = "upstream_unavailable"
        error_message = message
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", message),
            failure_phase="connect",
        ) from exc
    finally:
        try:
            _maybe_log_upstream_request_complete(
                kind=f"thread_goal_{operation}",
                url=url,
                headers=upstream_headers,
                method=request_method,
                started_at=started_at,
                status_code=status_code,
                error_code=error_code,
                error_message=error_message,
            )
        finally:
            if lease is not None:
                await lease.close()


async def codex_control_request(
    path: str,
    *,
    method: str,
    payload: bytes | None,
    query_params: Mapping[str, str] | Sequence[tuple[str, str]],
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    timeout_seconds: float | None = None,
    base_url: str | None = None,
    session: aiohttp.ClientSession | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    privacy_policy: CodexControlRequestPrivacyPolicy = CodexControlRequestPrivacyPolicy.STANDARD,
    allow_direct_egress: bool = True,
) -> CodexControlResponse:
    settings = with_dashboard_overrides(get_settings())
    upstream_base = (base_url or settings.upstream_base_url).rstrip("/")
    normalized_path = path.strip("/")
    effective_privacy_policy = (
        CodexControlRequestPrivacyPolicy.PRIVATE_REALTIME if normalized_path == "realtime/calls" else privacy_policy
    )
    upstream_path = normalized_path if normalized_path.startswith("wham/") else f"codex/{normalized_path}"
    url = f"{upstream_base}/{upstream_path}"
    request_method = method.upper()
    upstream_headers = _build_upstream_headers(headers, access_token, account_id, accept=headers.get("accept", "*/*"))
    content_type = next((value for key, value in headers.items() if key.lower() == "content-type"), None)
    if content_type:
        _replace_header_preserving_position(
            upstream_headers, "content-type", content_type, fallback_name="Content-Type"
        )
    elif payload is None:
        for name in list(upstream_headers):
            if name.lower() == "content-type":
                del upstream_headers[name]
    total_timeout = (
        max(0.001, timeout_seconds)
        if timeout_seconds is not None
        else _effective_stream_timeout(settings.proxy_request_budget_seconds, "total")
    )
    connect_timeout = min(
        _effective_stream_timeout(settings.upstream_connect_timeout_seconds, "connect"),
        total_timeout,
    )
    timeout = aiohttp.ClientTimeout(
        total=total_timeout,
        sock_connect=connect_timeout,
        sock_read=total_timeout,
    )
    require_route_or_direct_egress_opt_in(
        route=route,
        allow_direct_egress=allow_direct_egress,
        operation=f"Codex control {normalized_path}",
    )
    if route is None and route_trace is not None:
        route_trace.record_direct()
    if route is not None:
        lease = None
        client_session = None
    elif session is None:
        lease = await acquire_http_client()
        client_session = lease.client.session
    else:
        lease = None
        client_session = session
    started_at = time.monotonic()
    status_code: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    payload_summary: dict[str, JsonValue] | None = None
    sensitive_realtime_payload = effective_privacy_policy.redacts_sensitive_details
    if not sensitive_realtime_payload and payload and content_type and "json" in content_type.lower():
        with contextlib.suppress(Exception):
            decoded = json.loads(payload)
            if isinstance(decoded, dict):
                payload_summary = cast(dict[str, JsonValue], decoded)
    _maybe_log_upstream_request_start(
        kind=f"codex_control_{normalized_path.replace('/', '_')}",
        url=url,
        headers=upstream_headers,
        method=request_method,
        payload_summary=(
            "sensitive realtime payload redacted"
            if sensitive_realtime_payload
            else _summarize_json_payload(payload_summary or {})
        ),
        payload_json=(
            payload.decode("utf-8", errors="replace")
            if not sensitive_realtime_payload and payload is not None and "upstream_payload" in settings.trace_channels
            else None
        ),
        privacy_policy=effective_privacy_policy,
    )
    try:
        if route is not None:
            owns_codex_client = codex_client is None
            active_codex_client = codex_client or CodexClient(create_codex_session())
            try:
                request_kwargs = {
                    "route": route,
                    "params": query_params,
                    "data": payload,
                    "headers": upstream_headers,
                    "timeout": total_timeout,
                }
                request_with_metadata = getattr(active_codex_client, "request_with_route_metadata", None)
                if callable(request_with_metadata):
                    try:
                        result = await request_with_metadata(request_method, url, **request_kwargs)
                    except CodexTransportError as exc:
                        _record_transport_error_route(route_trace, exc)
                        raise
                    response = result.response
                    if route_trace is not None:
                        route_trace.record(route=result.route, fallback_used=result.fallback_used)
                else:
                    response = await active_codex_client.request(request_method, url, **request_kwargs)
                    if route_trace is not None:
                        route_trace.record(route=route, fallback_used=False)
            finally:
                if owns_codex_client:
                    close = getattr(active_codex_client, "close", None)
                    if callable(close):
                        await close()
            status_code = _codex_response_status(response)
            body = await _codex_response_body(response)
            if status_code >= 400:
                error_payload = await _codex_error_payload_from_response(response)
                error_code, error_message = _error_details_from_envelope(error_payload)
                raise ProxyResponseError(status_code, error_payload)
            return CodexControlResponse(
                status_code=status_code,
                body=body,
                headers=_codex_response_headers(response),
            )
        assert client_session is not None
        async with _service_circuit_breaker_context(
            client_session.request(
                request_method,
                url,
                params=query_params,
                data=payload,
                headers=upstream_headers,
                timeout=timeout,
            ),
            settings=settings,
            account_id=account_id,
        ) as resp:
            status_code = resp.status
            try:
                body = await resp.read()
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                message = str(exc) or "Request to upstream timed out"
                error_code = "upstream_unavailable"
                error_message = message
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_unavailable", message),
                    failure_phase="body_read",
                ) from exc
            if resp.status >= 400:
                error_payload = await _error_payload_from_raw_body(resp, body)
                error_code, error_message = _error_details_from_envelope(error_payload)
                raise ProxyResponseError(resp.status, error_payload, failure_phase="status")
            return CodexControlResponse(
                status_code=resp.status,
                body=body,
                headers={key: value for key, value in resp.headers.items()},
            )
    except ProxyResponseError as exc:
        if error_code is None and error_message is None:
            error_code, error_message = _error_details_from_envelope(exc.payload)
        raise
    except CircuitBreakerOpenError as exc:
        error_code = "upstream_unavailable"
        error_message = "Upstream circuit breaker is open"
        raise ProxyResponseError(
            503,
            openai_error("upstream_unavailable", error_message),
            failure_phase="connect",
        ) from exc
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        message = str(exc) or "Request to upstream timed out"
        error_code = "upstream_unavailable"
        error_message = message
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", message),
            failure_phase="connect",
        ) from exc
    except Exception as exc:
        if route is None:
            raise
        message = str(exc) or "Request to upstream failed before response"
        error_code = "upstream_unavailable"
        error_message = message
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", message),
            failure_phase="connect",
        ) from exc
    finally:
        try:
            _maybe_log_upstream_request_complete(
                kind=f"codex_control_{normalized_path.replace('/', '_')}",
                url=url,
                headers=upstream_headers,
                method=request_method,
                started_at=started_at,
                status_code=status_code,
                error_code=error_code,
                error_message=error_message,
                privacy_policy=effective_privacy_policy,
            )
        finally:
            if lease is not None:
                await lease.close()


async def transcribe_audio(
    audio_bytes: bytes,
    *,
    filename: str,
    content_type: str | None,
    prompt: str | None,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    base_url: str | None = None,
    session: aiohttp.ClientSession | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = True,
) -> dict[str, JsonValue]:
    async with lease_http_session(session) as client_session:
        return await _transcribe_audio_with_session(
            audio_bytes,
            filename=filename,
            content_type=content_type,
            prompt=prompt,
            headers=headers,
            access_token=access_token,
            account_id=account_id,
            base_url=base_url,
            session=client_session,
            route=route,
            codex_client=codex_client,
            route_trace=route_trace,
            allow_direct_egress=allow_direct_egress,
        )


async def _transcribe_audio_with_session(
    audio_bytes: bytes,
    *,
    filename: str,
    content_type: str | None,
    prompt: str | None,
    headers: Mapping[str, str],
    access_token: str,
    account_id: str | None,
    session: aiohttp.ClientSession,
    base_url: str | None = None,
    route: ResolvedUpstreamRoute | None = None,
    codex_client: CodexClient | None = None,
    route_trace: UpstreamProxyRouteTrace | None = None,
    allow_direct_egress: bool = False,
) -> dict[str, JsonValue]:
    settings = with_dashboard_overrides(get_settings())
    upstream_base = (base_url or settings.upstream_base_url).rstrip("/")
    url = f"{upstream_base}/transcribe"
    upstream_headers = _build_upstream_transcribe_headers(
        headers,
        access_token,
        account_id,
    )

    effective_total_timeout = _effective_transcribe_total_timeout(
        settings.transcription_request_budget_seconds,
    )
    effective_connect_timeout = _effective_transcribe_connect_timeout(settings.upstream_connect_timeout_seconds)
    timeout = aiohttp.ClientTimeout(
        total=effective_total_timeout,
        sock_connect=effective_connect_timeout,
        sock_read=effective_total_timeout,
    )
    require_route_or_direct_egress_opt_in(
        route=route,
        allow_direct_egress=allow_direct_egress,
        operation="audio transcription",
    )
    if route is None and route_trace is not None:
        route_trace.record_direct()

    normalized_filename = filename.strip() if filename else ""
    if not normalized_filename:
        normalized_filename = "audio.wav"
    normalized_content_type = content_type.strip() if content_type else ""
    if not normalized_content_type:
        normalized_content_type = "application/octet-stream"

    form = aiohttp.FormData()
    form.add_field(
        "file",
        audio_bytes,
        filename=normalized_filename,
        content_type=normalized_content_type,
    )
    if prompt is not None:
        form.add_field("prompt", prompt)

    client_session = session
    started_at = time.monotonic()
    status_code: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    metadata = _summarize_transcription_payload(
        filename=normalized_filename,
        content_type=normalized_content_type,
        prompt=prompt,
        audio_bytes=audio_bytes,
    )
    _maybe_log_upstream_request_start(
        kind="transcribe",
        url=url,
        headers=upstream_headers,
        method="POST",
        payload_summary=json.dumps(metadata, ensure_ascii=True, separators=(",", ":")),
        payload_json=json.dumps(metadata, ensure_ascii=True, separators=(",", ":"))
        if "upstream_payload" in settings.trace_channels
        else None,
    )
    try:
        if route is not None:
            owns_codex_client = codex_client is None
            active_codex_client = codex_client or CodexClient(create_codex_session())
            data_fields: dict[str, str] = {}
            if prompt is not None:
                data_fields["prompt"] = prompt
            try:
                request_with_metadata = getattr(active_codex_client, "request_with_route_metadata", None)
                request_kwargs: dict[str, Any] = {
                    "files": {
                        "file": (
                            normalized_filename,
                            audio_bytes,
                            normalized_content_type,
                        )
                    },
                    "data": data_fields,
                    "headers": upstream_headers,
                    "timeout": effective_total_timeout,
                }
                if callable(request_with_metadata):
                    try:
                        result = await request_with_metadata("POST", url, route=route, **request_kwargs)
                    except CodexTransportError as exc:
                        _record_transport_error_route(route_trace, exc)
                        raise
                    response = result.response
                    if route_trace is not None:
                        route_trace.record(route=result.route, fallback_used=result.fallback_used)
                else:
                    response = await active_codex_client.request("POST", url, route=route, **request_kwargs)
                    if route_trace is not None:
                        route_trace.record(route=route, fallback_used=False)
            except CodexTransportError as exc:
                error_code = "upstream_unavailable"
                error_message = _codex_route_transport_error_message(
                    route=route,
                    route_trace=route_trace,
                    operation="transcribe",
                    exc=exc,
                )
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_unavailable", error_message),
                ) from exc
            finally:
                if owns_codex_client:
                    await active_codex_client.close()
            status_code = _codex_response_status(response)
            if status_code >= 400:
                error_payload = await _codex_error_payload_from_response(response)
                error_code, error_message = _error_details_from_envelope(error_payload)
                raise ProxyResponseError(status_code, error_payload)
            try:
                data = await _codex_response_json(response)
            except Exception as exc:
                error_code = "upstream_error"
                error_message = "Invalid JSON from upstream"
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_error", "Invalid JSON from upstream"),
                ) from exc
            if isinstance(data, dict):
                return cast(dict[str, JsonValue], data)
            error_code = "upstream_error"
            error_message = "Unexpected upstream payload"
            raise ProxyResponseError(
                502,
                openai_error("upstream_error", "Unexpected upstream payload"),
            )
        async with _service_circuit_breaker_context(
            client_session.post(
                url,
                data=form,
                headers=upstream_headers,
                timeout=timeout,
            ),
            settings=settings,
            account_id=account_id,
        ) as resp:
            status_code = resp.status
            if resp.status >= 400:
                try:
                    error_payload = await _error_payload_from_response(resp)
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    message = str(exc) or "Request to upstream timed out"
                    error_code = "upstream_unavailable"
                    error_message = message
                    raise ProxyResponseError(
                        resp.status,
                        openai_error("upstream_unavailable", message),
                        failure_phase="status",
                    ) from exc
                error_code, error_message = _error_details_from_envelope(error_payload)
                raise ProxyResponseError(resp.status, error_payload, failure_phase="status")
            try:
                data = await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                message = str(exc) or "Request to upstream timed out"
                error_code = "upstream_unavailable"
                error_message = message
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_unavailable", message),
                    failure_phase="body_read",
                ) from exc
            except Exception as exc:
                error_code = "upstream_error"
                error_message = "Invalid JSON from upstream"
                raise ProxyResponseError(
                    502,
                    openai_error("upstream_error", "Invalid JSON from upstream"),
                    failure_phase="parse",
                ) from exc
            if isinstance(data, dict):
                return data
            raise ProxyResponseError(
                502,
                openai_error("upstream_error", "Unexpected upstream payload"),
                failure_phase="parse",
            )
    except ProxyResponseError as exc:
        if error_code is None and error_message is None:
            error_code, error_message = _error_details_from_envelope(exc.payload)
        raise
    except CircuitBreakerOpenError as exc:
        error_code = "upstream_unavailable"
        error_message = "Upstream circuit breaker is open"
        raise ProxyResponseError(
            503,
            openai_error("upstream_unavailable", error_message),
            failure_phase="connect",
        ) from exc
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        message = str(exc) or "Request to upstream timed out"
        error_code = "upstream_unavailable"
        error_message = message
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", message),
            failure_phase="connect",
        ) from exc
    except Exception as exc:
        if route is None:
            raise
        message = _codex_route_transport_error_message(
            route=route,
            route_trace=route_trace,
            operation="transcribe",
            exc=exc,
        )
        error_code = "upstream_unavailable"
        error_message = message
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", message),
        ) from exc
    finally:
        _maybe_log_upstream_request_complete(
            kind="transcribe",
            url=url,
            headers=upstream_headers,
            method="POST",
            started_at=started_at,
            status_code=status_code,
            error_code=error_code,
            error_message=error_message,
        )
