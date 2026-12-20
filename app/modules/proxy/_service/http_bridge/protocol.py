from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any, Protocol

from app.core.clients.proxy import ProxyResponseError
from app.core.clock import Clock, Scheduler
from app.core.openai.requests import ResponsesRequest
from app.db.models import Account
from app.modules.proxy._service.support import _HTTPBridgeSession, _HTTPBridgeSessionKey, _WebSocketRequestState
from app.modules.proxy.durable_bridge_repository import DurableBridgeAliasRegistrationReceipt
from app.modules.proxy.load_balancer import AccountSelection


class _HTTPBridgeServiceProtocol(Protocol):
    _repo_factory: Any
    _encryptor: Any
    _clock: Clock
    _scheduler: Scheduler
    _remaining_budget_seconds: Any
    _load_balancer: Any
    _http_client: Any
    _ring_membership: Any
    _durable_bridge: Any
    _durable_bridge_coordinator: Any
    _http_bridge_owner_client: Any
    _http_bridge_sessions: Any
    _http_bridge_detached_sessions: Any
    _http_bridge_denied_anchor_fences: Any
    _http_bridge_denied_anchor_fence_generation: int
    _http_bridge_inflight_sessions: Any
    _http_bridge_turn_state_index: Any
    _http_bridge_previous_response_index: Any
    _sessions: Any
    _session_lock: Any
    _pending_lock: Any
    _inflight_session_creates: Any
    _background_cleanup_tasks: Any
    _http_bridge_background_cleanup_failed: bool
    _http_bridge_draining: bool
    _http_bridge_lock: Any
    _work_admission: Any

    async def _ensure_fresh_with_budget(
        self, account: Account, *, force: bool = False, timeout_seconds: float | None = None
    ) -> Account: ...

    async def _select_account_with_budget_for_stream(self, deadline: float, **kwargs: Any) -> AccountSelection: ...

    def _raise_for_unsupported_input_image_references(self, payload: ResponsesRequest) -> None: ...
    async def _resolve_file_account_for_responses(
        self, payload: ResponsesRequest, headers: Mapping[str, str]
    ) -> str | None: ...
    async def _resolve_forwarded_file_account_for_responses(
        self,
        payload: ResponsesRequest,
        headers: Mapping[str, str],
        *,
        forwarded_file_owner_account_id: str | None,
        require_forwarded_file_owner: bool = False,
    ) -> str | None: ...
    async def _fail_pending_websocket_requests(self, *args: Any, **kwargs: Any) -> bool: ...
    async def _finalize_websocket_request_state(self, *args: Any, **kwargs: Any) -> None: ...
    async def _next_websocket_receive_timeout(self, *args: Any, **kwargs: Any) -> Any: ...
    async def close_all_http_bridge_sessions(self) -> bool: ...
    async def _close_http_bridge_session_bounded(self, session: _HTTPBridgeSession, *, reason: str) -> None: ...
    async def _close_http_bridge_session(
        self,
        session: _HTTPBridgeSession,
        *,
        turn_state_lock_held: bool = False,
        release_durable_session: bool = True,
    ) -> None: ...
    async def _drain_http_bridge_background_cleanup_tasks(self, *, reason: str) -> bool: ...
    async def _fail_http_bridge_inflight_session_creation(
        self,
        key: _HTTPBridgeSessionKey,
        inflight_future: asyncio.Future[_HTTPBridgeSession] | None,
        exc: BaseException,
    ) -> bool: ...
    async def _retire_http_bridge_after_drain_if_ready(
        self,
        session: _HTTPBridgeSession,
        *,
        lock_wait_timeout_seconds: float | None = None,
    ) -> bool: ...
    async def _release_http_bridge_retry_circuit_half_open(
        self,
        session: _HTTPBridgeSession,
        *,
        detail: str,
        probe_owner: object | None = None,
        expected_half_open_until: float | None = None,
        expected_half_open_generation: int | None = None,
    ) -> bool: ...
    async def _release_http_bridge_admission_preregistration(
        self,
        session: _HTTPBridgeSession,
        *,
        request_state: _WebSocketRequestState,
    ) -> bool: ...
    async def _retire_idle_http_bridge_session_on_cooldown_suppression(
        self,
        session: _HTTPBridgeSession,
        *,
        owned_unanchored_handoff: bool,
    ) -> bool: ...
    async def _refresh_durable_http_bridge_session(self, session: _HTTPBridgeSession) -> None: ...
    def _http_bridge_pending_count_nowait(self, session: _HTTPBridgeSession, *, context: str) -> int | None: ...
    async def abandon_stale_http_bridge_operations(self) -> int: ...
    def _detach_http_bridge_session_locked(
        self,
        key: _HTTPBridgeSessionKey,
        *,
        expected_session: _HTTPBridgeSession | None = None,
        mark_closed: bool = True,
    ) -> _HTTPBridgeSession | None: ...
    def _take_all_http_bridge_sessions_locked(
        self,
    ) -> tuple[list[_HTTPBridgeSession], list[asyncio.Future[_HTTPBridgeSession]]]: ...
    def _unregister_http_bridge_turn_states_locked(self, session: _HTTPBridgeSession) -> None: ...
    def _unregister_http_bridge_previous_response_ids_locked(self, session: _HTTPBridgeSession) -> None: ...
    def _unregister_http_bridge_previous_response_id_locked(
        self,
        session: _HTTPBridgeSession,
        response_id: str,
    ) -> None: ...
    async def _register_http_bridge_turn_state_impl(
        self,
        session: _HTTPBridgeSession,
        turn_state: str,
        *,
        synthesized: bool = False,
    ) -> bool: ...
    async def _register_http_bridge_turn_state_core(
        self,
        session: _HTTPBridgeSession,
        turn_state: str,
        *,
        reversible: bool,
        synthesized: bool,
    ) -> tuple[bool, DurableBridgeAliasRegistrationReceipt | None]: ...
    async def _rollback_http_bridge_recovery_turn_state_registration(
        self,
        receipt: DurableBridgeAliasRegistrationReceipt,
    ) -> bool: ...
    async def _register_http_bridge_previous_response_id_impl(
        self,
        session: _HTTPBridgeSession,
        response_id: str,
        *,
        input_item_count: int | None = None,
        input_full_fingerprint: str | None = None,
        pending_tool_calls: Mapping[str, str] | None = None,
    ) -> bool: ...
    async def _unregister_http_bridge_previous_response_id(
        self,
        session: _HTTPBridgeSession,
        response_id: str,
        *,
        expected_durable_session_id: str | None = None,
        expected_durable_owner_epoch: int | None = None,
    ) -> bool: ...
    def _schedule_http_bridge_session_closes(
        self,
        sessions: list[_HTTPBridgeSession],
        *,
        reason: str,
    ) -> None: ...
    async def _open_upstream_websocket_with_budget(self, *args: Any, **kwargs: Any) -> Any: ...
    async def _resolve_websocket_previous_response_owner(self, *args: Any, **kwargs: Any) -> Any: ...
    async def _acquire_request_state_response_create_admission(self, *args: Any, **kwargs: Any) -> None: ...
    async def _handle_proxy_error(self, account: Account, exc: ProxyResponseError) -> None: ...
    async def _handle_stream_error(
        self, account: Account, error: Any, code: str, http_status: int | None = None
    ) -> Any: ...

    _write_request_log: Any

    def _build_additional_rate_limits(self, *args: Any, **kwargs: Any) -> Any: ...
    def _start_request_state_api_key_reservation_heartbeat(self, *args: Any, **kwargs: Any) -> None: ...
    def _cancel_request_state_api_key_reservation_heartbeat(self, *args: Any, **kwargs: Any) -> None: ...
    async def _maybe_touch_request_state_api_key_reservation(self, *args: Any, **kwargs: Any) -> None: ...
    async def _reserve_websocket_api_key_usage(self, *args: Any, **kwargs: Any) -> Any: ...
    async def _release_websocket_reservation(self, *args: Any, **kwargs: Any) -> None: ...
    async def _extend_websocket_reservation(self, *args: Any, **kwargs: Any) -> None: ...
    async def _release_websocket_request_state_reservation(self, *args: Any, **kwargs: Any) -> None: ...
    async def _drain_deferred_account_error_backoffs(self, *args: Any, **kwargs: Any) -> None: ...
    async def _release_request_state_account_response_create_lease(
        self, request_state: _WebSocketRequestState
    ) -> None: ...

    def _schedule_cancel_safe_cleanup(self, *args: Any, **kwargs: Any) -> None: ...
