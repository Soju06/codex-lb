from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Literal, Mapping, cast
from uuid import uuid4

from app.core.balancer.logic import ACCOUNT_USAGE_LIMIT_REACHED_ERROR_CODE, ACCOUNT_USAGE_LIMIT_REACHED_ERROR_MESSAGE
from app.core.clients.files import create_file as core_create_file  # noqa: F401
from app.core.clients.files import finalize_file as core_finalize_file  # noqa: F401
from app.core.clients.proxy import (  # noqa: F401
    CODEX_INSTALLATION_ID_HEADER,
    CODEX_TURN_METADATA_HEADER,
    MAX_SSE_EVENT_BYTES,
    ImageFetchSession,
    ProxyResponseError,
    UpstreamProxyRouteTrace,
    _as_image_fetch_session,
    _finalize_responses_lite_reasoning_context,
    _historical_agent_control_output_occurrences,
    _inline_content_images,
    _inline_input_image_urls,
    _payload_has_responses_lite_websocket_marker,
    _payload_uses_responses_lite,
    _ws_transport_payload_budget_bytes,
    apply_codex_installation_metadata,
    filter_inbound_headers,
    pop_compact_timeout_overrides,
    pop_stream_timeout_overrides,
    pop_transcribe_timeout_overrides,
    push_compact_timeout_overrides,
    push_stream_timeout_overrides,
    push_transcribe_timeout_overrides,
)
from app.core.clients.proxy import CodexControlResponse as CodexControlResponse
from app.core.clients.proxy import codex_control_request as core_codex_control_request  # noqa: F401
from app.core.clients.proxy import compact_responses as core_compact_responses  # noqa: F401
from app.core.clients.proxy import transcribe_audio as core_transcribe_audio  # noqa: F401
from app.core.clients.proxy_websocket import (
    UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE,
    UpstreamWebSocketTransportError,
    is_account_neutral_websocket_error_code,
    is_upstream_message_too_big_close_code,
    upstream_websocket_payload_too_large_message,
)
from app.core.clients.thread_cache_identity import (
    THREAD_CACHE_IDENTITY_MODE_SHARED,
    ThreadCacheIdentity,
    apply_thread_cache_identity,
    thread_cache_identity_from,
)
from app.core.clock import REAL_CLOCK, REAL_SCHEDULER, Clock, Scheduler, clock_for, scheduler_for
from app.core.config.dashboard_overrides import with_dashboard_overrides
from app.core.errors import openai_error
from app.core.openai.parsing import parse_sse_event
from app.core.openai.requests import (
    ResponsesRequest,
    normalize_configuration_update_wire_reasoning_efforts_in_payload,
)
from app.core.resilience.overload import is_local_overload_error_code
from app.core.types import JsonObject, JsonValue
from app.core.utils.locks import fast_lock
from app.core.utils.request_id import (
    ensure_request_id,
    ensure_request_scope_id,
    get_request_id,
    reset_request_id,
    set_request_id,
)
from app.core.utils.shared_future import _await_cleanup_deferring_cancellation
from app.core.utils.sse import format_sse_event, parse_sse_data_json
from app.db.models import AccountStatus, DashboardSettings, StickySessionKind
from app.modules.api_keys.service import (
    ApiKeyData,
    ApiKeyUsageReservationData,
)
from app.modules.proxy._load_balancer.tunables import RoutingTunables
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
from app.modules.proxy._service.http_bridge import rejected_encrypted_content
from app.modules.proxy._service.http_bridge.accepted_replay import (
    _claim_websocket_replay_create_gate,
    _http_bridge_accepted_replay_may_exclude_account,
    _stage_websocket_request_state_for_replay,
)
from app.modules.proxy._service.http_bridge.helpers import (
    _HTTP_BRIDGE_COOLDOWN_SUPPRESSION_ATTR,
    _HTTP_BRIDGE_OWNER_BOUND_RESEND_ATTR,
    _HTTP_BRIDGE_PRE_SUBMIT_FAILURE_ATTR,
    _await_task_deferring_cancellation,
    _bind_http_bridge_proxy_injected_anchor,
    _build_http_bridge_prewarm_text,
    _cancel_and_track_cancelled_task,
    _http_bridge_abandonment_may_settle_circuit,
    _http_bridge_admission_timeout_seconds,
    _http_bridge_ambiguous_image_warning,
    _http_bridge_client_full_history_recovery_error,
    _http_bridge_denied_anchor_fence_advanced,
    _http_bridge_durable_lease_ttl_seconds,
    _http_bridge_idle_replay_has_progress,
    _http_bridge_image_send_is_ambiguous,
    _http_bridge_is_previous_response_owner_unavailable,
    _http_bridge_key_strength,
    _http_bridge_payload_looks_like_full_resend,
    _http_bridge_precreated_retry_failure_error,
    _http_bridge_previous_response_owner_unavailable_error,
    _http_bridge_prewarm_enabled,
    _http_bridge_replay_progress,
    _http_bridge_request_budget_seconds,
    _http_bridge_request_counts_against_queue,
    _http_bridge_request_state_holds_safe_replay,
    _http_bridge_retry_circuit_attempt_selection_for_pending_requests,
    _http_bridge_unclaimed_recovery_checkpoint,
    _HTTPBridgeEventQueue,
    _log_http_bridge_event,
    _record_continuity_fail_closed,
    _record_http_bridge_prewarm_outcome,
    _register_http_bridge_turn_state_aliases_locked,
    _release_http_bridge_session_durable_lease,
    _release_http_bridge_unanchored_handoff,
)
from app.modules.proxy._service.http_bridge.quarantine import (
    _http_bridge_session_key_has_poisoned_anchor,
    _record_http_bridge_quarantine_wedged_pending,
)
from app.modules.proxy._service.http_bridge.retry_circuit import (
    _HTTP_BRIDGE_RETRY_CIRCUIT_ANCHOR_ABANDONED_DETAIL,
    _HTTP_BRIDGE_RETRY_CIRCUIT_FAILURE_THRESHOLD,
    _POISON_ANCHOR_CAPTURE_UNAVAILABLE,
    _http_bridge_retry_circuit_suppression_message,
)
from app.modules.proxy._service.http_bridge.service_stubs import (
    _call_with_supported_optional_kwargs,
    _classify_upstream_close,
    _count_external_image_urls,
    _enforce_response_create_size_limit,
    _estimated_lease_tokens_from_request_usage_budget,
    _fingerprint_input_items,
    _inline_top_level_input_image_urls,
    _normalize_service_tier_value,
    _normalize_session_id,
    _prepare_websocket_request_state_for_account_switch,
    _prepare_websocket_request_state_for_auth_replay,
    _prepare_websocket_request_state_for_visible_output_replay,
    _prewarm_response_timeout_seconds,
    _release_websocket_response_create_gate,
    _response_create_client_metadata,
    _security_work_advisory_event,
    _service_as_image_fetch_session,
    _service_get_settings,
    _service_get_settings_cache,
    _service_inline_input_image_urls,
    _service_lease_http_session,
    _slim_response_create_payload_for_upstream,
    _upstream_response_create_max_bytes,
    _websocket_auth_failure_permanent_code,
    _websocket_auth_failure_requires_reauth,
    _websocket_request_text_is_account_neutral_fresh_replay,
)
from app.modules.proxy._service.http_bridge.upstream_events import (
    _abandon_durable_http_bridge_continuity,
    _enqueue_http_bridge_event,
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
    _HARD_HTTP_BRIDGE_AFFINITY_KINDS,  # noqa: F401
    _REQUEST_TRANSPORT_WEBSOCKET,
    _WEBSOCKET_FULL_REPLAY_WAIT_POLL_SECONDS,  # noqa: F401
    _api_key_fair_share_threshold_pct_from_settings,
    _clear_websocket_deferred_reasoning_downstream_texts,
    _clear_websocket_request_error_overrides,
    _copy_websocket_route_metadata_from_session,
    _disarm_response_create_attempt,
    _event_type_from_payload,
    _http_bridge_operation_owner_epoch,
    _HTTPBridgeResponseCreateAttempt,
    _HTTPBridgeRetryCircuitAttemptSelection,
    _HTTPBridgeSession,
    _request_log_client_fields,
    _revoke_http_bridge_event_queue,
    _websocket_request_can_replay_before_visible_output,
    _websocket_unacknowledged_dispatch,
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
from app.modules.proxy.account_eligibility import reauth_access_token_is_expired
from app.modules.proxy.affinity import (
    _AffinityPolicy,
    _extract_model_class,
    _owner_lookup_session_id_from_headers,
    _sticky_key_from_turn_state_header,
)
from app.modules.proxy.affinity_observation import AffinityObservation
from app.modules.proxy.api_key_usage import anchored_api_key_request_usage, estimate_api_key_request_usage
from app.modules.proxy.context_dispatch import context_dispatch_identity, record_context_dispatch
from app.modules.proxy.continuity import is_http_bridge_account_neutral_replay
from app.modules.proxy.durable_bridge_repository import (
    DurableBridgeAliasRegistration,
    DurableBridgeAliasRegistrationReceipt,
    durable_bridge_api_key_scope,
    durable_bridge_hash,
    durable_bridge_operation_fingerprint,
    durable_bridge_operation_id,
)
from app.modules.proxy.fair_share import (
    API_KEY_STREAM_FAIR_SHARE_ERROR_CODE,
    ApiKeyFairShareDenialError,
)
from app.modules.proxy.helpers import (
    _normalize_error_code,
    _parse_openai_error,
)
from app.modules.proxy.load_balancer import (
    SECURITY_WORK_AUTHORIZED_ACCOUNTS_EXHAUSTED,
    AccountConcurrencyCaps,
    AccountSelection,
    effective_account_concurrency_caps,
    effective_routing_tunables,
)
from app.modules.proxy.request_policy import client_reasoning_effort_for_log
from app.modules.proxy.selection_errors import selection_failure_response
from app.modules.proxy.tool_call_dedupe import (
    dedupe_replayed_side_effect_input_items,
)
from app.modules.usage.authorization import OwnerAuthorization, OwnerAuthorizationKind

logger = logging.getLogger("app.modules.proxy.service")

_HTTP_BRIDGE_CLEAN_CLOSE_RETRY_MAX_COUNT = 1
_HTTP_BRIDGE_CLEAN_CLOSE_RETRY_JITTER_MAX_SECONDS = 2.0
_HTTP_BRIDGE_OWNER_AUTHORIZATION_TIMEOUT_SECONDS = 5.0
# Allow two maximum-size upstream messages per live request before revoking
# delivery. The process-wide ceiling still bounds all live queues together.
_HTTP_BRIDGE_LIVE_EVENT_QUEUE_REQUEST_BYTES = 2 * MAX_SSE_EVENT_BYTES
# Keep queued SSE payloads bounded across all bridge sessions.  This is an
# implementation safety envelope, not an operator tuning knob: a process with
# many sessions must fail closed before queue retention turns into an OOM.
_HTTP_BRIDGE_LIVE_EVENT_QUEUE_MAX_BYTES = 256 * 1024 * 1024


def _http_bridge_live_event_queue_item_bytes(item: str | None) -> int:
    return len(item.encode("utf-8")) if isinstance(item, str) else 0


class _HTTPBridgeLiveEventQueueByteBudget:
    """Thread-safe process-wide accounting for live bridge queue payloads."""

    def __init__(self, *, max_bytes: int) -> None:
        self.max_bytes = max(0, max_bytes)
        self._used_bytes = 0
        self._lock = threading.Lock()

    @property
    def used_bytes(self) -> int:
        with self._lock:
            return self._used_bytes

    def reserve(self, size: int) -> bool:
        if size <= 0:
            return True
        with self._lock:
            if self._used_bytes + size > self.max_bytes:
                return False
            self._used_bytes += size
            return True

    def release(self, size: int) -> None:
        if size <= 0:
            return
        with self._lock:
            self._used_bytes = max(0, self._used_bytes - size)


_HTTP_BRIDGE_LIVE_EVENT_QUEUE_BYTE_BUDGET = _HTTPBridgeLiveEventQueueByteBudget(
    max_bytes=_HTTP_BRIDGE_LIVE_EVENT_QUEUE_MAX_BYTES,
)


class _HTTPBridgeLiveEventQueueByteBudgetExceeded(RuntimeError):
    pass


_REQUEST_TRANSPORT_HTTP = "http"
_WEBSOCKET_AUTH_INVALIDATED_FAILURE_CODE = "account_auth_invalidated"
_NO_SECURITY_WORK_AUTHORIZED_ACCOUNTS_CODE = "no_security_work_authorized_accounts"
_SECURITY_WORK_NO_AUTHORIZED_ACCOUNTS_MESSAGE = (
    "Upstream flagged this request as possible cybersecurity work, but no account is marked as authorized for "
    "security work. codex-lb is continuing with normal account selection; the upstream request may still fail until "
    "an account with Trusted Access for Cyber is marked as security-work-authorized."
)


class _HTTPBridgeLiveEventQueue(_HTTPBridgeEventQueue):
    """Finite live queue whose blocked producer exits when downstream detaches."""

    # asyncio's stubs omit the join bookkeeping. Blocked writes update these
    # inherited fields after transferring their existing payload reservation.
    _unfinished_tasks: int
    _finished: asyncio.Event

    def __init__(
        self,
        *,
        maxsize: int,
        revoked: asyncio.Event,
        byte_budget: _HTTPBridgeLiveEventQueueByteBudget | None = None,
        max_bytes: int | None = None,
        scheduler: Scheduler = REAL_SCHEDULER,
    ) -> None:
        super().__init__(maxsize=maxsize)
        self._revoked = revoked
        self._byte_budget = byte_budget or _HTTP_BRIDGE_LIVE_EVENT_QUEUE_BYTE_BUDGET
        self._queued_bytes = 0
        self._max_bytes = max_bytes
        self._budget_exceeded = asyncio.Event()
        self._terminal_pending = False
        self._terminal_items: deque[str | None] = deque()
        # Producer revocation stops live writes, but is not itself an end of
        # stream.  Terminal publication or explicit downstream discard sets
        # this second signal so a delayed consumer cannot observe bare EOS
        # while terminal bookkeeping is still in flight.
        self._terminal_ready = asyncio.Event()
        self._read_waiters: deque[asyncio.Future[None]] = deque()
        self._put_waiters: deque[asyncio.Future[None]] = deque()
        self._terminal_budget_exceeded = False
        self._delivery_deadline_exceeded = False
        self._discarded = False
        self._deferred_bytes = 0

    @property
    def queued_bytes(self) -> int:
        return self._queued_bytes

    @property
    def budget_exceeded(self) -> asyncio.Event:
        """Signal that this queue could not retain a live event."""

        return self._budget_exceeded

    @property
    def revoked(self) -> asyncio.Event:
        """Signal that no more live events may be produced."""

        return self._revoked

    @property
    def terminal_pending(self) -> bool:
        """Whether an out-of-band terminal sequence remains to be read."""

        return bool(self._terminal_items)

    @property
    def terminal_ready(self) -> asyncio.Event:
        """Signal that terminal event/EOS or explicit discard is published."""

        return self._terminal_ready

    @property
    def terminal_budget_exceeded(self) -> bool:
        """Whether terminal payload retention failed at the process budget."""

        return self._terminal_budget_exceeded

    @property
    def delivery_deadline_exceeded(self) -> bool:
        """Whether local delivery failed after losing a payload."""

        return self._delivery_deadline_exceeded

    def _queue_terminal_items(self, items: tuple[str | None, ...]) -> bool:
        if self._terminal_budget_exceeded:
            self._terminal_ready.set()
            self._wake_readers()
            return False
        if self._terminal_pending:
            return True
        item_bytes = sum(_http_bridge_live_event_queue_item_bytes(item) for item in items)
        if not self._byte_budget.reserve(item_bytes):
            self._budget_exceeded.set()
            self._terminal_budget_exceeded = True
            logger.warning(
                "HTTP bridge live event queue byte budget exhausted terminal_bytes=%s queue_bytes=%s budget_bytes=%s",
                item_bytes,
                self._queued_bytes,
                self._byte_budget.max_bytes,
            )
            self.revoke()
            self._terminal_pending = True
            self._terminal_items.append(None)
            self._terminal_ready.set()
            self._wake_readers()
            return False
        self._terminal_budget_exceeded = False
        self._terminal_pending = True
        self._terminal_items.extend(items)
        self._queued_bytes += item_bytes
        self._terminal_ready.set()
        self._wake_readers()
        return True

    def _mark_live_event_budget_exceeded(self, item_bytes: int) -> None:
        self._budget_exceeded.set()
        self._terminal_budget_exceeded = True
        logger.warning(
            "HTTP bridge live event queue byte budget exhausted item_bytes=%s queue_bytes=%s budget_bytes=%s",
            item_bytes,
            self._queued_bytes,
            self._byte_budget.max_bytes,
        )
        self.revoke()

    def enqueue_terminal_event_nowait(self, event_block: str) -> bool:
        """Queue a terminal event and EOS without waiting for live capacity."""
        if self._discarded or self._delivery_deadline_exceeded:
            return False
        if self._revoked.is_set():
            if self._terminal_pending and self._terminal_items != deque((None,)):
                return False
        if self._terminal_pending:
            self._terminal_items.clear()
            self._terminal_pending = False
        self.revoke()
        return self._queue_terminal_items((event_block, None))

    def fail_delivery_deadline(self, event_block: str) -> None:
        """Keep a dropped payload from being followed by successful completion."""
        if self._discarded or self._delivery_deadline_exceeded:
            return
        self.enqueue_terminal_event_nowait(event_block)
        # Keep this cause after the failure and EOS are consumed. A later
        # upstream terminal must not reopen this failed delivery.
        self._delivery_deadline_exceeded = True

    def enqueue_terminal_nowait(self) -> bool:
        """Reserve an ordered end marker without growing the live queue.

        A terminal marker is kept out of the finite live-event deque when the
        deque is full.  The consumer receives it only after draining every
        buffered event, so terminal cleanup never has to drop an event or wait
        for a consumer that may not exist.  Revoking producers here also
        prevents a producer that was already waiting on a full queue from
        inserting an event after the marker.
        """
        if self._discarded:
            return False
        if self._terminal_pending:
            return True
        self.revoke()
        return self._queue_terminal_items((None,))

    def _put(self, item: str | None) -> None:
        item_bytes = _http_bridge_live_event_queue_item_bytes(item)
        if self._max_bytes is not None and self._queued_bytes + item_bytes > self._max_bytes:
            raise asyncio.QueueFull
        if self._revoked.is_set() and item is not None:
            raise _HTTPBridgeLiveEventQueueByteBudgetExceeded
        if not self._byte_budget.reserve(item_bytes):
            self._mark_live_event_budget_exceeded(item_bytes)
            raise _HTTPBridgeLiveEventQueueByteBudgetExceeded
        try:
            self._append_reserved(item, item_bytes)
        except BaseException:
            self._byte_budget.release(item_bytes)
            raise

    def _append_reserved(self, item: str | None, item_bytes: int) -> None:
        super()._put(item)
        self._queued_bytes += item_bytes
        self._wake_readers()

    def put_nowait(self, item: str | None) -> None:
        if self._terminal_pending:
            return
        try:
            super().put_nowait(item)
        except _HTTPBridgeLiveEventQueueByteBudgetExceeded:
            # ``put_nowait`` is used by a few terminal cleanup paths.  A
            # process-wide budget failure is a stream failure, not a producer
            # exception that should take down the reader task.
            self.revoke()

    def enqueue_best_effort_nowait(self, item: str) -> bool:
        """Try one optional item without revoking the stream or claiming delivery."""
        if self._discarded or self._terminal_pending or self._revoked.is_set() or self.full():
            return False
        item_bytes = _http_bridge_live_event_queue_item_bytes(item)
        if self._max_bytes is not None and self._queued_bytes + item_bytes > self._max_bytes:
            return False
        if not self._byte_budget.reserve(item_bytes):
            return False
        try:
            self._append_reserved(item, item_bytes)
            self._unfinished_tasks += 1
            self._finished.clear()
        except BaseException:
            self._byte_budget.release(item_bytes)
            raise
        return True

    def reserve_deferred_nowait(self, item: str) -> Literal["reserved", "revoked", "request_cap", "budget_exceeded"]:
        """Charge one deferred prelude event against request and process budgets."""
        if self._discarded or self._terminal_pending or self._revoked.is_set():
            return "revoked"
        item_bytes = _http_bridge_live_event_queue_item_bytes(item)
        if self._max_bytes is not None and self._queued_bytes + item_bytes > self._max_bytes:
            return "request_cap"
        if not self._byte_budget.reserve(item_bytes):
            self._mark_live_event_budget_exceeded(item_bytes)
            return "budget_exceeded"
        self._deferred_bytes += item_bytes
        self._queued_bytes += item_bytes
        return "reserved"

    def transfer_deferred_nowait(self, item: str, *, allow_if_revoked: bool = False) -> bool:
        """Move one already-reserved deferred item into the live queue."""
        item_bytes = _http_bridge_live_event_queue_item_bytes(item)
        released = min(self._deferred_bytes, item_bytes)
        self._deferred_bytes -= released
        if self._discarded or (self._revoked.is_set() and not allow_if_revoked):
            self._queued_bytes = max(0, self._queued_bytes - released)
            self._byte_budget.release(released)
            return False
        if self.full():
            self._queued_bytes = max(0, self._queued_bytes - released)
            self._byte_budget.release(released)
            return False
        extra = item_bytes - released
        if extra > 0:
            if not self._byte_budget.reserve(extra):
                self._queued_bytes = max(0, self._queued_bytes - released)
                self._byte_budget.release(released)
                self._mark_live_event_budget_exceeded(extra)
                return False
            self._queued_bytes += extra
        try:
            self._append_reserved(item, 0)
            self._unfinished_tasks += 1
            self._finished.clear()
        except BaseException:
            self._queued_bytes = max(0, self._queued_bytes - item_bytes)
            self._byte_budget.release(item_bytes)
            raise
        return True

    def release_deferred_item(self, item: str) -> None:
        """Release the byte reservation held for one unqueued deferred item."""
        item_bytes = _http_bridge_live_event_queue_item_bytes(item)
        released = min(self._deferred_bytes, item_bytes)
        if released <= 0:
            return
        self._deferred_bytes -= released
        self._queued_bytes = max(0, self._queued_bytes - released)
        self._byte_budget.release(released)

    def release_deferred_bytes(self) -> None:
        """Release all remaining byte reservations held for deferred prelude items."""
        if self._deferred_bytes <= 0:
            return
        released = self._deferred_bytes
        self._deferred_bytes = 0
        self._queued_bytes = max(0, self._queued_bytes - released)
        self._byte_budget.release(released)

    def discard(self) -> None:
        """Release unread payload credits after downstream ownership is gone.

        Revocation intentionally leaves buffered events available to an
        attached consumer.  Once the consumer is detached, however, those
        events are otherwise unreachable and their process-wide reservations
        would remain charged forever.  ``get_nowait`` routes through
        ``_get`` so each payload is released exactly once; repeated cleanup is
        harmless.
        """

        self.revoke()
        self._discarded = True
        self.release_deferred_bytes()
        while True:
            try:
                # ``asyncio.Queue.get_nowait`` dispatches to this queue's
                # ``_get`` override, which releases the item's own byte
                # credit.  Do not release it again here: the budget is shared
                # by every live queue in the process.
                super().get_nowait()
            except asyncio.QueueEmpty:
                break
        while self._terminal_items:
            item = self._terminal_items.popleft()
            item_bytes = _http_bridge_live_event_queue_item_bytes(item)
            self._queued_bytes = max(0, self._queued_bytes - item_bytes)
            self._byte_budget.release(item_bytes)
        self._terminal_budget_exceeded = False
        self._terminal_pending = True
        self._terminal_items.append(None)
        self._terminal_ready.set()
        self._wake_readers()

    def get_nowait(self) -> str | None:
        if self._terminal_pending and self.empty():
            item = self._terminal_items.popleft()
            if not self._terminal_items:
                self._terminal_pending = False
            item_bytes = _http_bridge_live_event_queue_item_bytes(item)
            self._queued_bytes = max(0, self._queued_bytes - item_bytes)
            self._byte_budget.release(item_bytes)
            return item
        return super().get_nowait()

    def _wake_readers(self) -> None:
        # Wake without consuming. The owning reader removes its item only
        # after the await returns, so cancellation cannot strand a payload.
        while self._read_waiters:
            waiter = self._read_waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)
        self.signal_idle_lookup_wakeup()

    async def get(self) -> str | None:
        while True:
            if not self.empty() or self.terminal_pending:
                return self.get_nowait()
            if self._budget_exceeded.is_set() or (self._revoked.is_set() and self._terminal_ready.is_set()):
                return None
            getter = asyncio.get_running_loop().create_future()
            self._read_waiters.append(getter)
            try:
                await getter
            finally:
                getter.cancel()
                try:
                    self._read_waiters.remove(getter)
                except ValueError:
                    pass

    def _get(self) -> str | None:
        item = super()._get()
        item_bytes = _http_bridge_live_event_queue_item_bytes(item)
        self._queued_bytes = max(0, self._queued_bytes - item_bytes)
        self._byte_budget.release(item_bytes)
        self._wake_putters()
        return item

    def _wake_putters(self) -> None:
        # Wake without claiming a slot. Each producer checks capacity and
        # transfers its own reservation synchronously after its await returns.
        while self._put_waiters:
            waiter = self._put_waiters.popleft()
            if not waiter.done():
                waiter.set_result(None)

    async def put(self, item: str | None) -> None:
        if self._revoked.is_set():
            return
        try:
            self.put_nowait(item)
        except asyncio.QueueFull:
            pass
        else:
            return
        # The waiting producer retains this payload, so it owns the byte credit
        # until a synchronous enqueue transfers it to the queue. Cleanup has no
        # await where repeated cancellation could interrupt reservation release.
        item_bytes = _http_bridge_live_event_queue_item_bytes(item)
        if self._max_bytes is not None and item_bytes > self._max_bytes:
            raise asyncio.QueueFull
        if not self._byte_budget.reserve(item_bytes):
            self._mark_live_event_budget_exceeded(item_bytes)
            return
        reserved = True
        try:
            while (
                self.full() or (self._max_bytes is not None and self._queued_bytes + item_bytes > self._max_bytes)
            ) and not self._revoked.is_set():
                putter = asyncio.get_running_loop().create_future()
                self._put_waiters.append(putter)
                try:
                    await putter
                finally:
                    putter.cancel()
                    try:
                        self._put_waiters.remove(putter)
                    except ValueError:
                        pass
            if self._revoked.is_set():
                return
            self._append_reserved(item, item_bytes)
            reserved = False
            # Match asyncio.Queue.put_nowait bookkeeping without reserving the
            # already charged payload again through our _put override.
            self._unfinished_tasks += 1
            self._finished.clear()
            # _append_reserved wakes our reader futures. get() never registers
            # a reader with asyncio.Queue's separate _getters deque.
        finally:
            if reserved:
                self._byte_budget.release(item_bytes)

    def revoke(self) -> None:
        """Stop producers while retaining queued bytes for their consumer."""

        self._revoked.set()
        if self._budget_exceeded.is_set():
            self._terminal_budget_exceeded = True
            self._terminal_ready.set()
        self._wake_readers()
        self._wake_putters()


@dataclass(frozen=True, slots=True)
class _HTTPBridgeReacquireSnapshot:
    concurrency_caps: AccountConcurrencyCaps
    fair_share_threshold_pct: int
    routing_tunables: RoutingTunables


@dataclass(frozen=True, slots=True)
class _HTTPBridgeStaleGateSnapshot:
    pending_states: list[_WebSocketRequestState]
    queued_count: int
    threshold_seconds: float
    stale_request_states: list[_WebSocketRequestState]
    should_retire: bool
    retry_circuit_attempt_selection: _HTTPBridgeRetryCircuitAttemptSelection


def _http_bridge_request_is_retryable(
    request_state: _WebSocketRequestState,
    *,
    transport_replay: bool,
    zero_event_replay: bool,
    last_upstream_close_code: int | None,
    clean_close_retry_max_count: int = 0,
) -> bool:
    # Inline-image bridge requests carry the dedicated frame budget.
    # Once send was attempted, no created event is not proof of non-
    # execution. Only explicit upstream rejection evidence may permit
    # the existing proof-gated recovery; transport silence may not.
    if _http_bridge_image_send_is_ambiguous(request_state):
        return False
    # Reader and idle recovery share one replay; terminal recovery keeps its own gate.
    if transport_replay and request_state.replay_count != 0:
        return False
    if zero_event_replay and (
        request_state.response_event_count != 0
        or request_state.upstream_model_output_seen
        or request_state.deferred_reasoning_downstream_texts
        or request_state.pending_function_call_ids
        or request_state.pending_tool_call_types
        or request_state.downstream_visible
        or request_state.operation_persisted_response_id is not None
        or (
            request_state.previous_response_id is not None
            and (
                not request_state.proxy_injected_previous_response_id
                or _http_bridge_anchor_lacks_safe_replay_body(request_state)
            )
        )
    ):
        return False
    transport_only_unanchored_replay = bool(
        request_state.precreated_replay_reason is None
        and (
            request_state.verified_stale_anchor_replay
            or (
                request_state.previous_response_id is not None
                and not request_state.proxy_injected_previous_response_id
                and request_state.fresh_upstream_request_is_retry_safe
                and request_state.fresh_upstream_request_text
            )
        )
    )
    if transport_only_unanchored_replay:
        return False
    if _websocket_request_can_replay_before_visible_output(request_state):
        return True
    if (
        clean_close_retry_max_count <= 0
        or request_state.verified_stale_anchor_replay
        or request_state.replay_count != 1
        or request_state.response_event_count != 0
        or request_state.clean_close_replay_count >= clean_close_retry_max_count
        or _classify_upstream_close(
            last_upstream_close_code,
            response_events_seen=request_state.response_event_count,
        )
        != "clean"
    ):
        return False
    return _websocket_request_can_replay_before_visible_output(request_state, allow_clean_close_retry=True)


def _http_bridge_anchor_lacks_safe_replay_body(request_state: _WebSocketRequestState) -> bool:
    """Anchored continuations replay only from a proof-gated unanchored body."""
    return request_state.previous_response_id is not None and not (
        request_state.fresh_upstream_request_is_retry_safe and request_state.fresh_upstream_request_text
    )


def _http_bridge_cooldown_suppression_is_replay_safe(request_state: _WebSocketRequestState) -> bool:
    """Return whether a cooldown-suppressed submission is provably undispatched.

    The retry-circuit gate runs before any reconnect or send for the current
    submission, so a request that carries no continuation identity (client or
    proxy-injected), no file account pin, no durable owner-bound resend pin,
    and has seen zero send attempts, zero upstream response events and zero
    replays cannot have executed upstream. Only those requests may degrade to
    the raw-HTTP fallback; ambiguous continuations keep the bounded 503 because
    a replay could execute the turn twice.

    A non-empty payload ``conversation`` counts as continuation identity even
    though it is neither an anchor nor a turn-state key: it binds the turn to
    the bridge session's account, and unlike a response anchor it has no owner
    index, so a raw-HTTP replay cannot prove that owner in a multi-account
    pool and would fail the turn closed instead of letting the cooldown expire.

    ``response_create_attempt_count`` is the send marker rather than
    ``awaiting_response_created``: the latter is set optimistically when the
    request state is built and is only cleared after a submission is torn
    down, so it is true for every fresh turn and would make this predicate —
    and the fallback it gates — unreachable. The attempt count increments at
    the ``response.create`` send itself and is never reset, so zero proves no
    frame left for upstream.
    """
    return (
        request_state.previous_response_id is None
        and not request_state.hard_continuity_anchor
        and not request_state.proxy_injected_previous_response_id
        and not request_state.file_required_preferred_account
        and not getattr(request_state, "durable_owner_bound_full_resend", False)
        and request_state.response_id is None
        and request_state.response_event_count == 0
        and request_state.replay_count == 0
        and request_state.last_downstream_sequence_number is None
        and not request_state.downstream_visible
        and not request_state.payload_conversation_bound
        and request_state.response_create_attempt_count == 0
    )


def _http_bridge_operation_fingerprint(
    *,
    session_id: str,
    api_key_scope: str,
    request_state: _WebSocketRequestState,
    text_data: str,
) -> str:
    fingerprint_text = _text_without_account_installation_id(text_data)
    return durable_bridge_operation_fingerprint(
        api_key_scope=api_key_scope,
        request_text=fingerprint_text,
    )


def _http_bridge_legacy_lite_operation_fingerprint(
    *,
    api_key_scope: str,
    request_state: _WebSocketRequestState,
    text_data: str,
) -> str | None:
    """Return the pre-deploy Lite operation fingerprint when ``parallel_tool_calls`` changed."""
    legacy_mode = getattr(request_state, "legacy_lite_parallel_tool_calls", None)
    if legacy_mode is None:
        return None
    try:
        payload = json.loads(_text_without_account_installation_id(text_data))
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if legacy_mode == "omitted":
        if "parallel_tool_calls" not in payload:
            return None
        payload.pop("parallel_tool_calls", None)
    elif legacy_mode == "true":
        payload["parallel_tool_calls"] = True
    else:
        return None
    legacy_text = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    return durable_bridge_operation_fingerprint(
        api_key_scope=api_key_scope,
        request_text=legacy_text,
    )


def _http_bridge_terminal_hard_turn_response_id(
    request_state: _WebSocketRequestState,
    operation: Any,
    *,
    allow_anchored_continuation: bool = False,
) -> str | None:
    """Return a completed hard-turn anchor when this is a new client turn.

    Hard turn-state requests can omit ``previous_response_id``. Their durable
    operation fingerprint is therefore otherwise identical for repeated
    prompts. A terminal operation with a response id represents the prior turn,
    not an in-flight retry, so the next request must advance from its response
    rather than replaying that transcript. Recovery/rebind states retain the
    operation identity and are intentionally excluded here. Spool completeness
    is required only when replaying the stored transcript.
    """
    if (
        (request_state.previous_response_id is not None and not allow_anchored_continuation)
        or not request_state.hard_continuity_anchor
        or request_state.operation_id is not None
        or request_state.operation_rebind_required
        or request_state.replay_count != 0
    ):
        return None
    operation_state = getattr(operation, "state", None)
    operation_state = getattr(operation_state, "value", operation_state)
    if operation_state != "completed":
        return None
    response_id = getattr(operation, "response_id", None)
    return response_id if isinstance(response_id, str) and response_id else None


def _http_bridge_usage_limit_authorization_failed_error() -> ProxyResponseError:
    return ProxyResponseError(
        503,
        openai_error(
            "account_usage_limit_authorization_failed",
            "Unable to verify account usage limit; retry later.",
            error_type="server_error",
        ),
    )


async def _load_owner_authorization(
    proxy: Any,
    account_id: str,
    *,
    timeout_seconds: float,
    surface: str,
) -> OwnerAuthorization:
    try:
        return await scheduler_for(proxy).wait_for(
            proxy._load_balancer.authorize_account_fresh(account_id),
            timeout=timeout_seconds,
        )
    except TimeoutError:
        logger.warning("%s owner authorization timed out account_id=%s", surface, account_id)
        return OwnerAuthorization(OwnerAuthorizationKind.AUTHORIZATION_FAILED)


def _owner_authorization_error(
    owner_authorization: OwnerAuthorization,
    access_token_expires_at: float | None,
) -> ProxyResponseError | None:
    """Map a fresh owner decision to the shared pre-dispatch error contract."""
    if owner_authorization.kind is OwnerAuthorizationKind.AUTHORIZATION_FAILED:
        return _http_bridge_usage_limit_authorization_failed_error()
    if owner_authorization.kind is OwnerAuthorizationKind.OWNER_UNAVAILABLE or (
        owner_authorization.owner_status is AccountStatus.REAUTH_REQUIRED
        and reauth_access_token_is_expired(AccountStatus.REAUTH_REQUIRED, access_token_expires_at)
    ):
        return _http_bridge_previous_response_owner_unavailable_error()
    if owner_authorization.allowed:
        return None
    status_code, error_payload = selection_failure_response(
        AccountSelection(
            account=None,
            error_message=ACCOUNT_USAGE_LIMIT_REACHED_ERROR_MESSAGE,
            error_code=ACCOUNT_USAGE_LIMIT_REACHED_ERROR_CODE,
        )
    )
    return ProxyResponseError(status_code, error_payload)


def _ensure_http_bridge_session_owner_authorized(
    session: "_HTTPBridgeSession",
    owner_authorization: OwnerAuthorization,
) -> None:
    error = _owner_authorization_error(owner_authorization, session.access_token_expires_at)
    if error is None:
        return
    if owner_authorization.kind is not OwnerAuthorizationKind.AUTHORIZATION_FAILED:
        # Owner loss and policy denial retire the bridge after admitted turns
        # drain; a failed policy read keeps it available for a retry.
        session.upstream_control.reconnect_requested = True
        session.upstream_control.retire_after_drain = True
    raise error


async def _rollback_http_bridge_recovery_turn_state_registration(
    service: Any,
    receipt: DurableBridgeAliasRegistrationReceipt,
) -> tuple[bool, asyncio.CancelledError | None]:
    rollback_task = scheduler_for(service).create_task(
        service._rollback_http_bridge_recovery_turn_state_registration(receipt)
    )
    return await _await_task_deferring_cancellation(rollback_task)


def _bridge_thread_cache_identity(session: Any) -> ThreadCacheIdentity | None:
    """The mode this bridge session sends under, or ``None`` for a pure no-op.

    The bridge dispatches ``response.create`` itself rather than going through
    ``_stream_responses_with_session``, so without this a thread served partly
    by the bridge and partly by the per-turn bypass would alternate between a
    scoped and an unscoped identity turn by turn — the worst possible outcome,
    because upstream would see two names for one thread on one account.

    The fleet value is read off the overlaid settings (dashboard over
    environment over default). The per-API-key override is deliberately not
    consulted here: this path holds only the key's id, not the row, and a
    request that reaches the bridge has already had the override applied at
    ingress when it was dispatched through the ordinary transport. Resolving it
    a second time from a different source could disagree with that decision.
    """

    mode = getattr(with_dashboard_overrides(_service_get_settings()), "thread_cache_identity_mode", None)
    identity = thread_cache_identity_from(mode, getattr(getattr(session, "account", None), "id", None))
    return identity


def _text_with_thread_cache_identity(text_data: str, identity: ThreadCacheIdentity | None) -> str:
    """Scope the frame's thread identity for egress only.

    Send-only, exactly like ``_text_with_operation_id``: the result is never
    written back to ``request_state.request_text`` or
    ``fresh_upstream_request_text``, because
    ``_http_bridge_operation_fingerprint`` must keep hashing account-neutral
    text. If a scoped value entered the durable fingerprint, every account swap
    would change the operation identity and the spool lookup would miss
    mid-recovery.
    """

    if identity is None or identity.mode == THREAD_CACHE_IDENTITY_MODE_SHARED:
        return text_data
    try:
        frame = json.loads(text_data)
    except (TypeError, json.JSONDecodeError):
        return text_data
    if not isinstance(frame, dict):
        return text_data
    apply_thread_cache_identity(frame, identity)
    return json.dumps(frame, ensure_ascii=True, separators=(",", ":"))


async def _release_http_bridge_retry_circuit_half_open_deferring_cancellation(
    service: Any,
    session: "_HTTPBridgeSession",
    *,
    detail: str,
    probe_owner: object | None,
    expected_half_open_until: float | None,
    expected_half_open_generation: int | None,
) -> tuple[bool, asyncio.CancelledError | None]:
    """Return an undispatched probe even when the caller is cancelled."""
    release_task = scheduler_for(service).create_task(
        service._release_http_bridge_retry_circuit_half_open(
            session,
            detail=detail,
            probe_owner=probe_owner,
            expected_half_open_until=expected_half_open_until,
            expected_half_open_generation=expected_half_open_generation,
        ),
        name="http-bridge-undispatched-probe-release",
    )
    return await _await_task_deferring_cancellation(release_task)


async def _send_http_bridge_request_text_with_archive_id(
    session: "_HTTPBridgeSession",
    request_state: _WebSocketRequestState,
    text_data: str,
    *,
    on_send_started: Callable[[], None] | None = None,
    clock: Clock = REAL_CLOCK,
) -> None:
    text_data, dropped_encrypted_items = rejected_encrypted_content.strip_rejected(text_data, clock=clock)
    if dropped_encrypted_items:
        logger.info(
            "http_bridge_rejected_encrypted_content_stripped request_id=%s dropped_items=%s",
            request_state.request_log_id or request_state.request_id,
            dropped_encrypted_items,
        )
    text_data = _text_with_operation_id(text_data, request_state.operation_id)
    text_data = _text_with_thread_cache_identity(text_data, _bridge_thread_cache_identity(session))
    # Operation metadata is added after the initial payload sizing pass. Check
    # the exact frame that will cross the websocket so the metadata cannot
    # push an otherwise-valid response.create over the upstream limit.
    _enforce_http_bridge_response_create_text_size(request_state, text_data)
    # Pre-send ownership fence only: participation is recorded after the first
    # upstream event confirms the request, so a failed or cancelled send (or a
    # prewarm) can never leave a false history participant behind.
    await record_context_dispatch(
        request_state.context_dispatch, session.api_key, session.account.id, record_participant=False
    )
    # Every send goes through here, retries and prewarms included. There is no
    # await between this check and recording the send.
    if session.replies_uncorrelated(request_state):
        raise ProxyResponseError(
            502,
            openai_error("upstream_unavailable", "HTTP responses session bridge is closed"),
            local_pre_dispatch_refusal=True,
        )
    if on_send_started is not None:
        on_send_started()
    token = set_request_id(request_state.archive_request_id)
    try:
        request_state.response_create_attempt_count += 1
        attempt = _HTTPBridgeResponseCreateAttempt(ordinal=request_state.response_create_attempt_count)
        request_state.response_create_attempt = attempt
        request_state.response_create_sent_at = clock.monotonic()
        session.reply_ledger().record_send(request_state)
        session.upstream_reader_wakeup.set()
        request_state.last_dispatched_request_text = text_data
        try:
            await session.upstream.send_text(text_data)
        except BaseException:
            # A failed or cancelled send is settled by its caller. Disarm the
            # owner watchdog before lifecycle ownership is released so the
            # reader cannot race that cleanup and settle the request twice.
            attempt.disarmed = True
            if request_state.response_create_attempt is attempt:
                request_state.response_create_sent_at = None
            session.upstream_reader_wakeup.set()
            raise
    finally:
        reset_request_id(token)


async def _settle_claimed_http_bridge_send_failure(
    service: Any,
    session: "_HTTPBridgeSession",
    *,
    failed_request_state: _WebSocketRequestState,
    error_code: str,
    error_message: str,
    upstream_close_code: int | None,
) -> None:
    """Finish the pending-deque settlement claimed beside a failed send."""

    if session.send_settlement_claimed is None:
        raise RuntimeError("HTTP bridge send settlement started without the send claim")
    # A send normally runs before its own stream consumer attaches, but retry
    # ownership can race with an already-attached request. Snapshot that
    # distinction under the same lock used by stream attachment and detach.
    # Revocation stops producers, while an attached queue remains owned by the
    # request until terminal delivery or actual downstream detachment releases
    # it.
    async with session.pending_lock:
        pending_requests = list(session.pending_requests)
        if all(pending_request is not failed_request_state for pending_request in pending_requests):
            pending_requests.append(failed_request_state)
        for pending_request in pending_requests:
            if getattr(pending_request, "event_queue_consumer_started", False):
                continue
            _revoke_http_bridge_event_queue(pending_request)
    async with session.lifecycle_lock:
        try:
            await service._fail_http_bridge_reader_and_maybe_retire(
                session,
                error_code=error_code,
                error_message=error_message,
                penalize_account=False,
                force_retire=True,
                upstream_close_code=upstream_close_code,
            )
        except Exception:
            logger.warning("HTTP bridge send settlement failed; draining remaining requests", exc_info=True)
            # Before durable reconciliation failed, the original owner may
            # already have accounted for this deque. Reset the retired
            # generation's count and let the normal finalizer claim only
            # requests still there. Neither replay nor rewrite their ledger.
            async with session.pending_lock:
                session.queued_request_count = 0
                has_pending_requests = bool(session.pending_requests)
                for request_state in session.pending_requests:
                    if request_state.error_message_override is None and _http_bridge_image_send_is_ambiguous(
                        request_state
                    ):
                        request_state.error_message_override = _http_bridge_ambiguous_image_warning(error_message)
            if has_pending_requests:
                await service._fail_pending_websocket_requests(
                    account=session.account,
                    account_id_value=session.account.id,
                    pending_requests=session.pending_requests,
                    pending_lock=session.pending_lock,
                    error_code=error_code,
                    error_message=error_message,
                    api_key=None,
                    response_create_gate=session.response_create_gate,
                    penalize_account=False,
                )
            await _close_http_bridge_after_failed_send_settlement(service, session)
    # Terminal finalization discards every queue that was revoked before its
    # consumer attached, releasing unread payload credits for the failed sender
    # and any pre-consumer siblings.  The failed sender still receives the
    # 502/400 directly; attached queues remain deliverable and are never discarded.
    async with session.pending_lock:
        failed_event_queue = failed_request_state.event_queue
        if failed_event_queue is not None and not getattr(failed_request_state, "event_queue_consumer_started", False):
            failed_request_state.event_queue = None
            failed_request_state.event_queue_revoked.set()
            discard = getattr(failed_event_queue, "discard", None)
            if callable(discard):
                discard()


async def _close_http_bridge_after_failed_send_settlement(service: Any, session: "_HTTPBridgeSession") -> None:
    # Use resource closure directly. Normal retirement may already have
    # detached the session or failed in a durable side effect before doing so.
    async with service._http_bridge_lock:
        service._detach_http_bridge_session_locked(session.key, expected_session=session)
    await service._close_http_bridge_session_bounded(session, reason="send_settlement_failed")


_CLIENT_METADATA_TAIL_KEY = ',"client_metadata":'


def _dumps_compact(value: JsonValue) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _splice_account_installation_id(text_data: str, codex_installation_id: str | None) -> str | None:
    """Stamp ``client_metadata`` without decoding the rest of the frame.

    Compact ``json.dumps`` (fixed separators, ``ensure_ascii``, insertion
    order) is compositional: an object encodes as the concatenation of its
    independently encoded members. For a frame produced by that encoder,
    rewriting only the trailing top-level ``client_metadata`` value therefore
    yields exactly the bytes a full decode/rewrite/encode would. This covers the
    two dominant shapes -- ``client_metadata`` as the last key, or absent -- and
    returns ``None`` for anything else so the caller falls back to the full
    round trip.
    """
    if len(text_data) < 3 or text_data[0] != "{" or text_data[-1] != "}":
        return None
    index = text_data.rfind(_CLIENT_METADATA_TAIL_KEY)
    if index < 0:
        if '"client_metadata"' in text_data:
            # Leading or nested key: not provably absent at the top level.
            return None
        inserted: dict[str, JsonValue] = {}
        apply_codex_installation_metadata(inserted, codex_installation_id)
        inserted_metadata = inserted.get("client_metadata")
        if inserted_metadata is None:
            return text_data
        return f"{text_data[:-1]}{_CLIENT_METADATA_TAIL_KEY}{_dumps_compact(inserted_metadata)}}}"
    encoded_metadata = text_data[index + len(_CLIENT_METADATA_TAIL_KEY) : -1]
    if not encoded_metadata.startswith("{"):
        return None
    try:
        raw_metadata = json.loads(encoded_metadata)
    except json.JSONDecodeError:
        # Nested match, or a value followed by further keys: not the trailing top-level key.
        return None
    if not isinstance(raw_metadata, dict):
        return None
    container: dict[str, JsonValue] = {"client_metadata": cast(dict[str, JsonValue], raw_metadata)}
    apply_codex_installation_metadata(container, codex_installation_id)
    metadata = container.get("client_metadata")
    if metadata is None:
        return f"{text_data[:index]}}}"
    updated_metadata = _dumps_compact(metadata)
    if updated_metadata == encoded_metadata:
        return text_data
    return f"{text_data[:index]}{_CLIENT_METADATA_TAIL_KEY}{updated_metadata}}}"


def _text_with_account_installation_id(text_data: str, codex_installation_id: str | None) -> str:
    spliced = _splice_account_installation_id(text_data, codex_installation_id)
    if spliced is not None:
        return spliced
    payload = json.loads(text_data)
    if not isinstance(payload, dict):
        return text_data
    apply_codex_installation_metadata(cast(dict[str, JsonValue], payload), codex_installation_id)
    return _dumps_compact(payload)


def _text_with_operation_id(text_data: str, operation_id: str | None) -> str:
    """Attach a stable operation identity without changing the request contract."""
    if not operation_id:
        return text_data
    try:
        payload = json.loads(text_data)
    except (TypeError, json.JSONDecodeError):
        return text_data
    if not isinstance(payload, dict):
        return text_data
    raw_metadata = payload.get("client_metadata")
    metadata = dict(raw_metadata) if isinstance(raw_metadata, dict) else {}
    # This namespace is reserved by the bridge; never trust a caller-supplied
    # value to stand in for the durable operation identity.
    metadata["codex_lb_operation_id"] = operation_id
    payload["client_metadata"] = metadata
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def _text_without_operation_id(text_data: str) -> str:
    """Remove caller-supplied bridge identity before durable fingerprinting."""
    try:
        payload = json.loads(text_data)
    except (TypeError, json.JSONDecodeError):
        return text_data
    if not isinstance(payload, dict):
        return text_data
    raw_metadata = payload.get("client_metadata")
    if not isinstance(raw_metadata, dict) or "codex_lb_operation_id" not in raw_metadata:
        return text_data
    metadata = dict(raw_metadata)
    metadata.pop("codex_lb_operation_id", None)
    if metadata:
        payload["client_metadata"] = metadata
    else:
        payload.pop("client_metadata", None)
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def _text_without_account_installation_id(text_data: str) -> str:
    """Normalize account-specific installation metadata out of a fingerprint."""
    try:
        payload = json.loads(text_data)
    except (TypeError, json.JSONDecodeError):
        return text_data
    if not isinstance(payload, dict):
        return text_data
    raw_metadata = payload.get("client_metadata")
    if not isinstance(raw_metadata, dict):
        return text_data
    metadata: dict[str, JsonValue] = {}
    for key, value in raw_metadata.items():
        if not isinstance(key, str) or key.lower() == CODEX_INSTALLATION_ID_HEADER:
            continue
        if key.lower() == CODEX_TURN_METADATA_HEADER and isinstance(value, str):
            try:
                turn_metadata = json.loads(value)
            except json.JSONDecodeError:
                turn_metadata = None
            if isinstance(turn_metadata, dict) and "installation_id" in turn_metadata:
                turn_metadata.pop("installation_id", None)
                value = json.dumps(turn_metadata, ensure_ascii=True, separators=(",", ":"))
        metadata[key] = value
    if metadata:
        payload["client_metadata"] = metadata
    else:
        payload.pop("client_metadata", None)
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def _text_with_previous_response_id(text_data: str, response_id: str | None) -> str:
    if not response_id:
        return text_data
    try:
        payload = json.loads(text_data)
    except (TypeError, json.JSONDecodeError):
        return text_data
    if not isinstance(payload, dict) or not response_id:
        return text_data
    payload["previous_response_id"] = response_id
    return json.dumps(payload, ensure_ascii=True, separators=(",", ":"))


def _enforce_http_bridge_response_create_text_size(
    request_state: _WebSocketRequestState,
    text_data: str,
) -> None:
    original_request_text = request_state.request_text
    request_state.request_text = text_data
    try:
        _enforce_response_create_size_limit(request_state)
    finally:
        request_state.request_text = original_request_text


def _request_kind_from_headers(headers: Mapping[str, str] | None) -> str:
    if not headers:
        return "normal"
    raw_turn_metadata = headers.get("x-codex-turn-metadata") or headers.get("X-Codex-Turn-Metadata")
    if not isinstance(raw_turn_metadata, str):
        return "normal"
    try:
        turn_metadata = json.loads(raw_turn_metadata)
    except json.JSONDecodeError:
        return "normal"
    if not isinstance(turn_metadata, dict):
        return "normal"
    raw_request_kind = turn_metadata.get("request_kind")
    if not isinstance(raw_request_kind, str):
        return "normal"
    request_kind = raw_request_kind.strip()
    if request_kind in {"normal", "prewarm"}:
        return request_kind
    return "normal"


def _http_bridge_session_unowned_locked(
    session: "_HTTPBridgeSession",
    *,
    ignore_unanchored_reservation: bool = False,
) -> bool:
    """Whether no turn owns ``session`` right now; call under ``pending_lock``.

    A registered admission waiter owns a turn that has not yet been counted
    into the queue (it may be suspended on the pre-lock fair-share resolve,
    issue #1971, or anywhere between the retry-circuit gate and dispatch);
    retiring under it would fail an admitted turn with upstream_unavailable.
    A deferred retirement re-runs on the turn's own drain triggers once it
    proceeds; if the waiter instead fails admission, its cleanup releases the
    registration and the submit finalizer retires the flagged session.
    """
    has_visible_pending = any(
        _http_bridge_request_counts_against_queue(request_state) for request_state in session.pending_requests
    )
    return (
        not has_visible_pending
        and session.queued_request_count == 0
        and session.admission_waiter_count == 0
        and (ignore_unanchored_reservation or session.unanchored_reservation_id is None)
        and not session.upstream_close_attempted
    )


class _HTTPBridgeRequestSubmitMixin:
    @staticmethod
    def _http_bridge_clean_close_retry_max_count() -> int:
        configured = _HTTP_BRIDGE_CLEAN_CLOSE_RETRY_MAX_COUNT
        # Keep this recovery bounded even if an unsafe higher value is supplied.
        return max(0, min(1, configured))

    @staticmethod
    def _http_bridge_clean_close_retry_jitter_seconds() -> float:
        return random.uniform(0.0, _HTTP_BRIDGE_CLEAN_CLOSE_RETRY_JITTER_MAX_SECONDS)

    def _prepare_http_bridge_request(
        self: Any,
        payload: ResponsesRequest,
        headers: Mapping[str, str],
        *,
        api_key: ApiKeyData | None,
        api_key_reservation: ApiKeyUsageReservationData | None,
        request_id: str | None = None,
        client_ip: str | None = None,
        enforce_openai_sdk_contract: bool = True,
        preserve_responses_lite_client_metadata: bool = False,
        response_create_max_bytes: int | None = None,
    ) -> tuple[_WebSocketRequestState, str]:
        # One dump feeds client-metadata derivation, the frame and the usage
        # budget; ``to_payload`` is deterministic so sharing it is exact.
        base_payload = payload.to_payload()
        request_state, text_data = self._prepare_response_bridge_request_state(
            payload,
            api_key=api_key,
            api_key_reservation=api_key_reservation,
            include_type_field=True,
            attach_event_queue=True,
            transport=_REQUEST_TRANSPORT_HTTP,
            client_metadata=_response_create_client_metadata(
                base_payload,
                headers=headers,
                preserve_existing_responses_lite=preserve_responses_lite_client_metadata,
            ),
            headers=headers,
            session_id=_owner_lookup_session_id_from_headers(headers),
            request_log_id=request_id or get_request_id() or ensure_request_id(None),
            enforce_openai_sdk_contract=enforce_openai_sdk_contract,
            upstream_payload_base=base_payload,
            response_create_max_bytes=response_create_max_bytes,
        )
        (
            request_state.useragent,
            request_state.useragent_group,
            request_state.conversation_id,
        ) = _request_log_client_fields(headers)
        request_state.client_ip = client_ip
        return request_state, text_data

    def _prepare_response_bridge_request_state(
        self: Any,
        payload: ResponsesRequest,
        *,
        api_key: ApiKeyData | None,
        api_key_reservation: ApiKeyUsageReservationData | None,
        include_type_field: bool,
        attach_event_queue: bool,
        transport: str,
        client_metadata: Mapping[str, JsonValue] | None,
        headers: Mapping[str, str] | None = None,
        session_id: str | None = None,
        request_id: str | None = None,
        request_log_id: str | None = None,
        enforce_openai_sdk_contract: bool = True,
        upstream_payload_base: JsonObject | None = None,
        response_create_max_bytes: int | None = None,
    ) -> tuple[_WebSocketRequestState, str]:
        deduped_replayed_input_count: int | None = None
        deduped_replayed_input_fingerprint: str | None = None
        deduped_replayed_tool_call_count = 0
        if payload.previous_response_id is not None and isinstance(payload.input, list):
            replayed_input_items = cast(list[JsonValue], payload.input)
            deduped_input_items, deduped_replayed_tool_call_count = dedupe_replayed_side_effect_input_items(
                replayed_input_items,
                sanitize_missing_outputs=False,
            )
            if deduped_replayed_tool_call_count > 0:
                deduped_replayed_input_count = len(replayed_input_items)
                deduped_replayed_input_fingerprint = _fingerprint_input_items(replayed_input_items)
                payload = payload.model_copy(update={"input": deduped_input_items})
                # The caller's dump describes the un-deduped input; it must not
                # become the forwarded frame or the budget base.
                upstream_payload_base = None
        protected_agent_control_output_occurrences = (
            _historical_agent_control_output_occurrences(cast(list[JsonValue], payload.input))
            if isinstance(payload.input, list)
            else {}
        )
        if upstream_payload_base is None:
            upstream_payload_base = payload.to_payload()
        # Shallow copy: every mutation below rebinds top-level keys only, so
        # ``upstream_payload_base`` stays the pristine dump for the budget.
        upstream_payload = dict(upstream_payload_base)
        normalize_configuration_update_wire_reasoning_efforts_in_payload(upstream_payload)
        upstream_payload.pop("stream", None)
        upstream_payload.pop("background", None)
        if include_type_field:
            upstream_payload["type"] = "response.create"
        if client_metadata:
            upstream_payload["client_metadata"] = client_metadata
        is_responses_lite = _payload_uses_responses_lite(
            upstream_payload
        ) or _payload_has_responses_lite_websocket_marker(upstream_payload)
        legacy_lite_parallel_tool_calls: Literal["omitted", "true"] | None = None
        if is_responses_lite:
            if "parallel_tool_calls" not in upstream_payload:
                legacy_lite_parallel_tool_calls = "omitted"
            elif upstream_payload.get("parallel_tool_calls") is True:
                legacy_lite_parallel_tool_calls = "true"
        _finalize_responses_lite_reasoning_context(
            upstream_payload,
            responses_lite=is_responses_lite,
        )
        forwarded_service_tier = _normalize_service_tier_value(upstream_payload.get("service_tier"))
        input_item_count = 0
        input_full_fingerprint: str | None = None
        payload_input = payload.input
        if isinstance(payload_input, list):
            payload_input_list = cast(list[JsonValue], payload_input)
            input_item_count = len(payload_input_list)
            if input_item_count > 0:
                input_full_fingerprint = _fingerprint_input_items(payload_input_list)

        resolved_request_id = request_id or f"ws_{uuid4().hex}"
        header_request_kind = _request_kind_from_headers(headers)
        generate_false_prewarm = header_request_kind == "prewarm" and upstream_payload.get("generate") is False
        connection_request_kind = header_request_kind if transport == _REQUEST_TRANSPORT_WEBSOCKET else None
        request_kind = (
            "normal" if connection_request_kind == "prewarm" and not generate_false_prewarm else header_request_kind
        )
        event_queue_revoked = asyncio.Event()
        request_state = _WebSocketRequestState(
            request_id=resolved_request_id,
            request_log_id=request_log_id,
            archive_request_id=request_log_id or resolved_request_id,
            model=payload.model,
            context_ciphertexts=set(payload._codex_lb_context_ciphertexts),
            context_dispatch=context_dispatch_identity(
                upstream_payload.get("reasoning"), upstream_payload.get("client_metadata")
            ),
            service_tier=forwarded_service_tier,
            reasoning_effort=client_reasoning_effort_for_log(payload),
            api_key_reservation=api_key_reservation,
            started_at=clock_for(self).monotonic(),
            thread_affinity_last_touch_at=clock_for(self).monotonic(),
            api_key_reservation_last_touch_at=clock_for(self).monotonic(),
            requested_service_tier=forwarded_service_tier,
            legacy_lite_parallel_tool_calls=legacy_lite_parallel_tool_calls,
            awaiting_response_created=True,
            event_queue=(
                _HTTPBridgeLiveEventQueue(
                    maxsize=0,
                    max_bytes=_HTTP_BRIDGE_LIVE_EVENT_QUEUE_REQUEST_BYTES,
                    revoked=event_queue_revoked,
                    scheduler=scheduler_for(self),
                )
                if attach_event_queue
                else None
            ),
            event_queue_revoked=event_queue_revoked,
            transport=transport,
            enforce_openai_sdk_contract=enforce_openai_sdk_contract,
            api_key=api_key,
            request_usage_budget=estimate_api_key_request_usage(payload, upstream_payload=upstream_payload_base),
            previous_response_id=payload.previous_response_id,
            session_id=_normalize_session_id(session_id),
            hard_continuity_anchor=(
                payload.previous_response_id is not None
                or _sticky_key_from_turn_state_header(headers or {}) is not None
            ),
            # Hard turn-state operation recovery can inject its anchor later,
            # after the request state is prepared. Preserve the original
            # payload shape so a full resend remains eligible for denied-anchor
            # retirement when that operation path supplies the id.
            proxy_injected_anchor_had_full_resend_payload=_http_bridge_payload_looks_like_full_resend(payload),
            payload_conversation_bound=bool(payload.conversation),
            input_item_count=input_item_count,
            input_full_fingerprint=input_full_fingerprint,
            request_kind=request_kind,
            connection_request_kind=connection_request_kind,
            generate_false_prewarm=generate_false_prewarm,
            response_create_max_bytes_override=response_create_max_bytes,
        )
        if deduped_replayed_input_count is not None:
            request_state.input_item_count = deduped_replayed_input_count
            request_state.input_full_fingerprint = deduped_replayed_input_fingerprint
            logger.warning(
                "%s_replayed_tool_call_input_deduped request_id=%s original_items=%s deduped_to=%s "
                "removed_tool_calls=%s previous_response_id=%s",
                transport,
                request_state.request_id,
                deduped_replayed_input_count,
                input_item_count,
                deduped_replayed_tool_call_count,
                payload.previous_response_id,
            )
        text_data = json.dumps(upstream_payload, ensure_ascii=True, separators=(",", ":"))
        payload_size = len(text_data.encode("utf-8"))
        # Inline-image bridge requests carry the whole-frame budget on the
        # request state (the 64 MiB complete-frame cap of the default-on
        # inline-image contract), and historical slimming MUST NOT run for
        # them — an over-budget frame fails below with the explicit 400
        # payload_too_large anti-retry error instead of silently losing
        # history. Every other request keeps the stock global cap and the
        # slimming recovery exactly as before.
        if response_create_max_bytes is None:
            max_bytes = _upstream_response_create_max_bytes()
            if payload_size > max_bytes:
                slimmed_payload, slim_summary = _slim_response_create_payload_for_upstream(
                    upstream_payload,
                    max_bytes=max_bytes,
                    protected_agent_control_output_occurrences=protected_agent_control_output_occurrences,
                )
                if slim_summary is not None:
                    upstream_payload = slimmed_payload
                    text_data = json.dumps(upstream_payload, ensure_ascii=True, separators=(",", ":"))
                    logger.warning(
                        (
                            "Slimmed response.create request_id=%s request_log_id=%s transport=%s "
                            "original_bytes=%s slimmed_bytes=%s "
                            "historical_tool_outputs_slimmed=%s historical_images_slimmed=%s"
                        ),
                        request_state.request_id,
                        request_state.request_log_id,
                        transport,
                        payload_size,
                        len(text_data.encode("utf-8")),
                        slim_summary["historical_tool_outputs_slimmed"],
                        slim_summary["historical_images_slimmed"],
                    )
        request_state.request_text = text_data
        _enforce_response_create_size_limit(request_state)
        return request_state, text_data

    def _http_bridge_text_with_account_installation_id(
        self: Any,
        session: "_HTTPBridgeSession",
        request_state: _WebSocketRequestState,
        text_data: str,
    ) -> str:
        codex_installation_id = getattr(session.account, "codex_installation_id", None)
        # The memo holds the exact objects the previous call returned for this
        # installation id; a text rewrite yields a new object and an account
        # swap changes the id, so both miss and take the full stamp below.
        memo_valid = request_state.installation_stamp_installation_id == codex_installation_id
        if memo_valid and (
            text_data is request_state.installation_stamp_text
            or text_data is request_state.installation_stamp_fresh_text
        ):
            updated_text = text_data
        else:
            updated_text = _text_with_account_installation_id(text_data, codex_installation_id)
        fresh_text = request_state.fresh_upstream_request_text
        if fresh_text is not None and not (memo_valid and fresh_text is request_state.installation_stamp_fresh_text):
            updated_fresh_text = _text_with_account_installation_id(fresh_text, codex_installation_id)
            _enforce_http_bridge_response_create_text_size(request_state, updated_fresh_text)
            request_state.fresh_upstream_request_text = updated_fresh_text
        if updated_text == text_data:
            updated_text = text_data
        else:
            request_state.request_text = updated_text
            _enforce_response_create_size_limit(request_state)
        request_state.installation_stamp_installation_id = codex_installation_id
        request_state.installation_stamp_text = updated_text
        request_state.installation_stamp_fresh_text = request_state.fresh_upstream_request_text
        return updated_text

    async def _inline_http_bridge_image_urls(
        self: Any,
        text_data: str,
        request_state: _WebSocketRequestState,
    ) -> str:
        """Inline external ``input_image`` URLs into ``data:`` URLs.

        The HTTP direct-stream path already does this via
        ``_inline_input_image_urls`` in :mod:`app.core.clients.proxy`, but the
        HTTP bridge (WebSocket pool) path was missing the conversion.  The
        upstream ChatGPT WebSocket only accepts ``data:image/…`` payloads; an
        external ``https://`` image URL causes it to silently reject or hang
        the request.

        This method applies the same transformation to the already-serialised
        ``text_data`` JSON that will be sent on the upstream WebSocket.
        If any external image URLs survive inlining (because the fetch failed),
        the request is rejected immediately with a 400 error rather than
        allowing the upstream to hang.
        """
        settings = _service_get_settings()
        # Quick string-level pre-check: skip the parse/fetch cycle when the
        # payload contains no ``input_image`` items with an ``http`` URL.
        if "input_image" not in text_data:
            return text_data
        try:
            payload_dict: dict[str, JsonValue] = json.loads(text_data)
        except (json.JSONDecodeError, TypeError):
            return text_data
        connect_timeout = getattr(settings, "upstream_connect_timeout_seconds", 5.0)
        async with _service_lease_http_session()() as http_session:
            image_fetch_session = _service_as_image_fetch_session()(http_session)
            inlined = await _service_inline_input_image_urls()(
                payload_dict,
                image_fetch_session,
                connect_timeout,
            )
            inlined = await _inline_top_level_input_image_urls(inlined, image_fetch_session, connect_timeout)
        # After inlining, check if any external URLs survived (i.e. fetch
        # failed).  The upstream WS only accepts data: URLs so sending an
        # external URL would just cause a silent hang.
        remaining_external = _count_external_image_urls(inlined)
        if remaining_external > 0:
            raise ProxyResponseError(
                400,
                openai_error(
                    "image_download_failed",
                    (
                        f"Failed to download {remaining_external} external image(s). "
                        "The upstream API only accepts inline data: URLs. "
                        "Send images as base64 data URLs (data:image/png;base64,...) "
                        "or ensure the image URLs are publicly accessible."
                    ),
                ),
            )
        updated_text = json.dumps(inlined, ensure_ascii=True, separators=(",", ":"))
        if updated_text == text_data:
            return text_data
        request_state.request_text = updated_text
        _enforce_response_create_size_limit(request_state)
        return updated_text

    async def _grow_http_bridge_reservation_for_injected_anchor(
        self: Any,
        request_state: _WebSocketRequestState,
    ) -> None:
        """Grow the API-key reservation to the budget of the anchored frame (issue #2090).

        The route reserves from the client's body before the bridge runs. When
        the bridge then injects its own ``previous_response_id``, the frame's
        input is opaque and its budget is the conservative anchored one, so the
        persisted reservation must grow before dispatch. A failed update keeps
        the admitted reservation: final settlement still charges actual usage.
        """
        budget = request_state.request_usage_budget
        if (
            request_state.api_key_reservation is None
            or not request_state.proxy_injected_previous_response_id
            or budget is None
            or budget == request_state.api_key_reservation_anchor_budget
        ):
            return
        try:
            await self._extend_websocket_reservation(
                request_state.api_key_reservation,
                request_model=request_state.model,
                request_service_tier=request_state.requested_service_tier,
                request_usage_budget=budget,
            )
        except Exception:
            logger.warning(
                "Failed to grow the API key reservation for an injected anchor request_id=%s",
                request_state.request_id,
                exc_info=True,
            )
            return
        request_state.api_key_reservation_anchor_budget = budget

    async def _submit_http_bridge_request(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        request_state: _WebSocketRequestState,
        text_data: str,
        queue_limit: int,
        recovery_turn_state: str | None = None,
        recovery_journal_fingerprint: str | None = None,
    ) -> None:
        request_scope_id = ensure_request_scope_id()
        owned_unanchored_handoff = session.unanchored_reservation_id == request_scope_id
        admission_claims: list[tuple[float, object, int]] = []
        body_exception: BaseException | None = None
        try:
            await self._submit_http_bridge_request_with_handoff(
                session,
                request_state=request_state,
                text_data=text_data,
                queue_limit=queue_limit,
                request_scope_id=request_scope_id,
                owned_unanchored_handoff=owned_unanchored_handoff,
                recovery_turn_state=recovery_turn_state,
                recovery_journal_fingerprint=recovery_journal_fingerprint,
                admission_claims=admission_claims,
            )
        except BaseException as exc:
            # A deferred cancellation belongs to the cleanup wait, not to the
            # body that already selected a terminal result. Preserve that
            # result when a typed proxy failure races the probe handback.
            body_exception = exc
            raise
        finally:
            cleanup_task = scheduler_for(self).create_task(
                self._finish_http_bridge_submit_admission(
                    session,
                    request_state=request_state,
                    request_scope_id=request_scope_id,
                    owned_unanchored_handoff=owned_unanchored_handoff,
                    admission_claims=admission_claims,
                ),
                name="http-bridge-submit-admission-cleanup",
            )
            _, cleanup_cancellation = await _await_task_deferring_cancellation(cleanup_task)
            if cleanup_cancellation is not None and body_exception is None:
                raise cleanup_cancellation

    async def _finish_http_bridge_submit_admission(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        request_state: _WebSocketRequestState,
        request_scope_id: str,
        owned_unanchored_handoff: bool,
        admission_claims: list[tuple[float, object, int]],
    ) -> None:
        """Finish all submit-owned cleanup before delivering caller cancellation."""
        _release_http_bridge_unanchored_handoff(
            session,
            request_scope_id=request_scope_id,
        )
        # Like the half-open lease below, the admission registration the
        # submit took at entry is handed back here when no dispatch took
        # it over.
        released_admission_waiter = await self._release_http_bridge_admission_preregistration(
            session, request_state=request_state
        )
        claimed_probe = admission_claims[-1] if admission_claims else None
        if claimed_probe is not None and request_state.response_create_attempt_count == 0:
            # This admission claimed the half-open probe but the request
            # never ATTEMPTED the upstream send — a poisoned-anchor
            # rejection, a recovery-journal or operation-ledger refusal,
            # a reconnect failure, or a completed-operation spool return.
            # The attempt marker, not the sent timestamp, decides this:
            # an ambiguous send failure clears the timestamp while the
            # frame may already be running upstream, and releasing that
            # probe would let a second dispatch run beside it.
            # Hand exactly that probe back and restore the transition
            # marker (an expired but positive cooldown) so the next
            # request re-claims the lease instead of the whole window
            # suppressing traffic behind a probe that never flew.
            await self._release_http_bridge_retry_circuit_half_open(
                session,
                detail="probe_not_dispatched",
                probe_owner=claimed_probe[1],
                expected_half_open_until=claimed_probe[0],
                expected_half_open_generation=claimed_probe[2],
            )
            request_state.claimed_half_open_until = 0.0
            request_state.claimed_half_open_generation = 0
            request_state.claimed_half_open_episode = None
        # Inner pre-submit cleanup may clear the reservation before control
        # returns here, so ownership must be captured before awaiting it.
        # Only that request, or one whose pre-dispatch exit just released
        # the admission registration a retirement was deferring on, can
        # make detached-session retirement newly ready; an ordinary
        # send/reader failure already owns terminal settlement, and
        # closing again would run that funnel twice.
        if (
            (owned_unanchored_handoff or released_admission_waiter)
            and session.upstream_control.retire_after_drain
            and not session.upstream_close_attempted
        ):
            await self._retire_http_bridge_after_drain_if_ready(session)

    async def _submit_http_bridge_request_with_handoff(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        request_state: _WebSocketRequestState,
        text_data: str,
        queue_limit: int,
        request_scope_id: str,
        owned_unanchored_handoff: bool,
        recovery_turn_state: str | None = None,
        recovery_journal_fingerprint: str | None = None,
        admission_claims: list[tuple[float, object, int]] | None = None,
    ) -> None:
        clock = clock_for(self)
        # Own admission from submit entry, not from the dispatch registration:
        # a concurrent cooldown-suppressed sibling retires a session no turn
        # owns, and between the retry-circuit gate and that registration this
        # turn would otherwise be invisible to it (issue #1943 follow-up).
        # The dispatch registration takes this over; the interruption cleanup
        # and the submit finalizer release it on every earlier exit.
        async with session.pending_lock:
            session.admission_waiter_count += 1
        request_state.admission_waiter_preregistered = True
        recovery_attempt_consumed = False
        # Eventless upstream timeouts retire the current socket.  A client
        # reconnect can otherwise create a fresh socket for the same hard key
        # and submit the identical request repeatedly while the retry circuit
        # is cooling down.  Gate new submissions before any reconnect/send so
        # the circuit turns this into a bounded 503 instead of another
        # response.create attempt.  A proof-gated full resend remains allowed
        # because it is the client's own replay-safe request, not an opaque
        # continuation replay.
        allow_proof_gated_continuity_replay = bool(
            request_state.previous_response_id is not None
            and request_state.fresh_upstream_request_is_retry_safe
            and request_state.fresh_upstream_request_text
            and request_state.response_event_count == 0
            and request_state.replay_count == 0
        )
        retry_allowed = await self._http_bridge_precreated_retry_allowed(
            session,
            probe_owner=request_state,
            allow_proof_gated_continuity_replay=allow_proof_gated_continuity_replay,
            claimed_lease_out=admission_claims,
        )
        # The exact lease this admission claimed, handed out by the claim
        # itself under its own lock: empty when this request claimed
        # nothing, so a later fail-closed path can hand back only its own
        # probe and never a lease another submission installed under any
        # interleaving.
        claimed_probe = admission_claims[-1] if admission_claims else None
        request_state.claimed_half_open_until = claimed_probe[0] if claimed_probe is not None else 0.0
        request_state.claimed_half_open_generation = claimed_probe[2] if claimed_probe is not None else 0
        if not retry_allowed:
            block_seconds, block_reason = await self._http_bridge_precreated_retry_block(session)
            retry_after_seconds = max(1, math.ceil(block_seconds))
            # The session may have been created before this late admission
            # check (issue #1943).  Do not leave an unsubmitted socket
            # reusable during the cooldown: hand back this request's own
            # admission registration, then retire the session when no other
            # turn owns it, letting the bounded drain path handle registry
            # detach, aliases, leases, and close ownership.  An admitted
            # sibling (the half-open probe this cooldown permits) is a live
            # owner even before its dispatch registration; flagging the
            # session under it would fail that one allowed submission.
            await self._release_http_bridge_admission_preregistration(session, request_state=request_state)
            await self._retire_idle_http_bridge_session_on_cooldown_suppression(
                session,
                owned_unanchored_handoff=owned_unanchored_handoff,
            )
            _log_http_bridge_event(
                "submit_retry_circuit_suppressed",
                session.key,
                account_id=session.account.id,
                model=session.request_model,
                detail=block_reason,
                cache_key_family=session.key.affinity_kind,
                model_class=_extract_model_class(session.request_model) if session.request_model else None,
            )
            # This admission refusal sits above the pending-request enqueue and
            # the upstream send, so the request never left the proxy. Mark it
            # as our own refusal so a native Codex client gets the 503 instead
            # of an empty 200 (issue #2388).
            cooldown_error = ProxyResponseError(
                503,
                openai_error(
                    "upstream_request_timeout",
                    _http_bridge_retry_circuit_suppression_message(block_reason, retry_after_seconds),
                ),
                retry_after_seconds=retry_after_seconds,
                local_pre_dispatch_refusal=True,
            )
            if _http_bridge_cooldown_suppression_is_replay_safe(request_state):
                setattr(cooldown_error, _HTTP_BRIDGE_PRE_SUBMIT_FAILURE_ATTR, True)
                setattr(cooldown_error, _HTTP_BRIDGE_COOLDOWN_SUPPRESSION_ATTR, True)
            if getattr(request_state, "durable_owner_bound_full_resend", False):
                setattr(cooldown_error, _HTTP_BRIDGE_OWNER_BOUND_RESEND_ATTR, True)
            raise cooldown_error
        submit_time_anchor_quarantined = _http_bridge_session_key_has_poisoned_anchor(self, session.key)
        submit_time_anchor_tombstoned = False
        if request_state.proxy_injected_previous_response_id and not submit_time_anchor_quarantined:
            # A remotely written abandonment tombstone arms no quarantine by
            # design; the submit-time load adopted it, and the injected
            # anchor it fences is just as dead as a quarantined one.
            async with self._http_bridge_retry_circuit_lock:
                submit_tombstone_state = self._http_bridge_retry_circuits.get(session.key)
            submit_time_anchor_tombstoned = bool(
                submit_tombstone_state is not None
                and submit_tombstone_state.last_detail == _HTTP_BRIDGE_RETRY_CIRCUIT_ANCHOR_ABANDONED_DETAIL
            )
        if request_state.proxy_injected_previous_response_id and (
            submit_time_anchor_quarantined or submit_time_anchor_tombstoned
        ):
            # The submit-time load above can be the first to arm the poison
            # quarantine: planning may have served a cached view while a
            # replica's opening — stamped by an arbitrary wall clock —
            # already looked expired here. The payload was serialized with
            # the anchor that quarantine just proved dead, so dispatching it
            # would spend the admitted probe on a known-poisoned attach.
            # Fail fast with the same rejection the planning gate surfaces
            # and let the client resend its full history; the planning
            # caches stay a performance bound, never a correctness
            # assumption. Client-supplied anchors are untouched — only the
            # proxy's own injection is refused.
            _log_http_bridge_event(
                "previous_response_poisoned_anchor_fail_fast",
                session.key,
                account_id=session.account.id,
                model=session.request_model,
                detail=(
                    "outcome=submit_time_quarantine_fail_closed"
                    if submit_time_anchor_quarantined
                    else "outcome=submit_time_tombstone_fail_closed"
                ),
                cache_key_family=session.key.affinity_kind,
                model_class=_extract_model_class(session.request_model) if session.request_model else None,
            )
            raise ProxyResponseError(
                404,
                openai_error(
                    "bridge_previous_response_not_found",
                    "The reattached anchor for this session was proven dead; resend the full conversation.",
                ),
            )
        # Persist the recovery checkpoint only after the retry circuit has
        # admitted this request. A client reconnect suppressed by the
        # cooldown must not create or refresh a journal entry for a request
        # that was never dispatched upstream.
        if (
            request_state.fresh_upstream_request_is_retry_safe
            and request_state.fresh_upstream_request_text
            and request_state.replay_count == 0
            and request_state.recovery_attempt_fingerprint is None
            and session.durable_session_id is not None
            and session.durable_owner_epoch is not None
        ):
            attempt_fingerprint = recovery_journal_fingerprint
            if attempt_fingerprint is None:
                # An unchanged, already-unanchored submit needs no separate canonical body.
                if (
                    request_state.previous_response_id is not None
                    or request_state.fresh_upstream_request_text != text_data
                ):
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "HTTP responses recovery requires a canonical request fingerprint; retry the request.",
                        ),
                    )
                attempt_fingerprint = durable_bridge_hash(text_data)
            try:
                attempt = await self._durable_bridge.record_recovery_attempt(
                    session_id=session.durable_session_id,
                    api_key_id=session.key.api_key_id,
                    instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                    owner_epoch=session.durable_owner_epoch,
                    request_fingerprint=attempt_fingerprint,
                    request_id=request_state.request_id,
                    account_id=session.account.id,
                    model=request_state.model,
                    replay_safe=True,
                )
                if attempt is None:
                    # ``None`` is the durable owner fence rejecting this
                    # worker, not an unavailable journal (which raises and
                    # is handled below). Never dispatch from a stale owner.
                    session.closed = True
                    session.upstream_control.reconnect_requested = True
                    session.upstream_control.retire_after_drain = True
                    _record_continuity_fail_closed(
                        surface="http_bridge",
                        reason="recovery_attempt_owner_fence_rejected",
                        previous_response_id=request_state.previous_response_id,
                        session_id=request_state.session_id,
                        upstream_error_code="bridge_continuity_persistence_failed",
                    )
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "HTTP responses session ownership changed; retry the request.",
                        ),
                    )
                if getattr(attempt.state, "value", attempt.state) != "unknown":
                    if getattr(attempt.state, "value", attempt.state) != "replayed":
                        raise ProxyResponseError(
                            502,
                            openai_error(
                                "bridge_continuity_persistence_failed",
                                "The recovery checkpoint was already consumed; retry the request.",
                            ),
                        )
                    # A REPLAYED checkpoint may belong to a completed
                    # operation whose finalized transcript is safe to replay.
                    # Defer rejection until the operation ledger lookup below
                    # can decide that terminal-spool case; nonterminal rows
                    # remain fail-closed after that lookup.
                    recovery_attempt_consumed = True
                if (
                    not recovery_attempt_consumed
                    and getattr(attempt, "request_id", request_state.request_id) != request_state.request_id
                ):
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "Another recovery request is already in flight; retry the request.",
                        ),
                    )
                request_state.recovery_attempt_fingerprint = attempt_fingerprint
                request_state.recovery_attempt_session_id = session.durable_session_id
                request_state.recovery_attempt_owner_epoch = session.durable_owner_epoch
            except ProxyResponseError:
                raise
            except Exception as exc:
                # The journal is an additional recovery fence. Without a
                # durable UNKNOWN row, an ambiguous send cannot be claimed by
                # another owner, so fail closed instead of dispatching an
                # unjournaled recovery-safe request.
                session.closed = True
                session.upstream_control.reconnect_requested = True
                session.upstream_control.retire_after_drain = True
                _record_continuity_fail_closed(
                    surface="http_bridge",
                    reason="recovery_attempt_persistence_failed",
                    previous_response_id=request_state.previous_response_id,
                    session_id=request_state.session_id,
                    upstream_error_code="bridge_continuity_persistence_failed",
                )
                raise ProxyResponseError(
                    502,
                    openai_error(
                        "bridge_continuity_persistence_failed",
                        "Recovered response continuity could not be persisted; retry the request.",
                    ),
                ) from exc
        # Account installation metadata is part of the final upstream frame.
        # Apply and size-check it before recording the operation so a local
        # payload-too-large rejection cannot leave a submitted retry fence.
        text_data = self._http_bridge_text_with_account_installation_id(session, request_state, text_data)
        record_operation = getattr(self._durable_bridge, "record_operation", None)
        operation_has_owner_binding = (
            request_state.operation_session_id is not None or request_state.operation_owner_epoch is not None
        )
        operation_session_mismatch = (
            (request_state.operation_registered or request_state.operation_id is not None)
            and operation_has_owner_binding
            and (
                request_state.operation_session_id != session.durable_session_id
                or request_state.operation_owner_epoch != session.durable_owner_epoch
            )
        )
        requires_operation_rebind = request_state.operation_rebind_required or operation_session_mismatch
        if requires_operation_rebind and (
            not callable(record_operation) or session.durable_session_id is None or session.durable_owner_epoch is None
        ):
            session.closed = True
            session.upstream_control.reconnect_requested = True
            session.upstream_control.retire_after_drain = True
            _record_continuity_fail_closed(
                surface="http_bridge",
                reason="operation_rebind_unavailable",
                previous_response_id=request_state.previous_response_id,
                session_id=request_state.session_id,
                upstream_error_code="bridge_continuity_persistence_failed",
            )
            raise ProxyResponseError(
                502,
                openai_error(
                    "bridge_continuity_persistence_failed",
                    "Response operation continuity could not be persisted; retry the request.",
                ),
            )
        if (
            callable(record_operation)
            and (
                request_state.previous_response_id is not None or requires_operation_rebind or recovery_attempt_consumed
            )
            and (request_state.operation_id is None or requires_operation_rebind)
            and session.durable_session_id is not None
            and session.durable_owner_epoch is not None
        ):
            text_data = _text_without_operation_id(text_data)
            api_key_scope = durable_bridge_api_key_scope(session.key.api_key_id)
            operation_fingerprint = (
                request_state.operation_fingerprint
                if requires_operation_rebind and request_state.operation_fingerprint is not None
                else _http_bridge_operation_fingerprint(
                    session_id=session.durable_session_id,
                    api_key_scope=api_key_scope,
                    request_state=request_state,
                    text_data=text_data,
                )
            )
            operation_id = (
                request_state.operation_id
                if requires_operation_rebind and request_state.operation_id is not None
                else durable_bridge_operation_id(session.durable_session_id, operation_fingerprint)
            )
            operation_parent_response_id = (
                request_state.operation_parent_response_id
                if requires_operation_rebind
                else request_state.previous_response_id
            )
            if requires_operation_rebind:
                # Never carry a prior session's creation/rebind ownership flags
                # into the replacement record_operation attempt; if this rebind
                # fails or returns non-created/non-rebound, cleanup must not
                # attempt rollback under the replacement session.
                request_state.operation_registered = False
                request_state.operation_created = False
                request_state.operation_rebound = False
            # The operation row must not be committed until the exact
            # operation-tagged frame is known to fit. Otherwise a local size
            # rejection before ``send_text`` leaves a submitted ledger row
            # that fences every identical retry as an unknown in-flight turn.
            operation_tagged_text = _text_with_operation_id(text_data, operation_id)
            _enforce_http_bridge_response_create_text_size(request_state, operation_tagged_text)
            try:
                get_operation_by_fingerprint = getattr(self._durable_bridge, "get_operation_by_fingerprint", None)
                get_operation = getattr(self._durable_bridge, "get_operation", None)

                durable_session_id = session.durable_session_id

                async def lookup_operation_by_identity(fingerprint: str, candidate_operation_id: str) -> Any:
                    operation = None
                    if callable(get_operation_by_fingerprint):
                        operation = await _call_with_supported_optional_kwargs(
                            get_operation_by_fingerprint,
                            optional_kwargs={"api_key_scope": api_key_scope},
                            request_fingerprint=fingerprint,
                        )
                    if operation is None and callable(get_operation):
                        operation = await get_operation(operation_id=candidate_operation_id)
                    return operation

                async def lookup_operation() -> Any:
                    nonlocal operation_fingerprint, operation_id, operation_tagged_text
                    operation = await lookup_operation_by_identity(operation_fingerprint, operation_id)
                    if operation is not None or requires_operation_rebind:
                        return operation
                    legacy_fingerprint = _http_bridge_legacy_lite_operation_fingerprint(
                        api_key_scope=api_key_scope,
                        request_state=request_state,
                        text_data=text_data,
                    )
                    if legacy_fingerprint is None or legacy_fingerprint == operation_fingerprint:
                        return None
                    legacy_operation_id = durable_bridge_operation_id(durable_session_id, legacy_fingerprint)
                    legacy_operation = await lookup_operation_by_identity(legacy_fingerprint, legacy_operation_id)
                    if legacy_operation is None:
                        return None
                    operation_fingerprint = getattr(legacy_operation, "request_fingerprint", None) or legacy_fingerprint
                    operation_id = getattr(legacy_operation, "operation_id", None) or legacy_operation_id
                    operation_tagged_text = _text_with_operation_id(text_data, operation_id)
                    _enforce_http_bridge_response_create_text_size(request_state, operation_tagged_text)
                    return legacy_operation

                existing_operation = await lookup_operation()
                if recovery_attempt_consumed and existing_operation is None:
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "The recovery checkpoint was already consumed; retry the request.",
                        ),
                    )
                hard_turn_chain_advanced = False
                seen_hard_turn_response_ids: set[str] = set()
                while not recovery_attempt_consumed:
                    terminal_hard_turn_response_id = _http_bridge_terminal_hard_turn_response_id(
                        request_state,
                        existing_operation,
                        allow_anchored_continuation=hard_turn_chain_advanced,
                    )
                    if (
                        terminal_hard_turn_response_id is not None
                        and terminal_hard_turn_response_id not in seen_hard_turn_response_ids
                    ):
                        # A completed operation with the same body is the
                        # prior hard turn, not a replay request: advance from
                        # its response instead of replaying that transcript.
                        # Keep walking the chain because repeated identical
                        # turns can have several terminal operations with
                        # successive response anchors.
                        seen_hard_turn_response_ids.add(terminal_hard_turn_response_id)
                        hard_turn_chain_advanced = True
                        text_data = _text_with_previous_response_id(text_data, terminal_hard_turn_response_id)
                        request_state.request_text = text_data
                        request_state.request_usage_budget = anchored_api_key_request_usage(
                            request_state.request_usage_budget
                        )
                        _bind_http_bridge_proxy_injected_anchor(
                            self,
                            request_state,
                            response_id=terminal_hard_turn_response_id,
                        )
                        request_state.hard_continuity_anchor = True
                        request_state.anchor_advanced_from_completed_operation = True
                        operation_parent_response_id = terminal_hard_turn_response_id
                        operation_fingerprint = durable_bridge_operation_fingerprint(
                            api_key_scope=api_key_scope,
                            request_text=_text_without_account_installation_id(text_data),
                        )
                        operation_id = durable_bridge_operation_id(
                            session.durable_session_id,
                            operation_fingerprint,
                        )
                        operation_tagged_text = _text_with_operation_id(text_data, operation_id)
                        _enforce_http_bridge_response_create_text_size(request_state, operation_tagged_text)
                        existing_operation = await lookup_operation()
                        continue

                    # If another worker durably observed the previous turn's
                    # completion, advance a new continuation to that response
                    # anchor instead of replaying the timed-out turn. Re-run
                    # the operation lookup after this race-path advancement so
                    # two completions observed back-to-back are both walked.
                    if existing_operation is None:
                        get_latest_completed = getattr(self._durable_bridge, "get_latest_completed_operation", None)
                        if callable(get_latest_completed):
                            completed_operation = await _call_with_supported_optional_kwargs(
                                get_latest_completed,
                                optional_kwargs={"request_fingerprint": operation_fingerprint},
                                session_id=session.durable_session_id,
                                parent_response_id=operation_parent_response_id,
                            )
                            if completed_operation is None:
                                get_latest_completed_any_session = getattr(
                                    self._durable_bridge,
                                    "get_latest_completed_operation_any_session",
                                    None,
                                )
                                if callable(get_latest_completed_any_session):
                                    completed_operation = await _call_with_supported_optional_kwargs(
                                        get_latest_completed_any_session,
                                        optional_kwargs={
                                            "api_key_scope": api_key_scope,
                                            "request_fingerprint": operation_fingerprint,
                                        },
                                        parent_response_id=request_state.previous_response_id,
                                    )
                            completed_response_id = getattr(completed_operation, "response_id", None)
                            if completed_response_id and completed_response_id != request_state.previous_response_id:
                                text_data = _text_with_previous_response_id(text_data, completed_response_id)
                                request_state.request_text = text_data
                                request_state.request_usage_budget = anchored_api_key_request_usage(
                                    request_state.request_usage_budget
                                )
                                _bind_http_bridge_proxy_injected_anchor(
                                    self,
                                    request_state,
                                    response_id=completed_response_id,
                                )
                                operation_parent_response_id = completed_response_id
                                hard_turn_chain_advanced = True
                                seen_hard_turn_response_ids.add(completed_response_id)
                                request_state.hard_continuity_anchor = True
                                request_state.anchor_advanced_from_completed_operation = True
                                operation_fingerprint = durable_bridge_operation_fingerprint(
                                    api_key_scope=api_key_scope,
                                    request_text=_text_without_account_installation_id(text_data),
                                )
                                operation_id = durable_bridge_operation_id(
                                    session.durable_session_id,
                                    operation_fingerprint,
                                )
                                operation_tagged_text = _text_with_operation_id(text_data, operation_id)
                                _enforce_http_bridge_response_create_text_size(request_state, operation_tagged_text)
                                existing_operation = await lookup_operation()
                                continue
                    break
                operation = await _call_with_supported_optional_kwargs(
                    record_operation,
                    optional_kwargs={
                        "recovery_attempt_session_id": request_state.recovery_attempt_session_id
                        if request_state.recovery_attempt_claimed
                        else None,
                        "recovery_attempt_owner_epoch": request_state.recovery_attempt_owner_epoch
                        if request_state.recovery_attempt_claimed
                        else None,
                        "recovery_attempt_fingerprint": request_state.recovery_attempt_fingerprint
                        if request_state.recovery_attempt_claimed
                        else None,
                        "recovery_attempt_consumed": recovery_attempt_consumed,
                    },
                    operation_id=operation_id,
                    session_id=session.durable_session_id,
                    instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                    owner_epoch=session.durable_owner_epoch,
                    request_fingerprint=operation_fingerprint,
                    api_key_scope=api_key_scope,
                    account_id=session.account.id,
                    model=request_state.model,
                    parent_response_id=operation_parent_response_id,
                    request_text=text_data,
                )
            except Exception as exc:
                session.closed = True
                session.upstream_control.reconnect_requested = True
                session.upstream_control.retire_after_drain = True
                _record_continuity_fail_closed(
                    surface="http_bridge",
                    reason="operation_persistence_failed",
                    previous_response_id=request_state.previous_response_id,
                    session_id=request_state.session_id,
                    upstream_error_code="bridge_continuity_persistence_failed",
                )
                raise ProxyResponseError(
                    502,
                    openai_error(
                        "bridge_continuity_persistence_failed",
                        "Response operation continuity could not be persisted; retry the request.",
                    ),
                ) from exc
            if operation is None:
                session.closed = True
                session.upstream_control.reconnect_requested = True
                session.upstream_control.retire_after_drain = True
                raise ProxyResponseError(
                    502,
                    openai_error(
                        "bridge_continuity_persistence_failed",
                        "HTTP responses session ownership changed; retry the request.",
                    ),
                )
            if recovery_attempt_consumed and operation.created:
                raise ProxyResponseError(
                    502,
                    openai_error(
                        "bridge_continuity_persistence_failed",
                        "The recovery checkpoint was already consumed; retry the request.",
                    ),
                )
            if not operation.created and operation.state == "abandoned":
                _record_continuity_fail_closed(
                    surface="http_bridge",
                    reason="abandoned_operation_full_history_recovery",
                    previous_response_id=request_state.previous_response_id,
                    session_id=request_state.session_id,
                    upstream_error_code="previous_response_not_found",
                )
                # The recovery journal may already hold an UNKNOWN row for
                # this request. Release it before rejecting so an identical
                # anchored resend sees the same 400 instead of a 502
                # "another recovery request is already in flight".
                await self._cleanup_http_bridge_submit_interruption(
                    session,
                    request_state=request_state,
                    gate_acquired=False,
                    request_enqueued=False,
                    counted_in_queue=False,
                )
                raise ProxyResponseError(
                    400,
                    _http_bridge_client_full_history_recovery_error(),
                )
            if not operation.created and not getattr(operation, "rebound", False):
                if operation.state in {"completed", "incomplete"}:
                    if getattr(operation, "event_spool_complete", False):
                        get_operation_events = getattr(self._durable_bridge, "get_operation_events", None)
                        replay_events = (
                            await get_operation_events(operation_id=operation.operation_id)
                            if callable(get_operation_events)
                            else []
                        )
                        if replay_events and request_state.event_queue is not None:
                            request_state.operation_replay = True
                            request_state.operation_id = operation.operation_id
                            request_state.operation_fingerprint = operation_fingerprint
                            request_state.operation_registered = True
                            request_state.operation_session_id = session.durable_session_id
                            request_state.operation_owner_epoch = session.durable_owner_epoch
                            request_state.operation_rebind_required = False
                            replay_queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=len(replay_events) + 1)
                            old_event_queue = request_state.event_queue
                            # The replay queue replaces the live queue after
                            # its previous owner has been revoked.  Give the
                            # replacement its own lifecycle signal before
                            # discarding the old queue; otherwise the old
                            # queue's revocation would leave this replay
                            # request permanently closed to event writes.
                            request_state.event_queue_revoked = asyncio.Event()
                            request_state.event_queue = replay_queue
                            discard = getattr(old_event_queue, "discard", None)
                            if callable(discard):
                                discard()
                            for replay_event in replay_events:
                                replay_queue.put_nowait(replay_event)
                            replay_queue.put_nowait(None)
                            return
                if recovery_attempt_consumed:
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "The recovery checkpoint was already consumed; retry the request.",
                        ),
                    )
                # A prior dispatch with the same parent and body may have been
                # accepted by upstream. Without upstream idempotency/status
                # proof, never submit it a second time.
                _record_continuity_fail_closed(
                    surface="http_bridge",
                    reason="operation_already_recorded_no_status_proof",
                    previous_response_id=request_state.previous_response_id,
                    session_id=request_state.session_id,
                    upstream_error_code="upstream_operation_status_unknown",
                )
                retry_after_seconds = max(
                    1,
                    math.ceil(await self._http_bridge_precreated_retry_cooldown_seconds(session)),
                )
                raise ProxyResponseError(
                    503,
                    openai_error(
                        "upstream_operation_status_unknown",
                        "The previous response operation may still be running; retry after the cooldown.",
                    ),
                    retry_after_seconds=retry_after_seconds,
                )
            operation_bound_session_id = getattr(operation, "session_id", None)
            if operation_bound_session_id is not None and operation_bound_session_id != session.durable_session_id:
                session.closed = True
                session.upstream_control.reconnect_requested = True
                session.upstream_control.retire_after_drain = True
                _record_continuity_fail_closed(
                    surface="http_bridge",
                    reason="operation_session_binding_mismatch",
                    previous_response_id=request_state.previous_response_id,
                    session_id=request_state.session_id,
                    upstream_error_code="bridge_continuity_persistence_failed",
                )
                raise ProxyResponseError(
                    502,
                    openai_error(
                        "bridge_continuity_persistence_failed",
                        "HTTP responses session ownership changed; retry the request.",
                    ),
                )
            request_state.operation_id = operation.operation_id
            request_state.operation_fingerprint = operation_fingerprint
            request_state.operation_parent_response_id = operation_parent_response_id
            request_state.operation_registered = True
            request_state.operation_session_id = session.durable_session_id
            request_state.operation_owner_epoch = session.durable_owner_epoch
            request_state.operation_rebind_required = False
            request_state.operation_created = operation.created
            request_state.operation_rebound = getattr(operation, "rebound", False)
            request_state.operation_rebound_from_session_id = getattr(operation, "rebound_from_session_id", None)
            request_state.operation_rebound_from_account_id = getattr(operation, "rebound_from_account_id", None)
            request_state.operation_rebound_from_model = getattr(operation, "rebound_from_model", None)
            request_state.operation_rebound_from_parent_response_id = getattr(
                operation, "rebound_from_parent_response_id", None
            )
            request_state.operation_persisted_response_id = getattr(operation, "response_id", None)

        async def _cleanup_unsubmitted_recovery_claim() -> None:
            if (
                not request_state.operation_created and not request_state.operation_rebound
            ) or request_state.operation_dispatched:
                return
            await self._cleanup_http_bridge_submit_interruption(
                session,
                request_state=request_state,
                gate_acquired=False,
                request_enqueued=False,
                counted_in_queue=False,
            )

        # Every anchor injection is done by now, and nothing has gone upstream.
        try:
            await self._grow_http_bridge_reservation_for_injected_anchor(request_state)
        except BaseException:
            # The growth logs its own failures and keeps the admitted
            # reservation, so only a cancellation gets here. No frame was sent:
            # roll back the recorded operation, as the other pre-dispatch exits
            # below do, so an identical retry is not refused as possibly still
            # running. The cleanup task finishes even if the caller cancels again.
            cleanup_task = scheduler_for(self).create_task(_cleanup_unsubmitted_recovery_claim())
            await _await_task_deferring_cancellation(cleanup_task)
            raise

        text_data = self._http_bridge_text_with_account_installation_id(session, request_state, text_data)
        if request_state.response_id is not None or request_state.response_event_count > 0:
            await _cleanup_unsubmitted_recovery_claim()
            _log_http_bridge_event(
                "submit_after_response_event",
                session.key,
                account_id=session.account.id,
                model=session.request_model,
                detail=(
                    f"response_id={request_state.response_id}, "
                    f"response_events_seen={request_state.response_event_count}"
                ),
                cache_key_family=session.key.affinity_kind,
                model_class=_extract_model_class(session.request_model) if session.request_model else None,
            )
            raise ProxyResponseError(
                502,
                openai_error(
                    "upstream_unavailable",
                    "HTTP responses session bridge request already has upstream response events",
                    error_type="server_error",
                ),
            )
        if session.upstream_control.retire_after_drain and not owned_unanchored_handoff:
            await _cleanup_unsubmitted_recovery_claim()
            await self._release_http_bridge_admission_preregistration(session, request_state=request_state)
            if not session.upstream_close_attempted:
                await self._retire_http_bridge_after_drain_if_ready(session)
            request_state.awaiting_response_created = False
            raise ProxyResponseError(
                502,
                openai_error("upstream_unavailable", "HTTP responses session bridge is retiring"),
                local_pre_dispatch_refusal=True,
            )
        if session.closed:
            async with session.lifecycle_lock:
                if session.closed:
                    current_session = session
                    http_bridge_sessions = getattr(self, "_http_bridge_sessions", None)
                    bridge_lock = getattr(self, "_http_bridge_lock", None)
                    if bridge_lock is not None:
                        async with bridge_lock:
                            if http_bridge_sessions is not None:
                                current_session = http_bridge_sessions.get(session.key)
                    elif http_bridge_sessions is not None:
                        current_session = http_bridge_sessions.get(session.key)
                    if current_session is None and _http_bridge_key_strength(session.key) == "hard":
                        await _cleanup_unsubmitted_recovery_claim()
                        _log_http_bridge_event(
                            "submit_on_closed",
                            session.key,
                            account_id=session.account.id,
                            model=session.request_model,
                            detail="session_unregistered_before_reconnect",
                            cache_key_family=session.key.affinity_kind,
                            model_class=_extract_model_class(session.request_model) if session.request_model else None,
                        )
                        request_state.awaiting_response_created = False
                        raise ProxyResponseError(
                            502,
                            openai_error("upstream_unavailable", "HTTP responses session bridge is closed"),
                            local_pre_dispatch_refusal=True,
                        )
                    if current_session is not session:
                        _log_http_bridge_event(
                            "submit_on_closed",
                            session.key,
                            account_id=session.account.id,
                            model=session.request_model,
                            detail="session_replaced_before_reconnect",
                            cache_key_family=session.key.affinity_kind,
                            model_class=_extract_model_class(session.request_model) if session.request_model else None,
                        )
                    # Try reconnecting the upstream websocket first.  For requests
                    # carrying previous_response_id we only reconnect (send_request=
                    # False) because the fresh upstream won't recognise the old
                    # response id.  If reconnection itself fails, raise 502 so the
                    # client retries with previous_response_id intact rather than
                    # receiving 400 previous_response_not_found (which causes the
                    # CLI to drop previous_response_id and resend the full
                    # conversation history, inflating per-turn context by ~20x).
                    try:
                        recovered = await self._retry_http_bridge_request_on_fresh_upstream(
                            session,
                            request_state=request_state,
                            text_data=text_data,
                            send_request=False,
                            require_same_account=_http_bridge_key_strength(session.key) == "hard",
                        )
                    except BaseException:
                        await _cleanup_unsubmitted_recovery_claim()
                        raise
                    if recovered:
                        session.closed = False
                    else:
                        await _cleanup_unsubmitted_recovery_claim()
                        _log_http_bridge_event(
                            "submit_on_closed",
                            session.key,
                            account_id=session.account.id,
                            model=session.request_model,
                            cache_key_family=session.key.affinity_kind,
                            model_class=_extract_model_class(session.request_model) if session.request_model else None,
                        )
                        request_state.awaiting_response_created = False
                        raise ProxyResponseError(
                            502,
                            openai_error("upstream_unavailable", "HTTP responses session bridge is closed"),
                            local_pre_dispatch_refusal=True,
                        )
        text_data = self._http_bridge_text_with_account_installation_id(session, request_state, text_data)
        request_state.session_previous_gap_ms = int(max(0.0, request_state.started_at - session.last_used_at) * 1000)
        gate_acquired = False
        peer_close_code: int | None = None
        attributed_peer_rejection = False
        request_enqueued = False
        admission_waiter_registered = False
        retiring_before_queue_admit = False
        try:
            # Register the submit as an admission waiter BEFORE any suspension
            # outside the lock: the waiter count keeps the idle sweeper and
            # close-time retire from evicting the session while the settings
            # snapshot below resolves, and a previous turn's finalizer
            # unwinding concurrently cannot see an apparently idle session
            # and release the lease the reacquire installs.
            async with session.pending_lock:
                if request_state.admission_waiter_preregistered:
                    # The submit entry already counted this turn; take that
                    # registration over instead of counting it twice.
                    request_state.admission_waiter_preregistered = False
                else:
                    session.admission_waiter_count += 1
                admission_waiter_registered = True
                # Snapshot under the same lock: with the waiter registered, a
                # held lease cannot be idle-released, so a session that does
                # not need reacquisition here will not need it at the
                # reacquire either.
                needs_stream_lease = session.account_lease is None and not session.closed
            # Resolved before the reacquire's pending_lock — the settings-cache
            # refresh behind this can run a DB query and must not suspend the
            # critical section (issue #1971) — and only when the reacquire can
            # actually run: a session already holding its lease never depended
            # on a settings read to admit a turn.
            reacquire_snapshot = await self._http_bridge_reacquire_snapshot(session) if needs_stream_lease else None
            owner_authorization = (
                await self._fresh_http_bridge_owner_authorization(session) if needs_stream_lease else None
            )
            async with session.pending_lock:
                await self._ensure_http_bridge_session_stream_lease_locked(
                    session,
                    request_state=request_state,
                    snapshot=reacquire_snapshot,
                    owner_authorization=owner_authorization,
                )
        except BaseException as exc:
            # Recovery claims are made before admission. If reacquiring an
            # idle session's stream lease fails, no upstream frame can have
            # been sent; restore that claim before propagating the admission
            # error so a later reconnect is not fenced as already dispatched.
            if getattr(session, "unanchored_reservation_id", None) == request_scope_id:
                session.unanchored_reservation_id = None
            cleanup_task = scheduler_for(self).create_task(
                self._cleanup_http_bridge_submit_interruption(
                    session,
                    request_state=request_state,
                    gate_acquired=False,
                    request_enqueued=False,
                    counted_in_queue=False,
                    admission_waiter_registered=admission_waiter_registered,
                )
            )
            await _await_task_deferring_cancellation(cleanup_task)
            if isinstance(exc, ProxyResponseError) and not owned_unanchored_handoff:
                if session.upstream_control.retire_after_drain and not session.upstream_close_attempted:
                    await self._retire_http_bridge_after_drain_if_ready(session)
            raise
        try:
            await self._maybe_prewarm_http_bridge_session(
                session,
                request_state=request_state,
                text_data=text_data,
            )
        except BaseException:
            if getattr(session, "unanchored_reservation_id", None) == request_scope_id:
                session.unanchored_reservation_id = None
            cleanup_task = scheduler_for(self).create_task(
                self._cleanup_http_bridge_submit_interruption(
                    session,
                    request_state=request_state,
                    gate_acquired=False,
                    request_enqueued=False,
                    counted_in_queue=False,
                    admission_waiter_registered=admission_waiter_registered,
                )
            )
            await _await_task_deferring_cancellation(cleanup_task)
            if (
                not owned_unanchored_handoff
                and session.upstream_control.retire_after_drain
                and not session.upstream_close_attempted
            ):
                await self._retire_http_bridge_after_drain_if_ready(session)
            raise
        try:
            # The fair-share snapshot remains reusable across prewarm, but the
            # account policy is re-read immediately before queue admission.
            if reacquire_snapshot is None and session.account_lease is None:
                reacquire_snapshot = await self._http_bridge_reacquire_snapshot(session)
            owner_authorization = await self._fresh_http_bridge_owner_authorization(session)
            async with session.pending_lock:
                await self._ensure_http_bridge_session_stream_lease_locked(
                    session,
                    request_state=request_state,
                    snapshot=reacquire_snapshot,
                    owner_authorization=owner_authorization,
                )
                if session.queued_request_count >= queue_limit:
                    _log_http_bridge_event(
                        "bridge_queue_full",
                        session.key,
                        account_id=session.account.id,
                        model=session.request_model,
                        pending_count=session.queued_request_count,
                        cache_key_family=session.key.affinity_kind,
                        model_class=_extract_model_class(session.request_model) if session.request_model else None,
                    )
                    raise ProxyResponseError(
                        429,
                        openai_error(
                            "bridge_queue_full",
                            "HTTP responses session bridge queue is full",
                            error_type="rate_limit_error",
                        ),
                    )
                await self._ensure_http_bridge_session_stream_lease_locked(
                    session,
                    request_state=request_state,
                    snapshot=reacquire_snapshot,
                )
                if session.upstream_control.retire_after_drain and not owned_unanchored_handoff:
                    retiring_before_queue_admit = True
                    raise ProxyResponseError(
                        502,
                        openai_error("upstream_unavailable", "HTTP responses session bridge is retiring"),
                        local_pre_dispatch_refusal=True,
                    )
                session.queued_request_count += 1
                if getattr(session, "unanchored_reservation_id", None) == request_scope_id:
                    session.unanchored_reservation_id = None
        except BaseException:
            if getattr(session, "unanchored_reservation_id", None) == request_scope_id:
                session.unanchored_reservation_id = None
            cleanup_task = scheduler_for(self).create_task(
                self._cleanup_http_bridge_submit_interruption(
                    session,
                    request_state=request_state,
                    gate_acquired=False,
                    request_enqueued=False,
                    counted_in_queue=False,
                    admission_waiter_registered=admission_waiter_registered,
                )
            )
            await _await_task_deferring_cancellation(cleanup_task)
            if (
                retiring_before_queue_admit
                or (not owned_unanchored_handoff and session.upstream_control.retire_after_drain)
            ) and not session.upstream_close_attempted:
                await self._retire_http_bridge_after_drain_if_ready(session)
            raise
        try:
            text_data = await self._inline_http_bridge_image_urls(text_data, request_state)
            text_data = self._http_bridge_text_with_account_installation_id(session, request_state, text_data)
            self._start_request_state_api_key_reservation_heartbeat(
                request_state,
                api_key=request_state.api_key,
                surface="http_bridge",
            )
            _copy_websocket_route_metadata_from_session(request_state, session)
            request_state.bridge_queue_wait_started_at = clock.monotonic()
            request_state.response_create_gate_wait_started_at = clock.monotonic()
            # Bridge ownership is established before this late admission. A
            # cap race stays a bounded error/wait on that owner; it must not
            # publish a replacement bridge as a spillover side effect.
            await self._acquire_request_state_response_create_admission(
                request_state,
                response_create_gate=session.response_create_gate,
                account_id=session.account.id,
                routing_tunables=reacquire_snapshot.routing_tunables if reacquire_snapshot is not None else None,
                surface="http_bridge",
                bridge_session=session,
            )
            gate_acquired = True
            if request_state.bridge_queue_wait_started_at is not None:
                request_state.latency_bridge_queue_wait_ms = int(
                    max(0.0, clock.monotonic() - request_state.bridge_queue_wait_started_at) * 1000
                )
            async with session.lifecycle_lock:
                current_session = session
                http_bridge_sessions = getattr(self, "_http_bridge_sessions", None)
                bridge_lock = getattr(self, "_http_bridge_lock", None)
                if bridge_lock is not None:
                    async with bridge_lock:
                        if http_bridge_sessions is not None:
                            current_session = http_bridge_sessions.get(session.key)
                elif http_bridge_sessions is not None:
                    current_session = http_bridge_sessions.get(session.key)
                session_unregistered = current_session is None and _http_bridge_key_strength(session.key) == "hard"
                session_replaced = current_session is not None and current_session is not session
                # Queue publication clears the mutable reservation marker. The
                # proof captured before the first await still authorizes exactly
                # that request to submit on its detached, draining generation.
                detached_handoff_can_submit = (
                    owned_unanchored_handoff and session.upstream_control.retire_after_drain and not session.closed
                )
                if session.closed and current_session is session and not session.upstream_control.retire_after_drain:
                    recovered = await self._retry_http_bridge_request_on_fresh_upstream(
                        session,
                        request_state=request_state,
                        text_data=text_data,
                        send_request=False,
                        require_same_account=_http_bridge_key_strength(session.key) == "hard",
                    )
                    if recovered:
                        session.closed = False
                replies_uncorrelated = session.replies_uncorrelated(request_state)
                if (
                    session.closed
                    or replies_uncorrelated
                    or ((session_unregistered or session_replaced) and not detached_handoff_can_submit)
                ):
                    if replies_uncorrelated:
                        session.retire_uncorrelated_socket()
                    _log_http_bridge_event(
                        "submit_on_closed",
                        session.key,
                        account_id=session.account.id,
                        model=session.request_model,
                        detail=(
                            "session_retired_after_admission"
                            if session.closed
                            else "replies_uncorrelated_after_admission"
                            if replies_uncorrelated
                            else (
                                "session_unregistered_after_admission"
                                if session_unregistered
                                else "session_replaced_after_admission"
                            )
                        ),
                        cache_key_family=session.key.affinity_kind,
                        model_class=_extract_model_class(session.request_model) if session.request_model else None,
                    )
                    raise ProxyResponseError(
                        502,
                        openai_error("upstream_unavailable", "HTTP responses session bridge is closed"),
                        local_pre_dispatch_refusal=True,
                    )
                recovery_receipt: DurableBridgeAliasRegistrationReceipt | None = None
                upstream_send_started = False
                try:
                    if recovery_turn_state is not None:
                        registration_cancellation: asyncio.CancelledError | None = None
                        try:
                            async with session.recovery_alias_lock:
                                registration_task = scheduler_for(self).create_task(
                                    self._register_http_bridge_recovery_turn_state_locked(
                                        session,
                                        recovery_turn_state,
                                        synthesized=request_state.downstream_turn_state_synthesized,
                                    )
                                )
                                (
                                    (
                                        recovery_alias_registered,
                                        recovery_receipt,
                                    ),
                                    registration_cancellation,
                                ) = await _await_task_deferring_cancellation(registration_task)
                                if registration_cancellation is not None or not recovery_alias_registered:
                                    session.closed = True
                                    session.upstream_control.reconnect_requested = True
                                    session.upstream_control.retire_after_drain = True
                                    if (
                                        recovery_receipt is not None
                                        and recovery_receipt.status == DurableBridgeAliasRegistration.REGISTERED
                                    ):
                                        try:
                                            (
                                                rolled_back,
                                                rollback_cancellation,
                                            ) = await _rollback_http_bridge_recovery_turn_state_registration(
                                                self,
                                                recovery_receipt,
                                            )
                                        except Exception:
                                            rolled_back = False
                                            rollback_cancellation = None
                                            logger.warning(
                                                "Failed to roll back recovered HTTP bridge turn-state alias",
                                                exc_info=True,
                                            )
                                        registration_cancellation = registration_cancellation or rollback_cancellation
                                        recovery_receipt = None
                                        if not rolled_back:
                                            _record_continuity_fail_closed(
                                                surface="http_bridge",
                                                reason="recovery_alias_rollback_failed",
                                                previous_response_id=request_state.previous_response_id,
                                                session_id=request_state.session_id,
                                                upstream_error_code="bridge_continuity_persistence_failed",
                                            )
                                if registration_cancellation is not None:
                                    raise registration_cancellation
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.warning(
                                "Failed to persist recovered HTTP bridge turn-state before upstream dispatch",
                                exc_info=True,
                            )
                            recovery_alias_registered = False
                        if not recovery_alias_registered:
                            session.closed = True
                            session.upstream_control.reconnect_requested = True
                            session.upstream_control.retire_after_drain = True
                            _record_continuity_fail_closed(
                                surface="http_bridge",
                                reason="recovery_alias_registration_failed",
                                previous_response_id=request_state.previous_response_id,
                                session_id=request_state.session_id,
                                upstream_error_code="bridge_continuity_persistence_failed",
                            )
                            raise ProxyResponseError(
                                502,
                                openai_error(
                                    "bridge_continuity_persistence_failed",
                                    "Recovered response continuity could not be persisted; retry the request.",
                                ),
                            )
                    if request_state.recovery_attempt_fingerprint is not None:
                        try:
                            owner_lookup = await self._durable_bridge.renew_live_session(
                                session_id=session.durable_session_id,
                                api_key_id=session.key.api_key_id,
                                instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                                owner_epoch=session.durable_owner_epoch,
                                lease_ttl_seconds=_http_bridge_durable_lease_ttl_seconds(),
                                latest_turn_state=session.downstream_turn_state,
                                latest_response_id=None,
                            )
                        except Exception as exc:
                            session.closed = True
                            session.upstream_control.reconnect_requested = True
                            session.upstream_control.retire_after_drain = True
                            raise ProxyResponseError(
                                502,
                                openai_error(
                                    "bridge_continuity_persistence_failed",
                                    "HTTP responses session ownership could not be renewed; retry the request.",
                                ),
                            ) from exc
                        if (
                            owner_lookup is None
                            or owner_lookup.owner_instance_id
                            != _service_get_settings().http_responses_session_bridge_instance_id
                            or owner_lookup.owner_epoch != session.durable_owner_epoch
                        ):
                            session.closed = True
                            session.upstream_control.reconnect_requested = True
                            session.upstream_control.retire_after_drain = True
                            raise ProxyResponseError(
                                502,
                                openai_error(
                                    "bridge_continuity_persistence_failed",
                                    "HTTP responses session ownership changed before dispatch; retry the request.",
                                ),
                            )
                    # The journal entry is created before queue admission so
                    # concurrent requests cannot both enter the gate without
                    # a recovery generation. Revalidate it after the gate and
                    # lifecycle locks, immediately before dispatch: a waiter
                    # may have observed UNKNOWN while the first request
                    # settled the row REPLAYED.
                    if (
                        request_state.recovery_attempt_fingerprint is not None
                        and not request_state.recovery_attempt_claimed
                    ):
                        if (
                            request_state.recovery_attempt_session_id != session.durable_session_id
                            or request_state.recovery_attempt_owner_epoch != session.durable_owner_epoch
                        ):
                            session.closed = True
                            session.upstream_control.reconnect_requested = True
                            session.upstream_control.retire_after_drain = True
                            raise ProxyResponseError(
                                502,
                                openai_error(
                                    "bridge_continuity_persistence_failed",
                                    "HTTP responses session ownership changed before dispatch; retry the request.",
                                ),
                            )
                        try:
                            dispatch_attempt = await self._durable_bridge.record_recovery_attempt(
                                session_id=session.durable_session_id,
                                api_key_id=session.key.api_key_id,
                                instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                                owner_epoch=session.durable_owner_epoch,
                                request_fingerprint=request_state.recovery_attempt_fingerprint,
                                request_id=request_state.request_id,
                                account_id=session.account.id,
                                model=request_state.model,
                                replay_safe=True,
                            )
                        except Exception as exc:
                            session.closed = True
                            session.upstream_control.reconnect_requested = True
                            session.upstream_control.retire_after_drain = True
                            raise ProxyResponseError(
                                502,
                                openai_error(
                                    "bridge_continuity_persistence_failed",
                                    "Recovered response continuity could not be revalidated; retry the request.",
                                ),
                            ) from exc
                        if (
                            dispatch_attempt is None
                            or getattr(dispatch_attempt.state, "value", dispatch_attempt.state) != "unknown"
                            or getattr(dispatch_attempt, "request_id", request_state.request_id)
                            != request_state.request_id
                        ):
                            session.closed = True
                            session.upstream_control.reconnect_requested = True
                            session.upstream_control.retire_after_drain = True
                            raise ProxyResponseError(
                                502,
                                openai_error(
                                    "bridge_continuity_persistence_failed",
                                    "The recovery checkpoint was consumed before dispatch; retry the request.",
                                ),
                            )
                    if (
                        request_state.proxy_injected_previous_response_id
                        and request_state.previous_response_id is not None
                        and (
                            request_state.previous_response_id in session.denied_proxy_injected_anchor_ids
                            or request_state.denied_proxy_injected_anchor_fence_was_already_denied
                            or _http_bridge_denied_anchor_fence_advanced(self, request_state)
                        )
                    ):
                        _record_continuity_fail_closed(
                            surface="http_bridge",
                            reason="denied_proxy_anchor_before_dispatch",
                            previous_response_id=request_state.previous_response_id,
                            session_id=request_state.session_id,
                            upstream_error_code="previous_response_not_found",
                        )
                        # The fence sits above the pending-request enqueue and
                        # the upstream send, so this refusal is proven to be
                        # ours rather than an upstream transport failure. Say
                        # so on the exception: without the flag the native
                        # Codex lifecycle aborts the committed body with no
                        # terminal event and the client sees an empty 200
                        # (issue #2364).
                        raise ProxyResponseError(
                            502,
                            openai_error(
                                "stream_incomplete",
                                "The previous response anchor was rejected upstream; retry the request.",
                            ),
                            local_pre_dispatch_refusal=True,
                        )
                    if (
                        request_state.verified_stale_anchor_replay
                        and request_state.verified_stale_anchor_retry_circuit_generation_captured
                    ):
                        circuit_key = request_state.verified_stale_anchor_retry_circuit_key
                        claim_outcome: bool | None = False
                        if circuit_key is not None:
                            claim_outcome = await self._claim_http_bridge_retry_circuit_generation(
                                key=circuit_key,
                                captured=request_state.verified_stale_anchor_retry_circuit_generation_captured,
                                generation=request_state.verified_stale_anchor_retry_circuit_generation,
                            )
                        generation_claimed = claim_outcome is True
                        if not generation_claimed:
                            remote_probe_holds_lease = False
                            if claim_outcome is False and circuit_key is not None:
                                remote_probe_holds_lease = await self._http_bridge_claim_miss_shows_remote_probe(
                                    circuit_key,
                                    request_state.verified_stale_anchor_retry_circuit_generation,
                                )
                            # The block lives on the source hard key: this
                            # replacement session's own unique key never has a
                            # circuit, and the source key's cooldown alone is
                            # already zero during its half-open lease.
                            (
                                suppressed_block_seconds,
                                suppressed_block_reason,
                            ) = await self._http_bridge_precreated_retry_block_for_key(
                                circuit_key or session.key,
                                assume_remote_half_open_lease=remote_probe_holds_lease,
                            )
                            suppressed_retry_after_seconds = max(1, math.ceil(suppressed_block_seconds))
                            _log_http_bridge_event(
                                "stale_anchor_replay_generation_suppressed",
                                circuit_key or session.key,
                                account_id=session.account.id,
                                model=session.request_model,
                                detail="circuit_generation_advanced_before_dispatch_claim",
                                cache_key_family=(circuit_key or session.key).affinity_kind,
                                model_class=(
                                    _extract_model_class(session.request_model) if session.request_model else None
                                ),
                            )
                            # Like the denied-anchor fence above, this check
                            # runs before the pending-request enqueue and the
                            # upstream send, so the replay never left the
                            # proxy. Mark it as our own refusal so a native
                            # Codex client gets the 503 instead of an empty
                            # 200 (issue #2388).
                            raise ProxyResponseError(
                                503,
                                openai_error(
                                    "upstream_request_timeout",
                                    _http_bridge_retry_circuit_suppression_message(
                                        suppressed_block_reason, suppressed_retry_after_seconds
                                    ),
                                ),
                                retry_after_seconds=suppressed_retry_after_seconds,
                                local_pre_dispatch_refusal=True,
                            )
                    owner_authorization = await self._fresh_http_bridge_owner_authorization(session)
                    _ensure_http_bridge_session_owner_authorized(session, owner_authorization)
                    if request_state.operation_rebind_required or (
                        request_state.operation_id is not None
                        and (
                            operation_has_owner_binding
                            or (
                                callable(record_operation)
                                and session.durable_session_id is not None
                                and session.durable_owner_epoch is not None
                            )
                        )
                        and (
                            not request_state.operation_registered
                            or request_state.operation_session_id != session.durable_session_id
                            or request_state.operation_owner_epoch != session.durable_owner_epoch
                        )
                    ):
                        session.closed = True
                        session.upstream_control.reconnect_requested = True
                        session.upstream_control.retire_after_drain = True
                        _record_continuity_fail_closed(
                            surface="http_bridge",
                            reason="operation_binding_missing_before_dispatch",
                            previous_response_id=request_state.previous_response_id,
                            session_id=request_state.session_id,
                            upstream_error_code="bridge_continuity_persistence_failed",
                        )
                        raise ProxyResponseError(
                            502,
                            openai_error(
                                "bridge_continuity_persistence_failed",
                                "Response operation continuity could not be persisted; retry the request.",
                            ),
                        )
                    async with session.pending_lock:
                        session.pending_requests.append(request_state)
                        session.admission_waiter_count = max(0, session.admission_waiter_count - 1)
                        admission_waiter_registered = False
                    request_enqueued = True

                    def mark_upstream_send_started() -> None:
                        nonlocal upstream_send_started
                        # The helper invokes this only after the final frame
                        # size preflight. A payload_too_large rejection must
                        # therefore remain proven pre-dispatch so cleanup can
                        # roll back a newly-created operation.
                        upstream_send_started = True

                    try:
                        await _send_http_bridge_request_text_with_archive_id(
                            session,
                            request_state,
                            text_data,
                            on_send_started=mark_upstream_send_started,
                            clock=clock,
                        )
                    except BaseException as exc:
                        request_state.recovery_attempt_dispatched = upstream_send_started
                        request_state.operation_dispatched = (
                            request_state.operation_id is not None and upstream_send_started
                        )
                        # Publish retirement while lifecycle ownership is still
                        # held; a gate waiter must never reuse an ambiguously sent
                        # response.create socket between unlock and cleanup.
                        session.closed = True
                        session.upstream_control.reconnect_requested = True
                        session.upstream_control.retire_after_drain = True
                        if isinstance(exc, UpstreamWebSocketTransportError):
                            if is_upstream_message_too_big_close_code(exc.close_code):
                                peer_close_code = exc.close_code
                                async with session.pending_lock:
                                    attributed_peer_rejection = (
                                        len(session.pending_requests) == 1
                                        and session.pending_requests[0] is request_state
                                        and _websocket_unacknowledged_dispatch(
                                            request_state, send_attempted=upstream_send_started
                                        )
                                    )
                            if (
                                peer_close_code is not None
                                or exc.error_code == UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE
                            ):
                                session.send_settlement_claimed = asyncio.Event()
                        raise
                    request_state.recovery_attempt_dispatched = True
                    request_state.operation_dispatched = request_state.operation_id is not None
                    session.last_used_at = clock.monotonic()
                except BaseException as exc:
                    if recovery_receipt is not None and not upstream_send_started:
                        if isinstance(exc, asyncio.CancelledError):
                            session.closed = True
                            session.upstream_control.reconnect_requested = True
                            session.upstream_control.retire_after_drain = True
                        rollback_cancellation: asyncio.CancelledError | None = None
                        async with session.recovery_alias_lock:
                            try:
                                (
                                    rolled_back,
                                    rollback_cancellation,
                                ) = await _rollback_http_bridge_recovery_turn_state_registration(
                                    self,
                                    recovery_receipt,
                                )
                            except Exception:
                                rolled_back = False
                                logger.warning(
                                    "Failed to roll back HTTP bridge recovery alias before dispatch",
                                    exc_info=True,
                                )
                            if not rolled_back:
                                session.closed = True
                                session.upstream_control.reconnect_requested = True
                                session.upstream_control.retire_after_drain = True
                                _record_continuity_fail_closed(
                                    surface="http_bridge",
                                    reason="recovery_alias_rollback_failed",
                                    previous_response_id=request_state.previous_response_id,
                                    session_id=request_state.session_id,
                                    upstream_error_code="bridge_continuity_persistence_failed",
                                )
                        if rollback_cancellation is not None:
                            session.closed = True
                            session.upstream_control.reconnect_requested = True
                            session.upstream_control.retire_after_drain = True
                            raise rollback_cancellation
                    raise
        except ProxyResponseError:

            async def cleanup_rejection() -> None:
                await self._cleanup_http_bridge_submit_interruption(
                    session,
                    request_state=request_state,
                    gate_acquired=gate_acquired,
                    request_enqueued=request_enqueued,
                    counted_in_queue=True,
                    admission_waiter_registered=admission_waiter_registered,
                )
                if not session.upstream_close_attempted:
                    await self._retire_http_bridge_after_drain_if_ready(session)

            # A cancellation during create-lease release must not skip the
            # remaining idle-stream release or retirement of a rejected owner.
            cleanup_task = scheduler_for(self).create_task(cleanup_rejection())
            cancellation = None
            try:
                _, cancellation = await _await_task_deferring_cancellation(cleanup_task)
            except Exception:
                # The client must still receive the mapped authorization error.
                logger.warning("Failed to clean up rejected HTTP bridge submit", exc_info=True)
            if cancellation is not None:
                raise cancellation
            raise
        except asyncio.CancelledError as cancellation:
            cleanup_task = scheduler_for(self).create_task(
                self._cleanup_http_bridge_submit_interruption(
                    session,
                    request_state=request_state,
                    gate_acquired=gate_acquired,
                    request_enqueued=request_enqueued,
                    counted_in_queue=True,
                    admission_waiter_registered=admission_waiter_registered,
                )
            )
            try:
                await _await_task_deferring_cancellation(cleanup_task)
            except Exception:
                logger.warning("Failed to clean up cancelled HTTP bridge submit", exc_info=True)
            if session.upstream_control.retire_after_drain and not session.upstream_close_attempted:
                retire_task = scheduler_for(self).create_task(self._retire_http_bridge_after_drain_if_ready(session))
                try:
                    await _await_task_deferring_cancellation(retire_task)
                except Exception:
                    logger.warning("Failed to retire cancelled HTTP bridge recovery", exc_info=True)
            raise cancellation
        except Exception as exc:
            _log_http_bridge_event(
                "send_failure",
                session.key,
                account_id=session.account.id,
                model=session.request_model,
                detail=str(exc) or None,
                cache_key_family=session.key.affinity_kind,
                model_class=_extract_model_class(session.request_model) if session.request_model else None,
            )
            # send_text may fail after the complete response.create frame was
            # handed to the kernel. Never reconnect-and-resend from this path;
            # only failures proven to precede dispatch may be replayed.
            error_code = exc.error_code if isinstance(exc, UpstreamWebSocketTransportError) else "stream_incomplete"
            failure_error_message = str(exc) or "Upstream websocket closed before response.completed"
            if attributed_peer_rejection:
                error_code = "payload_too_large"
                failure_error_message = upstream_websocket_payload_too_large_message()
            # An image-bearing send that may already be executing upstream
            # must never be auto-retried; the caller needs the duplicate risk
            # stated in the error it receives.
            ambiguous_image_send = error_code != "payload_too_large" and _http_bridge_image_send_is_ambiguous(
                request_state
            )
            if ambiguous_image_send:
                failure_error_message = _http_bridge_ambiguous_image_warning(failure_error_message)
            # Liveness expiry and local network loss are transport failures,
            # not evidence against the selected account. Keep this in sync
            # with the reader path's shared provenance classification.
            account_neutral = peer_close_code is not None or is_account_neutral_websocket_error_code(error_code)
            if error_code == UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE or (
                peer_close_code is not None and not attributed_peer_rejection
            ):
                # The sender claimed ownership beside the failing send while
                # holding lifecycle_lock. It therefore owns the entire session
                # deque, including older in-flight requests; settling only this
                # request would strand its siblings after the reader yields.
                # Publish the cleanup task before the first await after the
                # claim. Shielding it makes cancellation wait for settlement,
                # so the claim can never outlive its exactly-once owner.
                settlement_task = scheduler_for(self).create_task(
                    _settle_claimed_http_bridge_send_failure(
                        self,
                        session,
                        failed_request_state=request_state,
                        error_code=error_code,
                        error_message=str(exc) or "Upstream websocket closed before response.completed",
                        upstream_close_code=peer_close_code,
                    ),
                    name="http-bridge-send-settlement",
                )
                _, settlement_cancellation = await _await_task_deferring_cancellation(settlement_task)
                if session.send_settlement_claimed is not None:
                    session.send_settlement_claimed.set()
                if settlement_cancellation is not None:
                    raise settlement_cancellation
            else:

                async def settle_current_request() -> None:
                    nonlocal error_code, failure_error_message
                    # Once the operation-tagged frame has been handed to the
                    # socket, the transport exception is ambiguous: upstream may
                    # have accepted it even though this worker saw no
                    # acknowledgement. Persist UNKNOWN under the owner fence
                    # before cleanup can retire the closed session and release
                    # that fence.
                    #
                    # A deterministic peer rejection (close 1009 before the frame
                    # was parsed) is excluded: nothing was accepted, so there is
                    # no ambiguity to reconcile and the terminal 400 must not be
                    # rewritten into a retryable 502. The row still needs its
                    # explicit-failure terminal, otherwise it would linger as
                    # submitted and fence the next identical attempt behind a
                    # 503 upstream_operation_status_unknown; ``record_operation``
                    # rebinds a later attempt off a failed row.
                    if (
                        request_state.operation_dispatched
                        and request_state.operation_registered
                        and request_state.operation_id is not None
                        and session.durable_session_id is not None
                        and session.durable_owner_epoch is not None
                    ):
                        if error_code == "payload_too_large":
                            try:
                                rejected = await self._durable_bridge.mark_operation_rejected(
                                    operation_id=request_state.operation_id,
                                    session_id=session.durable_session_id,
                                    instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                                    owner_epoch=session.durable_owner_epoch,
                                    recovery_checkpoint=_http_bridge_unclaimed_recovery_checkpoint(request_state),
                                )
                            except Exception:
                                rejected = False
                                logger.warning(
                                    "Failed to mark rejected HTTP bridge operation operation_id=%s",
                                    request_state.operation_id,
                                    exc_info=True,
                                )
                            if not rejected:
                                # Keep the peer's terminal 400. An unchanged
                                # ledger must continue fencing identical sends.
                                _record_continuity_fail_closed(
                                    surface="http_bridge",
                                    reason="peer_rejection_persistence_failed",
                                    previous_response_id=request_state.previous_response_id,
                                    session_id=request_state.session_id,
                                    upstream_error_code=error_code,
                                )
                                failure_error_message += (
                                    " The bridge could not record the rejection; "
                                    "an identical submission may still be blocked."
                                )
                        else:
                            mark_operation_unknown = getattr(self._durable_bridge, "mark_operation_unknown", None)
                            marked_unknown = False
                            if callable(mark_operation_unknown):
                                try:
                                    marked_unknown = await mark_operation_unknown(
                                        operation_id=request_state.operation_id,
                                        session_id=session.durable_session_id,
                                        instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                                        owner_epoch=session.durable_owner_epoch,
                                    )
                                except Exception:
                                    logger.warning(
                                        "Failed to mark ambiguous HTTP bridge operation UNKNOWN operation_id=%s",
                                        request_state.operation_id,
                                        exc_info=True,
                                    )
                            if not marked_unknown:
                                request_state.operation_registered = False
                                request_state.operation_session_id = None
                                request_state.operation_owner_epoch = None
                                error_code = "bridge_continuity_persistence_failed"
                                failure_error_message = (
                                    "Ambiguous response operation could not be persisted; retry the request."
                                )
                                if ambiguous_image_send:
                                    # A persistence failure must not silently drop the
                                    # duplicate-execution warning: the caller still
                                    # cannot safely auto-retry this request.
                                    failure_error_message = _http_bridge_ambiguous_image_warning(failure_error_message)
                                _record_continuity_fail_closed(
                                    surface="http_bridge",
                                    reason="ambiguous_operation_unknown_persistence_failed",
                                    previous_response_id=request_state.previous_response_id,
                                    session_id=request_state.session_id,
                                    upstream_error_code=error_code,
                                )
                    # This failure is handled before the downstream generator
                    # reaches its queue-consumer loop.  A late send may already
                    # have filled the finite queue from the upstream reader; make
                    # terminal cleanup fail closed instead of waiting forever for
                    # a consumer that will never start.
                    _revoke_http_bridge_event_queue(request_state)
                    cleanup_failed = False
                    try:
                        await self._cleanup_http_bridge_submit_interruption(
                            session,
                            request_state=request_state,
                            gate_acquired=gate_acquired,
                            request_enqueued=request_enqueued,
                            counted_in_queue=True,
                            admission_waiter_registered=admission_waiter_registered,
                        )
                    except Exception:
                        if not attributed_peer_rejection:
                            raise
                        cleanup_failed = True
                        logger.warning(
                            "HTTP bridge rejected send cleanup failed; finalizing the request", exc_info=True
                        )
                        # Interruption cleanup normally removes this request
                        # before releasing its resources. If that cleanup
                        # raised, still give the finalizer exactly one owner.
                        async with session.pending_lock:
                            if request_state in session.pending_requests:
                                session.pending_requests.remove(request_state)
                                session.queued_request_count = max(0, session.queued_request_count - 1)
                    await self._fail_pending_websocket_requests(
                        account=session.account,
                        account_id_value=session.account.id,
                        pending_requests=deque([request_state]),
                        pending_lock=fast_lock(),
                        error_code=error_code,
                        error_message=failure_error_message,
                        api_key=None,
                        response_create_gate=session.response_create_gate,
                        penalize_account=not account_neutral,
                    )
                    if cleanup_failed:
                        await _close_http_bridge_after_failed_send_settlement(self, session)
                        return
                    session.closed = True
                    try:
                        await session.upstream.close()
                    except Exception:
                        logger.debug("Failed to close HTTP bridge upstream websocket after send failure", exc_info=True)

                if attributed_peer_rejection:
                    settlement_task = scheduler_for(self).create_task(
                        settle_current_request(), name="http-bridge-rejected-send-settlement"
                    )
                    _, settlement_cancellation = await _await_task_deferring_cancellation(settlement_task)
                    if session.send_settlement_claimed is not None:
                        session.send_settlement_claimed.set()
                    if settlement_cancellation is not None:
                        raise settlement_cancellation
                else:
                    await settle_current_request()
            if error_code == "payload_too_large":
                # Deterministic peer rejection (websocket close 1009). This is
                # a client payload error, so the envelope carries param the way
                # every other invalid_request_error 400 does; clients read
                # error.param to locate the offending request field.
                raise ProxyResponseError(
                    400,
                    openai_error(
                        error_code,
                        failure_error_message,
                        "invalid_request_error",
                        param="input",
                    ),
                ) from exc
            # For ambiguous failures, raise 502 so the client can retry with
            # previous_response_id intact.  Returning 400
            # previous_response_not_found causes the client to drop
            # previous_response_id and resend the full conversation
            # history, inflating per-turn context by ~20x.
            raise ProxyResponseError(
                502,
                openai_error(error_code, failure_error_message),
            ) from exc

    async def _maybe_prewarm_http_bridge_session(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        request_state: _WebSocketRequestState,
        text_data: str,
    ) -> None:
        clock = clock_for(self)
        settings = _service_get_settings()
        if not session.codex_session or session.prewarmed or request_state.previous_response_id is not None:
            request_state.prewarm_status = request_state.prewarm_status or "not_applicable"
            return
        # M3 codex prewarm: the switch is dashboard-managed, and it reaches this
        # path through the request-bound overlay already applied by
        # ``_service_get_settings()`` above (the field is in
        # ``DASHBOARD_OVERRIDE_SETTINGS``, and the entry-point middleware bound
        # the snapshot once for this request). Resolving it is therefore a plain
        # memory read that adds neither a settings read nor an ``await`` -- here
        # or, more importantly, under ``prewarm_lock`` below, where a cache
        # refresh could run a DB query and suspend (issues #1971 and #1972
        # wedged every keyed submit on exactly that pattern).
        if not _http_bridge_prewarm_enabled(settings):
            request_state.prewarm_status = "not_applicable"
            return
        prewarm_lock = session.prewarm_lock
        if prewarm_lock is None:
            request_state.prewarm_status = "skipped"
            _record_http_bridge_prewarm_outcome(outcome="skipped")
            return
        # Build the warm-up outside the lock. It is a pure function of
        # ``text_data``, so the locked body gets the same answer, and this keeps
        # a parse of a possibly large payload off the critical section.
        warmup_text = _build_http_bridge_prewarm_text(text_data)
        # The two settings readers the locked body reaches -- the admission
        # gate's account caps/tunables and the reconnect the timeout path takes
        # -- get this one row instead of reading it themselves, so neither
        # awaits the settings cache while ``prewarm_lock`` is held. A refresh
        # behind that read runs a DB query under a process-global lock; one
        # stalled query would then hold this session's prewarm lock and stall
        # every later turn on it (issues #1971 and #1972). A payload with no
        # warm-up to send reaches neither reader, so it resolves nothing and
        # reads nothing, exactly as before the snapshot existed.
        dashboard_settings: DashboardSettings | None = None
        if warmup_text is not None:
            settings_cache = _service_get_settings_cache()
            try:
                dashboard_settings = await settings_cache.get()
            except Exception:  # noqa: BLE001 - a prewarm must never fail a servable request
                # The same fallback the request entry point's dashboard-overrides
                # middleware applies to this row: prefer the last one this replica
                # loaded. With no row at all the prewarm is skipped rather than run
                # without a snapshot, which would put the read back under the lock.
                dashboard_settings = settings_cache.cached_row()
                logger.warning(
                    "HTTP bridge prewarm settings snapshot unavailable; %s",
                    "using the last loaded dashboard values"
                    if dashboard_settings is not None
                    else "skipping the prewarm",
                    exc_info=True,
                )
            if dashboard_settings is None:
                request_state.prewarm_status = "skipped"
                _record_http_bridge_prewarm_outcome(outcome="skipped")
                return
        async with prewarm_lock:
            if session.prewarmed:
                request_state.prewarm_status = "skipped"
                _record_http_bridge_prewarm_outcome(outcome="skipped")
                return
            session.prewarmed = True
            if warmup_text is None:
                request_state.prewarm_status = "skipped"
                _record_http_bridge_prewarm_outcome(outcome="skipped")
                return

            prewarm_started_at = clock.monotonic()
            event_queue_revoked = asyncio.Event()
            warmup_state = _WebSocketRequestState(
                request_id=f"http_prewarm_{uuid4().hex}",
                model=request_state.model,
                context_dispatch=request_state.context_dispatch,
                # A prewarm is not the real request: it must never record
                # history participation.
                record_context_participation=False,
                service_tier=request_state.service_tier,
                reasoning_effort=request_state.reasoning_effort,
                api_key_reservation=None,
                started_at=clock.monotonic(),
                thread_affinity_last_touch_at=clock.monotonic(),
                api_key_reservation_last_touch_at=clock.monotonic(),
                requested_service_tier=request_state.requested_service_tier,
                actual_service_tier=request_state.actual_service_tier,
                awaiting_response_created=True,
                event_queue=_HTTPBridgeLiveEventQueue(
                    maxsize=0,
                    max_bytes=_HTTP_BRIDGE_LIVE_EVENT_QUEUE_REQUEST_BYTES,
                    revoked=event_queue_revoked,
                    scheduler=scheduler_for(self),
                ),
                event_queue_revoked=event_queue_revoked,
                transport=_REQUEST_TRANSPORT_HTTP,
                request_text=warmup_text,
                skip_request_log=True,
            )
            gate_acquired = False
            request_enqueued = False
            warmup_send_started = False
            local_delivery_failure = False
            try:
                event_queue = warmup_state.event_queue
                assert event_queue is not None
                await self._acquire_request_state_response_create_admission(
                    warmup_state,
                    response_create_gate=session.response_create_gate,
                    account_id=session.account.id,
                    surface="http_bridge_prewarm",
                    bridge_session=session,
                    dashboard_settings=dashboard_settings,
                )
                gate_acquired = True
                async with session.lifecycle_lock:
                    current_session = session
                    http_bridge_sessions = getattr(self, "_http_bridge_sessions", None)
                    bridge_lock = getattr(self, "_http_bridge_lock", None)
                    if bridge_lock is not None:
                        async with bridge_lock:
                            if http_bridge_sessions is not None:
                                current_session = http_bridge_sessions.get(session.key)
                    elif http_bridge_sessions is not None:
                        current_session = http_bridge_sessions.get(session.key)
                    session_replaced = current_session is not session
                    replies_uncorrelated = session.replies_uncorrelated(warmup_state)
                    if session.closed or session_replaced or replies_uncorrelated:
                        if replies_uncorrelated:
                            session.retire_uncorrelated_socket()
                        _log_http_bridge_event(
                            "submit_on_closed",
                            session.key,
                            account_id=session.account.id,
                            model=session.request_model,
                            detail=(
                                "prewarm_session_retired_after_admission"
                                if session.closed
                                else "prewarm_replies_uncorrelated_after_admission"
                                if replies_uncorrelated
                                else "prewarm_session_replaced_after_admission"
                            ),
                            cache_key_family=session.key.affinity_kind,
                            model_class=_extract_model_class(session.request_model) if session.request_model else None,
                        )
                        session.prewarmed = False
                        _revoke_http_bridge_event_queue(warmup_state)
                        await self._cleanup_http_bridge_submit_interruption(
                            session,
                            request_state=warmup_state,
                            gate_acquired=gate_acquired,
                            request_enqueued=request_enqueued,
                            counted_in_queue=False,
                        )
                        gate_acquired = False
                        return
                    owner_authorization = await self._fresh_http_bridge_owner_authorization(session)
                    _ensure_http_bridge_session_owner_authorized(session, owner_authorization)
                    async with session.pending_lock:
                        session.pending_requests.append(warmup_state)
                    request_enqueued = True
                    warmup_send_started = True
                    await _send_http_bridge_request_text_with_archive_id(
                        session, warmup_state, warmup_text, clock=clock
                    )
                while True:
                    try:
                        event_block = await scheduler_for(self).wait_for(
                            event_queue.get(),
                            timeout=_prewarm_response_timeout_seconds(),
                        )
                    except asyncio.TimeoutError:
                        request_state.prewarm_latency_ms = int(max(0.0, clock.monotonic() - prewarm_started_at) * 1000)
                        request_state.prewarm_status = "timeout"
                        _record_http_bridge_prewarm_outcome(outcome="timeout")
                        logger.warning(
                            "HTTP bridge prewarm timed out request_id=%s model=%s",
                            request_state.request_id,
                            request_state.model,
                        )
                        session.prewarmed = False
                        _revoke_http_bridge_event_queue(warmup_state)
                        try:
                            # The warmup request has already been sent upstream.  Close/reconnect the
                            # socket while the warmup state is still attached so any late warmup
                            # response cannot be assigned to the next visible request on this session.
                            await self._reconnect_http_bridge_session(
                                session,
                                request_state=request_state,
                                restart_reader=True,
                                require_same_account=is_http_bridge_account_neutral_replay(
                                    kind=session.key.affinity_kind,
                                    key=session.key.affinity_key,
                                ),
                                dashboard_settings=dashboard_settings,
                            )
                        except Exception:
                            session.closed = True
                            raise
                        finally:
                            async with session.pending_lock:
                                if warmup_state in session.pending_requests:
                                    session.pending_requests.remove(warmup_state)
                            discard = getattr(warmup_state.event_queue, "discard", None)
                            if callable(discard):
                                discard()
                            self._cancel_request_state_api_key_reservation_heartbeat(warmup_state)
                            if gate_acquired:
                                await _release_websocket_response_create_gate(
                                    warmup_state,
                                    session.response_create_gate,
                                    scheduler=scheduler_for(self),
                                )
                        return
                    if event_block is None:
                        budget_exceeded = getattr(event_queue, "budget_exceeded", None)
                        if budget_exceeded is not None and budget_exceeded.is_set():
                            # A budget-revoked prewarm queue uses the normal
                            # EOS sentinel to cross the queue boundary. Treat
                            # it as a local delivery failure so cleanup fences
                            # the socket before any sibling reuses it.
                            local_delivery_failure = True
                            raise ProxyResponseError(
                                502,
                                openai_error(
                                    "upstream_unavailable",
                                    "HTTP responses session bridge prewarm failed",
                                ),
                            )
                        break
                    payload = parse_sse_data_json(event_block)
                    event = parse_sse_event(event_block)
                    event_type = _event_type_from_payload(event, payload)
                    if event_type in {"response.failed", "response.incomplete", "error"}:
                        async with session.pending_lock:
                            local_delivery_failure = warmup_state in session.pending_requests
                        raise ProxyResponseError(
                            502,
                            openai_error(
                                "upstream_unavailable",
                                "HTTP responses session bridge prewarm failed",
                            ),
                        )
                session.last_used_at = clock.monotonic()
                request_state.prewarm_latency_ms = int(max(0.0, session.last_used_at - prewarm_started_at) * 1000)
                request_state.prewarm_status = "success"
                _record_http_bridge_prewarm_outcome(outcome="success")
            except ProxyResponseError as exc:
                error = _parse_openai_error(exc.payload)
                code = _normalize_error_code(error.code if error else None, error.type if error else None)
                _revoke_http_bridge_event_queue(warmup_state)
                if local_delivery_failure and warmup_send_started:
                    # The warmup request was sent upstream and lost output locally
                    # before upstream terminated. Fence the socket so a late
                    # warmup terminal cannot claim a sibling on this session.
                    session.closed = True
                    session.upstream_control.reconnect_requested = True
                    session.upstream_control.retire_after_drain = True
                await self._cleanup_http_bridge_submit_interruption(
                    session,
                    request_state=warmup_state,
                    gate_acquired=gate_acquired,
                    request_enqueued=request_enqueued,
                    counted_in_queue=False,
                )
                if (
                    local_delivery_failure
                    and warmup_send_started
                    and session.upstream_control.retire_after_drain
                    and not session.upstream_close_attempted
                ):
                    await self._retire_http_bridge_after_drain_if_ready(session)
                if is_local_overload_error_code(code):
                    session.prewarmed = False
                    request_state.prewarm_latency_ms = int(max(0.0, clock.monotonic() - prewarm_started_at) * 1000)
                    request_state.prewarm_status = "skipped"
                    _record_http_bridge_prewarm_outcome(outcome="skipped")
                    return
                session.prewarmed = False
                request_state.prewarm_latency_ms = int(max(0.0, clock.monotonic() - prewarm_started_at) * 1000)
                request_state.prewarm_status = "error"
                _record_http_bridge_prewarm_outcome(outcome="error")
                raise
            except BaseException:
                _revoke_http_bridge_event_queue(warmup_state)
                if warmup_send_started:
                    session.closed = True
                    session.upstream_control.reconnect_requested = True
                    session.upstream_control.retire_after_drain = True
                session.prewarmed = False
                request_state.prewarm_latency_ms = int(max(0.0, clock.monotonic() - prewarm_started_at) * 1000)
                request_state.prewarm_status = "error"
                _record_http_bridge_prewarm_outcome(outcome="error")
                cleanup_task = scheduler_for(self).create_task(
                    self._cleanup_http_bridge_submit_interruption(
                        session,
                        request_state=warmup_state,
                        gate_acquired=gate_acquired,
                        request_enqueued=request_enqueued,
                        counted_in_queue=False,
                    )
                )
                await _await_task_deferring_cancellation(cleanup_task)
                if (
                    warmup_send_started
                    and session.upstream_control.retire_after_drain
                    and not session.upstream_close_attempted
                ):
                    retire_task = scheduler_for(self).create_task(
                        self._retire_http_bridge_after_drain_if_ready(session)
                    )
                    await _await_task_deferring_cancellation(retire_task)
                raise

    async def _cleanup_http_bridge_submit_interruption(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        request_state: _WebSocketRequestState,
        gate_acquired: bool,
        request_enqueued: bool,
        counted_in_queue: bool,
        admission_waiter_registered: bool = False,
        discard_event_queue: bool = True,
    ) -> None:
        retire_closed_session = False
        cleanup_error: BaseException | None = None
        deferred_cancellation: asyncio.CancelledError | None = None

        def _capture_cleanup_failure(exc: BaseException) -> None:
            nonlocal cleanup_error, deferred_cancellation
            if isinstance(exc, asyncio.CancelledError):
                if deferred_cancellation is None:
                    deferred_cancellation = exc
            elif cleanup_error is None:
                cleanup_error = exc

        async def _detach_pending_locked() -> None:
            nonlocal retire_closed_session
            async with session.pending_lock:
                if request_enqueued and request_state in session.pending_requests:
                    session.note_unanswered_send(request_state)
                    session.pending_requests.remove(request_state)
                if counted_in_queue:
                    session.queued_request_count = max(0, session.queued_request_count - 1)
                if admission_waiter_registered or request_state.admission_waiter_preregistered:
                    session.admission_waiter_count = max(0, session.admission_waiter_count - 1)
                    request_state.admission_waiter_preregistered = False
                retire_closed_session = session.closed and session.admission_waiter_count == 0

        try:
            pending_lock_cancellation = await _await_cleanup_deferring_cancellation(
                _detach_pending_locked(),
                scheduler=scheduler_for(self),
            )
        except BaseException as exc:
            _capture_cleanup_failure(exc)
        else:
            if pending_lock_cancellation is not None:
                _capture_cleanup_failure(pending_lock_cancellation)

        try:
            try:
                if request_enqueued and discard_event_queue:
                    # Submit interruption is an irrevocable loss of downstream
                    # ownership: the stream generator never gets a chance to consume
                    # this queue. Revoke late producers and release any unread byte
                    # reservations before the request state becomes unreachable.
                    # The gated recovery-fallback path keeps the attached queue
                    # alive (``discard_event_queue=False``) so its caller can still
                    # publish the fail-closed ``stream_incomplete`` terminal event.
                    _revoke_http_bridge_event_queue(request_state)
                    event_queue = request_state.event_queue
                    discard = getattr(event_queue, "discard", None)
                    if callable(discard):
                        discard()
                if (
                    request_state.recovery_attempt_fingerprint is not None
                    and not request_state.recovery_attempt_claimed
                    and not request_state.recovery_attempt_dispatched
                    and session.durable_session_id is not None
                    and session.durable_owner_epoch is not None
                ):
                    rollback_recovery_attempt = getattr(
                        self._durable_bridge, "rollback_recovery_attempt_before_dispatch", None
                    )
                    if callable(rollback_recovery_attempt):
                        try:
                            await _call_with_supported_optional_kwargs(
                                rollback_recovery_attempt,
                                optional_kwargs={},
                                session_id=session.durable_session_id,
                                api_key_id=session.key.api_key_id,
                                instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                                owner_epoch=session.durable_owner_epoch,
                                request_fingerprint=request_state.recovery_attempt_fingerprint,
                            )
                        except asyncio.CancelledError as cancellation:
                            _capture_cleanup_failure(cancellation)
                        except Exception:
                            logger.warning(
                                "Failed to roll back pre-dispatch HTTP bridge recovery checkpoint request_id=%s",
                                request_state.request_id,
                                exc_info=True,
                            )
                if (
                    (request_state.operation_created or request_state.operation_rebound)
                    and request_state.operation_registered
                    and request_state.operation_id is not None
                    and not request_state.operation_dispatched
                ):
                    rollback_operation = getattr(self._durable_bridge, "rollback_operation_before_dispatch", None)
                    rolled_back = False
                    if (
                        callable(rollback_operation)
                        and session.durable_session_id is not None
                        and session.durable_owner_epoch is not None
                    ):
                        try:
                            rolled_back = bool(
                                await _call_with_supported_optional_kwargs(
                                    rollback_operation,
                                    optional_kwargs={
                                        "restore_rebound": request_state.operation_rebound,
                                        "rebound_from_session_id": request_state.operation_rebound_from_session_id,
                                        "rebound_from_account_id": request_state.operation_rebound_from_account_id,
                                        "rebound_from_model": request_state.operation_rebound_from_model,
                                        "rebound_from_parent_response_id": (
                                            request_state.operation_rebound_from_parent_response_id
                                        ),
                                        "rebound_from_request_text": request_state.operation_rebound_from_request_text,
                                        # Fence the refund against the exact
                                        # recovery generation this request's
                                        # rebind advanced. ``None`` for ordinary
                                        # (non-recovery) operations keeps the
                                        # base's unfenced pre-send cleanup.
                                        "expected_recovery_dispatch_count": (
                                            request_state.complete_transcript_recovery_expected_dispatch_count
                                        ),
                                        # Fence the refund to the claim token
                                        # this request's rebind committed, so a
                                        # stale cleanup cannot refund a
                                        # concurrent winner's generation even
                                        # when the generation counts match.
                                        # ``None`` for ordinary (non-recovery)
                                        # operations keeps the unfenced cleanup.
                                        "rebind_claim_id": (request_state.complete_transcript_recovery_rebind_claim_id),
                                    },
                                    operation_id=request_state.operation_id,
                                    session_id=session.durable_session_id,
                                    instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                                    owner_epoch=session.durable_owner_epoch,
                                )
                            )
                        except asyncio.CancelledError as cancellation:
                            rolled_back = False
                            _capture_cleanup_failure(cancellation)
                        except Exception:
                            rolled_back = False
                            logger.warning(
                                "Failed to roll back pre-dispatch HTTP bridge operation operation_id=%s",
                                request_state.operation_id,
                                exc_info=True,
                            )
                    if rolled_back:
                        request_state.operation_registered = False
                        request_state.operation_created = False
                        request_state.operation_session_id = None
                        request_state.operation_owner_epoch = None
                        if request_state.operation_rebound:
                            # The failed durable row was restored rather than
                            # deleted. Preserve its identity so a capacity/gate
                            # retry must rebind that exact fence before send.
                            request_state.operation_rebind_required = True
                            request_state.operation_rebound = False
                        else:
                            request_state.operation_id = None
                            request_state.operation_fingerprint = None
                            request_state.operation_parent_response_id = None
                    else:
                        # Rollback did not succeed (or was unavailable), so the
                        # durable row may still belong to the retired session. Clear
                        # active registration and require explicit rebinding before
                        # any replacement session can dispatch.
                        request_state.operation_registered = False
                        request_state.operation_created = False
                        request_state.operation_rebound = False
                        request_state.operation_rebind_required = True
            finally:
                if getattr(session, "pending_durable_session_release", False) or request_state in getattr(
                    session, "pending_durable_session_release_request_states", ()
                ):
                    try:
                        await _release_http_bridge_session_durable_lease(self, session, request_state=request_state)
                    except BaseException as exc:
                        _capture_cleanup_failure(exc)
        except BaseException as exc:
            _capture_cleanup_failure(exc)
        finally:
            try:
                self._cancel_request_state_api_key_reservation_heartbeat(request_state)
                if request_state.response_create_gate is not None:
                    if gate_acquired or request_state.response_create_gate_acquired:
                        await _release_websocket_response_create_gate(
                            request_state, session.response_create_gate, scheduler=scheduler_for(self)
                        )
                    else:
                        account_response_create_lease = request_state.account_response_create_lease
                        account_response_create_release = request_state.account_response_create_release
                        request_state.account_response_create_lease = None
                        request_state.account_response_create_release = None
                        try:
                            if (
                                account_response_create_lease is not None
                                and account_response_create_release is not None
                            ):
                                account_release_cancellation = await _await_cleanup_deferring_cancellation(
                                    account_response_create_release(account_response_create_lease),
                                    scheduler=scheduler_for(self),
                                )
                                if account_release_cancellation is not None:
                                    _capture_cleanup_failure(account_release_cancellation)
                        finally:
                            # The admission this request claimed is ours to hand
                            # back even when the account lease release raised or
                            # was cancelled.
                            if request_state.response_create_admission is not None:
                                request_state.response_create_admission.release()
                                request_state.response_create_admission = None
                            request_state.awaiting_response_created = False
                            request_state.response_create_gate = None
                            request_state.response_create_gate_acquired = False
                elif gate_acquired:
                    await _release_websocket_response_create_gate(
                        request_state, session.response_create_gate, scheduler=scheduler_for(self)
                    )
                elif (
                    not request_enqueued
                    and not request_state.response_create_gate_acquired
                    and request_state.response_id is None
                    and request_state.response_event_count == 0
                ):
                    request_state.awaiting_response_created = False
            except BaseException as exc:
                _capture_cleanup_failure(exc)
            finally:
                if request_state.claimed_half_open_generation > 0 and request_state.response_create_attempt_count == 0:
                    # A submit interrupted before its first upstream attempt still
                    # owns the half-open probe generation it claimed at admission.
                    # Return that exact lease here so gate or account cleanup
                    # failures cannot leave it stranded until it times out.
                    try:
                        released_claim = await self._release_http_bridge_retry_circuit_half_open(
                            session,
                            detail="probe_not_dispatched",
                            probe_owner=request_state,
                            expected_half_open_until=request_state.claimed_half_open_until,
                            expected_half_open_generation=request_state.claimed_half_open_generation,
                        )
                    except asyncio.CancelledError as cancellation:
                        _capture_cleanup_failure(cancellation)
                    except Exception:
                        logger.warning(
                            "Failed to release the HTTP bridge retry-circuit probe claim after submit interruption",
                            exc_info=True,
                        )
                    else:
                        if released_claim:
                            request_state.claimed_half_open_until = 0.0
                            request_state.claimed_half_open_generation = 0
                            request_state.claimed_half_open_episode = None
                if retire_closed_session:
                    try:
                        await self._retire_stale_pending_http_bridge_session(
                            session,
                            detail="last_admission_waiter_cancelled",
                            response_events_seen=max(
                                request_state.response_event_count,
                                int(
                                    request_state.response_id is not None
                                    or request_state.latency_response_created_ms is not None
                                ),
                            ),
                            # The session was already closed when the last admission
                            # waiter cancelled; its reader is gone, so post-suspension
                            # liveness signals cannot make it serviceable again.
                            allow_liveness_revive=False,
                        )
                    except BaseException as exc:
                        _capture_cleanup_failure(exc)
                try:
                    await self._maybe_release_idle_http_bridge_session_lease(session)
                except BaseException as exc:
                    _capture_cleanup_failure(exc)
        if cleanup_error is not None:
            raise cleanup_error
        if deferred_cancellation is not None:
            raise deferred_cancellation

    async def _http_bridge_reacquire_snapshot(
        self: Any,
        session: "_HTTPBridgeSession",
    ) -> _HTTPBridgeReacquireSnapshot:
        """Resolve all reacquire settings from one row BEFORE pending_lock.

        Keyed and unkeyed warm sessions must use the dashboard's effective
        caps, just like initial selection. Omitting caps here makes the
        balancer silently fall back to the startup limit. Resolving settings
        under pending_lock can wedge session cleanup on a DB read (#1971).
        """
        dashboard_settings = await _service_get_settings_cache().get()
        return _HTTPBridgeReacquireSnapshot(
            concurrency_caps=effective_account_concurrency_caps(dashboard_settings),
            fair_share_threshold_pct=(
                _api_key_fair_share_threshold_pct_from_settings(dashboard_settings)
                if session.key.api_key_id is not None
                else 0
            ),
            routing_tunables=effective_routing_tunables(dashboard_settings),
        )

    async def _fresh_http_bridge_owner_authorization(
        self: Any,
        session: "_HTTPBridgeSession",
    ) -> OwnerAuthorization:
        # Final dispatch reads stay under lifecycle_lock so a reconnect cannot
        # switch the owner between authorization and upstream send.
        return await _load_owner_authorization(
            self,
            session.account.id,
            timeout_seconds=_HTTP_BRIDGE_OWNER_AUTHORIZATION_TIMEOUT_SECONDS,
            surface="HTTP bridge",
        )

    async def _ensure_http_bridge_session_stream_lease_locked(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        snapshot: _HTTPBridgeReacquireSnapshot | None,
        request_state: _WebSocketRequestState | None = None,
        owner_authorization: OwnerAuthorization | None = None,
    ) -> None:
        """Reacquire the account stream lease for a session idled between turns.

        Callers hold ``session.pending_lock`` and pass the snapshot resolved
        before acquiring it. ``None`` is valid only when no reacquire is
        needed; this helper never reads the settings cache under the lock.

        The lease is released when the
        session's last in-flight turn detaches, so an idle session does not
        occupy a per-account stream slot; the next turn must pass normal cap
        admission again. Denial raises the standard local-cap envelope so the
        existing recoverable capacity wait applies.

        An idle session is revalidated before reacquiring its lease. Every turn,
        including one whose session still holds a lease, is then revalidated
        immediately before queue admission and again at the dispatch boundary.

        The lease stays per-session (one upstream stream): a session that
        already holds a lease admits further queued turns without acquiring
        another, because those turns multiplex over the session's single
        upstream WebSocket — unchanged from the pre-existing per-session
        lease lifecycle.

        Keyed sessions thread their API key through the reacquire so the
        turn joins the per-key stream accounting and passes the same
        congestion-gated fair-share admission as initial selection; a
        fair-share denial raises the standard local-cap envelope with the
        fair-share code so the recoverable capacity wait applies.
        """
        load_balancer = getattr(self, "_load_balancer", None)
        if load_balancer is None:
            return
        if owner_authorization is not None:
            _ensure_http_bridge_session_owner_authorized(session, owner_authorization)
        if session.account_lease is not None or session.closed:
            return
        assert snapshot is not None, "stream reacquisition requires a pre-lock settings snapshot"
        api_key_id = session.key.api_key_id
        try:
            lease = await load_balancer.acquire_account_lease(
                session.account.id,
                kind="stream",
                concurrency_caps=snapshot.concurrency_caps,
                routing_tunables=snapshot.routing_tunables,
                # Carry the turn's usage-budget estimate like initial selection
                # and reconnect do, so capacity-weighted routing pressure still
                # sees large turns on reused warm sessions.
                estimated_tokens=_estimated_lease_tokens_from_request_usage_budget(
                    request_state.request_usage_budget if request_state is not None else None
                ),
                api_key_id=api_key_id,
                api_key_stream_fair_share_threshold_pct=snapshot.fair_share_threshold_pct,
            )
        except ApiKeyFairShareDenialError as denial:
            raise ProxyResponseError(
                429,
                openai_error(
                    API_KEY_STREAM_FAIR_SHARE_ERROR_CODE,
                    str(denial),
                    error_type="rate_limit_error",
                ),
            ) from None
        if lease is None:
            raise ProxyResponseError(
                429,
                openai_error(
                    "account_stream_cap",
                    "Account stream capacity is exhausted; wait for active streams to finish.",
                    error_type="rate_limit_error",
                ),
            )
        if session.closed:
            # A close or eviction ran while the acquire await was suspended
            # (the close path does not take pending_lock before settling the
            # session's lease). Installing this lease on the closed session
            # would leak the slot: close already settled, and the idle
            # release helper skips closed sessions. Return the slot and fail
            # the turn like any other submit on a closed bridge.
            async def release_detached_lease() -> None:
                try:
                    await load_balancer.release_account_lease(lease)
                except Exception:
                    logger.warning(
                        "Failed to release stream lease acquired for closed HTTP bridge session",
                        exc_info=True,
                    )

            release_task = scheduler_for(self).create_task(release_detached_lease())
            _, cancellation = await _await_task_deferring_cancellation(release_task)
            if cancellation is not None:
                raise cancellation
            if request_state is not None:
                request_state.awaiting_response_created = False
            raise ProxyResponseError(
                502,
                openai_error("upstream_unavailable", "HTTP responses session bridge is closed"),
                local_pre_dispatch_refusal=True,
            )
        session.account_lease = lease

    async def _maybe_release_idle_http_bridge_session_lease(
        self: Any,
        session: "_HTTPBridgeSession",
    ) -> None:
        """Release the account stream lease once a session has no in-flight work.

        The per-account stream cap exists to bound concurrent upstream
        streams (one bridge session holds one slot for its single upstream
        WebSocket); an idle bridge session keeping its upstream WebSocket warm
        must not occupy a slot for its whole idle TTL. Session close releases
        via its own path, so a session that closed keeps that settlement.
        """
        load_balancer = getattr(self, "_load_balancer", None)
        if load_balancer is None:
            return
        lease = None
        async with session.pending_lock:
            if (
                not session.closed
                and session.account_lease is not None
                and session.queued_request_count == 0
                and session.admission_waiter_count == 0
                and not session.pending_requests
            ):
                lease = session.account_lease
                session.account_lease = None
        if lease is None:
            return

        async def release_idle_lease() -> None:
            try:
                await load_balancer.release_account_lease(lease)
            except Exception:
                logger.warning("Failed to release idle HTTP bridge account lease", exc_info=True)

        release_task = scheduler_for(self).create_task(release_idle_lease())
        _, cancellation = await _await_task_deferring_cancellation(release_task)
        if cancellation is not None:
            raise cancellation

    @staticmethod
    def _release_http_bridge_downstream_queue_locked(request_state: _WebSocketRequestState) -> None:
        # A completed handler that already claimed the request owns its
        # queue until terminal event+EOS delivery finishes. Detachment
        # must not revoke that local claim while bookkeeping is awaiting
        # durable append/settlement work.
        completed_scope = request_state.completed_delivery_scope
        preserve_completed_delivery_queue = False
        if completed_scope is not None and completed_scope.active and request_state.event_queue is not None:
            completed_scope.detach_requested = True
            preserve_completed_delivery_queue = True
        if not preserve_completed_delivery_queue:
            orphaned_event_queue = request_state.event_queue
            request_state.event_queue = None
            request_state.event_queue_revoked.set()
            discard = getattr(orphaned_event_queue, "discard", None)
            if callable(discard):
                discard()

    async def _release_overflowed_http_bridge_downstream_queue(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        request_state: _WebSocketRequestState,
    ) -> None:
        """Release downstream queue credits on overflow while retaining upstream ownership."""
        async with session.pending_lock:
            request_state.downstream_visible = False
            self._release_http_bridge_downstream_queue_locked(request_state)

    async def _detach_http_bridge_request(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        request_state: _WebSocketRequestState,
    ) -> bool:
        detached = False
        async with session.pending_lock:
            if request_state in session.pending_requests and not request_state.draining_until_terminal:
                request_state.draining_until_terminal = True
                request_state.downstream_visible = False
                session.queued_request_count = max(0, session.queued_request_count - 1)
                session.upstream_control.reconnect_requested = True
                session.upstream_control.retire_after_drain = True
                detached = True
            self._release_http_bridge_downstream_queue_locked(request_state)
        await _release_websocket_response_create_gate(
            request_state, session.response_create_gate, scheduler=scheduler_for(self)
        )
        if not detached:
            if request_state.operation_replay:
                # Replay requests are delivered from the durable transcript
                # without entering pending ownership, so the normal detach
                # branch cannot settle their API-key reservation.
                self._cancel_request_state_api_key_reservation_heartbeat(request_state)
                await self._release_websocket_request_state_reservation(request_state)
                request_state.api_key_reservation = None
                request_state.operation_replay = False
                return False
            if request_state.terminal_settlement_phase == "abandoned":
                # Belt-and-braces for issue #1594: terminal bookkeeping
                # claimed this request out of pending ownership, aborted, and
                # its shielded abort settlement also failed. Nothing else owns
                # the reservation any more, so reclaim settlement here instead
                # of keying solely on pending-deque membership.
                self._cancel_request_state_api_key_reservation_heartbeat(request_state)
                await self._release_websocket_request_state_reservation(request_state)
                request_state.api_key_reservation = None
                request_state.terminal_settlement_phase = None
            return False
        self._cancel_request_state_api_key_reservation_heartbeat(request_state)
        await self._release_websocket_request_state_reservation(request_state)
        request_state.api_key_reservation = None
        await self._retire_http_bridge_after_drain_if_ready(session)
        return True

    async def _fail_stale_http_bridge_pending_requests(
        self: Any,
        session: "_HTTPBridgeSession",
        request_states: list[_WebSocketRequestState],
        *,
        detail: str,
        retry_circuit_attempt_selection: _HTTPBridgeRetryCircuitAttemptSelection | None = None,
    ) -> None:
        if retry_circuit_attempt_selection is None:
            # Capture the physical sends before waiting for pending ownership.
            # A concurrent recovery may replace request_state.response_create_attempt
            # while this task is suspended on pending_lock.
            retry_circuit_attempt_selection = _http_bridge_retry_circuit_attempt_selection_for_pending_requests(
                request_states
            )
        stale_requests: deque[_WebSocketRequestState] = deque()
        response_events_seen = 0
        async with session.pending_lock:
            for request_state in request_states:
                if request_state not in session.pending_requests:
                    continue
                response_events_seen = max(
                    response_events_seen,
                    request_state.response_event_count,
                    int(
                        request_state.response_id is not None
                        or request_state.latency_response_created_ms is not None
                        or request_state.downstream_visible
                    ),
                )
                session.note_unanswered_send(request_state)
                session.pending_requests.remove(request_state)
                if _http_bridge_request_counts_against_queue(request_state):
                    session.queued_request_count = max(0, session.queued_request_count - 1)
                stale_requests.append(request_state)
        if not stale_requests:
            return
        # A stale gate holder that streamed response events without ever
        # receiving ``response.created`` proves the reattach wedge (#1534)
        # even when the session itself survives with other active requests.
        _record_http_bridge_quarantine_wedged_pending(self, session, stale_requests)
        partial_strike_detail = detail
        # ``_fail_pending_websocket_requests`` empties the deque it is handed
        # when it claims the states, so the settle predicate below must read
        # a frozen copy or a removed safe-replay holder silently vanishes
        # from the settlement decision.
        removed_request_states = list(stale_requests)

        async def _finalize_and_settle_partial_cleanup() -> None:
            # The strike lands before the failure frames are published, so a
            # client that resends the moment it sees the end-of-stream
            # sentinel already meets the cooldown and quarantine this strike
            # armed. The durable abandonment stays after publication per the
            # ordering contract.
            consecutive_failures: int | None = None
            if response_events_seen == 0:
                consecutive_failures = await self._record_http_bridge_retry_circuit_failure_for_attempt_selection(
                    session,
                    detail=partial_strike_detail,
                    selection=retry_circuit_attempt_selection,
                )
            await self._fail_pending_websocket_requests(
                account=session.account,
                account_id_value=session.account.id,
                pending_requests=stale_requests,
                pending_lock=session.pending_lock,
                error_code="upstream_request_timeout",
                error_message="HTTP bridge response-create gate holder timed out",
                api_key=None,
                response_create_gate=session.response_create_gate,
                penalize_account=False,
            )
            if response_events_seen == 0:
                poison_detail = await self._http_bridge_effective_anchor_poison_detail(session, partial_strike_detail)
                if poison_detail is None:
                    return
                # The consult returns the exact episode it validated; the
                # marker below scopes to it.
                poison_episode, poison_expected_anchor = await self._http_bridge_poison_anchor_clear_owed(
                    session,
                    consecutive_failures=consecutive_failures,
                )
                if poison_episode is None:
                    return
                # A surviving safe-replay holder is about to re-dispatch
                # and claim the circuit generation; settling under it would
                # strip that fence, so survivors count alongside the removed
                # holders. Snapshotted here, not before finalization: a
                # request that joined the still-live session while the
                # removed holders were being failed must count too.
                async with session.pending_lock:
                    surviving_request_states = list(session.pending_requests)
                durable_cleared = await _abandon_durable_http_bridge_continuity(
                    self,
                    session,
                    detail=poison_detail,
                    settle_circuit=_http_bridge_abandonment_may_settle_circuit(
                        [*removed_request_states, *surviving_request_states]
                    ),
                    expected_continuity=poison_expected_anchor,
                    authorized_episode=poison_episode,
                )
                if durable_cleared:
                    await self._http_bridge_mark_poison_anchor_cleared(session, episode=poison_episode)
                    return
                if session.durable_session_id is not None:
                    _log_http_bridge_event(
                        "durable_anchor_poison_clear_failed",
                        session.key,
                        account_id=session.account.id,
                        model=session.request_model,
                        pending_count=len(removed_request_states),
                        detail=poison_detail,
                        cache_key_family=session.key.affinity_kind,
                        model_class=_extract_model_class(session.request_model) if session.request_model else None,
                    )

        # One owned task covers finalization and settlement together: a
        # cancellation landing while the holders are being failed would
        # otherwise re-raise out of finalization before the settlement task
        # even exists, with the holders already removed from pending and no
        # lifecycle left to retry the strike, the consult, or the
        # poisoned-anchor abandonment. Defer cancellation across the whole
        # sequence like the other funnels, then re-raise it.
        partial_cleanup_task = scheduler_for(self).create_task(
            _finalize_and_settle_partial_cleanup(),
            name=f"http-bridge-partial-cleanup-poison-settlement-{session.durable_session_id}",
        )
        _partial_result, partial_cancellation = await _await_task_deferring_cancellation(partial_cleanup_task)
        if partial_cancellation is not None:
            raise partial_cancellation

    def _classify_http_bridge_stale_gate_holders(
        self: Any,
        pending_states: list[_WebSocketRequestState],
        *,
        now: float,
        threshold_seconds: float,
        session_closed: bool,
    ) -> tuple[list[_WebSocketRequestState], bool]:
        stale_states = [
            state
            for state in pending_states
            if not state.draining_until_terminal
            and self._http_bridge_pending_state_is_stale(
                state,
                now=now,
                threshold_seconds=threshold_seconds,
                session_closed=session_closed,
            )
        ]
        active_states = [
            # A draining request still owns terminal response continuity.  It
            # must keep the session alive while stale holders are cleaned up.
            state
            for state in pending_states
            if state not in stale_states
        ]
        if stale_states and active_states:
            return stale_states, False
        return [], bool(stale_states)

    async def _snapshot_http_bridge_stale_gate_state(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        now: float,
    ) -> _HTTPBridgeStaleGateSnapshot:
        threshold_seconds = float(_http_bridge_helpers.HTTP_BRIDGE_STUCK_GATE_RETIRE_AFTER_SECONDS)
        async with session.pending_lock:
            pending_states = list(session.pending_requests)
            stale_request_states, should_retire = self._classify_http_bridge_stale_gate_holders(
                pending_states,
                now=now,
                threshold_seconds=threshold_seconds,
                session_closed=session.closed,
            )
            retry_circuit_request_states = (
                stale_request_states if stale_request_states else (pending_states if should_retire else ())
            )
            return _HTTPBridgeStaleGateSnapshot(
                pending_states=pending_states,
                queued_count=session.queued_request_count,
                threshold_seconds=threshold_seconds,
                stale_request_states=stale_request_states,
                should_retire=should_retire,
                retry_circuit_attempt_selection=(
                    _http_bridge_retry_circuit_attempt_selection_for_pending_requests(retry_circuit_request_states)
                ),
            )

    async def _release_http_bridge_admission_preregistration(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        request_state: _WebSocketRequestState,
    ) -> bool:
        """Hand back a submit-entry admission registration the dispatch never took over.

        Mirrors the interruption cleanup's waiter release for a turn that
        never reached dispatch: the last waiter to leave a session that was
        closed under it retires the session when nothing else owns it (a
        fence-closed session with pending work and a live reader is settled
        by that reader, not here), and a session left with no in-flight work
        gives up an idle lease.
        """
        if not request_state.admission_waiter_preregistered:
            return False
        async with session.pending_lock:
            session.admission_waiter_count = max(0, session.admission_waiter_count - 1)
            request_state.admission_waiter_preregistered = False
            retire_closed_session = session.closed and _http_bridge_session_unowned_locked(session)
        if retire_closed_session:
            await self._retire_stale_pending_http_bridge_session(
                session,
                detail="last_admission_waiter_cancelled",
                response_events_seen=max(
                    request_state.response_event_count,
                    int(request_state.response_id is not None or request_state.latency_response_created_ms is not None),
                ),
                allow_liveness_revive=False,
            )
        await self._maybe_release_idle_http_bridge_session_lease(session)
        return True

    async def _retire_http_bridge_after_drain_if_ready(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        lock_wait_timeout_seconds: float | None = None,
    ) -> bool:
        """Retire a drained session flagged ``retire_after_drain``.

        ``lock_wait_timeout_seconds`` bounds the ``pending_lock`` wait for
        callers on a shared hot path (the per-request fail-safe sweep over
        detached sessions). When the bound elapses the check is skipped for
        this pass and ``False`` is returned; the session stays tracked and is
        reconsidered by the next sweep or by its own drain/close paths.
        ``None`` keeps the unbounded wait for owners of the session lifecycle.
        """
        if not (session.upstream_control.reconnect_requested and session.upstream_control.retire_after_drain):
            return False

        def decide_locked() -> bool:
            unowned = _http_bridge_session_unowned_locked(session)
            if unowned:
                session.pending_requests.clear()
                session.upstream_close_attempted = True
            return unowned

        if lock_wait_timeout_seconds is None:
            async with session.pending_lock:
                should_reconnect = decide_locked()
        else:
            try:
                await scheduler_for(self).wait_for(session.pending_lock.acquire(), timeout=lock_wait_timeout_seconds)
            except TimeoutError:
                logger.warning(
                    "Skipping detached HTTP bridge retire check: pending_lock busy for %.1fs session_key=%s",
                    lock_wait_timeout_seconds,
                    _hash_identifier(session.key.affinity_key),
                )
                return False
            try:
                should_reconnect = decide_locked()
            finally:
                session.pending_lock.release()
        if not should_reconnect:
            return False

        await self._close_http_bridge_session_bounded(session, reason="retire_after_drain")
        return True

    async def _retire_idle_http_bridge_session_on_cooldown_suppression(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        owned_unanchored_handoff: bool,
    ) -> bool:
        """Retire a cooldown-suppressed session unless another turn owns it.

        The bridge opens or selects the session before the hard-key retry
        circuit decides admission, so a suppressed request can leave a socket
        that never carried ``response.create`` in the reuse pool, where the
        next half-open probe picks it up (issue #1943). Flagging the session
        for retirement and running the bounded drain path closes that socket
        — but only when no other turn owns the session. A pending or queued
        turn, a registered admission waiter (the admitted probe between its
        gate and dispatch), or a foreign unanchored handoff is a live owner
        whose own lifecycle governs retirement; flagging the session under it
        would trip the pre-dispatch retiring fence for the one submission the
        cooldown permits. The caller's own unanchored handoff does not count:
        its submit finalizer releases it and retires the flagged session.
        """
        async with session.pending_lock:
            idle = _http_bridge_session_unowned_locked(
                session,
                ignore_unanchored_reservation=owned_unanchored_handoff,
            )
            if idle:
                session.upstream_control.reconnect_requested = True
                session.upstream_control.retire_after_drain = True
        if not idle:
            return False
        await self._retire_http_bridge_after_drain_if_ready(session)
        return True

    async def _http_bridge_claim_miss_shows_remote_probe(
        self: Any,
        circuit_key: Any,
        captured_generation: Any,
    ) -> bool:
        """Whether a claim CAS miss actually means a probe holds the lease.

        A confirmed CAS loss only says the row moved: a sibling completion
        resets the row and changes its version without touching the
        admission generation. Only an advanced admission generation proves a
        probe won; a reset, purge, strike, or lookup outage must report the
        timer the fresh row actually carries instead of a 600-second wait no
        probe owns.
        """
        captured_admission_generation = captured_generation[0] if captured_generation else 0
        captured_lineage_epoch = captured_generation[1] if captured_generation else 0.0
        try:
            moved_row = await self._durable_bridge.lookup_retry_circuit(
                session_key_kind=circuit_key.affinity_kind,
                session_key_value=circuit_key.affinity_key,
                api_key_id=circuit_key.api_key_id,
            )
        except Exception:
            return False
        return bool(
            moved_row is not None
            # A lease exists only for an active at-threshold lineage: a
            # probe-then-reset sequence keeps the advanced generation on a
            # zero-count row with no timer left, and a purge-and-recreate
            # restarts generations below the captured one.
            and moved_row.consecutive_failures >= _HTTP_BRIDGE_RETRY_CIRCUIT_FAILURE_THRESHOLD
            and getattr(moved_row, "admission_generation", 0) > captured_admission_generation
            # A reset preserves the admission generation while starting a
            # new lineage under a new version; only an advance within the
            # captured lineage is a probe in THIS episode. A same-lineage
            # strike moves the version too and under-reports here, which
            # falls back to the timer the fresh row actually carries.
            and getattr(moved_row, "updated_at_epoch", None) == captured_lineage_epoch
        )

    async def _retire_stale_pending_http_bridge_session(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        detail: str,
        retry_circuit_detail: str | None = None,
        response_events_seen: int | None = None,
        retired_request_count: int | None = None,
        retry_circuit_attempt_selection: _HTTPBridgeRetryCircuitAttemptSelection | None = None,
        retired_request_states: list[_WebSocketRequestState] | None = None,
        allow_liveness_revive: bool = True,
    ) -> None:
        async with session.pending_lock:
            if retired_request_states is None:
                retired_request_states = list(session.pending_requests)
            baseline_completed_response_id = session.last_completed_response_id
            # Baseline the upstream event generation at entry, alongside the
            # completed-response baseline, so a prelude-only upstream event
            # arriving during the retry-circuit strike await (which bumps the
            # generation without touching per-request response counters) is
            # still detected as post-suspension liveness.
            baseline_event_generation = session.last_upstream_event_generation
            # Snapshot the retirement fences at entry. Fence owners (durable
            # stale-owner rejection, never-graft replacement rejection,
            # previous-response-owner unavailability, alias-registration
            # failure) set ``closed``/``reconnect_requested``/
            # ``retire_after_drain`` without detaching the session or claiming
            # the upstream close, so identity and close-claim guards alone
            # cannot see them. A fence raised after this snapshot must survive
            # the liveness revive below; erasing it would turn the fence
            # owner's drain-retirement into a permanent no-op and let a
            # condemned socket stay registered and reusable.
            entry_closed = session.closed
            entry_reconnect_requested = session.upstream_control.reconnect_requested
            entry_retire_after_drain = session.upstream_control.retire_after_drain
            if retired_request_count is None:
                retired_request_count = sum(
                    1
                    for request_state in retired_request_states
                    if _http_bridge_request_counts_against_queue(request_state)
                )
            if response_events_seen is None:
                # Direct retirement must derive event evidence from the same
                # locked ownership snapshot as the pending count. Otherwise an
                # eventful stale-gate owner looks eventless merely because its
                # caller omitted this optional handoff, creating a false
                # circuit strike. Explicit values remain authoritative for
                # reader-failure callers whose pending deque was already
                # drained before entering this shared boundary.
                response_events_seen = max(
                    (
                        max(
                            request_state.response_event_count,
                            int(
                                request_state.response_id is not None
                                or request_state.latency_response_created_ms is not None
                                or request_state.downstream_visible
                            ),
                        )
                        for request_state in retired_request_states
                    ),
                    default=0,
                )
            if retry_circuit_attempt_selection is None:
                retry_circuit_attempt_selection = _http_bridge_retry_circuit_attempt_selection_for_pending_requests(
                    retired_request_states
                )
        # Direct retirement (for example the all-stale stuck-gate path, where
        # the wedged reattach is the only pending request) cancels the reader
        # and fails the pendings without passing the partial-cleanup hook or
        # the reader-failure funnel, so evaluate the wedge shape (#1534) here
        # too; recording is idempotent for callers that already quarantined.
        _record_http_bridge_quarantine_wedged_pending(self, session, retired_request_states)
        # This circuit measures failed request lifecycles, not upstream socket
        # churn. ``response_events_seen == 0`` is also true when an idle reader
        # closes with an empty pending deque. Charging that idle close creates a
        # phantom first strike, so one later response-create timeout opens the
        # nominally "repeated" 60-second cooldown and interrupts the client.
        # Keep the ownership proof at this shared retirement boundary unless a
        # caller already claimed and drained the deque. The reader-failure
        # funnel must pass its pre-drain count because terminal notification
        # deliberately empties ``pending_requests`` before retirement. Without
        # that handoff, genuine pre-response failures disappear from circuit
        # accounting while idle closes and request failures look identical.
        # Mirror the terminal and grouped settlement paths: a retired request
        # that still holds a verified safe replay is about to be re-dispatched
        # and will claim the circuit generation, so it must not strike the
        # circuit or trigger the poison clear. Only the safe-replay half of
        # the settlement predicate applies here — an unanchored eventless
        # owner has no replay to protect and keeps striking. A pre-drain
        # handoff supplies the drained states through
        # ``retired_request_states``, so a safe-replay holder that was
        # already claimed by finalization still counts; only a handoff with
        # genuinely no request states keeps striking.
        retired_states_present = [state for state in retired_request_states if state is not None]
        retirement_strike_eligible = not retired_states_present or any(
            not _http_bridge_request_state_holds_safe_replay(state) for state in retired_states_present
        )
        if retired_request_count > 0 and response_events_seen == 0 and retirement_strike_eligible:
            consecutive_failures = await self._record_http_bridge_retry_circuit_failure_for_attempt_selection(
                session,
                detail=retry_circuit_detail or detail,
                selection=retry_circuit_attempt_selection,
            )
            poison_detail = await self._http_bridge_effective_anchor_poison_detail(
                session, retry_circuit_detail or detail
            )
            poison_episode = None
            poison_expected_anchor: object = _POISON_ANCHOR_CAPTURE_UNAVAILABLE
            if poison_detail is not None:
                # The consult returns the exact episode it validated; the
                # marker below scopes to it, so a settle landing between the
                # consult and the rebind cannot be marked onto a replacement.
                poison_episode, poison_expected_anchor = await self._http_bridge_poison_anchor_clear_owed(
                    session,
                    consecutive_failures=consecutive_failures,
                )
            if poison_detail is not None and poison_episode is not None:
                # Consecutive eventless failures on one bridge key are
                # same-anchor failures (the anchor only advances on a
                # completed response, which resets the circuit). Clear the
                # poisoned durable anchor while this session still owns the
                # lease so the next attempt is not re-anchored into the same
                # failure. Without this, only the admission-waiter reader
                # path could ever poison an anchor, and an anchored session
                # failing without waiters cooled down forever (issue #1830).
                durable_cleared = await _abandon_durable_http_bridge_continuity(
                    self,
                    session,
                    detail=poison_detail,
                    settle_circuit=_http_bridge_abandonment_may_settle_circuit(retired_request_states),
                    expected_continuity=poison_expected_anchor,
                    authorized_episode=poison_episode,
                )
                if durable_cleared:
                    await self._http_bridge_mark_poison_anchor_cleared(session, episode=poison_episode)
                if not durable_cleared and session.durable_session_id is not None:
                    # Keep failed waiterless clears visible in the same
                    # poison-clear telemetry the admission-waiter path emits;
                    # the next threshold failure re-attempts the clear.
                    _log_http_bridge_event(
                        "durable_anchor_poison_clear_failed",
                        session.key,
                        account_id=session.account.id,
                        model=session.request_model,
                        pending_count=retired_request_count,
                        detail=poison_detail,
                        cache_key_family=session.key.affinity_kind,
                        model_class=_extract_model_class(session.request_model) if session.request_model else None,
                    )

        async with session.pending_lock:
            current_response_events_seen = max(
                (getattr(request_state, "response_event_count", 0) for request_state in session.pending_requests),
                default=0,
            )
            current_response_created = any(
                request_state.response_id is not None or request_state.latency_response_created_ms is not None
                for request_state in session.pending_requests
            )
            completed_response_id = session.last_completed_response_id
        # The snapshot above avoids awaiting pending_lock while the global
        # registry lock is held, preserving bounded cleanup for other sessions.
        caller_response_events_seen = response_events_seen or 0
        observed_new_completed_response = (
            completed_response_id is not None and completed_response_id != baseline_completed_response_id
        )
        became_healthy_during_suspend = current_response_events_seen > caller_response_events_seen or (
            caller_response_events_seen == 0 and (current_response_created or observed_new_completed_response)
        )
        should_close = False
        bridge_lock = getattr(self, "_http_bridge_lock", None)
        if bridge_lock is None:
            session.closed = True
            return
        async with bridge_lock:
            if session.last_upstream_event_generation != baseline_event_generation:
                became_healthy_during_suspend = True
            # A fence raised while this coroutine was suspended condemns the
            # session even if it also showed liveness: the fence owner leaves
            # the session registered and never claims the upstream close, so
            # neither guard below can see it. Only fences newly raised since
            # the entry snapshot block the revive; the entry-time retirement
            # state belongs to this retirement and is cleared on revive.
            fence_raised_during_suspend = (
                (session.closed and not entry_closed)
                or (session.upstream_control.reconnect_requested and not entry_reconnect_requested)
                or (session.upstream_control.retire_after_drain and not entry_retire_after_drain)
            )
            # Bounded close may return while resource finalization is still
            # running. Detachment transfers ownership instead of freeing the
            # capacity slot at canonical removal, and leaves a failed close
            # discoverable by shutdown/account invalidation for a later retry.
            if session.upstream_close_attempted:
                # A close owner already claimed retirement; converge with its
                # bookkeeping and fall through so this path still emits the
                # shared retirement telemetry (``should_close`` resolves to
                # False below, so the close is not re-attempted).
                session.closed = True
                self._detach_http_bridge_session_locked(session.key, expected_session=session)
            elif (
                allow_liveness_revive
                and became_healthy_during_suspend
                and not fence_raised_during_suspend
                and self._http_bridge_sessions.get(session.key) is session
            ):
                # The pending snapshot is only advisory; a terminal response
                # may already have left the deque. A close owner cannot have
                # claimed retirement in between: the branch above falls
                # through under this same lock hold without awaiting.
                #
                # Revive only while this session is still the registered owner
                # of its key. The acquisition loop can detach a
                # ``retiring_with_visible_requests`` generation with
                # ``mark_closed=False`` while this coroutine is suspended;
                # clearing the retirement flags on that detached generation
                # would make its drain-retirement a permanent no-op and leak
                # the socket, durable/account leases, and capacity slot. A
                # detached generation falls through to the bounded close
                # below instead (the detach call is a no-op for it), as does
                # a session fenced during the suspension: the bounded close
                # conservatively satisfies the fence owner's intent.
                #
                # ``allow_liveness_revive=False`` callers (the reader-failure
                # funnel and deferred retirement of an already-closed session)
                # never reach this branch. Their pending turns were already
                # terminally failed and their reader is condemned, so there is
                # no turn left for the revive to save — and the
                # completed-response signal above can be advanced by durable
                # anchor rehydration, which copies registry state without any
                # upstream evidence. Reviving there would leave a condemned,
                # readerless session registered and reusable.
                session.closed = False
                session.upstream_control.reconnect_requested = False
                session.upstream_control.retire_after_drain = False
                return
            else:
                self._detach_http_bridge_session_locked(session.key, expected_session=session)
        async with session.pending_lock:
            should_close = not session.upstream_close_attempted
            if should_close:
                session.upstream_close_attempted = True
        if should_close:
            await self._close_http_bridge_session_bounded(session, reason="retire_stale_pending")
        _log_http_bridge_event(
            "retire_stale_pending",
            session.key,
            account_id=session.account.id,
            model=session.request_model,
            pending_count=await self._http_bridge_pending_count(session),
            detail=detail,
            cache_key_family=session.key.affinity_kind,
            model_class=_extract_model_class(session.request_model) if session.request_model else None,
        )

    async def _retry_http_bridge_request_on_fresh_upstream(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        request_state: _WebSocketRequestState,
        text_data: str,
        send_request: bool = True,
        require_same_account: bool = False,
        require_bound_account: bool = False,
        on_send_started: Callable[[], None] | None = None,
    ) -> bool:
        clock = clock_for(self)
        require_same_account = require_same_account or is_http_bridge_account_neutral_replay(
            kind=session.key.affinity_kind,
            key=session.key.affinity_key,
        )
        retry_text_data = text_data
        using_fresh_replay = False
        if request_state.previous_response_id is not None and send_request:
            # After an ambiguous websocket send failure we cannot prove whether
            # upstream already accepted the continuation. Re-sending the same
            # previous_response_id request can fork continuity with duplicate
            # child responses, so only reconnect-without-resend is allowed.
            # The single exception is a proof-gated, trim-safe full-resend
            # payload: dropping the anchor and replaying the original
            # unanchored request is equivalent to the client's own retry.
            # The proof is independent of where the anchor came from; a
            # client-provided full resend is as safe as a durable injection.
            # Session-level follow-ups do not opt in because their context may
            # depend on the anchor.
            if not request_state.fresh_upstream_request_text or not request_state.fresh_upstream_request_is_retry_safe:
                return False
            retry_text_data = request_state.fresh_upstream_request_text
            using_fresh_replay = True
        if request_state.replay_count >= 1:
            return False
        if request_state.response_event_count > 0:
            return False
        request_state.replay_count += 1
        _log_http_bridge_event(
            "retry_fresh_upstream",
            session.key,
            account_id=session.account.id,
            model=session.request_model,
            pending_count=1,
            cache_key_family=session.key.affinity_kind,
            model_class=_extract_model_class(session.request_model) if session.request_model else None,
        )
        try:
            await self._reconnect_http_bridge_session(
                session,
                request_state=request_state,
                restart_reader=True,
                require_same_account=require_same_account,
                require_bound_account=require_bound_account,
                require_preferred_account=request_state.file_required_preferred_account,
            )
            if send_request:
                retry_text_data = self._http_bridge_text_with_account_installation_id(
                    session,
                    request_state,
                    retry_text_data,
                )
                if using_fresh_replay:
                    _bind_http_bridge_proxy_injected_anchor(
                        self,
                        request_state,
                        response_id=None,
                        proxy_injected=False,
                    )
                    request_state.request_text = retry_text_data
                await _send_http_bridge_request_text_with_archive_id(
                    session,
                    request_state,
                    retry_text_data,
                    on_send_started=on_send_started,
                    clock=clock,
                )
            _clear_websocket_request_error_overrides(request_state)
            session.last_used_at = clock.monotonic()
            return True
        except UpstreamWebSocketTransportError:
            # The new socket may have accepted response.create. Let the reader
            # owner retire the whole session with the typed, non-replayable
            # failure instead of falling back to the earlier close reason.
            raise
        except ProxyResponseError as exc:
            if _http_bridge_is_previous_response_owner_unavailable(exc):
                raise
            logger.warning("HTTP bridge retry on fresh upstream failed", exc_info=True)
            return False
        except Exception:
            logger.warning("HTTP bridge retry on fresh upstream failed", exc_info=True)
            return False

    async def _retry_http_bridge_precreated_request(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        request_state: _WebSocketRequestState | None = None,
        restart_reader: bool = False,
        zero_event_replay: bool = False,
    ) -> bool:
        # The admitted body's admission gate can claim the half-open probe;
        # any exit that never advances a send attempt past its baseline must
        # hand that probe back, or a failed reconnect leaves the lease
        # suppressing traffic for up to the full window with no probe in
        # flight — the same handback contract the submit finalizer applies.
        admission_claims: list[tuple[float, object, int]] = []
        retry_send_baselines: list[tuple[_WebSocketRequestState, int]] = []
        admitted_failures: list[Exception] = []
        outcome = "refused"
        checked_operation_id: str | None = None
        checked_progress: tuple[object, ...] | None = None
        body_exception: BaseException | None = None
        try:
            if zero_event_replay or restart_reader:
                # Bind both recovery paths to one unambiguous request before looking it up.
                async with session.pending_lock:
                    if len(session.pending_requests) != 1 or session.send_settlement_claimed is not None:
                        return False
                    candidate = session.pending_requests[0]
                    if request_state is not None and request_state is not candidate:
                        return False
                    request_state = candidate
                    # Do not spend the request budget on durable reads for locally ineligible replays.
                    if (
                        (
                            restart_reader
                            and (
                                _http_bridge_idle_replay_has_progress(candidate)
                                or candidate.pending_reader_terminal_settlement
                            )
                        )
                        or _http_bridge_anchor_lacks_safe_replay_body(candidate)
                        or not _http_bridge_request_is_retryable(
                            candidate,
                            transport_replay=True,
                            zero_event_replay=zero_event_replay,
                            last_upstream_close_code=session.last_upstream_close_code,
                        )
                        or candidate.event_queue is None
                        or candidate.draining_until_terminal
                    ):
                        return False
                    checked_operation_id = candidate.operation_id
                    checked_progress = _http_bridge_replay_progress(candidate)
                if checked_operation_id is not None:
                    remaining = _http_bridge_admission_timeout_seconds(
                        request_state, math.inf, _service_get_settings(), now=clock_for(self).monotonic()
                    )
                    if remaining <= 0:
                        return False
                    try:
                        scheduler = scheduler_for(self)
                        queue = request_state.event_queue
                        wakeup = None
                        if restart_reader and isinstance(queue, _HTTPBridgeEventQueue):
                            if queue.idle_lookup_wakeup is not None:
                                return False
                            wakeup = asyncio.get_running_loop().create_future()
                            queue.idle_lookup_wakeup = wakeup
                        try:
                            lookup = scheduler.create_task(
                                self._durable_bridge.get_operation(operation_id=checked_operation_id)
                            )
                            try:
                                done, _ = await scheduler.wait(
                                    (lookup,) if wakeup is None else (lookup, wakeup),
                                    timeout=remaining,
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                                if lookup not in done or (wakeup is not None and wakeup.done()):
                                    return False
                                operation = lookup.result()
                            finally:
                                if not lookup.done():
                                    # The lookup may defer cancellation while closing its DB session.
                                    _cancel_and_track_cancelled_task(
                                        lookup,
                                        label="http-bridge-replay-lookup",
                                        cleanup_tasks=self._background_cleanup_tasks,
                                        scheduler=scheduler,
                                    )
                                elif not lookup.cancelled():
                                    # A reader wake can win even when the lookup failed in the same turn.
                                    lookup.exception()
                        finally:
                            if isinstance(queue, _HTTPBridgeEventQueue) and wakeup is not None:
                                queue.idle_lookup_wakeup = None
                                wakeup.cancel()
                    except TimeoutError:
                        return False
                    except Exception:
                        # Local lookup failure is not evidence against the upstream account.
                        logger.warning("HTTP bridge durable replay lookup failed", exc_info=True)
                        return False
                    if operation is None or operation.state != "submitted":
                        return False
            retried = await self._retry_http_bridge_precreated_request_admitted(
                session,
                request_state=request_state,
                restart_reader=restart_reader,
                zero_event_replay=zero_event_replay,
                checked_operation_id=checked_operation_id,
                checked_progress=checked_progress,
                admission_claims=admission_claims,
                retry_send_baselines=retry_send_baselines,
                admitted_failures=admitted_failures,
            )
            outcome = "resent" if retried else ("failed" if admitted_failures else "refused")
            return retried
        except asyncio.CancelledError as exc:
            outcome = "cancelled"
            body_exception = exc
            raise
        except BaseException as exc:
            # Keep the retry body's typed terminal error when cancellation is
            # deferred while returning its undispatched probe lease.
            outcome = "failed"
            body_exception = exc
            raise
        finally:
            if zero_event_replay:
                _log_http_bridge_event(
                    "zero_event_replay",
                    session.key,
                    account_id=session.account.id,
                    model=session.request_model,
                    detail=outcome,
                )
            claimed_probe = admission_claims[-1] if admission_claims else None
            if claimed_probe is not None:
                send_attempt_advanced = bool(retry_send_baselines) and (
                    retry_send_baselines[-1][0].response_create_attempt_count > retry_send_baselines[-1][1]
                )
                if not send_attempt_advanced:
                    (
                        released,
                        release_cancellation,
                    ) = await _release_http_bridge_retry_circuit_half_open_deferring_cancellation(
                        self,
                        session,
                        detail="probe_not_dispatched",
                        probe_owner=claimed_probe[1],
                        expected_half_open_until=claimed_probe[0],
                        expected_half_open_generation=claimed_probe[2],
                    )
                    if released and isinstance(claimed_probe[1], _WebSocketRequestState):
                        claimed_probe[1].claimed_half_open_until = 0.0
                        claimed_probe[1].claimed_half_open_generation = 0
                        claimed_probe[1].claimed_half_open_episode = None
                    if release_cancellation is not None and body_exception is None:
                        raise release_cancellation

    async def _retry_http_bridge_precreated_request_admitted(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        request_state: _WebSocketRequestState | None = None,
        restart_reader: bool = False,
        zero_event_replay: bool = False,
        checked_operation_id: str | None = None,
        checked_progress: tuple[object, ...] | None = None,
        admission_claims: list[tuple[float, object, int]] | None = None,
        retry_send_baselines: list[tuple[_WebSocketRequestState, int]] | None = None,
        admitted_failures: list[Exception] | None = None,
    ) -> bool:
        clock = clock_for(self)
        clean_close_retry_max_count = self._http_bridge_clean_close_retry_max_count()
        account_neutral_recovery = is_http_bridge_account_neutral_replay(
            kind=session.key.affinity_kind,
            key=session.key.affinity_key,
        )
        transport_replay = zero_event_replay or restart_reader

        def transport_replay_is_owned(state: _WebSocketRequestState) -> bool:
            # Call only under pending_lock. The lookup does not reserve the request or operation.
            return (
                len(session.pending_requests) == 1
                and session.pending_requests[0] is state
                and state.operation_id == checked_operation_id
                and (checked_progress is None or _http_bridge_replay_progress(state) == checked_progress)
                and (
                    not restart_reader
                    or (
                        not _http_bridge_idle_replay_has_progress(state)
                        and not state.pending_reader_terminal_settlement
                    )
                )
                and state.event_queue is not None
                and not state.draining_until_terminal
                and session.send_settlement_claimed is None
            )

        def request_is_retryable(request_state: _WebSocketRequestState) -> bool:
            return _http_bridge_request_is_retryable(
                request_state,
                transport_replay=transport_replay,
                zero_event_replay=zero_event_replay,
                last_upstream_close_code=session.last_upstream_close_code,
                clean_close_retry_max_count=clean_close_retry_max_count,
            )

        fresh_hard_request_account_switch_candidate = False
        proof_gated_continuity_replay_candidate = False
        probe_owner = request_state
        admitted_probe_candidate: _WebSocketRequestState | None = None
        if transport_replay or session.key.strength == "hard":
            async with session.pending_lock:
                if transport_replay and (request_state is None or not transport_replay_is_owned(request_state)):
                    return False
                if session.key.strength == "hard":
                    retryable_candidates = [
                        request_state
                        for request_state in session.pending_requests
                        if not request_state.draining_until_terminal and request_is_retryable(request_state)
                    ]
                    if request_state is None and len(retryable_candidates) != 1:
                        # A half-open lease must always have a concrete pending
                        # request owner. Fail closed before admission when the
                        # reader cannot identify exactly one candidate.
                        return False
                    if request_state is not None and all(
                        candidate is not request_state for candidate in retryable_candidates
                    ):
                        return False
                    if len(retryable_candidates) == 1:
                        candidate = retryable_candidates[0]
                        if probe_owner is None:
                            # The reader path does not always know which pending
                            # request it is recovering. Bind a newly admitted
                            # half-open lease to the unique candidate before
                            # releasing the pending lock; a later owner-token
                            # release must not fall back to the session identity.
                            probe_owner = candidate
                        if request_state is None:
                            # Admission awaits the circuit's durable snapshot. A
                            # concurrent cleanup can replace the unique pending
                            # request during that await; keep the identity that
                            # owns the lease so dispatch cannot switch to a
                            # different request and strand the owner token.
                            admitted_probe_candidate = candidate
                        # Zero-event replay prefers the failed account and forbids
                        # active-cooldown bypasses, so it takes ordinary circuit admission.
                        fresh_hard_request_account_switch_candidate = (
                            not zero_event_replay
                            and candidate.previous_response_id is None
                            and not candidate.hard_continuity_anchor
                            and not candidate.proxy_injected_previous_response_id
                            and not candidate.file_required_preferred_account
                            and candidate.response_event_count == 0
                            and candidate.replay_count == 0
                        )
                        proof_gated_continuity_replay_candidate = (
                            not zero_event_replay
                            and candidate.previous_response_id is not None
                            and candidate.fresh_upstream_request_is_retry_safe
                            and bool(candidate.fresh_upstream_request_text)
                            and candidate.response_event_count == 0
                            and candidate.replay_count == 0
                        )
        if not await self._http_bridge_precreated_retry_allowed(
            session,
            probe_owner=probe_owner,
            allow_fresh_hard_account_switch=fresh_hard_request_account_switch_candidate,
            allow_proof_gated_continuity_replay=proof_gated_continuity_replay_candidate,
            claimed_lease_out=admission_claims,
        ):
            return False

        if admission_claims:
            claimed_probe = admission_claims[-1]
            claimed_owner = claimed_probe[1]
            if isinstance(claimed_owner, _WebSocketRequestState):
                claimed_owner.claimed_half_open_until = claimed_probe[0]
                claimed_owner.claimed_half_open_generation = claimed_probe[2]

        account_neutral_recovery = is_http_bridge_account_neutral_replay(
            kind=session.key.affinity_kind,
            key=session.key.affinity_key,
        )
        hard_owner_bound = _http_bridge_key_strength(session.key) == "hard"
        async with session.pending_lock:
            if transport_replay and (request_state is None or not transport_replay_is_owned(request_state)):
                return False
            if request_state is not None:
                if (
                    request_state not in session.pending_requests
                    or any(pending_request is not request_state for pending_request in session.pending_requests)
                    or request_state.draining_until_terminal
                    or not _http_bridge_request_counts_against_queue(request_state)
                    or not request_is_retryable(request_state)
                ):
                    return False
            else:
                retryable_requests = [
                    request_state
                    for request_state in session.pending_requests
                    if not request_state.draining_until_terminal and request_is_retryable(request_state)
                ]
                if len(retryable_requests) != 1:
                    return False
                candidate = retryable_requests[0]
                if admitted_probe_candidate is not None and candidate is not admitted_probe_candidate:
                    # The half-open lease was admitted for another pending
                    # request. Fail closed and let the outer finalizer return
                    # that exact lease instead of dispatching the replacement.
                    return False
                request_state = candidate
                # An accepted lifecycle is replayed only when it is the sole
                # request on the socket (the terminal path's other-pending
                # guard, ``_websocket_accepted_replay_candidate``). Reconnecting
                # it would strand every sibling still bound to the dead
                # upstream, so both fail closed with ``stream_incomplete`` as
                # they did before accepted replays existed.
                if (
                    request_state.response_id is not None
                    and not request_state.awaiting_response_created
                    and any(pending_request is not request_state for pending_request in session.pending_requests)
                ):
                    return False
            # A request that already saw response.created released the session
            # create gate. Its replay must hold the gate again before it can
            # own the pre-created identity, and never waits for a contended one.
            if not await _claim_websocket_replay_create_gate(request_state, session.response_create_gate):
                return False
            if retry_send_baselines is not None:
                # The send-attempt baseline: a retried request already carries
                # prior attempts, so the release keys on advancement past
                # this point, not on a zero count.
                retry_send_baselines.append((request_state, request_state.response_create_attempt_count))
            model_fallback_replay = request_state.precreated_replay_reason == _ACCOUNT_MODEL_UNSUPPORTED_ERROR_CODE
            if _http_bridge_anchor_lacks_safe_replay_body(request_state):
                # Once a continuation is pending upstream, reconnecting without
                # replay cannot complete the current request, while replaying it
                # is unsafe without upstream idempotency guarantees. Proxy-
                # injected anchors and proof-gated client full resends are
                # equivalent to the client's own retry once the anchor is
                # stripped. The latter remains pinned to the current owner.
                return False
            close_classification = _classify_upstream_close(
                session.last_upstream_close_code,
                response_events_seen=request_state.response_event_count,
            )
            close_generation = session.last_upstream_close_generation
            hard_session_affinity = session.key.strength == "hard"
            fresh_hard_request_account_switch_allowed = (
                hard_session_affinity
                and request_state.previous_response_id is None
                and not request_state.hard_continuity_anchor
                and not request_state.proxy_injected_previous_response_id
                and not request_state.file_required_preferred_account
            )
            clean_close_hard_continuation = (
                close_classification == "clean"
                and hard_session_affinity
                and request_state.previous_response_id is not None
            )
            clean_close_hard_continuity_anchor = (
                close_classification == "clean" and hard_session_affinity and request_state.hard_continuity_anchor
            )
            clean_close_retry_for_current_close = (
                close_classification == "clean"
                and request_state.close_replay_generation != close_generation
                and not request_state.pending_close_replay
            )
            additional_clean_close_retry = (
                clean_close_retry_for_current_close
                and request_state.replay_count == 1
                and request_state.response_event_count == 0
                and request_state.clean_close_replay_count < clean_close_retry_max_count
            )
            if request_state.replay_count >= 1 and not additional_clean_close_retry:
                return False
            account_bound_replay = False
            if request_state.previous_response_id is not None:
                require_preferred_reconnect = False
                if account_neutral_recovery:
                    request_state.preferred_account_id = session.account.id
                    switch_text = None
                else:
                    switch_text = _prepare_websocket_request_state_for_account_switch(request_state)
                if switch_text is None:
                    # The retained full body may be retry-safe for continuity
                    # while still naming an account-scoped uploaded file.  In
                    # that case retry on the same owner-bound anchor instead of
                    # letting visible-output replay strip the anchor and migrate.
                    fresh_retry_safe = request_state.fresh_upstream_request_is_retry_safe
                    request_state.fresh_upstream_request_is_retry_safe = False
                    try:
                        request_text = _prepare_websocket_request_state_for_visible_output_replay(request_state)
                    finally:
                        request_state.fresh_upstream_request_is_retry_safe = fresh_retry_safe
                    if request_text is None:
                        return False
                    require_preferred_reconnect = request_state.preferred_account_id is not None
                else:
                    request_text = _prepare_websocket_request_state_for_visible_output_replay(request_state)
                    if request_text is None:
                        return False
                    if not hard_owner_bound:
                        request_state.excluded_account_ids.add(session.account.id)
            else:
                # Account-scoped uploaded files cannot be replayed on a
                # different owner. Keep the preferred account mandatory for
                # both silent recovery and clean-close recovery.
                candidate_text = (
                    request_state.fresh_upstream_request_text
                    if request_state.fresh_upstream_request_is_retry_safe and request_state.fresh_upstream_request_text
                    else request_state.request_text
                )
                # The send boundary decorates durable operations with
                # codex_lb_operation_id after selection. Keep that operation
                # identity on its owner unless a dedicated rebind path has
                # already replaced the operation ID.
                candidate_portable = request_state.operation_id is None and (
                    _websocket_request_text_is_account_neutral_fresh_replay(
                        candidate_text, trusted_ciphertexts=request_state.context_ciphertexts
                    )
                )
                request_text = _prepare_websocket_request_state_for_visible_output_replay(request_state)
                if request_text is None or request_text != candidate_text:
                    return False
                account_bound_replay = not candidate_portable
                require_preferred_reconnect = (
                    account_neutral_recovery or account_bound_replay or request_state.file_required_preferred_account
                )
                if account_neutral_recovery or account_bound_replay:
                    request_state.preferred_account_id = session.account.id
                elif zero_event_replay:
                    request_state.preferred_account_id = session.account.id
                elif not request_state.file_required_preferred_account:
                    turn_state_owner_pinned = request_state.hard_continuity_anchor or (
                        request_state.affinity_policy.codex_session_source == "turn_state"
                        and request_state.preferred_account_id is not None
                    )
                    if hard_owner_bound and (
                        turn_state_owner_pinned
                        or (not model_fallback_replay and not fresh_hard_request_account_switch_allowed)
                    ):
                        request_state.preferred_account_id = session.account.id
                    else:
                        request_state.preferred_account_id = None
                        # An accepted replay whose session affinity may resolve
                        # a hard sticky owner reconnects unexcluded: the owner
                        # is the only account selection can return, so the
                        # exclusion would spin on ``hard_affinity_saturated``
                        # until the bridge request budget ran out.
                        if (
                            model_fallback_replay and not turn_state_owner_pinned
                        ) or _http_bridge_accepted_replay_may_exclude_account(request_state, session):
                            request_state.excluded_account_ids.add(session.account.id)
            if session.account.id in request_state.excluded_account_ids:
                session.upstream_turn_state = None
                session.downstream_turn_state = None
                session.headers = {
                    key: value for key, value in session.headers.items() if key.lower() != "x-codex-turn-state"
                }
            if close_classification == "clean" and not clean_close_retry_for_current_close:
                return False
            owns_close_replay = zero_event_replay or close_classification == "clean"
            if owns_close_replay:
                request_state.pending_close_replay = "clean" if close_classification == "clean" else "transport"
                request_state.close_replay_result = None
                request_state.close_replay_generation = close_generation
            if additional_clean_close_retry:
                request_state.clean_close_replay_count += 1
        retry_jitter_seconds = (
            self._http_bridge_clean_close_retry_jitter_seconds() if additional_clean_close_retry else 0.0
        )
        retry_event = "retry_precreated_clean_close" if additional_clean_close_retry else "retry_precreated"
        _log_http_bridge_event(
            retry_event,
            session.key,
            account_id=session.account.id,
            model=session.request_model,
            detail="accepted_lifecycle_replay" if request_state.replay_downstream_response_id is not None else None,
            pending_count=1,
            cache_key_family=session.key.affinity_kind,
            model_class=_extract_model_class(session.request_model) if session.request_model else None,
        )
        replay_succeeded = False
        reconnect_reader_kwargs = {"restart_reader": True} if restart_reader else {}
        if zero_event_replay:
            reconnect_reader_kwargs["prefer_same_account"] = True
        try:
            if retry_jitter_seconds > 0:
                logger.info(
                    "HTTP bridge clean-close retry jitter request_id=%s sleep_seconds=%.3f",
                    request_state.request_id,
                    retry_jitter_seconds,
                )
                await scheduler_for(self).sleep(retry_jitter_seconds)
                request_deadline = request_state.bridge_request_deadline
                if request_deadline is None:
                    request_deadline = request_state.started_at + _http_bridge_request_budget_seconds(
                        _service_get_settings()
                    )
                now_monotonic = clock.monotonic()
                async with session.pending_lock:
                    request_still_owned = (
                        request_state in session.pending_requests and not request_state.draining_until_terminal
                    )
                if not request_still_owned or now_monotonic >= request_deadline:
                    logger.info(
                        "HTTP bridge clean-close retry abandoned after jitter request_id=%s "
                        "still_owned=%s deadline_expired=%s",
                        request_state.request_id,
                        request_still_owned,
                        now_monotonic >= request_deadline,
                    )
                    return False
            # A fresh hard-session replay may select a replacement account.
            # The admission lease is account-scoped, so release the old
            # account's lease before reconnecting; the post-reconnect path
            # below acquires a lease for the account actually selected.
            if fresh_hard_request_account_switch_allowed:
                if restart_reader:
                    # Stop the old reader before the lease release can suspend.
                    reconnect_reader_kwargs["release_account_response_create_lease"] = True
                else:
                    await self._release_request_state_account_response_create_lease(request_state)
            turn_state_owner_pinned_on_reconnect = request_state.previous_response_id is None and (
                request_state.hard_continuity_anchor
                or (
                    request_state.affinity_policy.codex_session_source == "turn_state"
                    and request_state.preferred_account_id is not None
                )
            )
            if hard_owner_bound and (
                turn_state_owner_pinned_on_reconnect
                or (not model_fallback_replay and not fresh_hard_request_account_switch_allowed)
            ):
                await self._reconnect_http_bridge_session(
                    session,
                    request_state=request_state,
                    require_same_account=True,
                    **reconnect_reader_kwargs,
                )
            elif require_preferred_reconnect:
                await self._reconnect_http_bridge_session(
                    session,
                    request_state=request_state,
                    require_same_account=account_neutral_recovery or account_bound_replay,
                    require_preferred_account=True,
                    **reconnect_reader_kwargs,
                )
            elif clean_close_hard_continuation or clean_close_hard_continuity_anchor:
                await self._reconnect_http_bridge_session(
                    session,
                    request_state=request_state,
                    # Continuity anchors (previous_response_id and turn-state)
                    # are account-bound. Do not migrate them while recovering a
                    # clean handoff close.
                    require_same_account=True,
                    **reconnect_reader_kwargs,
                )
            else:
                await self._reconnect_http_bridge_session(
                    session,
                    request_state=request_state,
                    **reconnect_reader_kwargs,
                )
            # The reconnect may have selected a different account than the one
            # that issued the held lease. Release the stale lease so the
            # acquisition below admits the selected account within its caps.
            held_lease = request_state.account_response_create_lease
            if held_lease is not None and held_lease.account_id != session.account.id:
                await self._release_request_state_account_response_create_lease(request_state)
                stale_deadline = request_state.bridge_request_deadline
                if stale_deadline is None:
                    stale_deadline = request_state.started_at + _http_bridge_request_budget_seconds(
                        _service_get_settings()
                    )
                if clock.monotonic() >= stale_deadline:
                    return False
            if request_state.account_response_create_lease is None:
                current_settings = await _service_get_settings_cache().get()
                request_state.account_response_create_lease = (
                    await self._acquire_account_response_create_lease_or_overload(
                        account_id=session.account.id,
                        request_id=request_state.request_log_id or request_state.request_id,
                        surface="http_bridge",
                        concurrency_caps=effective_account_concurrency_caps(current_settings),
                    )
                )
                request_state.account_response_create_release = self._load_balancer.release_account_lease
            enforce_capacity_retry_deadline = request_state.response_create_admission_reacquire_required
            if enforce_capacity_retry_deadline:
                retry_deadline = request_state.bridge_request_deadline
                if retry_deadline is None:
                    retry_deadline = request_state.started_at + _http_bridge_request_budget_seconds(
                        _service_get_settings()
                    )
                remaining_retry_budget_seconds = retry_deadline - clock.monotonic()
                if remaining_retry_budget_seconds <= 0:
                    request_state.response_create_admission_reacquire_required = False
                    await self._release_request_state_account_response_create_lease(request_state)
                    return False
                try:
                    request_state.response_create_admission = await scheduler_for(self).wait_for(
                        self._get_work_admission().acquire_response_create(),
                        timeout=remaining_retry_budget_seconds,
                    )
                except TimeoutError:
                    request_state.response_create_admission_reacquire_required = False
                    await self._release_request_state_account_response_create_lease(request_state)
                    return False
                request_state.response_create_admission_reacquire_required = False
                if clock.monotonic() >= retry_deadline:
                    if request_state.response_create_admission is not None:
                        request_state.response_create_admission.release()
                        request_state.response_create_admission = None
                    await self._release_request_state_account_response_create_lease(request_state)
                    return False
            if transport_replay or enforce_capacity_retry_deadline:
                async with session.pending_lock:
                    if transport_replay:
                        can_send = transport_replay_is_owned(request_state) and (
                            _http_bridge_admission_timeout_seconds(
                                request_state, math.inf, _service_get_settings(), now=clock.monotonic()
                            )
                            > 0
                        )
                    else:
                        can_send = (
                            request_state in session.pending_requests
                            and request_state.event_queue is not None
                            and not request_state.draining_until_terminal
                        )
                if not can_send:
                    if enforce_capacity_retry_deadline and request_state.response_create_admission is not None:
                        request_state.response_create_admission.release()
                        request_state.response_create_admission = None
                    await self._release_request_state_account_response_create_lease(request_state)
                    return False
            # Do not yield between releasing pending_lock and starting the send.
            request_text = self._http_bridge_text_with_account_installation_id(session, request_state, request_text)
            await _send_http_bridge_request_text_with_archive_id(session, request_state, request_text, clock=clock)
            session.last_used_at = clock.monotonic()
            replay_succeeded = True
            return True
        except (asyncio.CancelledError, UpstreamWebSocketTransportError):
            raise
        except Exception as exc:
            if admitted_failures is not None:
                admitted_failures.append(exc)
            if isinstance(exc, ProxyResponseError) and _http_bridge_is_previous_response_owner_unavailable(exc):
                # Reconnect tears down the old socket before reporting that a
                # continuity-bound owner cannot be reached. Keep that
                # classification through the reader's retirement funnel: the
                # pre-dispatch attempt is not an upstream failure and must not
                # be charged as a ``stream_incomplete`` strike after the
                # half-open probe has already been returned.
                _disarm_response_create_attempt(request_state)
            (
                request_state.error_http_status_override,
                request_state.error_code_override,
                request_state.error_message_override,
                request_state.error_type_override,
                request_state.error_param_override,
            ) = _http_bridge_precreated_retry_failure_error(exc)
            if isinstance(exc, ProxyResponseError):
                logger.info(
                    "HTTP bridge pre-created retry failed with terminal proxy error code=%s message=%s",
                    request_state.error_code_override,
                    request_state.error_message_override,
                )
            else:
                logger.warning("HTTP bridge pre-created retry failed", exc_info=True)
            return False
        finally:
            if owns_close_replay:
                request_state.close_replay_result = replay_succeeded
                request_state.pending_close_replay = None

    async def _retry_http_bridge_precreated_auth_request(
        self: Any,
        session: "_HTTPBridgeSession",
        request_state: _WebSocketRequestState,
        *,
        error_message: str | None,
    ) -> Literal["not_replayable", "retried", "failed"]:
        clock = clock_for(self)
        permanent_failure_code = _websocket_auth_failure_permanent_code(error_message)
        bound_to_current_account = request_state.replay_required_account_id == session.account.id
        if bound_to_current_account and (
            _websocket_auth_failure_requires_reauth(error_message)
            or request_state.auth_replay_counts_by_account.get(session.account.id, 0) > 0
        ):
            failure_code = permanent_failure_code or _WEBSOCKET_AUTH_INVALIDATED_FAILURE_CODE
            await self._load_balancer.mark_permanent_failure(session.account, failure_code)
            setattr(request_state, "account_health_error_handled", True)
            request_state.force_refresh_account_id = None
            request_state.preferred_account_id = None
            request_state.excluded_account_ids.add(session.account.id)
            return "not_replayable"
        request_text = _prepare_websocket_request_state_for_auth_replay(
            request_state,
            current_account_id=session.account.id,
        )
        if request_text is None:
            await self._load_balancer.mark_permanent_failure(session.account, permanent_failure_code)
            setattr(request_state, "account_health_error_handled", True)
            request_state.force_refresh_account_id = None
            request_state.preferred_account_id = None
            request_state.excluded_account_ids.add(session.account.id)
            return "not_replayable"

        if _websocket_auth_failure_requires_reauth(error_message):
            failure_code = permanent_failure_code
        elif request_state.auth_replay_counts_by_account.get(session.account.id, 0) == 0:
            failure_code = None
            request_state.auth_replay_counts_by_account[session.account.id] = 1
            request_state.force_refresh_account_id = session.account.id
            request_state.preferred_account_id = session.account.id
        else:
            failure_code = _WEBSOCKET_AUTH_INVALIDATED_FAILURE_CODE

        if failure_code is not None:
            await self._load_balancer.mark_permanent_failure(session.account, failure_code)
            request_state.force_refresh_account_id = None
            request_state.preferred_account_id = None
            request_state.excluded_account_ids.add(session.account.id)
            if is_http_bridge_account_neutral_replay(
                kind=session.key.affinity_kind,
                key=session.key.affinity_key,
            ):
                setattr(request_state, "account_health_error_handled", True)
                return "not_replayable"

        async with session.pending_lock:
            if request_state not in session.pending_requests:
                session.pending_requests.appendleft(request_state)
                session.queued_request_count += 1

        _log_http_bridge_event(
            "retry_precreated_auth",
            session.key,
            account_id=session.account.id,
            model=session.request_model,
            pending_count=await self._http_bridge_pending_count(session),
            cache_key_family=session.key.affinity_kind,
            model_class=_extract_model_class(session.request_model) if session.request_model else None,
        )
        try:
            await self._reconnect_http_bridge_session(
                session,
                request_state=request_state,
                require_same_account=(
                    bound_to_current_account
                    or is_http_bridge_account_neutral_replay(
                        kind=session.key.affinity_kind,
                        key=session.key.affinity_key,
                    )
                ),
                require_preferred_account=bound_to_current_account,
            )
            request_text = self._http_bridge_text_with_account_installation_id(session, request_state, request_text)
            await _send_http_bridge_request_text_with_archive_id(session, request_state, request_text, clock=clock)
            session.last_used_at = clock.monotonic()
            return "retried"
        except UpstreamWebSocketTransportError:
            raise
        except Exception as exc:
            (
                request_state.error_http_status_override,
                request_state.error_code_override,
                request_state.error_message_override,
                request_state.error_type_override,
                request_state.error_param_override,
            ) = _http_bridge_precreated_retry_failure_error(exc)
            if isinstance(exc, ProxyResponseError):
                logger.info(
                    "HTTP bridge pre-created auth retry failed with terminal proxy error code=%s message=%s",
                    request_state.error_code_override,
                    request_state.error_message_override,
                )
            else:
                logger.warning("HTTP bridge pre-created auth retry failed", exc_info=True)
            return "failed"

    async def _retry_http_bridge_invalid_encrypted_content_request(
        self: Any,
        session: "_HTTPBridgeSession",
        request_state: _WebSocketRequestState,
        *,
        event_type: str | None,
        payload: dict[str, JsonValue] | None,
        has_other_pending_requests: bool,
    ) -> bool:
        """Replay once without ciphertext upstream could not decrypt.

        Only a request with no client-visible output, no other pending request
        and no earlier replay qualifies. The original body carries ciphertext,
        so the existing account-bound replay rules keep the retry on the
        session's account.
        """
        if not rejected_encrypted_content.is_invalid_encrypted_content_event(event_type, payload):
            return False
        dispatched_text = request_state.last_dispatched_request_text or request_state.request_text
        recorded = rejected_encrypted_content.record_rejected(
            dispatched_text,
            clock=clock_for(self),
        )
        can_retry = (
            recorded > 0
            and not has_other_pending_requests
            and request_state.replay_count == 0
            and not request_state.draining_until_terminal
            and _websocket_request_can_replay_before_visible_output(request_state)
        )
        _log_http_bridge_event(
            "invalid_encrypted_content",
            session.key,
            account_id=session.account.id,
            model=session.request_model,
            detail=f"recorded={recorded} retry={can_retry}",
            pending_count=await self._http_bridge_pending_count(session),
            cache_key_family=session.key.affinity_kind,
            model_class=_extract_model_class(session.request_model) if session.request_model else None,
        )
        if not can_retry:
            return False
        previous = (
            request_state.response_id,
            request_state.response_event_count,
            request_state.awaiting_response_created,
            request_state.replay_downstream_response_id,
            request_state.suppress_next_created_downstream,
            request_state.suppress_next_in_progress_downstream,
            request_state.response_create_admission_reacquire_required,
            request_state.error_http_status_override,
            request_state.error_code_override,
            request_state.error_message_override,
            request_state.error_type_override,
            request_state.error_param_override,
        )
        previous_deferred_reasoning_texts = list(request_state.deferred_reasoning_downstream_texts)
        async with session.pending_lock:
            added_to_pending = request_state not in session.pending_requests
            if added_to_pending:
                session.pending_requests.appendleft(request_state)
                session.queued_request_count += 1
            staged = await _stage_websocket_request_state_for_replay(
                request_state,
                create_gate=session.response_create_gate,
                surface="http_bridge",
                trigger="invalid_encrypted_content",
            )
            if not staged and added_to_pending and request_state in session.pending_requests:
                session.pending_requests.remove(request_state)
                if _http_bridge_request_counts_against_queue(request_state):
                    session.queued_request_count = max(0, session.queued_request_count - 1)
        if not staged:
            return False
        _clear_websocket_deferred_reasoning_downstream_texts(request_state)
        # Keep the request in session.pending_requests if the replay raises
        # UpstreamWebSocketTransportError so the reader failure path can
        # publish its terminal event; only clean up on a normal False return.
        previous_preserve_upstream_terminal = request_state.preserve_upstream_terminal_on_retry_failure
        request_state.preserve_upstream_terminal_on_retry_failure = True
        try:
            retried = await self._retry_http_bridge_precreated_request(session, request_state=request_state)
        finally:
            request_state.preserve_upstream_terminal_on_retry_failure = previous_preserve_upstream_terminal
        if not retried:
            async with session.pending_lock:
                if request_state in session.pending_requests:
                    session.pending_requests.remove(request_state)
                    if _http_bridge_request_counts_against_queue(request_state):
                        session.queued_request_count = max(0, session.queued_request_count - 1)
            (
                request_state.response_id,
                request_state.response_event_count,
                request_state.awaiting_response_created,
                request_state.replay_downstream_response_id,
                request_state.suppress_next_created_downstream,
                request_state.suppress_next_in_progress_downstream,
                request_state.response_create_admission_reacquire_required,
                request_state.error_http_status_override,
                request_state.error_code_override,
                request_state.error_message_override,
                request_state.error_type_override,
                request_state.error_param_override,
            ) = previous
            request_state.deferred_reasoning_downstream_texts = previous_deferred_reasoning_texts
        return retried

    async def _retry_http_bridge_security_work_request(
        self: Any,
        session: "_HTTPBridgeSession",
        request_state: _WebSocketRequestState,
    ) -> bool:
        clock = clock_for(self)
        if session.account.security_work_authorized:
            return False
        if request_state.response_id is not None:
            return False
        if request_state.replay_count >= 1:
            return False
        if is_http_bridge_account_neutral_replay(
            kind=session.key.affinity_kind,
            key=session.key.affinity_key,
        ):
            return False
        if request_state.file_required_preferred_account:
            return False
        if not _websocket_request_can_replay_before_visible_output(request_state):
            return False
        retry_text = _prepare_websocket_request_state_for_account_switch(request_state)
        if retry_text is None:
            return False

        owner_account_id = session.account.id
        previous_replay_count = request_state.replay_count
        previous_response_id = request_state.response_id
        previous_response_event_count = request_state.response_event_count
        previous_upstream_model_output_seen = request_state.upstream_model_output_seen
        previous_affinity_policy = request_state.affinity_policy
        previous_affinity_observation = request_state.affinity_observation
        previous_session_affinity = session.affinity
        previous_session_codex_session = session.codex_session
        previous_session_upstream_turn_state = session.upstream_turn_state
        previous_session_downstream_turn_state = session.downstream_turn_state
        previous_session_turn_state_aliases = set(session.downstream_turn_state_aliases)
        previous_session_turn_state_alias_registration_generations = dict(
            session.turn_state_alias_registration_generations
        )
        previous_session_headers = session.headers
        request_state.preferred_account_id = None
        request_state.excluded_account_ids.add(owner_account_id)
        request_state.affinity_policy = replace(
            request_state.affinity_policy,
            key=None,
            kind=None,
            reallocate_sticky=True,
        )
        if previous_affinity_observation is not None:
            request_state.affinity_observation = AffinityObservation.retaining_source(
                previous_affinity_observation.source, request_state.affinity_policy
            )
        replacement_session_affinity = replace(
            session.affinity,
            key=None,
            kind=None,
            reallocate_sticky=True,
            codex_session_source=None,
        )

        request_state.replay_count += 1
        request_state.response_id = None
        request_state.response_event_count = 0
        request_state.upstream_model_output_seen = False
        _clear_websocket_deferred_reasoning_downstream_texts(request_state)
        request_state.awaiting_response_created = True
        if retry_text != request_state.request_text:
            _bind_http_bridge_proxy_injected_anchor(
                self,
                request_state,
                response_id=None,
                proxy_injected=False,
            )
            request_state.request_text = retry_text

        async with session.pending_lock:
            if request_state not in session.pending_requests:
                session.pending_requests.append(request_state)
                session.queued_request_count += 1

        _log_http_bridge_event(
            "retry_security_work_authorized",
            session.key,
            account_id=session.account.id,
            model=session.request_model,
            pending_count=await self._http_bridge_pending_count(session),
            cache_key_family=session.key.affinity_kind,
            model_class=_extract_model_class(session.request_model) if session.request_model else None,
        )
        reconnected = False
        operation_rebound_for_retry = False
        security_retry_send_started = False

        def mark_security_retry_send_started() -> None:
            nonlocal security_retry_send_started
            security_retry_send_started = True

        try:
            request_state.precreated_replay_account_id = session.account.id
            await self._release_request_state_account_response_create_lease(request_state)
            await _call_with_supported_optional_kwargs(
                self._reconnect_http_bridge_session,
                session,
                optional_kwargs={
                    "owner_rebind_affinity": previous_session_affinity,
                    "selection_affinity": replacement_session_affinity,
                },
                request_state=request_state,
                require_security_work_authorized=True,
            )
            reconnected = True
            settings = await _service_get_settings_cache().get()
            request_state.account_response_create_lease = await self._acquire_account_response_create_lease_or_overload(
                account_id=session.account.id,
                request_id=request_state.request_id,
                surface="http_bridge_security_retry",
                concurrency_caps=effective_account_concurrency_caps(settings),
            )
            request_state.account_response_create_release = self._load_balancer.release_account_lease
            if session.account.id != owner_account_id:
                if (
                    previous_session_affinity.codex_session_source in {"session_header", "thread_header"}
                    and previous_session_affinity.selection_key is not None
                    and previous_session_affinity.kind is not None
                ):
                    async with self._repo_factory() as repos:
                        await repos.sticky_sessions.upsert(
                            previous_session_affinity.selection_key,
                            session.account.id,
                            kind=previous_session_affinity.kind,
                        )
            if (
                request_state.operation_registered
                and request_state.operation_id is not None
                and request_state.operation_fingerprint is not None
                and session.durable_session_id is not None
                and session.durable_owner_epoch is not None
            ):
                record_operation = getattr(self._durable_bridge, "record_operation", None)
                if not callable(record_operation):
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "Security-work recovery operation could not be re-fenced; retry the request.",
                        ),
                    )
                rebound_operation = await record_operation(
                    operation_id=request_state.operation_id,
                    session_id=session.durable_session_id,
                    instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                    owner_epoch=session.durable_owner_epoch,
                    request_fingerprint=request_state.operation_fingerprint,
                    api_key_scope=durable_bridge_api_key_scope(session.key.api_key_id),
                    account_id=session.account.id,
                    model=request_state.model,
                    parent_response_id=request_state.operation_parent_response_id or request_state.previous_response_id,
                )
                if rebound_operation is None or getattr(rebound_operation, "state", None) != "submitted":
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "bridge_continuity_persistence_failed",
                            "Security-work recovery operation could not be re-fenced; retry the request.",
                        ),
                    )
                request_state.operation_session_id = session.durable_session_id
                request_state.operation_owner_epoch = session.durable_owner_epoch
                operation_rebound_for_retry = True
            retry_text = self._http_bridge_text_with_account_installation_id(session, request_state, retry_text)
            await _send_http_bridge_request_text_with_archive_id(
                session,
                request_state,
                retry_text,
                on_send_started=mark_security_retry_send_started,
                clock=clock,
            )
            session.last_used_at = clock.monotonic()
            return True
        except UpstreamWebSocketTransportError:
            raise
        except Exception as exc:
            logger.warning("HTTP bridge security-work retry failed", exc_info=True)
            operation_owner_epoch = _http_bridge_operation_owner_epoch(session)
            if (
                operation_rebound_for_retry
                and not security_retry_send_started
                and request_state.operation_id is not None
                and session.durable_session_id is not None
                and operation_owner_epoch is not None
            ):
                update_operation = getattr(self._durable_bridge, "update_operation", None)
                if callable(update_operation):
                    try:
                        restored = await update_operation(
                            operation_id=request_state.operation_id,
                            session_id=session.durable_session_id,
                            instance_id=_service_get_settings().http_responses_session_bridge_instance_id,
                            owner_epoch=operation_owner_epoch,
                            state="failed",
                        )
                        if not restored:
                            logger.info(
                                "HTTP bridge security retry failed to restore operation fence operation_id=%s",
                                request_state.operation_id,
                            )
                    except Exception:
                        logger.warning(
                            "Failed to restore HTTP bridge security retry operation operation_id=%s",
                            request_state.operation_id,
                            exc_info=True,
                        )
            if isinstance(exc, ProxyResponseError):
                error = _parse_openai_error(exc.payload)
                code = _normalize_error_code(error.code if error else None, error.type if error else None)
                if request_state.event_queue is not None and code in {
                    _NO_SECURITY_WORK_AUTHORIZED_ACCOUNTS_CODE,
                    SECURITY_WORK_AUTHORIZED_ACCOUNTS_EXHAUSTED,
                }:
                    await _enqueue_http_bridge_event(
                        request_state,
                        request_state.event_queue,
                        format_sse_event(
                            _security_work_advisory_event(
                                code=_NO_SECURITY_WORK_AUTHORIZED_ACCOUNTS_CODE,
                                message=_SECURITY_WORK_NO_AUTHORIZED_ACCOUNTS_MESSAGE,
                                request_id=request_state.request_log_id or request_state.request_id,
                                action="forward_original_security_work_error",
                            )
                        ),
                        nonblocking_preconsumer=True,
                        scheduler=scheduler_for(self),
                        clock=clock_for(self),
                    )
            async with session.pending_lock:
                if request_state in session.pending_requests:
                    session.pending_requests.remove(request_state)
                    session.queued_request_count = max(0, session.queued_request_count - 1)
            if reconnected:
                # Ownership and the replacement socket were already swapped,
                # but response.create never reached that socket.  Retire the
                # replacement instead of leaving a live bridge with aliases
                # rebound to a turn that was never submitted.
                session.upstream_control.reconnect_requested = True
                session.upstream_control.retire_after_drain = True
                await self._retire_http_bridge_after_drain_if_ready(session)
            else:
                request_state.replay_count = previous_replay_count
                request_state.response_id = previous_response_id
                request_state.response_event_count = previous_response_event_count
                request_state.upstream_model_output_seen = previous_upstream_model_output_seen
                _clear_websocket_deferred_reasoning_downstream_texts(request_state)
                request_state.affinity_policy = previous_affinity_policy
                request_state.affinity_observation = previous_affinity_observation
                session.affinity = previous_session_affinity
                session.codex_session = previous_session_codex_session
                session.upstream_turn_state = previous_session_upstream_turn_state
                session.downstream_turn_state = previous_session_downstream_turn_state
                async with self._http_bridge_lock:
                    session.downstream_turn_state_aliases.update(previous_session_turn_state_aliases)
                    session.turn_state_alias_registration_generations.update(
                        previous_session_turn_state_alias_registration_generations
                    )
                    _register_http_bridge_turn_state_aliases_locked(self, session)
                session.headers = previous_session_headers
            return False

    async def _claim_http_bridge_replacement_before_swap(
        self: Any,
        session: "_HTTPBridgeSession",
        *,
        account_id: str,
        upstream: Any,
        release_selected_account_lease: Any,
        owner_rebind_affinity: _AffinityPolicy,
    ) -> None:
        if account_id == session.account.id:
            return
        try:
            if owner_rebind_affinity.legacy_selection_key is not None:
                async with self._repo_factory() as repos:
                    # A goal restart abandons only session-header interpretation
                    # of the legacy raw row. Preserve that typed capability here:
                    # omitting it would resurrect the retained turn-state owner
                    # during a later security-authorized replacement.
                    legacy_owner_id = await repos.sticky_sessions.get_account_id(
                        owner_rebind_affinity.legacy_selection_key,
                        # The new thread row may be PROMPT_CACHE, but the raw
                        # compatibility row has always been CODEX_SESSION and
                        # remains durable hard ownership.
                        kind=StickySessionKind.CODEX_SESSION,
                        max_age_seconds=None,
                        continuity_source=(owner_rebind_affinity.legacy_continuity_source or "session_header"),
                    )
                if legacy_owner_id is not None and legacy_owner_id != account_id:
                    raise ProxyResponseError(
                        502,
                        openai_error(
                            "continuity_owner_conflict",
                            "Security retry conflicts with a legacy continuity owner.",
                            error_type="server_error",
                        ),
                    )
            if session.durable_session_id is not None:
                await _call_with_supported_optional_kwargs(
                    self._claim_durable_http_bridge_session,
                    session,
                    optional_kwargs={
                        "claim_account_id": account_id,
                        "clear_latest_turn_state": True,
                    },
                    allow_takeover=True,
                    force_owner_epoch_advance=True,
                )
        except BaseException:
            try:
                await upstream.close()
            except Exception:
                logger.debug("Failed to close unclaimed HTTP bridge replacement websocket", exc_info=True)
            await release_selected_account_lease()
            raise
