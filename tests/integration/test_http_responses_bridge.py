from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import socket
import time
from collections import deque
from collections.abc import AsyncGenerator
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

import app.core.middleware.dashboard_overrides as dashboard_overrides_middleware_module
import app.modules.proxy.load_balancer as load_balancer_module
import app.modules.proxy.service as proxy_module
from app.core.clients.proxy import ProxyResponseError
from app.core.clients.proxy_websocket import (
    UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE,
    UpstreamWebSocketTransportError,
)
from app.core.clients.proxy_websocket import UpstreamWebSocketMessage as _FakeUpstreamMessage
from app.core.clock import REAL_CLOCK, REAL_SCHEDULER, RealScheduler
from app.core.config.dashboard_overrides import with_dashboard_overrides
from app.core.config.settings import Settings
from app.core.errors import openai_error
from app.core.openai.model_registry import ModelRegistry
from app.core.utils.request_id import (
    reset_request_id,
    reset_request_scope_id,
    set_request_id,
    set_request_scope_id,
)
from app.core.utils.time import to_utc_naive, utcnow
from app.db.models import (
    Account,
    AccountStatus,
    ApiKeyUsageReservation,
    ApiKeyUsageReservationItem,
    DashboardSettings,
    HttpBridgeSessionAlias,
    HttpBridgeSessionRecord,
    HttpBridgeSessionState,
    RequestLog,
    StickySession,
)
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.api_keys.service import (
    API_KEY_USAGE_RESERVATION_DEFAULT_INPUT_TOKENS,
    API_KEY_USAGE_RESERVATION_DEFAULT_OUTPUT_TOKENS,
)
from app.modules.proxy._service import support as proxy_support
from app.modules.proxy._service.http_bridge import helpers as http_bridge_helpers_module
from app.modules.proxy._service.http_bridge import mixin as http_bridge_mixin_module
from app.modules.proxy._service.http_bridge import owner_forwarding as http_bridge_owner_forwarding_module
from app.modules.proxy._service.http_bridge import quarantine as http_bridge_quarantine_module
from app.modules.proxy._service.http_bridge import request_submit as http_bridge_request_submit_module
from app.modules.proxy._service.http_bridge import retry_circuit as http_bridge_retry_circuit_module
from app.modules.proxy._service.http_bridge import streaming as http_bridge_streaming_module
from app.modules.proxy._service.http_bridge import upstream_events as http_bridge_upstream_events_module
from app.modules.proxy._service.http_bridge.helpers import (
    _make_http_bridge_session_header_fallback_key,
    _release_http_bridge_unanchored_handoff,
    _reserve_http_bridge_unanchored_handoff,
)
from app.modules.proxy.affinity import _codex_session_selection_key
from app.modules.proxy.durable_bridge_repository import DurableBridgeRepository, durable_bridge_hash
from app.modules.proxy.http_bridge_event_batcher import TerminalOperationEventAppendResult
from app.modules.proxy.load_balancer import (
    CONTINUITY_OWNER_POLICY_CONFLICT,
    CONTINUITY_OWNER_UNAVAILABLE,
    AccountSelection,
    CatalogOmissionQuotaAdmission,
)
from app.modules.proxy.sticky_repository import StickySessionsRepository
from app.modules.usage.repository import AdditionalUsageRepository
from tests.simulation.virtual_time import VirtualClock, VirtualScheduler

pytestmark = pytest.mark.integration
_TEST_SYNC_TIMEOUT_SECONDS = 5.0


@pytest_asyncio.fixture(autouse=True)
async def _cleanup_http_bridge_sessions(app_instance):
    yield
    service = get_proxy_service_for_app(app_instance)
    async with service._http_bridge_lock:
        sessions = list(service._http_bridge_sessions.values())
        inflight_sessions = list(service._http_bridge_inflight_sessions.values())
        service._http_bridge_sessions.clear()
        service._http_bridge_inflight_sessions.clear()
        service._http_bridge_turn_state_index.clear()
        service._http_bridge_previous_response_index.clear()
    for session in sessions:
        await service._close_http_bridge_session(session)
    for inflight_future in inflight_sessions:
        if not inflight_future.done():
            inflight_future.cancel()


def _encode_jwt(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"header.{body}.sig"


def _make_auth_json(account_id: str, email: str, *, plan_type: str = "plus") -> dict:
    payload = {
        "email": email,
        "chatgpt_account_id": account_id,
        "https://api.openai.com/auth": {"chatgpt_plan_type": plan_type},
    }
    return {
        "tokens": {
            "idToken": _encode_jwt(payload),
            "accessToken": "access-token",
            "refreshToken": "refresh-token",
            "accountId": account_id,
        },
    }


async def _collect_sse_events(
    async_client,
    path: str,
    *,
    json_body: dict,
    headers: dict[str, str] | None = None,
) -> list[dict]:
    async with async_client.stream("POST", path, json=json_body, headers=headers) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line.startswith("data: ")]
    return [
        event
        for line in lines
        if line[6:] != "[DONE]"
        if (event := json.loads(line[6:])).get("type") != "codex.keepalive"
    ]


async def _collect_sse_events_with_headers(
    async_client,
    path: str,
    *,
    json_body: dict,
    headers: dict[str, str] | None = None,
) -> tuple[list[dict], dict[str, str]]:
    async with async_client.stream("POST", path, json=json_body, headers=headers) as response:
        assert response.status_code == 200
        response_headers = dict(response.headers)
        lines = [line async for line in response.aiter_lines() if line.startswith("data: ")]
    return [
        event
        for line in lines
        if line[6:] != "[DONE]"
        if (event := json.loads(line[6:])).get("type") != "codex.keepalive"
    ], response_headers


def _assert_created_text_delta_completed(events: list[dict]) -> None:
    assert [event["type"] for event in events] == [
        "response.created",
        "response.output_text.delta",
        "response.completed",
    ]
    assert events[1]["delta"] == "OK"


async def _import_account(async_client, account_id: str, email: str, *, plan_type: str = "plus") -> str:
    auth_json = _make_auth_json(account_id, email, plan_type=plan_type)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200
    return response.json()["accountId"]


async def _get_account(account_id: str) -> Account:
    async with SessionLocal() as session:
        result = await session.execute(select(Account).where(Account.id == account_id))
        account = result.scalar_one()
        session.expunge(account)
        return account


async def _wait_for_event(event: asyncio.Event, *, timeout: float = _TEST_SYNC_TIMEOUT_SECONDS) -> None:
    await asyncio.wait_for(event.wait(), timeout=timeout)


async def _replace_http_bridge_upstream_reader(
    service: proxy_module.ProxyService,
    session: proxy_module._HTTPBridgeSession,
    upstream: proxy_module.UpstreamWebSocket,
) -> None:
    reader = session.upstream_reader
    if reader is not None:
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reader
    session.upstream = upstream
    session.closed = False
    session.upstream_control = proxy_module._WebSocketUpstreamControl()
    session.upstream_reader = asyncio.create_task(service._relay_http_bridge_upstream_messages(session))


class _SettingsCache:
    def __init__(self, settings: DashboardSettings) -> None:
        self._settings = settings

    async def get(self) -> DashboardSettings:
        return self._settings


def _make_app_settings(
    *,
    enabled: bool,
    max_sessions: int = 128,
    queue_limit: int = 8,
    codex_prewarm_enabled: bool = False,
    instance_id: str = "instance-a",
    instance_ring: list[str] | None = None,
    inline_images_enabled: bool | None = None,
) -> Settings:
    # ``inline_images_enabled=None`` (the default) OMITS the field so the
    # production default (True, allow-bounded-inline-images-on-bridge)
    # applies; passing an explicit bool pins the field (False = rollback).
    overrides: dict[str, Any] = (
        {}
        if inline_images_enabled is None
        else {"http_responses_session_bridge_inline_images_enabled": inline_images_enabled}
    )
    return Settings(
        _env_file=None,
        http_responses_session_bridge_enabled=enabled,
        http_responses_session_bridge_codex_prewarm_enabled=codex_prewarm_enabled,
        http_responses_session_bridge_max_sessions=max_sessions,
        http_responses_session_bridge_queue_limit=queue_limit,
        http_responses_session_bridge_instance_id=instance_id,
        http_responses_session_bridge_instance_ring=list(instance_ring or []),
        proxy_request_budget_seconds=75.0,
        compact_request_budget_seconds=75.0,
        transcription_request_budget_seconds=120.0,
        stream_idle_timeout_seconds=300.0,
        **overrides,
    )


def _make_dashboard_settings(
    *,
    prefer_earlier_reset_accounts: bool = False,
    gateway_safe_mode: bool = False,
    prompt_cache_idle_ttl_seconds: int | float = 3600,
    codex_prewarm_enabled: bool | None = None,
) -> DashboardSettings:
    return DashboardSettings(
        id=1,
        sticky_threads_enabled=False,
        upstream_stream_transport="auto",
        # This suite exercises the bridge itself. Tests for policy-driven
        # bypass override this explicitly (for example, ``always_http``).
        http_downstream_transport_policy="always_websocket",
        prefer_earlier_reset_accounts=prefer_earlier_reset_accounts,
        routing_strategy="usage_weighted",
        openai_cache_affinity_max_age_seconds=300,
        import_without_overwrite=False,
        totp_required_on_login=False,
        api_key_auth_enabled=False,
        http_responses_session_bridge_prompt_cache_idle_ttl_seconds=int(prompt_cache_idle_ttl_seconds),
        http_responses_session_bridge_gateway_safe_mode=gateway_safe_mode,
        # M3 codex prewarm: NULL inherits the env alias passed to _make_app_settings.
        http_responses_session_bridge_codex_prewarm_enabled=codex_prewarm_enabled,
        sticky_reallocation_budget_threshold_pct=95.0,
    )


def _install_proxy_settings(
    monkeypatch: pytest.MonkeyPatch,
    *,
    app_settings: Settings,
    dashboard_settings: DashboardSettings,
    admission_wait_timeout_seconds: float = 0.05,
) -> None:
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _SettingsCache(dashboard_settings))
    # The request entry point binds the dashboard overlay from the settings-cache
    # snapshot, and the proxy facade applies it to every ``Settings`` read; point
    # the middleware at the same fake row so the dashboard-managed switches (M3
    # codex prewarm) reach the bridge the way they do in production.
    monkeypatch.setattr(
        dashboard_overrides_middleware_module, "get_settings_cache", lambda: _SettingsCache(dashboard_settings)
    )
    monkeypatch.setattr(proxy_module, "get_settings", lambda: with_dashboard_overrides(app_settings))
    # The admission wait is a fixed constant (ADMISSION_WAIT_TIMEOUT_SECONDS); the
    # bridge tests shorten it through the service's module-level seam.
    monkeypatch.setattr(proxy_module, "_proxy_admission_wait_timeout_seconds", lambda: admission_wait_timeout_seconds)


def _install_bridge_settings(monkeypatch: pytest.MonkeyPatch, *, enabled: bool) -> None:
    _install_bridge_settings_with_limits(monkeypatch, enabled=enabled)


def _install_bridge_settings_with_limits(
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled: bool,
    max_sessions: int = 128,
    queue_limit: int = 8,
    admission_wait_timeout_seconds: float = 0.05,
    codex_idle_ttl_seconds: float = 900.0,
    prompt_cache_idle_ttl_seconds: float = 3600.0,
    codex_prewarm_enabled: bool = False,
    codex_prewarm_dashboard: bool | None = None,
    gateway_safe_mode: bool = False,
    prefer_earlier_reset_accounts: bool = False,
    instance_id: str = "instance-a",
    instance_ring: list[str] | None = None,
) -> None:
    # The Codex idle TTL is a fixed module constant; the seam is the constant.
    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", codex_idle_ttl_seconds)
    _install_proxy_settings(
        monkeypatch,
        admission_wait_timeout_seconds=admission_wait_timeout_seconds,
        app_settings=_make_app_settings(
            enabled=enabled,
            max_sessions=max_sessions,
            queue_limit=queue_limit,
            codex_prewarm_enabled=codex_prewarm_enabled,
            instance_id=instance_id,
            instance_ring=instance_ring,
        ),
        dashboard_settings=_make_dashboard_settings(
            prefer_earlier_reset_accounts=prefer_earlier_reset_accounts,
            gateway_safe_mode=gateway_safe_mode,
            prompt_cache_idle_ttl_seconds=prompt_cache_idle_ttl_seconds,
            codex_prewarm_enabled=codex_prewarm_dashboard,
        ),
    )


class _FakeBridgeUpstreamWebSocket:
    def __init__(self, response_id_prefix: str = "resp_bridge") -> None:
        self.sent_text: list[str] = []
        self.closed = False
        self.response_id_prefix = response_id_prefix
        self._messages: asyncio.Queue[_FakeUpstreamMessage] = asyncio.Queue()

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        response_id = f"{self.response_id_prefix}_{len(self.sent_text)}"
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": response_id, "object": "response", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            )
        )
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "object": "response",
                            "status": "completed",
                            "output": [
                                {
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [{"type": "output_text", "text": "OK"}],
                                }
                            ],
                            "usage": {
                                "input_tokens": 24,
                                "output_tokens": 2,
                                "total_tokens": 26,
                                "input_tokens_details": {"cached_tokens": 20},
                                "output_tokens_details": {"reasoning_tokens": 0},
                            },
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )

    async def send_bytes(self, data: bytes) -> None:
        raise AssertionError(f"Unexpected binary frame: {data!r}")

    async def receive(self) -> _FakeUpstreamMessage:
        return await self._messages.get()

    async def close(self) -> None:
        self.closed = True

    def response_header(self, name: str) -> str | None:
        del name
        return None


class _InterruptedCustomToolUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """First response completes with an unresolved ``custom_tool_call``."""

    def __init__(self, response_id_prefix: str = "resp_bridge", *, emit_added: bool = False) -> None:
        super().__init__(response_id_prefix)
        self._emit_added = emit_added

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        response_id = f"resp_bridge_custom_{len(self.sent_text)}"
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": response_id, "object": "response", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            )
        )
        if len(self.sent_text) == 1:
            if self._emit_added:
                await self._messages.put(
                    _FakeUpstreamMessage(
                        "text",
                        text=json.dumps(
                            {
                                "type": "response.output_item.added",
                                "response_id": response_id,
                                "item": {
                                    "id": "ctc_shell",
                                    "type": "custom_tool_call",
                                    "status": "in_progress",
                                    "call_id": "call_custom_shell",
                                    "name": "shell",
                                    "input": "",
                                },
                                "output_index": 0,
                            },
                            separators=(",", ":"),
                        ),
                    )
                )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.output_item.done",
                            "response_id": response_id,
                            "item": {
                                "id": "ctc_shell",
                                "type": "custom_tool_call",
                                "status": "completed",
                                "call_id": "call_custom_shell",
                                "name": "shell",
                                "input": "pwd",
                            },
                            "output_index": 0,
                        },
                        separators=(",", ":"),
                    ),
                )
            )
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "object": "response",
                            "status": "completed",
                            "output": [
                                {
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [{"type": "output_text", "text": "OK"}],
                                }
                            ],
                            "usage": {
                                "input_tokens": 24,
                                "output_tokens": 2,
                                "total_tokens": 26,
                                "input_tokens_details": {"cached_tokens": 20},
                                "output_tokens_details": {"reasoning_tokens": 0},
                            },
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _ClosingInterruptedCustomToolUpstreamWebSocket(_InterruptedCustomToolUpstreamWebSocket):
    def __init__(self, response_id_prefix: str = "resp_bridge") -> None:
        super().__init__(response_id_prefix, emit_added=True)

    async def send_text(self, text: str) -> None:
        await super().send_text(text)
        await self._messages.put(_FakeUpstreamMessage("close", close_code=1000))


class _ClosingBridgeUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        await super().send_text(text)
        await self._messages.put(_FakeUpstreamMessage("close", close_code=1000))


class _PrecreatedCloseUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    def __init__(self, response_id_prefix: str = "resp_bridge", *, close_code: int = 1011) -> None:
        super().__init__(response_id_prefix)
        self.close_code = close_code

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        await self._messages.put(_FakeUpstreamMessage("close", close_code=self.close_code))


class _PrecreatedOverloadUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.failed",
                        "response": {
                            "error": {
                                "code": "server_is_overloaded",
                                "message": "Our servers are currently overloaded. Please try again later.",
                            }
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _CreatedOnlyUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        response_id = f"resp_created_only_{len(self.sent_text)}"
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": response_id, "object": "response", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _SilentUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)


class _AccountScopedAnchorUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """Upstream that only resolves ``previous_response_id`` values it issued.

    A ``previous_response_id`` is account-scoped upstream: only the account that
    created the response can resume it. A ``response.create`` carrying a foreign
    anchor is accepted by the socket but never answered with ``response.created``.
    Modelling that here makes a cross-account anchor observable as the production
    symptom instead of a silent assertion: the turn never settles and the
    per-bridge ``response_create_gate`` stays held.
    """

    async def send_text(self, text: str) -> None:
        anchor = json.loads(text).get("previous_response_id")
        if isinstance(anchor, str) and not anchor.startswith(self.response_id_prefix):
            self.sent_text.append(text)
            return
        await super().send_text(text)


class _RecordingUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    pass


class _CreatedThenCloseUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        response_id = f"resp_created_then_close_{len(self.sent_text)}"
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": response_id, "object": "response", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            )
        )
        await self._messages.put(_FakeUpstreamMessage("close", close_code=1011))


class _ReasoningThenAbruptCloseUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        response_id = f"resp_reasoning_then_close_{len(self.sent_text)}"
        reasoning_id = f"rs_reasoning_then_close_{len(self.sent_text)}"
        events = [
            {
                "type": "response.created",
                "sequence_number": 0,
                "response": {"id": response_id, "object": "response", "status": "in_progress"},
            },
            {
                "type": "response.output_item.added",
                "sequence_number": 1,
                "response_id": response_id,
                "output_index": 0,
                "item": {
                    "id": reasoning_id,
                    "type": "reasoning",
                    "summary": [],
                    "encrypted_content": None,
                },
            },
            {
                "type": "response.reasoning_summary_part.added",
                "sequence_number": 2,
                "response_id": response_id,
                "item_id": reasoning_id,
                "output_index": 0,
                "summary_index": 0,
                "part": {"type": "summary_text", "text": ""},
            },
            {
                "type": "response.reasoning_summary_text.delta",
                "sequence_number": 3,
                "response_id": response_id,
                "item_id": reasoning_id,
                "output_index": 0,
                "summary_index": 0,
                "delta": "Reviewing the final integration result.",
            },
        ]
        for event in events:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(event, separators=(",", ":")),
                )
            )
        await self._messages.put(
            _FakeUpstreamMessage(
                "error",
                error="no close frame received or sent",
                transport_ended=True,
            )
        )


class _CompleteThenReasoningAbruptCloseUpstreamWebSocket(_ReasoningThenAbruptCloseUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        if not self.sent_text:
            await _FakeBridgeUpstreamWebSocket.send_text(self, text)
            return
        await super().send_text(text)


class _CompleteThenPrecreatedCloseUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        if not self.sent_text:
            await super().send_text(text)
            return
        self.sent_text.append(text)
        await self._messages.put(_FakeUpstreamMessage("close", close_code=1011))


class _ErrorOnlyUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "error",
                        "status": 400,
                        "error": {
                            "type": "invalid_request_error",
                            "code": "invalid_request_error",
                            "message": (
                                "The 'gpt-5.3-codex-spark' model is not supported when using Codex "
                                "with a ChatGPT account."
                            ),
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _ModelNotFoundOnlyUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    message = "The model `gpt-5.5` does not exist or you do not have access to it."

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "error",
                        "status": 404,
                        "error": {
                            "type": "invalid_request_error",
                            "code": "model_not_found",
                            "message": self.message,
                            "param": "model",
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _RateLimitErrorUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "error",
                        "status": 429,
                        "error": {
                            "type": "rate_limit_error",
                            "code": "rate_limit_exceeded",
                            "message": "Rate limit reached for gpt-4o on tokens per day",
                            "plan_type": "team",
                            "resets_at": 1700000000,
                            "resets_in_seconds": 3600,
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _PreviousResponseNotFoundUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        payload = json.loads(text)
        previous_response_id = payload.get("previous_response_id")
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "error",
                        "status": 400,
                        "error": {
                            "type": "invalid_request_error",
                            "code": "previous_response_not_found",
                            "message": f"Previous response with id '{previous_response_id}' not found.",
                            "param": "previous_response_id",
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _PreviousResponseNotFoundAfterOutputUpstreamWebSocket(_PreviousResponseNotFoundUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.reasoning_summary_text.delta", "delta": "partial"},
                    separators=(",", ":"),
                ),
            )
        )
        await super().send_text(text)


class _AnonymousPreviousResponseNotFoundWithInflightUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    def __init__(self) -> None:
        super().__init__()
        self.first_request_created = asyncio.Event()
        self._anchored_followup_failed = False

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        if len(self.sent_text) == 1:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_bridge_inflight",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            self.first_request_created.set()
            return

        payload = json.loads(text)
        previous_response_id = payload.get("previous_response_id")
        if self._anchored_followup_failed:
            response_id = f"{self.response_id_prefix}_{len(self.sent_text)}"
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": response_id,
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": response_id,
                                "object": "response",
                                "status": "completed",
                                "output": [
                                    {
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "OK"}],
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 24,
                                    "output_tokens": 2,
                                    "total_tokens": 26,
                                    "input_tokens_details": {"cached_tokens": 20},
                                    "output_tokens_details": {"reasoning_tokens": 0},
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            return

        self._anchored_followup_failed = True
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "error",
                        "status": 400,
                        "error": {
                            "type": "invalid_request_error",
                            "code": "previous_response_not_found",
                            "message": f"Previous response with id '{previous_response_id}' not found.",
                            "param": "previous_response_id",
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_bridge_inflight",
                            "object": "response",
                            "status": "completed",
                            "output": [
                                {
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [{"type": "output_text", "text": "OK"}],
                                }
                            ],
                            "usage": {
                                "input_tokens": 24,
                                "output_tokens": 2,
                                "total_tokens": 26,
                                "input_tokens_details": {"cached_tokens": 20},
                                "output_tokens_details": {"reasoning_tokens": 0},
                            },
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _InvalidRequestPreviousResponseUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        payload = json.loads(text)
        previous_response_id = payload.get("previous_response_id")
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "error",
                        "status": 400,
                        "error": {
                            "type": "invalid_request_error",
                            "code": "invalid_request_error",
                            "message": f"Previous response with id '{previous_response_id}' not found.",
                            "param": "previous_response_id",
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _ForeignPreviousResponseNotFoundAfterCreatedUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        if len(self.sent_text) == 1:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_bridge_prev_anchor",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_bridge_prev_anchor",
                                "object": "response",
                                "status": "completed",
                                "output": [
                                    {
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "OK"}],
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 24,
                                    "output_tokens": 2,
                                    "total_tokens": 26,
                                    "input_tokens_details": {"cached_tokens": 20},
                                    "output_tokens_details": {"reasoning_tokens": 0},
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            return

        if len(self.sent_text) == 2:
            payload = json.loads(text)
            previous_response_id = payload.get("previous_response_id")
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_bridge_followup_created",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.failed",
                            "response": {
                                "id": "resp_bridge_foreign_prev_nf",
                                "object": "response",
                                "status": "failed",
                                "error": {
                                    "type": "invalid_request_error",
                                    "code": "previous_response_not_found",
                                    "message": f"Previous response with id '{previous_response_id}' not found.",
                                    "param": "previous_response_id",
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            return

        response_id = "resp_bridge_after_error"
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": response_id, "object": "response", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            )
        )
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "object": "response",
                            "status": "completed",
                            "output": [
                                {
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [{"type": "output_text", "text": "OK"}],
                                }
                            ],
                            "usage": {
                                "input_tokens": 24,
                                "output_tokens": 2,
                                "total_tokens": 26,
                                "input_tokens_details": {"cached_tokens": 20},
                                "output_tokens_details": {"reasoning_tokens": 0},
                            },
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _AnonymousPreviousResponseNotFoundAfterCreatedUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    def __init__(self) -> None:
        super().__init__()
        self.first_request_created = asyncio.Event()

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        if len(self.sent_text) == 1:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_bridge_inflight",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            self.first_request_created.set()
            return

        if len(self.sent_text) == 2:
            payload = json.loads(text)
            previous_response_id = payload.get("previous_response_id")
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_bridge_followup_created",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": f"Previous response with id '{previous_response_id}' not found.",
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_bridge_inflight",
                                "object": "response",
                                "status": "completed",
                                "output": [
                                    {
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "OK"}],
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 24,
                                    "output_tokens": 2,
                                    "total_tokens": 26,
                                    "input_tokens_details": {"cached_tokens": 20},
                                    "output_tokens_details": {"reasoning_tokens": 0},
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            return

        response_id = "resp_bridge_after_error"
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": response_id, "object": "response", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            )
        )
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "object": "response",
                            "status": "completed",
                            "output": [
                                {
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [{"type": "output_text", "text": "OK"}],
                                }
                            ],
                            "usage": {
                                "input_tokens": 24,
                                "output_tokens": 2,
                                "total_tokens": 26,
                                "input_tokens_details": {"cached_tokens": 20},
                                "output_tokens_details": {"reasoning_tokens": 0},
                            },
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _TwoFollowupsPreviousResponseNotFoundUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    def __init__(self) -> None:
        super().__init__()
        self.first_followup_created = asyncio.Event()

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        if len(self.sent_text) == 1:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_bridge_prev_anchor_a",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_bridge_prev_anchor_a",
                                "object": "response",
                                "status": "completed",
                                "output": [
                                    {
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "OK"}],
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 24,
                                    "output_tokens": 2,
                                    "total_tokens": 26,
                                    "input_tokens_details": {"cached_tokens": 20},
                                    "output_tokens_details": {"reasoning_tokens": 0},
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            return

        if len(self.sent_text) == 2:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_bridge_prev_anchor_b",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_bridge_prev_anchor_b",
                                "object": "response",
                                "status": "completed",
                                "output": [
                                    {
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "OK"}],
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 24,
                                    "output_tokens": 2,
                                    "total_tokens": 26,
                                    "input_tokens_details": {"cached_tokens": 20},
                                    "output_tokens_details": {"reasoning_tokens": 0},
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            return

        if len(self.sent_text) == 3:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_bridge_followup_a",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            self.first_followup_created.set()
            return

        if len(self.sent_text) == 4:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_bridge_followup_b",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": (
                                    "Cannot continue conversation because upstream lost resp_bridge_prev_anchor_a."
                                ),
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_bridge_followup_b",
                                "object": "response",
                                "status": "completed",
                                "output": [
                                    {
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "OK"}],
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 24,
                                    "output_tokens": 2,
                                    "total_tokens": 26,
                                    "input_tokens_details": {"cached_tokens": 20},
                                    "output_tokens_details": {"reasoning_tokens": 0},
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            return

        response_id = "resp_bridge_after_error"
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": response_id, "object": "response", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            )
        )
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "object": "response",
                            "status": "completed",
                            "output": [
                                {
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [{"type": "output_text", "text": "OK"}],
                                }
                            ],
                            "usage": {
                                "input_tokens": 24,
                                "output_tokens": 2,
                                "total_tokens": 26,
                                "input_tokens_details": {"cached_tokens": 20},
                                "output_tokens_details": {"reasoning_tokens": 0},
                            },
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _TwoSameAnchorFollowupsPreviousResponseNotFoundUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    def __init__(self) -> None:
        super().__init__()
        self.first_followup_created = asyncio.Event()

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        if len(self.sent_text) == 1:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_bridge_prev_anchor_shared",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_bridge_prev_anchor_shared",
                                "object": "response",
                                "status": "completed",
                                "output": [
                                    {
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "OK"}],
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 24,
                                    "output_tokens": 2,
                                    "total_tokens": 26,
                                    "input_tokens_details": {"cached_tokens": 20},
                                    "output_tokens_details": {"reasoning_tokens": 0},
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            return

        if len(self.sent_text) == 2:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_bridge_followup_same_anchor_a",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            self.first_followup_created.set()
            return

        if len(self.sent_text) == 3:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_bridge_followup_same_anchor_b",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": "Previous response with id 'resp_bridge_prev_anchor_shared' not found.",
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            return

        response_id = "resp_bridge_after_same_anchor_error"
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": response_id, "object": "response", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            )
        )
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "object": "response",
                            "status": "completed",
                            "output": [
                                {
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [{"type": "output_text", "text": "OK"}],
                                }
                            ],
                            "usage": {
                                "input_tokens": 24,
                                "output_tokens": 2,
                                "total_tokens": 26,
                                "input_tokens_details": {"cached_tokens": 20},
                                "output_tokens_details": {"reasoning_tokens": 0},
                            },
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


class _FailingSendThenCloseUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        await self._messages.put(_FakeUpstreamMessage("close", close_code=1011))
        raise RuntimeError("socket closed during send")


class _LivenessFailOnSecondSendUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """Leave the first request queued, then fail the next send as liveness loss."""

    def __init__(self) -> None:
        super().__init__(response_id_prefix="resp_bridge_liveness_queue")
        self.first_response_queued = asyncio.Event()

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        if len(self.sent_text) > 1:
            raise UpstreamWebSocketTransportError(
                "Codex upstream websocket send failed: heartbeat expired",
                error_code=UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE,
            )
        response_id = f"{self.response_id_prefix}_1"
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": response_id, "object": "response", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            )
        )
        self.first_response_queued.set()


def _make_dummy_bridge_session(session_key: proxy_module._HTTPBridgeSessionKey) -> proxy_module._HTTPBridgeSession:
    async def _close() -> None:
        return None

    return proxy_module._HTTPBridgeSession(
        key=session_key,
        headers={},
        affinity=proxy_module._AffinityPolicy(),
        request_model="gpt-5.4",
        account=cast(Account, SimpleNamespace(id=None, status=AccountStatus.ACTIVE, plan_type="plus")),
        upstream=cast(proxy_module.UpstreamWebSocket, SimpleNamespace(close=_close)),
        upstream_control=proxy_module._WebSocketUpstreamControl(),
        pending_lock=anyio.Lock(),
        pending_requests=deque(),
        response_create_gate=asyncio.Semaphore(1),
        queued_request_count=0,
        last_used_at=time.monotonic(),
        idle_ttl_seconds=120.0,
    )


class _PrewarmingBridgeUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        payload = json.loads(text)
        response_id = f"resp_prewarm_{len(self.sent_text)}"
        output = []
        usage = {
            "input_tokens": 12,
            "output_tokens": 0,
            "total_tokens": 12,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        }
        if payload.get("generate") is not False:
            response_id = f"resp_actual_{len(self.sent_text)}"
            output = [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "OK"}],
                }
            ]
            usage = {
                "input_tokens": 24,
                "output_tokens": 2,
                "total_tokens": 26,
                "input_tokens_details": {"cached_tokens": 20},
                "output_tokens_details": {"reasoning_tokens": 0},
            }
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": response_id, "object": "response", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            )
        )
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "object": "response",
                            "status": "completed",
                            "output": output,
                            "usage": usage,
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


@pytest.mark.asyncio
async def test_http_bridge_routing_hint_is_first_handshake_only(async_client, monkeypatch):
    from app.core.clients import proxy_websocket as websocket_client
    from app.core.clients.native_egress import NativeWebSocketMessage, NativeWebSocketRequest

    # Given real bridge selection, request preparation and client header building.
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(async_client, "acc_hint_reuse", "hint-reuse@example.com")
    account = await _get_account(account_id)
    upstream = _FakeBridgeUpstreamWebSocket("resp_hint_reuse")
    handshake_headers: list[dict[str, str]] = []
    python_handshake_headers: list[dict[str, str]] = []

    async def select_account(self, deadline, **kwargs):
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def ensure_fresh(self, target, *, force=False, timeout_seconds):
        return target

    async def receive_native():
        message = await upstream.receive()
        return NativeWebSocketMessage(kind=message.kind, text=message.text)

    async def close_native(code=1000, reason=""):
        await upstream.close()

    native_socket = Mock()
    native_socket.send_text = upstream.send_text
    native_socket.receive = receive_native
    native_socket.close = close_native
    native_socket.response_header = upstream.response_header

    async def connect_native(request: NativeWebSocketRequest):
        handshake_headers.append(dict(request.headers))
        return native_socket

    async def receive_python():
        message = await upstream.receive()
        assert message.kind == "text" and message.text is not None
        return message.text

    async def connect_python(_url, *, additional_headers, **_kwargs):
        python_handshake_headers.append(dict(additional_headers))
        return SimpleNamespace(
            send=upstream.send_text,
            recv=receive_python,
            close=close_native,
            response=SimpleNamespace(headers={}),
        )

    native_client = Mock()
    native_client.websocket = connect_native
    monkeypatch.setattr(websocket_client, "discover_native_egress_client", lambda: native_client)
    monkeypatch.setattr(websocket_client, "websocket_connect", connect_python)
    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)

    # When an anchored second turn changes tier on the existing connection.
    with anyio.fail_after(_TEST_SYNC_TIMEOUT_SECONDS):
        first = await _collect_sse_events(
            async_client,
            "/v1/responses",
            json_body={
                "model": "gpt-5.4",
                "input": "first",
                "prompt_cache_key": "routing-hint-reuse",
                "service_tier": "priority",
                "stream": True,
            },
            headers={"X-Codex-Routing-Hint": "model=spoof;tier=flex"},
        )
        first_response_id = next(event["response"]["id"] for event in first if event["type"] == "response.completed")
        second = await _collect_sse_events(
            async_client,
            "/v1/responses",
            json_body={
                "model": "gpt-5.4",
                "input": "second",
                "prompt_cache_key": "routing-hint-reuse",
                "previous_response_id": first_response_id,
                "stream": True,
            },
        )

    # Then the first header remains; second-frame tier absence never reconnects.
    assert any(event["type"] == "response.completed" for event in second)
    assert len(handshake_headers) == 1
    assert python_handshake_headers == []
    assert handshake_headers[0].get("x-codex-routing-hint") == "model=gpt-5.4;tier=priority"
    frames = [json.loads(text) for text in upstream.sent_text]
    assert len(frames) == 2
    assert frames[0]["service_tier"] == "priority"
    assert "service_tier" not in frames[1]
    assert frames[1]["previous_response_id"] == first_response_id


class _TurnStateBridgeUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    def __init__(self, turn_state: str) -> None:
        super().__init__()
        self._turn_state = turn_state

    def response_header(self, name: str) -> str | None:
        if name.lower() == "x-codex-turn-state":
            return self._turn_state
        return None


def _make_api_key_data(
    *,
    key_id: str,
    assigned_account_ids: list[str],
    account_assignment_scope_enabled: bool | None = None,
) -> proxy_module.ApiKeyData:
    return proxy_module.ApiKeyData(
        id=key_id,
        name="bridge-key",
        key_prefix="sk-bridge",
        allowed_models=None,
        enforced_model=None,
        enforced_reasoning_effort=None,
        enforced_service_tier=None,
        expires_at=None,
        is_active=True,
        created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
        last_used_at=None,
        account_assignment_scope_enabled=(
            bool(assigned_account_ids) if account_assignment_scope_enabled is None else account_assignment_scope_enabled
        ),
        assigned_account_ids=assigned_account_ids,
    )


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_fails_over_confirmed_proxy_connect_before_dispatch(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    first_account_id = await _import_account(
        async_client,
        "acc_http_bridge_proxy_connect_a",
        "http-bridge-proxy-connect-a@example.com",
    )
    second_account_id = await _import_account(
        async_client,
        "acc_http_bridge_proxy_connect_b",
        "http-bridge-proxy-connect-b@example.com",
    )
    first_account = await _get_account(first_account_id)
    second_account = await _get_account(second_account_id)
    upstream = _FakeBridgeUpstreamWebSocket()
    connect_calls: list[str | None] = []
    routing_hints: list[tuple[str, str | None] | None] = []
    selection_exclusions: list[set[str]] = []
    backed_off_accounts: list[str] = []
    handle_stream_error = AsyncMock()

    async def fake_select_account_with_budget(self, deadline, *, exclude_account_ids=None, **kwargs):
        del self, deadline, kwargs
        excluded = set(exclude_account_ids or set())
        selection_exclusions.append(excluded)
        account = second_account if first_account.id in excluded else first_account
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        **kwargs,
    ):
        del headers, access_token
        routing_hints.append(kwargs.get("routing_hint"))
        connect_calls.append(account_id_header)
        if len(connect_calls) == 1:
            raise proxy_module.ProxyResponseError(
                502,
                proxy_module.openai_error("upstream_unavailable", "sanitized bridge proxy failure"),
                failure_phase="connect",
                retryable_same_contract=True,
                failure_detail="proxy_connect_pre_dispatch",
                failure_exception_type="ClientProxyConnectionError",
            )
        return upstream

    async def fake_record_error_backoff(self, account):
        del self
        backed_off_accounts.append(account.id)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", handle_stream_error)
    monkeypatch.setattr(proxy_module.LoadBalancer, "record_error_backoff", fake_record_error_backoff)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    events = await _collect_sse_events(
        async_client,
        "/v1/responses",
        json_body={
            "model": "gpt-5.4",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "http-bridge-proxy-connect-failover-key",
            "service_tier": "priority",
            "stream": True,
        },
    )

    _assert_created_text_delta_completed(events)
    assert len(connect_calls) == 2
    assert selection_exclusions == [set(), {first_account.id}]
    assert backed_off_accounts == [first_account.id]
    assert routing_hints == [("gpt-5.4", "priority"), ("gpt-5.4", "priority")]
    assert len(upstream.sent_text) == 1
    handle_stream_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_codex_session_uses_extended_idle_ttl(async_client, app_instance, monkeypatch):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, codex_idle_ttl_seconds=600.0)
    account_id = await _import_account(async_client, "acc_http_bridge_codex_ttl", "http-bridge-codex-ttl@example.com")
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    fake_upstream = _FakeBridgeUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest.model_validate(
        {"model": "gpt-5.4", "instructions": "hi", "input": [{"role": "user", "content": "hi"}]}
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {"x-codex-turn-state": "turn_state_1"},
        codex_session_affinity=True,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload,
        headers={"x-codex-turn-state": "turn_state_1"},
        affinity=affinity,
        api_key=None,
        request_id="req_1",
    )

    session = await service._get_or_create_http_bridge_session(
        key,
        headers={"x-codex-turn-state": "turn_state_1"},
        affinity=affinity,
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=proxy_module._effective_http_bridge_idle_ttl_seconds(
            affinity=affinity,
            idle_ttl_seconds=120.0,
            codex_idle_ttl_seconds=600.0,
        ),
        max_sessions=8,
    )

    session.last_used_at = time.monotonic() - 300.0
    async with service._http_bridge_lock:
        stale_sessions = service._prune_http_bridge_sessions_locked()
        assert key in service._http_bridge_sessions
    assert stale_sessions == []

    session.last_used_at = time.monotonic() - 601.0
    async with service._http_bridge_lock:
        stale_sessions = service._prune_http_bridge_sessions_locked()
        assert key not in service._http_bridge_sessions
    for stale_session in stale_sessions:
        await service._close_http_bridge_session(stale_session)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_creation_honors_prefer_earlier_reset(async_client, app_instance, monkeypatch):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, prefer_earlier_reset_accounts=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_prefer_earlier_reset",
        "http-bridge-prefer-earlier-reset@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    select_calls: list[tuple[bool, str | None]] = []

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        service_tier=None,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        select_calls.append((prefer_earlier_reset_accounts, service_tier))
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_open_upstream_websocket_with_budget(self, target, headers, *, timeout_seconds):
        del self, target, headers, timeout_seconds
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_open_upstream_websocket_with_budget",
        fake_open_upstream_websocket_with_budget,
    )

    payload = proxy_module.ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "",
            "input": "hello",
            "prompt_cache_key": "bridge_prefer_earlier_reset",
            "service_tier": "priority",
        }
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload,
        headers={},
        affinity=affinity,
        api_key=None,
        request_id="req_bridge_prefer_earlier_reset",
    )

    session = await service._get_or_create_http_bridge_session(
        key,
        headers={},
        affinity=affinity,
        api_key=None,
        request_model=payload.model,
        request_service_tier=payload.service_tier,
        idle_ttl_seconds=120.0,
        max_sessions=8,
        gateway_safe_mode=True,
    )

    assert select_calls == [(True, "priority")]
    await service._close_http_bridge_session(session)


def _install_codex_prewarm_bridge_fakes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    account: Account,
    fake_upstream: _FakeBridgeUpstreamWebSocket,
) -> None:
    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
            preferred_account_id,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_codex_prewarm_dashboard_on_beats_env_off(async_client, monkeypatch):
    """M3 codex prewarm: the dashboard switch (on) wins over the deprecated env
    alias (off): the first turn of a new Codex session is preceded by exactly one
    ``generate=false`` warm-up."""
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        codex_idle_ttl_seconds=600.0,
        codex_prewarm_enabled=False,
        codex_prewarm_dashboard=True,
    )
    account_id = await _import_account(
        async_client, "acc_http_bridge_prewarm_dash_on", "http-bridge-prewarm-dash-on@example.com"
    )
    fake_upstream = _PrewarmingBridgeUpstreamWebSocket()
    account = await _get_account(account_id)
    _install_codex_prewarm_bridge_fakes(monkeypatch, account=account, fake_upstream=fake_upstream)

    response = await async_client.post(
        "/v1/responses",
        headers={"x-codex-turn-state": "turn_state_prewarm_dash_on"},
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        },
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_actual_2"
    assert len(fake_upstream.sent_text) == 2
    assert json.loads(fake_upstream.sent_text[0])["generate"] is False
    assert "generate" not in json.loads(fake_upstream.sent_text[1])


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_codex_prewarm_dashboard_off_beats_env_on(async_client, monkeypatch):
    """M3 codex prewarm: the dashboard switch (off) wins over the deprecated env
    alias (on): no warm-up is sent, the visible turn is the only upstream request."""
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        codex_idle_ttl_seconds=600.0,
        codex_prewarm_enabled=True,
        codex_prewarm_dashboard=False,
    )
    account_id = await _import_account(
        async_client, "acc_http_bridge_prewarm_dash_off", "http-bridge-prewarm-dash-off@example.com"
    )
    fake_upstream = _PrewarmingBridgeUpstreamWebSocket()
    account = await _get_account(account_id)
    _install_codex_prewarm_bridge_fakes(monkeypatch, account=account, fake_upstream=fake_upstream)

    response = await async_client.post(
        "/v1/responses",
        headers={"x-codex-turn-state": "turn_state_prewarm_dash_off"},
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        },
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_actual_1"
    assert len(fake_upstream.sent_text) == 1
    assert "generate" not in json.loads(fake_upstream.sent_text[0])


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_codex_session_prewarms_first_request(async_client, monkeypatch):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        codex_idle_ttl_seconds=600.0,
        codex_prewarm_enabled=True,
    )
    account_id = await _import_account(async_client, "acc_http_bridge_prewarm", "http-bridge-prewarm@example.com")
    account = await _get_account(account_id)
    fake_upstream = _PrewarmingBridgeUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    response = await async_client.post(
        "/v1/responses",
        headers={"x-codex-turn-state": "turn_state_prewarm"},
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        },
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_actual_2"
    assert len(fake_upstream.sent_text) == 2
    assert json.loads(fake_upstream.sent_text[0])["generate"] is False
    assert "generate" not in json.loads(fake_upstream.sent_text[1])


class _MultiLineErrorUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """Rejects response.create with a pretty-printed JSON error frame, the way
    the upstream sends some request errors (JSON mode without the word json)."""

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        error = {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "code": None,
                "message": "Response input messages must contain the word 'json' in some form to use "
                "'text.format' of type 'json_object'.",
                "param": "input",
            },
            "status": 400,
        }
        await self._messages.put(_FakeUpstreamMessage("text", text=json.dumps(error, indent=2)))


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_returns_multi_line_upstream_error(async_client, monkeypatch):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client, "acc_http_bridge_multi_line_error", "http-bridge-multi-line-error@example.com"
    )
    account = await _get_account(account_id)
    fake_upstream = _MultiLineErrorUpstreamWebSocket()

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers, access_token, account_id_header, *, base_url=None, session=None
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    started = time.monotonic()
    response = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            headers={"x-codex-turn-state": "turn_state_multi_line_error"},
            json={
                "model": "gpt-5.4",
                "instructions": "",
                "text": {"format": {"type": "json_object"}},
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "Say hi."}]}],
            },
        ),
        timeout=10,
    )

    assert time.monotonic() - started < 5
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert error["param"] == "input"
    assert "must contain the word 'json'" in error["message"]
    assert len(fake_upstream.sent_text) == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_codex_session_does_not_prewarm_by_default(async_client, monkeypatch):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, codex_idle_ttl_seconds=600.0)
    account_id = await _import_account(async_client, "acc_http_bridge_no_prewarm", "http-bridge-no-prewarm@example.com")
    account = await _get_account(account_id)
    fake_upstream = _PrewarmingBridgeUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    response = await async_client.post(
        "/v1/responses",
        headers={"x-codex-turn-state": "turn_state_no_prewarm"},
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        },
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_actual_1"
    assert len(fake_upstream.sent_text) == 1
    assert "generate" not in json.loads(fake_upstream.sent_text[0])


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_non_owner_instance_falls_back_to_local_session(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        gateway_safe_mode=True,
        instance_id="instance-b",
        instance_ring=["instance-a", "instance-b"],
    )
    account_id = await _import_account(async_client, "acc_http_bridge_owner", "http-bridge-owner@example.com")
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    service._ring_membership = cast(
        proxy_module.RingMembershipService,
        SimpleNamespace(list_active=AsyncMock(return_value=["instance-a", "instance-b"])),
    )

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return _FakeBridgeUpstreamWebSocket()

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    candidate_suffix = 0
    while True:
        payload = proxy_module.ResponsesRequest.model_validate(
            {
                "model": "gpt-5.4",
                "instructions": "hi",
                "input": [{"role": "user", "content": "hi"}],
                "prompt_cache_key": f"owner-check-{candidate_suffix}",
            }
        )
        affinity = proxy_module._sticky_key_for_responses_request(
            payload,
            {},
            codex_session_affinity=False,
            openai_cache_affinity=True,
            openai_cache_affinity_max_age_seconds=300,
            sticky_threads_enabled=False,
            api_key=None,
        )
        key = proxy_module._make_http_bridge_session_key(
            payload,
            headers={},
            affinity=affinity,
            api_key=None,
            request_id="req_owner",
        )
        owner = await proxy_module._http_bridge_owner_instance(key, proxy_module.get_settings())
        if owner != "instance-b":
            break
        candidate_suffix += 1

    session = await service._get_or_create_http_bridge_session(
        key,
        headers={},
        affinity=affinity,
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=8,
        gateway_safe_mode=True,
    )

    assert session is not None


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_non_owner_prompt_cache_rebinds_locally_when_gateway_safe_mode_disabled(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        gateway_safe_mode=False,
        instance_id="instance-b",
        instance_ring=["instance-a", "instance-b"],
    )
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_owner_strict",
        "http-bridge-owner-strict@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    service._ring_membership = cast(
        proxy_module.RingMembershipService,
        SimpleNamespace(list_active=AsyncMock(return_value=["instance-a", "instance-b"])),
    )

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        api_key=None,
        preferred_account_id=None,
        exclude_account_ids=None,
        additional_limit_name=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            api_key,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(
        proxy_module,
        "connect_responses_websocket",
        AsyncMock(return_value=_FakeBridgeUpstreamWebSocket()),
    )

    candidate_suffix = 0
    while True:
        payload = proxy_module.ResponsesRequest.model_validate(
            {
                "model": "gpt-5.4",
                "instructions": "hi",
                "input": [{"role": "user", "content": "hi"}],
                "prompt_cache_key": f"owner-check-strict-{candidate_suffix}",
            }
        )
        affinity = proxy_module._sticky_key_for_responses_request(
            payload,
            {},
            codex_session_affinity=False,
            openai_cache_affinity=True,
            openai_cache_affinity_max_age_seconds=300,
            sticky_threads_enabled=False,
            api_key=None,
        )
        key = proxy_module._make_http_bridge_session_key(
            payload,
            headers={},
            affinity=affinity,
            api_key=None,
            request_id="req_owner_strict",
        )
        owner = await proxy_module._http_bridge_owner_instance(key, proxy_module.get_settings())
        if owner != "instance-b":
            break
        candidate_suffix += 1

    session = await service._get_or_create_http_bridge_session(
        key,
        headers={},
        affinity=affinity,
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=8,
        gateway_safe_mode=False,
    )

    assert session.account.id == account.id
    assert session.key == key


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_missing_turn_state_alias_with_previous_response_id_fails_closed(
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True)
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await service._get_or_create_http_bridge_session(
            proxy_module._HTTPBridgeSessionKey("turn_state_header", "http_turn_missing_alias", None),
            headers={"x-codex-turn-state": "http_turn_missing_alias"},
            affinity=proxy_module._AffinityPolicy(
                key="http_turn_missing_alias",
                kind=proxy_module.StickySessionKind.CODEX_SESSION,
            ),
            api_key=None,
            request_model="gpt-5.1",
            idle_ttl_seconds=120.0,
            max_sessions=128,
            previous_response_id="resp_missing_alias",
        )

    exc = exc_info.value
    assert exc.status_code == 502
    assert exc.payload["error"] == {
        "message": "Upstream websocket closed before response.completed",
        "type": "server_error",
        "code": "stream_incomplete",
    }


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_stale_previous_response_alias_same_model_fails_closed(
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True)
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()
    service._http_bridge_previous_response_index.clear()

    previous_response_id = "resp_stale_same_model_alias"
    stale_key = proxy_module._HTTPBridgeSessionKey("prompt_cache", "bridge-stale-prev-owner", None)
    stale_session = _make_dummy_bridge_session(stale_key)
    stale_session.request_model = "gpt-5.1"
    stale_session.account = cast(Account, SimpleNamespace(id="acc-stale-prev-owner", status=AccountStatus.PAUSED))
    stale_session.previous_response_ids.add(previous_response_id)
    service._http_bridge_sessions[stale_key] = stale_session
    service._http_bridge_previous_response_index[(previous_response_id, None)] = stale_key

    async def fail_create_http_bridge_session(self, *args, **kwargs):
        del self, args, kwargs
        raise AssertionError("stale same-model previous_response_id must fail closed before replacement creation")

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fail_create_http_bridge_session)

    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await service._get_or_create_http_bridge_session(
            proxy_module._HTTPBridgeSessionKey("request", "bridge-stale-prev-request", None),
            headers={},
            affinity=proxy_module._AffinityPolicy(),
            api_key=None,
            request_model="gpt-5.1",
            idle_ttl_seconds=120.0,
            max_sessions=128,
            previous_response_id=previous_response_id,
        )

    exc = exc_info.value
    assert exc.status_code == 502
    assert exc.payload["error"] == {
        "message": "Upstream websocket closed before response.completed",
        "type": "server_error",
        "code": "stream_incomplete",
    }
    assert service._http_bridge_previous_response_index.get((previous_response_id, None)) is None
    assert service._http_bridge_sessions[stale_key] is stale_session


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_previous_response_alias_rejects_service_tier_provenance_mismatch(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True)
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()
    service._http_bridge_previous_response_index.clear()

    account_id = await _import_account(
        async_client,
        "acc_previous_response_tier_owner",
        "previous-response-tier-owner@example.com",
        plan_type="pro",
    )
    account = await _get_account(account_id)
    previous_response_id = "resp_previous_response_tier_owner"
    owner_key = proxy_module._HTTPBridgeSessionKey("prompt_cache", "bridge-old-prompt", None)
    owner_session = _make_dummy_bridge_session(owner_key)
    owner_session.request_model = "gpt-5.3-codex-spark"
    owner_session.request_service_tier = None
    owner_session.account = account
    owner_session.unanchored_reservation_id = None
    owner_upstream = _FakeBridgeUpstreamWebSocket()
    owner_session.upstream = cast(proxy_module.UpstreamWebSocket, owner_upstream)
    owner_session.catalog_omission_quota_admission = CatalogOmissionQuotaAdmission(
        normalized_model="gpt-5.3-codex-spark",
        canonical_quota_key="codex_spark",
        normalized_effective_service_tier=None,
    )
    owner_session.previous_response_ids.add(previous_response_id)
    service._http_bridge_sessions[owner_key] = owner_session
    service._http_bridge_previous_response_index[(previous_response_id, None)] = owner_key
    turn_state = "http_turn_previous_response_tier_owner"
    turn_state_alias_key = proxy_module._http_bridge_turn_state_alias_key(turn_state, None)
    owner_session.downstream_turn_state_aliases.add(turn_state)
    service._http_bridge_turn_state_index[turn_state_alias_key] = owner_key
    previous_response_index_before = dict(service._http_bridge_previous_response_index)
    turn_state_index_before = dict(service._http_bridge_turn_state_index)

    class Registry:
        def account_ids_for_model(self, model: str) -> set[str]:
            assert model == "gpt-5.3-codex-spark"
            return set()

        def plan_types_for_model(self, model: str) -> set[str]:
            assert model == "gpt-5.3-codex-spark"
            return {"pro"}

        def account_ids_for_model_service_tier(self, model: str, service_tier: str) -> set[str]:
            assert (model, service_tier) == ("gpt-5.3-codex-spark", "priority")
            return set()

        def plan_types_for_model_service_tier(self, model: str, service_tier: str) -> set[str]:
            assert (model, service_tier) == ("gpt-5.3-codex-spark", "priority")
            return {"pro"}

        def get_snapshot(self):
            return SimpleNamespace(account_plans={account_id: "pro"})

    monkeypatch.setattr(proxy_support, "get_model_registry", lambda: Registry())

    fallback_session_id = "priority-compatible-session"
    fallback_key = proxy_module._HTTPBridgeSessionKey("session_header", fallback_session_id, None)
    fallback_upstream = _FakeBridgeUpstreamWebSocket()
    fallback_session = proxy_module._HTTPBridgeSession(
        key=fallback_key,
        headers={"x-codex-session-id": fallback_session_id},
        affinity=proxy_module._AffinityPolicy(
            key=fallback_session_id,
            kind=proxy_module.StickySessionKind.CODEX_SESSION,
        ),
        request_model="gpt-5.3-codex-spark",
        account=account,
        upstream=cast(proxy_module.UpstreamWebSocket, fallback_upstream),
        upstream_control=proxy_module._WebSocketUpstreamControl(),
        pending_requests=deque(),
        pending_lock=anyio.Lock(),
        response_create_gate=asyncio.Semaphore(1),
        queued_request_count=0,
        last_used_at=time.monotonic(),
        idle_ttl_seconds=120.0,
        request_service_tier="priority",
        catalog_omission_quota_admission=CatalogOmissionQuotaAdmission(
            normalized_model="gpt-5.3-codex-spark",
            canonical_quota_key="codex_spark",
            normalized_effective_service_tier="priority",
        ),
    )
    fallback_session.upstream_reader = asyncio.create_task(
        service._relay_http_bridge_upstream_messages(fallback_session)
    )
    service._http_bridge_sessions[fallback_key] = fallback_session
    create_http_bridge_session = AsyncMock(
        side_effect=AssertionError("anchored mismatch must fail before bridge creation")
    )
    monkeypatch.setattr(service, "_create_http_bridge_session", create_http_bridge_session)
    scheduled_sessions: list[proxy_module._HTTPBridgeSession] = []
    schedule_session_closes = service._schedule_http_bridge_session_closes

    def capture_scheduled_sessions(sessions, *, reason):
        scheduled_sessions.extend(sessions)
        schedule_session_closes(sessions, reason=reason)

    monkeypatch.setattr(service, "_schedule_http_bridge_session_closes", capture_scheduled_sessions)
    owner_state_before = (
        owner_session.request_model,
        owner_session.request_service_tier,
        owner_session.catalog_omission_quota_admission,
        owner_session.upstream,
        set(owner_session.previous_response_ids),
    )
    fallback_state_before = (
        fallback_session.request_model,
        fallback_session.request_service_tier,
        fallback_session.catalog_omission_quota_admission,
        fallback_session.upstream,
        set(fallback_session.previous_response_ids),
    )
    owner_request_count = len(owner_upstream.sent_text)
    fallback_request_count = len(fallback_upstream.sent_text)

    rejected = await async_client.post(
        "/v1/responses",
        headers={
            "x-codex-turn-state": "http_turn_previous_response_tier_fallback",
            "x-codex-session-id": fallback_session_id,
        },
        json={
            "model": "gpt-5.3-codex-spark",
            "instructions": "Return exactly OK.",
            "input": "must fail before session fallback",
            "previous_response_id": previous_response_id,
            "service_tier": "priority",
        },
    )

    assert len(fallback_upstream.sent_text) == fallback_request_count
    assert rejected.status_code == 502, rejected.text
    assert rejected.json()["error"] == {
        "message": "Upstream websocket closed before response.completed",
        "type": "server_error",
        "code": "stream_incomplete",
    }
    create_http_bridge_session.assert_not_awaited()
    assert len(owner_upstream.sent_text) == owner_request_count
    assert owner_session.closed is False
    assert fallback_session.closed is False
    assert service._http_bridge_sessions[owner_key] is owner_session
    assert service._http_bridge_sessions[fallback_key] is fallback_session
    assert owner_session not in scheduled_sessions
    assert fallback_session not in scheduled_sessions
    assert service._http_bridge_previous_response_index == previous_response_index_before
    assert service._http_bridge_turn_state_index == turn_state_index_before
    assert (
        owner_session.request_model,
        owner_session.request_service_tier,
        owner_session.catalog_omission_quota_admission,
        owner_session.upstream,
        set(owner_session.previous_response_ids),
    ) == owner_state_before
    assert (
        fallback_session.request_model,
        fallback_session.request_service_tier,
        fallback_session.catalog_omission_quota_admission,
        fallback_session.upstream,
        set(fallback_session.previous_response_ids),
    ) == fallback_state_before

    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await service._get_or_create_http_bridge_session(
            proxy_module._HTTPBridgeSessionKey("prompt_cache", "bridge-new-prompt", None),
            headers={},
            affinity=proxy_module._AffinityPolicy(
                key="bridge-new-prompt",
                kind=proxy_module.StickySessionKind.PROMPT_CACHE,
            ),
            api_key=None,
            request_model="gpt-5.3-codex-spark",
            request_service_tier="priority",
            idle_ttl_seconds=120.0,
            max_sessions=128,
            previous_response_id=previous_response_id,
        )

    assert exc_info.value.status_code == 502
    assert owner_session.request_service_tier is None
    assert service._http_bridge_sessions[owner_key] is owner_session

    assert service._http_bridge_previous_response_index == previous_response_index_before
    assert service._http_bridge_turn_state_index == turn_state_index_before

    with pytest.raises(proxy_module.ProxyResponseError) as turn_state_exc_info:
        await service._get_or_create_http_bridge_session(
            proxy_module._HTTPBridgeSessionKey("request", "bridge-turn-state-tier-mismatch", None),
            headers={"x-codex-turn-state": turn_state},
            affinity=proxy_module._AffinityPolicy(
                key=turn_state,
                kind=proxy_module.StickySessionKind.CODEX_SESSION,
            ),
            api_key=None,
            request_model="gpt-5.3-codex-spark",
            request_service_tier="priority",
            idle_ttl_seconds=120.0,
            max_sessions=128,
        )

    assert turn_state_exc_info.value.status_code == 502
    assert owner_session.request_model == "gpt-5.3-codex-spark"
    assert owner_session.request_service_tier is None
    assert service._http_bridge_sessions[owner_key] is owner_session
    assert service._http_bridge_previous_response_index == previous_response_index_before
    assert service._http_bridge_turn_state_index == turn_state_index_before

    reused = await service._get_or_create_http_bridge_session(
        proxy_module._HTTPBridgeSessionKey("prompt_cache", "bridge-correct-prompt", None),
        headers={},
        affinity=proxy_module._AffinityPolicy(
            key="bridge-correct-prompt",
            kind=proxy_module.StickySessionKind.PROMPT_CACHE,
        ),
        api_key=None,
        request_model="gpt-5.3-codex-spark",
        request_service_tier=None,
        idle_ttl_seconds=120.0,
        max_sessions=128,
        previous_response_id=previous_response_id,
    )

    assert reused is owner_session
    assert service._http_bridge_previous_response_index == previous_response_index_before
    assert service._http_bridge_turn_state_index == turn_state_index_before


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_same_account_poison_abandonment_preserves_synthesized_turn_state(
    async_client,
    app_instance,
    monkeypatch,
):
    """Regression for synthesized ``http_turn_*`` lost on same-account poison abandonment.

    Turn 1 emits a proxy-synthesized ``x-codex-turn-state: http_turn_*`` on
    ``owner``. Same-account durable continuity abandonment clears the response
    anchor and ``latest_turn_state`` but must retain the synthesized
    ``turn_state`` alias so a subsequent non-account-neutral retry (with
    ``previous_response_id=None``) on a multi-account pool still resolves
    ``owner`` and succeeds with HTTP 200 rather than failing closed with
    ``502 previous_response_owner_unavailable``.
    """
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(
        async_client,
        "acc_synth_turn_poison_owner",
        "synth-turn-poison-owner@example.com",
    )
    sibling_id = await _import_account(
        async_client,
        "acc_synth_turn_poison_sibling",
        "synth-turn-poison-sibling@example.com",
    )
    owner = await _get_account(owner_id)
    sibling = await _get_account(sibling_id)
    assert owner.status == AccountStatus.ACTIVE
    assert sibling.status == AccountStatus.ACTIVE

    turn1_upstream = _FakeBridgeUpstreamWebSocket("resp_synth_poison_t1")
    recovered_upstream = _FakeBridgeUpstreamWebSocket("resp_synth_recovered")
    owner_upstreams: deque[_FakeBridgeUpstreamWebSocket] = deque([turn1_upstream, recovered_upstream])
    connect_calls: list[str | None] = []
    turn_phase = 1

    async def fake_select_account_with_budget(self, deadline, *, request_id, kind, **kwargs):
        del self, deadline, request_id, kind
        preferred = kwargs.get("preferred_account_id")
        if preferred == owner.id:
            return AccountSelection(account=owner, error_message=None, error_code=None)
        if preferred == sibling.id:
            return AccountSelection(account=sibling, error_message=None, error_code=None)
        if turn_phase == 1:
            return AccountSelection(account=owner, error_message=None, error_code=None)
        return AccountSelection(account=sibling, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_calls.append(account_id_header)
        assert account_id_header == owner.chatgpt_account_id
        return owner_upstreams.popleft()

    async def fail_legacy_stream(*args, **kwargs):
        del args, kwargs
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    codex_headers = {
        "User-Agent": "codex-tui/0.163.0 (Ubuntu 24.4.0; x86_64)",
        "originator": "codex_cli_rs",
        "thread-id": "thread-synth-turn-poison-abandon",
        "session_id": "sid-synth-turn-poison-abandon",
    }
    history = [{"role": "user", "content": "Run echo tool"}]
    turn1_events, turn1_headers = await _collect_sse_events_with_headers(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": history,
            "prompt_cache_key": "thread-synth-turn-poison-abandon",
            "stream": True,
        },
        headers=codex_headers,
    )
    _assert_single_response_lifecycle_completed(turn1_events)
    synthesized_turn_state = turn1_headers.get("x-codex-turn-state")
    assert synthesized_turn_state is not None and synthesized_turn_state.startswith("http_turn_")

    service = get_proxy_service_for_app(app_instance)
    assert await service.drain_persistence_tasks(timeout_seconds=_TEST_SYNC_TIMEOUT_SECONDS)

    async with service._http_bridge_lock:
        live_sessions = list(service._http_bridge_sessions.values())
    assert len(live_sessions) == 1
    live_session = live_sessions[0]

    cleared = await http_bridge_upstream_events_module._abandon_durable_http_bridge_continuity(
        service,
        live_session,
        detail="repeated_zero_event_stream_incomplete",
        settle_circuit=False,
    )
    assert cleared is True

    async with service._http_bridge_lock:
        service._http_bridge_sessions.clear()
        service._http_bridge_turn_state_index.clear()
        service._http_bridge_previous_response_index.clear()
    await service._close_http_bridge_session(live_session, release_durable_session=True)

    turn_phase = 2
    full_resend_with_tool = [
        *history,
        {"id": "ctc_synth_1", "type": "custom_tool_call", "call_id": "call-synth-1", "name": "echo", "input": "x"},
        {"type": "custom_tool_call_output", "call_id": "call-synth-1", "output": "ok"},
        {"role": "user", "content": "Continue"},
    ]
    retry_headers = {**codex_headers, "x-codex-turn-state": synthesized_turn_state}
    turn2_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": full_resend_with_tool,
            "prompt_cache_key": "thread-synth-turn-poison-abandon",
            "stream": True,
        },
        headers=retry_headers,
    )
    _assert_single_response_lifecycle_completed(turn2_events)
    assert connect_calls == [owner.chatgpt_account_id, owner.chatgpt_account_id]
    assert len(recovered_upstream.sent_text) == 1
    assert "previous_response_id" not in json.loads(recovered_upstream.sent_text[0])


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_orphaned_closed_row_recovers_via_latest_turn_state(
    async_client,
    app_instance,
    monkeypatch,
):
    """Recovery for already-orphaned ``CLOSED`` rows holding ``latest_turn_state``.

    Simulates a pre-fix ``CLOSED`` row whose alias rows were deleted while
    ``latest_turn_state`` and ``account_id`` remain set and ``latest_response_id``
    was cleared. A non-account-neutral retry echoing that synthesized
    ``x-codex-turn-state`` on a multi-account pool must resolve ``owner`` via
    ``find_session_by_latest_turn_state`` and succeed with HTTP 200.
    """
    from sqlalchemy import delete, update

    from app.db.models import HttpBridgeSessionAlias, HttpBridgeSessionRecord

    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(
        async_client,
        "acc_orphaned_closed_owner",
        "orphaned-closed-owner@example.com",
    )
    sibling_id = await _import_account(
        async_client,
        "acc_orphaned_closed_sibling",
        "orphaned-closed-sibling@example.com",
    )
    owner = await _get_account(owner_id)
    sibling = await _get_account(sibling_id)
    assert owner.status == AccountStatus.ACTIVE
    assert sibling.status == AccountStatus.ACTIVE

    turn1_upstream = _FakeBridgeUpstreamWebSocket("resp_orphaned_closed_t1")
    recovered_upstream = _FakeBridgeUpstreamWebSocket("resp_orphaned_closed_t2")
    owner_upstreams: deque[_FakeBridgeUpstreamWebSocket] = deque([turn1_upstream, recovered_upstream])
    connect_calls: list[str | None] = []
    turn_phase = 1

    async def fake_select_account_with_budget(self, deadline, *, request_id, kind, **kwargs):
        del self, deadline, request_id, kind
        preferred = kwargs.get("preferred_account_id")
        if preferred == owner.id:
            return AccountSelection(account=owner, error_message=None, error_code=None)
        if preferred == sibling.id:
            return AccountSelection(account=sibling, error_message=None, error_code=None)
        if turn_phase == 1:
            return AccountSelection(account=owner, error_message=None, error_code=None)
        return AccountSelection(account=sibling, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_calls.append(account_id_header)
        assert account_id_header == owner.chatgpt_account_id
        return owner_upstreams.popleft()

    async def fail_legacy_stream(*args, **kwargs):
        del args, kwargs
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    codex_headers = {
        "User-Agent": "codex-tui/0.163.0 (Ubuntu 24.4.0; x86_64)",
        "originator": "codex_cli_rs",
        "thread-id": "thread-orphaned-closed-turn-state",
        "session_id": "sid-orphaned-closed-turn-state",
    }
    history = [{"role": "user", "content": "Run echo tool"}]
    turn1_events, turn1_headers = await _collect_sse_events_with_headers(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": history,
            "prompt_cache_key": "thread-orphaned-closed-turn-state",
            "stream": True,
        },
        headers=codex_headers,
    )
    _assert_single_response_lifecycle_completed(turn1_events)
    synthesized_turn_state = turn1_headers.get("x-codex-turn-state")
    assert synthesized_turn_state is not None and synthesized_turn_state.startswith("http_turn_")

    service = get_proxy_service_for_app(app_instance)
    assert await service.drain_persistence_tasks(timeout_seconds=_TEST_SYNC_TIMEOUT_SECONDS)

    async with service._http_bridge_lock:
        live_sessions = list(service._http_bridge_sessions.values())
        service._http_bridge_sessions.clear()
        service._http_bridge_turn_state_index.clear()
        service._http_bridge_previous_response_index.clear()
    for live_session in live_sessions:
        await service._close_http_bridge_session(live_session, release_durable_session=True)

    assert len(live_sessions) == 1
    durable_session_id = live_sessions[0].durable_session_id
    assert durable_session_id is not None

    async with SessionLocal() as db:
        await db.execute(delete(HttpBridgeSessionAlias).where(HttpBridgeSessionAlias.session_id == durable_session_id))
        await db.execute(
            update(HttpBridgeSessionRecord)
            .where(HttpBridgeSessionRecord.id == durable_session_id)
            .values(latest_response_id=None, latest_turn_state=synthesized_turn_state)
        )
        await db.commit()

    turn_phase = 2
    full_resend_with_tool = [
        *history,
        {"id": "ctc_orphan_1", "type": "custom_tool_call", "call_id": "call-orphan-1", "name": "echo", "input": "x"},
        {"type": "custom_tool_call_output", "call_id": "call-orphan-1", "output": "ok"},
        {"role": "user", "content": "Continue"},
    ]
    retry_headers = {**codex_headers, "x-codex-turn-state": synthesized_turn_state}
    turn2_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": full_resend_with_tool,
            "prompt_cache_key": "thread-orphaned-closed-turn-state",
            "stream": True,
        },
        headers=retry_headers,
    )
    _assert_single_response_lifecycle_completed(turn2_events)
    assert connect_calls == [owner.chatgpt_account_id, owner.chatgpt_account_id]
    assert len(recovered_upstream.sent_text) == 1
    assert "previous_response_id" not in json.loads(recovered_upstream.sent_text[0])


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_replayed_turn_state_alias_preserves_owner_without_rekeying_session(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        codex_idle_ttl_seconds=600.0,
        instance_id="instance-a",
        instance_ring=["instance-a", "instance-b"],
    )
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_alias_owner",
        "http-bridge-alias-owner@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    upstreams = [_FakeBridgeUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket()]
    connect_headers_seen: list[dict[str, str]] = []

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del access_token, account_id_header, base_url, session
        connect_headers_seen.append(dict(headers))
        return upstreams.pop(0)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    candidate_suffix = 0
    while True:
        payload = proxy_module.ResponsesRequest(
            model="gpt-5.1",
            instructions="Return exactly OK.",
            input="hello",
            prompt_cache_key=f"owner-alias-thread-{candidate_suffix}",
        )
        affinity = proxy_module._sticky_key_for_responses_request(
            payload,
            {},
            codex_session_affinity=False,
            openai_cache_affinity=True,
            openai_cache_affinity_max_age_seconds=300,
            sticky_threads_enabled=False,
            api_key=None,
        )
        key = proxy_module._make_http_bridge_session_key(
            payload,
            headers={},
            affinity=affinity,
            api_key=None,
            request_id="req_owner_alias",
        )
        if await proxy_module._http_bridge_owner_instance(key, proxy_module.get_settings()) == "instance-a":
            break
        candidate_suffix += 1

    session = await service._get_or_create_http_bridge_session(
        key,
        headers={},
        affinity=affinity,
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=128,
    )

    replay_turn_state = None
    for candidate in ("turn_owner_alias_b", "turn_owner_alias_c", "turn_owner_alias_d", "turn_owner_alias_e"):
        if (
            await proxy_module._http_bridge_owner_instance(
                proxy_module._HTTPBridgeSessionKey("turn_state_header", candidate, None),
                proxy_module.get_settings(),
            )
            == "instance-b"
        ):
            replay_turn_state = candidate
            break
    assert replay_turn_state is not None
    await service._register_http_bridge_turn_state(session, replay_turn_state)
    replay_key = proxy_module._HTTPBridgeSessionKey("turn_state_header", replay_turn_state, None)
    assert (
        service._http_bridge_turn_state_index[
            proxy_module._http_bridge_turn_state_alias_key(replay_turn_state, session.key.api_key_id)
        ]
        == key
    )

    replayed = await service._get_or_create_http_bridge_session(
        replay_key,
        headers={"x-codex-turn-state": replay_turn_state},
        affinity=proxy_module._AffinityPolicy(key=replay_turn_state, kind=proxy_module.StickySessionKind.CODEX_SESSION),
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=128,
    )

    assert replayed is session
    assert replayed.key == key
    assert key in service._http_bridge_sessions
    assert replay_key not in service._http_bridge_sessions
    assert (
        service._http_bridge_turn_state_index[
            proxy_module._http_bridge_turn_state_alias_key(replay_turn_state, session.key.api_key_id)
        ]
        == key
    )
    assert replayed.codex_session is True
    assert replayed.affinity.kind == proxy_module.StickySessionKind.CODEX_SESSION
    assert replayed.affinity.key == replay_turn_state
    assert replayed.idle_ttl_seconds >= 600.0
    replayed.upstream_turn_state = "upstream_turn_state_stale"
    request_state = proxy_module._WebSocketRequestState(
        request_id="req_owner_alias_reconnect",
        model=payload.model,
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
    )
    await service._reconnect_http_bridge_session(replayed, request_state=request_state)
    assert connect_headers_seen[-1]["x-codex-turn-state"] == replay_turn_state
    await service._close_http_bridge_session(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("peer_outcome", ["completed", "retired", "unreachable"])
async def test_v1_responses_forwards_hard_continuation_with_canonical_prompt_cache_key(
    async_client,
    app_instance,
    monkeypatch: pytest.MonkeyPatch,
    peer_outcome: str,
) -> None:
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        instance_id="instance-b",
        instance_ring=["instance-a", "instance-b"],
    )
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_canonical_forward",
        "http-bridge-canonical-forward@example.com",
    )
    service = get_proxy_service_for_app(app_instance)
    prompt_cache_key = "canonical-forward-prompt-cache"
    turn_state = "http_turn_canonical_forward"
    response_id = "resp_canonical_forward"
    durable_lookup = await service._durable_bridge.claim_live_session(
        session_key_kind="prompt_cache",
        session_key_value=prompt_cache_key,
        api_key_id=None,
        instance_id="instance-a",
        owner_process_epoch="remote-process",
        lease_ttl_seconds=60.0,
        account_id=account_id,
        model="gpt-5.1",
        service_tier=None,
        latest_turn_state=turn_state,
        latest_response_id=response_id,
        allow_takeover=True,
    )
    await service._durable_bridge.register_turn_state(
        session_id=durable_lookup.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=durable_lookup.owner_epoch,
        turn_state=turn_state,
        lease_ttl_seconds=60.0,
    )
    await service._durable_bridge.register_previous_response_id(
        session_id=durable_lookup.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=durable_lookup.owner_epoch,
        response_id=response_id,
        lease_ttl_seconds=60.0,
    )

    if peer_outcome == "unreachable":
        async with SessionLocal() as session:
            await session.execute(update(Account).where(Account.id == account_id).values(status=AccountStatus.PAUSED))
            await session.commit()

    local_rebinds = 0
    original_get_or_create = service._get_or_create_http_bridge_session

    async def get_or_create(*args, **kwargs):
        nonlocal local_rebinds
        if not kwargs["allow_forward_to_owner"]:
            local_rebinds += 1
            if peer_outcome == "retired":
                pytest.fail("a terminal peer 404 must not trigger local rebind")
            if peer_outcome == "unreachable":
                assert kwargs["preferred_account_id"] == account_id
                raise proxy_module.ProxyResponseError(
                    502,
                    proxy_module.openai_error(
                        "previous_response_owner_unavailable", "Previous response owner account is unavailable."
                    ),
                )
        return await original_get_or_create(*args, **kwargs)

    monkeypatch.setattr(service, "_get_or_create_http_bridge_session", get_or_create)

    class Ring:
        async def list_active(self, *, require_endpoint: bool = False) -> list[str]:
            assert require_endpoint is True
            return ["instance-a", "instance-b"]

        async def resolve_endpoint(self, instance_id: str) -> str:
            assert instance_id == "instance-a"
            return "http://instance-a"

    forwarded: list[proxy_module._HTTPBridgeOwnerForward] = []

    async def fake_forward_http_bridge_request_to_owner(
        *, owner_forward: proxy_module._HTTPBridgeOwnerForward, **_kwargs: Any
    ) -> AsyncGenerator[str, None]:
        forwarded.append(owner_forward)
        if peer_outcome == "retired":
            error = proxy_module.ProxyResponseError(
                404,
                proxy_module.openai_error(
                    "bridge_previous_response_not_found",
                    "The account that owns this conversation is no longer available; "
                    "resend the full conversation history or start a new conversation.",
                ),
            )
            raise http_bridge_owner_forwarding_module._OwnerForwardRequestError(
                error, outcome=http_bridge_owner_forwarding_module._OwnerForwardOutcome.RECEIVER_REJECTED
            )
        if peer_outcome == "unreachable":
            error = proxy_module.ProxyResponseError(
                503, proxy_module.openai_error("bridge_owner_unreachable", "Peer connection failed.")
            )
            raise http_bridge_owner_forwarding_module._OwnerForwardRequestError(
                error, outcome=http_bridge_owner_forwarding_module._OwnerForwardOutcome.NOT_DISPATCHED
            )
        yield proxy_module.format_sse_event(
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_forwarded_complete",
                    "object": "response",
                    "status": "completed",
                    "output": [],
                },
            }
        )

    original_ring = service._ring_membership
    service._ring_membership = cast(Any, Ring())
    monkeypatch.setattr(
        service,
        "_forward_http_bridge_request_to_owner",
        fake_forward_http_bridge_request_to_owner,
    )
    try:
        response = await async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "continue",
                "prompt_cache_key": prompt_cache_key,
                "previous_response_id": response_id,
                "stream": True,
            },
            headers={"x-codex-turn-state": turn_state},
        )
    finally:
        service._ring_membership = original_ring

    if peer_outcome != "completed":
        assert response.status_code == 404, response.text
        assert response.json()["error"]["code"] == "bridge_previous_response_not_found"
    else:
        assert response.status_code == 200, response.text
        assert any(
            event.get("type") == "response.completed"
            and isinstance(completed_response := event.get("response"), dict)
            and completed_response.get("id") == "resp_forwarded_complete"
            for block in response.text.split("\n\n")
            if (event := proxy_module.parse_sse_data_json(block)) is not None
        ), response.text
    assert local_rebinds == int(peer_outcome == "unreachable")
    assert len(forwarded) == 1
    assert forwarded[0].owner_instance == "instance-a"
    assert forwarded[0].owner_endpoint == "http://instance-a"
    assert forwarded[0].key == proxy_module._HTTPBridgeSessionKey(
        "prompt_cache",
        prompt_cache_key,
        None,
    )


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_waits_for_inflight_recreation_on_missing_turn_state_alias(app_instance):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_turn_state_index.clear()
    service._http_bridge_inflight_sessions.clear()

    replay_turn_state = "http_turn_inflight_replay"
    replay_key = proxy_module._HTTPBridgeSessionKey("turn_state_header", replay_turn_state, None)
    expected_session = _make_dummy_bridge_session(replay_key)
    inflight_future: asyncio.Future = asyncio.get_running_loop().create_future()
    service._http_bridge_inflight_sessions[replay_key] = inflight_future

    request_key = proxy_module._HTTPBridgeSessionKey("request", "derived-key", None)
    try:
        waiter = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                request_key,
                headers={"x-codex-turn-state": replay_turn_state},
                affinity=proxy_module._AffinityPolicy(key="derived-key"),
                api_key=None,
                request_model="gpt-5.4",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        await asyncio.sleep(0)
        assert not waiter.done()
        inflight_future.set_result(expected_session)
        returned = await waiter
    finally:
        service._http_bridge_inflight_sessions.clear()

    assert returned is expected_session


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_generated_turn_state_fails_closed_without_local_alias(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        instance_id="instance-a",
        instance_ring=["instance-a", "instance-b"],
    )
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_missing_alias",
        "http-bridge-missing-alias@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)

    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await service._get_or_create_http_bridge_session(
            proxy_module._HTTPBridgeSessionKey(
                "turn_state_header", "http_turn_missing_alias", None, synthesized_turn_state=True
            ),
            headers={"x-codex-turn-state": "http_turn_missing_alias"},
            affinity=proxy_module._AffinityPolicy(
                key="http_turn_missing_alias",
                kind=proxy_module.StickySessionKind.CODEX_SESSION,
            ),
            api_key=None,
            request_model="gpt-5.1",
            idle_ttl_seconds=120.0,
            max_sessions=128,
        )

    exc = exc_info.value
    assert exc.status_code == 409
    assert exc.payload["error"].get("code") == "bridge_instance_mismatch"


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_turn_state_alias_respects_api_key_isolation(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_api_key_alias",
        "http-bridge-api-key-alias@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    fake_upstream = _FakeBridgeUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input="hello",
        prompt_cache_key="api-key-alias-thread",
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    api_key_a = cast(proxy_module.ApiKeyData, SimpleNamespace(id="api-key-a"))
    session = await service._get_or_create_http_bridge_session(
        proxy_module._make_http_bridge_session_key(
            payload,
            headers={},
            affinity=affinity,
            api_key=api_key_a,
            request_id="req_api_key_alias",
        ),
        headers={},
        affinity=affinity,
        api_key=api_key_a,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=128,
    )
    await service._register_http_bridge_turn_state(session, "http_turn_api_key_alias")

    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await service._get_or_create_http_bridge_session(
            proxy_module._HTTPBridgeSessionKey("turn_state_header", "http_turn_api_key_alias", "api-key-b"),
            headers={"x-codex-turn-state": "http_turn_api_key_alias"},
            affinity=proxy_module._AffinityPolicy(
                key="http_turn_api_key_alias",
                kind=proxy_module.StickySessionKind.CODEX_SESSION,
            ),
            api_key=cast(proxy_module.ApiKeyData, SimpleNamespace(id="api-key-b")),
            request_model=payload.model,
            idle_ttl_seconds=120.0,
            max_sessions=128,
        )

    assert isinstance(exc_info.value, proxy_module.ProxyResponseError)
    exc = exc_info.value
    assert exc.status_code == 409
    assert exc.payload["error"].get("code") == "bridge_instance_mismatch"
    await service._close_http_bridge_session(session)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_closes_disallowed_session_before_owner_mismatch_retry(
    app_instance, monkeypatch
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        instance_id="instance-a",
        instance_ring=["instance-a", "instance-b"],
    )
    service = get_proxy_service_for_app(app_instance)
    key = proxy_module._HTTPBridgeSessionKey("session_header", "shared-session", "key-assignments")
    stale_api_key = _make_api_key_data(key_id="key-assignments", assigned_account_ids=["acc-stale"])
    refreshed_api_key = _make_api_key_data(key_id="key-assignments", assigned_account_ids=["acc-fresh"])
    upstream = _FakeBridgeUpstreamWebSocket()
    stale_session = _make_dummy_bridge_session(key)
    alias_key = proxy_module._http_bridge_turn_state_alias_key("http_turn_owner_retry", key.api_key_id)

    cast(Any, stale_session).account = SimpleNamespace(id="acc-stale", status=AccountStatus.ACTIVE, plan_type="plus")
    cast(Any, stale_session).api_key = stale_api_key
    cast(Any, stale_session).upstream = upstream
    stale_session.downstream_turn_state_aliases.add("http_turn_owner_retry")
    service._http_bridge_sessions[key] = stale_session
    service._http_bridge_turn_state_index[alias_key] = key

    async def fake_http_bridge_owner_instance(session_key, settings, ring_membership=None):
        del settings, ring_membership
        assert session_key == key
        return "instance-b"

    async def fake_active_http_bridge_instance_ring(settings, ring_membership):
        del settings, ring_membership
        return "instance-a", ("instance-a", "instance-b")

    monkeypatch.setattr(proxy_module, "_http_bridge_owner_instance", fake_http_bridge_owner_instance)
    monkeypatch.setattr(proxy_module, "_active_http_bridge_instance_ring", fake_active_http_bridge_instance_ring)

    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await service._get_or_create_http_bridge_session(
            key,
            headers={"session_id": "shared-session"},
            affinity=proxy_module._AffinityPolicy(
                key="shared-session",
                kind=proxy_module.StickySessionKind.CODEX_SESSION,
            ),
            api_key=refreshed_api_key,
            request_model="gpt-5.4",
            idle_ttl_seconds=120.0,
            max_sessions=8,
        )

    exc = exc_info.value
    if exc.status_code == 409:
        assert exc.payload["error"].get("code") == "bridge_instance_mismatch"
    else:
        assert exc.status_code == 503
    assert key not in service._http_bridge_inflight_sessions
    assert key not in service._http_bridge_sessions
    assert alias_key not in service._http_bridge_turn_state_index
    assert stale_session.closed is True
    assert upstream.closed is True


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_preserves_prior_turn_state_aliases(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_alias_preserve",
        "http-bridge-alias-preserve@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    fake_upstream = _FakeBridgeUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input="hello",
        prompt_cache_key="alias-preserve-thread",
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    session = await service._get_or_create_http_bridge_session(
        proxy_module._make_http_bridge_session_key(
            payload,
            headers={},
            affinity=affinity,
            api_key=None,
            request_id="req_alias_preserve",
        ),
        headers={},
        affinity=affinity,
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=128,
    )

    await service._register_http_bridge_turn_state(session, "http_turn_alias_a")
    await service._register_http_bridge_turn_state(session, "http_turn_alias_b")

    replayed = await service._get_or_create_http_bridge_session(
        proxy_module._HTTPBridgeSessionKey("turn_state_header", "http_turn_alias_a", None),
        headers={"x-codex-turn-state": "http_turn_alias_a"},
        affinity=proxy_module._AffinityPolicy(
            key="http_turn_alias_a",
            kind=proxy_module.StickySessionKind.CODEX_SESSION,
        ),
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=128,
    )

    assert replayed is session
    assert "http_turn_alias_a" in replayed.downstream_turn_state_aliases
    assert "http_turn_alias_b" in replayed.downstream_turn_state_aliases
    await service._close_http_bridge_session(session)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_close_waits_for_turn_state_index_lock(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_close_lock",
        "http-bridge-close-lock@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    fake_upstream = _FakeBridgeUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest.model_validate({"model": "gpt-5.1", "instructions": "hi", "input": []})
    affinity = proxy_module._AffinityPolicy(key="turn-close-lock", kind=proxy_module.StickySessionKind.CODEX_SESSION)

    session = await service._get_or_create_http_bridge_session(
        proxy_module._make_http_bridge_session_key(
            payload,
            headers={},
            affinity=affinity,
            api_key=None,
            request_id="req_close_lock",
        ),
        headers={},
        affinity=affinity,
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=128,
    )
    await service._register_http_bridge_turn_state(session, "http_turn_close_lock")

    alias_key = proxy_module._http_bridge_turn_state_alias_key("http_turn_close_lock", session.key.api_key_id)

    async with service._http_bridge_lock:
        close_task = asyncio.create_task(service._close_http_bridge_session(session))
        await asyncio.sleep(0)
        assert not close_task.done()
        assert service._http_bridge_turn_state_index[alias_key] == session.key

    await close_task

    assert alias_key not in service._http_bridge_turn_state_index


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_allows_unstable_request_key_even_on_non_owner_instance(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        instance_id="instance-b",
        instance_ring=["instance-a", "instance-b"],
    )
    account_id = await _import_account(async_client, "acc_http_bridge_unstable", "http-bridge-unstable@example.com")
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    fake_upstream = _FakeBridgeUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest.model_validate(
        {"model": "gpt-5.4", "instructions": "hi", "input": [{"role": "user", "content": "hi"}]}
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=False,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload,
        headers={},
        affinity=affinity,
        api_key=None,
        request_id="req_owner_unstable",
    )

    session = await service._get_or_create_http_bridge_session(
        key,
        headers={},
        affinity=affinity,
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=8,
    )

    assert session.key.affinity_kind == "request"


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_reconnect_uses_last_upstream_turn_state(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_upstream_turn",
        "http-bridge-upstream-turn@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    connect_headers_seen: list[dict[str, str]] = []
    upstreams = [
        _TurnStateBridgeUpstreamWebSocket("upstream_turn_state_1"),
        _TurnStateBridgeUpstreamWebSocket("upstream_turn_state_2"),
        _TurnStateBridgeUpstreamWebSocket("upstream_turn_state_3"),
    ]

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del access_token, account_id_header, base_url, session
        connect_headers_seen.append(dict(headers))
        return upstreams.pop(0)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest.model_validate(
        {"model": "gpt-5.4", "instructions": "hi", "input": [{"role": "user", "content": "hi"}]}
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {"x-codex-turn-state": "local_turn_state"},
        codex_session_affinity=True,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload,
        headers={"x-codex-turn-state": "local_turn_state"},
        affinity=affinity,
        api_key=None,
        request_id="req_turn_state",
    )
    bridge_session = await service._get_or_create_http_bridge_session(
        key,
        headers={"x-codex-turn-state": "local_turn_state"},
        affinity=affinity,
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=8,
    )

    request_state = proxy_module._WebSocketRequestState(
        request_id="req-turn-state-reconnect",
        model=payload.model,
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        response_create_gate_acquired=True,
        request_text=json.dumps({"type": "response.create", "model": "gpt-5.4", "input": []}),
    )
    await service._reconnect_http_bridge_session(bridge_session, request_state=request_state)

    assert connect_headers_seen[0]["x-codex-turn-state"] == "local_turn_state"
    assert connect_headers_seen[1]["x-codex-turn-state"] == "upstream_turn_state_1"
    assert bridge_session.upstream_turn_state == "upstream_turn_state_2"


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_session_id_reconnect_keeps_upstream_turn_state(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_session_reconnect",
        "http-bridge-session-reconnect@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    connect_headers_seen: list[dict[str, str]] = []
    upstreams = [
        _TurnStateBridgeUpstreamWebSocket("upstream_turn_state_1"),
        _TurnStateBridgeUpstreamWebSocket("upstream_turn_state_2"),
        _TurnStateBridgeUpstreamWebSocket("upstream_turn_state_3"),
    ]

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del access_token, account_id_header, base_url, session
        connect_headers_seen.append(dict(headers))
        return upstreams.pop(0)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest.model_validate(
        {"model": "gpt-5.4", "instructions": "hi", "input": [{"role": "user", "content": "hi"}]}
    )
    headers = {"session_id": "session_http_bridge_1"}
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        headers,
        codex_session_affinity=True,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload,
        headers=headers,
        affinity=affinity,
        api_key=None,
        request_id="req_session_turn_state",
    )
    bridge_session = await service._get_or_create_http_bridge_session(
        key,
        headers=headers,
        affinity=affinity,
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=8,
    )
    await service._register_http_bridge_turn_state(bridge_session, "http_turn_alias_session")

    request_state = proxy_module._WebSocketRequestState(
        request_id="req-session-turn-state-reconnect",
        model=payload.model,
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        response_create_gate_acquired=True,
        request_text=json.dumps({"type": "response.create", "model": "gpt-5.4", "input": []}),
    )
    await service._reconnect_http_bridge_session(bridge_session, request_state=request_state)

    assert connect_headers_seen[0]["session_id"] == "session_http_bridge_1"
    assert "x-codex-turn-state" not in connect_headers_seen[0]
    assert connect_headers_seen[1]["x-codex-turn-state"] == "upstream_turn_state_1"
    assert bridge_session.downstream_turn_state == "http_turn_alias_session"
    assert bridge_session.upstream_turn_state == "upstream_turn_state_2"


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_reconnect_uses_refreshed_api_key_assignments_for_reused_session(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_assignment_refresh",
        "http-bridge-assignment-refresh@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    selection_assigned_account_ids: list[list[str]] = []
    upstreams = [
        _TurnStateBridgeUpstreamWebSocket("upstream_turn_state_1"),
        _TurnStateBridgeUpstreamWebSocket("upstream_turn_state_2"),
        _TurnStateBridgeUpstreamWebSocket("upstream_turn_state_3"),
    ]

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        selection_assigned_account_ids.append(list(api_key.assigned_account_ids if api_key is not None else []))
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstreams.pop(0)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    stale_api_key = _make_api_key_data(key_id="key_http_bridge_assignments", assigned_account_ids=["acc-stale"])
    refreshed_api_key = _make_api_key_data(
        key_id="key_http_bridge_assignments",
        assigned_account_ids=["acc-refreshed"],
    )
    payload = proxy_module.ResponsesRequest.model_validate(
        {"model": "gpt-5.4", "instructions": "hi", "input": [{"role": "user", "content": "hi"}]}
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        headers={"session_id": "session_http_bridge_assignment_refresh"},
        codex_session_affinity=True,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=stale_api_key,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload,
        headers={"session_id": "session_http_bridge_assignment_refresh"},
        affinity=affinity,
        api_key=stale_api_key,
        request_id="req_assignment_refresh",
    )
    bridge_session = await service._get_or_create_http_bridge_session(
        key,
        headers={"session_id": "session_http_bridge_assignment_refresh"},
        affinity=affinity,
        api_key=stale_api_key,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=8,
    )

    reused_session = await service._get_or_create_http_bridge_session(
        key,
        headers={"session_id": "session_http_bridge_assignment_refresh"},
        affinity=affinity,
        api_key=refreshed_api_key,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=8,
    )
    assert reused_session is not bridge_session
    assert bridge_session.closed is True
    assert reused_session.api_key == refreshed_api_key

    request_state = proxy_module._WebSocketRequestState(
        request_id="req-assignment-refresh-reconnect",
        model=payload.model,
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        api_key=refreshed_api_key,
        request_text=json.dumps({"type": "response.create", "model": "gpt-5.4", "input": []}),
    )
    await service._reconnect_http_bridge_session(reused_session, request_state=request_state)

    assert selection_assigned_account_ids == [["acc-stale"], ["acc-refreshed"], ["acc-refreshed"]]


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_reconnect_fails_when_reader_cancel_times_out(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_reconnect_cancel_timeout",
        "http-bridge-reconnect-cancel-timeout@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    upstreams = [_FakeBridgeUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket()]

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstreams.pop(0)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest.model_validate(
        {"model": "gpt-5.4", "instructions": "hi", "input": [{"role": "user", "content": "hi"}]}
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {"x-codex-turn-state": "timeout_turn_state"},
        codex_session_affinity=True,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload,
        headers={"x-codex-turn-state": "timeout_turn_state"},
        affinity=affinity,
        api_key=None,
        request_id="req_timeout_turn_state",
    )
    bridge_session = await service._get_or_create_http_bridge_session(
        key,
        headers={"x-codex-turn-state": "timeout_turn_state"},
        affinity=affinity,
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=8,
    )
    original_upstream = bridge_session.upstream

    blocker = asyncio.Event()

    async def blocking_reader_task() -> None:
        await _wait_for_event(blocker)

    original_reader = bridge_session.upstream_reader
    assert original_reader is not None
    original_reader.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await original_reader
    blocking_reader = asyncio.create_task(blocking_reader_task())
    bridge_session.upstream_reader = blocking_reader

    async def fake_await_cancelled_task(
        task, *, timeout_seconds=1.0, label, cleanup_tasks=None, scheduler, cancel=True
    ):
        del task, timeout_seconds, label, cleanup_tasks, cancel
        assert scheduler is service._scheduler
        return False

    monkeypatch.setattr(proxy_module, "_await_cancelled_task", fake_await_cancelled_task)

    request_state = proxy_module._WebSocketRequestState(
        request_id="req-timeout-reconnect",
        model=payload.model,
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        response_create_gate_acquired=True,
        request_text=json.dumps({"type": "response.create", "model": "gpt-5.4", "input": []}),
    )

    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await service._reconnect_http_bridge_session(
            bridge_session,
            request_state=request_state,
            restart_reader=True,
        )

    error_payload = exc_info.value.payload["error"]
    assert exc_info.value.status_code == 502
    assert error_payload.get("code") == "upstream_unavailable"
    assert "reader did not shut down cleanly" in (error_payload.get("message") or "")
    assert bridge_session.closed is True
    assert bridge_session.upstream is original_upstream
    blocking_reader.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await blocking_reader


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_prefers_evicting_prompt_cache_session_before_codex_session(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, max_sessions=2, codex_idle_ttl_seconds=600.0)
    account_id = await _import_account(async_client, "acc_http_bridge_evict_pref", "http-bridge-evict-pref@example.com")
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    upstreams = [_FakeBridgeUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket()]

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstreams.pop(0)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest.model_validate(
        {"model": "gpt-5.4", "instructions": "hi", "input": [{"role": "user", "content": "hi"}]}
    )

    codex_affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {"x-codex-turn-state": "turn_state_1"},
        codex_session_affinity=True,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    codex_key = proxy_module._make_http_bridge_session_key(
        payload,
        headers={"x-codex-turn-state": "turn_state_1"},
        affinity=codex_affinity,
        api_key=None,
        request_id="req_codex",
    )
    codex_session = await service._get_or_create_http_bridge_session(
        codex_key,
        headers={"x-codex-turn-state": "turn_state_1"},
        affinity=codex_affinity,
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=2,
    )
    codex_session.last_used_at = time.monotonic() - 50.0

    prompt_payload = proxy_module.ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [{"role": "user", "content": "hi"}],
            "prompt_cache_key": "prompt_cache_1",
        }
    )
    prompt_affinity = proxy_module._sticky_key_for_responses_request(
        prompt_payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    prompt_key = proxy_module._make_http_bridge_session_key(
        prompt_payload,
        headers={},
        affinity=prompt_affinity,
        api_key=None,
        request_id="req_prompt",
    )
    prompt_session = await service._get_or_create_http_bridge_session(
        prompt_key,
        headers={},
        affinity=prompt_affinity,
        api_key=None,
        request_model=prompt_payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=2,
    )
    prompt_session.last_used_at = time.monotonic() - 5.0

    next_payload = proxy_module.ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "next",
            "input": [{"role": "user", "content": "next"}],
            "prompt_cache_key": "prompt_cache_2",
        }
    )
    next_affinity = proxy_module._sticky_key_for_responses_request(
        next_payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    next_key = proxy_module._make_http_bridge_session_key(
        next_payload,
        headers={},
        affinity=next_affinity,
        api_key=None,
        request_id="req_prompt_2",
    )

    created = await service._get_or_create_http_bridge_session(
        next_key,
        headers={},
        affinity=next_affinity,
        api_key=None,
        request_model=next_payload.model,
        idle_ttl_seconds=120.0,
        max_sessions=2,
    )

    async with service._http_bridge_lock:
        assert codex_key in service._http_bridge_sessions
        assert prompt_key not in service._http_bridge_sessions
        assert next_key in service._http_bridge_sessions
    assert created.key == next_key


@pytest.mark.asyncio
async def test_get_or_create_http_bridge_session_honors_passed_prompt_cache_idle_ttl(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        prompt_cache_idle_ttl_seconds=1800.0,
    )
    account_id = await _import_account(async_client, "acc_prompt_ttl", "prompt-ttl@example.com")
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    payload = proxy_module.ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [{"role": "user", "content": "hi"}],
            "prompt_cache_key": "prompt-cache-ttl-test",
        }
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload,
        headers={},
        affinity=affinity,
        api_key=None,
        request_id="req_prompt_ttl",
    )
    cached_settings = await proxy_module.get_settings_cache().get()
    monkeypatch.setattr(
        proxy_module,
        "get_settings_cache",
        lambda: _SettingsCache(
            _make_dashboard_settings(
                prefer_earlier_reset_accounts=cached_settings.prefer_earlier_reset_accounts,
                gateway_safe_mode=cached_settings.http_responses_session_bridge_gateway_safe_mode,
                prompt_cache_idle_ttl_seconds=3600,
            )
        ),
    )

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_open_upstream_websocket_with_budget(self, account, headers, *, timeout_seconds):
        del self, account, headers, timeout_seconds
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_open_upstream_websocket_with_budget",
        fake_open_upstream_websocket_with_budget,
    )

    session = await service._get_or_create_http_bridge_session(
        key,
        headers={},
        affinity=affinity,
        api_key=None,
        request_model=payload.model,
        idle_ttl_seconds=proxy_module._effective_http_bridge_idle_ttl_seconds(
            affinity=affinity,
            idle_ttl_seconds=120.0,
            codex_idle_ttl_seconds=900.0,
            prompt_cache_idle_ttl_seconds=1800.0,
        ),
        max_sessions=32,
    )

    assert session.idle_ttl_seconds == 1800.0
    await service._close_http_bridge_session(session)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_reuses_upstream_websocket_and_preserves_previous_response_id(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(async_client, "acc_http_bridge_reuse", "http-bridge-reuse@example.com")
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    connect_calls: list[tuple[str | None, str | None]] = []

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_calls.append((account_id, account_id_header))
        return fake_upstream

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    payload = {
        "model": "gpt-5.1",
        "instructions": "Return exactly OK.",
        "input": "hello",
        "prompt_cache_key": "http-bridge-thread-1",
        "client_metadata": {
            "keep": "yes",
            "x-codex-installation-id": "client-spoofed-installation-id",
        },
    }
    first = await async_client.post(
        "/v1/responses",
        json=payload,
        headers={"x-codex-window-id": "parent-thread:0"},
    )
    assert first.status_code == 200
    first_body = first.json()

    second = await async_client.post(
        "/v1/responses",
        json={**payload, "previous_response_id": first_body["id"]},
        headers={
            "x-openai-subagent": "collab_spawn",
            "x-codex-parent-thread-id": "parent-thread",
            "x-codex-window-id": "child-thread:0",
        },
    )
    assert second.status_code == 200
    second_body = second.json()

    assert first_body["id"] == "resp_bridge_1"
    assert second_body["id"] == "resp_bridge_2"
    assert connect_calls == [(account_id, account.chatgpt_account_id)]
    assert len(fake_upstream.sent_text) == 2
    first_upstream_payload = json.loads(fake_upstream.sent_text[0])
    assert "tools" not in first_upstream_payload
    assert first_upstream_payload["client_metadata"]["keep"] == "yes"
    assert first_upstream_payload["client_metadata"]["x-codex-installation-id"] == account.codex_installation_id
    assert first_upstream_payload["client_metadata"]["x-codex-installation-id"] != "client-spoofed-installation-id"
    assert first_upstream_payload["client_metadata"]["x-codex-window-id"] == "parent-thread:0"
    assert "x-openai-subagent" not in first_upstream_payload["client_metadata"]
    assert "x-codex-parent-thread-id" not in first_upstream_payload["client_metadata"]
    second_upstream_payload = json.loads(fake_upstream.sent_text[1])
    assert second_upstream_payload["previous_response_id"] == "resp_bridge_1"
    assert second_upstream_payload["client_metadata"]["x-openai-subagent"] == "collab_spawn"
    assert second_upstream_payload["client_metadata"]["x-codex-parent-thread-id"] == "parent-thread"
    assert second_upstream_payload["client_metadata"]["x-codex-window-id"] == "child-thread:0"


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_replaces_busy_codex_session_on_unanchored_full_resend_steer(
    async_client,
    app_instance,
    monkeypatch,
) -> None:
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_busy_steer",
        "http-bridge-busy-steer@example.com",
    )
    account = await _get_account(account_id)
    upstreams = [
        _FakeBridgeUpstreamWebSocket("resp_busy_t1"),
        _FakeBridgeUpstreamWebSocket("resp_busy_steer_t2"),
    ]
    connect_calls: list[str | None] = []

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        upstream = upstreams[min(len(connect_calls), len(upstreams) - 1)]
        connect_calls.append(account_id_header)
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    base_headers = {
        "session_id": "busy-steer-integration-session",
        "user-agent": "codex_exec/0.153.4",
    }
    first_input = [{"role": "user", "content": [{"type": "input_text", "text": "turn 1"}]}]
    first_events, first_headers = await _collect_sse_events_with_headers(
        async_client,
        "/backend-api/codex/responses",
        json_body={"model": "gpt-5.4", "instructions": "Return OK", "input": first_input, "stream": True},
        headers=base_headers,
    )
    assert next(e["response"]["id"] for e in first_events if e["type"] == "response.completed") == "resp_busy_t1_1"
    turn_state = first_headers.get("x-codex-turn-state")
    assert turn_state is not None

    service = get_proxy_service_for_app(app_instance)
    assert await service.drain_persistence_tasks(timeout_seconds=_TEST_SYNC_TIMEOUT_SECONDS)
    async with service._http_bridge_lock:
        busy_session = next(iter(service._http_bridge_sessions.values()))

    inflight_request = proxy_module._WebSocketRequestState(
        request_id="req_busy_inflight",
        model="gpt-5.4",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=1.0,
        event_queue=asyncio.Queue(),
    )
    async with busy_session.pending_lock:
        busy_session.pending_requests.append(inflight_request)
        busy_session.queued_request_count = 1
    try:
        steer_input = [
            *first_input,
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "OK", "annotations": []}],
            },
            {"role": "user", "content": [{"type": "input_text", "text": "steer"}]},
        ]
        second_events, _ = await _collect_sse_events_with_headers(
            async_client,
            "/backend-api/codex/responses",
            json_body={"model": "gpt-5.4", "instructions": "Return OK", "input": steer_input, "stream": True},
            headers={**base_headers, "x-codex-turn-state": turn_state},
        )
    finally:
        async with busy_session.pending_lock:
            busy_session.pending_requests.clear()
            busy_session.queued_request_count = 0

    completed_id = next(e["response"]["id"] for e in second_events if e["type"] == "response.completed")
    assert completed_id == "resp_busy_steer_t2_1"
    assert connect_calls == [account.chatgpt_account_id, account.chatgpt_account_id]
    assert busy_session.upstream_control.retire_after_drain is True
    assert busy_session.closed is False
    steer_frame = json.loads(upstreams[1].sent_text[0])
    assert "previous_response_id" not in steer_frame
    assert len(steer_frame["input"]) == len(steer_input)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_busy_codex_replacement_settles_predecessor_operation_across_epoch_advance(
    async_client,
    app_instance,
    monkeypatch,
) -> None:
    _install_bridge_settings(monkeypatch, enabled=True)
    await _import_account(
        async_client,
        "acc_http_bridge_busy_steer_settle",
        "http-bridge-busy-steer-settle@example.com",
    )

    class _ControlledDelayedUpstream(_FakeBridgeUpstreamWebSocket):
        def __init__(self, prefix: str, *, hold_completion_until: asyncio.Event | None = None) -> None:
            super().__init__(prefix)
            self._hold_completion_until = hold_completion_until
            self.created_second = asyncio.Event()

        async def send_text(self, text: str) -> None:
            self.sent_text.append(text)
            call_index = len(self.sent_text)
            response_id = f"{self.response_id_prefix}_{call_index}"
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": response_id, "object": "response", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            if self._hold_completion_until is not None and call_index == 2:
                self.created_second.set()
                await self._hold_completion_until.wait()
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": response_id,
                                "object": "response",
                                "status": "completed",
                                "output": [
                                    {
                                        "type": "message",
                                        "role": "assistant",
                                        "content": [{"type": "output_text", "text": "OK"}],
                                    }
                                ],
                                "usage": {
                                    "input_tokens": 24,
                                    "output_tokens": 2,
                                    "total_tokens": 26,
                                    "input_tokens_details": {"cached_tokens": 20},
                                    "output_tokens_details": {"reasoning_tokens": 0},
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )

    release_predecessor = asyncio.Event()
    delayed_upstream = _ControlledDelayedUpstream("resp_pred", hold_completion_until=release_predecessor)
    upstreams: list[_FakeBridgeUpstreamWebSocket] = [
        delayed_upstream,
        _FakeBridgeUpstreamWebSocket("resp_succ"),
    ]
    connect_calls: list[str | None] = []

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        upstream = upstreams[min(len(connect_calls), len(upstreams) - 1)]
        connect_calls.append(account_id_header)
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    base_headers = {
        "session_id": "busy-steer-durable-settle-session",
        "user-agent": "codex_exec/0.153.4",
    }
    turn1_input = [{"role": "user", "content": [{"type": "input_text", "text": "turn 1"}]}]
    turn1_events, turn1_headers = await _collect_sse_events_with_headers(
        async_client,
        "/backend-api/codex/responses",
        json_body={"model": "gpt-5.4", "instructions": "Return OK", "input": turn1_input, "stream": True},
        headers=base_headers,
    )
    assert next(e["response"]["id"] for e in turn1_events if e["type"] == "response.completed") == "resp_pred_1"
    turn_state = turn1_headers.get("x-codex-turn-state")
    assert turn_state is not None

    service = get_proxy_service_for_app(app_instance)
    assert await service.drain_persistence_tasks(timeout_seconds=_TEST_SYNC_TIMEOUT_SECONDS)
    async with service._http_bridge_lock:
        predecessor_session = next(iter(service._http_bridge_sessions.values()))
        predecessor_epoch = predecessor_session.durable_owner_epoch
        durable_session_id = predecessor_session.durable_session_id
    assert predecessor_epoch is not None
    assert durable_session_id is not None

    # Start operation A on predecessor_session and wait until upstream accepts it, then block completion.
    turn2_input = [
        *turn1_input,
        {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "OK", "annotations": []}],
        },
        {"role": "user", "content": [{"type": "input_text", "text": "long turn 2"}]},
    ]
    op_a_task = asyncio.create_task(
        _collect_sse_events_with_headers(
            async_client,
            "/backend-api/codex/responses",
            json_body={"model": "gpt-5.4", "instructions": "Return OK", "input": turn2_input, "stream": True},
            headers={**base_headers, "x-codex-turn-state": turn_state},
        )
    )
    try:
        await asyncio.wait_for(delayed_upstream.created_second.wait(), timeout=5.0)
        # While operation A is still pending at predecessor_epoch, issue an unanchored full-resend steer.
        steer_input = [
            *turn1_input,
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "OK", "annotations": []}],
            },
            {"role": "user", "content": [{"type": "input_text", "text": "steer"}]},
        ]
        steer_events, _ = await _collect_sse_events_with_headers(
            async_client,
            "/backend-api/codex/responses",
            json_body={"model": "gpt-5.4", "instructions": "Return OK", "input": steer_input, "stream": True},
            headers={**base_headers, "x-codex-turn-state": turn_state},
        )
        assert next(e["response"]["id"] for e in steer_events if e["type"] == "response.completed") == "resp_succ_1"
        async with service._http_bridge_lock:
            successor_session = service._http_bridge_sessions.get(predecessor_session.key)
            assert successor_session is not None and successor_session is not predecessor_session
            assert successor_session.durable_session_id == durable_session_id
            assert successor_session.durable_owner_epoch is not None
            assert successor_session.durable_owner_epoch > predecessor_epoch
            successor_epoch = successor_session.durable_owner_epoch

        # Let operation A complete after successor claimed epoch e+1; predecessor settles and drains cleanly.
        release_predecessor.set()
        op_a_events, _ = await asyncio.wait_for(op_a_task, timeout=5.0)
        assert next(e["response"]["id"] for e in op_a_events if e["type"] == "response.completed") == "resp_pred_2"
        assert await service.drain_persistence_tasks(timeout_seconds=_TEST_SYNC_TIMEOUT_SECONDS)

        from app.db.models import HttpBridgeOperationRecord, HttpBridgeSessionRecord

        async with service._durable_bridge._session_factory() as db_session:
            session_row = await db_session.get(HttpBridgeSessionRecord, durable_session_id)
            assert session_row is not None
            assert session_row.owner_epoch == successor_epoch
            assert session_row.state == HttpBridgeSessionState.ACTIVE
            ops = (
                (
                    await db_session.execute(
                        select(HttpBridgeOperationRecord).where(HttpBridgeOperationRecord.response_id == "resp_pred_2")
                    )
                )
                .scalars()
                .all()
            )
            assert len(ops) == 1
            assert ops[0].state == "completed"
    finally:
        release_predecessor.set()
        if not op_a_task.done():
            op_a_task.cancel()
            await asyncio.gather(op_a_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_lagging_durable_lookup_does_not_roll_back_live_anchor(
    async_client,
    app_instance,
    monkeypatch,
) -> None:
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_lagging_lookup",
        "http-bridge-lagging-lookup@example.com",
    )
    fake_upstream = _FakeBridgeUpstreamWebSocket("resp_lag_live")

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    headers = {
        "session_id": "lagging-durable-lookup-session",
        "user-agent": "codex_exec/0.153.4",
    }
    turn1_input = [{"role": "user", "content": [{"type": "input_text", "text": "t1"}]}]
    turn1_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={"model": "gpt-5.4", "instructions": "Return OK", "input": turn1_input, "stream": True},
        headers=headers,
    )
    assert next(e["response"]["id"] for e in turn1_events if e["type"] == "response.completed") == "resp_lag_live_1"

    turn2_input = [
        *turn1_input,
        {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "OK", "annotations": []}],
        },
        {"role": "user", "content": [{"type": "input_text", "text": "t2"}]},
    ]
    turn2_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={"model": "gpt-5.4", "instructions": "Return OK", "input": turn2_input, "stream": True},
        headers=headers,
    )
    assert next(e["response"]["id"] for e in turn2_events if e["type"] == "response.completed") == "resp_lag_live_2"

    service = get_proxy_service_for_app(app_instance)
    assert await service.drain_persistence_tasks(timeout_seconds=_TEST_SYNC_TIMEOUT_SECONDS)
    async with service._http_bridge_lock:
        live_session = next(iter(service._http_bridge_sessions.values()))
    assert live_session.last_completed_response_id == "resp_lag_live_2"
    assert live_session.last_completed_input_count == 3

    lagging_lookup = proxy_module.DurableBridgeLookup(
        session_id=live_session.durable_session_id or "durable-lag-session",
        canonical_kind=live_session.key.affinity_kind,
        canonical_key=live_session.key.affinity_key,
        api_key_scope="global",
        account_id=account_id,
        owner_instance_id=proxy_module.get_settings().http_responses_session_bridge_instance_id,
        owner_epoch=live_session.durable_owner_epoch or 1,
        lease_expires_at=None,
        state=HttpBridgeSessionState.ACTIVE,
        latest_turn_state=live_session.downstream_turn_state,
        latest_response_id="resp_lag_live_1",
        latest_input_item_count=len(turn1_input),
        latest_input_full_fingerprint=proxy_module._fingerprint_input_items(cast(Any, turn1_input)),
        model="gpt-5.4",
    )
    monkeypatch.setattr(service._durable_bridge, "lookup_request_targets", AsyncMock(return_value=lagging_lookup))

    turn3_input = [
        *turn2_input,
        {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "OK", "annotations": []}],
        },
        {"role": "user", "content": [{"type": "input_text", "text": "t3"}]},
    ]
    turn3_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={"model": "gpt-5.4", "instructions": "Return OK", "input": turn3_input, "stream": True},
        headers=headers,
    )
    assert next(e["response"]["id"] for e in turn3_events if e["type"] == "response.completed") == "resp_lag_live_3"
    turn3_frame = json.loads(fake_upstream.sent_text[2])
    assert turn3_frame["previous_response_id"] == "resp_lag_live_2"
    assert len(turn3_frame["input"]) == 2


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_reuses_quota_admitted_spark_then_rejects_current_plan_change(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    raw_account_id = "acc_http_bridge_spark_catalog_omission"
    account_id = await _import_account(
        async_client,
        raw_account_id,
        "http-bridge-spark-catalog-omission@example.com",
        plan_type="pro",
    )
    account = await _get_account(account_id)
    async with SessionLocal() as session:
        additional_usage = AdditionalUsageRepository(session)
        await additional_usage.add_entry(
            account_id=account_id,
            limit_name="GPT-5.3-Codex-Spark",
            metered_feature="codex_bengalfox",
            window="primary",
            used_percent=0.0,
            reset_at=None,
            window_minutes=300,
            recorded_at=utcnow(),
        )

    registry = ModelRegistry(ttl_seconds=60.0)
    spark_model = replace(
        registry.get_models_with_fallback()["gpt-5.3-codex-spark"],
        raw={
            "service_tiers": [{"slug": "priority"}],
            "additional_speed_tiers": ["fast"],
            "default_service_tier": "priority",
        },
    )
    await registry.update(
        {"pro": [spark_model]},
        per_account_results={account_id: ("pro", [])},
        active_account_plans={account_id: "pro"},
    )
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    connect_calls: list[tuple[str | None, str | None]] = []

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_calls.append((account_id, account_id_header))
        return fake_upstream

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr("app.modules.proxy.load_balancer.get_model_registry", lambda: registry)
    monkeypatch.setattr("app.modules.proxy._service.support.get_model_registry", lambda: registry)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    payload = {
        "model": "gpt-5.3-codex-spark",
        "service_tier": " Priority ",
        "instructions": "Return exactly OK.",
        "input": "hello",
        "prompt_cache_key": "http-bridge-spark-catalog-omission",
    }
    first = await async_client.post("/v1/responses", json=payload)
    assert first.status_code == 200
    first_body = first.json()

    second = await async_client.post(
        "/v1/responses",
        json={**payload, "previous_response_id": first_body["id"]},
    )
    assert second.status_code == 200
    second_body = second.json()

    await registry.update(
        {"pro": [spark_model]},
        per_account_results={account_id: ("plus", [])},
        active_account_plans={account_id: "plus"},
    )
    snapshot = registry.get_snapshot()
    assert snapshot is not None
    assert snapshot.account_plans[account_id] == "plus"

    rejected = await async_client.post(
        "/v1/responses",
        json={**payload, "previous_response_id": second_body["id"]},
    )
    assert rejected.status_code == 502, rejected.text
    assert rejected.json()["error"] == {
        "message": "Upstream websocket closed before response.completed",
        "type": "server_error",
        "code": "stream_incomplete",
    }

    assert connect_calls == [(account_id, account.chatgpt_account_id)]
    assert len(fake_upstream.sent_text) == 2
    service = get_proxy_service_for_app(app_instance)
    bridge_key = proxy_module._HTTPBridgeSessionKey(
        "prompt_cache",
        "http-bridge-spark-catalog-omission",
        None,
    )
    bridge_session = service._http_bridge_sessions[bridge_key]
    assert bridge_session.catalog_omission_quota_admission == CatalogOmissionQuotaAdmission(
        normalized_model="gpt-5.3-codex-spark",
        canonical_quota_key="codex_spark",
        normalized_effective_service_tier="priority",
    )


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_forks_incompatible_prompt_cache_waiter_without_retiring_creator(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        admission_wait_timeout_seconds=1.0,
    )
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_incompatible_prompt_cache_waiter",
        "http-bridge-incompatible-prompt-cache-waiter@example.com",
        plan_type="pro",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)

    class Registry:
        def get_snapshot(self):
            return SimpleNamespace(account_plans={account_id: "pro"})

        def account_ids_for_model(self, model: str) -> frozenset[str]:
            assert model == "gpt-5.3-codex-spark"
            return frozenset()

        def plan_types_for_model(self, model: str) -> frozenset[str]:
            assert model == "gpt-5.3-codex-spark"
            return frozenset({"pro"})

        def account_ids_for_model_service_tier(self, model: str, service_tier: str) -> frozenset[str]:
            assert (model, service_tier) == ("gpt-5.3-codex-spark", "priority")
            return frozenset()

        def plan_types_for_model_service_tier(self, model: str, service_tier: str) -> frozenset[str]:
            assert (model, service_tier) == ("gpt-5.3-codex-spark", "priority")
            return frozenset({"pro"})

    class DelayedUpstream(_FakeBridgeUpstreamWebSocket):
        def __init__(self) -> None:
            super().__init__()
            self.request_started = asyncio.Event()
            self.release_response = asyncio.Event()

        async def send_text(self, text: str) -> None:
            self.request_started.set()
            await _wait_for_event(self.release_response)
            await super().send_text(text)

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        service_tier=None,
        **kwargs,
    ):
        del self, deadline, kwargs
        normalized_service_tier = (
            None
            if service_tier is None or service_tier.strip().lower() in {"auto", "default"}
            else service_tier.strip().lower()
        )
        return AccountSelection(
            account=account,
            error_message=None,
            error_code=None,
            catalog_omission_quota_admission=CatalogOmissionQuotaAdmission(
                normalized_model="gpt-5.3-codex-spark",
                canonical_quota_key="codex_spark",
                normalized_effective_service_tier=normalized_service_tier,
            ),
        )

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    first_connect_started = asyncio.Event()
    release_first_connect = asyncio.Event()
    second_connect_started = asyncio.Event()
    upstreams: list[DelayedUpstream] = []

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        upstream = DelayedUpstream()
        upstreams.append(upstream)
        if len(upstreams) == 1:
            first_connect_started.set()
            await _wait_for_event(release_first_connect)
        else:
            second_connect_started.set()
        return upstream

    created_sessions: list[proxy_module._HTTPBridgeSession] = []
    second_session_created = asyncio.Event()
    create_session = service._create_http_bridge_session

    async def capture_created_session(key, **kwargs):
        created_session = await create_session(key, **kwargs)
        created_sessions.append(created_session)
        if len(created_sessions) == 2:
            second_session_created.set()
        return created_session

    scheduled_sessions: list[proxy_module._HTTPBridgeSession] = []
    schedule_session_closes = service._schedule_http_bridge_session_closes

    def capture_scheduled_sessions(sessions, *, reason):
        scheduled_sessions.extend(sessions)
        schedule_session_closes(sessions, reason=reason)

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_support, "get_model_registry", lambda: Registry())
    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)
    monkeypatch.setattr(service, "_create_http_bridge_session", capture_created_session)
    monkeypatch.setattr(service, "_schedule_http_bridge_session_closes", capture_scheduled_sessions)

    payload = {
        "model": "gpt-5.3-codex-spark",
        "instructions": "Return exactly OK.",
        "input": "hello",
        "prompt_cache_key": "http-bridge-incompatible-prompt-cache-waiter",
    }
    first_task = asyncio.create_task(async_client.post("/v1/responses", json=payload))
    second_task = None
    try:
        await _wait_for_event(first_connect_started)
        second_task = asyncio.create_task(
            async_client.post(
                "/v1/responses",
                json={**payload, "input": "hello priority", "service_tier": "priority"},
            )
        )
        for _ in range(10):
            await asyncio.sleep(0)
        release_first_connect.set()

        await _wait_for_event(second_connect_started)
        await _wait_for_event(second_session_created)
        assert len(created_sessions) == 2
        creator_session, waiter_session = created_sessions

        assert len(upstreams) == 2
        assert creator_session is not waiter_session
        assert creator_session.upstream is upstreams[0]
        assert waiter_session.upstream is upstreams[1]
        assert creator_session.closed is False
        assert service._http_bridge_sessions.get(creator_session.key) is creator_session
        assert creator_session not in scheduled_sessions
        assert waiter_session.key.affinity_kind == "internal_request_parallel"

        await _wait_for_event(upstreams[0].request_started)
        await _wait_for_event(upstreams[1].request_started)
        for upstream in upstreams:
            upstream.release_response.set()
        first_response, second_response = await asyncio.wait_for(
            asyncio.gather(first_task, second_task),
            timeout=_TEST_SYNC_TIMEOUT_SECONDS,
        )
    finally:
        release_first_connect.set()
        for upstream in upstreams:
            upstream.release_response.set()
        pending_tasks = [task for task in (first_task, second_task) if task is not None]
        await asyncio.gather(*pending_tasks, return_exceptions=True)

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert first_response.json()["output"][0]["content"][0]["text"] == "OK"
    assert second_response.json()["output"][0]["content"][0]["text"] == "OK"
    assert creator_session.closed is False


@pytest.mark.asyncio
async def test_forwarded_priority_prompt_cache_mismatch_forks_on_canonical_owner(
    async_client,
    app_instance,
    monkeypatch,
):
    from app.core.middleware import request_id as request_id_middleware_module
    from app.modules.proxy import api as proxy_api_module
    from app.modules.proxy.http_bridge_forwarding import HTTPBridgeForwardContext, build_owner_forward_headers

    owner_settings = _make_app_settings(
        enabled=True,
        instance_id="instance-a",
        instance_ring=["instance-a", "instance-b"],
    )
    origin_settings = _make_app_settings(
        enabled=True,
        instance_id="instance-b",
        instance_ring=["instance-a", "instance-b"],
    )
    _install_proxy_settings(
        monkeypatch,
        app_settings=owner_settings,
        dashboard_settings=_make_dashboard_settings(),
    )
    monkeypatch.setattr(proxy_api_module, "get_settings", lambda: owner_settings)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_forwarded_prompt_mismatch",
        "http-bridge-forwarded-prompt-mismatch@example.com",
        plan_type="pro",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)

    class Registry:
        def get_snapshot(self):
            return SimpleNamespace(account_plans={account_id: "pro"})

        def account_ids_for_model(self, model: str) -> frozenset[str]:
            assert model == "gpt-5.3-codex-spark"
            return frozenset()

        def plan_types_for_model(self, model: str) -> frozenset[str]:
            assert model == "gpt-5.3-codex-spark"
            return frozenset({"pro"})

        def account_ids_for_model_service_tier(self, model: str, service_tier: str) -> frozenset[str]:
            assert (model, service_tier) == ("gpt-5.3-codex-spark", "priority")
            return frozenset()

        def plan_types_for_model_service_tier(self, model: str, service_tier: str) -> frozenset[str]:
            assert (model, service_tier) == ("gpt-5.3-codex-spark", "priority")
            return frozenset({"pro"})

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        service_tier=None,
        **kwargs,
    ):
        del self, deadline, kwargs
        normalized_service_tier = (
            None
            if service_tier is None or service_tier.strip().lower() in {"auto", "default"}
            else service_tier.strip().lower()
        )
        return AccountSelection(
            account=account,
            error_message=None,
            error_code=None,
            catalog_omission_quota_admission=CatalogOmissionQuotaAdmission(
                normalized_model="gpt-5.3-codex-spark",
                canonical_quota_key="codex_spark",
                normalized_effective_service_tier=normalized_service_tier,
            ),
        )

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    upstreams: list[_FakeBridgeUpstreamWebSocket] = []

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        upstream = _FakeBridgeUpstreamWebSocket()
        upstreams.append(upstream)
        return upstream

    async def fail_legacy_stream(*args, **kwargs):
        del args, kwargs
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    class Ring:
        async def list_active(self, *, require_endpoint: bool = False) -> list[str]:
            assert require_endpoint is True
            return ["instance-a", "instance-b"]

        async def resolve_endpoint(self, instance_id: str) -> str:
            return f"http://{instance_id}"

    monkeypatch.setattr(proxy_support, "get_model_registry", lambda: Registry())
    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)
    monkeypatch.setattr(request_id_middleware_module, "uuid4", lambda: "forwarded-request-scope")

    ring = cast(Any, Ring())
    original_ring = service._ring_membership
    service._ring_membership = ring
    canonical_key = proxy_module._HTTPBridgeSessionKey("prompt_cache", "forwarded-prompt-1", None)
    fork_key = proxy_module._HTTPBridgeSessionKey(
        "internal_request_parallel",
        "95427abf10b750a60b5a5d3528343e28c89e8c3a3e428ae51df95534cbf803b3",
        None,
    )
    assert await proxy_module._http_bridge_owner_instance(canonical_key, owner_settings, ring) == "instance-a"
    assert await proxy_module._http_bridge_owner_instance(canonical_key, origin_settings, ring) == "instance-a"
    assert await proxy_module._http_bridge_owner_instance(fork_key, owner_settings, ring) == "instance-b"

    scheduled_sessions: list[proxy_module._HTTPBridgeSession] = []
    schedule_session_closes = service._schedule_http_bridge_session_closes

    def capture_scheduled_sessions(sessions, *, reason):
        scheduled_sessions.extend(sessions)
        schedule_session_closes(sessions, reason=reason)

    monkeypatch.setattr(service, "_schedule_http_bridge_session_closes", capture_scheduled_sessions)
    creator_payload = {
        "model": "gpt-5.3-codex-spark",
        "instructions": "Return exactly OK.",
        "input": "hello",
        "prompt_cache_key": canonical_key.affinity_key,
    }
    priority_payload = proxy_module.ResponsesRequest.model_validate(
        {**creator_payload, "input": "hello priority", "service_tier": "priority"}
    )
    forward_context = HTTPBridgeForwardContext(
        origin_instance="instance-b",
        target_instance="instance-a",
        codex_session_affinity=False,
        downstream_turn_state=None,
        original_request_unanchored=False,
        original_affinity_kind=canonical_key.affinity_kind,
        original_affinity_key=canonical_key.affinity_key,
    )
    forward_headers = build_owner_forward_headers(
        headers={"x-request-id": "forwarded-priority-request"},
        payload=priority_payload,
        context=forward_context,
    )

    try:
        creator_response = await async_client.post(
            "/v1/responses",
            json=creator_payload,
            headers={"x-request-id": "creator-request"},
        )
        assert creator_response.status_code == 200, creator_response.text
        creator_session = service._http_bridge_sessions[canonical_key]
        creator_response_ids = set(creator_session.previous_response_ids)

        priority_response = await async_client.post(
            "/internal/bridge/responses",
            json=priority_payload.model_dump_for_forwarding(),
            headers=forward_headers,
        )

        assert priority_response.status_code == 200, priority_response.text
        assert creator_response.json()["output"][0]["content"][0]["text"] == "OK"
        assert '"type":"response.completed"' in priority_response.text
        assert '"text":"OK"' in priority_response.text
        assert len(upstreams) == 2
        assert creator_session.upstream is upstreams[0]
        assert service._http_bridge_sessions[fork_key].upstream is upstreams[1]
        assert creator_session.closed is False
        assert service._http_bridge_sessions[canonical_key] is creator_session
        assert creator_session not in scheduled_sessions
        assert creator_session.request_service_tier is None
        assert service._http_bridge_sessions[fork_key].request_service_tier == "priority"
        assert creator_response_ids <= creator_session.previous_response_ids
    finally:
        service._ring_membership = original_ring


@pytest.mark.asyncio
async def test_signed_forward_preserves_generated_turn_state_provenance(
    async_client,
    app_instance,
    monkeypatch,
):
    from dataclasses import replace

    from app.modules.proxy import api as proxy_api_module
    from app.modules.proxy.http_bridge_forwarding import (
        HTTP_BRIDGE_SIGNATURE_V2_HEADER,
        HTTPBridgeForwardContext,
        build_owner_forward_headers,
    )

    target_settings = _make_app_settings(enabled=True, instance_id="instance-b")
    _install_proxy_settings(
        monkeypatch,
        app_settings=target_settings,
        dashboard_settings=_make_dashboard_settings(),
    )
    monkeypatch.setattr(proxy_api_module, "get_settings", lambda: target_settings)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_forwarded_generated",
        "http-bridge-forwarded-generated@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    upstream = _TurnStateBridgeUpstreamWebSocket("upstream_turn_state_forwarded_generated")

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    async def fail_legacy_stream(*args, **kwargs):
        del args, kwargs
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    session_id = "sid-forwarded-generated"
    turn_state = "http_turn_forwarded_generated"
    payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input=[{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
    )
    forward_context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance=target_settings.http_responses_session_bridge_instance_id,
        codex_session_affinity=True,
        downstream_turn_state=turn_state,
        downstream_turn_state_synthesized=True,
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key=session_id,
    )
    owner_headers = build_owner_forward_headers(
        headers={"x-request-id": "forwarded-generated-request"},
        payload=payload,
        context=forward_context,
    )

    response = await async_client.post(
        "/internal/bridge/responses",
        json=payload.model_dump_for_forwarding(),
        headers=owner_headers,
    )

    assert response.status_code == 200, response.text
    assert '"type":"response.completed"' in response.text
    session_key = proxy_module._HTTPBridgeSessionKey("session_header", session_id, None)
    owner_session = service._http_bridge_sessions[session_key]
    assert turn_state in owner_session.downstream_turn_state_aliases
    assert turn_state in owner_session.synthesized_downstream_turn_state_aliases

    # The origin relayed turn one and has no local record that this echoed
    # value was generated. The owner must recover provenance from its alias.
    original_stream_events = service._stream_http_bridge_session_events
    owner_provenance: list[bool] = []

    async def capture_owner_provenance(session, *, request_state, **kwargs):
        owner_provenance.append(request_state.downstream_turn_state_synthesized)
        async for event in original_stream_events(session, request_state=request_state, **kwargs):
            yield event

    monkeypatch.setattr(service, "_stream_http_bridge_session_events", capture_owner_provenance)
    echoed_headers = build_owner_forward_headers(
        headers={"x-request-id": "forwarded-generated-echo", "x-codex-turn-state": turn_state},
        payload=payload,
        context=replace(
            forward_context,
            downstream_turn_state_synthesized=False,
            original_request_unanchored=False,
        ),
    )
    echoed_response = await async_client.post(
        "/internal/bridge/responses",
        json=payload.model_dump_for_forwarding(),
        headers=echoed_headers,
    )
    assert echoed_response.status_code == 200, echoed_response.text
    assert '"type":"response.completed"' in echoed_response.text
    assert owner_provenance == [True]

    echoed_headers.pop(HTTP_BRIDGE_SIGNATURE_V2_HEADER)
    echoed_headers["x-request-id"] = "forwarded-generated-legacy-echo"
    legacy_response = await async_client.post(
        "/internal/bridge/responses",
        json=payload.model_dump_for_forwarding(),
        headers=echoed_headers,
    )
    assert legacy_response.status_code == 200, legacy_response.text
    assert owner_provenance == [True, False]


@pytest.mark.asyncio
async def test_forwarded_recovery_uses_durable_owner_and_strips_stale_affinity(
    async_client,
    app_instance,
    monkeypatch,
):
    from app.modules.proxy import api as proxy_api_module
    from app.modules.proxy.continuity import make_http_bridge_account_neutral_replay_key
    from app.modules.proxy.http_bridge_forwarding import HTTPBridgeForwardContext, build_owner_forward_headers

    target_settings = _make_app_settings(enabled=True, instance_id="instance-b")
    _install_proxy_settings(
        monkeypatch,
        app_settings=target_settings,
        dashboard_settings=_make_dashboard_settings(),
    )
    monkeypatch.setattr(proxy_api_module, "get_settings", lambda: target_settings)
    alternate_account_id = await _import_account(
        async_client,
        "acc_http_bridge_forwarded_recovery_alternate",
        "http-bridge-forwarded-recovery-alternate@example.com",
    )
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_forwarded_recovery",
        "http-bridge-forwarded-recovery@example.com",
    )
    alternate_account = await _get_account(alternate_account_id)
    account = await _get_account(account_id)
    chatgpt_account_id = cast(str, account.chatgpt_account_id)
    service = get_proxy_service_for_app(app_instance)
    recovery_kind, recovery_key = make_http_bridge_account_neutral_replay_key("forwarded-recovery")
    recovered_turn_state = "http_turn_forwarded_recovery"
    recovered_response_id = "resp_forwarded_recovery"
    durable_lookup = await service._durable_bridge.claim_live_session(
        session_key_kind=recovery_kind,
        session_key_value=recovery_key,
        api_key_id=None,
        instance_id=target_settings.http_responses_session_bridge_instance_id,
        owner_process_epoch="test-process",
        lease_ttl_seconds=60.0,
        account_id=account.id,
        model="gpt-5.1",
        service_tier=None,
        latest_turn_state=recovered_turn_state,
        latest_response_id=recovered_response_id,
        allow_takeover=True,
    )
    await service._durable_bridge.register_turn_state(
        session_id=durable_lookup.session_id,
        api_key_id=None,
        instance_id=target_settings.http_responses_session_bridge_instance_id,
        owner_epoch=durable_lookup.owner_epoch,
        turn_state=recovered_turn_state,
        lease_ttl_seconds=60.0,
    )
    await service._durable_bridge.register_previous_response_id(
        session_id=durable_lookup.session_id,
        api_key_id=None,
        instance_id=target_settings.http_responses_session_bridge_instance_id,
        owner_epoch=durable_lookup.owner_epoch,
        response_id=recovered_response_id,
        lease_ttl_seconds=60.0,
    )
    lookup_request_targets = AsyncMock(wraps=service._durable_bridge.lookup_request_targets)
    monkeypatch.setattr(service._durable_bridge, "lookup_request_targets", lookup_request_targets)

    selection_calls: list[dict[str, object]] = []

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        selection_calls.append(dict(kwargs))
        if kwargs.get("preferred_account_id") is None:
            return AccountSelection(account=alternate_account, error_message=None, error_code=None)
        assert kwargs.get("preferred_account_id") == account.id
        assert kwargs.get("preferred_account_is_continuity_owner") is True
        assert kwargs.get("fallback_on_preferred_account_unavailable") is False
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    upstream = _TurnStateBridgeUpstreamWebSocket("upstream_turn_state_forwarded_recovery")
    connect_calls: list[tuple[dict[str, str], str]] = []

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del access_token, base_url, session
        connect_calls.append((dict(headers), account_id_header))
        return upstream

    async def fail_legacy_stream(*args, **kwargs):
        del args, kwargs
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input="continue on the recovered account",
        previous_response_id=recovered_response_id,
    )
    forward_context = HTTPBridgeForwardContext(
        origin_instance="instance-a",
        target_instance=target_settings.http_responses_session_bridge_instance_id,
        codex_session_affinity=False,
        downstream_turn_state=recovered_turn_state,
        original_request_unanchored=True,
        original_affinity_kind=recovery_kind,
        original_affinity_key=recovery_key,
    )
    forward_headers = build_owner_forward_headers(
        headers={
            "session_id": "stale-session",
            "session-id": "stale-session-dash",
            "thread-id": "stale-thread",
            "x-codex-conversation-id": "stale-conversation",
            "x-codex-session-id": "stale-codex-session",
            "x-codex-turn-state": "http_turn_stale",
            "x-request-trace": "keep-me",
        },
        payload=payload,
        context=forward_context,
    )

    response = await asyncio.wait_for(
        async_client.post(
            "/internal/bridge/responses",
            json=payload.model_dump_for_forwarding(),
            headers=forward_headers,
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    assert response.status_code == 200, response.text
    assert '"type":"response.completed"' in response.text
    lookup_request_targets.assert_awaited_once_with(
        session_key_kind=recovery_kind,
        session_key_value=recovery_key,
        api_key_id=None,
        turn_state=recovered_turn_state,
        session_header=None,
        previous_response_id=recovered_response_id,
    )
    assert len(selection_calls) == 1
    assert selection_calls[0]["preferred_account_id"] == account.id
    assert selection_calls[0]["preferred_account_is_continuity_owner"] is True
    assert selection_calls[0]["fallback_on_preferred_account_unavailable"] is False
    assert len(connect_calls) == 1
    connect_headers, connected_account_id = connect_calls[0]
    assert connected_account_id == chatgpt_account_id
    normalized_connect_headers = {key.lower(): value for key, value in connect_headers.items()}
    assert normalized_connect_headers["x-request-trace"] == "keep-me"
    assert (
        not {
            "session_id",
            "session-id",
            "thread-id",
            "x-codex-conversation-id",
            "x-codex-session-id",
            "x-codex-turn-state",
        }
        & normalized_connect_headers.keys()
    )
    assert json.loads(upstream.sent_text[0])["previous_response_id"] == recovered_response_id
    recovery_session_key = proxy_module._HTTPBridgeSessionKey(recovery_kind, recovery_key, None)
    recovery_session = service._http_bridge_sessions[recovery_session_key]
    assert recovery_session.account.id == account.id
    assert recovered_turn_state in recovery_session.downstream_turn_state_aliases
    assert recovered_turn_state not in recovery_session.synthesized_downstream_turn_state_aliases


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_injects_interrupted_custom_tool_output_on_followup(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_custom_interrupt",
        "http-bridge-custom-interrupt@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _InterruptedCustomToolUpstreamWebSocket(emit_added=True)

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    interrupted_user_message = {
        "role": "user",
        "content": [
            {
                "type": "input_text",
                "text": "<turn_aborted>\nThe user interrupted the previous turn on purpose.\n</turn_aborted>",
            }
        ],
    }
    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Use the shell tool.",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "run the shell tool"}]}],
            "prompt_cache_key": "http-bridge-custom-interrupt-1",
        },
    )
    assert first.status_code == 200
    first_body = first.json()
    assert first_body["id"] == "resp_bridge_custom_1"

    service = get_proxy_service_for_app(app_instance)
    assert await service.drain_persistence_tasks(timeout_seconds=1)
    async with SessionLocal() as session:
        request_logs = list(
            (
                await session.execute(
                    select(RequestLog).where(RequestLog.account_id == account_id).order_by(RequestLog.requested_at)
                )
            ).scalars()
        )
    assert any(log.latency_first_token_ms is not None for log in request_logs)

    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Use the shell tool.",
            "previous_response_id": first_body["id"],
            "input": [interrupted_user_message],
            "prompt_cache_key": "http-bridge-custom-interrupt-1",
        },
    )
    assert second.status_code == 200
    assert second.json()["id"] == "resp_bridge_custom_2"

    assert len(fake_upstream.sent_text) == 2
    second_upstream_payload = json.loads(fake_upstream.sent_text[1])
    assert second_upstream_payload["previous_response_id"] == "resp_bridge_custom_1"
    interrupted_tool_output = (
        "Tool call was not executed because the previous turn was interrupted before tool output was available."
    )
    assert second_upstream_payload["input"][0] == {
        "type": "custom_tool_call_output",
        "call_id": "call_custom_shell",
        "output": interrupted_tool_output,
    }
    assert second_upstream_payload["input"][1] == interrupted_user_message


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_size_guard_covers_injected_interrupted_tool_outputs(
    async_client,
    monkeypatch,
    tmp_path,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    monkeypatch.setattr(proxy_module, "_UPSTREAM_RESPONSE_CREATE_MAX_BYTES", 10_000_000)
    monkeypatch.setattr(proxy_module, "_UPSTREAM_RESPONSE_CREATE_WARN_BYTES", 10_000_000)
    monkeypatch.setattr(proxy_module, "_OVERSIZED_RESPONSE_CREATE_DUMP_DIR", tmp_path)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_custom_interrupt_size",
        "http-bridge-custom-interrupt-size@example.com",
    )
    account = await _get_account(account_id)
    # Blank installation id makes the submit-time account-installation rewrite
    # a no-op, so no later serialization step would re-run the size guard;
    # the injection path itself must keep the request within the limit.
    account.codex_installation_id = ""
    fake_upstream = _InterruptedCustomToolUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    original_prepare = proxy_module.ProxyService._prepare_http_bridge_request
    followup_cap_armed = False

    def capping_prepare(self, payload, headers, **kwargs):
        nonlocal followup_cap_armed
        request_state, text_data = original_prepare(self, payload, headers, **kwargs)
        if not followup_cap_armed and '"previous_response_id":"resp_bridge_custom_1"' in text_data:
            # The anchored follow-up fits the limit as sent by the client;
            # prepending synthetic interrupted outputs pushes it over.
            followup_cap_armed = True
            proxy_module._UPSTREAM_RESPONSE_CREATE_MAX_BYTES = len(text_data.encode("utf-8")) + 100
        return request_state, text_data

    monkeypatch.setattr(proxy_module.ProxyService, "_prepare_http_bridge_request", capping_prepare)

    interrupted_user_message = {
        "role": "user",
        "content": [
            {
                "type": "input_text",
                "text": "<turn_aborted>\nThe user interrupted the previous turn on purpose.\n</turn_aborted>",
            }
        ],
    }
    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Use the shell tool.",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "run the shell tool"}]}],
            "prompt_cache_key": "http-bridge-custom-interrupt-size-1",
        },
    )
    assert first.status_code == 200
    assert first.json()["id"] == "resp_bridge_custom_1"

    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Use the shell tool.",
            "previous_response_id": "resp_bridge_custom_1",
            "input": [interrupted_user_message],
            "prompt_cache_key": "http-bridge-custom-interrupt-size-1",
        },
    )

    assert followup_cap_armed is True
    assert second.status_code == 400
    error = second.json()["error"]
    assert error["code"] == "payload_too_large"
    assert error["type"] == "invalid_request_error"
    # The over-limit injected request must never be forwarded upstream.
    assert len(fake_upstream.sent_text) == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_injected_interrupted_outputs_update_stored_input_context(
    async_client,
    monkeypatch,
    app_instance,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_custom_interrupt_ctx",
        "http-bridge-custom-interrupt-ctx@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _InterruptedCustomToolUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    interrupted_user_message = {
        "role": "user",
        "content": [
            {
                "type": "input_text",
                "text": "<turn_aborted>\nThe user interrupted the previous turn on purpose.\n</turn_aborted>",
            }
        ],
    }
    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Use the shell tool.",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "run the shell tool"}]}],
            "prompt_cache_key": "http-bridge-custom-interrupt-ctx-1",
        },
    )
    assert first.status_code == 200
    assert first.json()["id"] == "resp_bridge_custom_1"

    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Use the shell tool.",
            "previous_response_id": "resp_bridge_custom_1",
            "input": [interrupted_user_message],
            "prompt_cache_key": "http-bridge-custom-interrupt-ctx-1",
        },
    )
    assert second.status_code == 200
    assert second.json()["id"] == "resp_bridge_custom_2"

    assert len(fake_upstream.sent_text) == 2
    second_upstream_input = json.loads(fake_upstream.sent_text[1])["input"]
    assert len(second_upstream_input) == 2
    assert second_upstream_input[0]["type"] == "custom_tool_call_output"
    assert second_upstream_input[1]["role"] == "user"

    service = get_proxy_service_for_app(app_instance)
    session = None
    for _ in range(100):
        session = next(
            (
                candidate
                for candidate in service._http_bridge_sessions.values()
                if candidate.last_completed_response_id == "resp_bridge_custom_2"
            ),
            None,
        )
        if session is not None:
            break
        await asyncio.sleep(0.01)
    assert session is not None
    # The stored context for the completed response must describe the
    # upstream-shaped input (synthetic output + follow-up message), not the
    # client-only input, so later full-resend/anchor comparisons on this
    # bridge session match what upstream actually stored.
    assert session.last_completed_input_count == len(second_upstream_input) == 2
    assert session.last_completed_input_prefix_fingerprint == proxy_module._fingerprint_input_items(
        second_upstream_input
    )


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_trims_replayed_apply_patch_previous_response_prefix(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_apply_patch_trim",
        "http-bridge-apply-patch-trim@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Apply the patch.",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "apply the patch"}]}],
            "prompt_cache_key": "http-bridge-apply-patch-trim-1",
        },
    )
    assert first.status_code == 200
    first_body = first.json()
    assert first_body["id"] == "resp_bridge_1"

    replayed_apply_patch_call = {
        "id": "apc_replay",
        "type": "apply_patch_call",
        "status": "completed",
        "call_id": "call_patch_1",
    }
    replayed_apply_patch_output = {
        "type": "apply_patch_call_output",
        "call_id": "call_patch_1",
        "status": "completed",
        "output": "patched",
    }
    next_user_message = {"role": "user", "content": [{"type": "input_text", "text": "now run the tests"}]}
    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Apply the patch.",
            "previous_response_id": first_body["id"],
            "input": [replayed_apply_patch_call, replayed_apply_patch_output, next_user_message],
            "prompt_cache_key": "http-bridge-apply-patch-trim-1",
        },
    )
    assert second.status_code == 200
    assert second.json()["id"] == "resp_bridge_2"

    assert len(fake_upstream.sent_text) == 2
    second_upstream_payload = json.loads(fake_upstream.sent_text[1])
    assert second_upstream_payload["previous_response_id"] == "resp_bridge_1"
    # The replayed apply_patch_call prefix is already covered by the
    # previous_response_id anchor and must be trimmed like the WebSocket
    # route trims it; the output item and the new user turn are forwarded.
    assert second_upstream_payload["input"] == [replayed_apply_patch_output, next_user_message]


@pytest.mark.parametrize(
    "scenario",
    [
        "output-only",
        "matching-pair",
        "mismatched-pair",
        "incomplete-pair",
        "server-owned-pair",
        "anchored-full-prefix",
        "misordered-search-outputs-across-prefix",
        "session-injected-anchor",
        "durable-injected-anchor",
    ],
)
@pytest.mark.asyncio
async def test_v1_responses_http_bridge_trims_replayed_tool_search_previous_response_prefix(
    async_client,
    app_instance,
    monkeypatch,
    scenario,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    injected_anchor = scenario in {"session-injected-anchor", "durable-injected-anchor"}
    route = "/backend-api/codex/responses" if injected_anchor else "/v1/responses"
    headers = {"x-codex-session-id": f"tool-search-{scenario}"} if injected_anchor else {}
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_tool_search_trim",
        "http-bridge-tool-search-trim@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    replacement_upstream = _FakeBridgeUpstreamWebSocket("resp_search_retry")
    initial_send = fake_upstream.send_text

    async def close_on_injected_anchor(text: str) -> None:
        if json.loads(text).get("previous_response_id") is None:
            await initial_send(text)
            return
        fake_upstream.sent_text.append(text)
        await fake_upstream._messages.put(_FakeUpstreamMessage("close", close_code=1000))

    if injected_anchor:
        monkeypatch.setattr(fake_upstream, "send_text", close_on_injected_anchor)

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return replacement_upstream if injected_anchor and len(fake_upstream.sent_text) == 2 else fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    original_user_message = {"role": "user", "content": [{"type": "input_text", "text": "find context"}]}
    call_execution = "server" if scenario == "server-owned-pair" else "client"
    replayed_tool_search_call = {
        "id": "tsc_replay",
        "type": "tool_search_call",
        "status": "in_progress" if scenario == "incomplete-pair" else "completed",
        "call_id": "call_search_1",
        "execution": call_execution,
        "arguments": {"query": "find context"},
    }
    replayed_tool_search_output = {
        "id": "tso_replay",
        "type": "tool_search_output",
        "call_id": "call_search_2" if scenario == "mismatched-pair" else "call_search_1",
        "tools": [],
        "status": "completed",
        "execution": call_execution,
    }
    next_user_message = {"role": "user", "content": [{"type": "input_text", "text": "continue"}]}
    prior_assistant_message = {
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "context found"}],
    }
    first_input = [original_user_message]
    if scenario == "anchored-full-prefix" or injected_anchor:
        first_input.extend([replayed_tool_search_call, replayed_tool_search_output])
    if scenario == "output-only":
        second_input = [replayed_tool_search_output, next_user_message]
    elif injected_anchor:
        second_input = [*first_input, prior_assistant_message, next_user_message]
    elif scenario == "anchored-full-prefix":
        second_input = [*first_input, next_user_message]
    elif scenario == "misordered-search-outputs-across-prefix":
        function_call = {
            "type": "function_call",
            "id": "fc_replay",
            "status": "completed",
            "call_id": "call_function",
            "name": "lookup",
            "arguments": "{}",
        }
        function_output = {"type": "function_call_output", "call_id": "call_function", "output": "OK"}
        second_input = [
            function_call,
            replayed_tool_search_call,
            function_output,
            {**replayed_tool_search_call, "id": "tsc_second", "call_id": "call_search_2"},
            {**replayed_tool_search_output, "id": "tso_second", "call_id": "call_search_2"},
            replayed_tool_search_output,
            next_user_message,
        ]
    else:
        second_input = [replayed_tool_search_call, replayed_tool_search_output, next_user_message]

    async def send_turn(input_items, *, previous_response_id=None):
        payload = {
            "model": "gpt-5.1",
            "instructions": "Search the tools.",
            "input": input_items,
            "prompt_cache_key": "http-bridge-tool-search-trim-1",
            "stream": injected_anchor,
        }
        if previous_response_id is not None:
            payload["previous_response_id"] = previous_response_id
        if injected_anchor:
            events = await _collect_sse_events(async_client, route, json_body=payload, headers=headers)
            assert events[-1]["type"] == "response.completed"
            return events[-1]["response"]["id"]
        response = await async_client.post(route, json=payload, headers=headers)
        assert response.status_code == 200
        return response.json()["id"]

    first_response_id = await send_turn(first_input)
    assert first_response_id == "resp_bridge_1"
    saved_retry_bodies: list[str] = []
    if injected_anchor:
        service = get_proxy_service_for_app(app_instance)
        async with service._http_bridge_lock:
            first_session = next(iter(service._http_bridge_sessions.values()))
            if scenario == "durable-injected-anchor":
                service._http_bridge_sessions.pop(first_session.key)
        if scenario == "durable-injected-anchor":
            await service._close_http_bridge_session(first_session)
            # Force the durable reattach branch rather than the separate path
            # that dispatches a sealed full resend without an anchor.
            monkeypatch.setattr(http_bridge_streaming_module, "_verify_durable_full_resend", lambda *_: None)

        submit = service._submit_http_bridge_request

        async def capture_retry_body(session, *, request_state, **kwargs):
            assert (session is first_session) == (scenario == "session-injected-anchor")
            assert request_state.proxy_injected_previous_response_id
            assert request_state.fresh_upstream_request_is_retry_safe, f"scenario={scenario}"
            assert request_state.fresh_upstream_request_text is not None
            saved_retry_bodies.append(request_state.fresh_upstream_request_text)
            await submit(session, request_state=request_state, **kwargs)

        monkeypatch.setattr(service, "_submit_http_bridge_request", capture_retry_body)

    second_response_id = await send_turn(
        second_input, previous_response_id=None if injected_anchor else first_response_id
    )
    assert second_response_id == ("resp_search_retry_1" if injected_anchor else "resp_bridge_2")

    assert len(fake_upstream.sent_text) == 2
    second_upstream_payload = json.loads(fake_upstream.sent_text[1])
    assert second_upstream_payload["previous_response_id"] == "resp_bridge_1"
    sanitized_call = {key: value for key, value in replayed_tool_search_call.items() if key != "id"}
    sanitized_output = {key: value for key, value in replayed_tool_search_output.items() if key != "id"}
    if injected_anchor:
        expected_input = [prior_assistant_message, next_user_message]
    elif scenario == "anchored-full-prefix":
        expected_input = [next_user_message]
    elif scenario in {"output-only", "matching-pair"}:
        expected_input = [sanitized_output, next_user_message]
    elif scenario == "misordered-search-outputs-across-prefix":
        expected_input = [
            second_input[0],
            sanitized_call,
            second_input[2],
            {**sanitized_call, "call_id": "call_search_2"},
            {**sanitized_output, "call_id": "call_search_2"},
            sanitized_output,
            next_user_message,
        ]
    else:
        expected_input = [sanitized_call, sanitized_output, next_user_message]
    assert second_upstream_payload["input"] == expected_input
    assert replayed_tool_search_call["id"] == "tsc_replay"
    if injected_anchor:
        assert len(saved_retry_bodies) == 1
        assert len(replacement_upstream.sent_text) == 1
        retry_body = json.loads(replacement_upstream.sent_text[0])
        assert retry_body["input"] == json.loads(saved_retry_bodies[0])["input"]
        assert retry_body.get("previous_response_id") is None
        assert retry_body["input"] == [
            original_user_message,
            sanitized_call,
            sanitized_output,
            prior_assistant_message,
            next_user_message,
        ]
        followup = {"role": "user", "content": [{"type": "input_text", "text": "continue again"}]}
        monkeypatch.setattr(service, "_submit_http_bridge_request", submit)
        third_response_id = await send_turn([*second_input, followup])
        assert third_response_id == "resp_search_retry_2"
        assert len(replacement_upstream.sent_text) == 2
        third_upstream_payload = json.loads(replacement_upstream.sent_text[-1])
        assert third_upstream_payload["previous_response_id"] == second_response_id
        assert third_upstream_payload["input"] == [followup]


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_lite_request_omits_synthesized_tools(
    async_client,
    monkeypatch,
):
    # Regression for issue #1184: Responses-Lite clients omit top-level
    # ``tools`` entirely (the bundle rides in the ``additional_tools`` input
    # item). The HTTP-bridge body must not synthesize ``"tools": []`` from the
    # model default; gpt-5.6 reserved model tools reject any explicit
    # ``tools`` param that cannot match the reserved schema.
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_backend_http_bridge_lite_no_tools",
        "backend-http-bridge-lite-no-tools@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
            preferred_account_id,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    payload = {
        "model": "gpt-5.6",
        "instructions": "",
        "input": [
            {
                "type": "additional_tools",
                "role": "developer",
                "tools": [{"type": "custom", "name": "shell"}],
            },
            {"type": "message", "role": "developer", "content": "use repository tools"},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ],
        "reasoning": {
            "context": "last_turn",
            "effort": "high",
            "summary": "auto",
            "vendor_hint": 7,
        },
        "stream": True,
    }
    events = await _collect_sse_events(async_client, "/backend-api/codex/responses", json_body=payload)

    _assert_created_text_delta_completed(events)
    assert len(fake_upstream.sent_text) == 1
    bridge_body = json.loads(fake_upstream.sent_text[0])
    assert "tools" not in bridge_body
    # The Lite input prefix must survive and keep signaling Responses Lite.
    assert bridge_body["input"] == payload["input"]
    client_metadata = bridge_body["client_metadata"]
    assert client_metadata["ws_request_header_x_openai_internal_codex_responses_lite"] == "true"
    assert bridge_body["reasoning"] == {
        "context": "all_turns",
        "effort": "high",
        "summary": "auto",
        "vendor_hint": 7,
    }


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_reuses_upstream_websocket_and_preserves_previous_response_id(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_backend_http_bridge_reuse",
        "backend-http-bridge-reuse@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    connect_calls: list[tuple[str | None, str | None]] = []

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_calls.append((account_id, account_id_header))
        return fake_upstream

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    payload = {
        "model": "gpt-5.1",
        "instructions": "Return exactly OK.",
        "input": "hello",
        "prompt_cache_key": "backend-http-bridge-thread-1",
        "stream": True,
    }
    first_events = await _collect_sse_events(async_client, "/backend-api/codex/responses", json_body=payload)
    first_response = first_events[-1]["response"]

    second_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={**payload, "previous_response_id": first_response["id"]},
    )
    second_response = second_events[-1]["response"]

    _assert_created_text_delta_completed(first_events)
    _assert_created_text_delta_completed(second_events)
    assert first_response["id"] == "resp_bridge_1"
    assert second_response["id"] == "resp_bridge_2"
    assert connect_calls == [(account_id, account.chatgpt_account_id)]
    assert len(fake_upstream.sent_text) == 2
    assert json.loads(fake_upstream.sent_text[1])["previous_response_id"] == "resp_bridge_1"


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_prefers_codex_session_header_over_prompt_cache_key(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_backend_http_bridge_session_header",
        "backend-http-bridge-session-header@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    connect_calls: list[tuple[str | None, proxy_module.StickySessionKind | None]] = []

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        connect_calls.append((sticky_key, sticky_kind))
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    headers = {"session_id": "backend-http-session-1"}
    first_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "backend-http-prompt-a",
            "stream": True,
        },
        headers=headers,
    )
    first_response = first_events[-1]["response"]

    second_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello-again",
            "prompt_cache_key": "backend-http-prompt-b",
            "previous_response_id": first_response["id"],
            "stream": True,
        },
        headers=headers,
    )

    _assert_created_text_delta_completed(first_events)
    _assert_created_text_delta_completed(second_events)
    assert len(connect_calls) == 1
    assert connect_calls[0] == (
        _codex_session_selection_key("backend-http-session-1"),
        proxy_module.StickySessionKind.CODEX_SESSION,
    )
    assert len(fake_upstream.sent_text) == 2
    assert json.loads(fake_upstream.sent_text[1])["prompt_cache_key"] == "backend-http-prompt-b"


@pytest.mark.asyncio
async def test_backend_responses_goal_restart_bypasses_live_bridge_and_retires_unavailable_legacy_owner(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(
        async_client,
        "acc_backend_bridge_goal_restart_owner",
        "backend-bridge-goal-restart-owner@example.com",
    )
    replacement_id = await _import_account(
        async_client,
        "acc_backend_bridge_goal_restart_replacement",
        "backend-bridge-goal-restart-replacement@example.com",
    )
    owner = await _get_account(owner_id)
    replacement = await _get_account(replacement_id)
    owner_chatgpt_account_id = cast(str, owner.chatgpt_account_id)
    replacement_chatgpt_account_id = cast(str, replacement.chatgpt_account_id)
    raw_session = "backend-bridge-goal-restart-session"
    selection_key = _codex_session_selection_key(raw_session)
    async with SessionLocal() as session:
        await StickySessionsRepository(session).upsert(
            raw_session,
            owner.id,
            kind=proxy_module.StickySessionKind.CODEX_SESSION,
        )

    owner_send_started = asyncio.Event()
    owner_send_release = asyncio.Event()

    class _BlockingOwnerUpstream(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            if not self.sent_text:
                owner_send_started.set()
                await owner_send_release.wait()
            await super().send_text(text)

    owner_upstream = _BlockingOwnerUpstream("resp_bridge_goal_owner")
    replacement_upstream = _FakeBridgeUpstreamWebSocket("resp_bridge_goal_replacement")
    connected_account_ids: list[str] = []

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connected_account_ids.append(account_id_header)
        if account_id_header == owner_chatgpt_account_id:
            return owner_upstream
        assert account_id_header == replacement_chatgpt_account_id
        return replacement_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    headers = {"session_id": raw_session}
    first_response_task = asyncio.create_task(
        _collect_sse_events(
            async_client,
            "/backend-api/codex/responses",
            headers=headers,
            json_body={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "prime the live bridge",
                "stream": True,
            },
        )
    )
    await _wait_for_event(owner_send_started)

    service = get_proxy_service_for_app(app_instance)
    bridge_key = proxy_module._HTTPBridgeSessionKey("session_header", raw_session, None)
    async with service._http_bridge_lock:
        old_bridge = service._http_bridge_sessions[bridge_key]
    assert old_bridge.account.id == owner.id
    # Change only the persisted account row. The live bridge deliberately
    # retains its earlier detached ACTIVE Account object, reproducing the
    # reuse path that used to bypass authoritative restart selection.
    async with SessionLocal() as session:
        await session.execute(update(Account).where(Account.id == owner.id).values(status=AccountStatus.QUOTA_EXCEEDED))
        await session.commit()

    try:
        restart_events = await _collect_sse_events(
            async_client,
            "/backend-api/codex/responses",
            headers=headers,
            json_body={
                "model": "gpt-5.1",
                "instructions": "Continue the existing task.",
                "input": [
                    {
                        "role": "developer",
                        "content": (
                            '<codex_internal_context source="goal">\nContinue working toward the active thread goal.'
                        ),
                    },
                    {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
                ],
                "stream": True,
            },
        )
        async with service._http_bridge_lock:
            replacement_bridge = service._http_bridge_sessions[bridge_key]
        assert replacement_bridge is not old_bridge
        assert replacement_bridge.account.id == replacement.id
        assert replacement_bridge.key == bridge_key
        assert old_bridge.upstream_control.retire_after_drain is True
    finally:
        owner_send_release.set()
        first_events = await asyncio.wait_for(first_response_task, timeout=_TEST_SYNC_TIMEOUT_SECONDS)

    assert first_events[-1]["response"]["id"] == "resp_bridge_goal_owner_1"
    assert restart_events[-1]["response"]["id"] == "resp_bridge_goal_replacement_1"
    assert connected_account_ids == [owner_chatgpt_account_id, replacement_chatgpt_account_id]
    assert len(owner_upstream.sent_text) == 1
    assert len(replacement_upstream.sent_text) == 1
    assert old_bridge.closed is True

    follow_up_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        headers=headers,
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "continue on the replacement bridge",
            "stream": True,
        },
    )
    assert follow_up_events[-1]["response"]["id"] == "resp_bridge_goal_replacement_2"
    assert len(owner_upstream.sent_text) == 1
    assert len(replacement_upstream.sent_text) == 2

    async with SessionLocal() as session:
        rows = {
            row.key: row
            for row in (
                await session.execute(
                    select(StickySession).where(
                        StickySession.key.in_((raw_session, selection_key)),
                        StickySession.kind == proxy_module.StickySessionKind.CODEX_SESSION,
                    )
                )
            ).scalars()
        }
    assert rows[raw_session].account_id == owner.id
    assert rows[raw_session].continuity_abandoned_at is None
    assert rows[raw_session].continuity_abandonment_scope == "session_header"
    assert rows[selection_key].account_id == replacement.id
    assert rows[selection_key].continuity_abandoned_at is None


@pytest.mark.asyncio
async def test_backend_responses_goal_restart_keeps_authority_for_same_request_reconnect(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(
        async_client,
        "acc_backend_bridge_reconnect_restart_owner",
        "backend-bridge-reconnect-restart-owner@example.com",
    )
    replacement_id = await _import_account(
        async_client,
        "acc_backend_bridge_reconnect_restart_replacement",
        "backend-bridge-reconnect-restart-replacement@example.com",
    )
    owner = await _get_account(owner_id)
    replacement = await _get_account(replacement_id)
    owner_chatgpt_account_id = cast(str, owner.chatgpt_account_id)
    replacement_chatgpt_account_id = cast(str, replacement.chatgpt_account_id)
    raw_session = "backend-bridge-reconnect-restart-session"
    selection_key = _codex_session_selection_key(raw_session)
    async with SessionLocal() as session:
        await StickySessionsRepository(session).upsert(
            raw_session,
            owner.id,
            kind=proxy_module.StickySessionKind.CODEX_SESSION,
        )

    class _OwnerBecomesUnavailableBeforeResponse(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            self.sent_text.append(text)
            async with SessionLocal() as session:
                await session.execute(
                    update(Account).where(Account.id == owner.id).values(status=AccountStatus.QUOTA_EXCEEDED)
                )
                await session.commit()
            await self._messages.put(_FakeUpstreamMessage("close", close_code=1000))

    owner_upstream = _OwnerBecomesUnavailableBeforeResponse("resp_bridge_reconnect_restart_owner")
    replacement_upstream = _FakeBridgeUpstreamWebSocket("resp_bridge_reconnect_restart_replacement")
    connected_account_ids: list[str] = []

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connected_account_ids.append(account_id_header)
        if account_id_header == owner_chatgpt_account_id:
            return owner_upstream
        assert account_id_header == replacement_chatgpt_account_id
        return replacement_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    restart_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        headers={"session_id": raw_session},
        json_body={
            "model": "gpt-5.1",
            "instructions": "Continue the existing task.",
            "input": [
                {
                    "role": "developer",
                    "content": (
                        '<codex_internal_context source="goal">\nContinue working toward the active thread goal.'
                    ),
                },
                {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
            ],
            "stream": True,
        },
    )

    assert restart_events[-1]["response"]["id"] == "resp_bridge_reconnect_restart_replacement_1"
    assert connected_account_ids == [owner_chatgpt_account_id, replacement_chatgpt_account_id]
    assert len(owner_upstream.sent_text) == 1
    assert len(replacement_upstream.sent_text) == 1
    async with SessionLocal() as session:
        rows = {
            row.key: row
            for row in (
                await session.execute(
                    select(StickySession).where(
                        StickySession.key.in_((raw_session, selection_key)),
                        StickySession.kind == proxy_module.StickySessionKind.CODEX_SESSION,
                    )
                )
            ).scalars()
        }
    assert rows[raw_session].account_id == owner.id
    assert rows[raw_session].continuity_abandoned_at is None
    assert rows[raw_session].continuity_abandonment_scope == "session_header"
    assert rows[selection_key].account_id == replacement.id


@pytest.mark.asyncio
async def test_backend_responses_goal_restart_authority_does_not_leak_to_reused_bridge(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(
        async_client,
        "acc_backend_bridge_one_shot_restart_owner",
        "backend-bridge-one-shot-restart-owner@example.com",
    )
    replacement_id = await _import_account(
        async_client,
        "acc_backend_bridge_one_shot_restart_replacement",
        "backend-bridge-one-shot-restart-replacement@example.com",
    )
    owner = await _get_account(owner_id)
    replacement = await _get_account(replacement_id)
    owner_chatgpt_account_id = cast(str, owner.chatgpt_account_id)
    replacement_chatgpt_account_id = cast(str, replacement.chatgpt_account_id)
    raw_session = "backend-bridge-one-shot-restart-session"
    async with SessionLocal() as session:
        await StickySessionsRepository(session).upsert(
            raw_session,
            owner.id,
            kind=proxy_module.StickySessionKind.CODEX_SESSION,
        )

    owner_upstream = _CompleteThenPrecreatedCloseUpstreamWebSocket("resp_bridge_one_shot_owner")
    replacement_upstream = _FakeBridgeUpstreamWebSocket("resp_bridge_one_shot_replacement")
    connected_account_ids: list[str] = []

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connected_account_ids.append(account_id_header)
        if account_id_header == owner_chatgpt_account_id:
            return owner_upstream
        assert account_id_header == replacement_chatgpt_account_id
        return replacement_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    headers = {"session_id": raw_session}
    restart_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        headers=headers,
        json_body={
            "model": "gpt-5.1",
            "instructions": "Continue the existing task.",
            "input": [
                {
                    "role": "developer",
                    "content": (
                        '<codex_internal_context source="goal">\nContinue working toward the active thread goal.'
                    ),
                },
                {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
            ],
            "stream": True,
        },
    )
    assert restart_events[-1]["response"]["id"] == "resp_bridge_one_shot_owner_1"

    service = get_proxy_service_for_app(app_instance)
    bridge_key = proxy_module._HTTPBridgeSessionKey("session_header", raw_session, None)
    async with service._http_bridge_lock:
        bridge = service._http_bridge_sessions[bridge_key]
    assert bridge.affinity.abandon_unavailable_legacy_owner is False

    async with SessionLocal() as session:
        await session.execute(update(Account).where(Account.id == owner.id).values(status=AccountStatus.QUOTA_EXCEEDED))
        await session.commit()

    ordinary_response = await asyncio.wait_for(
        async_client.post(
            "/backend-api/codex/responses",
            headers=headers,
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "ordinary follow-up without restart authority",
                "stream": True,
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    assert ordinary_response.status_code == 503
    assert ordinary_response.json()["error"]["code"] == "hard_affinity_saturated"
    assert connected_account_ids == [owner_chatgpt_account_id]
    assert len(owner_upstream.sent_text) == 2
    assert replacement_upstream.sent_text == []
    async with SessionLocal() as session:
        raw_mapping = await StickySessionsRepository(session).get_account_id_and_abandonment(
            raw_session,
            kind=proxy_module.StickySessionKind.CODEX_SESSION,
        )
    assert raw_mapping.account_id == owner.id
    assert raw_mapping.continuity_abandoned is False


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_file_owner_overrides_soft_locality(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_backend_http_bridge_file_owner",
        "backend-http-bridge-file-owner@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(async_client._transport.app)
    await service._pin_file_account("file_bridge_owner", account.id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    selection_calls: list[dict[str, object]] = []

    async def fake_select_account(**kwargs: object) -> AccountSelection:
        selection_calls.append(dict(kwargs))
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(service._load_balancer, "select_account", fake_select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        headers={"session_id": "bridge-soft-session"},
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Read the file."},
                        {"type": "input_file", "file_id": "file_bridge_owner"},
                    ],
                }
            ],
            "prompt_cache_key": "bridge-soft-cache",
            "stream": True,
        },
    )

    _assert_created_text_delta_completed(events)
    assert len(selection_calls) == 1
    assert selection_calls[0]["account_ids"] is None
    assert selection_calls[0]["required_account_id"] == account.id
    assert selection_calls[0]["sticky_key"] is None
    assert len(fake_upstream.sent_text) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second_model", "expected_connection_count"),
    [
        pytest.param("gpt-5.1", 1, id="same-model-reuse"),
        pytest.param("gpt-5.4", 2, id="model-transition-fork"),
    ],
)
async def test_backend_responses_http_emits_turn_state_header_and_reuses_when_compatible(
    async_client,
    monkeypatch,
    second_model: str,
    expected_connection_count: int,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_backend_http_bridge_turn_state",
        "backend-http-bridge-turn-state@example.com",
    )
    account = await _get_account(account_id)
    available_upstreams = deque(_FakeBridgeUpstreamWebSocket() for _ in range(3))
    connected_upstreams: list[_FakeBridgeUpstreamWebSocket] = []
    connect_calls: list[tuple[str | None, proxy_module.StickySessionKind | None]] = []

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        connect_calls.append((sticky_key, sticky_kind))
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        upstream = available_upstreams.popleft()
        connected_upstreams.append(upstream)
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first_events, first_headers = await _collect_sse_events_with_headers(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "backend-http-turn-state-a",
            "stream": True,
        },
    )
    turn_state = first_headers["x-codex-turn-state"]
    first_response = first_events[-1]["response"]

    second_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": second_model,
            "instructions": "Return exactly OK.",
            "input": "hello-again",
            "prompt_cache_key": "backend-http-turn-state-b",
            "previous_response_id": first_response["id"],
            "stream": True,
        },
        headers={"x-codex-turn-state": turn_state},
    )
    third_events: list[dict] | None = None
    if second_model != "gpt-5.1":
        third_events = await _collect_sse_events(
            async_client,
            "/backend-api/codex/responses",
            json_body={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "hello-on-original-model",
                "prompt_cache_key": "backend-http-turn-state-c",
                "stream": True,
            },
            headers={"x-codex-turn-state": turn_state},
        )

    _assert_created_text_delta_completed(first_events)
    _assert_created_text_delta_completed(second_events)
    if third_events is not None:
        _assert_created_text_delta_completed(third_events)
    assert turn_state.startswith("http_turn_")
    assert connect_calls[0] == ("backend-http-turn-state-a", proxy_module.StickySessionKind.PROMPT_CACHE)
    assert len(connect_calls) == expected_connection_count
    expected_request_counts = [2] if expected_connection_count == 1 else [2, 1]
    assert [len(upstream.sent_text) for upstream in connected_upstreams] == expected_request_counts
    assert connected_upstreams[0].closed is False


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_reuses_session_across_model_change_for_previous_response_id(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_model_change",
        "http-bridge-model-change@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    connect_calls: list[tuple[str | None, str | None]] = []

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_calls.append((account_id, account_id_header))
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "http-bridge-model-thread",
        },
    )
    assert first.status_code == 200
    first_body = first.json()

    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.4",
            "instructions": "Return exactly OK.",
            "input": "hello again",
            "prompt_cache_key": "http-bridge-model-thread",
            "previous_response_id": first_body["id"],
        },
    )
    assert second.status_code == 200

    assert connect_calls == [(account_id, account.chatgpt_account_id)]
    assert len(fake_upstream.sent_text) == 2
    second_payload = json.loads(fake_upstream.sent_text[1])
    assert second_payload["model"] == "gpt-5.4"
    assert second_payload["previous_response_id"] == first_body["id"]


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_recovers_previous_response_id_across_key_drift(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_live_session_required",
        "http-bridge-live-session-required@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "http-bridge-live-session-a",
        },
    )
    assert first.status_code == 200
    first_body = first.json()

    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello-again",
            "prompt_cache_key": "http-bridge-live-session-b",
            "previous_response_id": first_body["id"],
        },
    )

    assert second.status_code == 200
    assert second.json()["output"][0]["content"][0]["text"] == "OK"
    assert connect_count == 1


@pytest.mark.asyncio
async def test_v1_responses_http_emits_turn_state_header_and_reuses_when_replayed(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_v1_http_bridge_turn_state",
        "v1-http-bridge-turn-state@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    connect_calls: list[tuple[str | None, proxy_module.StickySessionKind | None]] = []

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        connect_calls.append((sticky_key, sticky_kind))
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "v1-http-turn-state-a",
        },
    )
    assert first.status_code == 200
    turn_state = first.headers["x-codex-turn-state"]
    first_body = first.json()

    second = await async_client.post(
        "/v1/responses",
        headers={"x-codex-turn-state": turn_state},
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello-again",
            "prompt_cache_key": "v1-http-turn-state-b",
            "previous_response_id": first_body["id"],
        },
    )
    assert second.status_code == 200

    assert turn_state.startswith("http_turn_")
    assert connect_calls == [("v1-http-turn-state-a", proxy_module.StickySessionKind.PROMPT_CACHE)]


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_streaming_path_uses_persistent_upstream_websocket(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(async_client, "acc_http_bridge_sse", "http-bridge-sse@example.com")
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return fake_upstream

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    payload = {
        "model": "gpt-5.1",
        "instructions": "Return exactly OK.",
        "input": "hello",
        "prompt_cache_key": "http-bridge-sse-thread-1",
        "stream": True,
    }
    async with async_client.stream("POST", "/v1/responses", json=payload) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line.startswith("data: ")]

    events = [json.loads(line[6:]) for line in lines if line[6:] != "[DONE]"]
    _assert_created_text_delta_completed(events)
    assert connect_count == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_kill_switch_falls_back_to_legacy_path(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=False)
    await _import_account(async_client, "acc_http_bridge_fallback", "http-bridge-fallback@example.com")
    seen = {"legacy": 0}

    async def fake_legacy_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        **_kw,
    ):
        del headers, access_token, account_id, base_url, raise_for_status, _kw
        seen["legacy"] += 1
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_legacy",'
            '"object":"response","status":"completed",'
            '"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2,"input_tokens_details":{"cached_tokens":0},'
            '"output_tokens_details":{"reasoning_tokens":0}}}}\n\n'
        )

    async def fail_connect(*args, **kwargs):
        raise AssertionError("bridge websocket path must not be used when the kill switch disables it")

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_legacy_stream)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fail_connect)

    response = await async_client.post("/v1/responses", json={"model": "gpt-5.1", "input": "hi"})
    assert response.status_code == 200
    assert response.json()["id"] == "resp_legacy"
    assert "x-codex-turn-state" not in response.headers
    assert seen["legacy"] == 1


@pytest.mark.asyncio
async def test_v1_responses_always_http_policy_bypasses_enabled_bridge(async_client, monkeypatch):
    app_settings = _make_app_settings(enabled=True)
    dashboard_settings = _make_dashboard_settings()
    dashboard_settings.http_downstream_transport_policy = "always_http"
    _install_proxy_settings(
        monkeypatch,
        app_settings=app_settings,
        dashboard_settings=dashboard_settings,
    )
    await _import_account(async_client, "acc_http_policy_fallback", "http-policy-fallback@example.com")
    seen = {"http": 0}

    async def fake_http_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        **kwargs,
    ):
        del payload, headers, access_token, account_id, base_url, raise_for_status
        assert kwargs["upstream_stream_transport_override"] == "http"
        seen["http"] += 1
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_policy_http",'
            '"object":"response","status":"completed",'
            '"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2,'
            '"input_tokens_details":{"cached_tokens":0},"output_tokens_details":{"reasoning_tokens":0}}}}\n\n'
        )

    async def fail_connect(*args, **kwargs):
        raise AssertionError("always_http must bypass the enabled websocket bridge")

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_http_stream)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fail_connect)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "input": "hi",
            "prompt_cache_key": "sticky-but-always-http",
        },
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_policy_http"
    assert "x-codex-turn-state" not in response.headers
    assert seen["http"] == 1


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_kill_switch_falls_back_to_legacy_path(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=False)
    await _import_account(async_client, "acc_backend_http_bridge_fallback", "backend-http-bridge-fallback@example.com")
    seen = {"legacy": 0}

    async def fake_legacy_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        **_kw,
    ):
        del payload, headers, access_token, account_id, base_url, raise_for_status, _kw
        seen["legacy"] += 1
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_backend_legacy",'
            '"object":"response","status":"completed",'
            '"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2,'
            '"input_tokens_details":{"cached_tokens":0},"output_tokens_details":{"reasoning_tokens":0}}}}\n\n'
        )

    async def fail_connect(*args, **kwargs):
        raise AssertionError("bridge websocket path must not be used when the kill switch disables it")

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_legacy_stream)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fail_connect)

    events, response_headers = await _collect_sse_events_with_headers(
        async_client,
        "/backend-api/codex/responses",
        json_body={"model": "gpt-5.1", "instructions": "hi", "input": "hello", "stream": True},
    )

    assert [event["type"] for event in events] == ["response.completed"]
    assert events[0]["response"]["id"] == "resp_backend_legacy"
    assert "x-codex-turn-state" not in response_headers
    assert seen["legacy"] == 1


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_startup_error_omits_turn_state_header(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)

    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "stream": True,
        },
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "no_accounts"
    assert "x-codex-turn-state" not in response.headers


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_pool_usage_exhaustion_returns_429(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)

    async def fake_select_account_with_budget(*_args, **_kwargs):
        return proxy_module.AccountSelection(
            account=None,
            error_message="Usage limit reached",
            error_code="usage_limit_reached",
        )

    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_account_with_budget",
        fake_select_account_with_budget,
    )

    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "stream": True,
        },
    )

    assert response.status_code == 429
    assert response.json()["error"]["type"] == "usage_limit_reached"
    assert response.json()["error"]["code"] == "usage_limit_reached"
    assert "x-codex-turn-state" not in response.headers


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_pool_usage_exhaustion_with_retry_hint_is_terminal(
    async_client, monkeypatch
):
    _install_bridge_settings(monkeypatch, enabled=True)
    select_calls = 0

    async def fake_select_account_with_budget(*_args, **_kwargs):
        nonlocal select_calls
        select_calls += 1
        # The exhausted pool's earliest reset is known, so the selector attaches
        # its capped human-facing retry hint alongside the structured reset.
        return proxy_module.AccountSelection(
            account=None,
            error_message="Rate limit exceeded. Try again in 300s",
            error_code="usage_limit_reached",
            resets_at=1_700_003_600,
        )

    def fail_capacity_wait(**kwargs):
        raise AssertionError(f"usage_limit_reached must not enter the bridge capacity wait: {kwargs!r}")

    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_account_with_budget",
        fake_select_account_with_budget,
    )
    monkeypatch.setattr(http_bridge_streaming_module, "_iter_account_capacity_wait_sse", fail_capacity_wait)

    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "stream": True,
        },
    )

    assert response.status_code == 429
    error = response.json()["error"]
    assert error["code"] == "usage_limit_reached"
    assert error["type"] == "usage_limit_reached"
    assert error["resets_at"] == 1_700_003_600
    # Pool exhaustion is not a local overload, so no Retry-After is synthesized;
    # clients read the structured resets_at instead.
    assert "retry-after" not in response.headers
    assert "codex.keepalive" not in response.text
    assert "waiting_for_account_capacity" not in response.text
    assert "x-codex-turn-state" not in response.headers
    assert select_calls == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_startup_error_omits_turn_state_header(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
        },
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "no_accounts"
    assert "x-codex-turn-state" not in response.headers


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_refresh_failure_returns_proxy_error(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_backend_http_bridge_refresh_failure",
        "backend-http-bridge-refresh-failure@example.com",
    )
    account = await _get_account(account_id)

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fail_refresh(self, target, *, force=False, timeout_seconds):
        del self, target, force, timeout_seconds
        raise proxy_module.RefreshError("refresh_token_expired", "token expired", True)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fail_refresh)

    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "stream": True,
        },
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"
    assert "x-codex-turn-state" not in response.headers


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_refresh_failure_returns_proxy_error(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_v1_http_bridge_refresh_failure",
        "v1-http-bridge-refresh-failure@example.com",
    )
    account = await _get_account(account_id)

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fail_refresh(self, target, *, force=False, timeout_seconds):
        del self, target, force, timeout_seconds
        raise proxy_module.RefreshError("refresh_token_expired", "token expired", True)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fail_refresh)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
        },
    )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"
    assert "x-codex-turn-state" not in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/responses", "/backend-api/codex/responses"])
@pytest.mark.parametrize("full_resend", [True, False])
@pytest.mark.parametrize("permanent", [True, False], ids=["permanent", "transient"])
async def test_bridge_owner_rejection_preserves_401_after_refresh_failure(
    async_client, app_instance, monkeypatch, path, full_resend, permanent
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner = await _import_account(async_client, "acc_refresh_owner", "refresh-owner@example.com")
    upstream = _ClosingBridgeUpstreamWebSocket("resp_owner")
    attempts: list[str] = []
    code = "refresh_token_expired" if permanent else "invalid_response"

    async def refresh(self, account, *, force=False, **kwargs):
        assert account.id == owner
        if force:
            attempts.append(account.id)
            raise proxy_module.RefreshError(code, "private refresh detail", permanent)
        return account

    async def connect(headers, access_token, account_id_header, **kwargs):
        if upstream.sent_text:
            raise ProxyResponseError(
                401, openai_error("invalid_api_key", "Rejected", error_type="authentication_error")
            )
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", refresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    first = [{"role": "user", "content": [{"type": "input_text", "text": "first"}]}]
    body = {"model": "gpt-5.1", "instructions": "Reply OK.", "stream": True, "prompt_cache_key": "refresh-owner"}
    events = await _collect_sse_events(async_client, path, json_body={**body, "input": first})
    prior = events[-1]["response"]
    await _import_account(async_client, "acc_refresh_other", "refresh-other@example.com")
    balancer = get_proxy_service_for_app(app_instance)._load_balancer
    release = AsyncMock(wraps=balancer.release_account_lease)
    mark = AsyncMock(wraps=balancer.mark_permanent_failure)
    monkeypatch.setattr(balancer, "release_account_lease", release)
    monkeypatch.setattr(balancer, "mark_permanent_failure", mark)
    items = [*first, prior["output"][0]] if full_resend else []
    items.append({"role": "user", "content": [{"type": "input_text", "text": "next"}]})
    response = await async_client.post(path, json={**body, "input": items, "previous_response_id": prior["id"]})

    assert attempts == [owner]
    assert [call.args[0].account_id for call in release.await_args_list if call.args[0] is not None] == [owner]
    if permanent:
        mark.assert_awaited_once()
        assert mark.await_args is not None
        assert mark.await_args.args[0].id == owner
        assert mark.await_args.args[1] == code
    else:
        mark.assert_not_awaited()
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"
    assert "private refresh detail" not in response.text
    assert "x-codex-turn-state" not in response.headers


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_transient_refresh_failure_returns_upstream_error(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_v1_http_bridge_refresh_transient_failure",
        "v1-http-bridge-refresh-transient-failure@example.com",
    )
    account = await _get_account(account_id)

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fail_refresh(self, target, *, force=False, timeout_seconds):
        del self, target, force, timeout_seconds
        raise proxy_module.RefreshError("invalid_response", "temporary refresh failure", False)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fail_refresh)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
        },
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_unavailable"
    assert "x-codex-turn-state" not in response.headers


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_does_not_register_turn_state_alias_before_request_admission(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_alias_after_admission",
        "http-bridge-alias-after-admission@example.com",
    )
    service = get_proxy_service_for_app(app_instance)
    account = await _get_account(account_id)
    upstream = _SilentUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    async def fake_submit_http_bridge_request(
        self,
        session,
        *,
        request_state,
        text_data,
        queue_limit,
    ):
        del self, session, request_state, text_data, queue_limit
        raise proxy_module.ProxyResponseError(
            429,
            proxy_module.openai_error(
                "rate_limit_exceeded",
                "HTTP responses session bridge queue is full",
                error_type="rate_limit_error",
            ),
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_submit_http_bridge_request", fake_submit_http_bridge_request)

    payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input="hello",
        prompt_cache_key="bridge-alias-after-admission",
    )
    stream = service.stream_http_responses(
        payload,
        {},
        openai_cache_affinity=True,
        downstream_turn_state="http_turn_unadmitted",
    )

    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await stream.__anext__()

    exc = exc_info.value
    assert exc.status_code == 429
    async with service._http_bridge_lock:
        sessions = list(service._http_bridge_sessions.values())
        assert len(sessions) == 1
        bridge_session = sessions[0]
        assert bridge_session.downstream_turn_state is None
        assert bridge_session.downstream_turn_state_aliases == set()
        assert service._http_bridge_turn_state_index == {}


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_reconnects_after_clean_upstream_close(async_client, monkeypatch):
    # The app lifespan registers the process hostname in the durable bridge
    # ring before this test installs its settings. Keep the test on that same
    # instance so the startup heartbeat cannot make the reconnect path look
    # like a cross-replica ownership conflict.
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, instance_id=socket.gethostname())
    account_id = await _import_account(async_client, "acc_http_bridge_reconnect", "http-bridge-reconnect@example.com")
    account = await _get_account(account_id)
    first_upstream = _ClosingBridgeUpstreamWebSocket()
    second_upstream = _FakeBridgeUpstreamWebSocket()
    upstreams = [first_upstream, second_upstream]
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        upstream = upstreams[connect_count]
        connect_count += 1
        return upstream

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    payload = {
        "model": "gpt-5.1",
        "instructions": "Return exactly OK.",
        "input": "hello",
        # Scope the soft-affinity key to this test's account so a parallel or
        # ordered integration run cannot inherit another instance's durable
        # owner and turn the reconnect assertion into a 409 race.
        "prompt_cache_key": f"http-bridge-reconnect-thread-{account_id}",
    }
    first = await asyncio.wait_for(async_client.post("/v1/responses", json=payload), timeout=_TEST_SYNC_TIMEOUT_SECONDS)
    second = await asyncio.wait_for(
        async_client.post("/v1/responses", json=payload), timeout=_TEST_SYNC_TIMEOUT_SECONDS
    )

    assert first.status_code == 200
    assert second.status_code == 200
    assert connect_count == 2


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_opens_fresh_session_for_previous_response_id_recovery(
    async_client, monkeypatch
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_previous_response_reconnect",
        "http-bridge-previous-response-reconnect@example.com",
    )
    account = await _get_account(account_id)
    first_upstream = _ClosingBridgeUpstreamWebSocket()
    second_upstream = _FakeBridgeUpstreamWebSocket()
    upstreams = [first_upstream, second_upstream]
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        upstream = upstreams[connect_count]
        connect_count += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "hello",
                "prompt_cache_key": "http-bridge-previous-response-reconnect",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert first.status_code == 200
    first_body = first.json()

    second = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "hello-again",
                "prompt_cache_key": "http-bridge-previous-response-reconnect",
                "previous_response_id": first_body["id"],
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    assert second.status_code == 200
    assert second.json()["output"][0]["content"][0]["text"] == "OK"
    assert connect_count == 2


@pytest.mark.parametrize(
    ("developer_message_extra", "fresh_developer_message", "leading_input_item", "preserves_full_resend"),
    [
        pytest.param({}, None, None, True, id="unowned-developer-message"),
        pytest.param({"id": "msg_response_owned"}, None, None, False, id="response-owned-developer-message"),
        pytest.param(
            {},
            {
                "type": "message",
                "role": "developer",
                "internal_chat_message_metadata_passthrough": {"turn_id": "turn_fresh"},
                "content": [{"type": "input_text", "text": "fresh control"}],
            },
            None,
            True,
            id="fresh-developer-interleave",
        ),
        pytest.param(
            {},
            None,
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "leading question"}],
            },
            False,
            id="lite-bundle-not-at-prefix-start",
        ),
    ],
)
@pytest.mark.asyncio
async def test_v1_responses_http_bridge_classifies_responses_lite_developer_interleaved_full_resend(
    async_client,
    app_instance,
    monkeypatch,
    developer_message_extra,
    fresh_developer_message,
    leading_input_item,
    preserves_full_resend,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_preserve_fresh_reattach",
        "http-bridge-preserve-fresh-reattach@example.com",
    )
    account = await _get_account(account_id)
    first_upstream = _ClosingInterruptedCustomToolUpstreamWebSocket("resp_preserve_source")
    replay_upstream = _FakeBridgeUpstreamWebSocket("resp_preserve_replay")
    upstreams = [first_upstream, replay_upstream]
    connect_headers: list[dict[str, str]] = []
    service = get_proxy_service_for_app(app_instance)
    predecessor_release_started = asyncio.Event()
    allow_predecessor_release = asyncio.Event()
    replacement_claimed = asyncio.Event()
    original_release_live_session = service._durable_bridge.release_live_session
    original_claim_live_session = service._durable_bridge.claim_live_session

    async def delay_predecessor_release(**kwargs):
        if kwargs["owner_epoch"] == 1 and not predecessor_release_started.is_set():
            predecessor_release_started.set()
            await allow_predecessor_release.wait()
        return await original_release_live_session(**kwargs)

    async def observe_replacement_claim(**kwargs):
        lookup = await original_claim_live_session(**kwargs)
        if lookup.owner_epoch > 1:
            replacement_claimed.set()
        return lookup

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del access_token, account_id_header, base_url, session
        connect_headers.append(dict(headers))
        return upstreams[len(connect_headers) - 1]

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(service._durable_bridge, "release_live_session", delay_predecessor_release)
    monkeypatch.setattr(service._durable_bridge, "claim_live_session", observe_replacement_claim)

    session_headers = {"x-codex-session-id": "fresh-reattach-full-resend"}
    historical_input = [
        *([leading_input_item] if leading_input_item is not None else []),
        {
            "type": "additional_tools",
            "role": "developer",
            "tools": [{"type": "custom", "name": "shell"}],
        },
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": "canonical Lite instructions"}],
        },
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "first question"}],
        },
        {
            "type": "custom_tool_call",
            "call_id": "call_historical_shell",
            "name": "shell",
            "input": "printf historical",
        },
        {
            "role": "developer",
            "content": [{"type": "input_text", "text": "historical control"}],
            **developer_message_extra,
        },
        {
            "type": "custom_tool_call_output",
            "call_id": "call_historical_shell",
            "output": "historical",
        },
    ]
    first = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": historical_input,
            },
            headers=session_headers,
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert first.status_code == 200, first.text
    await asyncio.wait_for(predecessor_release_started.wait(), timeout=_TEST_SYNC_TIMEOUT_SECONDS)

    full_resend = [
        *historical_input,
        {
            "type": "custom_tool_call",
            "call_id": "call_custom_shell",
            "name": "shell",
            "input": "pwd",
        },
        *([fresh_developer_message] if fresh_developer_message is not None else []),
        {
            "type": "custom_tool_call_output",
            "call_id": "call_custom_shell",
            "output": "/workspace",
        },
    ]
    second_task = asyncio.create_task(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": full_resend,
            },
            headers=session_headers,
        )
    )
    try:
        await asyncio.wait_for(replacement_claimed.wait(), timeout=_TEST_SYNC_TIMEOUT_SECONDS)
    except BaseException:
        allow_predecessor_release.set()
        second_task.cancel()
        try:
            await second_task
        except asyncio.CancelledError:
            pass
        raise
    allow_predecessor_release.set()
    second = await asyncio.wait_for(second_task, timeout=_TEST_SYNC_TIMEOUT_SECONDS)

    assert second.status_code == 200, second.text
    assert second.json()["id"] == "resp_preserve_replay_1"
    assert len(connect_headers) == 2
    replay_connect_headers = {key.lower(): value for key, value in connect_headers[1].items()}
    assert replay_connect_headers["x-codex-session-id"] == session_headers["x-codex-session-id"]
    assert len(first_upstream.sent_text) == 1
    assert len(replay_upstream.sent_text) == 1
    replay_payload = json.loads(replay_upstream.sent_text[0])
    if preserves_full_resend:
        assert "previous_response_id" not in replay_payload
        assert replay_payload["input"] == full_resend
    else:
        assert replay_payload["previous_response_id"] == "resp_bridge_custom_1"


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_reports_unavailable_required_owner_when_other_account_exists(
    async_client, monkeypatch
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_http_bridge_required_owner",
        "http-bridge-required-owner@example.com",
    )
    alternate_account_id = await _import_account(
        async_client,
        "acc_http_bridge_available_other",
        "http-bridge-available-other@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    alternate_account = await _get_account(alternate_account_id)
    first_upstream = _ClosingBridgeUpstreamWebSocket()
    selection_calls: list[tuple[str, str | None, bool, bool]] = []
    connect_count = 0

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        request_stage = cast(str, kwargs.get("request_stage", "first_turn"))
        preferred_account_id = cast(str | None, kwargs.get("preferred_account_id"))
        reallocate_sticky = bool(kwargs.get("reallocate_sticky"))
        fallback_enabled = bool(kwargs.get("fallback_on_preferred_account_unavailable", True))
        selection_calls.append((request_stage, preferred_account_id, reallocate_sticky, fallback_enabled))
        if preferred_account_id is None:
            return AccountSelection(account=owner_account, error_message=None, error_code=None)
        if fallback_enabled:
            return AccountSelection(account=alternate_account, error_message=None, error_code=None)
        assert kwargs.get("preferred_account_is_continuity_owner") is True
        return AccountSelection(
            account=None,
            error_message="Required continuity owner account no longer exists",
            error_code=CONTINUITY_OWNER_UNAVAILABLE,
        )

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return first_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "hello",
                "prompt_cache_key": "http-bridge-required-owner",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert first.status_code == 200

    second = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "continue",
                "prompt_cache_key": "http-bridge-required-owner",
                "previous_response_id": first.json()["id"],
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    assert second.status_code == 502
    assert second.json()["error"] == {
        "message": "Previous response owner account is unavailable; retry later.",
        "type": "server_error",
        "code": "previous_response_owner_unavailable",
    }
    assert selection_calls == [
        ("first_turn", None, False, True),
        ("follow_up", owner_account.id, False, False),
    ]
    assert connect_count == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_attributes_and_logs_unavailable_required_owner(
    async_client,
    app_instance,
    monkeypatch,
    caplog,
):
    """An unroutable continuity owner must name the refusing proof and leave a row.

    Before this, the bridge surface raised this 502 out of session creation with
    no request-log write and no reason, so the only evidence was a rotating
    container log.
    """
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_http_bridge_owner_attribution",
        "http-bridge-owner-attribution@example.com",
    )
    alternate_account_id = await _import_account(
        async_client,
        "acc_http_bridge_owner_attribution_other",
        "http-bridge-owner-attribution-other@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    alternate_account = await _get_account(alternate_account_id)
    upstream = _ClosingBridgeUpstreamWebSocket()

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        preferred_account_id = cast(str | None, kwargs.get("preferred_account_id"))
        fallback_enabled = bool(kwargs.get("fallback_on_preferred_account_unavailable", True))
        if preferred_account_id is None:
            return AccountSelection(account=owner_account, error_message=None, error_code=None)
        if fallback_enabled:
            return AccountSelection(account=alternate_account, error_message=None, error_code=None)
        return AccountSelection(
            account=None,
            error_message="No available accounts",
            error_code=CONTINUITY_OWNER_UNAVAILABLE,
        )

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "hello",
                "prompt_cache_key": "http-bridge-owner-attribution",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert first.status_code == 200

    caplog.set_level(logging.INFO, logger="app.modules.proxy.service")
    second = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "continue",
                "prompt_cache_key": "http-bridge-owner-attribution",
                "previous_response_id": first.json()["id"],
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    # The client contract is unchanged; only the evidence trail is new.
    assert second.status_code == 502
    assert second.json()["error"]["code"] == "previous_response_owner_unavailable"

    rejections = [
        record.getMessage() for record in caplog.records if "owner_unavailable_replay_rejected" in record.getMessage()
    ]
    assert len(rejections) == 1
    assert any(
        f"detail=reason={reason}" in rejections[0]
        for reason in http_bridge_streaming_module.ACCOUNT_NEUTRAL_REPLAY_REJECTIONS
    )
    assert "detail=reason=payload_not_full_resend" in rejections[0]

    service = get_proxy_service_for_app(app_instance)
    rows: list[RequestLog] = []
    deadline = time.monotonic() + _TEST_SYNC_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        assert await service.drain_persistence_tasks(timeout_seconds=10)
        async with SessionLocal() as session:
            rows = list(
                (
                    await session.execute(
                        select(RequestLog).where(RequestLog.error_code == "previous_response_owner_unavailable")
                    )
                )
                .scalars()
                .all()
            )
        if rows:
            break
        await asyncio.sleep(0.05)
    assert len(rows) == 1
    assert rows[0].status == "error"
    assert rows[0].model == "gpt-5.1"


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_capacity_failure_writes_no_owner_request_log(
    async_client,
    app_instance,
    monkeypatch,
):
    """Only continuity-owner codes gain a row; other pre-submit codes are unchanged."""
    _install_bridge_settings(monkeypatch, enabled=True)
    await _import_account(
        async_client,
        "acc_http_bridge_owner_row_scope",
        "http-bridge-owner-row-scope@example.com",
    )

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        # ``capacity_exhausted_active_sessions`` is the one local cap code the
        # bridge treats as terminal rather than waiting out the request budget,
        # so this exercises the no-row path without a capacity sleep.
        return AccountSelection(
            account=None,
            error_message="HTTP bridge capacity exhausted",
            error_code="capacity_exhausted_active_sessions",
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)

    response = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "hello",
                "prompt_cache_key": "http-bridge-owner-row-scope",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    # ``capacity_exhausted_active_sessions`` is a local overload code, so this
    # is the stable 429 contract rather than merely "not 200" — a broad check
    # would also pass if the request failed for an unrelated reason.
    assert response.status_code == 429

    service = get_proxy_service_for_app(app_instance)
    assert await service.drain_persistence_tasks(timeout_seconds=10)
    async with SessionLocal() as session:
        owner_rows = list(
            (
                await session.execute(
                    select(RequestLog).where(RequestLog.error_code == "previous_response_owner_unavailable")
                )
            )
            .scalars()
            .all()
        )
    assert owner_rows == []


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_resumes_a_thread_whose_owner_was_retired(
    async_client,
    app_instance,
    monkeypatch,
):
    """The #1707 case end to end: a thread welded to a dead owner must rebind.

    Before this, the durable row kept naming the unroutable account on every
    resume, so the thread returned 502 forever while healthy accounts sat idle.
    """
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_http_bridge_retired_owner",
        "http-bridge-retired-owner@example.com",
    )
    healthy_account_id = await _import_account(
        async_client,
        "acc_http_bridge_retired_replacement",
        "http-bridge-retired-replacement@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    healthy_account = await _get_account(healthy_account_id)
    upstream = _ClosingBridgeUpstreamWebSocket()
    selected_account_ids: list[str | None] = []

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        preferred_account_id = cast(str | None, kwargs.get("preferred_account_id"))
        selected_account_ids.append(preferred_account_id)
        if preferred_account_id == owner_account.id:
            # The paused owner is not selectable; this is the selection result
            # that produced the permanent 502.
            return AccountSelection(
                account=None,
                error_message="No available accounts",
                error_code=CONTINUITY_OWNER_UNAVAILABLE,
            )
        if preferred_account_id is None and selected_account_ids.count(None) > 1:
            return AccountSelection(account=healthy_account, error_message=None, error_code=None)
        return AccountSelection(account=owner_account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    # The Codex backend surface with a thread identity, so the bridge key is
    # ``thread_header`` and therefore hard: a soft prompt-cache key would fall
    # back to a healthy account on its own and prove nothing about this fix.
    thread_headers = {"session_id": "session-retired-owner", "thread-id": "thread-retired-owner"}
    first = await asyncio.wait_for(
        async_client.post(
            "/backend-api/codex/responses",
            headers=thread_headers,
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "hello",
                "prompt_cache_key": "http-bridge-retired-owner",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert first.status_code == 200

    service = get_proxy_service_for_app(app_instance)
    # Close the in-process session without releasing the durable owner so the
    # resume has to go through the durable row and no background reader or
    # cleanup write can refresh last_seen_at after we age it below.
    async with service._http_bridge_lock:
        live_sessions = list(service._http_bridge_sessions.values())
        service._http_bridge_sessions.clear()
        service._http_bridge_turn_state_index.clear()
        service._http_bridge_previous_response_index.clear()
    for live_session in live_sessions:
        await service._close_http_bridge_session(live_session, release_durable_session=False)
    await service._drain_http_bridge_background_cleanup_tasks(reason="test_retired_owner_drop")
    assert await service.drain_persistence_tasks(timeout_seconds=_TEST_SYNC_TIMEOUT_SECONDS)

    # The durable row is persisted off the request path, so wait for it rather
    # than assuming it landed before the response returned.
    deadline = time.monotonic() + _TEST_SYNC_TIMEOUT_SECONDS
    owned_rows: list[HttpBridgeSessionRecord] = []
    while time.monotonic() < deadline:
        async with SessionLocal() as session:
            owned_rows = list(
                (
                    await session.execute(
                        select(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.account_id == owner_account.id)
                    )
                )
                .scalars()
                .all()
            )
        if owned_rows:
            break
        await asyncio.sleep(0.05)
    assert owned_rows, "the first turn did not persist a durable bridge row"

    # The owner goes unroutable and its rows age past the grace window, then
    # the scheduler's sweep retires the owner.
    stale = to_utc_naive(utcnow() - timedelta(hours=7))
    async with SessionLocal() as session:
        await session.execute(update(Account).where(Account.id == owner_account.id).values(status=AccountStatus.PAUSED))
        await session.execute(update(HttpBridgeSessionRecord).values(last_seen_at=stale))
        await session.commit()
    now = utcnow()
    async with SessionLocal() as session:
        retired = await DurableBridgeRepository(session).retire_stale_unavailable_bridge_owners(
            now - timedelta(hours=6),
            now=now,
        )
    assert retired == len(owned_rows)

    second = await asyncio.wait_for(
        async_client.post(
            "/backend-api/codex/responses",
            headers=thread_headers,
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "continue",
                "prompt_cache_key": "http-bridge-retired-owner",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    # The whole point: the same thread now serves instead of failing closed.
    assert second.status_code == 200
    # And it never asked for the retired owner again.
    assert owner_account.id not in selected_account_ids[1:]

    async with SessionLocal() as session:
        rows = list((await session.execute(select(HttpBridgeSessionRecord))).scalars().all())
    assert [row.continuity_abandoned_at for row in rows if row.account_id == owner_account.id] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("follow_up_model", ["gpt-5.1", "gpt-5.4"])
async def test_v1_responses_http_bridge_reports_a_client_anchor_on_a_dead_owner_as_not_found(
    async_client,
    app_instance,
    monkeypatch,
    caplog,
    follow_up_model,
):
    """The tail #1707 leaves behind: a client-supplied anchor on a dead owner.

    The proxy can drop an anchor it injected itself and rebind. It cannot drop
    one the client sent — that names upstream state on the unavailable account.
    Production answered this with 502 "retry later", which is untrue for an
    owner that is not coming back, and clients answered *that* with a retry
    burst. Report the anchor as not found instead, which is true and which
    clients already recover from by re-sending without it.
    """
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_http_bridge_dead_anchor_owner",
        "http-bridge-dead-anchor-owner@example.com",
    )
    healthy_account_id = await _import_account(
        async_client,
        "acc_http_bridge_dead_anchor_other",
        "http-bridge-dead-anchor-other@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    healthy_account = await _get_account(healthy_account_id)
    selected_seed = False
    upstreams: list[tuple[str | None, _ClosingBridgeUpstreamWebSocket]] = []

    def sent_frames() -> list[tuple[str | None, dict[str, Any]]]:
        return [
            (account_header, json.loads(frame)) for account_header, socket in upstreams for frame in socket.sent_text
        ]

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        nonlocal selected_seed
        del self, deadline
        preferred_account_id = cast(str | None, kwargs.get("preferred_account_id"))
        if preferred_account_id == owner_account.id:
            return AccountSelection(
                account=None,
                error_message="No available accounts",
                error_code=CONTINUITY_OWNER_UNAVAILABLE,
            )
        account = healthy_account if selected_seed else owner_account
        selected_seed = True
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers, access_token, account_id_header, *, base_url=None, session=None
    ):
        del headers, access_token, base_url, session
        # A fresh socket per connect: a shared one is already closed by the
        # time a later turn connects, and its reader failure would mask the
        # error this test is about.
        upstream = _ClosingBridgeUpstreamWebSocket()
        upstreams.append((account_id_header, upstream))
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    thread_headers = {"session_id": "session-dead-anchor", "thread-id": "thread-dead-anchor"}
    first_events = await asyncio.wait_for(
        _collect_sse_events(
            async_client,
            "/backend-api/codex/responses",
            headers=thread_headers,
            json_body={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "hello",
                "prompt_cache_key": "http-bridge-dead-anchor",
                "stream": True,
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    first_anchor = next(event["response"]["id"] for event in first_events if event.get("type") == "response.created")
    seed_frames = sent_frames()
    ((seed_account, seed_frame),) = seed_frames
    assert seed_account == owner_account.chatgpt_account_id
    assert seed_frame["type"] == "response.create"

    deadline = time.monotonic() + _TEST_SYNC_TIMEOUT_SECONDS
    owned: list[HttpBridgeSessionRecord] = []
    while time.monotonic() < deadline:
        async with SessionLocal() as session:
            owned = list(
                (
                    await session.execute(
                        select(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.account_id == owner_account.id)
                    )
                )
                .scalars()
                .all()
            )
        if owned:
            break
        await asyncio.sleep(0.05)
    assert owned, "the first turn did not persist a durable bridge row"

    service = get_proxy_service_for_app(app_instance)
    async with service._http_bridge_lock:
        service._http_bridge_sessions.clear()
    async with SessionLocal() as session:
        await session.execute(update(Account).where(Account.id == owner_account.id).values(status=AccountStatus.PAUSED))
        await session.commit()

    if follow_up_model != "gpt-5.1":
        # Supply the model-transition creation result explicitly. The real
        # same-model case exercises the in-process account selector.
        async def model_transition_owner_unavailable(*_args, **kwargs):
            assert kwargs["preferred_account_id"] == owner_account.id
            assert kwargs["preferred_account_has_continuity_provenance"] is True
            assert kwargs["durable_lookup"] is None
            raise proxy_module.ProxyResponseError(
                502,
                proxy_module.openai_error(
                    "previous_response_owner_unavailable", "Previous response owner account is unavailable."
                ),
            )

        with monkeypatch.context() as transition_patch:
            transition_patch.setattr(service, "_get_or_create_http_bridge_session", model_transition_owner_unavailable)
            transition_response = await async_client.post(
                "/backend-api/codex/responses",
                headers=thread_headers,
                json={
                    "model": follow_up_model,
                    "instructions": "Return exactly OK.",
                    "input": "continue",
                    "prompt_cache_key": "http-bridge-dead-anchor",
                    "previous_response_id": first_anchor,
                },
            )
        assert transition_response.status_code == 404, transition_response.text
        assert transition_response.json()["error"]["code"] == "bridge_previous_response_not_found"
        assert sent_frames() == seed_frames
        return

    caplog.set_level(logging.INFO, logger="app.modules.proxy.service")
    second = await asyncio.wait_for(
        async_client.post(
            "/backend-api/codex/responses",
            headers=thread_headers,
            json={
                "model": follow_up_model,
                "instructions": "Return exactly OK.",
                "input": "continue",
                "prompt_cache_key": "http-bridge-dead-anchor",
                # The client's own anchor: the proxy may not silently drop it.
                "previous_response_id": first_anchor,
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    # Actionable and terminal, not "retry later". The bare
    # ``previous_response_not_found`` is deliberately masked by the API layer
    # into a retryable ``stream_incomplete``; the explicit rejection code is
    # the one that reaches the client unmasked.
    assert second.status_code == 404, f"body={second.text[:600]}"
    error = second.json()["error"]
    assert error["code"] == "bridge_previous_response_not_found"
    assert "no longer available" in error["message"]
    assert "resend the full conversation history" in error["message"]
    assert sent_frames() == seed_frames

    assert await service.drain_persistence_tasks(timeout_seconds=10)
    async with SessionLocal() as session:
        rows = list(
            (
                await session.scalars(
                    select(RequestLog).where(RequestLog.error_code == "bridge_previous_response_not_found")
                )
            ).all()
        )
    assert len(rows) == 1
    assert rows[0].model == follow_up_model

    retired = [r.getMessage() for r in caplog.records if "dead_anchor_owner_retired" in r.getMessage()]
    assert len(retired) == 1

    after_retirement = await asyncio.wait_for(
        async_client.post(
            "/backend-api/codex/responses",
            headers=thread_headers,
            json={
                "model": follow_up_model,
                "instructions": "Return exactly OK.",
                "input": "continue",
                "prompt_cache_key": "http-bridge-dead-anchor",
                "previous_response_id": first_anchor,
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert after_retirement.status_code == 404, after_retirement.text
    assert after_retirement.json()["error"]["code"] == "bridge_previous_response_not_found"
    assert any("dead_anchor_owner_already_retired" in record.getMessage() for record in caplog.records)
    assert sent_frames() == seed_frames

    # The owner is retired, so the client's anchor-free retry binds elsewhere.
    third = await asyncio.wait_for(
        async_client.post(
            "/backend-api/codex/responses",
            headers=thread_headers,
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "continue without the anchor",
                "prompt_cache_key": "http-bridge-dead-anchor",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert third.status_code == 200, third.text
    frames = sent_frames()
    assert frames[:1] == seed_frames
    ((replacement_account, replacement_frame),) = frames[1:]
    assert replacement_account == healthy_account.chatgpt_account_id
    assert replacement_frame["type"] == "response.create"
    assert "previous_response_id" not in replacement_frame


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_preserves_context_when_the_owner_cannot_return(
    async_client,
    app_instance,
    monkeypatch,
    caplog,
):
    """A delta needs its owner; a full resend can run on its replacement."""
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_http_bridge_instant_retire",
        "http-bridge-instant-retire@example.com",
    )
    healthy_account_id = await _import_account(
        async_client,
        "acc_http_bridge_instant_replacement",
        "http-bridge-instant-replacement@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    healthy_account = await _get_account(healthy_account_id)
    upstream = _ClosingBridgeUpstreamWebSocket()
    served_account_ids: list[str] = []

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        preferred_account_id = cast(str | None, kwargs.get("preferred_account_id"))
        if preferred_account_id == owner_account.id:
            return AccountSelection(
                account=None,
                error_message="No available accounts",
                error_code=CONTINUITY_OWNER_UNAVAILABLE,
            )
        account = owner_account if not served_account_ids else healthy_account
        served_account_ids.append(account.id)
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    thread_headers = {"session_id": "session-instant-retire", "thread-id": "thread-instant-retire"}
    first = await asyncio.wait_for(
        async_client.post(
            "/backend-api/codex/responses",
            headers=thread_headers,
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": [{"role": "user", "content": "hello"}],
                "prompt_cache_key": "http-bridge-instant-retire",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert first.status_code == 200

    service = get_proxy_service_for_app(app_instance)
    deadline = time.monotonic() + _TEST_SYNC_TIMEOUT_SECONDS
    owned: list[HttpBridgeSessionRecord] = []
    while time.monotonic() < deadline:
        async with SessionLocal() as session:
            owned = list(
                (
                    await session.execute(
                        select(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.account_id == owner_account.id)
                    )
                )
                .scalars()
                .all()
            )
        if owned:
            break
        await asyncio.sleep(0.05)
    assert owned, "the first turn did not persist a durable bridge row"
    async with service._http_bridge_lock:
        service._http_bridge_sessions.clear()

    # The owner is paused. No grace elapses and no sweep runs.
    async with SessionLocal() as session:
        await session.execute(update(Account).where(Account.id == owner_account.id).values(status=AccountStatus.PAUSED))
        await session.commit()

    caplog.set_level(logging.INFO, logger="app.modules.proxy.service")
    second = await asyncio.wait_for(
        async_client.post(
            "/backend-api/codex/responses",
            headers=thread_headers,
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "continue",
                "prompt_cache_key": "http-bridge-instant-retire",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    assert second.status_code == 502
    assert second.json()["error"]["code"] == "previous_response_owner_unavailable"
    assert served_account_ids == [owner_account.id]
    assert len(upstream.sent_text) == 1
    assert not any("owner_retired_on_request" in record.getMessage() for record in caplog.records)

    # Retrying with the conversation included lets the replacement continue.
    history = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": [{"type": "output_text", "text": "OK"}]},
        {"role": "user", "content": "continue"},
    ]
    retry = await async_client.post(
        "/backend-api/codex/responses",
        headers=thread_headers,
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": history,
            "prompt_cache_key": "http-bridge-instant-retire",
        },
    )
    assert retry.status_code == 200
    replay = json.loads(upstream.sent_text[-1])
    assert "previous_response_id" not in replay
    assert replay["input"] == history
    assert served_account_ids[-1] == healthy_account.id
    assert any("owner_unavailable_fresh_resend" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_rebinds_when_a_policy_excluded_owner_cannot_return(
    async_client,
    app_instance,
    monkeypatch,
    caplog,
):
    """A rate-limited owner the routing policy excludes must not strand its thread.

    A ``burn_first`` owner that exhausts its window leaves the eligible pool, so
    selection reports ``continuity_owner_policy_conflict`` rather than
    ``continuity_owner_unavailable``. The owner still cannot return before the
    request budget expires, so the same in-request retirement must apply.
    """
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_http_bridge_policy_return",
        "http-bridge-policy-return@example.com",
    )
    healthy_account_id = await _import_account(
        async_client,
        "acc_http_bridge_policy_repl_return",
        "http-bridge-policy-repl-return@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    healthy_account = await _get_account(healthy_account_id)
    upstream = _ClosingBridgeUpstreamWebSocket()
    served_account_ids: list[str] = []

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        preferred_account_id = cast(str | None, kwargs.get("preferred_account_id"))
        if preferred_account_id == owner_account.id:
            return AccountSelection(
                account=None,
                error_message="Required continuity owner is outside the eligible account policy",
                error_code=CONTINUITY_OWNER_POLICY_CONFLICT,
            )
        account = owner_account if not served_account_ids else healthy_account
        served_account_ids.append(account.id)
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    thread_headers = {"session_id": "session-policy-return", "thread-id": "thread-policy-return"}
    first = await asyncio.wait_for(
        async_client.post(
            "/backend-api/codex/responses",
            headers=thread_headers,
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": [{"role": "user", "content": "hello"}],
                "prompt_cache_key": "http-bridge-policy-return",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert first.status_code == 200

    service = get_proxy_service_for_app(app_instance)
    deadline = time.monotonic() + _TEST_SYNC_TIMEOUT_SECONDS
    owned: list[HttpBridgeSessionRecord] = []
    while time.monotonic() < deadline:
        async with SessionLocal() as session:
            owned = list(
                (
                    await session.execute(
                        select(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.account_id == owner_account.id)
                    )
                )
                .scalars()
                .all()
            )
        if owned:
            break
        await asyncio.sleep(0.05)
    assert owned, "the first turn did not persist a durable bridge row"
    async with service._http_bridge_lock:
        service._http_bridge_sessions.clear()

    # The owner is rate limited far beyond this request's budget.
    async with SessionLocal() as session:
        await session.execute(
            update(Account)
            .where(Account.id == owner_account.id)
            .values(status=AccountStatus.RATE_LIMITED, reset_at=int(time.time()) + 6 * 3600)
        )
        await session.commit()

    caplog.set_level(logging.INFO, logger="app.modules.proxy.service")
    second = await asyncio.wait_for(
        async_client.post(
            "/backend-api/codex/responses",
            headers=thread_headers,
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "continue",
                "prompt_cache_key": "http-bridge-policy-return",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    assert second.status_code == 503
    assert second.json()["error"]["code"] == "continuity_owner_policy_conflict"
    assert served_account_ids == [owner_account.id]
    assert len(upstream.sent_text) == 1
    assert not any("owner_retired_on_request" in record.getMessage() for record in caplog.records)

    # Retrying with the conversation included lets the replacement continue.
    history = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": [{"type": "output_text", "text": "OK"}]},
        {"role": "user", "content": "continue"},
    ]
    retry = await async_client.post(
        "/backend-api/codex/responses",
        headers=thread_headers,
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": history,
            "prompt_cache_key": "http-bridge-policy-return",
        },
    )
    assert retry.status_code == 200
    replay = json.loads(upstream.sent_text[-1])
    assert "previous_response_id" not in replay
    assert replay["input"] == history
    assert served_account_ids[-1] == healthy_account.id
    retired = [record.getMessage() for record in caplog.records if "owner_retired_on_request" in record.getMessage()]
    assert len(retired) == 1
    assert "outcome=rebind_without_anchor" in retired[0]


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_keeps_policy_conflict_for_an_available_owner(
    async_client,
    app_instance,
    monkeypatch,
    caplog,
):
    """A policy conflict on a healthy owner stays fail-closed.

    Only an owner that is itself unavailable is retired; an active owner that a
    policy excludes still owns upstream state the thread may need.
    """
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_http_bridge_policy__owner",
        "http-bridge-policy--owner@example.com",
    )
    healthy_account_id = await _import_account(
        async_client,
        "acc_http_bridge_policy_repl__owner",
        "http-bridge-policy-repl--owner@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    healthy_account = await _get_account(healthy_account_id)
    upstream = _ClosingBridgeUpstreamWebSocket()
    served_account_ids: list[str] = []

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        preferred_account_id = cast(str | None, kwargs.get("preferred_account_id"))
        if preferred_account_id == owner_account.id:
            return AccountSelection(
                account=None,
                error_message="Required continuity owner is outside the eligible account policy",
                error_code=CONTINUITY_OWNER_POLICY_CONFLICT,
            )
        account = owner_account if not served_account_ids else healthy_account
        served_account_ids.append(account.id)
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    thread_headers = {"session_id": "session-policy--owner", "thread-id": "thread-policy--owner"}
    first = await asyncio.wait_for(
        async_client.post(
            "/backend-api/codex/responses",
            headers=thread_headers,
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "hello",
                "prompt_cache_key": "http-bridge-policy--owner",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert first.status_code == 200

    service = get_proxy_service_for_app(app_instance)
    deadline = time.monotonic() + _TEST_SYNC_TIMEOUT_SECONDS
    owned: list[HttpBridgeSessionRecord] = []
    while time.monotonic() < deadline:
        async with SessionLocal() as session:
            owned = list(
                (
                    await session.execute(
                        select(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.account_id == owner_account.id)
                    )
                )
                .scalars()
                .all()
            )
        if owned:
            break
        await asyncio.sleep(0.05)
    assert owned, "the first turn did not persist a durable bridge row"
    async with service._http_bridge_lock:
        service._http_bridge_sessions.clear()

    # The owner stays active: the conflict is purely a policy exclusion.

    caplog.set_level(logging.INFO, logger="app.modules.proxy.service")
    second = await asyncio.wait_for(
        async_client.post(
            "/backend-api/codex/responses",
            headers=thread_headers,
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "continue",
                "prompt_cache_key": "http-bridge-policy--owner",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    assert second.status_code == 503
    assert second.json()["error"]["code"] == "continuity_owner_policy_conflict"
    assert not [record for record in caplog.records if "owner_retired_on_request" in record.getMessage()]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/responses", "/backend-api/codex/responses"])
@pytest.mark.parametrize("reset_field", ["resets_at", "resets_in_seconds"])
@pytest.mark.parametrize("client_anchor", [False, True], ids=["proxy-injected", "client-supplied"])
async def test_http_bridge_usage_limit_preserves_reset_and_retires_unavailable_owner(
    async_client, app_instance, monkeypatch, caplog, path, reset_field, client_anchor
):
    """Persist a long quota reset and recover on a verified full resend.

    When the client supplies its own anchor, it gets a terminal rejection
    before any dispatch and the owner is retired. Otherwise a delta-only
    follow-up fails closed while preserving the upstream reset horizon.
    In both cases a verified full resend reaches a healthy replacement.
    """
    _install_bridge_settings(monkeypatch, enabled=True)
    now = 2_000_000_000.0
    reset_at = 2_000_432_000
    monkeypatch.setattr("time.time", lambda: now)
    owner_id = await _import_account(async_client, "acc_reset_owner", "reset-owner@example.com")
    owner = await _get_account(owner_id)

    class LimitedOwnerWebSocket(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            """Complete the first turn, then reject its owner with a long reset."""
            if not self.sent_text:
                await super().send_text(text)
                return
            self.sent_text.append(text)
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 429,
                            "error": {
                                "type": "usage_limit_reached",
                                "message": "The usage limit has been reached",
                                reset_field: reset_at if reset_field == "resets_at" else 432_000,
                            },
                        }
                    ),
                )
            )

    owner_upstream = LimitedOwnerWebSocket("resp_reset_owner")
    replacement_upstream = _FakeBridgeUpstreamWebSocket("resp_reset_replacement")
    connected_accounts: list[str] = []

    async def fresh_account(self, target, *, force=False, timeout_seconds):
        """Keep fixture accounts usable without invoking an external refresh."""
        return target

    async def connect(headers, access_token, account_id_header, *, base_url=None, session=None):
        """Record account selection and return that account's upstream socket."""
        connected_accounts.append(account_id_header)
        return owner_upstream if account_id_header == owner.chatgpt_account_id else replacement_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fresh_account)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    headers = {"session_id": "reset-session", "thread-id": "reset-thread"}
    first_input = [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}]
    body = {"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": first_input, "stream": True}
    first, first_headers = await _collect_sse_events_with_headers(async_client, path, json_body=body, headers=headers)
    assert first[-1]["response"]["id"] == "resp_reset_owner_1"
    headers["x-codex-turn-state"] = first_headers["x-codex-turn-state"]

    replacement_id = await _import_account(async_client, "acc_reset_replacement", "reset-replacement@example.com")
    replacement = await _get_account(replacement_id)
    # A delta-only continuation fails closed under the full-resend proof gate,
    # while preserving the owner's upstream reset horizon; a verified full
    # resend then retires that unavailable owner within the same request.
    failed = await async_client.post(path, json={**body, "input": "continue"}, headers=headers)
    assert failed.status_code == 502
    assert failed.json()["error"]["code"] == "stream_incomplete"
    limited = await _get_account(owner_id)
    assert limited.status == AccountStatus.RATE_LIMITED
    assert limited.reset_at == reset_at

    caplog.set_level(logging.INFO, logger="app.modules.proxy.service")
    if client_anchor:
        explicit = await async_client.post(
            path,
            json={**body, "input": "continue", "previous_response_id": "resp_reset_owner_1"},
            headers=headers,
        )
        assert explicit.status_code == 404
        assert explicit.json()["error"]["code"] == "bridge_previous_response_not_found"
        assert replacement_upstream.sent_text == []
        assert any("dead_anchor_owner_retired" in record.getMessage() for record in caplog.records)
    else:
        delta_only = await async_client.post(path, json={**body, "input": "continue"}, headers=headers)
        assert delta_only.status_code == 502
        assert delta_only.json()["error"]["code"] == "previous_response_owner_unavailable"
        assert replacement_upstream.sent_text == []
        assert not any("owner_retired_on_request" in record.getMessage() for record in caplog.records)

    history = [
        *first_input,
        {"role": "assistant", "content": [{"type": "output_text", "text": "OK"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
    ]
    resumed = await _collect_sse_events(async_client, path, json_body={**body, "input": history}, headers=headers)
    assert resumed[-1]["response"]["id"] == "resp_reset_replacement_1"
    assert connected_accounts[-1] == replacement.chatgpt_account_id
    assert len(owner_upstream.sent_text) == 2
    assert json.loads(replacement_upstream.sent_text[0])["input"] == history
    assert "previous_response_id" not in json.loads(replacement_upstream.sent_text[0])
    if not client_anchor:
        assert any("owner_unavailable_fresh_resend" in record.getMessage() for record in caplog.records)
    async with SessionLocal() as session:
        rows = (await session.execute(select(HttpBridgeSessionRecord))).scalars().all()
    assert any(row.account_id == replacement_id for row in rows)


@pytest.mark.asyncio
async def test_backend_responses_soft_prompt_cache_follow_up_uses_durable_owner_over_stale_local_lane(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_backend_soft_owner",
        "backend-soft-owner@example.com",
    )
    stale_account_id = await _import_account(
        async_client,
        "acc_backend_soft_stale",
        "backend-soft-stale@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    stale_account = await _get_account(stale_account_id)
    owner_chatgpt_account_id = cast(str, owner_account.chatgpt_account_id)
    service = get_proxy_service_for_app(app_instance)
    prompt_cache_key = "backend-soft-owner-route"
    turn_state = "http_turn_backend_soft_owner"
    await service._durable_bridge.claim_live_session(
        session_key_kind="prompt_cache",
        session_key_value=prompt_cache_key,
        api_key_id=None,
        instance_id="instance-a",
        owner_process_epoch="test-process",
        lease_ttl_seconds=60.0,
        account_id=owner_account.id,
        model="gpt-5.1",
        service_tier=None,
        latest_turn_state=turn_state,
        latest_response_id="resp_backend_soft_previous",
        allow_takeover=True,
    )

    key = proxy_module._HTTPBridgeSessionKey("prompt_cache", prompt_cache_key, None)
    stale_upstream = _FakeBridgeUpstreamWebSocket("resp_backend_soft_stale")
    stale_session = _make_dummy_bridge_session(key)
    stale_session.account = stale_account
    stale_session.upstream = cast(proxy_module.UpstreamWebSocket, stale_upstream)
    stale_session.request_model = "gpt-5.1"
    stale_session.affinity = proxy_module._AffinityPolicy(
        key=prompt_cache_key,
        kind=proxy_module.StickySessionKind.PROMPT_CACHE,
    )
    service._http_bridge_sessions[key] = stale_session

    owner_upstream = _FakeBridgeUpstreamWebSocket("resp_backend_soft_owner")
    connected_account_ids: list[str] = []

    async def fake_ensure_fresh_with_budget(self, account, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return account

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connected_account_ids.append(account_id_header)
        assert account_id_header == owner_chatgpt_account_id
        return owner_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "continue",
            "prompt_cache_key": prompt_cache_key,
            "stream": True,
        },
        headers={"x-codex-turn-state": turn_state},
    )

    assert events[-1]["response"]["id"] == "resp_backend_soft_owner_1"
    assert connected_account_ids == [owner_chatgpt_account_id]
    assert stale_upstream.sent_text == []
    assert len(owner_upstream.sent_text) == 1
    assert stale_session.closed is True


@pytest.mark.parametrize(
    "fresh_developer_followup",
    [
        pytest.param(False, id="ordinary-user-followup"),
        pytest.param(True, id="fresh-developer-followup"),
    ],
)
@pytest.mark.asyncio
async def test_v1_responses_http_bridge_replays_full_resend_once_then_stays_on_new_owner(
    async_client, app_instance, monkeypatch, fresh_developer_followup
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_http_bridge_replay_owner",
        "http-bridge-replay-owner@example.com",
    )
    alternate_account_id = await _import_account(
        async_client,
        "acc_http_bridge_replay_alternate",
        "http-bridge-replay-alternate@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    alternate_account = await _get_account(alternate_account_id)
    owner_chatgpt_account_id = cast(str, owner_account.chatgpt_account_id)
    alternate_chatgpt_account_id = cast(str, alternate_account.chatgpt_account_id)
    owner_upstream = _ClosingBridgeUpstreamWebSocket("resp_owner")
    alternate_upstream = _FakeBridgeUpstreamWebSocket("resp_alternate")
    selection_calls: list[dict[str, object]] = []
    connected_account_ids: list[str] = []
    connect_headers_by_account: dict[str, dict[str, str]] = {}

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        selection_calls.append(dict(kwargs))
        preferred_account_id = cast(str | None, kwargs.get("preferred_account_id"))
        excluded_account_ids = cast(set[str], kwargs.get("exclude_account_ids") or set())
        fallback_enabled = bool(kwargs.get("fallback_on_preferred_account_unavailable", True))
        if preferred_account_id == owner_account.id and not fallback_enabled:
            assert kwargs.get("preferred_account_is_continuity_owner") is True
            return AccountSelection(
                account=None,
                error_message="Required continuity owner account no longer exists",
                error_code=CONTINUITY_OWNER_UNAVAILABLE,
            )
        if owner_account.id in excluded_account_ids or preferred_account_id == alternate_account.id:
            return AccountSelection(account=alternate_account, error_message=None, error_code=None)
        return AccountSelection(account=owner_account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del access_token, base_url, session
        connected_account_ids.append(account_id_header)
        connect_headers_by_account[account_id_header] = dict(headers)
        if account_id_header == owner_chatgpt_account_id:
            return owner_upstream
        assert account_id_header == alternate_chatgpt_account_id
        return alternate_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    historical_input = [
        *(
            [
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [{"type": "custom", "name": "shell"}],
                }
            ]
            if fresh_developer_followup
            else []
        ),
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "first question"}],
        },
    ]
    first = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": historical_input,
                "prompt_cache_key": "http-bridge-full-replay",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert first.status_code == 200, first.text
    service = get_proxy_service_for_app(app_instance)
    durable_lookup = await service._durable_bridge.lookup_request_targets(
        session_key_kind="prompt_cache",
        session_key_value="http-bridge-full-replay",
        api_key_id=None,
        turn_state=None,
        session_header=None,
        previous_response_id=first.json()["id"],
    )
    assert durable_lookup is not None
    assert durable_lookup.latest_input_item_count == len(historical_input)
    assert durable_lookup.latest_input_full_fingerprint is not None

    if fresh_developer_followup:
        retained_prior_output = {
            "type": "message",
            "role": "assistant",
            "phase": "final_answer",
            "status": "completed",
            "internal_chat_message_metadata_passthrough": {"turn_id": "turn_previous"},
            "content": [{"type": "output_text", "text": "first answer"}],
        }
        fresh_followup_items = [
            {
                "type": "message",
                "role": "user",
                "internal_chat_message_metadata_passthrough": {"turn_id": "turn_current"},
                "content": [{"type": "input_text", "text": "second question"}],
            },
            {
                "type": "message",
                "role": "developer",
                "internal_chat_message_metadata_passthrough": {"turn_id": "turn_current"},
                "content": [{"type": "input_text", "text": "fresh control"}],
            },
        ]
    else:
        retained_prior_output = {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "first answer"}],
        }
        fresh_followup_items = [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "second question"}],
            }
        ]
    full_resend = [
        *historical_input,
        retained_prior_output,
        *fresh_followup_items,
    ]
    second = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": full_resend,
                "prompt_cache_key": "http-bridge-full-replay",
                "previous_response_id": first.json()["id"],
            },
            headers={
                "session_id": "stale-session",
                "session-id": "stale-session-dash",
                "thread-id": "stale-thread",
                "x-codex-conversation-id": "stale-conversation",
                "x-codex-session-id": "stale-codex-session",
                "x-codex-turn-state": "http_turn_stale",
                "x-request-trace": "keep-me",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert second.status_code == 200, second.text
    assert second.json()["id"] == "resp_alternate_1"

    third = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "third question",
                "prompt_cache_key": "http-bridge-full-replay",
                "previous_response_id": second.json()["id"],
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert third.status_code == 200, third.text
    assert third.json()["id"] == "resp_alternate_2"

    assert connected_account_ids == [
        owner_chatgpt_account_id,
        alternate_chatgpt_account_id,
    ]
    alternate_connect_headers = {
        key.lower(): value for key, value in connect_headers_by_account[alternate_chatgpt_account_id].items()
    }
    assert alternate_connect_headers["x-request-trace"] == "keep-me"
    assert (
        not {
            "session_id",
            "session-id",
            "thread-id",
            "x-codex-conversation-id",
            "x-codex-session-id",
            "x-codex-turn-state",
        }
        & alternate_connect_headers.keys()
    )
    assert len(owner_upstream.sent_text) == 1
    assert len(alternate_upstream.sent_text) == 2
    replay_payload = json.loads(alternate_upstream.sent_text[0])
    assert "previous_response_id" not in replay_payload
    assert replay_payload["input"] == full_resend
    follow_up_payload = json.loads(alternate_upstream.sent_text[1])
    assert follow_up_payload["previous_response_id"] == second.json()["id"]
    owner_miss = next(
        call
        for call in selection_calls
        if call.get("preferred_account_id") == owner_account.id
        and call.get("fallback_on_preferred_account_unavailable") is False
    )
    assert owner_miss["preferred_account_is_continuity_owner"] is True


@pytest.mark.asyncio
async def test_backend_responses_verified_full_resend_ignores_stale_broad_owner_on_durable_account(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_backend_durable_full_resend_owner",
        "backend-durable-full-resend-owner@example.com",
    )
    stale_account_id = await _import_account(
        async_client,
        "acc_backend_durable_full_resend_stale",
        "backend-durable-full-resend-stale@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    stale_account = await _get_account(stale_account_id)
    owner_chatgpt_account_id = cast(str, owner_account.chatgpt_account_id)
    service = get_proxy_service_for_app(app_instance)
    session_id = "backend-durable-full-resend-session"
    historical_input: list[proxy_module.JsonValue] = [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "first question"}],
        }
    ]
    claimed = await service._durable_bridge.claim_live_session(
        session_key_kind="session_header",
        session_key_value=session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_process_epoch="test-process",
        lease_ttl_seconds=60.0,
        account_id=owner_account.id,
        model="gpt-5.1",
        service_tier=None,
        latest_turn_state="http_turn_durable_full_resend",
        latest_response_id="resp_durable_full_resend_previous",
        allow_takeover=True,
    )
    renewed = await service._durable_bridge.renew_live_session(
        session_id=claimed.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        lease_ttl_seconds=60.0,
        latest_turn_state="http_turn_durable_full_resend",
        latest_response_id="resp_durable_full_resend_previous",
        latest_input_item_count=len(historical_input),
        latest_input_full_fingerprint=proxy_module._fingerprint_input_items(historical_input),
    )
    assert renewed is not None
    released = await service._durable_bridge.release_live_session(
        session_id=claimed.session_id,
        instance_id="instance-a",
        owner_epoch=claimed.owner_epoch,
        draining=False,
    )
    assert released is not None
    assert released.account_id == owner_account.id

    async with SessionLocal() as session:
        await StickySessionsRepository(session).upsert(
            session_id,
            stale_account.id,
            kind=proxy_module.StickySessionKind.CODEX_SESSION,
        )

    upstream = _FakeBridgeUpstreamWebSocket("resp_durable_full_resend")
    connect_calls: list[tuple[dict[str, str], str]] = []

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del access_token, base_url, session
        connect_calls.append((dict(headers), account_id_header))
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    full_resend = [
        *historical_input,
        {
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "first answer"}],
        },
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "second question"}],
        },
    ]
    first_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": full_resend,
            "stream": True,
        },
        headers={"session_id": session_id, "x-request-trace": "keep-me"},
    )
    second_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "third question",
            "stream": True,
        },
        headers={"session_id": session_id},
    )

    _assert_created_text_delta_completed(first_events)
    _assert_created_text_delta_completed(second_events)
    assert connect_calls[0][1] == owner_chatgpt_account_id
    assert len(connect_calls) == 1
    connect_headers = {key.lower(): value for key, value in connect_calls[0][0].items()}
    assert connect_headers["x-request-trace"] == "keep-me"
    assert (
        not {
            "session_id",
            "session-id",
            "thread-id",
            "x-codex-conversation-id",
            "x-codex-session-id",
            "x-codex-turn-state",
        }
        & connect_headers.keys()
    )
    assert len(upstream.sent_text) == 2
    replay_payload = json.loads(upstream.sent_text[0])
    assert "previous_response_id" not in replay_payload
    assert replay_payload["input"] == full_resend
    bridge_key = proxy_module._HTTPBridgeSessionKey("session_header", session_id, None)
    bridge_session = service._http_bridge_sessions[bridge_key]
    assert bridge_session.account.id == owner_account.id
    assert bridge_session.codex_session is True
    assert bridge_session.affinity.kind == proxy_module.StickySessionKind.CODEX_SESSION
    assert bridge_session.affinity.key is None
    async with SessionLocal() as session:
        assert (
            await StickySessionsRepository(session).get_account_id(
                session_id,
                kind=proxy_module.StickySessionKind.CODEX_SESSION,
            )
            == stale_account.id
        )


@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize(
    "replay_case",
    [
        "fresh",
        "stale-anchor",
        "after-output",
        "missing-output",
        "unknown-manifest",
        "malformed-message",
        "owner-unavailable",
        "soft-owner-unavailable",
        "owner-connect-unavailable",
        "owner-submit-cooldown",
        "owner-queue-full",
        "quarantined-owner-unavailable",
        "fence-unavailable",
    ],
)
@pytest.mark.asyncio
async def test_http_bridge_preserves_agent_message_full_resend(
    async_client, app_instance, monkeypatch, path, replay_case
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(async_client, "acc_agent_owner", "agent-owner@example.com")
    owner = await _get_account(owner_id)
    service = get_proxy_service_for_app(app_instance)
    first_upstream = _InterruptedCustomToolUpstreamWebSocket(emit_added=replay_case != "unknown-manifest")
    rejecting_upstream = (
        _PreviousResponseNotFoundAfterOutputUpstreamWebSocket()
        if replay_case == "after-output"
        else _PreviousResponseNotFoundUpstreamWebSocket()
    )
    replacement_upstream = _FakeBridgeUpstreamWebSocket("resp_agent_recovered")
    connected_accounts: list[str] = []

    async def ensure_fresh(self, account, *, force=False, timeout_seconds):
        return account

    async def connect(headers, access_token, account_id_header, *, base_url=None, session=None):
        connected_accounts.append(account_id_header)
        assert account_id_header == owner.chatgpt_account_id
        if len(connected_accounts) == 1:
            return first_upstream
        if replay_case in {"stale-anchor", "after-output", "fence-unavailable"} and len(connected_accounts) == 2:
            return rejecting_upstream
        return replacement_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    soft_key = (
        {"prompt_cache_key": "agent-soft-key"} if replay_case in {"owner-queue-full", "soft-owner-unavailable"} else {}
    )
    headers = {} if soft_key else {"x-codex-session-id": "agent-message-conversation"}
    historical_input = [{"role": "user", "content": [{"type": "input_text", "text": "Run the check."}]}]
    first_events = await _collect_sse_events(
        async_client,
        path,
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return OK.",
            "input": historical_input,
            "stream": True,
            **soft_key,
        },
        headers=headers,
    )
    previous_response_id = first_events[-1]["response"]["id"]
    bridge_session = next(iter(service._http_bridge_sessions.values()))
    await service._close_http_bridge_session(bridge_session)
    await _import_account(async_client, "acc_agent_alternate", "agent-alternate@example.com")
    if replay_case in {"owner-unavailable", "quarantined-owner-unavailable", "soft-owner-unavailable"}:
        async with SessionLocal() as session:
            await session.execute(update(Account).where(Account.id == owner_id).values(status=AccountStatus.PAUSED))
            await session.commit()
    if replay_case == "quarantined-owner-unavailable":
        # A quarantined key already suppresses anchor injection, so it skips
        # the fresh-bridge-only proof branch. The durable proof still binds
        # the original opaque input to its account.
        monkeypatch.setattr(http_bridge_streaming_module, "_http_bridge_session_key_quarantined", lambda *_args: True)

    full_resend = [
        *historical_input,
        {"type": "reasoning", "id": "rs_prior", "summary": [], "encrypted_content": "opaque-prior-reasoning"},
        {
            "type": "custom_tool_call",
            "id": "ctc_shell",
            "call_id": "call_custom_shell",
            "name": "shell",
            "input": "pwd",
            "status": "completed",
        },
        *(
            []
            if replay_case == "missing-output"
            else [{"type": "custom_tool_call_output", "call_id": "call_custom_shell", "output": "/workspace"}]
        ),
        {"type": "reasoning", "id": "rs_interrupted", "summary": [], "encrypted_content": "opaque-interrupted"},
        {
            "type": "agent_message",
            "id": "amsg_worker",
            "author": "/root/worker",
            "recipient": "/root",
            "content": [
                {"type": "input_text", "text": "Worker completed."},
                {"type": "encrypted_content", "encrypted_content": "opaque-agent-content"},
            ],
            "internal_chat_message_metadata_passthrough": {"turn_id": "turn_agent"},
        },
    ]
    request_body = {
        "model": "gpt-5.1",
        "instructions": "Return OK.",
        "input": full_resend,
        "store": False,
        "stream": True,
        **soft_key,
    }
    if replay_case == "owner-queue-full":
        request_body.update(soft_key)
        attempts = []

        async def queue_full(session, *, request_state, **kwargs):
            attempts.append((session.key.strength, request_state.bridge_soft_capacity_reroute_allowed))
            raise proxy_module.ProxyResponseError(429, proxy_module.openai_error("bridge_queue_full", "Queue full"))
            yield  # Match the bridge event iterator contract.

        monkeypatch.setattr(service, "_stream_http_bridge_session_events", queue_full)
        response = await async_client.post(path, json=request_body, headers=headers)
        assert response.status_code == 429
        assert response.json()["error"]["code"] == "bridge_queue_full"
        assert attempts == [("soft", False)]
        return
    if replay_case in {"owner-connect-unavailable", "owner-submit-cooldown"}:
        original_stream_with_retry = service._stream_with_retry
        raw_retry = Mock(side_effect=AssertionError("owner-bound input must stay on its bridge"))
        monkeypatch.setattr(service, "_stream_with_retry", raw_retry)
        try:
            if replay_case == "owner-connect-unavailable":

                async def unavailable(*args, **kwargs):
                    assert kwargs["preferred_account_id"] == owner_id
                    assert kwargs["fallback_on_preferred_account_unavailable"] is False
                    raise proxy_module.ProxyResponseError(
                        502,
                        proxy_module.openai_error("upstream_unavailable", "WebSocket unavailable"),
                        failure_phase="connect",
                        failure_detail="upstream_websocket_transport_unavailable",
                    )

                monkeypatch.setattr(service, "_get_or_create_http_bridge_session", unavailable)
            else:
                monkeypatch.setattr(service, "_http_bridge_precreated_retry_allowed", AsyncMock(return_value=False))
                monkeypatch.setattr(
                    service, "_http_bridge_precreated_retry_block", AsyncMock(return_value=(1.0, "cooldown"))
                )
            response = await async_client.post(path, json=request_body, headers=headers)
            if replay_case == "owner-connect-unavailable":
                assert response.status_code == 502
                assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
            else:
                assert response.status_code == 503
                assert response.json()["error"]["code"] == "upstream_request_timeout"
            raw_retry.assert_not_called()
            assert replacement_upstream.sent_text == []
            if replay_case == "owner-connect-unavailable":
                assert http_bridge_streaming_module.upstream_websocket_transport_recently_failed() is True
                # Retrying immediately while the transport marker is active must
                # still resolve and enforce the durable bridge owner rather than
                # letting raw HTTP dispatch the opaque input to an alternate.
                monkeypatch.setattr(service, "_stream_with_retry", original_stream_with_retry)
                async with SessionLocal() as session:
                    await session.execute(
                        update(Account).where(Account.id == owner_id).values(status=AccountStatus.PAUSED)
                    )
                    await session.commit()
                raw_http_dispatch = Mock(
                    side_effect=AssertionError("alternate account must not receive owner-bound input")
                )
                monkeypatch.setattr(proxy_module, "core_stream_responses", raw_http_dispatch)
                retry_events = await _collect_sse_events(async_client, path, json_body=request_body, headers=headers)
                assert retry_events[-1]["type"] == "response.failed"
                assert retry_events[-1]["response"]["error"]["code"] == "previous_response_owner_unavailable"
                raw_http_dispatch.assert_not_called()
                assert replacement_upstream.sent_text == []
        finally:
            proxy_support.clear_upstream_websocket_transport_failure()
        return
    if replay_case == "malformed-message":
        full_resend[-1]["id"] = " "
    if replay_case in {"stale-anchor", "after-output", "fence-unavailable"}:
        request_body["previous_response_id"] = previous_response_id
    if replay_case == "fence-unavailable":
        monkeypatch.setattr(
            http_bridge_streaming_module,
            "_http_bridge_verified_stale_anchor_replay_is_operation_fenced",
            lambda _session, _request_state: False,
        )
        response = await async_client.post(path, json=request_body, headers=headers)
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "bridge_continuity_persistence_failed"
        assert replacement_upstream.sent_text == []
        assert len(connected_accounts) == 2
        return
    if replay_case in {"owner-unavailable", "quarantined-owner-unavailable", "soft-owner-unavailable"}:
        response = await async_client.post(path, json=request_body, headers=headers)
        if replay_case == "soft-owner-unavailable":
            assert response.status_code == 503
        else:
            assert response.status_code == 502
            assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
        assert len(connected_accounts) == 1
        assert replacement_upstream.sent_text == []
        return

    events, response_headers = await _collect_sse_events_with_headers(
        async_client, path, json_body=request_body, headers=headers
    )
    if replay_case == "after-output":
        if path == "/backend-api/codex/responses":
            assert any(event["type"] == "response.reasoning_summary_text.delta" for event in events)
        assert events[-1]["type"] == "response.failed"
        assert replacement_upstream.sent_text == []
        assert len(connected_accounts) == 2
        return
    assert events[-1]["type"] == "response.completed"
    assert len(replacement_upstream.sent_text) == 1
    sent_payload = json.loads(replacement_upstream.sent_text[0])
    if replay_case in {"missing-output", "unknown-manifest", "malformed-message"}:
        assert sent_payload["previous_response_id"] == previous_response_id
    else:
        assert "previous_response_id" not in sent_payload
        assert sent_payload["input"] == full_resend
        assert sent_payload["store"] is False
    assert connected_accounts == [owner.chatgpt_account_id] * (3 if replay_case == "stale-anchor" else 2)
    assert len(rejecting_upstream.sent_text) == (1 if replay_case == "stale-anchor" else 0)

    if replay_case in {"fresh", "stale-anchor"}:
        turn_state = response_headers.get("x-codex-turn-state")
        assert isinstance(turn_state, str) and turn_state
        # The replacement becomes the owner of subsequent incremental turns;
        # recovery must not keep reusing the response ID from the old socket.
        next_input = [*full_resend, *events[-1]["response"]["output"], {"role": "user", "content": "Continue."}]
        next_headers = (
            {"x-codex-turn-state": turn_state}
            if replay_case == "fresh"
            else {**headers, "x-codex-turn-state": turn_state}
        )
        next_events = await _collect_sse_events(
            async_client,
            path,
            json_body={**request_body, "input": next_input, "previous_response_id": None},
            headers=next_headers,
        )
        assert next_events[-1]["type"] == "response.completed"
        assert len(replacement_upstream.sent_text) == 2
        next_payload = json.loads(replacement_upstream.sent_text[1])
        if "previous_response_id" in next_payload:
            assert next_payload["previous_response_id"] == events[-1]["response"]["id"]
            assert next_payload["input"] == next_input[-2:]
        else:
            assert next_payload["input"] == next_input


@pytest.mark.asyncio
async def test_backend_responses_verified_full_resend_fails_over_to_new_account_after_owner_loss(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_backend_full_resend_failover_owner",
        "backend-full-resend-failover-owner@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    owner_chatgpt_account_id = cast(str, owner_account.chatgpt_account_id)
    owner_upstream = _ClosingBridgeUpstreamWebSocket("resp_failover_owner")
    alternate_upstream = _FakeBridgeUpstreamWebSocket("resp_failover_alternate")
    connected_account_ids: list[str] = []
    connect_headers_by_account: dict[str, dict[str, str]] = {}
    degraded_reasons: list[str] = []

    async def fake_ensure_fresh_with_budget(self, account, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return account

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del access_token, base_url, session
        connected_account_ids.append(account_id_header)
        connect_headers_by_account[account_id_header] = dict(headers)
        if account_id_header == owner_chatgpt_account_id:
            return owner_upstream
        return alternate_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(load_balancer_module, "set_degraded", degraded_reasons.append)

    session_id = "backend-full-resend-failover-session"
    historical_input: list[proxy_module.JsonValue] = [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "first question"}],
        }
    ]
    first_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": historical_input,
            "stream": True,
        },
        headers={"session_id": session_id},
    )
    first_response = first_events[-1]["response"]
    assert first_response["id"] == "resp_failover_owner_1"

    service = get_proxy_service_for_app(app_instance)
    durable_lookup = await service._durable_bridge.lookup_request_targets(
        session_key_kind="session_header",
        session_key_value=session_id,
        api_key_id=None,
        turn_state=None,
        session_header=session_id,
        previous_response_id=None,
    )
    assert durable_lookup is not None
    assert durable_lookup.account_id == owner_account.id
    assert durable_lookup.latest_input_item_count == len(historical_input)
    assert durable_lookup.latest_input_full_fingerprint is not None

    alternate_account_id = await _import_account(
        async_client,
        "acc_backend_full_resend_failover_alternate",
        "backend-full-resend-failover-alternate@example.com",
    )
    alternate_account = await _get_account(alternate_account_id)
    alternate_chatgpt_account_id = cast(str, alternate_account.chatgpt_account_id)
    pause = await async_client.post(f"/api/accounts/{owner_account_id}/pause")
    assert pause.status_code == 200, pause.text

    full_resend = [
        *historical_input,
        first_response["output"][0],
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "second question"}],
        },
    ]
    second_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": full_resend,
            "stream": True,
        },
        headers={"session_id": session_id, "x-request-trace": "keep-me"},
    )
    second_response = second_events[-1]["response"]
    assert second_response["id"] == "resp_failover_alternate_1"

    assert connected_account_ids == [owner_chatgpt_account_id, alternate_chatgpt_account_id]
    alternate_connect_headers = {
        key.lower(): value for key, value in connect_headers_by_account[alternate_chatgpt_account_id].items()
    }
    assert alternate_connect_headers["x-request-trace"] == "keep-me"
    assert (
        not {
            "session_id",
            "session-id",
            "thread-id",
            "x-codex-conversation-id",
            "x-codex-session-id",
            "x-codex-turn-state",
        }
        & alternate_connect_headers.keys()
    )
    assert len(owner_upstream.sent_text) == 1
    assert len(alternate_upstream.sent_text) == 1
    replay_payload = json.loads(alternate_upstream.sent_text[0])
    assert "previous_response_id" not in replay_payload
    assert replay_payload["input"] == full_resend
    assert degraded_reasons == []


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_real_selector_recovers_full_resend_without_degrading_pool(
    async_client, monkeypatch
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_backend_replay_owner",
        "backend-replay-owner@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    owner_chatgpt_account_id = cast(str, owner_account.chatgpt_account_id)
    owner_upstream = _ClosingBridgeUpstreamWebSocket("resp_backend_owner")
    alternate_upstream = _FakeBridgeUpstreamWebSocket("resp_backend_alternate")
    connected_account_ids: list[str] = []
    connect_headers_by_account: dict[str, dict[str, str]] = {}
    degraded_reasons: list[str] = []

    async def fake_ensure_fresh_with_budget(self, account, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return account

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del access_token, base_url, session
        connected_account_ids.append(account_id_header)
        connect_headers_by_account[account_id_header] = dict(headers)
        if account_id_header == owner_chatgpt_account_id:
            return owner_upstream
        return alternate_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(load_balancer_module, "set_degraded", degraded_reasons.append)

    historical_input = [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "first question"}],
        }
    ]
    first_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": historical_input,
            "prompt_cache_key": "backend-http-bridge-full-replay",
            "stream": True,
        },
    )
    first_response = first_events[-1]["response"]
    assert first_response["id"] == "resp_backend_owner_1"

    alternate_account_id = await _import_account(
        async_client,
        "acc_backend_replay_alternate",
        "backend-replay-alternate@example.com",
    )
    alternate_account = await _get_account(alternate_account_id)
    alternate_chatgpt_account_id = cast(str, alternate_account.chatgpt_account_id)
    pause = await async_client.post(f"/api/accounts/{owner_account_id}/pause")
    assert pause.status_code == 200, pause.text

    retained_prior_output = first_response["output"][0]
    full_resend = [
        *historical_input,
        retained_prior_output,
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "second question"}],
        },
    ]
    stale_headers = {
        "session_id": "stale-session",
        "session-id": "stale-session-dash",
        "thread-id": "stale-thread",
        "x-codex-conversation-id": "stale-conversation",
        "x-codex-session-id": "stale-codex-session",
        "x-codex-turn-state": "http_turn_stale",
        "x-request-trace": "keep-me",
    }
    second_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": full_resend,
            "prompt_cache_key": "backend-http-bridge-full-replay",
            "previous_response_id": first_response["id"],
            "stream": True,
        },
        headers=stale_headers,
    )
    second_response = second_events[-1]["response"]
    assert second_response["id"] == "resp_backend_alternate_1"

    third_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "third question",
            "prompt_cache_key": "backend-http-bridge-full-replay",
            "previous_response_id": second_response["id"],
            "stream": True,
        },
    )
    assert third_events[-1]["response"]["id"] == "resp_backend_alternate_2"

    assert connected_account_ids == [owner_chatgpt_account_id, alternate_chatgpt_account_id]
    alternate_connect_headers = {
        key.lower(): value for key, value in connect_headers_by_account[alternate_chatgpt_account_id].items()
    }
    assert alternate_connect_headers["x-request-trace"] == "keep-me"
    assert (
        not {
            "session_id",
            "session-id",
            "thread-id",
            "x-codex-conversation-id",
            "x-codex-session-id",
            "x-codex-turn-state",
        }
        & alternate_connect_headers.keys()
    )
    assert len(owner_upstream.sent_text) == 1
    assert len(alternate_upstream.sent_text) == 2
    replay_payload = json.loads(alternate_upstream.sent_text[0])
    assert "previous_response_id" not in replay_payload
    assert replay_payload["input"] == full_resend
    follow_up_payload = json.loads(alternate_upstream.sent_text[1])
    assert follow_up_payload["previous_response_id"] == second_response["id"]
    assert degraded_reasons == []


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize("owner_status", [AccountStatus.PAUSED, AccountStatus.QUOTA_EXCEEDED])
@pytest.mark.parametrize(
    "replay_case",
    [
        "account-neutral",
        "file-pinned",
        "later-tool-search",
        "before-followup-tool-search",
        "retained-output-later-tool-search",
        "retained-output-missing-parallel-manifest",
        "later-developer",
        "unverified-prefix",
    ],
)
async def test_http_bridge_goal_followup_after_complete_tool_batch_leaves_unavailable_owner(
    async_client, app_instance, monkeypatch, path, owner_status, replay_case
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(async_client, "acc_goal_tool_owner", "goal-tool-owner@example.com")
    owner = await _get_account(owner_id)
    owner_upstream = _ClosingInterruptedCustomToolUpstreamWebSocket()
    replacement_upstream = _FakeBridgeUpstreamWebSocket("resp_goal_replacement")
    connected = []

    async def ensure_fresh(self, account, *, force=False, timeout_seconds):
        return account

    async def connect(headers, access_token, account_id_header, *, base_url=None, session=None):
        connected.append(account_id_header)
        return owner_upstream if account_id_header == owner.chatgpt_account_id else replacement_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    session_id = "goal-tool-followup-session"
    history = [{"role": "user", "content": [{"type": "input_text", "text": "Inspect the workspace"}]}]
    body = {"model": "gpt-5.1", "instructions": "Continue the diagnostic", "input": history, "stream": True}
    first = await _collect_sse_events(async_client, path, json_body=body, headers={"session_id": session_id})
    call = next(event["item"] for event in first if event["type"] == "response.output_item.done")
    service = get_proxy_service_for_app(app_instance)
    lookup = await service._durable_bridge.lookup_request_targets(
        session_key_kind="session_header",
        session_key_value=session_id,
        api_key_id=None,
        turn_state=None,
        session_header=session_id,
        previous_response_id=None,
    )
    assert lookup is not None
    assert lookup.latest_pending_tool_calls == {
        call["call_id"]: http_bridge_upstream_events_module.durable_tool_call_identity(call)
    }

    replacement_id = await _import_account(
        async_client, "acc_goal_tool_replacement", "goal-tool-replacement@example.com"
    )
    replacement = await _get_account(replacement_id)
    async with SessionLocal() as session:
        await session.execute(update(Account).where(Account.id == owner_id).values(status=owner_status))
        await session.commit()
    full_resend = [
        *history,
        call,
        {"type": "custom_tool_call_output", "call_id": call["call_id"], "output": "/workspace"},
        {
            "type": "message",
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": '<codex_internal_context source="goal">Continue the goal.</codex_internal_context>',
                }
            ],
        },
    ]
    if replay_case == "file-pinned":
        await service._pin_file_account("file_goal_owner", owner_id)
        fresh_content = full_resend[-1]["content"]
        assert isinstance(fresh_content, list)
        fresh_content.append({"type": "input_file", "file_id": "file_goal_owner"})
    if replay_case == "later-tool-search":
        full_resend.extend(
            [
                {"type": "tool_search_call", "call_id": "later-search", "status": "completed"},
                {"type": "tool_search_output", "call_id": "later-search", "status": "completed", "output": []},
            ]
        )
    if replay_case == "before-followup-tool-search":
        full_resend[-1:-1] = [
            {"type": "tool_search_call", "call_id": "mid-search", "status": "completed"},
            {"type": "tool_search_output", "call_id": "mid-search", "status": "completed", "output": []},
        ]
    if replay_case == "retained-output-later-tool-search":
        full_resend[-1:-1] = [
            {
                "type": "message",
                "role": "assistant",
                "phase": "final_answer",
                "status": "completed",
                "content": [{"type": "output_text", "text": "Completed initial inspection."}],
            }
        ]
        full_resend.extend(
            [
                {"type": "tool_search_call", "call_id": "later-search", "status": "completed"},
                {"type": "tool_search_output", "call_id": "later-search", "status": "completed", "output": []},
            ]
        )
    if replay_case == "retained-output-missing-parallel-manifest":
        assert lookup.latest_response_id is not None
        expected_manifest = {
            call["call_id"]: "custom_tool_call",
            "call_missing_parallel": "custom_tool_call",
        }
        async with SessionLocal() as session:
            await session.execute(
                update(HttpBridgeSessionRecord)
                .where(HttpBridgeSessionRecord.id == lookup.session_id)
                .values(
                    latest_pending_tool_calls_json=json.dumps(
                        {"response_id": lookup.latest_response_id, "calls": expected_manifest}
                    )
                )
            )
            await session.commit()
        updated_lookup = await service._durable_bridge.lookup_request_targets(
            session_key_kind="session_header",
            session_key_value=session_id,
            api_key_id=None,
            turn_state=None,
            session_header=session_id,
            previous_response_id=None,
        )
        assert updated_lookup is not None
        assert updated_lookup.latest_pending_tool_calls == expected_manifest
        full_resend[-1:-1] = [
            {
                "type": "message",
                "role": "assistant",
                "phase": "final_answer",
                "status": "completed",
                "content": [{"type": "output_text", "text": "Completed partial inspection."}],
            }
        ]
    if replay_case == "later-developer":
        full_resend.append({"role": "developer", "content": "Follow the late instruction"})
    if replay_case == "unverified-prefix":
        full_resend[0] = {"role": "user", "content": [{"type": "input_text", "text": "Tampered history prefix"}]}
    if replay_case != "account-neutral":
        rejected = await async_client.post(
            path, json={**body, "input": full_resend}, headers={"session_id": session_id}
        )
        assert connected == [owner.chatgpt_account_id]
        assert not replacement_upstream.sent_text
        assert rejected.status_code in (502, 503), rejected.text
        if replay_case == "unverified-prefix":
            after_lookup = await service._durable_bridge.lookup_request_targets(
                session_key_kind="session_header",
                session_key_value=session_id,
                api_key_id=None,
                turn_state=None,
                session_header=session_id,
                previous_response_id=None,
            )
            assert after_lookup is not None
            assert after_lookup.account_id == owner_id
        return
    second = await _collect_sse_events(
        async_client,
        path,
        json_body={**body, "input": full_resend},
        headers={"session_id": session_id},
    )
    assert second[-1]["response"]["id"] == "resp_goal_replacement_1"
    assert connected == [owner.chatgpt_account_id, replacement.chatgpt_account_id]
    assert len(owner_upstream.sent_text) == 1
    assert len(replacement_upstream.sent_text) == 1
    replay = json.loads(replacement_upstream.sent_text[0])
    assert "previous_response_id" not in replay
    assert replay["input"] == [{k: v for k, v in item.items() if k != "id"} for item in full_resend]
    third = await _collect_sse_events(
        async_client,
        path,
        json_body={
            **body,
            "input": [{"role": "user", "content": "Continue on the replacement"}],
            "previous_response_id": second[-1]["response"]["id"],
        },
        headers={"session_id": session_id},
    )
    assert third[-1]["response"]["id"] == "resp_goal_replacement_2"
    assert connected == [owner.chatgpt_account_id, replacement.chatgpt_account_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
async def test_http_bridge_goal_followup_second_recovery_retains_client_call_id(
    async_client, app_instance, monkeypatch, path
):
    class _CustomToolWithIdsUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
        def __init__(self, response_id_prefix: str, *, item_id: str, call_id: str) -> None:
            super().__init__(response_id_prefix)
            self._item_id = item_id
            self._call_id = call_id
            self._prefix = response_id_prefix
            self._call_turn = 0

        async def send_text(self, text: str) -> None:
            self.sent_text.append(text)
            self._call_turn += 1
            response_id = f"{self._prefix}_{self._call_turn}"
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": response_id, "object": "response", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.output_item.added",
                            "response_id": response_id,
                            "item": {
                                "id": self._item_id,
                                "type": "custom_tool_call",
                                "status": "in_progress",
                                "call_id": self._call_id,
                                "name": "shell",
                                "input": "",
                            },
                            "output_index": 0,
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.output_item.done",
                            "response_id": response_id,
                            "item": {
                                "id": self._item_id,
                                "type": "custom_tool_call",
                                "status": "completed",
                                "call_id": self._call_id,
                                "name": "shell",
                                "input": "pwd",
                            },
                            "output_index": 0,
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": response_id,
                                "object": "response",
                                "status": "completed",
                                "output": [],
                                "usage": {
                                    "input_tokens": 24,
                                    "output_tokens": 2,
                                    "total_tokens": 26,
                                    "input_tokens_details": {"cached_tokens": 20},
                                    "output_tokens_details": {"reasoning_tokens": 0},
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(_FakeUpstreamMessage("close", close_code=1000))

    _install_bridge_settings(monkeypatch, enabled=True)
    owner_1_id = await _import_account(async_client, "acc_goal_chain_1", "goal-chain-1@example.com")
    owner_1 = await _get_account(owner_1_id)
    assert owner_1.chatgpt_account_id is not None

    upstream_1 = _CustomToolWithIdsUpstreamWebSocket("resp_chain_1", item_id="ctc_1", call_id="call_1")
    upstream_2 = _CustomToolWithIdsUpstreamWebSocket("resp_chain_2", item_id="ctc_2", call_id="call_2")
    upstream_3 = _FakeBridgeUpstreamWebSocket("resp_chain_3")
    upstreams_by_account: dict[str, _FakeBridgeUpstreamWebSocket] = {
        owner_1.chatgpt_account_id: upstream_1,
    }
    connected: list[str] = []

    async def ensure_fresh(self, account, *, force=False, timeout_seconds):
        return account

    async def connect(headers, access_token, account_id_header, *, base_url=None, session=None):
        connected.append(account_id_header)
        return upstreams_by_account[account_id_header]

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)

    session_id = "goal-tool-second-recovery-session"
    history = [{"role": "user", "content": [{"type": "input_text", "text": "Inspect the workspace"}]}]
    body = {"model": "gpt-5.1", "instructions": "Continue the diagnostic", "input": history, "stream": True}

    first = await _collect_sse_events(async_client, path, json_body=body, headers={"session_id": session_id})
    call_1 = next(event["item"] for event in first if event["type"] == "response.output_item.done")
    assert call_1["id"] == "ctc_1"

    owner_2_id = await _import_account(async_client, "acc_goal_chain_2", "goal-chain-2@example.com")
    owner_2 = await _get_account(owner_2_id)
    assert owner_2.chatgpt_account_id is not None
    upstreams_by_account[owner_2.chatgpt_account_id] = upstream_2
    async with SessionLocal() as session:
        await session.execute(update(Account).where(Account.id == owner_1_id).values(status=AccountStatus.PAUSED))
        await session.commit()

    full_resend_1 = [
        *history,
        call_1,
        {"type": "custom_tool_call_output", "call_id": call_1["call_id"], "output": "/workspace"},
        {"role": "user", "content": [{"type": "input_text", "text": "First goal follow-up"}]},
    ]
    second = await _collect_sse_events(
        async_client,
        path,
        json_body={**body, "input": full_resend_1, "previous_response_id": first[-1]["response"]["id"]},
        headers={"session_id": session_id},
    )
    assert connected == [owner_1.chatgpt_account_id, owner_2.chatgpt_account_id]
    replay_1 = json.loads(upstream_2.sent_text[0])
    assert "previous_response_id" not in replay_1
    assert replay_1["input"] == [{k: v for k, v in item.items() if k != "id"} for item in full_resend_1]

    call_2 = next(event["item"] for event in second if event["type"] == "response.output_item.done")
    assert call_2["id"] == "ctc_2"
    second_response_id = second[-1]["response"]["id"]

    owner_3_id = await _import_account(async_client, "acc_goal_chain_3", "goal-chain-3@example.com")
    owner_3 = await _get_account(owner_3_id)
    assert owner_3.chatgpt_account_id is not None
    upstreams_by_account[owner_3.chatgpt_account_id] = upstream_3
    async with SessionLocal() as session:
        await session.execute(update(Account).where(Account.id == owner_2_id).values(status=AccountStatus.PAUSED))
        await session.commit()

    # Second recovery: client retains original call_1["id"] == "ctc_1" and references second_response_id.
    full_resend_2 = [
        *full_resend_1,
        call_2,
        {"type": "custom_tool_call_output", "call_id": call_2["call_id"], "output": "/workspace/src"},
        {"role": "user", "content": [{"type": "input_text", "text": "Second goal follow-up"}]},
    ]
    third = await _collect_sse_events(
        async_client,
        path,
        json_body={**body, "input": full_resend_2, "previous_response_id": second_response_id},
        headers={"session_id": session_id},
    )
    assert connected == [owner_1.chatgpt_account_id, owner_2.chatgpt_account_id, owner_3.chatgpt_account_id]
    replay_2 = json.loads(upstream_3.sent_text[0])
    assert "previous_response_id" not in replay_2
    assert replay_2["input"] == [{k: v for k, v in item.items() if k != "id"} for item in full_resend_2]
    assert third[-1]["response"]["id"] == "resp_chain_3_1"


@pytest.mark.asyncio
@pytest.mark.parametrize("include_refreshed_tool", [False, True])
async def test_http_bridge_turn_state_takeover_rechecks_full_resend(
    async_client, app_instance, monkeypatch, include_refreshed_tool
):
    _install_bridge_settings(monkeypatch, enabled=True)
    replacement_id = await _import_account(async_client, "acc_takeover_replay", "takeover-replay@example.com")
    replacement = await _get_account(replacement_id)
    service = get_proxy_service_for_app(app_instance)
    turn_state = "http_turn_refresh_replay_proof"
    history = [{"role": "user", "content": "Check the result"}]
    call = {"type": "custom_tool_call", "call_id": "call-old", "name": "echo", "input": "original"}
    new_call = {**call, "call_id": "call-new", "input": "refreshed"}
    full_resend = [*history, call, {"type": "custom_tool_call_output", "call_id": "call-old", "output": "ok"}]
    if include_refreshed_tool:
        full_resend.extend([new_call, {"type": "custom_tool_call_output", "call_id": "call-new", "output": "ok"}])
    full_resend.append({"role": "user", "content": "Continue the goal"})
    original = proxy_module.DurableBridgeLookup(
        session_id="durable-owner-takeover-replay",
        canonical_kind="turn_state",
        canonical_key=turn_state,
        api_key_scope="__anonymous__",
        account_id="acc_unavailable_owner",
        owner_instance_id="remote-owner",
        owner_epoch=1,
        lease_expires_at=None,
        state=HttpBridgeSessionState.ACTIVE,
        latest_turn_state=turn_state,
        latest_response_id="resp_owner_anchor",
        latest_input_item_count=len(history),
        latest_input_full_fingerprint=proxy_module._fingerprint_input_items(history),
        latest_pending_tool_calls={
            "call-old": "custom_tool_call",
            **({"call-new": "custom_tool_call"} if include_refreshed_tool else {}),
        },
    )
    refreshed = replace(
        original,
        owner_instance_id=None,
        latest_pending_tool_calls={"call-old": "custom_tool_call", "call-new": "custom_tool_call"},
    )
    upstream = _FakeBridgeUpstreamWebSocket("resp_refreshed_takeover")
    looked_up = []
    attempted = []

    async def lookup(**kwargs):
        assert kwargs["turn_state"] == turn_state
        looked_up.append(turn_state)
        return original if len(looked_up) == 1 else refreshed

    async def can_forward(lookup):
        return lookup is original

    get_or_create = service._get_or_create_http_bridge_session

    async def create(key, **kwargs):
        attempted.append((kwargs["durable_lookup"], kwargs["preferred_account_id"]))
        if len(attempted) == 1:
            return proxy_module._HTTPBridgeOwnerForward("remote-owner", "http://unused", key)
        if len(attempted) == 2:
            assert kwargs["allow_bootstrap_owner_rebind"] is True
            raise proxy_module.ProxyResponseError(
                502, proxy_module.openai_error("previous_response_owner_unavailable", "Owner unavailable")
            )
        return await get_or_create(key, **kwargs)

    async def forward(**kwargs):
        if kwargs["payload"].previous_response_id is not None:
            pytest.fail("expected a full resend without an anchor")
        raise proxy_module.ProxyResponseError(
            502, proxy_module.openai_error("bridge_owner_unreachable", "Owner unreachable")
        )
        yield ""  # pragma: no cover

    async def ensure_fresh(self, account, *, force=False, timeout_seconds=None):
        return account

    async def connect(headers, access_token, account_id_header, **kwargs):
        assert account_id_header == replacement.chatgpt_account_id
        return upstream

    monkeypatch.setattr(service._durable_bridge, "lookup_request_targets", lookup)
    monkeypatch.setattr(service, "_http_bridge_can_forward_to_active_owner", can_forward)
    monkeypatch.setattr(service, "_get_or_create_http_bridge_session", create)
    monkeypatch.setattr(service, "_forward_http_bridge_request_to_owner", forward)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)

    response = await async_client.post(
        "/v1/responses",
        json={"model": "gpt-5.1", "instructions": "Continue", "input": full_resend},
        headers={"x-codex-turn-state": turn_state},
    )
    assert looked_up == [turn_state, turn_state]
    assert attempted[0][0] is original
    assert attempted[1] == (refreshed, refreshed.account_id)
    if not include_refreshed_tool:
        assert response.status_code == 502, response.text
        assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
        assert len(attempted) == 2
        assert not upstream.sent_text
        return
    assert response.status_code == 200, response.text
    assert response.json()["id"] == "resp_refreshed_takeover_1"
    assert attempted[2:] == [(None, None)]
    replay = json.loads(upstream.sent_text[0])
    assert "previous_response_id" not in replay
    assert replay["input"] == full_resend


@pytest.mark.asyncio
async def test_http_bridge_owner_forward_failure_preserves_client_history_checkpoint_for_next_resend(
    async_client, app_instance, monkeypatch
):
    from sqlalchemy import select

    from app.db.models import HttpBridgeSessionRecord

    _install_bridge_settings(monkeypatch, enabled=True)
    replacement_id = await _import_account(async_client, "acc_fwd_checkpoint", "fwd-checkpoint@example.com")
    replacement = await _get_account(replacement_id)
    service = get_proxy_service_for_app(app_instance)
    turn_state = "http_turn_fwd_checkpoint_proof"
    history = [{"role": "user", "content": "Inspect workspace"}]
    call_1 = {
        "id": "ctc_client_1",
        "type": "custom_tool_call",
        "call_id": "call-old",
        "name": "echo",
        "input": "original",
    }
    full_resend_1 = [
        *history,
        call_1,
        {"type": "custom_tool_call_output", "call_id": "call-old", "output": "ok"},
        {"role": "user", "content": "Continue the goal"},
    ]
    call_2 = {
        "id": "ctc_client_2",
        "type": "custom_tool_call",
        "call_id": "call-next",
        "name": "echo",
        "input": "next",
    }

    class _ToolThenCompleteUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            self.sent_text.append(text)
            turn = len(self.sent_text)
            response_id = f"resp_fwd_checkpoint_{turn}"
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": response_id, "object": "response", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            if turn == 1:
                await self._messages.put(
                    _FakeUpstreamMessage(
                        "text",
                        text=json.dumps(
                            {
                                "type": "response.output_item.done",
                                "response_id": response_id,
                                "item": call_2,
                                "output_index": 0,
                            },
                            separators=(",", ":"),
                        ),
                    )
                )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": response_id,
                                "object": "response",
                                "status": "completed",
                                "output": [],
                                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )

    original = proxy_module.DurableBridgeLookup(
        session_id="durable-owner-fwd-checkpoint",
        canonical_kind="turn_state",
        canonical_key=turn_state,
        api_key_scope="__anonymous__",
        account_id="acc_unavailable_owner",
        owner_instance_id="remote-owner",
        owner_epoch=1,
        lease_expires_at=None,
        state=HttpBridgeSessionState.ACTIVE,
        latest_turn_state=turn_state,
        latest_response_id="resp_owner_anchor",
        latest_input_item_count=len(history),
        latest_input_full_fingerprint=proxy_module._fingerprint_input_items(history),
        latest_pending_tool_calls={"call-old": "custom_tool_call"},
    )
    upstream = _ToolThenCompleteUpstreamWebSocket("resp_fwd_checkpoint")
    attempted = []
    use_real_lookup = False

    real_lookup = service._durable_bridge.lookup_request_targets

    async def lookup(**kwargs):
        if use_real_lookup:
            return await real_lookup(**kwargs)
        return original

    async def can_forward(lookup_row):
        return lookup_row is original

    get_or_create = service._get_or_create_http_bridge_session

    async def create(key, **kwargs):
        attempted.append((kwargs["durable_lookup"], kwargs["preferred_account_id"]))
        if len(attempted) == 1:
            return proxy_module._HTTPBridgeOwnerForward("remote-owner", "http://unused", key)
        if len(attempted) == 2:
            raise proxy_module.ProxyResponseError(
                502, proxy_module.openai_error("previous_response_owner_unavailable", "Owner unavailable")
            )
        return await get_or_create(key, **kwargs)

    async def forward(**kwargs):
        raise proxy_module.ProxyResponseError(
            502, proxy_module.openai_error("bridge_owner_unreachable", "Owner unreachable")
        )
        yield ""  # pragma: no cover

    async def ensure_fresh(self, account, *, force=False, timeout_seconds):
        return account

    async def connect(headers, access_token, account_id_header, **kwargs):
        assert account_id_header == replacement.chatgpt_account_id
        return upstream

    monkeypatch.setattr(service._durable_bridge, "lookup_request_targets", lookup)
    monkeypatch.setattr(service, "_http_bridge_can_forward_to_active_owner", can_forward)
    monkeypatch.setattr(service, "_get_or_create_http_bridge_session", create)
    monkeypatch.setattr(service, "_forward_http_bridge_request_to_owner", forward)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)

    first_takeover = await async_client.post(
        "/v1/responses",
        json={"model": "gpt-5.1", "instructions": "Continue", "input": full_resend_1},
        headers={"x-codex-turn-state": turn_state},
    )
    assert first_takeover.status_code == 200, first_takeover.text
    takeover_response_id = first_takeover.json()["id"]
    assert takeover_response_id == "resp_fwd_checkpoint_1"
    replay_1 = json.loads(upstream.sent_text[0])
    assert replay_1["input"] == [{k: v for k, v in item.items() if k != "id"} for item in full_resend_1]

    async with SessionLocal() as db:
        session_row = await db.scalar(
            select(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.latest_response_id == takeover_response_id)
        )
        assert session_row is not None
        assert session_row.latest_input_item_count == len(full_resend_1)
        assert session_row.latest_input_full_fingerprint == proxy_module._fingerprint_input_items(full_resend_1)

    # Next full resend with the original tool-call item ID still matches the stored prefix.
    use_real_lookup = True
    full_resend_2 = [
        *full_resend_1,
        call_2,
        {"type": "custom_tool_call_output", "call_id": "call-next", "output": "done"},
        {"role": "user", "content": "Finish"},
    ]
    second_followup = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Continue",
            "input": full_resend_2,
            "previous_response_id": takeover_response_id,
        },
    )
    assert second_followup.status_code == 200, second_followup.text
    assert second_followup.json()["id"] == "resp_fwd_checkpoint_2"
    anchored_delta = json.loads(upstream.sent_text[1])
    assert anchored_delta["previous_response_id"] == takeover_response_id
    assert anchored_delta["input"] == full_resend_2[len(full_resend_1) :]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_late_developer", [True, False])
async def test_internal_bridge_forward_preserves_hoisted_positions_for_owner_replay_proof(
    async_client, app_instance, monkeypatch, with_late_developer
):
    from app.core.config.settings import get_settings
    from app.modules.proxy.http_bridge_forwarding import HTTPBridgeForwardContext, build_owner_forward_headers

    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(async_client, "acc_fwd_hoist_owner", "fwd-hoist-owner@example.com")
    owner = await _get_account(owner_id)
    owner_upstream = _ClosingInterruptedCustomToolUpstreamWebSocket()
    replacement_upstream = _FakeBridgeUpstreamWebSocket("resp_fwd_hoist_replacement")
    connected = []

    async def ensure_fresh(self, account, *, force=False, timeout_seconds):
        return account

    async def connect(headers, access_token, account_id_header, *, base_url=None, session=None):
        connected.append(account_id_header)
        return owner_upstream if account_id_header == owner.chatgpt_account_id else replacement_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)

    session_id = f"fwd-hoist-session-{with_late_developer}"
    history = [{"role": "user", "content": [{"type": "input_text", "text": "Inspect the workspace"}]}]
    first = await _collect_sse_events(
        async_client,
        "/v1/responses",
        json_body={"model": "gpt-5.1", "instructions": "Continue the diagnostic", "input": history, "stream": True},
        headers={"session_id": session_id},
    )
    call = next(event["item"] for event in first if event["type"] == "response.output_item.done")

    replacement_id = await _import_account(
        async_client, "acc_fwd_hoist_replacement", "fwd-hoist-replacement@example.com"
    )
    replacement = await _get_account(replacement_id)
    async with SessionLocal() as session:
        await session.execute(update(Account).where(Account.id == owner_id).values(status=AccountStatus.QUOTA_EXCEEDED))
        await session.commit()

    full_resend = [
        *history,
        call,
        {"type": "custom_tool_call_output", "call_id": call["call_id"], "output": "/workspace"},
        {"role": "user", "content": [{"type": "input_text", "text": "Continue the goal."}]},
    ]
    if with_late_developer:
        full_resend.append({"role": "developer", "content": "Follow the late instruction"})

    origin_payload = proxy_module.ResponsesRequest.model_validate(
        {
            "model": "gpt-5.1",
            "instructions": "Continue the diagnostic",
            "input": full_resend,
            "stream": True,
        }
    )
    if with_late_developer:
        assert origin_payload._codex_lb_hoisted_instruction_positions == (4,)
    else:
        assert origin_payload._codex_lb_hoisted_instruction_positions == ()

    current_instance = get_settings().http_responses_session_bridge_instance_id
    forward_context = HTTPBridgeForwardContext(
        origin_instance="origin-peer",
        target_instance=current_instance,
        codex_session_affinity=True,
        downstream_turn_state=None,
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key=session_id,
        hoisted_instruction_positions=origin_payload._codex_lb_hoisted_instruction_positions,
    )
    forward_body = origin_payload.model_dump_for_forwarding()
    forward_headers = build_owner_forward_headers(
        headers={"x-request-id": "req-fwd-hoist", "session_id": session_id},
        payload=origin_payload,
        context=forward_context,
    )

    forwarded_response = await async_client.post(
        "/internal/bridge/responses",
        json=forward_body,
        headers=forward_headers,
    )
    if with_late_developer:
        assert forwarded_response.status_code in (502, 503), forwarded_response.text
        assert connected == [owner.chatgpt_account_id]
        assert not replacement_upstream.sent_text
    else:
        assert forwarded_response.status_code == 200, forwarded_response.text
        assert '"type":"response.completed"' in forwarded_response.text
        assert connected == [owner.chatgpt_account_id, replacement.chatgpt_account_id]
        replay = json.loads(replacement_upstream.sent_text[0])
        assert "previous_response_id" not in replay
        assert replay["input"] == [{k: v for k, v in item.items() if k != "id"} for item in full_resend]


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_declines_cross_account_anchor_and_settles(
    async_client, app_instance, monkeypatch
):
    """A restored durable anchor owned by another account must not be injected.

    The durable record still names the owner account, but the owner is out of the
    rotation so the bridge session is created on another account. Replaying the
    owner's ``previous_response_id`` there would send an anchor upstream cannot
    resolve with the history trimmed away: upstream never emits
    ``response.created`` and the per-bridge response-create gate wedges. The turn
    must go upstream as a full-history resend instead, and it must settle.
    """

    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_cross_account_anchor_owner",
        "cross-account-anchor-owner@example.com",
    )
    serving_account_id = await _import_account(
        async_client,
        "acc_cross_account_anchor_serving",
        "cross-account-anchor-serving@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    serving_account = await _get_account(serving_account_id)
    serving_chatgpt_account_id = cast(str, serving_account.chatgpt_account_id)
    serving_upstream = _AccountScopedAnchorUpstreamWebSocket("resp_cross_account_serving")
    service = get_proxy_service_for_app(app_instance)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        assert account_id_header == serving_chatgpt_account_id
        return serving_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    # The durable owner account left the rotation, so selection lands on the
    # other account while the restored durable record still names the owner.
    pause = await async_client.post(f"/api/accounts/{owner_account_id}/pause")
    assert pause.status_code == 200, pause.text

    stored_input: list[proxy_module.JsonValue] = [
        {"role": "user", "content": [{"type": "input_text", "text": "first question"}]},
    ]

    def _durable_record(
        *,
        account_id: str,
        latest_response_id: str,
        stored_items: list[proxy_module.JsonValue],
    ) -> proxy_module.DurableBridgeLookup:
        return proxy_module.DurableBridgeLookup(
            session_id="durable-cross-account-anchor",
            canonical_kind="prompt_cache",
            canonical_key="cross-account-anchor-cache-key",
            api_key_scope="__anonymous__",
            account_id=account_id,
            owner_instance_id=None,
            owner_epoch=1,
            lease_expires_at=None,
            state=HttpBridgeSessionState.ACTIVE,
            latest_turn_state=None,
            latest_response_id=latest_response_id,
            latest_input_item_count=len(stored_items),
            latest_input_full_fingerprint=proxy_module._fingerprint_input_items(stored_items),
        )

    durable_record = _durable_record(
        account_id=owner_account.id,
        latest_response_id="resp_cross_account_owner_1",
        stored_items=stored_input,
    )

    async def fake_lookup_request_targets(**kwargs):
        del kwargs
        return durable_record

    monkeypatch.setattr(service._durable_bridge, "lookup_request_targets", fake_lookup_request_targets)

    # Compaction-shaped follow-up: the stored prefix still matches, but the
    # suffix carries no prior assistant output, so the account-neutral fresh
    # resend projection is unavailable and the restored durable anchor is the
    # only continuity candidate the session-level injection can reach for.
    compacted_resend: list[proxy_module.JsonValue] = [
        *stored_input,
        {"role": "user", "content": [{"type": "input_text", "text": "second question"}]},
    ]
    session_id = "cross-account-anchor-session"
    first_events, first_headers = await asyncio.wait_for(
        _collect_sse_events_with_headers(
            async_client,
            "/backend-api/codex/responses",
            json_body={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": compacted_resend,
                "stream": True,
            },
            headers={"session_id": session_id},
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    _assert_created_text_delta_completed(first_events)
    turn_state = first_headers["x-codex-turn-state"]

    assert len(serving_upstream.sent_text) == 1
    resend_payload = json.loads(serving_upstream.sent_text[0])
    assert "previous_response_id" not in resend_payload
    assert resend_payload["input"] == compacted_resend

    bridge_session = next(
        candidate for candidate in service._http_bridge_sessions.values() if candidate.account.id == serving_account.id
    )
    assert bridge_session.codex_session is True
    # The turn settled on the serving account, so the gate is free and the
    # session anchor is now owned by the account that actually created it.
    assert bridge_session.response_create_gate.locked() is False
    assert bridge_session.last_completed_response_id == "resp_cross_account_serving_1"
    assert bridge_session.last_completed_response_account_id == serving_account.id

    # Same-account continuity is untouched: once the durable record names the
    # account that actually created the response, the very next turn anchors on
    # it instead of resending the whole history.
    durable_record = _durable_record(
        account_id=serving_account.id,
        latest_response_id="resp_cross_account_serving_1",
        stored_items=compacted_resend,
    )
    second_events = await asyncio.wait_for(
        _collect_sse_events(
            async_client,
            "/backend-api/codex/responses",
            json_body={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": [
                    *compacted_resend,
                    {
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "OK"}],
                    },
                    {"role": "user", "content": [{"type": "input_text", "text": "third question"}]},
                ],
                "stream": True,
            },
            headers={"session_id": session_id, "x-codex-turn-state": turn_state},
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    _assert_created_text_delta_completed(second_events)
    assert len(serving_upstream.sent_text) == 2
    follow_up_payload = json.loads(serving_upstream.sent_text[1])
    assert follow_up_payload["previous_response_id"] == "resp_cross_account_serving_1"
    assert bridge_session.response_create_gate.locked() is False


@pytest.mark.asyncio
async def test_backend_responses_projects_retained_encrypted_reasoning_before_replaying_to_available_account(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_account_id = await _import_account(
        async_client,
        "acc_backend_encrypted_owner",
        "backend-encrypted-owner@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    owner_chatgpt_account_id = cast(str, owner_account.chatgpt_account_id)
    owner_upstream = _ClosingBridgeUpstreamWebSocket("resp_backend_encrypted_owner")
    alternate_upstream = _FakeBridgeUpstreamWebSocket("resp_backend_encrypted_alternate")
    connected_account_ids: list[str] = []
    degraded_reasons: list[str] = []

    async def fake_ensure_fresh_with_budget(self, account, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return account

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connected_account_ids.append(account_id_header)
        if account_id_header == owner_chatgpt_account_id:
            return owner_upstream
        return alternate_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(load_balancer_module, "set_degraded", degraded_reasons.append)

    historical_input = [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "first question"}],
        }
    ]
    first_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": historical_input,
            "prompt_cache_key": "backend-http-bridge-encrypted-replay",
            "stream": True,
        },
    )
    first_response = first_events[-1]["response"]

    alternate_account_id = await _import_account(
        async_client,
        "acc_backend_encrypted_alternate",
        "backend-encrypted-alternate@example.com",
    )
    alternate_account = await _get_account(alternate_account_id)
    alternate_chatgpt_account_id = cast(str, alternate_account.chatgpt_account_id)
    pause = await async_client.post(f"/api/accounts/{owner_account_id}/pause")
    assert pause.status_code == 200, pause.text

    full_resend = [
        *historical_input,
        {
            "type": "reasoning",
            "id": "rs_owner_scoped",
            "encrypted_content": "owner-scoped-ciphertext",
            "summary": [],
            "internal_chat_message_metadata_passthrough": {"turn_id": "turn-owner"},
        },
        {
            "type": "web_search_call",
            "id": "ws_owner_scoped",
            "action": {"type": "search", "query": "portable result"},
            "status": "completed",
            "internal_chat_message_metadata_passthrough": {"turn_id": "turn-owner"},
        },
        first_response["output"][0],
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "second question"}],
        },
    ]
    second_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": full_resend,
            "prompt_cache_key": "backend-http-bridge-encrypted-replay",
            "previous_response_id": first_response["id"],
            "stream": True,
        },
    )

    assert second_events[-1]["response"]["id"] == "resp_backend_encrypted_alternate_1"
    assert connected_account_ids == [owner_chatgpt_account_id, alternate_chatgpt_account_id]
    assert len(owner_upstream.sent_text) == 1
    assert len(alternate_upstream.sent_text) == 1
    replay_payload = json.loads(alternate_upstream.sent_text[0])
    assert "previous_response_id" not in replay_payload
    assert all(item.get("type") not in {"reasoning", "web_search_call"} for item in replay_payload["input"])
    assert all("id" not in item for item in replay_payload["input"])
    assert "encrypted_content" not in alternate_upstream.sent_text[0]
    assert degraded_reasons == []


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_reuses_derived_prompt_cache_key_when_client_omits_it(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(async_client, "acc_http_bridge_derived", "http-bridge-derived@example.com")
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return fake_upstream

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    payload = {
        "model": "gpt-5.1",
        "instructions": "Return exactly OK.",
        "input": "same-first-user-input",
    }
    first = await async_client.post("/v1/responses", json=payload)
    second = await async_client.post("/v1/responses", json=payload)

    assert first.status_code == 200
    assert second.status_code == 200
    assert connect_count == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_terminal_release_admits_second_session_before_idle_ttl(
    async_client,
    app_instance,
    monkeypatch,
):
    app_settings = _make_app_settings(enabled=True).model_copy(
        update={
            "proxy_account_stream_limit": 1,
            "proxy_account_stream_recovery_reserve": 0,
        }
    )
    _install_proxy_settings(
        monkeypatch,
        app_settings=app_settings,
        dashboard_settings=_make_dashboard_settings(),
    )
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_idle_release",
        "http-bridge-idle-release@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    upstreams = deque([_FakeBridgeUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket()])

    async def fake_select_account_with_budget(*_args: object, **_kwargs: object) -> AccountSelection:
        lease = await service._load_balancer.acquire_account_lease(account.id, kind="stream")
        if lease is None:
            return AccountSelection(
                account=None,
                error_message="Account stream capacity is exhausted; wait for active streams to finish.",
                error_code="account_stream_cap",
            )
        return AccountSelection(account=account, error_message=None, lease=lease)

    async def fake_ensure_fresh_with_budget(
        _self: object,
        target: Account,
        **_kwargs: object,
    ) -> Account:
        return target

    async def fake_connect_responses_websocket(*_args: object, **_kwargs: object) -> _FakeBridgeUpstreamWebSocket:
        return upstreams.popleft()

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = {
        "model": "gpt-5.1",
        "instructions": "Return exactly OK.",
        "input": "release the idle stream lease",
    }
    first = await async_client.post("/v1/responses", json=payload, headers={"session_id": "idle-release-a"})
    assert first.status_code == 200
    assert await service._load_balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)

    second = await async_client.post("/v1/responses", json=payload, headers={"session_id": "idle-release-b"})
    assert second.status_code == 200
    assert await service._load_balancer.account_pressure_snapshot(account.id) == (0, 0, 0.0)
    assert not upstreams
    assert len(service._http_bridge_sessions) == 2
    assert all(not session.closed for session in service._http_bridge_sessions.values())
    assert all(session.idle_ttl_seconds >= 900.0 for session in service._http_bridge_sessions.values())


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_prefers_session_header_for_isolation(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_session_key",
        "http-bridge-session-key@example.com",
    )
    account = await _get_account(account_id)
    upstreams = [_FakeBridgeUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket()]
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        upstream = upstreams[connect_count]
        connect_count += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = {
        "model": "gpt-5.1",
        "instructions": "Return exactly OK.",
        "input": "same-first-user-input",
    }
    first = await async_client.post("/v1/responses", json=payload, headers={"session_id": "session-a"})
    second = await async_client.post("/v1/responses", json=payload, headers={"session_id": "session-b"})

    assert first.status_code == 200
    assert second.status_code == 200
    assert connect_count == 2


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_retries_once_when_upstream_closes_before_response_created(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(async_client, "acc_http_bridge_retry", "http-bridge-retry@example.com")
    account = await _get_account(account_id)
    upstreams = [_PrecreatedCloseUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket()]
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        upstream = upstreams[connect_count]
        connect_count += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "retry-me",
            "prompt_cache_key": "retry-key",
        },
    )

    assert response.status_code == 200
    assert connect_count == 2


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_retries_unanchored_request_when_upstream_never_acknowledges_response_create(
    async_client,
    monkeypatch,
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
    )
    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_STUCK_GATE_RETIRE_AFTER_SECONDS", 0.01)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_missing_created_retry",
        "http-bridge-missing-created-retry@example.com",
    )
    account = await _get_account(account_id)
    silent_upstream = _SilentUpstreamWebSocket()
    recovered_upstream = _FakeBridgeUpstreamWebSocket()
    upstreams = [silent_upstream, recovered_upstream]
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        upstream = upstreams[connect_count]
        connect_count += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    response = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "retry missing response.created",
                "prompt_cache_key": "missing-created-retry-key",
            },
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    assert response.status_code == 200
    assert connect_count == 2
    assert silent_upstream.closed is True
    assert len(silent_upstream.sent_text) == 1
    assert len(recovered_upstream.sent_text) == 1
    assert silent_upstream.sent_text == recovered_upstream.sent_text


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_retries_precreated_server_overload(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_server_overload",
        "http-bridge-server-overload@example.com",
    )
    account = await _get_account(account_id)
    upstreams = [_PrecreatedOverloadUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket()]
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        upstream = upstreams[connect_count]
        connect_count += 1
        return upstream

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "retry-overload",
            "prompt_cache_key": "server-overload-retry-key",
            "stream": True,
        },
    )

    _assert_created_text_delta_completed(events)
    assert events[-1]["response"]["id"] == "resp_bridge_1"
    assert connect_count == 2


_HOSTED_SCREENSHOT_TURN: list[dict[str, Any]] = [
    {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
    {"type": "computer_call", "call_id": "call-screenshot", "action": {"type": "screenshot"}},
    {
        "type": "computer_call_output",
        "call_id": "call-screenshot",
        "output": {"type": "computer_screenshot", "image_url": "data:image/png;base64," + "A" * 256},
    },
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_input", "names_hosted_screenshot"),
    [
        ([{"role": "user", "content": [{"type": "input_text", "text": "x" * 256}]}], False),
        # Slimming leaves a hosted computer screenshot in place, so the error names it (#1950).
        (_HOSTED_SCREENSHOT_TURN, True),
    ],
    ids=["text", "hosted-screenshot"],
)
async def test_v1_responses_http_bridge_rejects_oversized_response_create_before_upstream(
    async_client,
    monkeypatch,
    tmp_path,
    request_input,
    names_hosted_screenshot,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    monkeypatch.setattr(proxy_module, "_UPSTREAM_RESPONSE_CREATE_WARN_BYTES", 64)
    monkeypatch.setattr(proxy_module, "_UPSTREAM_RESPONSE_CREATE_MAX_BYTES", 128)
    monkeypatch.setattr(proxy_module, "_OVERSIZED_RESPONSE_CREATE_DUMP_DIR", tmp_path)

    async def fail_get_or_create_http_bridge_session(self, *args, **kwargs):
        del self, args, kwargs
        raise AssertionError("oversized response.create must fail before upstream bridge session allocation")

    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_get_or_create_http_bridge_session",
        fail_get_or_create_http_bridge_session,
    )

    request_json = {
        "model": "gpt-5.1",
        "instructions": "Return exactly OK.",
        "input": request_input,
        "prompt_cache_key": "oversized-http-bridge",
    }

    response = await async_client.post("/v1/responses", json=request_json)

    assert response.status_code == 400
    payload = response.json()
    assert payload["error"]["code"] == "payload_too_large"
    assert payload["error"]["type"] == "invalid_request_error"
    assert payload["error"]["param"] == "input"
    assert "response.create is too large for upstream websocket" in payload["error"]["message"]
    screenshot_note = "a hosted computer screenshot (computer_call_output with a computer_screenshot output)"
    assert (screenshot_note in payload["error"]["message"]) is names_hosted_screenshot

    meta_files = list(tmp_path.glob("*.meta.json"))
    assert len(meta_files) == 1
    meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
    assert meta["reason"]["error_code"] == "payload_too_large"
    assert meta["request"]["transport"] == "http"
    assert meta["request"]["request_text_bytes"] > 128

    duplicate_response = await async_client.post("/v1/responses", json=request_json)
    assert duplicate_response.status_code == 400
    assert len(list(tmp_path.glob("*.response-create.json.gz"))) == 1
    assert len(list(tmp_path.glob("*.meta.json"))) == 1

    meta_files[0].unlink()
    orphan_retry_response = await async_client.post("/v1/responses", json=request_json)
    assert orphan_retry_response.status_code == 400
    complete_pairs = [
        dump_path
        for dump_path in tmp_path.glob("*.response-create.json.gz")
        if (tmp_path / f"{dump_path.name[: -len('.response-create.json.gz')]}.meta.json").exists()
    ]
    assert complete_pairs


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_slims_historical_inline_artifacts_and_succeeds(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    monkeypatch.setattr(proxy_module, "_UPSTREAM_RESPONSE_CREATE_WARN_BYTES", 64)
    monkeypatch.setattr(proxy_module, "_UPSTREAM_RESPONSE_CREATE_MAX_BYTES", 640)
    account_id = await _import_account(async_client, "acc_http_bridge_slim", "http-bridge-slim@example.com")
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "old turn"}]},
                {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "data:image/png;base64," + ("A" * 1500),
                },
                {"role": "assistant", "content": [{"type": "output_text", "text": "done"}]},
                {"role": "user", "content": [{"type": "input_text", "text": "ping"}]},
            ],
            "prompt_cache_key": "slim-http-bridge",
        },
    )

    assert response.status_code == 200
    sent_payload = json.loads(fake_upstream.sent_text[0])
    assert sent_payload["input"][-1]["content"][0]["text"] == "ping"
    assert "data:image/" not in json.dumps(sent_payload["input"], ensure_ascii=True)
    assert "historical tool output" in json.dumps(sent_payload["input"], ensure_ascii=True)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_does_not_evict_active_session_when_pool_is_full(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, max_sessions=1)
    account_id = await _import_account(async_client, "acc_http_bridge_capacity", "http-bridge-capacity@example.com")
    service = get_proxy_service_for_app(app_instance)
    account = await _get_account(account_id)
    hanging_upstream = _CreatedOnlyUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return hanging_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    first_payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input="hold-open",
        prompt_cache_key="active-session-a",
    )
    first_affinity = proxy_module._sticky_key_for_responses_request(
        first_payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    first_key = proxy_module._make_http_bridge_session_key(
        first_payload,
        headers={},
        affinity=first_affinity,
        api_key=None,
        request_id="req_a",
    )
    first_session = await service._get_or_create_http_bridge_session(
        first_key,
        headers={},
        affinity=first_affinity,
        api_key=None,
        request_model="gpt-5.1",
        idle_ttl_seconds=120.0,
        max_sessions=1,
    )
    async with first_session.pending_lock:
        first_session.pending_requests.append(
            proxy_module._WebSocketRequestState(
                request_id="req-active",
                model="gpt-5.1",
                service_tier=None,
                reasoning_effort=None,
                api_key_reservation=None,
                started_at=time.monotonic(),
                awaiting_response_created=True,
                response_create_gate_acquired=True,
                event_queue=asyncio.Queue(),
                transport="http",
            )
        )
    second_payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input="new-session",
        prompt_cache_key="active-session-b",
    )
    second_affinity = proxy_module._sticky_key_for_responses_request(
        second_payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    second_key = proxy_module._make_http_bridge_session_key(
        second_payload,
        headers={},
        affinity=second_affinity,
        api_key=None,
        request_id="req_b",
    )
    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await service._get_or_create_http_bridge_session(
            second_key,
            headers={},
            affinity=second_affinity,
            api_key=None,
            request_model="gpt-5.1",
            idle_ttl_seconds=120.0,
            max_sessions=1,
        )
    exc = exc_info.value
    assert exc.status_code == 429
    assert hanging_upstream.closed is False
    await service._close_http_bridge_session(first_session)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_times_out_queued_request_on_bounded_startup_gate_wait(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        max_sessions=1,
        # Queued HTTP bridge requests have already claimed the bridge queue slot,
        # so we still wait for the per-session response-create gate, but only
        # until the bounded startup timeout.
        admission_wait_timeout_seconds=0.01,
    )
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_queued_capacity",
        "http-bridge-queued@example.com",
    )
    service = get_proxy_service_for_app(app_instance)
    account = await _get_account(account_id)
    hanging_upstream = _SilentUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return hanging_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first_payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input="queued-session",
        prompt_cache_key="queued-session-a",
    )
    first_affinity = proxy_module._sticky_key_for_responses_request(
        first_payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    first_key = proxy_module._make_http_bridge_session_key(
        first_payload,
        headers={},
        affinity=first_affinity,
        api_key=None,
        request_id="req_queue_a",
    )
    first_session = await service._get_or_create_http_bridge_session(
        first_key,
        headers={},
        affinity=first_affinity,
        api_key=None,
        request_model="gpt-5.1",
        idle_ttl_seconds=120.0,
        max_sessions=1,
    )

    await first_session.response_create_gate.acquire()
    request_state, text_data = service._prepare_http_bridge_request(
        first_payload,
        {},
        api_key=None,
        api_key_reservation=None,
    )
    request_state.transport = "http"
    submit_task = asyncio.create_task(
        service._submit_http_bridge_request(
            first_session,
            request_state=request_state,
            text_data=text_data,
            queue_limit=8,
        )
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0.05)
    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await asyncio.wait_for(submit_task, timeout=0.2)
    exc = exc_info.value
    assert exc.status_code == 429
    assert exc.payload["error"]["code"] == "response_create_gate_timeout"
    assert exc.payload["error"]["type"] == "rate_limit_error"

    assert await service._http_bridge_pending_count(first_session) == 0
    async with first_session.pending_lock:
        assert list(first_session.pending_requests) == []
        assert first_session.queued_request_count == 0

    first_session.response_create_gate.release()
    await service._close_http_bridge_session(first_session)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_gate_wait_is_clamped_to_remaining_budget(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        max_sessions=1,
        admission_wait_timeout_seconds=5.0,
    )
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_budget_clamp",
        "http-bridge-budget-clamp@example.com",
    )
    service = get_proxy_service_for_app(app_instance)
    account = await _get_account(account_id)
    hanging_upstream = _SilentUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return hanging_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input="budget-clamp-session",
        prompt_cache_key="budget-clamp-session-a",
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload,
        headers={},
        affinity=affinity,
        api_key=None,
        request_id="req_budget_clamp_a",
    )
    session = await service._get_or_create_http_bridge_session(
        key,
        headers={},
        affinity=affinity,
        api_key=None,
        request_model="gpt-5.1",
        idle_ttl_seconds=120.0,
        max_sessions=1,
    )

    await session.response_create_gate.acquire()
    request_state, text_data = service._prepare_http_bridge_request(
        payload,
        {},
        api_key=None,
        api_key_reservation=None,
    )
    request_state.transport = "http"
    # Age the request so only ~0.2s of the bridge request budget remains:
    # the gate wait must be clamped to that tail, not run the full 5s
    # admission timeout past the budget.
    budget_seconds = proxy_module._http_bridge_request_budget_seconds(proxy_module.get_settings())
    request_state.started_at = time.monotonic() - (budget_seconds - 0.2)

    started = time.monotonic()
    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=text_data,
            queue_limit=8,
        )
    elapsed = time.monotonic() - started

    assert exc_info.value.status_code == 429
    assert exc_info.value.payload["error"]["code"] == "response_create_gate_timeout"
    assert elapsed < 2.0, f"gate wait ran past the remaining budget: {elapsed:.2f}s"

    session.response_create_gate.release()
    await service._close_http_bridge_session(session)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_gate_contention_waits_and_completes_after_release(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        max_sessions=1,
        admission_wait_timeout_seconds=0.05,
    )
    monkeypatch.setattr(http_bridge_streaming_module, "_RESPONSE_CREATE_GATE_RETRY_SLEEP_SECONDS", 0.02)
    monkeypatch.setattr(http_bridge_streaming_module, "_ACCOUNT_SELECTION_RECOVERY_HEARTBEAT_SECONDS", 0.02)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_gate_wait",
        "http-bridge-gate-wait@example.com",
    )
    service = get_proxy_service_for_app(app_instance)
    account = await _get_account(account_id)
    hanging_upstream = _SilentUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return hanging_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input="gate-wait-session",
        prompt_cache_key="gate-wait-session-a",
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload,
        headers={},
        affinity=affinity,
        api_key=None,
        request_id="req_gate_wait_a",
    )
    session = await service._get_or_create_http_bridge_session(
        key,
        headers={},
        affinity=affinity,
        api_key=None,
        request_model="gpt-5.1",
        idle_ttl_seconds=120.0,
        max_sessions=1,
    )

    # Simulate a legitimate in-flight turn holding the per-session gate.
    await session.response_create_gate.acquire()
    request_state, text_data = service._prepare_http_bridge_request(
        payload,
        {},
        api_key=None,
        api_key_reservation=None,
    )
    request_state.transport = "http"
    assert request_state.event_queue is not None

    async def consume() -> list[str]:
        return [
            chunk
            async for chunk in service._stream_http_bridge_session_events(
                session,
                request_state=request_state,
                text_data=text_data,
                queue_limit=8,
                propagate_http_errors=False,
                downstream_turn_state=None,
            )
        ]

    consume_task = asyncio.create_task(consume())
    # Let at least one bounded gate acquisition attempt expire while held.
    await asyncio.sleep(0.15)
    assert not consume_task.done()
    session.response_create_gate.release()

    enqueued = False
    for _ in range(200):
        async with session.pending_lock:
            enqueued = request_state in session.pending_requests
        if enqueued:
            break
        await asyncio.sleep(0.01)
    assert enqueued, "queued request should submit after the gate frees"

    request_state.event_queue.put_nowait('data: {"type":"response.completed","response":{"id":"resp_gate_wait"}}\n\n')
    request_state.event_queue.put_nowait(None)
    chunks = await asyncio.wait_for(consume_task, timeout=5.0)

    event_payloads = [cast(dict[str, object], proxy_module.parse_sse_data_json(chunk)) for chunk in chunks]
    event_types = [event["type"] for event in event_payloads]
    assert "response.completed" in event_types
    keepalives = [event for event in event_payloads if event["type"] == "codex.keepalive"]
    assert keepalives, "gate contention should emit capacity-wait keepalives"
    assert any(event.get("status") == "waiting_for_account_capacity" for event in keepalives)

    await service._close_http_bridge_session(session)


@pytest.mark.asyncio
async def test_http_bridge_stale_gate_retires_after_leading_rate_limit_telemetry(
    app_instance,
    monkeypatch,
):
    app_settings = _make_app_settings(enabled=True)
    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_STUCK_GATE_RETIRE_AFTER_SECONDS", 0.01)
    _install_proxy_settings(
        monkeypatch,
        admission_wait_timeout_seconds=0.001,
        app_settings=app_settings,
        dashboard_settings=_make_dashboard_settings(),
    )
    service = get_proxy_service_for_app(app_instance)
    upstream = _SilentUpstreamWebSocket()
    key = proxy_module._HTTPBridgeSessionKey("session_header", "stale-after-rate-limits", None)
    gate = asyncio.Semaphore(1)
    await gate.acquire()
    request_state = proxy_module._WebSocketRequestState(
        request_id="req-stale-after-rate-limits",
        model="gpt-5.6-sol",
        service_tier=None,
        reasoning_effort="high",
        api_key_reservation=None,
        started_at=time.monotonic() - 1.0,
        transport="http",
        response_create_gate=gate,
        response_create_gate_acquired=True,
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
    )
    session = proxy_module._HTTPBridgeSession(
        key=key,
        headers={},
        affinity=proxy_module._AffinityPolicy(key="stale-after-rate-limits"),
        request_model="gpt-5.6-sol",
        account=cast(Account, SimpleNamespace(id="acct-stale-rate-limits", status=AccountStatus.ACTIVE)),
        upstream=cast(proxy_module.UpstreamWebSocket, upstream),
        upstream_control=proxy_module._WebSocketUpstreamControl(),
        pending_requests=deque([request_state]),
        pending_lock=anyio.Lock(),
        response_create_gate=gate,
        queued_request_count=1,
        last_used_at=time.monotonic(),
        idle_ttl_seconds=120.0,
    )
    service._http_bridge_sessions[key] = session

    await service._process_http_bridge_upstream_text(
        session,
        json.dumps(
            {
                "type": "codex.rate_limits",
                "plan_type": "pro",
                "rate_limits": {"allowed": True, "limit_reached": False},
            },
            separators=(",", ":"),
        ),
    )

    assert request_state.latency_first_upstream_event_ms is not None
    assert request_state.latency_response_created_ms is None
    assert request_state.response_id is None
    assert request_state.awaiting_response_created is True
    assert gate.locked() is True

    waiter = proxy_module._WebSocketRequestState(
        request_id="req-waiting-after-rate-limits",
        model="gpt-5.6-sol",
        service_tier=None,
        reasoning_effort="high",
        api_key_reservation=None,
        started_at=time.monotonic(),
        transport="http",
        downstream_visible=True,
    )
    try:
        with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
            await service._acquire_request_state_response_create_admission(
                waiter,
                response_create_gate=gate,
                bridge_session=session,
            )
    finally:
        if gate.locked():
            gate.release()

    assert exc_info.value.payload["error"]["code"] == "response_create_gate_timeout"
    assert session.closed is True
    assert key not in service._http_bridge_sessions
    assert upstream.closed is True


@pytest.mark.asyncio
async def test_http_bridge_stale_gate_direct_retirement_quarantines_wedged_reattach(
    app_instance,
    monkeypatch,
):
    """Regression for the #1534 quarantine bypass: when the silent reattach is
    the ONLY stale pending request, the stuck-gate watchdog retires the whole
    session directly (no partial cleanup, no reader-failure funnel). That
    direct retirement must still quarantine the key, or the next request
    rebuilds the identical anchored wedge."""
    app_settings = _make_app_settings(enabled=True)
    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_STUCK_GATE_RETIRE_AFTER_SECONDS", 0.01)
    _install_proxy_settings(
        monkeypatch,
        admission_wait_timeout_seconds=0.001,
        app_settings=app_settings,
        dashboard_settings=_make_dashboard_settings(),
    )
    service = get_proxy_service_for_app(app_instance)
    http_bridge_quarantine_module._http_bridge_quarantine_registry(service).clear()
    upstream = _SilentUpstreamWebSocket()
    key = proxy_module._HTTPBridgeSessionKey("session_header", "quarantine-direct-retire-all-stale", None)
    gate = asyncio.Semaphore(1)
    await gate.acquire()
    wedged_reattach = proxy_module._WebSocketRequestState(
        request_id="req-wedged-direct-retire",
        model="gpt-5.6-sol",
        service_tier=None,
        reasoning_effort="high",
        api_key_reservation=None,
        started_at=time.monotonic() - 1.0,
        transport="http",
        response_create_gate=gate,
        response_create_gate_acquired=True,
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
    )
    # The #1534 wedge shape: a proxy-injected reattach whose response.create
    # was sent and that streamed response events, but whose response.created
    # was never assigned.
    wedged_reattach.proxy_injected_previous_response_id = True
    wedged_reattach.previous_response_id = "resp_wedged_direct_retire"
    wedged_reattach.response_create_sent_at = time.monotonic() - 1.0
    wedged_reattach.response_event_count = 3
    wedged_reattach.last_upstream_activity_at = time.monotonic() - 1.0
    session = proxy_module._HTTPBridgeSession(
        key=key,
        headers={},
        affinity=proxy_module._AffinityPolicy(key="quarantine-direct-retire-all-stale"),
        request_model="gpt-5.6-sol",
        account=cast(Account, SimpleNamespace(id="acct-quarantine-direct-retire", status=AccountStatus.ACTIVE)),
        upstream=cast(proxy_module.UpstreamWebSocket, upstream),
        upstream_control=proxy_module._WebSocketUpstreamControl(),
        pending_requests=deque([wedged_reattach]),
        pending_lock=anyio.Lock(),
        response_create_gate=gate,
        queued_request_count=1,
        last_used_at=time.monotonic(),
        idle_ttl_seconds=120.0,
    )
    service._http_bridge_sessions[key] = session

    waiter = proxy_module._WebSocketRequestState(
        request_id="req-waiting-behind-wedged-reattach",
        model="gpt-5.6-sol",
        service_tier=None,
        reasoning_effort="high",
        api_key_reservation=None,
        started_at=time.monotonic(),
        transport="http",
        downstream_visible=True,
    )
    try:
        with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
            await service._acquire_request_state_response_create_admission(
                waiter,
                response_create_gate=gate,
                bridge_session=session,
            )
    finally:
        if gate.locked():
            gate.release()

    assert exc_info.value.payload["error"]["code"] == "response_create_gate_timeout"
    assert session.closed is True
    assert key not in service._http_bridge_sessions
    assert upstream.closed is True
    # The direct all-stale retirement must record the quarantine so the next
    # request takes the fresh no-anchor path instead of re-attaching.
    assert session.quarantined is True
    assert http_bridge_quarantine_module._http_bridge_session_key_quarantined(service, key) is True
    entry = http_bridge_quarantine_module._http_bridge_quarantine_registry(service)[key]
    assert entry.reason == "reattach_missing_response_created"
    http_bridge_quarantine_module._http_bridge_quarantine_registry(service).clear()


@pytest.mark.asyncio
async def test_codex_responses_http_bridge_replaces_retired_gate_without_client_retry(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        admission_wait_timeout_seconds=0.001,
    )
    # Native Codex HTTP stays HTTP under auto policy. This bridge-specific
    # recovery test opts into WebSocket explicitly, whose precedence remains
    # authoritative.
    dashboard_settings = await proxy_module.get_settings_cache().get()
    dashboard_settings.upstream_stream_transport = "websocket"
    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_STUCK_GATE_RETIRE_AFTER_SECONDS", 0.01)
    account_id = await _import_account(
        async_client,
        "acc-http-bridge-retired-gate-replace",
        "http-bridge-retired-gate-replace@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    replacement_upstream = _FakeBridgeUpstreamWebSocket()
    monkeypatch.setattr(
        service,
        "_select_account_with_budget",
        AsyncMock(return_value=AccountSelection(account=account, error_message=None, error_code=None)),
    )
    monkeypatch.setattr(service, "_ensure_fresh_with_budget", AsyncMock(return_value=account))

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return replacement_upstream

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    request_headers = {
        "session_id": "retired-gate-replace",
        "x-codex-turn-state": "http_turn_retired_gate_replace",
        "user-agent": "codex_cli_rs/0.145.0",
    }
    payload = proxy_module.ResponsesRequest(
        model="gpt-5.6-sol",
        instructions="Return exactly OK.",
        input="continue after stale gate",
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        request_headers,
        codex_session_affinity=True,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    key = proxy_module._HTTPBridgeSessionKey("session_header", "retired-gate-replace", None)
    stale_upstream = _SilentUpstreamWebSocket()
    gate = asyncio.Semaphore(1)
    await gate.acquire()
    stale_request = proxy_module._WebSocketRequestState(
        request_id="req-stale-gate-owner",
        model="gpt-5.6-sol",
        service_tier=None,
        reasoning_effort="high",
        api_key_reservation=None,
        started_at=time.monotonic() - 1.0,
        transport="http",
        response_create_gate=gate,
        response_create_gate_acquired=True,
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text='{"type":"response.create","model":"gpt-5.6-sol"}',
    )
    stale_session = proxy_module._HTTPBridgeSession(
        key=key,
        headers=request_headers,
        affinity=affinity,
        request_model="gpt-5.6-sol",
        account=account,
        upstream=cast(proxy_module.UpstreamWebSocket, stale_upstream),
        upstream_control=proxy_module._WebSocketUpstreamControl(),
        pending_requests=deque([stale_request]),
        pending_lock=anyio.Lock(),
        response_create_gate=gate,
        queued_request_count=1,
        last_used_at=time.monotonic(),
        idle_ttl_seconds=120.0,
        codex_session=True,
    )
    stale_session.downstream_turn_state_aliases.add("http_turn_retired_gate_replace")
    service._http_bridge_sessions[key] = stale_session
    service._http_bridge_turn_state_index[
        proxy_module._http_bridge_turn_state_alias_key("http_turn_retired_gate_replace", None)
    ] = key

    try:
        response = await asyncio.wait_for(
            async_client.post(
                "/backend-api/codex/responses",
                json=payload.to_payload(),
                headers=request_headers,
            ),
            timeout=_TEST_SYNC_TIMEOUT_SECONDS,
        )
    finally:
        if gate.locked():
            gate.release()

    assert response.status_code == 200
    assert stale_session.closed is True
    assert stale_upstream.closed is True
    assert len(replacement_upstream.sent_text) == 1
    assert any(
        current_session is not stale_session and current_session.upstream is replacement_upstream
        for current_session in service._http_bridge_sessions.values()
    )


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_enforces_queue_limit_atomically_for_same_session(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, queue_limit=1)
    account_id = await _import_account(async_client, "acc_http_bridge_queue", "http-bridge-queue@example.com")
    service = get_proxy_service_for_app(app_instance)
    account = await _get_account(account_id)
    hanging_upstream = _SilentUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return hanging_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input="same-session",
        prompt_cache_key="same-session-key",
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload,
        headers={},
        affinity=affinity,
        api_key=None,
        request_id="req_queue",
    )
    session = await service._get_or_create_http_bridge_session(
        key,
        headers={},
        affinity=affinity,
        api_key=None,
        request_model="gpt-5.1",
        idle_ttl_seconds=120.0,
        max_sessions=128,
    )

    first_state, first_text = service._prepare_http_bridge_request(payload, {}, api_key=None, api_key_reservation=None)
    first_state.transport = "http"
    session.unanchored_reservation_id = "scope-submit"
    request_scope_token = set_request_scope_id("scope-submit")
    try:
        await service._submit_http_bridge_request(
            session,
            request_state=first_state,
            text_data=first_text,
            queue_limit=1,
        )
    finally:
        reset_request_scope_id(request_scope_token)

    assert session.unanchored_reservation_id is None

    second_state, second_text = service._prepare_http_bridge_request(
        payload, {}, api_key=None, api_key_reservation=None
    )
    second_state.transport = "http"
    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await service._submit_http_bridge_request(
            session,
            request_state=second_state,
            text_data=second_text,
            queue_limit=1,
        )

    exc = exc_info.value
    assert exc.status_code == 429
    assert session.queued_request_count == 1
    await service._close_http_bridge_session(session)


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_creates_different_session_keys_in_parallel(app_instance, monkeypatch):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    create_started: list[str] = []
    create_started_events = {
        "bridge-a": asyncio.Event(),
        "bridge-b": asyncio.Event(),
    }
    release_create = asyncio.Event()

    async def fake_create_http_bridge_session(
        self,
        key,
        *,
        headers,
        affinity,
        api_key,
        request_model,
        idle_ttl_seconds,
        request_stage="first_turn",
        preferred_account_id=None,
        require_preferred_account=False,
        fallback_on_preferred_account_unavailable=True,
        **_kwargs,
    ):
        del (
            self,
            headers,
            affinity,
            request_model,
            idle_ttl_seconds,
            request_stage,
            preferred_account_id,
            require_preferred_account,
            fallback_on_preferred_account_unavailable,
        )
        create_started.append(key.affinity_key)
        create_started_events[key.affinity_key].set()
        await _wait_for_event(release_create)
        return _make_dummy_bridge_session(key)

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)

    key_one = proxy_module._HTTPBridgeSessionKey("request", "bridge-a", None)
    key_two = proxy_module._HTTPBridgeSessionKey("request", "bridge-b", None)

    try:
        first = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                key_one,
                headers={},
                affinity=proxy_module._AffinityPolicy(),
                api_key=None,
                request_model="gpt-5.4",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        second = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                key_two,
                headers={},
                affinity=proxy_module._AffinityPolicy(),
                api_key=None,
                request_model="gpt-5.4",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        await _wait_for_event(create_started_events["bridge-a"])
        await _wait_for_event(create_started_events["bridge-b"])
        assert key_one in service._http_bridge_inflight_sessions
        assert key_two in service._http_bridge_inflight_sessions

        release_create.set()
        session_one, session_two = await asyncio.gather(first, second)

        assert sorted(create_started) == ["bridge-a", "bridge-b"]
        assert session_one.key == key_one
        assert session_two.key == key_two
        assert service._http_bridge_sessions[key_one] is session_one
        assert service._http_bridge_sessions[key_two] is session_two
    finally:
        service._http_bridge_sessions.clear()
        service._http_bridge_inflight_sessions.clear()
        service._http_bridge_turn_state_index.clear()


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_singleflights_same_session_key_during_creation(app_instance, monkeypatch):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        admission_wait_timeout_seconds=1.0,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    create_started: list[str] = []
    create_started_event = asyncio.Event()
    release_create = asyncio.Event()

    async def fake_create_http_bridge_session(
        self,
        key,
        *,
        headers,
        affinity,
        api_key,
        request_model,
        idle_ttl_seconds,
        request_stage="first_turn",
        preferred_account_id=None,
        require_preferred_account=False,
        fallback_on_preferred_account_unavailable=True,
        **_kwargs,
    ):
        del (
            self,
            headers,
            affinity,
            request_model,
            idle_ttl_seconds,
            request_stage,
            preferred_account_id,
            require_preferred_account,
            fallback_on_preferred_account_unavailable,
        )
        create_started.append(key.affinity_key)
        create_started_event.set()
        await _wait_for_event(release_create)
        return _make_dummy_bridge_session(key)

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)

    key = proxy_module._HTTPBridgeSessionKey("request", "bridge-singleflight", None)

    try:
        first = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                key,
                headers={},
                affinity=proxy_module._AffinityPolicy(),
                api_key=None,
                request_model="gpt-5.4",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        await _wait_for_event(create_started_event)
        assert create_started == ["bridge-singleflight"]
        assert key in service._http_bridge_inflight_sessions

        second = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                key,
                headers={},
                affinity=proxy_module._AffinityPolicy(),
                api_key=None,
                request_model="gpt-5.4",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        await asyncio.sleep(0)
        assert create_started == ["bridge-singleflight"]
        assert not second.done()

        release_create.set()
        session_one, session_two = await asyncio.gather(first, second)

        assert create_started == ["bridge-singleflight"]
        assert session_one is session_two
        assert service._http_bridge_sessions[key] is session_one
    finally:
        service._http_bridge_sessions.clear()
        service._http_bridge_inflight_sessions.clear()
        service._http_bridge_turn_state_index.clear()


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_inflight_waiter_rejects_service_tier_provenance_mismatch(
    app_instance,
    monkeypatch,
):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        admission_wait_timeout_seconds=1.0,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    account_id = None

    class Registry:
        def account_ids_for_model(self, model: str) -> set[str]:
            assert model == "gpt-5.3-codex-spark"
            return set()

        def plan_types_for_model(self, model: str) -> set[str]:
            assert model == "gpt-5.3-codex-spark"
            return {"pro"}

        def account_ids_for_model_service_tier(self, model: str, service_tier: str) -> set[str]:
            assert (model, service_tier) == ("gpt-5.3-codex-spark", "priority")
            return set()

        def plan_types_for_model_service_tier(self, model: str, service_tier: str) -> set[str]:
            assert (model, service_tier) == ("gpt-5.3-codex-spark", "priority")
            return {"pro"}

        def get_snapshot(self):
            return SimpleNamespace(account_plans={account_id: "pro"})

    monkeypatch.setattr(proxy_support, "get_model_registry", lambda: Registry())

    create_service_tiers: list[str | None] = []
    create_started_event = asyncio.Event()
    release_first_create = asyncio.Event()

    async def fake_create_http_bridge_session(
        self,
        key,
        *,
        headers,
        affinity,
        api_key,
        request_model,
        request_service_tier=None,
        idle_ttl_seconds,
        request_stage="first_turn",
        preferred_account_id=None,
        require_preferred_account=False,
        fallback_on_preferred_account_unavailable=True,
        **_kwargs,
    ):
        del (
            self,
            headers,
            affinity,
            api_key,
            idle_ttl_seconds,
            request_stage,
            preferred_account_id,
            require_preferred_account,
            fallback_on_preferred_account_unavailable,
        )
        create_service_tiers.append(request_service_tier)
        if len(create_service_tiers) == 1:
            create_started_event.set()
            await _wait_for_event(release_first_create)
        session = _make_dummy_bridge_session(key)
        session.account = cast(
            Account,
            SimpleNamespace(id=account_id, status=AccountStatus.ACTIVE, plan_type="pro"),
        )
        session.request_model = request_model
        session.request_service_tier = request_service_tier
        session.catalog_omission_quota_admission = CatalogOmissionQuotaAdmission(
            normalized_model=request_model,
            canonical_quota_key="codex_spark",
            normalized_effective_service_tier=request_service_tier,
        )
        return session

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)

    key = proxy_module._HTTPBridgeSessionKey("request", "bridge-inflight-tier", None)

    try:
        first = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                key,
                headers={},
                affinity=proxy_module._AffinityPolicy(),
                api_key=None,
                request_model="gpt-5.3-codex-spark",
                request_service_tier=None,
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        await _wait_for_event(create_started_event)

        second = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                key,
                headers={},
                affinity=proxy_module._AffinityPolicy(),
                api_key=None,
                request_model="gpt-5.3-codex-spark",
                request_service_tier="priority",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        await asyncio.sleep(0)
        assert not second.done()

        release_first_create.set()
        first_session, second_session = await asyncio.gather(first, second)

        assert create_service_tiers == [None, "priority"]
        assert first_session is not second_session
        assert first_session.request_service_tier is None
        assert second_session.request_service_tier == "priority"
        assert first_session.closed is False
        assert service._http_bridge_sessions[key] is first_session
        assert second_session.key.affinity_kind == "internal_request_parallel"
        assert service._http_bridge_sessions[second_session.key] is second_session
    finally:
        release_first_create.set()
        service._http_bridge_sessions.clear()
        service._http_bridge_inflight_sessions.clear()
        service._http_bridge_turn_state_index.clear()


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_waits_for_inflight_capacity_before_rate_limiting_other_keys(
    app_instance, monkeypatch
):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=1,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    first_create_started = asyncio.Event()
    release_first_create = asyncio.Event()
    create_attempts: list[str] = []

    async def fake_create_http_bridge_session(
        self,
        key,
        *,
        headers,
        affinity,
        api_key,
        request_model,
        idle_ttl_seconds,
        request_stage="first_turn",
        preferred_account_id=None,
        require_preferred_account=False,
        fallback_on_preferred_account_unavailable=True,
        **_kwargs,
    ):
        del (
            self,
            headers,
            affinity,
            request_model,
            idle_ttl_seconds,
            request_stage,
            preferred_account_id,
            require_preferred_account,
            fallback_on_preferred_account_unavailable,
        )
        create_attempts.append(key.affinity_key)
        if key.affinity_key == "bridge-capacity-a":
            first_create_started.set()
            await _wait_for_event(release_first_create)
            raise RuntimeError("first create failed")
        return _make_dummy_bridge_session(key)

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)

    key_one = proxy_module._HTTPBridgeSessionKey("request", "bridge-capacity-a", None)
    key_two = proxy_module._HTTPBridgeSessionKey("request", "bridge-capacity-b", None)

    first = asyncio.create_task(
        service._get_or_create_http_bridge_session(
            key_one,
            headers={},
            affinity=proxy_module._AffinityPolicy(),
            api_key=None,
            request_model="gpt-5.4",
            idle_ttl_seconds=120.0,
            max_sessions=1,
        )
    )
    await _wait_for_event(first_create_started)

    second = asyncio.create_task(
        service._get_or_create_http_bridge_session(
            key_two,
            headers={},
            affinity=proxy_module._AffinityPolicy(),
            api_key=None,
            request_model="gpt-5.4",
            idle_ttl_seconds=120.0,
            max_sessions=1,
        )
    )
    await asyncio.sleep(0.01)
    assert not second.done()

    release_first_create.set()

    with pytest.raises(RuntimeError, match="first create failed"):
        await first
    created_session = await asyncio.wait_for(second, timeout=1.0)

    assert create_attempts == ["bridge-capacity-a", "bridge-capacity-b"]
    assert service._http_bridge_sessions[key_two] is created_session
    assert key_one not in service._http_bridge_inflight_sessions
    assert key_two not in service._http_bridge_inflight_sessions


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_forks_parallel_unanchored_session_requests(
    app_instance,
    monkeypatch,
):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        admission_wait_timeout_seconds=1.0,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    created_keys: list[proxy_module._HTTPBridgeSessionKey] = []

    async def fake_create_http_bridge_session(
        self,
        key,
        *,
        headers,
        affinity,
        api_key,
        request_model,
        idle_ttl_seconds,
        request_stage="first_turn",
        preferred_account_id=None,
        require_preferred_account=False,
        fallback_on_preferred_account_unavailable=True,
        **_kwargs,
    ):
        del (
            self,
            headers,
            affinity,
            api_key,
            idle_ttl_seconds,
            request_stage,
            preferred_account_id,
            require_preferred_account,
            fallback_on_preferred_account_unavailable,
        )
        created_keys.append(key)
        session = _make_dummy_bridge_session(key)
        session.request_model = request_model
        return session

    async def fake_claim_durable_http_bridge_session(
        self,
        session,
        *,
        allow_takeover,
        force_owner_epoch_advance=False,
        record_restart_takeover=False,
    ):
        del self, session, allow_takeover, force_owner_epoch_advance

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_claim_durable_http_bridge_session",
        fake_claim_durable_http_bridge_session,
    )

    shared_key = proxy_module._HTTPBridgeSessionKey("session_header", "shared-codex-process", None)
    foreground = _make_dummy_bridge_session(shared_key)
    foreground.request_model = "gpt-5.6-sol"
    foreground.queued_request_count = 1
    service._http_bridge_sessions[shared_key] = foreground

    async def get_memory_session(request_scope_id: str) -> proxy_module._HTTPBridgeSession:
        request_id_token = set_request_id("duplicate-client-request-id")
        request_scope_token = set_request_scope_id(request_scope_id)
        try:
            return await service._get_or_create_http_bridge_session(
                shared_key,
                headers={"session_id": "shared-codex-process"},
                affinity=proxy_module._AffinityPolicy(
                    key="shared-codex-process",
                    kind=proxy_module.StickySessionKind.CODEX_SESSION,
                ),
                api_key=None,
                request_model="gpt-5.4-mini",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        finally:
            reset_request_scope_id(request_scope_token)
            reset_request_id(request_id_token)

    try:
        first_memory, second_memory = await asyncio.gather(
            get_memory_session("memory-request-a"),
            get_memory_session("memory-request-b"),
        )

        assert first_memory is not foreground
        assert second_memory is not foreground
        assert first_memory is not second_memory
        assert foreground.request_model == "gpt-5.6-sol"
        assert {key.affinity_kind for key in created_keys} == {"internal_unanchored_parallel"}
        assert len({key.affinity_key for key in created_keys}) == 2
        assert all(key.strength == "hard" for key in created_keys)
    finally:
        service._http_bridge_sessions.clear()
        service._http_bridge_inflight_sessions.clear()
        service._http_bridge_turn_state_index.clear()


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_reserved_handoff_forks_before_submit(
    app_instance,
    monkeypatch,
):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        admission_wait_timeout_seconds=1.0,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    shared_key = proxy_module._HTTPBridgeSessionKey("session_header", "shared-codex-process", None)

    async def fake_create_http_bridge_session(self, key, **kwargs):
        del self
        session = _make_dummy_bridge_session(key)
        session.request_model = kwargs["request_model"]
        return session

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)
    monkeypatch.setattr(proxy_module.ProxyService, "_claim_durable_http_bridge_session", AsyncMock())

    async def get_session(request_scope_id: str) -> proxy_module._HTTPBridgeSession:
        request_id_token = set_request_id("duplicate-client-request-id")
        request_scope_token = set_request_scope_id(request_scope_id)
        try:
            return await service._get_or_create_http_bridge_session(
                shared_key,
                headers={"session_id": "shared-codex-process"},
                affinity=proxy_module._AffinityPolicy(
                    key="shared-codex-process",
                    kind=proxy_module.StickySessionKind.CODEX_SESSION,
                ),
                api_key=None,
                request_model="gpt-5.6-sol",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        finally:
            reset_request_scope_id(request_scope_token)
            reset_request_id(request_id_token)

    first = await get_session("scope-before-submit-a")
    _reserve_http_bridge_unanchored_handoff(first, request_scope_id="scope-before-submit-a")
    first.last_used_at = time.monotonic() - 300.0
    first.idle_ttl_seconds = 1.0
    try:
        second = await get_session("scope-before-submit-b")
    finally:
        _release_http_bridge_unanchored_handoff(first, request_scope_id="scope-before-submit-a")

    assert first.key == shared_key
    assert service._http_bridge_sessions[shared_key] is first
    assert first.closed is False
    assert first.queued_request_count == 0
    assert first.unanchored_reservation_id is None
    assert second is not first
    assert second.key.affinity_kind == "internal_unanchored_parallel"
    assert second.key.strength == "hard"


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_reused_unanchored_refresh_reserves_canonical_handoff(
    app_instance,
    monkeypatch,
):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        admission_wait_timeout_seconds=1.0,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    shared_key = proxy_module._HTTPBridgeSessionKey("session_header", "shared-codex-process", None)
    canonical = _make_dummy_bridge_session(shared_key)
    canonical.request_model = "gpt-5.6-sol"
    canonical.durable_session_id = "durable-shared"
    canonical.durable_owner_epoch = 1
    service._http_bridge_sessions[shared_key] = canonical
    refresh_started = asyncio.Event()
    allow_refresh = asyncio.Event()

    async def blocked_refresh(session):
        assert session is canonical
        refresh_started.set()
        await allow_refresh.wait()

    async def fake_create_http_bridge_session(self, key, **kwargs):
        del self
        session = _make_dummy_bridge_session(key)
        session.request_model = kwargs["request_model"]
        return session

    monkeypatch.setattr(service, "_refresh_durable_http_bridge_session", blocked_refresh)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_create_http_bridge_session",
        fake_create_http_bridge_session,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_claim_durable_http_bridge_session", AsyncMock())

    async def get_session(request_scope_id: str) -> proxy_module._HTTPBridgeSession:
        request_id_token = set_request_id("duplicate-client-request-id")
        request_scope_token = set_request_scope_id(request_scope_id)
        try:
            return await service._get_or_create_http_bridge_session(
                shared_key,
                headers={"session_id": "shared-codex-process"},
                affinity=proxy_module._AffinityPolicy(
                    key="shared-codex-process",
                    kind=proxy_module.StickySessionKind.CODEX_SESSION,
                ),
                api_key=None,
                request_model="gpt-5.6-sol",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        finally:
            reset_request_scope_id(request_scope_token)
            reset_request_id(request_id_token)

    first_task = asyncio.create_task(get_session("refresh-request-a"))
    await _wait_for_event(refresh_started)
    assert canonical.unanchored_reservation_id == "refresh-request-a"

    second_task = asyncio.create_task(get_session("refresh-request-b"))
    await asyncio.sleep(0)
    assert not second_task.done()
    allow_refresh.set()

    first, second = await asyncio.gather(first_task, second_task)
    try:
        assert first is canonical
        assert second is not canonical
        assert second.key.affinity_kind == "internal_unanchored_parallel"
        assert second.unanchored_reservation_id == "refresh-request-b"
    finally:
        _release_http_bridge_unanchored_handoff(first, request_scope_id="refresh-request-a")
        _release_http_bridge_unanchored_handoff(second, request_scope_id="refresh-request-b")
        service._http_bridge_sessions.clear()
        service._http_bridge_inflight_sessions.clear()
        service._http_bridge_turn_state_index.clear()


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_cancellation_during_durable_refresh_releases_reservation(
    app_instance,
    monkeypatch,
):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        admission_wait_timeout_seconds=1.0,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    shared_key = proxy_module._HTTPBridgeSessionKey("session_header", "shared-codex-process", None)
    canonical = _make_dummy_bridge_session(shared_key)
    canonical.request_model = "gpt-5.6-sol"
    canonical.durable_session_id = "durable-shared"
    canonical.durable_owner_epoch = 1
    service._http_bridge_sessions[shared_key] = canonical
    refresh_started = asyncio.Event()

    async def stuck_refresh(_session):
        refresh_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(service, "_refresh_durable_http_bridge_session", stuck_refresh)
    request_id_token = set_request_id("cancelled-client-request-id")
    request_scope_token = set_request_scope_id("cancelled-request-scope")
    try:
        lookup_task = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                shared_key,
                headers={"session_id": "shared-codex-process"},
                affinity=proxy_module._AffinityPolicy(
                    key="shared-codex-process",
                    kind=proxy_module.StickySessionKind.CODEX_SESSION,
                ),
                api_key=None,
                request_model="gpt-5.6-sol",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        await _wait_for_event(refresh_started)
        assert canonical.unanchored_reservation_id == "cancelled-request-scope"
        lookup_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await lookup_task
    finally:
        reset_request_scope_id(request_scope_token)
        reset_request_id(request_id_token)

    assert getattr(canonical, "unanchored_reservation_id", None) is None


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_request_key_follower_isolates_different_model(app_instance, monkeypatch):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        admission_wait_timeout_seconds=1.0,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    create_started = asyncio.Event()
    release_create = asyncio.Event()

    async def fake_create_http_bridge_session(
        self,
        key,
        *,
        headers,
        affinity,
        api_key,
        request_model,
        idle_ttl_seconds,
        request_stage="first_turn",
        preferred_account_id=None,
        require_preferred_account=False,
        fallback_on_preferred_account_unavailable=True,
        **_kwargs,
    ):
        del (
            self,
            headers,
            affinity,
            idle_ttl_seconds,
            request_stage,
            preferred_account_id,
            require_preferred_account,
            fallback_on_preferred_account_unavailable,
        )
        create_started.set()
        await _wait_for_event(release_create)
        session = _make_dummy_bridge_session(key)
        session.request_model = request_model
        return session

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)

    key = proxy_module._HTTPBridgeSessionKey("session_header", "shared-request", None)

    try:
        creator = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                key,
                headers={"x-codex-session-id": "shared-request"},
                affinity=proxy_module._AffinityPolicy(
                    key="shared-request", kind=proxy_module.StickySessionKind.CODEX_SESSION
                ),
                api_key=None,
                request_model="gpt-5.1",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        await _wait_for_event(create_started)
        follower = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                key,
                headers={"x-codex-session-id": "shared-request"},
                affinity=proxy_module._AffinityPolicy(
                    key="shared-request", kind=proxy_module.StickySessionKind.CODEX_SESSION
                ),
                api_key=None,
                request_model="gpt-5.4",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        release_create.set()
        created_session, follower_session = await asyncio.gather(creator, follower)

        assert created_session is not follower_session
        assert created_session.request_model == "gpt-5.1"
        assert follower_session.request_model == "gpt-5.4"
        assert created_session.closed is False
        assert follower_session.key.affinity_kind == "internal_unanchored_parallel"
    finally:
        service._http_bridge_sessions.clear()
        service._http_bridge_inflight_sessions.clear()
        service._http_bridge_turn_state_index.clear()


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_forks_follower_when_account_assignment_changes_during_creation(
    async_client, app_instance, monkeypatch
):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        admission_wait_timeout_seconds=1.0,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    create_started = asyncio.Event()
    release_create = asyncio.Event()
    create_calls: list[list[str]] = []
    durable_claims: list[tuple[str, bool]] = []
    stale_account_id = await _import_account(
        async_client,
        "acc_http_bridge_stale",
        "http-bridge-stale@example.com",
    )
    fresh_account_id = await _import_account(
        async_client,
        "acc_http_bridge_fresh",
        "http-bridge-fresh@example.com",
    )

    async def fake_create_http_bridge_session(
        self,
        key,
        *,
        headers,
        affinity,
        api_key,
        request_model,
        idle_ttl_seconds,
        request_stage="first_turn",
        preferred_account_id=None,
        require_preferred_account=False,
        fallback_on_preferred_account_unavailable=True,
        **_kwargs,
    ):
        del (
            self,
            headers,
            affinity,
            request_model,
            idle_ttl_seconds,
            request_stage,
            preferred_account_id,
            require_preferred_account,
            fallback_on_preferred_account_unavailable,
        )
        create_calls.append(list(api_key.assigned_account_ids if api_key is not None else []))
        if len(create_calls) == 1:
            create_started.set()
            await _wait_for_event(release_create)
            session = _make_dummy_bridge_session(key)
            cast(Any, session).account = SimpleNamespace(id=stale_account_id, status=AccountStatus.ACTIVE)
            session.queued_request_count = 1
            session.upstream_control.retire_after_drain = True
            return session
        session = _make_dummy_bridge_session(key)
        cast(Any, session).account = SimpleNamespace(id=fresh_account_id, status=AccountStatus.ACTIVE)
        return session

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)

    async def fake_claim_durable_http_bridge_session(
        self,
        session,
        *,
        allow_takeover,
        force_owner_epoch_advance=False,
        record_restart_takeover=False,
    ):
        del self, allow_takeover
        durable_claims.append((session.account.id, force_owner_epoch_advance))
        session.durable_session_id = "durable-session"
        session.durable_owner_epoch = 2 if force_owner_epoch_advance else 1

    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_claim_durable_http_bridge_session",
        fake_claim_durable_http_bridge_session,
    )

    session_header = f"shared-session-{stale_account_id}"
    key = proxy_module._HTTPBridgeSessionKey("session_header", session_header, "key-assignments")
    stale_api_key = _make_api_key_data(key_id="key-assignments", assigned_account_ids=[stale_account_id])
    refreshed_api_key = _make_api_key_data(key_id="key-assignments", assigned_account_ids=[fresh_account_id])

    try:
        creator = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                key,
                headers={"session_id": session_header},
                affinity=proxy_module._AffinityPolicy(
                    key=session_header,
                    kind=proxy_module.StickySessionKind.CODEX_SESSION,
                ),
                api_key=stale_api_key,
                request_model="gpt-5.1",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        await _wait_for_event(create_started)
        follower = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                key,
                headers={"session_id": session_header},
                affinity=proxy_module._AffinityPolicy(
                    key=session_header,
                    kind=proxy_module.StickySessionKind.CODEX_SESSION,
                ),
                api_key=refreshed_api_key,
                request_model="gpt-5.4",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        release_create.set()
        created_session, follower_session = await asyncio.gather(creator, follower)

        assert created_session is not follower_session
        assert created_session.account.id == stale_account_id
        assert follower_session.account.id == fresh_account_id
        assert service._http_bridge_sessions[key] is created_session
        assert follower_session.key.affinity_kind == "internal_unanchored_parallel"
        assert service._http_bridge_sessions[follower_session.key] is follower_session
        assert create_calls == [[stale_account_id], [fresh_account_id]]
        assert durable_claims == [(stale_account_id, False), (fresh_account_id, False)]
    finally:
        service._http_bridge_sessions.clear()
        service._http_bridge_inflight_sessions.clear()
        service._http_bridge_turn_state_index.clear()


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_singleflights_stale_session_replacement(app_instance, monkeypatch):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        admission_wait_timeout_seconds=1.0,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    create_started: list[str] = []

    async def fake_create_http_bridge_session(
        self,
        key,
        *,
        headers,
        affinity,
        api_key,
        request_model,
        idle_ttl_seconds,
        request_stage="first_turn",
        preferred_account_id=None,
        require_preferred_account=False,
        fallback_on_preferred_account_unavailable=True,
        **_kwargs,
    ):
        del (
            self,
            headers,
            affinity,
            request_model,
            idle_ttl_seconds,
            request_stage,
            preferred_account_id,
            require_preferred_account,
            fallback_on_preferred_account_unavailable,
        )
        create_started.append(key.affinity_key)
        await asyncio.sleep(0.2)
        return _make_dummy_bridge_session(key)

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)

    key = proxy_module._HTTPBridgeSessionKey("request", "bridge-stale-replace", None)
    stale_session = _make_dummy_bridge_session(key)
    stale_session.closed = True
    service._http_bridge_sessions[key] = stale_session

    try:
        first = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                key,
                headers={},
                affinity=proxy_module._AffinityPolicy(),
                api_key=None,
                request_model="gpt-5.4",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        second = asyncio.create_task(
            service._get_or_create_http_bridge_session(
                key,
                headers={},
                affinity=proxy_module._AffinityPolicy(),
                api_key=None,
                request_model="gpt-5.4",
                idle_ttl_seconds=120.0,
                max_sessions=8,
            )
        )
        session_one, session_two = await asyncio.gather(first, second)

        assert create_started == ["bridge-stale-replace"]
        assert session_one is session_two
        assert service._http_bridge_sessions[key] is session_one
    finally:
        service._http_bridge_sessions.clear()
        service._http_bridge_inflight_sessions.clear()
        service._http_bridge_turn_state_index.clear()


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_cleans_up_cancelled_singleflight_creator(app_instance, monkeypatch):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    first_create_started = asyncio.Event()
    create_attempts = 0

    async def fake_create_http_bridge_session(
        self,
        key,
        *,
        headers,
        affinity,
        api_key,
        request_model,
        idle_ttl_seconds,
        request_stage="first_turn",
        preferred_account_id=None,
        require_preferred_account=False,
        fallback_on_preferred_account_unavailable=True,
        **_kwargs,
    ):
        del (
            self,
            headers,
            affinity,
            request_model,
            idle_ttl_seconds,
            request_stage,
            preferred_account_id,
            require_preferred_account,
            fallback_on_preferred_account_unavailable,
        )
        nonlocal create_attempts
        create_attempts += 1
        if create_attempts == 1:
            first_create_started.set()
            await _wait_for_event(asyncio.Event())
        return _make_dummy_bridge_session(key)

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)

    key = proxy_module._HTTPBridgeSessionKey("request", "bridge-cancelled-create", None)

    creator = asyncio.create_task(
        service._get_or_create_http_bridge_session(
            key,
            headers={},
            affinity=proxy_module._AffinityPolicy(),
            api_key=None,
            request_model="gpt-5.4",
            idle_ttl_seconds=120.0,
            max_sessions=8,
        )
    )
    await _wait_for_event(first_create_started)
    creator.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(creator, timeout=_TEST_SYNC_TIMEOUT_SECONDS)

    replacement = await asyncio.wait_for(
        service._get_or_create_http_bridge_session(
            key,
            headers={},
            affinity=proxy_module._AffinityPolicy(),
            api_key=None,
            request_model="gpt-5.4",
            idle_ttl_seconds=120.0,
            max_sessions=8,
        ),
        timeout=1.0,
    )

    assert create_attempts == 2
    assert service._http_bridge_sessions[key] is replacement
    assert key not in service._http_bridge_inflight_sessions


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_cleans_up_cancelled_singleflight_creator_after_create(
    app_instance, monkeypatch
):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    create_finished = asyncio.Event()
    allow_return = asyncio.Event()
    create_attempts = 0

    async def fake_create_http_bridge_session(
        self,
        key,
        *,
        headers,
        affinity,
        api_key,
        request_model,
        idle_ttl_seconds,
        request_stage="first_turn",
        preferred_account_id=None,
        require_preferred_account=False,
        fallback_on_preferred_account_unavailable=True,
        **_kwargs,
    ):
        del (
            self,
            headers,
            affinity,
            request_model,
            idle_ttl_seconds,
            request_stage,
            preferred_account_id,
            require_preferred_account,
            fallback_on_preferred_account_unavailable,
        )
        nonlocal create_attempts
        create_attempts += 1
        if create_attempts == 1:
            create_finished.set()
            await _wait_for_event(allow_return)
        return _make_dummy_bridge_session(key)

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)

    key = proxy_module._HTTPBridgeSessionKey("request", "bridge-cancelled-after-create", None)
    creator = asyncio.create_task(
        service._get_or_create_http_bridge_session(
            key,
            headers={},
            affinity=proxy_module._AffinityPolicy(),
            api_key=None,
            request_model="gpt-5.4",
            idle_ttl_seconds=120.0,
            max_sessions=8,
        )
    )
    await _wait_for_event(create_finished)
    async with service._http_bridge_lock:
        allow_return.set()
        await asyncio.sleep(0)
        creator.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(creator, timeout=_TEST_SYNC_TIMEOUT_SECONDS)

    replacement = await asyncio.wait_for(
        service._get_or_create_http_bridge_session(
            key,
            headers={},
            affinity=proxy_module._AffinityPolicy(),
            api_key=None,
            request_model="gpt-5.4",
            idle_ttl_seconds=120.0,
            max_sessions=8,
        ),
        timeout=1.0,
    )

    assert create_attempts == 2
    assert service._http_bridge_sessions[key] is replacement
    assert key not in service._http_bridge_inflight_sessions


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_waits_for_inflight_session_before_continuity_error(app_instance, monkeypatch):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    create_started = asyncio.Event()
    release_create = asyncio.Event()

    async def fake_create_http_bridge_session(
        self,
        key,
        *,
        headers,
        affinity,
        api_key,
        request_model,
        idle_ttl_seconds,
        request_stage="first_turn",
        preferred_account_id=None,
        require_preferred_account=False,
        fallback_on_preferred_account_unavailable=True,
        **_kwargs,
    ):
        del (
            self,
            headers,
            affinity,
            request_model,
            idle_ttl_seconds,
            request_stage,
            preferred_account_id,
            require_preferred_account,
            fallback_on_preferred_account_unavailable,
        )
        create_started.set()
        await _wait_for_event(release_create)
        return _make_dummy_bridge_session(key)

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)

    key = proxy_module._HTTPBridgeSessionKey("request", "bridge-waits-for-inflight", None)

    creator = asyncio.create_task(
        service._get_or_create_http_bridge_session(
            key,
            headers={},
            affinity=proxy_module._AffinityPolicy(),
            api_key=None,
            request_model="gpt-5.4",
            idle_ttl_seconds=120.0,
            max_sessions=8,
        )
    )
    await _wait_for_event(create_started)

    follower = asyncio.create_task(
        service._get_or_create_http_bridge_session(
            key,
            headers={},
            affinity=proxy_module._AffinityPolicy(),
            api_key=None,
            request_model="gpt-5.4",
            idle_ttl_seconds=120.0,
            max_sessions=8,
            previous_response_id="resp_inflight",
        )
    )
    await asyncio.sleep(0.01)
    assert follower.done()

    release_create.set()
    created_session = await creator
    with pytest.raises(proxy_module.ProxyResponseError) as exc_info:
        await follower

    assert service._http_bridge_sessions[key] is created_session
    exc = exc_info.value
    assert exc.status_code == 502
    assert exc.payload["error"] == {
        "message": "Upstream websocket closed before response.completed",
        "type": "server_error",
        "code": "stream_incomplete",
    }


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_prunes_idle_session_before_reuse(app_instance, monkeypatch):
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    service._http_bridge_turn_state_index.clear()

    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_CODEX_IDLE_TTL_SECONDS", 120.0)
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(
            enabled=True,
            max_sessions=8,
            instance_id="instance-a",
            instance_ring=[],
        ),
        dashboard_settings=_make_dashboard_settings(),
    )

    create_started: list[str] = []

    async def fake_create_http_bridge_session(
        self,
        key,
        *,
        headers,
        affinity,
        api_key,
        request_model,
        idle_ttl_seconds,
        request_stage="first_turn",
        preferred_account_id=None,
        require_preferred_account=False,
        fallback_on_preferred_account_unavailable=True,
        **_kwargs,
    ):
        del (
            self,
            headers,
            affinity,
            request_model,
            idle_ttl_seconds,
            request_stage,
            preferred_account_id,
            require_preferred_account,
            fallback_on_preferred_account_unavailable,
        )
        create_started.append(key.affinity_key)
        return _make_dummy_bridge_session(key)

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", fake_create_http_bridge_session)

    key = proxy_module._HTTPBridgeSessionKey("request", "bridge-idle-prune", None)
    stale_session = _make_dummy_bridge_session(key)
    stale_session.last_used_at = time.monotonic() - 300.0
    stale_session.idle_ttl_seconds = 120.0
    service._http_bridge_sessions[key] = stale_session

    try:
        replacement = await service._get_or_create_http_bridge_session(
            key,
            headers={},
            affinity=proxy_module._AffinityPolicy(),
            api_key=None,
            request_model="gpt-5.4",
            idle_ttl_seconds=120.0,
            max_sessions=8,
        )

        assert create_started == ["bridge-idle-prune"]
        assert replacement is not stale_session
        assert service._http_bridge_sessions[key] is replacement
    finally:
        service._http_bridge_sessions.clear()
        service._http_bridge_inflight_sessions.clear()
        service._http_bridge_turn_state_index.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "upstream_type",
        "prime_reused_session",
        "expected_event_types",
        "expected_failure_sequence",
        "expected_account_error_count",
        "expected_upstream_send_count",
    ),
    [
        (
            _CreatedThenCloseUpstreamWebSocket,
            False,
            ["response.created", "response.failed"],
            0,
            1,
            1,
        ),
        (
            _ReasoningThenAbruptCloseUpstreamWebSocket,
            False,
            [
                "response.created",
                "response.output_item.added",
                "response.reasoning_summary_part.added",
                "response.reasoning_summary_text.delta",
                "response.failed",
            ],
            4,
            0,
            1,
        ),
        (
            _CompleteThenReasoningAbruptCloseUpstreamWebSocket,
            True,
            [
                "response.created",
                "response.output_item.added",
                "response.reasoning_summary_part.added",
                "response.reasoning_summary_text.delta",
                "response.failed",
            ],
            4,
            0,
            2,
        ),
    ],
    ids=["created-then-close", "reasoning-then-abrupt-close", "reused-reasoning-then-abrupt-close"],
)
async def test_v1_responses_http_bridge_stream_failure_remains_valid_sse(
    async_client,
    monkeypatch,
    upstream_type,
    prime_reused_session,
    expected_event_types,
    expected_failure_sequence,
    expected_account_error_count,
    expected_upstream_send_count,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_sse_failure",
        "http-bridge-sse-failure@example.com",
    )
    account = await _get_account(account_id)
    upstream = upstream_type()
    account_error_ids: list[str] = []

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    async def fake_record_error(self, target_account):
        del self
        account_error_ids.append(target_account.id)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module.LoadBalancer, "record_error", fake_record_error)

    headers = {"x-codex-turn-state": "http_turn_sse_failure"} if prime_reused_session else {}
    if prime_reused_session:
        prime = await async_client.post(
            "/v1/responses",
            headers=headers,
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "prime-sse-session",
                "prompt_cache_key": "sse-failure-key",
            },
        )
        assert prime.status_code == 200

    async with async_client.stream(
        "POST",
        "/v1/responses",
        headers=headers,
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "trigger-sse-failure",
            "prompt_cache_key": "sse-failure-key",
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line.startswith("data: ")]

    events = [json.loads(line[6:]) for line in lines if line[6:] != "[DONE]"]
    assert [event["type"] for event in events] == expected_event_types
    assert events[0]["response"]["id"] == events[-1]["response"]["id"]
    assert events[-1]["sequence_number"] == expected_failure_sequence
    assert events[-1]["response"]["error"]["code"] == "stream_incomplete"
    assert len(upstream.sent_text) == expected_upstream_send_count
    assert account_error_ids == [account.id] * expected_account_error_count


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_upstream_failure_attributes_api_key_in_request_log(
    async_client,
    app_instance,
    monkeypatch,
):
    """An authenticated bridge request that fails through the session failure
    fan-out (upstream send failure) must persist its request-log error row
    with the request's api_key_id — the fan-out has no session-level key."""
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_key_attribution",
        "http-bridge-key-attribution@example.com",
    )
    account = await _get_account(account_id)
    upstream = _FakeBridgeUpstreamWebSocket()
    failing_upstream = _FailingSendThenCloseUpstreamWebSocket()

    response = await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    assert response.status_code == 200
    response = await async_client.post("/api/api-keys/", json={"name": "bridge-key-attribution"})
    assert response.status_code == 200
    api_key_id = response.json()["id"]
    api_key_token = response.json()["key"]

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    auth_headers = {"Authorization": f"Bearer {api_key_token}"}
    first = await async_client.post(
        "/v1/responses",
        headers=auth_headers,
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "bridge-key-attribution",
        },
    )
    assert first.status_code == 200
    first_body = first.json()

    service = get_proxy_service_for_app(app_instance)
    async with service._http_bridge_lock:
        session = next(iter(service._http_bridge_sessions.values()))
        await _replace_http_bridge_upstream_reader(
            service,
            session,
            cast(proxy_module.UpstreamWebSocket, failing_upstream),
        )

    second = await async_client.post(
        "/v1/responses",
        headers=auth_headers,
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello-again",
            "prompt_cache_key": "bridge-key-attribution",
            "previous_response_id": first_body["id"],
        },
    )
    assert second.status_code == 502

    # The failure fan-out schedules the log write from detached cleanup, which
    # can register after a single drain call returns, so poll until it lands.
    rows: list[RequestLog] = []
    deadline = time.monotonic() + _TEST_SYNC_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        assert await service.drain_persistence_tasks(timeout_seconds=10)
        async with SessionLocal() as session:
            rows = list((await session.execute(select(RequestLog).where(RequestLog.status == "error"))).scalars().all())
        if rows:
            break
        await asyncio.sleep(0.05)
    assert len(rows) == 1
    assert rows[0].account_id == account_id
    assert rows[0].api_key_id == api_key_id


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_surfaces_upstream_error_event_as_http_400(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_error_norm",
        "http-bridge-error-norm@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _ErrorOnlyUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.3-codex-spark",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "http-bridge-error-norm-key",
            "stream": True,
        },
    )

    assert response.status_code == 400
    assert response.json() == {
        "error": {
            "message": "The 'gpt-5.3-codex-spark' model is not supported when using Codex with a ChatGPT account.",
            "type": "invalid_request_error",
            "code": "invalid_request_error",
        }
    }


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_retries_stale_account_model_route_on_another_account(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    first_account_id = await _import_account(
        async_client,
        "acc_http_bridge_model_rejected",
        "http-bridge-model-rejected@example.com",
    )
    second_account_id = await _import_account(
        async_client,
        "acc_http_bridge_model_supported",
        "http-bridge-model-supported@example.com",
    )
    first_account = await _get_account(first_account_id)
    second_account = await _get_account(second_account_id)
    first_upstream = _ErrorOnlyUpstreamWebSocket()
    second_upstream = _FakeBridgeUpstreamWebSocket()
    connect_calls: list[str | None] = []
    selection_exclusions: list[set[str]] = []
    handle_stream_error = AsyncMock()

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        excluded = set(cast(set[str], kwargs.get("exclude_account_ids") or set()))
        selection_exclusions.append(excluded)
        account = second_account if first_account.id in excluded else first_account
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_calls.append(account_id_header)
        return first_upstream if len(connect_calls) == 1 else second_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", handle_stream_error)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    events = await _collect_sse_events(
        async_client,
        "/v1/responses",
        json_body={
            "model": "gpt-5.3-codex-spark",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "http-bridge-account-model-retry-key",
            "stream": True,
        },
    )

    _assert_created_text_delta_completed(events)
    assert len(connect_calls) == 2
    assert selection_exclusions[0] == set()
    assert first_account.id in selection_exclusions[-1]
    assert first_upstream.closed is True
    assert len(first_upstream.sent_text) == 1
    assert len(second_upstream.sent_text) == 1
    first_payload = json.loads(first_upstream.sent_text[0])
    second_payload = json.loads(second_upstream.sent_text[0])
    first_payload.get("client_metadata", {}).pop("x-codex-installation-id", None)
    second_payload.get("client_metadata", {}).pop("x-codex-installation-id", None)
    assert first_payload == second_payload
    handle_stream_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_preserves_exhausted_model_not_found_error(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_model_not_found_only",
        "http-bridge-model-not-found-only@example.com",
    )
    account = await _get_account(account_id)
    upstream = _ModelNotFoundOnlyUpstreamWebSocket()
    connect_calls: list[str | None] = []
    selection_exclusions: list[set[str]] = []

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        excluded = set(cast(set[str], kwargs.get("exclude_account_ids") or set()))
        selection_exclusions.append(excluded)
        if account.id in excluded:
            return AccountSelection(account=None, error_message="No eligible accounts", error_code="no_accounts")
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_calls.append(account_id_header)
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    response = await async_client.post(
        "/v1/responses",
        json={"model": "gpt-5.5", "input": "hello", "stream": True},
    )
    assert response.status_code == 404
    assert response.json() == {
        "error": {
            "code": "model_not_found",
            "message": "The model `gpt-5.5` does not exist or you do not have access to it.",
            "param": "model",
            "type": "invalid_request_error",
        }
    }
    assert len(connect_calls) == 1
    assert len(selection_exclusions) >= 2
    assert selection_exclusions[0] == set()
    assert account.id in selection_exclusions[1]


@pytest.mark.parametrize(
    "message",
    [
        "The model `gpt-5.5` does not exist or you do not have access to it.",
        "The selected model is at capacity.",
    ],
)
@pytest.mark.asyncio
async def test_v1_responses_http_bridge_owner_bound_model_not_found_is_not_replayed(async_client, monkeypatch, message):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(async_client, "acc_bridge_model_owner", "bridge-model-owner@example.com")
    account = await _get_account(account_id)
    upstream = _ModelNotFoundOnlyUpstreamWebSocket()
    upstream.message = message
    connect_calls: list[str | None] = []
    selection_exclusions: list[set[str]] = []
    terminal_slots: list[tuple[int, int]] = []
    detach_request = proxy_module.ProxyService._detach_http_bridge_request

    async def observe_terminal_slots(self, session, *, request_state):
        async with session.pending_lock:
            terminal_slots.append((len(session.pending_requests), session.queued_request_count))
        return await detach_request(self, session, request_state=request_state)

    monkeypatch.setattr(proxy_module.ProxyService, "_detach_http_bridge_request", observe_terminal_slots)

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        selection_exclusions.append(set(kwargs.get("exclude_account_ids") or set()))
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_calls.append(account_id_header)
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.5",
            "input": [{"type": "reasoning", "id": "rs_owner", "encrypted_content": "owner-bound"}],
            "stream": True,
        },
    )
    assert response.status_code == 404
    assert response.json()["error"] == {
        "code": "model_not_found",
        "message": message,
        "param": "model",
        "type": "invalid_request_error",
    }
    assert len(selection_exclusions) == 1
    assert len(connect_calls) == 1
    assert len(upstream.sent_text) == 1
    assert terminal_slots == [(0, 0)]


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_preserves_client_previous_response_model_not_found_with_capacity_message(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_bridge_client_anchor_model_not_found",
        "client-anchor-model-not-found@example.com",
    )
    account = await _get_account(account_id)

    class _ModelNotFoundAfterFirstResponseUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            if not self.sent_text:
                await super().send_text(text)
                return

            self.sent_text.append(text)
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 404,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "model_not_found",
                                "message": "The selected model is at capacity.",
                                "param": "model",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )

    upstream = _ModelNotFoundAfterFirstResponseUpstreamWebSocket()
    connect_calls: list[tuple[str, str | None]] = []

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_calls.append((account_id, account_id_header))
        return upstream

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    first = await async_client.post(
        "/v1/responses",
        json={"model": "gpt-5.5", "input": "hello"},
    )
    assert first.status_code == 200
    first_response_id = first.json()["id"]

    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.5",
            "input": "follow up",
            "previous_response_id": first_response_id,
        },
    )

    assert second.status_code == 404
    assert second.json()["error"] == {
        "code": "model_not_found",
        "message": "The selected model is at capacity.",
        "param": "model",
        "type": "invalid_request_error",
    }
    assert connect_calls == [(account_id, account.chatgpt_account_id)]
    assert len(upstream.sent_text) == 2
    second_upstream_payload = json.loads(upstream.sent_text[1])
    assert second_upstream_payload["previous_response_id"] == first_response_id


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_surfaces_selected_replacement_failure(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    first_account_id = await _import_account(
        async_client,
        "acc_http_bridge_selected_replacement_rejected",
        "http-bridge-selected-replacement-rejected@example.com",
    )
    second_account_id = await _import_account(
        async_client,
        "acc_http_bridge_selected_replacement_failed",
        "http-bridge-selected-replacement-failed@example.com",
    )
    first_account = await _get_account(first_account_id)
    second_account = await _get_account(second_account_id)
    first_upstream = _ErrorOnlyUpstreamWebSocket()
    connect_calls: list[str | None] = []

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        excluded = set(cast(set[str], kwargs.get("exclude_account_ids") or set()))
        account = second_account if first_account.id in excluded else first_account
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_calls.append(account_id_header)
        if len(connect_calls) == 1:
            return first_upstream
        raise proxy_module.ProxyResponseError(
            503,
            proxy_module.openai_error(
                "replacement_unavailable",
                "Selected replacement connection failed",
                error_type="server_error",
            ),
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.3-codex-spark",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "http-bridge-selected-replacement-failure-key",
            "stream": True,
        },
    )

    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "message": "Selected replacement connection failed",
            "type": "server_error",
            "code": "replacement_unavailable",
        }
    }
    assert len(connect_calls) == 2


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_preserves_rate_limit_metadata_in_429(async_client, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_ratelimit",
        "http-bridge-ratelimit@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _RateLimitErrorUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-4o",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "http-bridge-ratelimit-key",
            "stream": True,
        },
    )

    assert response.status_code == 429
    body = response.json()
    assert body["error"]["code"] == "rate_limit_exceeded"
    assert body["error"]["plan_type"] == "team"
    assert body["error"]["resets_at"] == 1700000000
    assert body["error"]["resets_in_seconds"] == 3600


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_cancellation_releases_queued_slot(async_client, app_instance, monkeypatch):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(async_client, "acc_http_bridge_cancel", "http-bridge-cancel@example.com")
    service = get_proxy_service_for_app(app_instance)
    account = await _get_account(account_id)
    upstream = _SilentUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input="cancel-me",
        prompt_cache_key="cancel-key",
    )
    affinity = proxy_module._sticky_key_for_responses_request(
        payload,
        {},
        codex_session_affinity=False,
        openai_cache_affinity=True,
        openai_cache_affinity_max_age_seconds=300,
        sticky_threads_enabled=False,
        api_key=None,
    )
    key = proxy_module._make_http_bridge_session_key(
        payload,
        headers={},
        affinity=affinity,
        api_key=None,
        request_id="req_cancel",
    )
    session = await service._get_or_create_http_bridge_session(
        key,
        headers={},
        affinity=affinity,
        api_key=None,
        request_model="gpt-5.1",
        idle_ttl_seconds=120.0,
        max_sessions=128,
    )

    await session.response_create_gate.acquire()
    request_state, text_data = service._prepare_http_bridge_request(payload, {}, api_key=None, api_key_reservation=None)
    request_state.transport = "http"
    task = asyncio.create_task(
        service._submit_http_bridge_request(
            session,
            request_state=request_state,
            text_data=text_data,
            queue_limit=8,
        )
    )
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert session.queued_request_count == 0
    async with session.pending_lock:
        assert list(session.pending_requests) == []
    session.response_create_gate.release()
    await service._close_http_bridge_session(session)


@pytest.mark.asyncio
async def test_v1_responses_session_header_live_draining_foreign_lease_keeps_retryable_drain_error(
    async_client,
    app_instance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live foreign DRAINING lease cannot be taken over, so the owner's
    retryable 503 ``bridge_drain_active`` must survive instead of the local
    claim's 409 ``bridge_instance_mismatch``.
    """
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        instance_id="instance-b",
        instance_ring=["instance-a", "instance-b"],
    )
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_live_drain_lease",
        "http-bridge-live-drain-lease@example.com",
    )
    service = get_proxy_service_for_app(app_instance)
    session_header = "live-drain-lease-session"
    await service._durable_bridge.claim_live_session(
        session_key_kind="session_header",
        session_key_value=session_header,
        api_key_id=None,
        instance_id="instance-a",
        owner_process_epoch="remote-process",
        lease_ttl_seconds=60.0,
        account_id=account_id,
        model="gpt-5.1",
        service_tier=None,
        latest_turn_state=None,
        latest_response_id=None,
        allow_takeover=True,
    )
    async with SessionLocal() as db_session:
        assert await DurableBridgeRepository(db_session).mark_owner_draining(instance_id="instance-a") == 1

    class Ring:
        async def list_active(self, *, require_endpoint: bool = False) -> list[str]:
            return ["instance-a", "instance-b"]

        async def resolve_endpoint(self, instance_id: str) -> str:
            assert instance_id == "instance-a"
            return "http://instance-a"

    forward_calls = 0
    connect_calls = 0

    async def fake_forward_http_bridge_request_to_owner(
        *, owner_forward: proxy_module._HTTPBridgeOwnerForward, **_kwargs: Any
    ) -> AsyncGenerator[str, None]:
        nonlocal forward_calls
        forward_calls += 1
        assert owner_forward.owner_instance == "instance-a"
        raise http_bridge_owner_forwarding_module._OwnerForwardRequestError(
            proxy_module.ProxyResponseError(
                503,
                proxy_module.openai_error(
                    "bridge_drain_active",
                    "HTTP bridge owner is draining",
                    error_type="server_error",
                ),
                local_pre_dispatch_refusal=True,
            ),
            outcome=http_bridge_owner_forwarding_module._OwnerForwardOutcome.RECEIVER_REJECTED,
        )
        yield ""

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        nonlocal connect_calls
        del headers, access_token, account_id_header, base_url, session
        connect_calls += 1
        return _FakeBridgeUpstreamWebSocket("resp_live_drain_lease")

    async def fake_ensure_fresh_with_budget(self, account, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return account

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    original_ring = service._ring_membership
    service._ring_membership = cast(Any, Ring())
    monkeypatch.setattr(
        service,
        "_forward_http_bridge_request_to_owner",
        fake_forward_http_bridge_request_to_owner,
    )
    try:
        response = await async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "continue",
            },
            headers={"x-codex-session-id": session_header},
        )
    finally:
        service._ring_membership = original_ring

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "bridge_drain_active"
    assert forward_calls == 1
    assert connect_calls == 0


@pytest.mark.asyncio
async def test_v1_responses_session_header_trusted_drain_refusal_rebinds_locally_and_settles_reservation(
    async_client,
    app_instance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trusted pre-dispatch drain refusal with no blocking lease lets the
    bootstrap request complete locally exactly once, on the original API-key
    reservation, which is settled rather than released or re-reserved.
    """
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        instance_id="instance-b",
        instance_ring=["instance-a", "instance-b"],
    )
    await _import_account(
        async_client,
        "acc_http_bridge_drain_rebind_route",
        "http-bridge-drain-rebind-route@example.com",
    )
    response = await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})
    assert response.status_code == 200
    response = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "drain-rebind-route-key",
            "limits": [{"limitType": "total_tokens", "limitWindow": "daily", "maxValue": 1_000_000}],
        },
    )
    assert response.status_code == 200, response.text
    api_key_id = response.json()["id"]
    auth_headers = {"Authorization": f"Bearer {response.json()['key']}"}

    service = get_proxy_service_for_app(app_instance)
    session_header = "drain-rebind-route-session"
    upstream = _FakeBridgeUpstreamWebSocket("resp_drain_rebind_route")
    reserved_ids: list[str] = []
    finalized_ids: list[str] = []
    released_ids: list[str] = []
    finalize_done = asyncio.Event()
    forward_calls = 0

    api_keys_service_cls = proxy_module.ApiKeysService
    original_enforce = api_keys_service_cls._enforce_limits_for_request_once
    original_finalize = api_keys_service_cls.finalize_usage_reservation
    original_release = api_keys_service_cls.release_usage_reservation

    async def spy_enforce(self, key_id, **kwargs):
        reservation = await original_enforce(self, key_id, **kwargs)
        if reservation is not None:
            reserved_ids.append(reservation.reservation_id)
        return reservation

    async def spy_finalize(self, reservation_id, **kwargs):
        result = await original_finalize(self, reservation_id, **kwargs)
        finalized_ids.append(reservation_id)
        finalize_done.set()
        return result

    async def spy_release(self, reservation_id):
        released_ids.append(reservation_id)
        return await original_release(self, reservation_id)

    class Ring:
        async def list_active(self, *, require_endpoint: bool = False) -> list[str]:
            return ["instance-a", "instance-b"]

        async def resolve_endpoint(self, instance_id: str) -> str:
            assert instance_id == "instance-a"
            return "http://instance-a"

    async def fake_forward_http_bridge_request_to_owner(
        *, owner_forward: proxy_module._HTTPBridgeOwnerForward, **_kwargs: Any
    ) -> AsyncGenerator[str, None]:
        nonlocal forward_calls
        forward_calls += 1
        raise http_bridge_owner_forwarding_module._OwnerForwardRequestError(
            proxy_module.ProxyResponseError(
                503,
                proxy_module.openai_error(
                    "bridge_drain_active",
                    "HTTP bridge owner is draining",
                    error_type="server_error",
                ),
                local_pre_dispatch_refusal=True,
            ),
            outcome=http_bridge_owner_forwarding_module._OwnerForwardOutcome.RECEIVER_REJECTED,
        )
        yield ""

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    async def fake_ensure_fresh_with_budget(self, account, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return account

    async def owner_is_instance_a(key, settings, ring_membership=None):
        del key, settings, ring_membership
        return "instance-a"

    monkeypatch.setattr(http_bridge_mixin_module, "_http_bridge_owner_instance", owner_is_instance_a)
    monkeypatch.setattr(api_keys_service_cls, "_enforce_limits_for_request_once", spy_enforce)
    monkeypatch.setattr(api_keys_service_cls, "finalize_usage_reservation", spy_finalize)
    monkeypatch.setattr(api_keys_service_cls, "release_usage_reservation", spy_release)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(service, "_forward_http_bridge_request_to_owner", fake_forward_http_bridge_request_to_owner)

    original_ring = service._ring_membership
    service._ring_membership = cast(Any, Ring())
    try:
        response = await async_client.post(
            "/v1/responses",
            headers={**auth_headers, "x-codex-session-id": session_header},
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "continue",
            },
        )
    finally:
        service._ring_membership = original_ring

    from app.modules.proxy.durable_bridge_repository import durable_bridge_api_key_scope

    await asyncio.wait_for(finalize_done.wait(), timeout=5.0)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"
    assert forward_calls == 1
    assert len(upstream.sent_text) == 1
    assert len(reserved_ids) == 1
    assert finalized_ids == reserved_ids
    assert released_ids == []
    async with SessionLocal() as db_session:
        reservation_stmt = select(ApiKeyUsageReservation).where(ApiKeyUsageReservation.api_key_id == api_key_id)
        rows = (await db_session.execute(reservation_stmt)).scalars().all()
        lease_stmt = select(HttpBridgeSessionRecord).where(
            HttpBridgeSessionRecord.session_key_kind == "session_header",
            HttpBridgeSessionRecord.session_key_value == session_header,
            HttpBridgeSessionRecord.api_key_scope == durable_bridge_api_key_scope(api_key_id),
        )
        lease_rows = (await db_session.execute(lease_stmt)).scalars().all()
    assert [(row.id, row.status) for row in rows] == [(reserved_ids[0], "finalized")]
    assert len(lease_rows) == 1
    assert lease_rows[0].owner_instance_id == "instance-b"


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_ambiguous_send_failure_does_not_restart_reader(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_send_retry",
        "http-bridge-send-retry@example.com",
    )
    account = await _get_account(account_id)
    upstreams = [_FailingSendThenCloseUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket()]
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        upstream = upstreams[connect_count]
        connect_count += 1
        if isinstance(upstream, _FakeBridgeUpstreamWebSocket) and not upstream._messages.qsize():
            await upstream._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_retry_send", "object": "response", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await upstream._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_retry_send",
                                "object": "response",
                                "status": "completed",
                                "usage": {
                                    "input_tokens": 24,
                                    "output_tokens": 2,
                                    "total_tokens": 26,
                                    "input_tokens_details": {"cached_tokens": 20},
                                    "output_tokens_details": {"reasoning_tokens": 0},
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "retry-send",
            "prompt_cache_key": "retry-send-key",
        },
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "stream_incomplete"
    assert connect_count == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_idle_recovery_hands_reader_to_replacement(
    async_client,
    app_instance,
    monkeypatch,
):
    app_settings = _make_app_settings(enabled=True)
    app_settings.sse_keepalive_interval_seconds = 0.01
    _install_proxy_settings(
        monkeypatch,
        app_settings=app_settings,
        dashboard_settings=_make_dashboard_settings(),
    )
    monkeypatch.setattr(proxy_module, "_HTTP_BRIDGE_STARTUP_KEEPALIVE_GRACE_SECONDS", 0.01)
    monkeypatch.setattr(proxy_module, "_STREAM_KEEPALIVE_MAX_COUNT", 1)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_reader_handoff",
        "http-bridge-reader-handoff@example.com",
    )
    account = await _get_account(account_id)
    upstreams = [_SilentUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket()]
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
        **_kwargs,
    ):
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
            preferred_account_id,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        upstream = upstreams[connect_count]
        connect_count += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    service = get_proxy_service_for_app(app_instance)
    record_retry_circuit_failure = AsyncMock(wraps=service._record_http_bridge_retry_circuit_failure)
    monkeypatch.setattr(service, "_record_http_bridge_retry_circuit_failure", record_retry_circuit_failure)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "recover-reader-handoff",
            "prompt_cache_key": "reader-handoff-key",
        },
    )

    assert response.status_code == 200
    assert response.json()["output"][0]["content"][0]["text"] == "OK"
    assert connect_count == 2
    assert upstreams[0].closed is True
    record_retry_circuit_failure.assert_not_awaited()


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_idle_retirement_does_not_open_retry_circuit_on_next_failure(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_backend_idle_retirement_circuit",
        "backend-idle-retirement-circuit@example.com",
    )
    account = await _get_account(account_id)
    upstream = _FakeBridgeUpstreamWebSocket("resp_idle_retirement_circuit")

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    session_id = "backend-idle-retirement-circuit-session"
    prompt_cache_key = "backend-idle-retirement-circuit-thread"
    headers = {"session_id": session_id}
    bridge_key = _make_http_bridge_session_header_fallback_key(
        headers=headers,
        api_key=None,
        explicit_prompt_cache_key=prompt_cache_key,
    )
    assert bridge_key is not None
    service = get_proxy_service_for_app(app_instance)

    # Reproduce the live ordering without waiting for production-scale
    # watchdogs: an idle no-pending retirement, then one genuine pre-response
    # request failure on the same hard key. Only the latter may be a strike.
    idle_session = _make_dummy_bridge_session(bridge_key)
    await service._retire_stale_pending_http_bridge_session(
        idle_session,
        detail="stream_incomplete",
        response_events_seen=0,
    )
    failed_request_session = _make_dummy_bridge_session(bridge_key)
    failures = await service._record_http_bridge_retry_circuit_failure(
        failed_request_session,
        detail="missing_response_created_timeout",
    )
    assert failures == 1
    assert await service._http_bridge_precreated_retry_allowed(failed_request_session) is True

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "continue after one real timeout",
            "prompt_cache_key": prompt_cache_key,
            "stream": True,
        },
        headers=headers,
    )

    _assert_created_text_delta_completed(events)
    assert events[-1]["response"]["id"] == "resp_idle_retirement_circuit_1"


@pytest.mark.asyncio
async def test_retry_http_bridge_precreated_request_releases_pending_lock_before_reconnect(app_instance, monkeypatch):
    service = get_proxy_service_for_app(app_instance)
    session = proxy_module._HTTPBridgeSession(
        key=proxy_module._HTTPBridgeSessionKey("prompt_cache", "retry-lock-key", None),
        headers={},
        affinity=proxy_module._AffinityPolicy(
            key="retry-lock-key",
            kind=proxy_module.StickySessionKind.PROMPT_CACHE,
            max_age_seconds=300,
        ),
        request_model="gpt-5.1",
        account=cast(Account, SimpleNamespace(id="acct-retry", status=AccountStatus.ACTIVE)),
        upstream=cast(proxy_module.UpstreamWebSocket, _SilentUpstreamWebSocket()),
        upstream_control=proxy_module._WebSocketUpstreamControl(),
        pending_requests=deque(),
        pending_lock=anyio.Lock(),
        response_create_gate=asyncio.Semaphore(1),
        queued_request_count=1,
        last_used_at=time.monotonic(),
        idle_ttl_seconds=120.0,
    )
    request_state = proxy_module._WebSocketRequestState(
        request_id="req-precreated-retry",
        model="gpt-5.1",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        transport="http",
        response_create_gate_acquired=True,
        request_text=json.dumps({"type": "response.create", "model": "gpt-5.1", "input": []}),
    )
    session.pending_requests.append(request_state)
    reconnect_started = asyncio.Event()
    allow_reconnect_finish = asyncio.Event()
    lock_reacquired = asyncio.Event()
    replacement_upstream = _RecordingUpstreamWebSocket()

    async def fake_reconnect(
        self,
        target_session,
        *,
        request_state,
        restart_reader=False,
        require_same_account=False,
        require_preferred_account=False,
    ):
        del self, request_state, restart_reader, require_same_account, require_preferred_account
        reconnect_started.set()
        await _wait_for_event(allow_reconnect_finish)
        target_session.upstream = replacement_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_reconnect_http_bridge_session", fake_reconnect)

    retry_task = asyncio.create_task(service._retry_http_bridge_precreated_request(session))
    await _wait_for_event(reconnect_started)

    async def acquire_pending_lock() -> None:
        async with session.pending_lock:
            lock_reacquired.set()

    lock_task = asyncio.create_task(acquire_pending_lock())
    await asyncio.wait_for(lock_reacquired.wait(), timeout=1.0)
    allow_reconnect_finish.set()

    assert await retry_task is True
    await lock_task
    assert replacement_upstream.sent_text == [request_state.request_text]


@pytest.mark.asyncio
async def test_retry_http_bridge_precreated_request_ignores_existing_response_id_entries(app_instance, monkeypatch):
    service = get_proxy_service_for_app(app_instance)
    session = proxy_module._HTTPBridgeSession(
        key=proxy_module._HTTPBridgeSessionKey("prompt_cache", "retry-race-key", None),
        headers={},
        affinity=proxy_module._AffinityPolicy(
            key="retry-race-key",
            kind=proxy_module.StickySessionKind.PROMPT_CACHE,
            max_age_seconds=300,
        ),
        request_model="gpt-5.1",
        account=cast(Account, SimpleNamespace(id="acct-race", status=AccountStatus.ACTIVE)),
        upstream=cast(proxy_module.UpstreamWebSocket, _SilentUpstreamWebSocket()),
        upstream_control=proxy_module._WebSocketUpstreamControl(),
        pending_requests=deque(),
        pending_lock=anyio.Lock(),
        response_create_gate=asyncio.Semaphore(1),
        queued_request_count=2,
        last_used_at=time.monotonic(),
        idle_ttl_seconds=120.0,
    )
    existing_request = proxy_module._WebSocketRequestState(
        request_id="req-existing",
        model="gpt-5.1",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        response_id="resp-existing",
        awaiting_response_created=False,
        transport="http",
    )
    retry_request = proxy_module._WebSocketRequestState(
        request_id="req-precreated-race",
        model="gpt-5.1",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        transport="http",
        request_text=json.dumps({"type": "response.create", "model": "gpt-5.1", "input": ["retry"]}),
    )
    session.pending_requests.extend([existing_request, retry_request])
    replacement_upstream = _RecordingUpstreamWebSocket()

    async def fake_reconnect(
        self,
        target_session,
        *,
        request_state,
        restart_reader=False,
        require_same_account=False,
        require_preferred_account=False,
    ):
        del self, request_state, restart_reader, require_same_account, require_preferred_account
        target_session.upstream = replacement_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_reconnect_http_bridge_session", fake_reconnect)

    assert await service._retry_http_bridge_precreated_request(session) is True
    assert replacement_upstream.sent_text == [retry_request.request_text]


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_send_failure_returns_upstream_unavailable(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_send_failure_previous_response",
        "http-bridge-send-failure-previous-response@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    failing_upstream = _FailingSendThenCloseUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return fake_upstream if connect_count == 1 else failing_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "send-failure-previous-response",
        },
    )
    assert first.status_code == 200
    first_body = first.json()

    service = get_proxy_service_for_app(app_instance)
    async with service._http_bridge_lock:
        session = next(iter(service._http_bridge_sessions.values()))
        await _replace_http_bridge_upstream_reader(
            service,
            session,
            cast(proxy_module.UpstreamWebSocket, failing_upstream),
        )

    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello-again",
            "prompt_cache_key": "send-failure-previous-response",
            "previous_response_id": first_body["id"],
        },
    )

    assert second.status_code == 502
    assert second.json()["error"]["code"] in (
        "upstream_unavailable",
        "stream_incomplete",
        "bridge_owner_unreachable",
        "bridge_continuity_persistence_failed",
    )
    assert "previous_response_not_found" not in second.json()["error"].get("code", "")
    assert connect_count == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_precreated_disconnect_returns_upstream_unavailable(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_precreated_previous_response",
        "http-bridge-precreated-previous-response@example.com",
    )
    account = await _get_account(account_id)
    fake_upstream = _FakeBridgeUpstreamWebSocket()
    precreated_close_upstream = _PrecreatedCloseUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return fake_upstream if connect_count == 1 else precreated_close_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "precreated-previous-response",
        },
    )
    assert first.status_code == 200
    first_body = first.json()

    service = get_proxy_service_for_app(app_instance)
    async with service._http_bridge_lock:
        session = next(iter(service._http_bridge_sessions.values()))
        await _replace_http_bridge_upstream_reader(
            service,
            session,
            cast(proxy_module.UpstreamWebSocket, precreated_close_upstream),
        )

    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello-again",
            "prompt_cache_key": "precreated-previous-response",
            "previous_response_id": first_body["id"],
        },
    )

    assert second.status_code == 502
    assert second.json()["error"]["code"] in ("upstream_unavailable", "stream_incomplete", "upstream_request_timeout")
    assert "previous_response_not_found" not in second.json()["error"].get("code", "")
    assert connect_count == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_rebinds_after_upstream_previous_response_not_found(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_previous_response_rebind",
        "http-bridge-previous-response-rebind@example.com",
    )
    account = await _get_account(account_id)
    first_upstream = _FakeBridgeUpstreamWebSocket()
    recovered_upstream = _FakeBridgeUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return first_upstream
        return recovered_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "previous-response-rebind",
        },
    )
    assert first.status_code == 200
    first_body = first.json()

    service = get_proxy_service_for_app(app_instance)
    async with service._http_bridge_lock:
        session = next(iter(service._http_bridge_sessions.values()))
        await _replace_http_bridge_upstream_reader(
            service,
            session,
            cast(proxy_module.UpstreamWebSocket, _PreviousResponseNotFoundUpstreamWebSocket()),
        )

    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello-again",
            "prompt_cache_key": "previous-response-rebind",
            "previous_response_id": first_body["id"],
        },
    )

    assert second.status_code == 200
    assert second.json()["output"][0]["content"][0]["text"] == "OK"
    assert connect_count == 2


@pytest.mark.parametrize(
    "replay_case",
    [
        "account-neutral",
        "inactive-unknown-tool-search-journal",
        "forwarded-account-neutral",
        "owner-bound-tool-history",
        "owner-bound-half-open-probe-return",
        "owner-bound-proxy-half-open-probe-return",
        "forwarded-owner-bound-tool-history",
        "missing-prior-output",
        "transport-only",
        "operation-fence-unavailable",
        "spool-reset-unavailable",
        "spool-reset-raises",
        "spool-reset-falsy",
        "local-rebind-spool-reset-raises",
        "local-rebind-spool-reset-falsy",
        "prior-replay-ambiguous",
        "inactive-unknown-journal",
        "pending-tool-manifest",
        "inactive-unknown-owner-bound-journal",
        "newer-circuit-before-submit",
        "account-neutral-newer-circuit-before-submit",
        "circuit-advances-during-admission",
        "prior-replay-ambiguous-after-event",
        "stale-rejection-after-event-first-attempt",
    ],
)
@pytest.mark.asyncio
async def test_backend_responses_http_bridge_replays_verified_full_resend_after_stale_owner(
    async_client,
    app_instance,
    monkeypatch,
    replay_case,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_neutral = replay_case in {
        "account-neutral",
        "inactive-unknown-tool-search-journal",
        "forwarded-account-neutral",
        "pending-tool-manifest",
        "account-neutral-newer-circuit-before-submit",
        "spool-reset-raises",
        "spool-reset-falsy",
    }
    forwarded_receiver = replay_case.startswith("forwarded-")
    operation_fence_unavailable = replay_case == "operation-fence-unavailable"
    spool_reset_unavailable = replay_case == "spool-reset-unavailable"
    # Required stale-anchor replay must fail closed when the durable reset
    # raises or returns false; ordinary anchored local rebind keeps this
    # cleanup best effort because it does not remove the anchor.
    spool_reset_raises = replay_case in {"spool-reset-raises", "local-rebind-spool-reset-raises"}
    spool_reset_falsy = replay_case in {"spool-reset-falsy", "local-rebind-spool-reset-falsy"}
    local_rebind_spool_reset_raises = replay_case == "local-rebind-spool-reset-raises"
    local_rebind_spool_reset_falsy = replay_case == "local-rebind-spool-reset-falsy"
    spool_reset_fail_closed = (spool_reset_raises or spool_reset_falsy) and not (
        local_rebind_spool_reset_raises or local_rebind_spool_reset_falsy
    )
    raising_reset_operation_event_spool = AsyncMock(
        side_effect=RuntimeError("durable operation spool reset is unavailable")
    )
    falsy_reset_operation_event_spool = AsyncMock(return_value=False)
    prior_replay_ambiguous = replay_case == "prior-replay-ambiguous"
    prior_replay_ambiguous_after_event = replay_case == "prior-replay-ambiguous-after-event"
    stale_rejection_after_event_first_attempt = replay_case == "stale-rejection-after-event-first-attempt"
    inactive_unknown_journal = replay_case in {
        "inactive-unknown-journal",
        "inactive-unknown-owner-bound-journal",
        "inactive-unknown-tool-search-journal",
    }
    pending_tool_manifest = replay_case == "pending-tool-manifest"
    newer_circuit_before_submit = replay_case in {
        "newer-circuit-before-submit",
        "account-neutral-newer-circuit-before-submit",
    }
    circuit_advances_during_admission = replay_case == "circuit-advances-during-admission"
    proxy_half_open_probe_return = replay_case == "owner-bound-proxy-half-open-probe-return"
    half_open_probe_return = replay_case == "owner-bound-half-open-probe-return" or proxy_half_open_probe_return
    transport_only = replay_case == "transport-only"
    owner_bound_replay = replay_case in {
        "owner-bound-tool-history",
        "owner-bound-half-open-probe-return",
        "owner-bound-proxy-half-open-probe-return",
        "forwarded-owner-bound-tool-history",
        "newer-circuit-before-submit",
        "inactive-unknown-owner-bound-journal",
        "circuit-advances-during-admission",
    }
    case = replay_case.replace("-", "_")
    owner_account_id = await _import_account(
        async_client,
        f"acc_backend_stale_owner_{case}",
        f"backend-stale-owner-{case}@example.com",
    )
    alternate_account_id = await _import_account(
        async_client,
        f"acc_backend_stale_alternate_{case}",
        f"backend-stale-alternate-{case}@example.com",
    )
    owner_account = await _get_account(owner_account_id)
    alternate_account = await _get_account(alternate_account_id)
    owner_chatgpt_account_id = cast(str, owner_account.chatgpt_account_id)
    alternate_chatgpt_account_id = cast(str, alternate_account.chatgpt_account_id)
    owner_upstream = _FakeBridgeUpstreamWebSocket("resp_stale_owner")
    tool_search_journal = replay_case == "inactive-unknown-tool-search-journal"
    if transport_only:
        rejecting_upstream = _PrecreatedCloseUpstreamWebSocket("resp_transport_only")
    elif prior_replay_ambiguous_after_event or stale_rejection_after_event_first_attempt:
        rejecting_upstream = _PreviousResponseNotFoundAfterOutputUpstreamWebSocket()
    elif tool_search_journal:
        rejecting_upstream = _RecordingUpstreamWebSocket()

        async def record_ambiguous_send(text: str) -> None:
            rejecting_upstream.sent_text.append(text)
            raise RuntimeError("socket lost after dispatch")

        monkeypatch.setattr(rejecting_upstream, "send_text", record_ambiguous_send)
    else:
        rejecting_upstream = _PreviousResponseNotFoundUpstreamWebSocket()
    alternate_upstream = _FakeBridgeUpstreamWebSocket("resp_stale_alternate")
    selection_calls: list[dict[str, object]] = []
    connected_account_ids: list[str] = []
    connect_headers_by_account: dict[str, dict[str, str]] = {}

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        selection_calls.append(dict(kwargs))
        preferred_account_id = cast(str | None, kwargs.get("preferred_account_id"))
        excluded_account_ids = cast(set[str], kwargs.get("exclude_account_ids") or set())
        if owner_account.id in excluded_account_ids or preferred_account_id == alternate_account.id:
            return AccountSelection(account=alternate_account, error_message=None, error_code=None)
        return AccountSelection(account=owner_account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del access_token, base_url, session
        connected_account_ids.append(account_id_header)
        connect_headers_by_account[account_id_header] = dict(headers)
        if account_id_header == owner_chatgpt_account_id:
            return owner_upstream
        assert account_id_header == alternate_chatgpt_account_id
        return alternate_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    session_headers = {
        "x-codex-session-id": f"backend-stale-owner-session-{case}",
        "x-request-trace": "keep-me",
    }
    historical_input = [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "first question"}],
        }
    ]
    first_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": historical_input,
            "stream": True,
        },
        headers=session_headers,
    )
    first_response_id = cast(str, first_events[-1]["response"]["id"])

    service = get_proxy_service_for_app(app_instance)
    async with service._http_bridge_lock:
        session = next(iter(service._http_bridge_sessions.values()))
        original_durable_session_id = session.durable_session_id
        original_durable_owner_epoch = session.durable_owner_epoch
        assert original_durable_session_id is not None
        assert original_durable_owner_epoch is not None
        if owner_bound_replay or newer_circuit_before_submit or circuit_advances_during_admission:
            cast(Any, service)._http_bridge_retry_circuits[session.key] = (
                http_bridge_retry_circuit_module._HTTPBridgeRetryCircuitState(
                    consecutive_failures=2,
                    cooldown_until=(time.monotonic() - 1.0 if half_open_probe_return else time.monotonic() + 60.0),
                    last_detail="stream_incomplete",
                    last_touched_monotonic=time.monotonic(),
                    # This fixture injects an in-memory circuit directly;
                    # no matching durable row was persisted.
                    persisted_updated_at_epoch=0.0,
                )
            )
            monkeypatch.setattr(service, "_load_http_bridge_retry_circuit", AsyncMock(return_value=True))
        if operation_fence_unavailable:
            monkeypatch.setattr(
                http_bridge_streaming_module,
                "_http_bridge_verified_stale_anchor_replay_is_operation_fenced",
                lambda _session, _request_state: False,
            )
        if spool_reset_unavailable:
            monkeypatch.setattr(service._durable_bridge, "reset_operation_event_spool", None)
        if spool_reset_raises:
            monkeypatch.setattr(
                service._durable_bridge,
                "reset_operation_event_spool",
                raising_reset_operation_event_spool,
            )
        if spool_reset_falsy:
            monkeypatch.setattr(
                service._durable_bridge,
                "reset_operation_event_spool",
                falsy_reset_operation_event_spool,
            )
        if prior_replay_ambiguous or prior_replay_ambiguous_after_event:
            original_prepare_http_bridge_request = service._prepare_http_bridge_request

            def prepare_with_consumed_replay(*args, **kwargs):
                prepared_state, prepared_text = original_prepare_http_bridge_request(*args, **kwargs)
                prepared_payload = args[0]
                if prepared_payload.previous_response_id is not None:
                    prepared_state.replay_count = 1
                return prepared_state, prepared_text

            monkeypatch.setattr(service, "_prepare_http_bridge_request", prepare_with_consumed_replay)
        if newer_circuit_before_submit:
            original_reset_http_bridge_session = service._reset_http_bridge_session_after_local_terminal_error

            async def reset_then_advance_circuit(*args, **kwargs):
                await original_reset_http_bridge_session(*args, **kwargs)
                state = cast(Any, service)._http_bridge_retry_circuits[session.key]
                state.persisted_updated_at_epoch += 1.0
                state.last_failure_monotonic = time.monotonic() + 1.0

            monkeypatch.setattr(
                service,
                "_reset_http_bridge_session_after_local_terminal_error",
                reset_then_advance_circuit,
            )
        if circuit_advances_during_admission:
            original_acquire_admission = service._acquire_request_state_response_create_admission

            async def acquire_then_advance_circuit(*args, **kwargs):
                await original_acquire_admission(*args, **kwargs)
                state = cast(Any, service)._http_bridge_retry_circuits[session.key]
                state.consecutive_failures += 1
                state.last_failure_monotonic = time.monotonic() + 1.0

            monkeypatch.setattr(
                service,
                "_acquire_request_state_response_create_admission",
                acquire_then_advance_circuit,
            )
        await _replace_http_bridge_upstream_reader(
            service,
            session,
            cast(proxy_module.UpstreamWebSocket, rejecting_upstream),
        )
    durable_clear_retry_circuit = AsyncMock(return_value=True)
    clear_http_bridge_quarantine = Mock()
    monkeypatch.setattr(service._durable_bridge, "clear_retry_circuit", durable_clear_retry_circuit)
    monkeypatch.setattr(
        http_bridge_upstream_events_module,
        "_clear_http_bridge_quarantine",
        clear_http_bridge_quarantine,
    )
    if inactive_unknown_journal:
        original_lookup_request_targets = service._durable_bridge.lookup_request_targets

        async def lookup_inactive_unknown_target(**kwargs):
            lookup = await original_lookup_request_targets(**kwargs)
            assert lookup is not None
            return replace(
                lookup,
                state=HttpBridgeSessionState.CLOSED,
                lease_expires_at=datetime.now(timezone.utc),
            )

        if not tool_search_journal:
            monkeypatch.setattr(service._durable_bridge, "lookup_request_targets", lookup_inactive_unknown_target)
            monkeypatch.setattr(
                service._durable_bridge, "lookup_recovery_attempt", AsyncMock(return_value=SimpleNamespace())
            )
        prepared_recovery_texts: list[str] = []
        original_prepare_recovery_request = service._prepare_http_bridge_request

        def capture_recovery_request(request_payload, *args, **kwargs):
            request_state, request_text = original_prepare_recovery_request(request_payload, *args, **kwargs)
            if (
                tool_search_journal
                and request_payload.previous_response_id is None
                and isinstance(request_payload.input, list)
                and any(isinstance(item, dict) and item.get("id") == "tsc_retry" for item in request_payload.input)
            ):
                prepared_recovery_texts.append(request_text)
            return request_state, request_text

        monkeypatch.setattr(service, "_prepare_http_bridge_request", capture_recovery_request)
        claim_live_session = AsyncMock(side_effect=AssertionError("inactive UNKNOWN journal must not be claimed"))
        mark_recovery_attempt_replayed = AsyncMock(
            side_effect=AssertionError("inactive UNKNOWN journal must not be replayed")
        )
        monkeypatch.setattr(service._durable_bridge, "claim_live_session", claim_live_session)
        monkeypatch.setattr(
            service._durable_bridge,
            "mark_recovery_attempt_replayed",
            mark_recovery_attempt_replayed,
        )
    elif pending_tool_manifest:
        original_lookup_request_targets = service._durable_bridge.lookup_request_targets

        async def lookup_pending_tool_manifest(**kwargs):
            lookup = await original_lookup_request_targets(**kwargs)
            assert lookup is not None
            return replace(
                lookup,
                latest_pending_tool_calls={"call_owner_bound": "function_call"},
            )

        monkeypatch.setattr(service._durable_bridge, "lookup_request_targets", lookup_pending_tool_manifest)

    full_resend = [
        *historical_input,
        *(
            [
                {
                    "id": "tsc_retry",
                    "type": "tool_search_call",
                    "status": "completed",
                    "call_id": "call_search_retry",
                    "execution": "client",
                    "arguments": {"query": "search context"},
                },
                {
                    "id": "tso_retry",
                    "type": "tool_search_output",
                    "call_id": "call_search_retry",
                    "tools": [],
                    "status": "completed",
                    "execution": "client",
                },
            ]
            if replay_case in {"owner-bound-tool-history", "inactive-unknown-tool-search-journal"}
            else []
        ),
        *(
            []
            if not owner_bound_replay
            else [
                {
                    "type": "function_call",
                    "namespace": "collaboration",
                    "call_id": "call_owner_bound",
                    "name": "spawn_agent",
                    "arguments": "{}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_owner_bound",
                    "output": "completed",
                },
            ]
        ),
        *(
            []
            if replay_case
            in {
                "missing-prior-output",
                "pending-tool-manifest",
                "local-rebind-spool-reset-raises",
                "local-rebind-spool-reset-falsy",
            }
            else [
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "first answer"}],
                }
            ]
        ),
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "second question"}],
        },
    ]
    if prior_replay_ambiguous or prior_replay_ambiguous_after_event:
        full_resend = [
            {
                "role": "user",
                "content": [{"type": "input_text", "text": "second question"}],
            }
        ]
    elif pending_tool_manifest:
        full_resend = [
            *historical_input,
            {
                "type": "function_call",
                "call_id": "call_owner_bound",
                "name": "lookup",
                "arguments": "{}",
            },
            {
                "type": "function_call_output",
                "call_id": "call_owner_bound",
                "output": "completed",
            },
        ]
    second_payload = {
        "model": "gpt-5.1",
        "instructions": "Return exactly OK.",
        "input": full_resend,
        "previous_response_id": first_response_id,
        "stream": True,
    }
    if proxy_half_open_probe_return:
        # Native clients resend history without an explicit anchor; the bridge
        # injects the previous response ID before upstream rejects it as stale.
        second_payload.pop("previous_response_id")
    replay_payload_input = proxy_module.ResponsesRequest.model_validate(second_payload).to_payload()["input"]
    expected_replay_input = [
        {key: value for key, value in item.items() if key != "id"}
        if isinstance(item, dict) and item.get("type") in {"tool_search_call", "tool_search_output"}
        else item
        for item in cast(list[Any], replay_payload_input)
    ]
    if inactive_unknown_journal:
        if tool_search_journal:
            initial_response = await async_client.post(
                "/backend-api/codex/responses",
                json=second_payload,
                headers={**session_headers, "x-codex-turn-state": f"http_turn_stale_{case}"},
            )
            assert initial_response.status_code == 502
            assert len(rejecting_upstream.sent_text) == 1
            assert len(prepared_recovery_texts) == 1
            raw_fingerprint = durable_bridge_hash(prepared_recovery_texts[0])
            checkpoint = await service._durable_bridge.lookup_recovery_attempt(
                session_id=original_durable_session_id,
                request_fingerprint=raw_fingerprint,
            )
            assert checkpoint is not None and checkpoint.state.value == "unknown"
            monkeypatch.setattr(service._durable_bridge, "lookup_request_targets", lookup_inactive_unknown_target)
        failed_response = await async_client.post(
            "/backend-api/codex/responses",
            json=second_payload,
            headers={**session_headers, "x-codex-turn-state": f"http_turn_stale_{case}"},
        )
        assert failed_response.status_code == 502
        assert failed_response.json()["error"]["code"] == "bridge_continuity_persistence_failed"
        assert connected_account_ids == [owner_chatgpt_account_id]
        assert len(owner_upstream.sent_text) == 1
        assert len(rejecting_upstream.sent_text) == int(tool_search_journal)
        assert alternate_upstream.sent_text == []
        claim_live_session.assert_not_awaited()
        mark_recovery_attempt_replayed.assert_not_awaited()
        if tool_search_journal:
            assert "prior HTTP response outcome is ambiguous" in failed_response.json()["error"]["message"]
            assert len(prepared_recovery_texts) == 2
            assert prepared_recovery_texts[0] == prepared_recovery_texts[1]
            raw_body = json.loads(prepared_recovery_texts[0])
            assert raw_body.get("previous_response_id") is None
            assert raw_body["input"] == replay_payload_input
        return
    if account_neutral and newer_circuit_before_submit:
        failed_response = await async_client.post(
            "/backend-api/codex/responses",
            json=second_payload,
            headers={**session_headers, "x-codex-turn-state": f"http_turn_stale_{case}"},
        )
        assert failed_response.status_code == 503
        assert failed_response.json()["error"]["code"] == "upstream_request_timeout"
        assert connected_account_ids == (
            [owner_chatgpt_account_id, alternate_chatgpt_account_id]
            if account_neutral
            else [owner_chatgpt_account_id, owner_chatgpt_account_id]
        )
        assert len(owner_upstream.sent_text) == 1
        assert alternate_upstream.sent_text == []
        return
    if operation_fence_unavailable or spool_reset_unavailable or prior_replay_ambiguous or spool_reset_fail_closed:
        failed_response = await async_client.post(
            "/backend-api/codex/responses",
            json=second_payload,
            headers={**session_headers, "x-codex-turn-state": f"http_turn_stale_{case}"},
        )
        assert failed_response.status_code == 502
        assert failed_response.json()["error"]["code"] == "bridge_continuity_persistence_failed"
        assert connected_account_ids == [owner_chatgpt_account_id]
        assert len(owner_upstream.sent_text) == 1
        assert alternate_upstream.sent_text == []
        if spool_reset_raises:
            raising_reset_operation_event_spool.assert_awaited()
        if spool_reset_falsy:
            falsy_reset_operation_event_spool.assert_awaited()
        if spool_reset_raises or spool_reset_falsy:
            reset_operation_event_spool = (
                raising_reset_operation_event_spool if spool_reset_raises else falsy_reset_operation_event_spool
            )
            reset_call = reset_operation_event_spool.await_args
            assert reset_call is not None
            assert reset_call.kwargs["session_id"] == original_durable_session_id
            assert reset_call.kwargs["owner_epoch"] == original_durable_owner_epoch
        return
    if prior_replay_ambiguous_after_event or stale_rejection_after_event_first_attempt:
        failed_events = await _collect_sse_events(
            async_client,
            "/backend-api/codex/responses",
            json_body=second_payload,
            headers={**session_headers, "x-codex-turn-state": f"http_turn_stale_{case}"},
        )
        # The stream already emitted output, so the HTTP surface normalizes
        # the fail-closed exception to stream_incomplete. The safety contract
        # is that no anchored or unanchored replacement is dispatched.
        assert failed_events[-1]["response"]["error"]["code"] == "stream_incomplete"
        assert connected_account_ids == [owner_chatgpt_account_id]
        assert len(owner_upstream.sent_text) == 1
        assert alternate_upstream.sent_text == []
        return
    if forwarded_receiver:
        forwarded_chunks = [
            chunk
            async for chunk in service.stream_http_responses(
                proxy_module.ResponsesRequest.model_validate(second_payload),
                {**session_headers, "x-codex-turn-state": f"http_turn_stale_{case}"},
                codex_session_affinity=True,
                propagate_http_errors=True,
                forwarded_request=True,
                forwarded_affinity_kind="session_header",
                forwarded_affinity_key=session_headers["x-codex-session-id"],
            )
        ]
        second_events = [
            event
            for line in "".join(forwarded_chunks).splitlines()
            if line.startswith("data: ") and line[6:] != "[DONE]"
            if (event := json.loads(line[6:])).get("type") != "codex.keepalive"
        ]
    else:
        second_events = await _collect_sse_events(
            async_client,
            "/backend-api/codex/responses",
            json_body=second_payload,
            headers={**session_headers, "x-codex-turn-state": f"http_turn_stale_{case}"},
        )

    assert len(rejecting_upstream.sent_text) == 1
    if transport_only:
        assert second_events[-1]["response"]["error"]["code"] == "stream_incomplete"
        assert connected_account_ids == [owner_chatgpt_account_id]
        assert len(owner_upstream.sent_text) == 1
        assert alternate_upstream.sent_text == []
        return
    if account_neutral:
        assert second_events[-1]["response"]["id"] == "resp_stale_alternate_1"
        assert connected_account_ids == [owner_chatgpt_account_id, alternate_chatgpt_account_id]
        assert len(alternate_upstream.sent_text) == 1
        replay_payload = json.loads(alternate_upstream.sent_text[0])
        replay_connect_headers = {
            key.lower(): value for key, value in connect_headers_by_account[alternate_chatgpt_account_id].items()
        }
        assert not {"x-codex-session-id", "x-codex-turn-state"} & replay_connect_headers.keys()
        replay_selection = next(
            call
            for call in selection_calls
            if owner_account.id in cast(set[str], call.get("exclude_account_ids") or set())
        )
        assert replay_selection.get("preferred_account_id") is None
    elif owner_bound_replay:
        assert second_events[-1]["response"]["id"] == "resp_stale_owner_2"
        assert connected_account_ids == [owner_chatgpt_account_id, owner_chatgpt_account_id]
        assert alternate_upstream.sent_text == []
        replay_payload = json.loads(owner_upstream.sent_text[-1])
        replay_connect_headers = {
            key.lower(): value for key, value in connect_headers_by_account[owner_chatgpt_account_id].items()
        }
        assert replay_connect_headers["x-codex-session-id"] == session_headers["x-codex-session-id"]
        replay_selection = next(
            call for call in selection_calls if call.get("preferred_account_id") == owner_account.id
        )
        assert owner_account.id not in cast(set[str], replay_selection.get("exclude_account_ids") or set())
        assert "previous_response_id" not in replay_payload
        assert replay_payload["input"] == expected_replay_input
        retained_circuit = cast(Any, service)._http_bridge_retry_circuits[session.key]
        if circuit_advances_during_admission:
            assert retained_circuit.consecutive_failures >= 3
        else:
            # A verified full resend suppresses retry-circuit accounting for
            # the stale-anchor recovery, including a client-supplied anchor.
            assert retained_circuit.consecutive_failures == 2
        if not half_open_probe_return:
            assert retained_circuit.cooldown_until > time.monotonic()
        elif proxy_half_open_probe_return:
            # Proxy-owned continuity loss returns the probe and leaves an
            # elapsed marker so the next request can claim a fresh lease.
            assert retained_circuit.cooldown_until <= time.monotonic()
            assert retained_circuit.half_open_until == 0.0
            assert retained_circuit.half_open_owner_session is None
            assert retained_circuit.half_open_owner_token is None
            assert json.loads(rejecting_upstream.sent_text[0])["previous_response_id"] == first_response_id
        else:
            # The client-supplied stale anchor is not proxy continuity loss:
            # its safe full resend does not strike or return the active probe.
            assert retained_circuit.cooldown_until == 0.0
            assert retained_circuit.half_open_until > time.monotonic()
            assert retained_circuit.half_open_owner_session is session
            assert retained_circuit.half_open_owner_token is not None
        durable_clear_retry_circuit.assert_not_awaited()
        clear_http_bridge_quarantine.assert_called_once()
        if replay_case == "owner-bound-tool-history":
            # The next client resend still contains the original search IDs.
            followup = {"role": "user", "content": [{"type": "input_text", "text": "third question"}]}
            recovery_response_id = second_events[-1]["response"]["id"]
            third_events = await _collect_sse_events(
                async_client,
                "/backend-api/codex/responses",
                json_body={
                    **second_payload,
                    "previous_response_id": recovery_response_id,
                    "input": [*full_resend, followup],
                },
                headers={**session_headers, "x-codex-turn-state": f"http_turn_stale_{case}"},
            )
            assert third_events[-1]["response"]["id"] == "resp_stale_owner_3"
            next_upstream_payload = json.loads(owner_upstream.sent_text[-1])
            assert next_upstream_payload["previous_response_id"] == recovery_response_id
            assert next_upstream_payload["input"] == [followup]
    else:
        assert second_events[-1]["response"]["id"] == "resp_stale_owner_2"
        assert connected_account_ids == [owner_chatgpt_account_id, owner_chatgpt_account_id]
        assert alternate_upstream.sent_text == []
        replay_payload = json.loads(owner_upstream.sent_text[-1])
        replay_connect_headers = {
            key.lower(): value for key, value in connect_headers_by_account[owner_chatgpt_account_id].items()
        }
        assert replay_payload["previous_response_id"] == first_response_id
        if local_rebind_spool_reset_raises:
            # The anchored rebind keeps its anchor, so best-effort spool
            # cleanup must not turn a recoverable local error into a 502.
            raising_reset_operation_event_spool.assert_awaited()
        if local_rebind_spool_reset_falsy:
            # A refused best-effort reset must not remove the anchor or abort
            # the fenced local rebind.
            falsy_reset_operation_event_spool.assert_awaited()
        if local_rebind_spool_reset_raises or local_rebind_spool_reset_falsy:
            reset_operation_event_spool = (
                raising_reset_operation_event_spool
                if local_rebind_spool_reset_raises
                else falsy_reset_operation_event_spool
            )
            reset_call = reset_operation_event_spool.await_args
            assert reset_call is not None
            assert reset_call.kwargs["session_id"] == original_durable_session_id
            assert reset_call.kwargs["owner_epoch"] == original_durable_owner_epoch
    if account_neutral:
        assert "previous_response_id" not in replay_payload
        assert replay_payload["input"] == expected_replay_input
    assert replay_connect_headers["x-request-trace"] == "keep-me"
    if proxy_half_open_probe_return:
        third_events = await _collect_sse_events(
            async_client,
            "/backend-api/codex/responses",
            json_body={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": [
                    *full_resend,
                    *second_events[-1]["response"]["output"],
                    {"role": "user", "content": [{"type": "input_text", "text": "third question"}]},
                ],
                "stream": True,
            },
            headers=session_headers,
        )
        assert third_events[-1]["type"] == "response.completed"
        assert third_events[-1]["response"]["id"] == "resp_stale_owner_3"
        assert connected_account_ids == [owner_chatgpt_account_id] * 3
        assert alternate_upstream.sent_text == []


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_rebinds_after_upstream_invalid_request_previous_response_not_found_param(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_invalid_request_rebind",
        "http-bridge-invalid-request-rebind@example.com",
    )
    account = await _get_account(account_id)
    first_upstream = _FakeBridgeUpstreamWebSocket()
    recovered_upstream = _FakeBridgeUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return first_upstream
        return recovered_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "invalid-request-rebind",
        },
    )
    assert first.status_code == 200
    first_body = first.json()

    service = get_proxy_service_for_app(app_instance)
    async with service._http_bridge_lock:
        session = next(iter(service._http_bridge_sessions.values()))
        await _replace_http_bridge_upstream_reader(
            service,
            session,
            cast(proxy_module.UpstreamWebSocket, _InvalidRequestPreviousResponseUpstreamWebSocket()),
        )

    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello-again",
            "prompt_cache_key": "invalid-request-rebind",
            "previous_response_id": first_body["id"],
        },
    )

    assert second.status_code == 200
    assert second.json()["output"][0]["content"][0]["text"] == "OK"
    assert connect_count == 2


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_masks_anonymous_previous_response_not_found_with_inflight_request(
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    service = get_proxy_service_for_app(app_instance)
    upstream = _TwoSameAnchorFollowupsPreviousResponseNotFoundUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    async with app_instance.router.lifespan_context(app_instance):
        async with (
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as admin_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as first_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as second_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as third_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as fourth_client,
        ):
            account_id = await _import_account(
                admin_client,
                "acc_http_bridge_prev_nf_inflight",
                "http-bridge-prev-nf-inflight@example.com",
            )
            account = await _get_account(account_id)

            anchor_response = await first_client.post(
                "/v1/responses",
                json={
                    "model": "gpt-5.1",
                    "instructions": "Return exactly OK.",
                    "input": "hello-seed",
                    "prompt_cache_key": "previous-response-anchor-seed",
                },
            )

            first = asyncio.create_task(
                second_client.post(
                    "/v1/responses",
                    json={
                        "model": "gpt-5.1",
                        "instructions": "Return exactly OK.",
                        "input": "hello-a",
                        "prompt_cache_key": "previous-response-inflight-origin",
                        "previous_response_id": anchor_response.json()["id"],
                    },
                )
            )
            await _wait_for_event(upstream.first_followup_created)

            second = asyncio.create_task(
                third_client.post(
                    "/v1/responses",
                    json={
                        "model": "gpt-5.1",
                        "instructions": "Return exactly OK.",
                        "input": "hello-b",
                        "prompt_cache_key": "previous-response-inflight-anchor",
                        "previous_response_id": anchor_response.json()["id"],
                    },
                )
            )

            first_response, second_response = await asyncio.wait_for(
                asyncio.gather(first, second),
                timeout=_TEST_SYNC_TIMEOUT_SECONDS,
            )

            third_response = await fourth_client.post(
                "/v1/responses",
                json={
                    "model": "gpt-5.1",
                    "instructions": "Return exactly OK.",
                    "input": "hello-on-anchor-again",
                    "prompt_cache_key": "previous-response-after-error",
                },
            )

            assert not any(not future.done() for future in service._http_bridge_inflight_sessions.values())

    assert anchor_response.status_code == 200
    assert anchor_response.json()["output"][0]["content"][0]["text"] == "OK"
    assert first_response.status_code >= 400
    assert first_response.json()["error"]["code"] == "stream_incomplete"
    assert second_response.status_code >= 400
    assert second_response.json()["error"]["code"] == "stream_incomplete"
    assert "previous_response_not_found" not in first_response.json()["error"].get("code", "")
    assert "previous_response_not_found" not in first_response.json()["error"].get("message", "")
    assert "previous_response_not_found" not in second_response.json()["error"].get("code", "")
    assert "previous_response_not_found" not in second_response.json()["error"].get("message", "")
    assert third_response.status_code == 200
    assert third_response.json()["output"][0]["content"][0]["text"] == "OK"
    assert connect_count == 2


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_keeps_session_alive_after_foreign_previous_response_not_found(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_foreign_prev_nf_created",
        "http-bridge-foreign-prev-nf-created@example.com",
    )
    account = await _get_account(account_id)
    upstream = _ForeignPreviousResponseNotFoundAfterCreatedUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "foreign-previous-response-created",
        },
    )
    assert first.status_code == 200
    first_body = first.json()

    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "continue",
            "prompt_cache_key": "foreign-previous-response-created",
            "previous_response_id": first_body["id"],
        },
    )

    third = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "after error",
            "prompt_cache_key": "foreign-previous-response-created",
        },
    )

    assert second.status_code == 502
    assert second.json()["error"]["code"] == "stream_incomplete"
    assert "previous_response_not_found" not in second.json()["error"].get("code", "")
    assert "previous_response_not_found" not in second.json()["error"].get("message", "")
    assert third.status_code == 200
    assert third.json()["output"][0]["content"][0]["text"] == "OK"
    assert connect_count == 1
    assert upstream.closed is False


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_stream_keeps_session_alive_after_foreign_previous_response_not_found(
    async_client,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_foreign_prev_nf_created_stream",
        "http-bridge-foreign-prev-nf-created-stream@example.com",
    )
    account = await _get_account(account_id)
    upstream = _ForeignPreviousResponseNotFoundAfterCreatedUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first_events = await _collect_sse_events(
        async_client,
        "/v1/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "hello",
            "prompt_cache_key": "foreign-previous-response-created-stream",
            "stream": True,
        },
    )
    first_response = first_events[-1]["response"]

    second_events = await _collect_sse_events(
        async_client,
        "/v1/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "continue",
            "prompt_cache_key": "foreign-previous-response-created-stream",
            "previous_response_id": first_response["id"],
            "stream": True,
        },
    )

    third_events = await _collect_sse_events(
        async_client,
        "/v1/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "after error",
            "prompt_cache_key": "foreign-previous-response-created-stream",
            "stream": True,
        },
    )

    _assert_created_text_delta_completed(first_events)
    assert [event["type"] for event in second_events] == ["response.created", "response.failed"]
    _assert_created_text_delta_completed(third_events)
    assert second_events[-1]["response"]["error"]["code"] == "stream_incomplete"
    assert "previous_response_not_found" not in json.dumps(second_events[-1])
    assert third_events[-1]["response"]["output"][0]["content"][0]["text"] == "OK"
    assert connect_count == 1
    assert upstream.closed is False


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_stream_keeps_session_alive_after_anonymous_prev_nf_created_followup(
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    upstream = _AnonymousPreviousResponseNotFoundAfterCreatedUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    async with app_instance.router.lifespan_context(app_instance):
        async with (
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as admin_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as first_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as second_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as third_client,
        ):
            account_id = await _import_account(
                admin_client,
                "acc_http_bridge_anonymous_prev_nf_created_followup",
                "http-bridge-anonymous-prev-nf-created-followup@example.com",
            )
            account = await _get_account(account_id)

            first = asyncio.create_task(
                _collect_sse_events(
                    first_client,
                    "/v1/responses",
                    json_body={
                        "model": "gpt-5.1",
                        "instructions": "Return exactly OK.",
                        "input": "hello",
                        "prompt_cache_key": "anonymous-created-followup-stream",
                        "stream": True,
                    },
                )
            )
            await _wait_for_event(upstream.first_request_created)

            second = asyncio.create_task(
                _collect_sse_events(
                    second_client,
                    "/v1/responses",
                    json_body={
                        "model": "gpt-5.1",
                        "instructions": "Return exactly OK.",
                        "input": "continue",
                        "prompt_cache_key": "anonymous-created-followup-stream",
                        "previous_response_id": "resp_bridge_prev_anchor",
                        "stream": True,
                    },
                )
            )

            first_events, second_events = await asyncio.wait_for(
                asyncio.gather(first, second),
                timeout=_TEST_SYNC_TIMEOUT_SECONDS,
            )

            third_events = await _collect_sse_events(
                third_client,
                "/v1/responses",
                json_body={
                    "model": "gpt-5.1",
                    "instructions": "Return exactly OK.",
                    "input": "after error",
                    "prompt_cache_key": "anonymous-created-followup-stream",
                    "stream": True,
                },
            )

    _assert_created_text_delta_completed(first_events)
    assert [event["type"] for event in second_events] == ["response.created", "response.failed"]
    assert second_events[0]["response"]["id"] == "resp_bridge_followup_created"
    assert second_events[1]["response"]["id"] == "resp_bridge_followup_created"
    assert second_events[1]["response"]["error"]["code"] == "stream_incomplete"
    assert "previous_response_not_found" not in json.dumps(second_events[1])
    _assert_created_text_delta_completed(third_events)
    assert third_events[-1]["response"]["output"][0]["content"][0]["text"] == "OK"
    assert connect_count == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_stream_matches_previous_response_error_to_anchor_with_two_followups(
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    upstream = _TwoFollowupsPreviousResponseNotFoundUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    async with app_instance.router.lifespan_context(app_instance):
        async with (
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as admin_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as first_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as second_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as third_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as fourth_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as fifth_client,
        ):
            account_id = await _import_account(
                admin_client,
                "acc_http_bridge_two_followups_prev_nf",
                "http-bridge-two-followups-prev-nf@example.com",
            )
            account = await _get_account(account_id)

            first_response = await first_client.post(
                "/v1/responses",
                json={
                    "model": "gpt-5.1",
                    "instructions": "Return exactly OK.",
                    "input": "anchor-a",
                    "prompt_cache_key": "two-followups-prev-nf-stream",
                },
            )
            assert first_response.status_code == 200

            second_response = await second_client.post(
                "/v1/responses",
                json={
                    "model": "gpt-5.1",
                    "instructions": "Return exactly OK.",
                    "input": "anchor-b",
                    "prompt_cache_key": "two-followups-prev-nf-stream",
                },
            )
            assert second_response.status_code == 200

            third = asyncio.create_task(
                _collect_sse_events(
                    third_client,
                    "/v1/responses",
                    json_body={
                        "model": "gpt-5.1",
                        "instructions": "Return exactly OK.",
                        "input": "continue-a",
                        "prompt_cache_key": "two-followups-prev-nf-stream",
                        "previous_response_id": first_response.json()["id"],
                        "stream": True,
                    },
                )
            )
            await _wait_for_event(upstream.first_followup_created)

            fourth = asyncio.create_task(
                _collect_sse_events(
                    fourth_client,
                    "/v1/responses",
                    json_body={
                        "model": "gpt-5.1",
                        "instructions": "Return exactly OK.",
                        "input": "continue-b",
                        "prompt_cache_key": "two-followups-prev-nf-stream",
                        "previous_response_id": second_response.json()["id"],
                        "stream": True,
                    },
                )
            )

            third_events, fourth_events = await asyncio.wait_for(
                asyncio.gather(third, fourth),
                timeout=_TEST_SYNC_TIMEOUT_SECONDS,
            )

            fifth_events = await _collect_sse_events(
                fifth_client,
                "/v1/responses",
                json_body={
                    "model": "gpt-5.1",
                    "instructions": "Return exactly OK.",
                    "input": "after error",
                    "prompt_cache_key": "two-followups-prev-nf-stream",
                    "stream": True,
                },
            )

    assert [event["type"] for event in third_events] == ["response.created", "response.failed"]
    _assert_created_text_delta_completed(fourth_events)
    assert third_events[0]["response"]["id"] == "resp_bridge_followup_a"
    assert third_events[1]["response"]["id"] == "resp_bridge_followup_a"
    assert third_events[1]["response"]["error"]["code"] == "stream_incomplete"
    assert "previous_response_not_found" not in json.dumps(third_events[1])
    assert fourth_events[0]["response"]["id"] == "resp_bridge_followup_b"
    assert fourth_events[-1]["response"]["id"] == "resp_bridge_followup_b"
    assert fourth_events[-1]["response"]["output"][0]["content"][0]["text"] == "OK"
    _assert_created_text_delta_completed(fifth_events)
    assert fifth_events[-1]["response"]["output"][0]["content"][0]["text"] == "OK"
    assert connect_count == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_stream_masks_anonymous_previous_response_not_found_for_same_anchor_followups(
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    upstream = _TwoSameAnchorFollowupsPreviousResponseNotFoundUpstreamWebSocket()
    connect_count = 0

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    async with app_instance.router.lifespan_context(app_instance):
        async with (
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as admin_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as first_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as second_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as third_client,
            AsyncClient(transport=ASGITransport(app=app_instance), base_url="http://testserver") as fourth_client,
        ):
            account_id = await _import_account(
                admin_client,
                "acc_http_bridge_two_same_anchor_followups_prev_nf",
                "http-bridge-two-same-anchor-followups-prev-nf@example.com",
            )
            account = await _get_account(account_id)

            first_response = await first_client.post(
                "/v1/responses",
                json={
                    "model": "gpt-5.1",
                    "instructions": "Return exactly OK.",
                    "input": "anchor",
                    "prompt_cache_key": "two-same-anchor-followups-prev-nf-stream",
                },
            )
            assert first_response.status_code == 200

            second = asyncio.create_task(
                _collect_sse_events(
                    second_client,
                    "/v1/responses",
                    json_body={
                        "model": "gpt-5.1",
                        "instructions": "Return exactly OK.",
                        "input": "continue-a",
                        "prompt_cache_key": "two-same-anchor-followups-prev-nf-stream",
                        "previous_response_id": first_response.json()["id"],
                        "stream": True,
                    },
                )
            )
            await _wait_for_event(upstream.first_followup_created)

            third = asyncio.create_task(
                _collect_sse_events(
                    third_client,
                    "/v1/responses",
                    json_body={
                        "model": "gpt-5.1",
                        "instructions": "Return exactly OK.",
                        "input": "continue-b",
                        "prompt_cache_key": "two-same-anchor-followups-prev-nf-stream",
                        "previous_response_id": first_response.json()["id"],
                        "stream": True,
                    },
                )
            )

            second_events, third_events = await asyncio.wait_for(
                asyncio.gather(second, third),
                timeout=_TEST_SYNC_TIMEOUT_SECONDS,
            )

            fourth_events = await _collect_sse_events(
                fourth_client,
                "/v1/responses",
                json_body={
                    "model": "gpt-5.1",
                    "instructions": "Return exactly OK.",
                    "input": "after-error",
                    "prompt_cache_key": "two-same-anchor-followups-prev-nf-stream",
                    "stream": True,
                },
            )

    assert [event["type"] for event in second_events] == ["response.created", "response.failed"]
    assert [event["type"] for event in third_events] == ["response.created", "response.failed"]
    assert second_events[0]["response"]["id"] == "resp_bridge_followup_same_anchor_a"
    assert third_events[0]["response"]["id"] == "resp_bridge_followup_same_anchor_b"
    assert second_events[1]["response"]["error"]["code"] == "stream_incomplete"
    assert third_events[1]["response"]["error"]["code"] == "stream_incomplete"
    assert "previous_response_not_found" not in json.dumps(second_events[1])
    assert "previous_response_not_found" not in json.dumps(third_events[1])
    _assert_created_text_delta_completed(fourth_events)
    assert fourth_events[-1]["response"]["id"] == "resp_bridge_after_same_anchor_error"
    assert connect_count == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_ambiguous_send_failure_retires_session_for_followup_request(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_send_retry_followup",
        "http-bridge-send-retry-followup@example.com",
    )
    account = await _get_account(account_id)
    upstreams = [_FailingSendThenCloseUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket()]
    connect_count = 0
    service = get_proxy_service_for_app(app_instance)

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        upstream = upstreams[min(connect_count, len(upstreams) - 1)]
        connect_count += 1
        if isinstance(upstream, _FakeBridgeUpstreamWebSocket) and not upstream._messages.qsize():
            await upstream._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_retry_send_followup",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await upstream._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_retry_send_followup",
                                "object": "response",
                                "status": "completed",
                                "usage": {
                                    "input_tokens": 24,
                                    "output_tokens": 2,
                                    "total_tokens": 26,
                                    "input_tokens_details": {"cached_tokens": 20},
                                    "output_tokens_details": {"reasoning_tokens": 0},
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = {
        "model": "gpt-5.1",
        "instructions": "Return exactly OK.",
        "input": "retry-send-followup",
        "prompt_cache_key": "retry-send-followup-key",
    }
    first = await async_client.post("/v1/responses", json=payload)
    second = await async_client.post("/v1/responses", json=payload)

    assert first.status_code == 502
    assert first.json()["error"]["code"] == "stream_incomplete"
    assert second.status_code == 200
    assert connect_count == 2

    session_key = proxy_module._HTTPBridgeSessionKey(
        affinity_kind="prompt_cache",
        affinity_key="retry-send-followup-key",
        api_key_id=None,
    )
    async with service._http_bridge_lock:
        session = service._http_bridge_sessions[session_key]
        assert session.closed is False


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_stream_cancel_retires_session(
    async_client,
    app_instance,
    monkeypatch,
):
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_stream_cancel",
        "http-bridge-stream-cancel@example.com",
    )
    service = get_proxy_service_for_app(app_instance)
    account = await _get_account(account_id)
    fake_upstream = _CreatedOnlyUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return fake_upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    payload = proxy_module.ResponsesRequest(
        model="gpt-5.1",
        instructions="Return exactly OK.",
        input="cancel-stream",
        prompt_cache_key="cancel-stream-key",
    )
    stream = service._stream_via_http_bridge(
        payload,
        {},
        codex_session_affinity=False,
        propagate_http_errors=False,
        openai_cache_affinity=True,
        api_key=None,
        api_key_reservation=None,
        suppress_text_done_events=False,
        idle_ttl_seconds=120.0,
        codex_idle_ttl_seconds=900.0,
        max_sessions=128,
        queue_limit=8,
    )

    first_event = await stream.__anext__()
    assert "response.created" in first_event
    await stream.aclose()

    session_key = proxy_module._HTTPBridgeSessionKey(
        affinity_kind="prompt_cache",
        affinity_key="cancel-stream-key",
        api_key_id=None,
    )
    async with service._http_bridge_lock:
        session = service._http_bridge_sessions[session_key]
    async with session.pending_lock:
        assert not session.pending_requests
        assert session.queued_request_count == 0
    assert session.closed is True
    assert session.upstream_control.retire_after_drain is True
    assert fake_upstream.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("per_request", [False, True])
async def test_v1_responses_http_bridge_budget_exhaustion_after_first_event_stays_sse(
    async_client,
    app_instance,
    monkeypatch: pytest.MonkeyPatch,
    per_request: bool,
) -> None:
    class CreatedThenOversizedEventUpstream(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            if len(self.sent_text) >= 1:
                await super().send_text(text)
                return
            self.sent_text.append(text)
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_budget_after_commit",
                                "object": "response",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )

        async def emit_oversized_event(self) -> None:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.output_text.delta",
                            "response_id": "resp_budget_after_commit",
                            "delta": "x" * 2048,
                        },
                        separators=(",", ":"),
                    ),
                )
            )

    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_budget_after_commit",
        "http-bridge-budget-after-commit@example.com",
    )
    account = await _get_account(account_id)
    upstream = CreatedThenOversizedEventUpstream()
    budget = http_bridge_request_submit_module._HTTPBridgeLiveEventQueueByteBudget(
        max_bytes=16_384 if per_request else 2048
    )
    normalize_raised_proxy_error = Mock(wraps=http_bridge_streaming_module._partial_output_proxy_error_event_block)
    connect_count = 0

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        connect_count += 1
        return upstream

    if per_request:
        monkeypatch.setattr(http_bridge_request_submit_module, "_HTTP_BRIDGE_LIVE_EVENT_QUEUE_REQUEST_BYTES", 1024)
    monkeypatch.setattr(
        http_bridge_request_submit_module,
        "_HTTP_BRIDGE_LIVE_EVENT_QUEUE_BYTE_BUDGET",
        budget,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(
        http_bridge_streaming_module,
        "_partial_output_proxy_error_event_block",
        normalize_raised_proxy_error,
    )

    emitted = False
    first_send_paused = asyncio.Event()
    release_first_send = asyncio.Event()

    async def app_with_controlled_upstream(scope, receive, send):
        async def send_and_release(message):
            nonlocal emitted
            await send(message)
            body = message.get("body", b"")
            if not emitted and b'"id":"resp_budget_after_commit"' in body and b'"type":"response.created"' in body:
                emitted = True
                await upstream.emit_oversized_event()
                first_send_paused.set()
                await release_first_send.wait()

        await app_instance(scope, receive, send_and_release)

    first_task: asyncio.Task[Any] | None = None
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app_with_controlled_upstream), base_url="http://testserver"
        ) as client:
            try:
                first_task = asyncio.create_task(
                    client.post(
                        "/v1/responses",
                        json={
                            "model": "gpt-5.4",
                            "instructions": "Return exactly OK.",
                            "input": "exhaust the live event budget after response.created",
                            "prompt_cache_key": "budget-after-commit",
                            "stream": True,
                        },
                    )
                )
                await asyncio.wait_for(first_send_paused.wait(), timeout=3.0)
                # Run a healthy sibling on the same session while the first request
                # remains blocked at the ASGI send boundary after overflow.
                sibling_response = await asyncio.wait_for(
                    client.post(
                        "/v1/responses",
                        json={
                            "model": "gpt-5.4",
                            "instructions": "Return exactly OK.",
                            "input": "healthy sibling on same session",
                            "prompt_cache_key": "budget-after-commit",
                            "stream": True,
                        },
                    ),
                    timeout=3.0,
                )
                assert sibling_response.status_code == 200, sibling_response.text
                sibling_frames = [
                    parsed
                    for block in sibling_response.text.split("\n\n")
                    if block.strip()
                    if (parsed := proxy_module.parse_sse_data_json(block)) is not None
                    and parsed.get("type") != "codex.keepalive"
                ]
                _assert_created_text_delta_completed(sibling_frames)
                assert connect_count == 1

                release_first_send.set()
                response = await asyncio.wait_for(first_task, timeout=3.0)
            except BaseException:
                release_first_send.set()
                if first_task is not None and not first_task.done():
                    first_task.cancel()
                if first_task is not None:
                    await asyncio.gather(first_task, return_exceptions=True)
                raise
    finally:
        release_first_send.set()
        if first_task is not None and not first_task.done():
            first_task.cancel()
        if first_task is not None:
            await asyncio.gather(first_task, return_exceptions=True)

    assert response.status_code == 200, response.text
    assert emitted
    frames = [
        parsed
        for block in response.text.split("\n\n")
        if block.strip()
        if (parsed := proxy_module.parse_sse_data_json(block)) is not None and parsed.get("type") != "codex.keepalive"
    ]
    assert [frame["type"] for frame in frames] == ["response.created", "response.failed"]
    failure_response = frames[1]["response"]
    assert isinstance(failure_response, dict)
    failure_error = failure_response["error"]
    assert isinstance(failure_error, dict)
    assert failure_error["code"] == "upstream_unavailable"
    assert connect_count == 1

    assert budget.used_bytes == 0
    normalize_raised_proxy_error.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("virtual", [False, True])
@pytest.mark.parametrize("propagate_http_errors", [False, True])
async def test_http_bridge_terminal_flush_overflow_preserves_prefix_and_fails(
    async_client,
    app_instance,
    monkeypatch: pytest.MonkeyPatch,
    virtual: bool,
    propagate_http_errors: bool,
) -> None:
    account_id = await _import_account(async_client, "acc_flush_deadline", "flush-deadline@example.com")
    service = get_proxy_service_for_app(app_instance)
    clock = VirtualClock(monotonic_value=100.0) if virtual else REAL_CLOCK
    scheduler = VirtualScheduler(clock) if isinstance(clock, VirtualClock) else REAL_SCHEDULER
    monkeypatch.setattr(service, "_clock", clock)
    monkeypatch.setattr(service, "_scheduler", scheduler)
    monkeypatch.setattr(http_bridge_request_submit_module, "_HTTP_BRIDGE_LIVE_EVENT_QUEUE_REQUEST_BYTES", 512)
    payload = proxy_module.ResponsesRequest(model="gpt-5.4", instructions="Return OK.", input="flush deadline")
    api_key = _make_api_key_data(key_id="key_flush_deadline", assigned_account_ids=[account_id])
    reservation = proxy_module.ApiKeyUsageReservationData(
        reservation_id="res_flush_deadline",
        key_id=api_key.id,
        model=payload.model,
    )
    settled_calls: list[tuple[str, str]] = []
    released_calls: list[str] = []

    async def fake_settle_stream_api_key_usage(
        current_api_key,
        current_reservation,
        settlement,
        request_id,
        **kwargs: Any,
    ) -> bool:
        del current_api_key, request_id, kwargs
        if current_reservation is not None:
            settled_calls.append((current_reservation.reservation_id, settlement.status))
        return True

    async def fake_release_reservation(current_request_state) -> None:
        if current_request_state.api_key_reservation is not None:
            released_calls.append(current_request_state.api_key_reservation.reservation_id)

    monkeypatch.setattr(service, "_settle_stream_api_key_usage", fake_settle_stream_api_key_usage)
    monkeypatch.setattr(service, "_release_websocket_request_state_reservation", fake_release_reservation)
    request_state, _ = service._prepare_http_bridge_request(
        payload, {}, api_key=api_key, api_key_reservation=reservation, request_id="req_flush_deadline"
    )
    session = _make_dummy_bridge_session(proxy_module._HTTPBridgeSessionKey("prompt_cache", "flush-deadline", None))
    session.account = await _get_account(account_id)
    session.pending_requests.append(request_state)
    session.queued_request_count = 1
    queue = request_state.event_queue
    assert queue is not None
    baseline_bytes = http_bridge_request_submit_module._HTTP_BRIDGE_LIVE_EVENT_QUEUE_BYTE_BUDGET.used_bytes
    monkeypatch.setattr(service, "_submit_http_bridge_request", AsyncMock())
    monkeypatch.setattr(service, "_http_bridge_precreated_retry_cooldown_seconds", AsyncMock(return_value=0.0))

    async def dispatch(event: dict[str, Any]) -> None:
        await service._process_http_bridge_upstream_text(session, json.dumps(event, separators=(",", ":")))

    await dispatch({"type": "response.created", "response": {"id": "resp_flush_deadline", "status": "in_progress"}})
    stream = service._stream_http_bridge_session_events(
        session,
        request_state=request_state,
        text_data="{}",
        queue_limit=8,
        propagate_http_errors=propagate_http_errors,
        downstream_turn_state=None,
    )
    try:
        first = proxy_module.parse_sse_data_json(await anext(stream))
        assert first is not None and first["type"] == "response.created"
        assert request_state.event_queue_consumer_started
        for event in (
            {"type": "response.output_item.added", "item": {"id": "rs_flush", "type": "reasoning"}},
            {"type": "response.reasoning_summary_text.delta", "item_id": "rs_flush", "delta": "kept"},
        ):
            await dispatch({**event, "response_id": "resp_flush_deadline"})
        assert len(request_state.deferred_reasoning_downstream_texts) == 2
        assert queue.empty()
        assert http_bridge_request_submit_module._HTTP_BRIDGE_LIVE_EVENT_QUEUE_BYTE_BUDGET.used_bytes > baseline_bytes
        await dispatch(
            {
                "type": "response.reasoning_summary_text.delta",
                "response_id": "resp_flush_deadline",
                "item_id": "rs_flush",
                "delta": "LOST" * 200,
            }
        )
        assert request_state.deferred_reasoning_downstream_texts == []
        assert request_state.event_queue_revoked.is_set()
        request_state.bridge_request_deadline = clock.monotonic() + 60.0
        terminal_task = scheduler.create_task(
            dispatch(
                {
                    "type": "response.completed",
                    "response": {"id": "resp_flush_deadline", "status": "completed", "output": []},
                }
            )
        )
        if isinstance(scheduler, VirtualScheduler):
            await scheduler.advance(0)
        await asyncio.wait_for(terminal_task, timeout=2.0)
        assert request_state.event_queue_revoked.is_set()
        delivered = [first]
        async with asyncio.timeout(2.0):
            async for block in stream:
                event = proxy_module.parse_sse_data_json(block)
                if event is not None:
                    delivered.append(event)
        assert all(event["type"] != "response.completed" for event in delivered), delivered
        assert delivered[-1]["type"] == "response.failed"
        failure_response = delivered[-1]["response"]
        assert isinstance(failure_response, dict)
        failure_error = failure_response["error"]
        assert isinstance(failure_error, dict)
        assert failure_error["code"] == "upstream_unavailable"
        assert [event.get("delta") for event in delivered if "delta" in event] == ["kept"]
        assert [event["type"] for event in delivered] == [
            "response.created",
            "response.output_item.added",
            "response.reasoning_summary_text.delta",
            "response.failed",
        ]
        assert not session.pending_requests
        assert session.queued_request_count == 0
        assert request_state.api_key_reservation is None
        assert settled_calls == [(reservation.reservation_id, "success")]
        assert released_calls == []
    finally:
        await stream.aclose()
    assert http_bridge_request_submit_module._HTTP_BRIDGE_LIVE_EVENT_QUEUE_BYTE_BUDGET.used_bytes == baseline_bytes
    await asyncio.wait_for(asyncio.gather(*service._request_log_tasks), timeout=2.0)
    if isinstance(scheduler, VirtualScheduler):
        await scheduler.drain()
        assert scheduler.pending_timers == 0
        assert all(task.done() for task in scheduler.owned_tasks), [
            (task.get_name(), repr(task.get_coro())) for task in scheduler.owned_tasks if not task.done()
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_at", ["submit", "cooldown", "registration"])
@pytest.mark.parametrize("stream", [True, False])
async def test_v1_responses_http_bridge_liveness_failure_preserves_revoked_delayed_consumer_terminal(
    async_client,
    app_instance,
    monkeypatch: pytest.MonkeyPatch,
    pause_at: str,
    stream: bool,
) -> None:
    """A delayed route consumer receives the terminal failure after queue revocation."""

    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_liveness_queue",
        "http-bridge-liveness-queue@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    upstream = _LivenessFailOnSecondSendUpstreamWebSocket()
    live_event_budget = http_bridge_request_submit_module._HTTP_BRIDGE_LIVE_EVENT_QUEUE_BYTE_BUDGET
    baseline_budget_bytes = live_event_budget.used_bytes

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del preferred_account_id
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            exclude_account_ids,
            additional_limit_name,
            api_key,
        )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    first_submit_released = asyncio.Event()
    first_consumer_release = asyncio.Event()
    terminal_finalize_started = asyncio.Event()
    terminal_finalize_finished = asyncio.Event()
    release_terminal_finalize = asyncio.Event()
    submit_calls = 0
    original_submit = service._submit_http_bridge_request
    original_fail_pending = service._fail_pending_websocket_requests
    original_cooldown = service._http_bridge_precreated_retry_cooldown_seconds
    original_register = service._register_http_bridge_turn_state
    first_state = None
    first_owner_task = None

    async def pause_first_consumer() -> None:
        assert first_state is not None
        assert first_state.event_queue_consumer_attaching
        assert not first_state.event_queue_consumer_started
        first_submit_released.set()
        await first_consumer_release.wait()

    async def gated_submit(
        session,
        *,
        request_state,
        text_data,
        queue_limit,
        recovery_turn_state=None,
    ) -> None:
        nonlocal submit_calls, first_state, first_owner_task
        await original_submit(
            session,
            request_state=request_state,
            text_data=text_data,
            queue_limit=queue_limit,
            recovery_turn_state=recovery_turn_state,
        )
        submit_calls += 1
        if submit_calls == 1:
            first_state = request_state
            first_owner_task = asyncio.current_task()
            if pause_at == "submit":
                await pause_first_consumer()

    monkeypatch.setattr(service, "_submit_http_bridge_request", gated_submit)

    async def gated_cooldown(session) -> float:
        if pause_at == "cooldown" and asyncio.current_task() is first_owner_task:
            await pause_first_consumer()
        return await original_cooldown(session)

    async def gated_register(session, turn_state, *, synthesized: bool = False) -> bool:
        if pause_at == "registration" and asyncio.current_task() is first_owner_task:
            await pause_first_consumer()
        return await original_register(session, turn_state, synthesized=synthesized)

    monkeypatch.setattr(service, "_http_bridge_precreated_retry_cooldown_seconds", gated_cooldown)
    monkeypatch.setattr(service, "_register_http_bridge_turn_state", gated_register)

    async def gated_fail_pending(*args: Any, **kwargs: Any) -> bool:
        if kwargs.get("error_code") == UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE:
            terminal_finalize_started.set()
            await release_terminal_finalize.wait()
        result = await original_fail_pending(*args, **kwargs)
        if kwargs.get("error_code") == UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE:
            terminal_finalize_finished.set()
        return result

    monkeypatch.setattr(service, "_fail_pending_websocket_requests", gated_fail_pending)

    first_event_processed = asyncio.Event()
    original_process = service._process_http_bridge_upstream_text

    async def record_first_event(session, text, **kwargs):
        await original_process(session, text, **kwargs)
        if "response.created" in text:
            first_event_processed.set()

    monkeypatch.setattr(service, "_process_http_bridge_upstream_text", record_first_event)

    second_task: asyncio.Task[Any] | None = None
    first_events: list[dict[str, Any]] = []
    request_headers = {"x-codex-turn-state": "liveness-queue-regression"}

    async def collect_first_response() -> list[dict[str, Any]]:
        body = {
            "model": "gpt-5.4",
            "instructions": "Return exactly OK.",
            "input": "delayed-consumer-first",
            "prompt_cache_key": "liveness-queue-regression",
            "stream": stream,
        }
        if stream:
            return await _collect_sse_events(async_client, "/v1/responses", json_body=body, headers=request_headers)
        response = await async_client.post("/v1/responses", json=body, headers=request_headers)
        assert response.status_code == 502
        assert response.json()["error"]["code"] == UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE
        return []

    first_task = asyncio.create_task(collect_first_response())
    try:
        await asyncio.wait_for(first_submit_released.wait(), timeout=_TEST_SYNC_TIMEOUT_SECONDS)
        await asyncio.wait_for(upstream.first_response_queued.wait(), timeout=_TEST_SYNC_TIMEOUT_SECONDS)
        await asyncio.wait_for(first_event_processed.wait(), timeout=_TEST_SYNC_TIMEOUT_SECONDS)

        second_task = asyncio.create_task(
            async_client.post(
                "/v1/responses",
                json={
                    "model": "gpt-5.4",
                    "instructions": "Return exactly OK.",
                    "input": "trigger-liveness-failure",
                    "prompt_cache_key": "liveness-queue-regression",
                    "stream": True,
                },
                headers=request_headers,
            )
        )
        await asyncio.wait_for(terminal_finalize_started.wait(), timeout=_TEST_SYNC_TIMEOUT_SECONDS)

        # Let sibling liveness finalization finish while the first route
        # generator is still delayed. The real race is finalization-before-
        # attachment, not a consumer that happened to attach first.
        release_terminal_finalize.set()
        await asyncio.wait_for(terminal_finalize_finished.wait(), timeout=_TEST_SYNC_TIMEOUT_SECONDS)
        assert first_task.done() is False
        first_consumer_release.set()

        second_response = await asyncio.wait_for(second_task, timeout=_TEST_SYNC_TIMEOUT_SECONDS)
        assert second_response.status_code == 502
        assert second_response.json()["error"]["code"] == UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE
        first_events = await asyncio.wait_for(first_task, timeout=_TEST_SYNC_TIMEOUT_SECONDS)
    finally:
        first_consumer_release.set()
        release_terminal_finalize.set()
        if second_task is not None and not second_task.done():
            second_task.cancel()
        if second_task is not None:
            await asyncio.gather(second_task, return_exceptions=True)
        if not first_task.done():
            first_task.cancel()
        await asyncio.gather(first_task, return_exceptions=True)

    if stream:
        assert [event["type"] for event in first_events] == ["response.created", "response.failed"]
        # The queue is revoked before the delayed consumer attaches, but remains
        # retained while terminal finalization owns it. The consumer waits for and
        # receives that exact terminal failure instead of a synthetic truncation.
        assert first_events[-1]["response"]["error"]["code"] == UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE
    assert live_event_budget.used_bytes == baseline_budget_bytes


@pytest.mark.asyncio
async def test_http_bridge_preconsumer_keeps_terminal_and_eos_after_terminal_abort(
    async_client,
    app_instance,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_slow_terminal",
        "http-bridge-slow-terminal@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    payload = proxy_module.ResponsesRequest(
        model="gpt-5.4",
        instructions="Return exactly OK.",
        input="slow-terminal",
        prompt_cache_key="slow-terminal",
    )
    request_state, _ = service._prepare_http_bridge_request(
        payload,
        {},
        api_key=None,
        api_key_reservation=None,
        request_id="req_http_bridge_slow_terminal",
    )
    request_state.skip_request_log = True
    session = _make_dummy_bridge_session(proxy_module._HTTPBridgeSessionKey("prompt_cache", "slow-terminal", None))
    session.account = account
    session.pending_requests.append(request_state)
    session.queued_request_count = 1
    event_queue = request_state.event_queue
    assert event_queue is not None

    for event in (
        {
            "type": "response.created",
            "response": {"id": "resp_slow_terminal", "object": "response", "status": "in_progress"},
        },
        {
            "type": "response.output_text.delta",
            "response_id": "resp_slow_terminal",
            "delta": "OK",
        },
    ):
        await service._process_http_bridge_upstream_text(
            session,
            json.dumps(event, separators=(",", ":")),
        )
    assert event_queue.qsize() == 2

    request_state.operation_id = "op_slow_terminal"
    session.durable_session_id = "durable_slow_terminal"
    session.durable_owner_epoch = 1
    terminal_append_started = asyncio.Event()
    settle_terminal_event = AsyncMock()

    async def append_terminal_event(**_: Any) -> TerminalOperationEventAppendResult:
        terminal_append_started.set()
        return TerminalOperationEventAppendResult(persisted=False, settlement_required=True)

    monkeypatch.setattr(
        service,
        "_http_bridge_operation_event_batcher",
        SimpleNamespace(
            append_terminal_event=append_terminal_event,
            settle_terminal_event=settle_terminal_event,
        ),
    )
    terminal_task = asyncio.create_task(
        service._process_http_bridge_upstream_text(
            session,
            json.dumps(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_slow_terminal",
                        "object": "response",
                        "status": "completed",
                        "output": [],
                        "usage": {
                            "input_tokens": 1,
                            "output_tokens": 1,
                            "total_tokens": 2,
                            "input_tokens_details": {"cached_tokens": 0},
                            "output_tokens_details": {"reasoning_tokens": 0},
                        },
                    },
                },
                separators=(",", ":"),
            ),
        )
    )

    await _wait_for_event(terminal_append_started)
    await asyncio.wait_for(terminal_task, timeout=_TEST_SYNC_TIMEOUT_SECONDS)
    assert request_state.event_queue_revoked.is_set() is True

    monkeypatch.setattr(service, "_submit_http_bridge_request", AsyncMock())
    monkeypatch.setattr(service, "_http_bridge_precreated_retry_cooldown_seconds", AsyncMock(return_value=0.0))
    stream = service._stream_http_bridge_session_events(
        session,
        request_state=request_state,
        text_data="{}",
        queue_limit=8,
        propagate_http_errors=False,
        downstream_turn_state=None,
    )
    delivered_types: list[str] = []
    try:
        async with asyncio.timeout(_TEST_SYNC_TIMEOUT_SECONDS):
            async for event_block in stream:
                event_payload = proxy_module.parse_sse_data_json(event_block)
                if event_payload is not None:
                    delivered_types.append(cast(str, event_payload["type"]))
    finally:
        await stream.aclose()

    await asyncio.wait_for(terminal_task, timeout=_TEST_SYNC_TIMEOUT_SECONDS)
    assert delivered_types == [
        "response.created",
        "response.output_text.delta",
        "response.completed",
    ]
    settle_terminal_event.assert_awaited_once()


@pytest.mark.asyncio
async def test_prepare_http_bridge_request_preserves_existing_client_metadata(app_instance):
    service = get_proxy_service_for_app(app_instance)
    payload = proxy_module.ResponsesRequest.model_validate(
        {
            "model": "gpt-5.4",
            "instructions": "",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
            "client_metadata": {
                "bool_flag": True,
                "count": 2,
                "nested": {"enabled": False},
            },
        }
    )

    token = set_request_id("req_http_bridge_existing")
    try:
        first_request_state, text_data = service._prepare_http_bridge_request(
            payload,
            {"x-codex-turn-metadata": '{"turn_id":"turn_123","sandbox":"workspace-write"}'},
            api_key=None,
            api_key_reservation=None,
        )
        second_request_state, _ = service._prepare_http_bridge_request(
            payload,
            {"x-codex-turn-metadata": '{"turn_id":"turn_123","sandbox":"workspace-write"}'},
            api_key=None,
            api_key_reservation=None,
        )
    finally:
        reset_request_id(token)

    assert json.loads(text_data)["client_metadata"] == {
        "bool_flag": True,
        "count": 2,
        "nested": {"enabled": False},
        "x-codex-turn-metadata": '{"turn_id":"turn_123","sandbox":"workspace-write"}',
    }
    assert first_request_state.request_log_id == "req_http_bridge_existing"
    assert second_request_state.request_log_id == "req_http_bridge_existing"
    assert first_request_state.request_id.startswith("ws_")
    assert second_request_state.request_id.startswith("ws_")
    assert first_request_state.request_id != second_request_state.request_id


class _EventsWithoutCreatedUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """Streams response events but never ``response.created``, then closes.

    Models the #1534 production wedge: a reattached HTTP-bridge stream that
    delivers upstream response events whose ``response.created`` is never
    assigned, so the turn can only end without a completed response.
    """

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        for delta in ("thinking", " harder"):
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.reasoning_summary_text.delta", "delta": delta},
                        separators=(",", ":"),
                    ),
                )
            )
        await self._messages.put(_FakeUpstreamMessage("close", close_code=1000))


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_quarantines_reattach_that_streams_without_response_created(
    async_client, app_instance, monkeypatch
):
    """Regression for #1534: a reattach that streams events but never gets
    ``response.created`` must quarantine the session so the next request does
    not rebuild the identical anchored reattach and instead completes on the
    fresh no-anchor path."""
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, instance_id=socket.gethostname())
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_quarantine_silent",
        "http-bridge-quarantine-silent@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    http_bridge_quarantine_module._http_bridge_quarantine_registry(service).clear()
    first_upstream = _ClosingInterruptedCustomToolUpstreamWebSocket("resp_quarantine_source")
    wedged_upstream = _EventsWithoutCreatedUpstreamWebSocket("resp_quarantine_wedge")
    fresh_upstream = _FakeBridgeUpstreamWebSocket("resp_quarantine_fresh")
    upstreams = [first_upstream, wedged_upstream, fresh_upstream]
    connect_count = 0

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        nonlocal connect_count
        del headers, access_token, account_id_header, base_url, session
        connect_count += 1
        return upstreams[connect_count - 1]

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    session_headers = {"x-codex-session-id": "quarantine-silent-reattach"}
    historical_input = [
        {
            "type": "additional_tools",
            "role": "developer",
            "tools": [{"type": "custom", "name": "shell"}],
        },
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": "canonical Lite instructions"}],
        },
        {"role": "user", "content": [{"type": "input_text", "text": "leading question"}]},
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "first question"}],
        },
        {
            "type": "custom_tool_call",
            "call_id": "call_historical_shell",
            "name": "shell",
            "input": "printf historical",
        },
        {
            "role": "developer",
            "content": [{"type": "input_text", "text": "historical control"}],
        },
        {
            "type": "custom_tool_call_output",
            "call_id": "call_historical_shell",
            "output": "historical",
        },
    ]
    first = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": historical_input,
            },
            headers=session_headers,
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert first.status_code == 200, first.text

    full_resend = [
        *historical_input,
        {
            "type": "custom_tool_call",
            "call_id": "call_custom_shell",
            "name": "shell",
            "input": "pwd",
        },
        {
            "type": "custom_tool_call_output",
            "call_id": "call_custom_shell",
            "output": "/workspace",
        },
    ]
    second = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": [*historical_input, full_resend[-1]],
            },
            headers=session_headers,
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    # The reattach injected the durable anchor and then wedged: events flowed
    # but response.created never arrived, so the turn fails terminally.
    assert second.status_code != 200
    assert len(wedged_upstream.sent_text) == 1
    wedged_payload = json.loads(wedged_upstream.sent_text[0])
    assert wedged_payload["previous_response_id"] == "resp_bridge_custom_1"
    quarantined_entries = [
        entry
        for entry in http_bridge_quarantine_module._http_bridge_quarantine_registry(service).values()
        if entry.quarantined_until > time.monotonic()
    ]
    assert len(quarantined_entries) == 1
    assert quarantined_entries[0].reason == "reattach_missing_response_created"

    third = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": full_resend,
            },
            headers=session_headers,
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    # The quarantined key must not rebuild the identical anchored reattach:
    # the client's own full resend goes upstream unanchored and completes.
    assert third.status_code == 200, third.text
    assert third.json()["id"] == "resp_quarantine_fresh_1"
    assert connect_count == 3
    assert len(fresh_upstream.sent_text) == 1
    fresh_payload = json.loads(fresh_upstream.sent_text[0])
    assert "previous_response_id" not in fresh_payload
    assert fresh_payload["input"] == full_resend
    # The completed response on the fresh path clears the quarantine again.
    assert not [
        entry
        for entry in http_bridge_quarantine_module._http_bridge_quarantine_registry(service).values()
        if entry.quarantined_until > time.monotonic()
    ]


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_quarantined_unsafe_full_resend_fails_closed(
    async_client, app_instance, monkeypatch
):
    """A quarantined anchor must not be bypassed by an incomplete resend.

    A full resend whose fresh suffix omits the prior output cannot safely run
    without the anchor. It therefore keeps the proxy-owned anchor and returns
    the existing poisoned-anchor response before dispatching upstream.
    """
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, instance_id=socket.gethostname())
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_quarantine_unsafe_suffix",
        "http-bridge-quarantine-unsafe-suffix@example.com",
    )
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    http_bridge_quarantine_module._http_bridge_quarantine_registry(service).clear()
    first_upstream = _ClosingInterruptedCustomToolUpstreamWebSocket("resp_quarantine_unsafe_source")
    wedged_upstream = _EventsWithoutCreatedUpstreamWebSocket("resp_quarantine_unsafe_wedge")
    fresh_upstream = _FakeBridgeUpstreamWebSocket("resp_quarantine_unsafe_fresh")
    upstreams = [first_upstream, wedged_upstream, fresh_upstream]
    connect_count = 0

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        nonlocal connect_count
        del headers, access_token, account_id_header, base_url, session
        connect_count += 1
        return upstreams[connect_count - 1]

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    # The turn-state header makes the bridge session a true Codex continuity
    # session (``session.codex_session``), which is what arms the session-level
    # anchor injection this regression guards against.
    session_headers = {
        "x-codex-session-id": "quarantine-unsafe-suffix-reattach",
        "x-codex-turn-state": "http_turn_quarantine_unsafe_suffix",
    }
    historical_input = [
        {"role": "user", "content": [{"type": "input_text", "text": "leading question"}]},
        {
            "type": "additional_tools",
            "role": "developer",
            "tools": [{"type": "custom", "name": "shell"}],
        },
        {
            "type": "message",
            "role": "developer",
            "content": [{"type": "input_text", "text": "canonical Lite instructions"}],
        },
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "first question"}],
        },
        {
            "type": "custom_tool_call",
            "call_id": "call_historical_shell",
            "name": "shell",
            "input": "printf historical",
        },
        {
            "role": "developer",
            "content": [{"type": "input_text", "text": "historical control"}],
        },
        {
            "type": "custom_tool_call_output",
            "call_id": "call_historical_shell",
            "output": "historical",
        },
    ]
    first = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": historical_input,
            },
            headers=session_headers,
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert first.status_code == 200, first.text

    full_resend = [
        *historical_input,
        {
            "type": "custom_tool_call",
            "call_id": "call_custom_shell",
            "name": "shell",
            "input": "pwd",
        },
        {
            "type": "custom_tool_call_output",
            "call_id": "call_custom_shell",
            "output": "/workspace",
        },
    ]
    second = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": full_resend,
            },
            headers=session_headers,
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    # The reattach injected the durable anchor and then wedged: the key is now
    # quarantined.
    assert second.status_code != 200
    assert len(wedged_upstream.sent_text) == 1
    assert json.loads(wedged_upstream.sent_text[0])["previous_response_id"] == "resp_bridge_custom_1"
    assert [
        entry
        for entry in http_bridge_quarantine_module._http_bridge_quarantine_registry(service).values()
        if entry.quarantined_until > time.monotonic()
    ]

    # Full resend whose durable prefix is trimmable but whose fresh suffix is
    # a plain user turn: it neither retains the prior output nor matches the
    # pending tool calls, so the safe-fresh-context proof fails.
    unsafe_suffix_resend = [
        *historical_input,
        {"role": "user", "content": [{"type": "input_text", "text": "follow-up without prior output"}]},
    ]
    third = await asyncio.wait_for(
        async_client.post(
            "/v1/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": unsafe_suffix_resend,
            },
            headers=session_headers,
        ),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    # The incomplete resend must retain the dead anchor and fail before any
    # fresh upstream socket is used; sending it unanchored would lose context.
    assert third.status_code == 404, third.text
    assert third.json()["error"]["code"] == "bridge_previous_response_not_found"
    assert connect_count == 2
    assert not fresh_upstream.sent_text


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_successor_claim_fences_the_retiring_release(
    async_client, app_instance, monkeypatch
):
    """Deterministic route-level regression for issue #1695.

    The retiring session's teardown releases its durable row concurrently with
    the next request's successor claim. Here the predecessor's release is held
    captive until the successor's claim (and its 200) have completed, then let
    loose — on the pre-fix code the release still matched the fence (the
    same-owner claim kept the epoch) and closed the row out from under the
    live successor; the claim must advance the epoch so the late release
    no-ops and a third turn keeps working.
    """
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, instance_id=socket.gethostname())
    account_id = await _import_account(async_client, "acc_http_bridge_fence", "http-bridge-fence@example.com")
    account = await _get_account(account_id)
    upstreams = [_ClosingBridgeUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket(), _FakeBridgeUpstreamWebSocket()]
    connect_count = 0

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers, access_token, account_id_header, *, base_url=None, session=None
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_count
        upstream = upstreams[connect_count]
        connect_count += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    service = get_proxy_service_for_app(app_instance)
    coordinator = service._durable_bridge
    real_release = coordinator.release_live_session
    release_gate = asyncio.Event()
    captive_releases: list[dict] = []

    async def captive_release_live_session(**kwargs):
        if not release_gate.is_set():
            captive_releases.append(kwargs)
            return None
        return await real_release(**kwargs)

    monkeypatch.setattr(coordinator, "release_live_session", captive_release_live_session)

    payload = {
        "model": "gpt-5.1",
        "instructions": "Return exactly OK.",
        "input": "hello",
        "prompt_cache_key": f"http-bridge-fence-thread-{account_id}",
    }
    first = await asyncio.wait_for(async_client.post("/v1/responses", json=payload), timeout=_TEST_SYNC_TIMEOUT_SECONDS)
    assert first.status_code == 200
    # The successor claims while the predecessor's release is still captive —
    # the ordering the CI flake hits nondeterministically.
    second = await asyncio.wait_for(
        async_client.post("/v1/responses", json=payload), timeout=_TEST_SYNC_TIMEOUT_SECONDS
    )
    assert second.status_code == 200, second.text
    assert captive_releases, "the retiring session must have attempted its durable release"

    # Let the predecessor's release land late, fenced on its old epoch.
    release_gate.set()
    for kwargs in captive_releases:
        await real_release(**kwargs)

    # The late release must not have closed the successor's row: a third turn
    # on the same key keeps working instead of failing with 409.
    third = await asyncio.wait_for(async_client.post("/v1/responses", json=payload), timeout=_TEST_SYNC_TIMEOUT_SECONDS)
    assert third.status_code == 200, third.text


class _DeniesAnchoredTurnUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """Completes unanchored turns and denies any turn that arrives with an anchor."""

    async def send_text(self, text: str) -> None:
        payload = json.loads(text)
        previous_response_id = payload.get("previous_response_id")
        if previous_response_id is None:
            await super().send_text(text)
            return
        self.sent_text.append(text)
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "error",
                        "status": 400,
                        "error": {
                            "type": "invalid_request_error",
                            "code": "previous_response_not_found",
                            "message": f"Previous response with id '{previous_response_id}' not found.",
                            "param": "previous_response_id",
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/responses", "/backend-api/codex/responses"])
@pytest.mark.parametrize("fence", ["tombstone", "poison"])
@pytest.mark.parametrize(
    "request_kind",
    ["full", "cached-miss", "delta", "explicit", "sibling", "other-scope", "conversation", "conversation-resend"],
)
@pytest.mark.parametrize("identity", ["thread", "legacy-session"])
async def test_http_bridge_split_turn_state_row_honors_thread_anchor_fence(
    async_client, app_instance, monkeypatch, path, fence, request_kind, identity
):
    dashboard = _make_dashboard_settings()
    dashboard.api_key_auth_enabled = True
    _install_proxy_settings(monkeypatch, app_settings=_make_app_settings(enabled=True), dashboard_settings=dashboard)
    key_response = await async_client.post("/api/api-keys/", json={"name": "split-anchor"})
    assert key_response.status_code == 200
    auth = {
        "Authorization": f"Bearer {key_response.json()['key']}",
        "User-Agent": "codex-tui/0.163.0 (Ubuntu 24.4.0; x86_64)",
        "originator": "codex_cli_rs",
    }
    owner_id = await _import_account(async_client, "acc_split_anchor", "split-anchor@example.com")
    owner = await _get_account(owner_id)
    upstreams: list[_FakeBridgeUpstreamWebSocket] = []

    async def fresh_account(self, target, *, force=False, timeout_seconds):
        return target

    async def connect(headers, access_token, account_id_header, *, base_url=None, session=None):
        assert account_id_header == owner.chatgpt_account_id
        upstream = _FakeBridgeUpstreamWebSocket(f"resp_split_{len(upstreams)}")
        upstreams.append(upstream)
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fresh_account)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    headers = {**auth, "session_id": "split-process", "thread-id": "split-thread"}
    if identity == "legacy-session":
        del headers["thread-id"]
    historical_input = [{"role": "user", "content": "original question"}]
    body = {"model": "gpt-5.1", "instructions": "Return exactly OK.", "stream": True}
    first, first_headers = await _collect_sse_events_with_headers(
        async_client, path, json_body={**body, "input": historical_input}, headers=headers
    )
    turn_state = first_headers["x-codex-turn-state"]
    response_id = first[-1]["response"]["id"]
    headers["x-codex-turn-state"] = turn_state
    service = get_proxy_service_for_app(app_instance)
    async with service._http_bridge_lock:
        original = next(iter(service._http_bridge_sessions.values()))
    await service._close_http_bridge_session(original)

    # Historical layout observed in production: an exact turn-state alias
    # points to an older same-account row retaining an anchor, while local
    # acquisition falls back to the thread key whose anchor was abandoned.
    async with SessionLocal() as db:
        current = (await db.execute(select(HttpBridgeSessionRecord))).scalar_one()
        stale = HttpBridgeSessionRecord(
            id="split-stale-row",
            session_key_kind="turn_state_header",
            session_key_value=turn_state,
            session_key_hash=sha256(turn_state.encode()).hexdigest(),
            api_key_scope=current.api_key_scope,
            account_id=owner_id,
            model="gpt-5.1",
            state=HttpBridgeSessionState.CLOSED,
            latest_turn_state=turn_state,
            latest_response_id=response_id,
            latest_input_item_count=len(historical_input),
            latest_input_full_fingerprint=proxy_module._fingerprint_input_items(historical_input),
        )
        db.add(stale)
        await db.flush()
        await db.execute(
            update(HttpBridgeSessionAlias)
            .where(HttpBridgeSessionAlias.alias_kind == "turn_state")
            .values(session_id=stale.id)
        )
        current.latest_response_id = None
        current.latest_input_item_count = None
        current.latest_input_full_fingerprint = None
        await db.commit()

    fence_key = original.key
    if request_kind == "other-scope":
        other_key_response = await async_client.post("/api/api-keys/", json={"name": "other-scope"})
        assert other_key_response.status_code == 200
        fence_key = replace(fence_key, api_key_id=other_key_response.json()["id"])
    if request_kind == "sibling":
        headers["thread-id" if identity == "thread" else "session_id"] = "sibling-thread"
    await service._durable_bridge.persist_retry_circuit(
        session_key_kind=fence_key.affinity_kind,
        session_key_value=fence_key.affinity_key,
        api_key_id=fence_key.api_key_id,
        consecutive_failures=0 if fence == "tombstone" else 2,
        cooldown_until_epoch=0.0,
        last_detail="anchor_abandoned" if fence == "tombstone" else "stream_incomplete",
        updated_at_epoch=time.time(),
    )
    # A prior failed submit already loaded this key's fence in the observed
    # reconnect loop. Keep the separate planning-cache race out of this
    # regression: the bug is ignoring a known fence under the fallback key.
    if request_kind not in {"other-scope", "cached-miss"}:
        assert await service._load_http_bridge_retry_circuit(original)
    full_input = [*historical_input, {"role": "user", "content": "continue"}]
    if request_kind in {"full", "cached-miss"}:
        full_input.insert(
            len(historical_input),
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "OK"}],
            },
        )
    retry_body = {**body, "input": full_input}
    if request_kind == "delta":
        retry_body["input"] = "continue"
    elif request_kind == "conversation":
        retry_body.update(input="continue", conversation="conv_split")
    elif request_kind == "conversation-resend":
        retry_body["conversation"] = "conv_split"
    elif request_kind == "explicit":
        retry_body["previous_response_id"] = response_id
    async with _client_reporting_committed_stream_failures(app_instance) as client:
        if request_kind == "cached-miss":
            # A fence written after the planning cache's confirmed miss is
            # first learned at submit. That first refusal must not loop:
            # the very next full resend sees it through the fallback key.
            first_refusal_body = {
                **retry_body,
                "input": [*historical_input, {"role": "user", "content": "continue"}],
            }
            first_refusal = await client.post(path, json=first_refusal_body, headers=headers)
            assert first_refusal.status_code == 404, first_refusal.text
            assert all(not upstream.sent_text for upstream in upstreams[1:])
        retry = await client.post(path, json=retry_body, headers=headers)
    if request_kind == "delta":
        assert retry.status_code == 404, retry.text
        assert retry.json()["error"]["code"] == "bridge_previous_response_not_found"
        assert all(not upstream.sent_text for upstream in upstreams[1:])
        return
    assert retry.status_code == 200, retry.text
    assert "response.completed" in retry.text
    forwarded = json.loads(upstreams[-1].sent_text[0])
    if request_kind in {"full", "cached-miss"}:
        assert "previous_response_id" not in forwarded
        assert forwarded["input"] == full_input
    elif request_kind in {"conversation", "conversation-resend"}:
        assert forwarded["conversation"] == "conv_split"
        assert "previous_response_id" not in forwarded
    else:
        assert forwarded["previous_response_id"] == response_id
    if request_kind in {"full", "cached-miss"}:
        headers["x-codex-turn-state"] = retry.headers["x-codex-turn-state"]
        later = await _collect_sse_events(
            async_client, path, json_body={**body, "input": "one more turn"}, headers=headers
        )
        assert later[-1]["type"] == "response.completed"


@pytest.mark.asyncio
async def test_http_bridge_live_turn_state_alias_ignores_fallback_tombstone(async_client, app_instance, monkeypatch):
    dashboard = _make_dashboard_settings()
    dashboard.api_key_auth_enabled = True
    _install_proxy_settings(monkeypatch, app_settings=_make_app_settings(enabled=True), dashboard_settings=dashboard)
    key_response = await async_client.post("/api/api-keys/", json={"name": "live-alias-tombstone"})
    assert key_response.status_code == 200
    auth = {
        "Authorization": f"Bearer {key_response.json()['key']}",
        "User-Agent": "codex-tui/0.163.0 (Ubuntu 24.4.0; x86_64)",
        "originator": "codex_cli_rs",
    }
    owner_id = await _import_account(async_client, "acc_live_alias_tombstone", "live-alias-tombstone@example.com")
    owner = await _get_account(owner_id)
    upstreams: list[_FakeBridgeUpstreamWebSocket] = []

    async def fresh_account(self, target, *, force=False, timeout_seconds):
        return target

    async def connect(headers, access_token, account_id_header, *, base_url=None, session=None):
        assert account_id_header == owner.chatgpt_account_id
        upstream = _FakeBridgeUpstreamWebSocket(f"resp_live_alias_{len(upstreams)}")
        upstreams.append(upstream)
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fresh_account)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    historical_input = [{"role": "user", "content": "original question"}]
    body = {"model": "gpt-5.1", "instructions": "Return exactly OK.", "stream": True}
    first, first_headers = await _collect_sse_events_with_headers(
        async_client,
        "/v1/responses",
        json_body={**body, "input": historical_input},
        headers={**auth, "session_id": "live-alias-process", "thread-id": "live-alias-thread"},
    )
    turn_state = first_headers["x-codex-turn-state"]
    response_id = first[-1]["response"]["id"]
    service = get_proxy_service_for_app(app_instance)
    async with service._http_bridge_lock:
        original = next(iter(service._http_bridge_sessions.values()))

    async with SessionLocal() as db:
        current = (await db.execute(select(HttpBridgeSessionRecord))).scalar_one()
        stale = HttpBridgeSessionRecord(
            id="live-alias-turn-state-row",
            session_key_kind="turn_state_header",
            session_key_value=turn_state,
            session_key_hash=sha256(turn_state.encode()).hexdigest(),
            api_key_scope=current.api_key_scope,
            account_id=owner_id,
            model="gpt-5.1",
            state=HttpBridgeSessionState.CLOSED,
            latest_turn_state=turn_state,
            latest_response_id=response_id,
            latest_input_item_count=len(historical_input),
            latest_input_full_fingerprint=proxy_module._fingerprint_input_items(historical_input),
        )
        db.add(stale)
        await db.flush()
        await db.execute(
            update(HttpBridgeSessionAlias)
            .where(HttpBridgeSessionAlias.alias_kind == "turn_state")
            .values(session_id=stale.id)
        )
        await db.commit()

    fallback_key = proxy_module._HTTPBridgeSessionKey(
        "thread_header", "abandoned-fallback-thread", original.key.api_key_id
    )
    await service._durable_bridge.persist_retry_circuit(
        session_key_kind=fallback_key.affinity_kind,
        session_key_value=fallback_key.affinity_key,
        api_key_id=fallback_key.api_key_id,
        consecutive_failures=0,
        cooldown_until_epoch=0.0,
        last_detail="anchor_abandoned",
        updated_at_epoch=time.time(),
    )
    await service._ensure_http_bridge_retry_circuit_loaded_for_key(fallback_key, request_model="gpt-5.1")

    resend_headers = {
        **auth,
        "session_id": "live-alias-process",
        "thread-id": "abandoned-fallback-thread",
        "x-codex-turn-state": turn_state,
    }
    resend_body = {
        **body,
        "input": [*historical_input, {"role": "user", "content": "continue"}],
    }
    async with _client_reporting_committed_stream_failures(app_instance) as client:
        retry = await client.post("/v1/responses", json=resend_body, headers=resend_headers)
    assert retry.status_code == 200, retry.text
    assert "response.completed" in retry.text
    assert len(upstreams) == 1
    forwarded = json.loads(upstreams[0].sent_text[1])
    assert forwarded["previous_response_id"] == response_id
    assert forwarded["input"] == [{"role": "user", "content": "continue"}]


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_stops_reinjecting_an_anchor_upstream_denied(
    async_client,
    app_instance,
    monkeypatch,
    caplog,
):
    """A denied proxy-injected anchor must not be re-injected into the next turn.

    Regression for the amplification in issue #1852: the denial leaves the dead
    anchor in the session, the next full resend is trimmed against its stored
    prefix, and upstream then receives a suffix of the conversation behind an id
    it has already refused.
    """
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_http_bridge_denied_anchor",
        "http-bridge-denied-anchor@example.com",
    )
    account = await _get_account(account_id)
    upstream = _DeniesAnchoredTurnUpstreamWebSocket()

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del self, deadline, request_id, kind, request_stage, sticky_key, sticky_kind
        del reallocate_sticky, sticky_max_age_seconds, prefer_earlier_reset_accounts
        del routing_strategy, model, exclude_account_ids, additional_limit_name
        del api_key, preferred_account_id
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    headers = {"session_id": "http-bridge-denied-anchor-session"}

    def _user_item(text: str) -> dict[str, Any]:
        return {"role": "user", "content": [{"type": "input_text", "text": text}]}

    turn_one_input = [_user_item("turn one")]
    turn_two_input = [*turn_one_input, _user_item("turn two")]
    turn_three_input = [*turn_two_input, _user_item("turn three")]

    caplog.set_level(logging.WARNING, logger="app.modules.proxy.service")

    first = await async_client.post(
        "/backend-api/codex/responses",
        json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": turn_one_input},
        headers=headers,
    )
    assert first.status_code == 200

    second = await async_client.post(
        "/backend-api/codex/responses",
        json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": turn_two_input},
        headers=headers,
    )
    assert second.status_code == 502
    assert second.json()["error"]["code"] == "stream_incomplete"

    third = await async_client.post(
        "/backend-api/codex/responses",
        json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": turn_three_input},
        headers=headers,
    )
    assert third.status_code == 200

    dispatched = [json.loads(text) for text in upstream.sent_text]
    anchored = [frame for frame in dispatched if frame.get("previous_response_id") is not None]
    assert anchored, "expected the proxy to inject an anchor on the second turn"

    final = dispatched[-1]
    assert final.get("previous_response_id") is None, (
        f"the denied anchor was re-injected into a later turn: {final.get('previous_response_id')}"
    )
    assert len(final["input"]) == len(turn_three_input), (
        "the later turn was trimmed against the denied anchor's stored prefix"
    )

    # No client supplied an anchor in this test, so every anchor the diagnostics
    # describe must be attributed to the proxy that injected it.
    continuity_diagnostics = [
        record.getMessage() for record in caplog.records if "continuity_fail_closed" in record.getMessage()
    ]
    assert continuity_diagnostics, "expected the denial to be recorded"
    assert not [line for line in continuity_diagnostics if "previous_response_source=client_supplied" in line], (
        "an anchored recovery retry reported a proxy-injected anchor as client-supplied"
    )


# --- Reproduction for #2364: the denied-anchor refusal must reach native Codex clients ---


def _install_denied_anchor_bridge_fakes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    account: Account,
    upstream: _DeniesAnchoredTurnUpstreamWebSocket,
) -> None:
    """Pin selection, token refresh, and the upstream connect to one fake that
    denies every anchored turn."""

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del self, deadline, request_id, kind, request_stage, sticky_key, sticky_kind
        del reallocate_sticky, sticky_max_age_seconds, prefer_earlier_reset_accounts
        del routing_strategy, model, exclude_account_ids, additional_limit_name
        del api_key, preferred_account_id
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)


@contextlib.asynccontextmanager
async def _client_reporting_committed_stream_failures(app_instance) -> AsyncGenerator[AsyncClient, None]:
    """Yield a client that sees what a real ASGI server hands a real client.

    ``ASGITransport`` re-raises an exception that escapes the application, which
    hides the shape issue #2364 is about: uvicorn logs the escaped
    ``ProxyResponseError`` and closes the socket, so the client is left holding
    the already-committed ``200`` with an empty body rather than an exception.
    """
    async with AsyncClient(
        transport=ASGITransport(app=app_instance, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield client


def _assert_denied_anchor_fence_refused_before_dispatch(caplog) -> None:
    """The before-dispatch fence, not the plain upstream denial, must be what
    failed the turn.

    Both paths end in a ``stream_incomplete`` 502 for a non-native client, so a
    scenario that drifted onto the upstream denial would otherwise pass while
    testing nothing about issue #2364.
    """
    assert [
        record.getMessage()
        for record in caplog.records
        if "continuity_fail_closed surface=http_bridge reason=denied_proxy_anchor_before_dispatch"
        in record.getMessage()
    ], "the before-dispatch denied-anchor fence never fired; the turn failed somewhere else"


def _anchored_bridge_frames(upstream: _FakeBridgeUpstreamWebSocket) -> list[dict[str, Any]]:
    frames = [json.loads(text) for text in upstream.sent_text]
    return [frame for frame in frames if frame.get("previous_response_id") is not None]


def _denied_anchor_turn_inputs() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    def _user_item(text: str) -> dict[str, Any]:
        return {"role": "user", "content": [{"type": "input_text", "text": text}]}

    turn_one_input = [_user_item("turn one")]
    return turn_one_input, [*turn_one_input, _user_item("turn two")]


@pytest.mark.asyncio
async def test_native_codex_http_bridge_denied_anchor_refusal_returns_502_before_commit(
    async_client,
    app_instance,
    monkeypatch,
    caplog,
):
    """A native Codex client must receive the before-dispatch refusal itself.

    Regression for issue #2364: the fence raises its ``stream_incomplete`` 502
    from inside the SSE body generator, and the native transport-failure
    lifecycle replayed even a probe-caught, pre-commit refusal back into the
    committed response. The client saw ``200`` with zero bytes and no terminal
    event, and the ASGI layer logged an unhandled exception.
    """
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_native_denied_anchor_precommit",
        "native-denied-anchor-precommit@example.com",
    )
    account = await _get_account(account_id)
    upstream = _DeniesAnchoredTurnUpstreamWebSocket()
    _install_denied_anchor_bridge_fakes(monkeypatch, account=account, upstream=upstream)

    headers = {
        "session_id": "native-denied-anchor-precommit-session",
        "user-agent": "codex_exec/0.153.4",
    }
    turn_one_input, turn_two_input = _denied_anchor_turn_inputs()
    caplog.set_level(logging.WARNING, logger="app.modules.proxy.service")

    async with _client_reporting_committed_stream_failures(app_instance) as client:
        first = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": turn_one_input},
            headers=headers,
        )
        assert first.status_code == 200

        # Upstream denies the injected anchor, local recovery rebinds the same
        # now-denied id, and the fence refuses the retry before dispatch.
        second = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": turn_two_input},
            headers=headers,
        )

    _assert_denied_anchor_fence_refused_before_dispatch(caplog)
    assert second.status_code == 502, f"native client received {second.status_code} with body {second.text!r}"
    assert second.json()["error"]["code"] == "stream_incomplete"
    # The retry instruction is the actionable half: a terminal that kept the
    # code and dropped the message leaves the client where #2364 left it.
    assert second.json()["error"]["message"] == "The previous response anchor was rejected upstream; retry the request."
    assert len(_anchored_bridge_frames(upstream)) == 1, "the denied anchor was sent upstream a second time"


@pytest.mark.asyncio
async def test_native_codex_http_bridge_denied_anchor_refusal_emits_terminal_after_commit(
    async_client,
    app_instance,
    monkeypatch,
    caplog,
):
    """Once the response has committed, the refusal must arrive as a terminal.

    Same scenario as the pre-commit case with the startup probe disabled, so the
    refusal lands after the ``200`` is on the wire. The stream must end with a
    ``response.failed`` the client can read instead of stopping at zero bytes,
    and that terminal must not be marked as a synthetic transport failure — the
    native normalizer turns a marked terminal straight back into an abort.
    """
    _install_bridge_settings(monkeypatch, enabled=True)
    from app.modules.proxy import api as proxy_api_module

    monkeypatch.setattr(proxy_api_module, "_HTTP_BRIDGE_STARTUP_ERROR_PROBE_SECONDS", 0.0)
    account_id = await _import_account(
        async_client,
        "acc_native_denied_anchor_postcommit",
        "native-denied-anchor-postcommit@example.com",
    )
    account = await _get_account(account_id)
    upstream = _DeniesAnchoredTurnUpstreamWebSocket()
    _install_denied_anchor_bridge_fakes(monkeypatch, account=account, upstream=upstream)

    headers = {
        "session_id": "native-denied-anchor-postcommit-session",
        "user-agent": "codex_exec/0.153.4",
    }
    turn_one_input, turn_two_input = _denied_anchor_turn_inputs()
    caplog.set_level(logging.WARNING, logger="app.modules.proxy.service")
    caplog.set_level(logging.WARNING, logger="app.modules.proxy.downstream_delivery")

    async with _client_reporting_committed_stream_failures(app_instance) as client:
        first = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": turn_one_input},
            headers=headers,
        )
        assert first.status_code == 200

        second = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": turn_two_input},
            headers=headers,
        )

    _assert_denied_anchor_fence_refused_before_dispatch(caplog)
    assert second.status_code == 200
    assert second.text, "the committed response ended with an empty body"
    events = [
        json.loads(block.split("data: ", 1)[1])
        for block in second.text.split("\n\n")
        if "data: " in block and "data: [DONE]" not in block
    ]
    failed = [event for event in events if event.get("type") == "response.failed"]
    assert len(failed) == 1, f"expected one terminal failure, got {[event.get('type') for event in events]}"
    assert failed[0]["response"]["error"]["code"] == "stream_incomplete"
    assert (
        failed[0]["response"]["error"]["message"]
        == "The previous response anchor was rejected upstream; retry the request."
    )
    assert "_codex_lb_synthetic_transport_failure" not in second.text
    assert second.text.rstrip().endswith("data: [DONE]")
    assert not [
        record.getMessage()
        for record in caplog.records
        if record.name == "app.modules.proxy.downstream_delivery"
        and "outcome=exception_before_terminal" in record.getMessage()
    ], "the refusal still escaped the committed body instead of ending it with a terminal"
    assert len(_anchored_bridge_frames(upstream)) == 1, "the denied anchor was sent upstream a second time"


@pytest.mark.asyncio
async def test_non_native_http_bridge_denied_anchor_refusal_still_returns_502_json(
    async_client,
    app_instance,
    monkeypatch,
    caplog,
):
    """A non-native client keeps the 502 JSON envelope it already receives.

    The native fix suppresses the synthetic-transport-failure marker for this
    refusal; the marker is stripped before a non-native client ever sees it, so
    this contract must be byte-identical afterwards.
    """
    _install_bridge_settings(monkeypatch, enabled=True)
    account_id = await _import_account(
        async_client,
        "acc_non_native_denied_anchor",
        "non-native-denied-anchor@example.com",
    )
    account = await _get_account(account_id)
    upstream = _DeniesAnchoredTurnUpstreamWebSocket()
    _install_denied_anchor_bridge_fakes(monkeypatch, account=account, upstream=upstream)

    headers = {
        "session_id": "non-native-denied-anchor-session",
        "user-agent": "OpenAI/Python 1.0.0",
    }
    turn_one_input, turn_two_input = _denied_anchor_turn_inputs()
    caplog.set_level(logging.WARNING, logger="app.modules.proxy.service")

    async with _client_reporting_committed_stream_failures(app_instance) as client:
        first = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": turn_one_input},
            headers=headers,
        )
        assert first.status_code == 200

        second = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": turn_two_input},
            headers=headers,
        )

    _assert_denied_anchor_fence_refused_before_dispatch(caplog)
    assert second.status_code == 502
    assert second.json()["error"]["code"] == "stream_incomplete"


def _denied_anchor_owner_forward_headers(
    payload_dict: dict[str, Any],
    *,
    session_key: str,
) -> tuple[proxy_module.ResponsesRequest, dict[str, str]]:
    """Sign a native Codex turn the way an origin instance forwards it.

    ``original_request_unanchored`` mirrors what the origin computes for these
    turns: the affinity is the session header, the client sent no turn-state
    token, and the client payload carries no ``previous_response_id`` — the
    anchor for turn two is the one the owner injects itself.
    """
    from app.modules.proxy.http_bridge_forwarding import HTTPBridgeForwardContext, build_owner_forward_headers

    payload = proxy_module.ResponsesRequest.model_validate(payload_dict)
    context = HTTPBridgeForwardContext(
        origin_instance="instance-b",
        target_instance="instance-a",
        codex_session_affinity=True,
        downstream_turn_state=None,
        original_request_unanchored=True,
        original_affinity_kind="session_header",
        original_affinity_key=session_key,
    )
    headers = build_owner_forward_headers(
        headers={"session_id": session_key, "user-agent": "codex_exec/0.153.4"},
        payload=payload,
        context=context,
    )
    return payload, headers


@pytest.mark.asyncio
async def test_forwarded_denied_anchor_refusal_marks_the_owner_error_as_a_local_refusal(
    async_client,
    app_instance,
    monkeypatch,
    caplog,
):
    """The owner half of a ring deployment must say the refusal was its own.

    The origin instance rebuilds the failure from the owner's status and body,
    and that body cannot express the difference between a refusal the owner
    raised before dispatch and a transport failure it observed: both are
    `stream_incomplete`. The owner therefore marks the response, and
    ``test_native_codex_owner_forward_denied_anchor_refusal_returns_502_before_commit``
    covers what the origin does with the mark (issue #2364).
    """
    from app.modules.proxy import api as proxy_api_module
    from app.modules.proxy.http_bridge_forwarding import HTTP_BRIDGE_LOCAL_PRE_DISPATCH_REFUSAL_HEADER

    _install_bridge_settings(monkeypatch, enabled=True)
    owner_settings = proxy_module.get_settings()
    monkeypatch.setattr(proxy_api_module, "get_settings", lambda: owner_settings)
    account_id = await _import_account(
        async_client,
        "acc_forwarded_denied_anchor_owner",
        "forwarded-denied-anchor-owner@example.com",
    )
    account = await _get_account(account_id)
    upstream = _DeniesAnchoredTurnUpstreamWebSocket()
    _install_denied_anchor_bridge_fakes(monkeypatch, account=account, upstream=upstream)

    session_key = "forwarded-denied-anchor-owner-session"
    turn_one_input, turn_two_input = _denied_anchor_turn_inputs()
    caplog.set_level(logging.WARNING, logger="app.modules.proxy.service")

    async with _client_reporting_committed_stream_failures(app_instance) as client:
        payload_one, headers_one = _denied_anchor_owner_forward_headers(
            {"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": turn_one_input},
            session_key=session_key,
        )
        first = await client.post(
            "/internal/bridge/responses",
            json=payload_one.model_dump_for_forwarding(),
            headers=headers_one,
        )
        assert first.status_code == 200, first.text

        payload_two, headers_two = _denied_anchor_owner_forward_headers(
            {"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": turn_two_input},
            session_key=session_key,
        )
        second = await client.post(
            "/internal/bridge/responses",
            json=payload_two.model_dump_for_forwarding(),
            headers=headers_two,
        )

    _assert_denied_anchor_fence_refused_before_dispatch(caplog)
    assert second.status_code == 502, second.text
    assert second.json()["error"]["code"] == "stream_incomplete"
    assert second.headers.get(HTTP_BRIDGE_LOCAL_PRE_DISPATCH_REFUSAL_HEADER) == "1"


@pytest.mark.asyncio
async def test_native_codex_owner_forward_denied_anchor_refusal_returns_502_before_commit(
    async_client,
    app_instance,
    monkeypatch,
):
    """The origin half must deliver the owner's refusal, not abort its own body.

    In a ring deployment the bridge session, its denial tombstone, and the
    before-dispatch fence all live on the owner replica, so a continuation
    reaches the fence only through the internal forward. The origin rebuilds
    the owner's failure into a fresh error; without the owner's marker that
    rebuild loses the provenance and the origin's own native transport-failure
    lifecycle aborts the committed body, putting issue #2364's zero-byte 200 on
    the origin instead of the owner.
    """
    from app.modules.proxy.http_bridge_forwarding import HTTP_BRIDGE_LOCAL_PRE_DISPATCH_REFUSAL_HEADER

    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        instance_id="instance-b",
        instance_ring=["instance-a", "instance-b"],
    )
    account_id = await _import_account(
        async_client,
        "acc_native_owner_forward_denied_anchor",
        "native-owner-forward-denied-anchor@example.com",
    )
    service = get_proxy_service_for_app(app_instance)
    prompt_cache_key = "native-owner-forward-denied-anchor-cache"
    turn_state = "http_turn_native_owner_forward_denied_anchor"
    response_id = "resp_native_owner_forward_denied_anchor"
    durable_lookup = await service._durable_bridge.claim_live_session(
        session_key_kind="prompt_cache",
        session_key_value=prompt_cache_key,
        api_key_id=None,
        instance_id="instance-a",
        owner_process_epoch="remote-process",
        lease_ttl_seconds=60.0,
        account_id=account_id,
        model="gpt-5.1",
        service_tier=None,
        latest_turn_state=turn_state,
        latest_response_id=response_id,
        allow_takeover=True,
    )
    await service._durable_bridge.register_turn_state(
        session_id=durable_lookup.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=durable_lookup.owner_epoch,
        turn_state=turn_state,
        lease_ttl_seconds=60.0,
    )
    await service._durable_bridge.register_previous_response_id(
        session_id=durable_lookup.session_id,
        api_key_id=None,
        instance_id="instance-a",
        owner_epoch=durable_lookup.owner_epoch,
        response_id=response_id,
        lease_ttl_seconds=60.0,
    )

    class Ring:
        async def list_active(self, *, require_endpoint: bool = False) -> list[str]:
            assert require_endpoint is True
            return ["instance-a", "instance-b"]

        async def resolve_endpoint(self, instance_id: str) -> str:
            assert instance_id == "instance-a"
            return "http://instance-a"

    # The owner answers exactly as the route above does: the fence's 502
    # envelope plus the marker that says the owner, not upstream, refused.
    owner_refusal_body = json.dumps(
        {
            "error": {
                "message": "The previous response anchor was rejected upstream; retry the request.",
                "type": "server_error",
                "code": "stream_incomplete",
            }
        }
    )

    class FakeOwnerResponse:
        status = 502
        headers = {HTTP_BRIDGE_LOCAL_PRE_DISPATCH_REFUSAL_HEADER: "1"}

        async def __aenter__(self) -> "FakeOwnerResponse":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def text(self) -> str:
            return owner_refusal_body

    class FakeOwnerSession:
        def __init__(self, **_kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeOwnerSession":
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        def post(self, url: str, **_kwargs: object) -> FakeOwnerResponse:
            assert url == "http://instance-a/internal/bridge/responses"
            return FakeOwnerResponse()

    monkeypatch.setattr(
        "app.modules.proxy.http_bridge_forwarding.aiohttp.ClientSession",
        FakeOwnerSession,
    )

    original_ring = service._ring_membership
    service._ring_membership = cast(Any, Ring())
    try:
        async with _client_reporting_committed_stream_failures(app_instance) as client:
            response = await client.post(
                "/backend-api/codex/responses",
                json={
                    "model": "gpt-5.1",
                    "instructions": "Return exactly OK.",
                    "input": "continue",
                    "prompt_cache_key": prompt_cache_key,
                    "previous_response_id": response_id,
                    "stream": True,
                },
                headers={
                    "x-codex-turn-state": turn_state,
                    "user-agent": "codex_exec/0.153.4",
                },
            )
    finally:
        service._ring_membership = original_ring

    assert response.status_code == 502, f"native client received {response.status_code} with body {response.text!r}"
    assert response.json()["error"]["code"] == "stream_incomplete"
    # The marker belongs to the internal forward contract; the external client
    # sees only the ordinary error envelope.
    assert HTTP_BRIDGE_LOCAL_PRE_DISPATCH_REFUSAL_HEADER not in response.headers


# --- Reproduction for #1384 takeover (narrowed scope): accepted, output-free capacity failure ---


class _AcceptedOutputFreeCapacityErrorUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """Upstream ACCEPTS the request (created + in_progress) then fails output-free.

    Models the production symptom behind #1384: the ChatGPT backend delivers
    ``response.created`` and ``response.in_progress`` and only then terminates
    the turn with a capacity ``error`` event carrying no output at all.
    """

    def __init__(
        self,
        *,
        error_code: str = "server_is_overloaded",
        error_message: str = "Our servers are currently overloaded. Please try again later.",
    ) -> None:
        super().__init__("resp_accepted_capacity_failed")
        self.error_code = error_code
        self.error_message = error_message

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        response_id = f"{self.response_id_prefix}_{len(self.sent_text)}"
        for event in (
            {
                "type": "response.created",
                "response": {"id": response_id, "object": "response", "status": "in_progress"},
            },
            {
                "type": "response.in_progress",
                "response": {"id": response_id, "object": "response", "status": "in_progress"},
            },
            {
                "type": "error",
                "error": {
                    "type": "service_unavailable_error",
                    "code": self.error_code,
                    "message": self.error_message,
                },
            },
        ):
            await self._messages.put(_FakeUpstreamMessage("text", text=json.dumps(event, separators=(",", ":"))))


class _AcceptedOutputFreeAbruptCloseUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """Upstream ACCEPTS the request (created + in_progress) then the transport dies."""

    def __init__(self, *, close_code: int = 1011) -> None:
        super().__init__("resp_accepted_abrupt_closed")
        self.close_code = close_code

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        response_id = f"{self.response_id_prefix}_{len(self.sent_text)}"
        for event in (
            {
                "type": "response.created",
                "response": {"id": response_id, "object": "response", "status": "in_progress"},
            },
            {
                "type": "response.in_progress",
                "response": {"id": response_id, "object": "response", "status": "in_progress"},
            },
        ):
            await self._messages.put(_FakeUpstreamMessage("text", text=json.dumps(event, separators=(",", ":"))))
        await self._messages.put(_FakeUpstreamMessage("close", close_code=self.close_code))


def _install_two_account_bridge_failover(
    monkeypatch: pytest.MonkeyPatch,
    *,
    first_account: Account,
    second_account: Account,
    upstreams: list[_FakeBridgeUpstreamWebSocket],
    selection_preferences: list[str | None] | None = None,
) -> tuple[list[str | None], list[frozenset[str]]]:
    """Route selection to ``first_account`` until it is excluded, then to
    ``second_account``; hand out ``upstreams`` in connect order.

    Returns ``(connect_account_ids, selection_exclusions)`` where the former
    records the ``chatgpt-account-id`` header of every upstream connect and the
    latter the ``exclude_account_ids`` of every selection call.
    """

    connect_account_ids: list[str | None] = []
    selection_exclusions: list[frozenset[str]] = []

    async def fake_select_account_with_budget(
        self,
        deadline,
        *,
        request_id,
        kind,
        request_stage="first_turn",
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset_accounts,
        routing_strategy,
        model,
        exclude_account_ids=None,
        additional_limit_name=None,
        api_key=None,
        preferred_account_id=None,
    ):
        del (
            self,
            deadline,
            request_id,
            kind,
            request_stage,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset_accounts,
            routing_strategy,
            model,
            additional_limit_name,
            api_key,
        )
        if selection_preferences is not None:
            selection_preferences.append(preferred_account_id)
        excluded = frozenset(exclude_account_ids or ())
        selection_exclusions.append(excluded)
        chosen = second_account if first_account.id in excluded else first_account
        return AccountSelection(account=chosen, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_account_ids.append(account_id_header)
        assert upstreams, "unexpected extra upstream connect"
        return upstreams.pop(0)

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)
    return connect_account_ids, selection_exclusions


def _assert_single_response_lifecycle_completed(events: list[dict]) -> str:
    """The client must observe ONE response lifecycle: exactly one
    ``response.created`` whose id is the id of the ``response.completed`` that
    ends the stream, and no error-shaped event in between. Returns that id."""
    types = [event["type"] for event in events]
    created_ids = [event["response"]["id"] for event in events if event["type"] == "response.created"]
    assert len(created_ids) == 1, f"client must observe exactly one response.created, got {types}"
    assert not any(event_type in {"error", "response.failed", "response.incomplete"} for event_type in types), types
    assert types[-1] == "response.completed", types
    assert events[-1]["response"]["id"] == created_ids[0]
    assert events[-1]["response"]["output"][0]["content"][0]["text"] == "OK"
    return created_ids[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_code", "error_message"),
    [
        ("server_is_overloaded", "Our servers are currently overloaded. Please try again later."),
        ("model_at_capacity", "Selected model is at capacity. Please try a different model."),
    ],
)
async def test_backend_responses_http_bridge_retries_accepted_output_free_capacity_error_on_another_account(
    async_client,
    monkeypatch,
    error_code,
    error_message,
):
    """#1384 (narrowed scope): upstream accepts the turn (``response.created``
    + ``response.in_progress``) and then fails it with an output-free capacity
    terminal ``error``. The bridge must retry on another account while the
    client observes a single response lifecycle."""
    _install_bridge_settings(monkeypatch, enabled=True)
    # The selected-model capacity message goes through the bounded capacity
    # wait; keep it to milliseconds instead of the 30s production default.
    monkeypatch.setattr(http_bridge_upstream_events_module, "_ACCOUNT_SELECTION_RECOVERY_DEFAULT_SLEEP_SECONDS", 0.01)
    first_account_id = await _import_account(
        async_client,
        "acc_http_bridge_accepted_capacity_a",
        "http-bridge-accepted-capacity-a@example.com",
    )
    second_account_id = await _import_account(
        async_client,
        "acc_http_bridge_accepted_capacity_b",
        "http-bridge-accepted-capacity-b@example.com",
    )
    first_account = await _get_account(first_account_id)
    second_account = await _get_account(second_account_id)
    failing_upstream = _AcceptedOutputFreeCapacityErrorUpstreamWebSocket(
        error_code=error_code,
        error_message=error_message,
    )
    retry_upstream = _FakeBridgeUpstreamWebSocket("resp_accepted_capacity_retry")
    connect_account_ids, selection_exclusions = _install_two_account_bridge_failover(
        monkeypatch,
        first_account=first_account,
        second_account=second_account,
        upstreams=[failing_upstream, retry_upstream],
    )

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "retry-accepted-capacity",
            "prompt_cache_key": "accepted-capacity-retry-key",
            "stream": True,
        },
    )

    _assert_single_response_lifecycle_completed(events)
    # Retried on ANOTHER account: the failing account is excluded from the
    # replacement selection and the second connect carries the other account.
    assert connect_account_ids == ["acc_http_bridge_accepted_capacity_a", "acc_http_bridge_accepted_capacity_b"]
    assert first_account.id in selection_exclusions[-1]
    assert second_account.id not in selection_exclusions[-1]
    assert len(failing_upstream.sent_text) == 1
    assert len(retry_upstream.sent_text) == 1
    assert json.loads(retry_upstream.sent_text[0])["input"] == json.loads(failing_upstream.sent_text[0])["input"]
    assert failing_upstream.closed is True


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_does_not_replay_after_accepted_abrupt_close(
    async_client,
    monkeypatch,
):
    """A transport loss after lifecycle events must fail without a new send."""
    _install_bridge_settings(monkeypatch, enabled=True)
    first_account_id = await _import_account(
        async_client,
        "acc_http_bridge_accepted_close_a",
        "http-bridge-accepted-close-a@example.com",
    )
    second_account_id = await _import_account(
        async_client,
        "acc_http_bridge_accepted_close_b",
        "http-bridge-accepted-close-b@example.com",
    )
    first_account = await _get_account(first_account_id)
    second_account = await _get_account(second_account_id)
    failing_upstream = _AcceptedOutputFreeAbruptCloseUpstreamWebSocket()
    retry_upstream = _FakeBridgeUpstreamWebSocket("resp_accepted_close_retry")
    connect_account_ids, selection_exclusions = _install_two_account_bridge_failover(
        monkeypatch,
        first_account=first_account,
        second_account=second_account,
        upstreams=[failing_upstream, retry_upstream],
    )

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "retry-accepted-abrupt-close",
            "prompt_cache_key": "accepted-abrupt-close-retry-key",
            "stream": True,
        },
    )

    assert [event["type"] for event in events] == ["response.created", "response.in_progress", "response.failed"]
    assert [event["response"]["id"] for event in events] == ["resp_accepted_abrupt_closed_1"] * 3
    assert events[-1]["response"]["error"]["code"] == "stream_incomplete"
    assert connect_account_ids == ["acc_http_bridge_accepted_close_a"]
    assert selection_exclusions == [frozenset()]
    assert len(failing_upstream.sent_text) == 1
    assert retry_upstream.sent_text == []


def _install_two_account_bridge_failover_with_hard_owner(
    monkeypatch: pytest.MonkeyPatch,
    *,
    owner: Account,
    alternate: Account,
    legacy_session_key: str,
    upstreams_by_account_header: dict[str, list[_FakeBridgeUpstreamWebSocket]],
) -> tuple[list[str | None], list[frozenset[str]], list[str | None]]:
    """Two selectable accounts whose fake selection honors what the real
    sticky selection honors: ``exclude_account_ids``, and a raw legacy
    ``CODEX_SESSION`` row for ``legacy_session_key`` naming ``owner`` as the hard
    owner (``hard_sticky`` in ``sticky_selection``). A selection that consults
    that row (``legacy_sticky_key``) can only return the owner; when the owner
    is excluded it fails with ``hard_affinity_saturated`` exactly as the
    production selector does. Upstream sockets are handed out per connected
    account (``chatgpt-account-id`` header) in connect order.

    Returns ``(connect_account_ids, selection_exclusions, selection_legacy_keys)``.
    """

    connect_account_ids: list[str | None] = []
    selection_exclusions: list[frozenset[str]] = []
    selection_legacy_keys: list[str | None] = []

    async def fake_select_account_with_budget(self, deadline, *, request_id, kind, **kwargs):
        del self, deadline, request_id, kind
        excluded = frozenset(kwargs.get("exclude_account_ids") or ())
        legacy_sticky_key = kwargs.get("legacy_sticky_key")
        selection_exclusions.append(excluded)
        selection_legacy_keys.append(legacy_sticky_key)
        if legacy_sticky_key == legacy_session_key:
            if owner.id in excluded:
                return AccountSelection(
                    account=None,
                    error_message="Hard affinity owner account is unavailable",
                    error_code="hard_affinity_saturated",
                    # The production selector reports that the hard owner it
                    # resolved is one of this caller's own exclusions, so the
                    # owner-recovery wait cannot clear it (#2163).
                    hard_affinity_owner_excluded=True,
                )
            return AccountSelection(account=owner, error_message=None, error_code=None)
        chosen = alternate if owner.id in excluded else owner
        return AccountSelection(account=chosen, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_account_ids.append(account_id_header)
        upstreams = upstreams_by_account_header.get(account_id_header) or []
        assert upstreams, f"unexpected upstream connect for account header {account_id_header!r}"
        return upstreams.pop(0)

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)
    return connect_account_ids, selection_exclusions, selection_legacy_keys


_BRIDGE_BARE_SESSION_ACCEPTED_TERMINALS = [
    pytest.param(lambda: _AcceptedOutputFreeCapacityErrorUpstreamWebSocket(), id="capacity_error"),
    pytest.param(
        lambda: _AcceptedOutputFreeCapacityErrorUpstreamWebSocket(
            error_code="model_at_capacity",
            error_message="Selected model is at capacity. Please try a different model.",
        ),
        id="model_at_capacity",
    ),
    pytest.param(lambda: _AcceptedOutputFreeAbruptCloseUpstreamWebSocket(), id="abrupt_close_1011"),
    pytest.param(lambda: _AcceptedOutputFreeAbruptCloseUpstreamWebSocket(close_code=1006), id="abrupt_close_1006"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("make_failing_upstream", _BRIDGE_BARE_SESSION_ACCEPTED_TERMINALS)
async def test_backend_responses_http_bridge_re_sends_a_bare_session_accepted_failure_to_its_hard_sticky_owner(
    async_client,
    monkeypatch,
    make_failing_upstream,
):
    """Bridge twin of the direct-websocket bare-session test (#2127 round 7):
    a native Codex request carries ``session_id``, so the bridge session key is
    hard (``session_header``) and its affinity consults the raw legacy
    ``CODEX_SESSION`` row for that value, which an old replica may have persisted
    naming the accepting account as the hard owner. The accepted output-free
    replay used to exclude that owner like the created-only replay does, and
    the raw row then failed every reconnect re-selection with
    ``hard_affinity_saturated`` until the bridge request budget (7200s) ran out
    (``main`` before #2127 failed this shape closed immediately). The replay
    must leave the owner eligible and go back to it on a fresh socket within
    the single lifecycle the client is reading."""
    legacy_session_key = "sid-http-bridge-legacy-hard-owner"
    # Bound the pre-fix failure mode (sleeping re-selection until the connect
    # budget) so a regression fails in seconds instead of hanging for 7200s;
    # the fixed path never waits.
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(enabled=True).model_copy(
            update={"http_responses_session_bridge_request_budget_seconds": 15.0}
        ),
        dashboard_settings=_make_dashboard_settings(),
    )
    monkeypatch.setattr(proxy_support, "_HARD_AFFINITY_RECOVERY_SLEEP_SECONDS", 0.05)
    monkeypatch.setattr(http_bridge_upstream_events_module, "_ACCOUNT_SELECTION_RECOVERY_DEFAULT_SLEEP_SECONDS", 0.01)
    owner_id = await _import_account(
        async_client,
        "acc_http_bridge_bare_session_owner",
        "http-bridge-bare-session-owner@example.com",
    )
    alternate_id = await _import_account(
        async_client,
        "acc_http_bridge_bare_session_alternate",
        "http-bridge-bare-session-alternate@example.com",
    )
    owner = await _get_account(owner_id)
    alternate = await _get_account(alternate_id)
    failing_upstream = make_failing_upstream()
    owner_recovered_upstream = _FakeBridgeUpstreamWebSocket("resp_bare_session_owner_recovered")
    other_account_upstream = _FakeBridgeUpstreamWebSocket("resp_bare_session_other_account")
    connect_account_ids, selection_exclusions, selection_legacy_keys = (
        _install_two_account_bridge_failover_with_hard_owner(
            monkeypatch,
            owner=owner,
            alternate=alternate,
            legacy_session_key=legacy_session_key,
            upstreams_by_account_header={
                "acc_http_bridge_bare_session_owner": [failing_upstream, owner_recovered_upstream],
                "acc_http_bridge_bare_session_alternate": [other_account_upstream],
            },
        )
    )

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "retry-accepted-on-bare-session-hard-owner",
            "stream": True,
        },
        headers={"session_id": legacy_session_key},
    )

    if isinstance(failing_upstream, _AcceptedOutputFreeAbruptCloseUpstreamWebSocket):
        assert [event["type"] for event in events] == ["response.created", "response.in_progress", "response.failed"]
        assert [event["response"]["id"] for event in events] == ["resp_accepted_abrupt_closed_1"] * 3
        assert events[-1]["response"]["error"]["code"] == "stream_incomplete"
        assert connect_account_ids == ["acc_http_bridge_bare_session_owner"]
        assert owner_recovered_upstream.sent_text == []
        assert other_account_upstream.sent_text == []
        return

    _assert_single_response_lifecycle_completed(events)
    # Re-sent to the SAME owner: the replacement selection consulted the raw row
    # (``legacy_sticky_key``) with nothing excluded, so the hard row resolved to
    # the owner again instead of reporting ``hard_affinity_saturated``.
    assert connect_account_ids == ["acc_http_bridge_bare_session_owner", "acc_http_bridge_bare_session_owner"]
    assert selection_legacy_keys[-1] == legacy_session_key
    assert selection_exclusions[-1] == frozenset()
    assert len(failing_upstream.sent_text) == 1
    assert len(owner_recovered_upstream.sent_text) == 1
    assert other_account_upstream.sent_text == []
    assert (
        json.loads(owner_recovered_upstream.sent_text[0])["input"] == json.loads(failing_upstream.sent_text[0])["input"]
    )
    assert failing_upstream.closed is True


class _OwnerTurnStateAcceptedCapacityErrorUpstreamWebSocket(_AcceptedOutputFreeCapacityErrorUpstreamWebSocket):
    """The owner's socket issues an upstream turn state on its handshake, then
    accepts the turn and fails it output-free."""

    def __init__(self, turn_state: str) -> None:
        super().__init__()
        self._turn_state = turn_state

    def response_header(self, name: str) -> str | None:
        if name.lower() == "x-codex-turn-state":
            return self._turn_state
        return None


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_accepted_replay_moved_by_a_soft_row_clears_the_owner_turn_state(
    async_client,
    monkeypatch,
):
    """The accepted output-free replay on a hard ``session_header`` key leaves
    its owner unexcluded so a raw legacy hard row can resolve to it again. On a
    current replica the bare session header usually has NO raw row: the owner is
    only the soft namespaced-row preference, and when it is unselectable at
    reconnect time (error backoff, cap, status) the unexcluded reconnect moves
    the replay to another account -- without ever passing the exclusion-driven
    turn-state cleanup of ``_retry_http_bridge_precreated_request``. The
    replacement handshake must still carry no ``x-codex-turn-state`` learned on
    the owner's socket (``responses-api-compat`` "Cross-account bridge retries
    clear turn-state"); ``main`` cleared it because the owner was excluded."""
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(enabled=True).model_copy(
            update={"http_responses_session_bridge_request_budget_seconds": 15.0}
        ),
        dashboard_settings=_make_dashboard_settings(),
    )
    monkeypatch.setattr(proxy_support, "_HARD_AFFINITY_RECOVERY_SLEEP_SECONDS", 0.05)
    monkeypatch.setattr(http_bridge_upstream_events_module, "_ACCOUNT_SELECTION_RECOVERY_DEFAULT_SLEEP_SECONDS", 0.01)
    owner_id = await _import_account(
        async_client,
        "acc_http_bridge_turn_state_owner",
        "http-bridge-turn-state-owner@example.com",
    )
    alternate_id = await _import_account(
        async_client,
        "acc_http_bridge_turn_state_alternate",
        "http-bridge-turn-state-alternate@example.com",
    )
    owner = await _get_account(owner_id)
    alternate = await _get_account(alternate_id)
    failing_upstream = _OwnerTurnStateAcceptedCapacityErrorUpstreamWebSocket("owner_turn_state_token")
    owner_recovered_upstream = _FakeBridgeUpstreamWebSocket("resp_turn_state_owner_recovered")
    alternate_upstream = _FakeBridgeUpstreamWebSocket("resp_turn_state_alternate")
    connects: list[tuple[str | None, dict[str, str]]] = []
    reattach_selections: list[tuple[str | None, bool | None, frozenset[str]]] = []

    async def fake_select_account_with_budget(self, deadline, *, request_id, kind, **kwargs):
        del self, deadline, request_id, kind
        excluded = frozenset(kwargs.get("exclude_account_ids") or ())
        preferred_account_id = kwargs.get("preferred_account_id")
        fallback = kwargs.get("fallback_on_preferred_account_unavailable")
        if kwargs.get("request_stage") != "reattach":
            return AccountSelection(account=owner, error_message=None, error_code=None)
        reattach_selections.append((preferred_account_id, fallback, excluded))
        # No raw legacy row exists for the bare session header, so the owner is
        # only the soft-row preference; at reconnect time it is not selectable.
        # The production selector reports the preferred miss when no fallback
        # is allowed and otherwise returns the other account.
        if preferred_account_id == owner.id and not fallback:
            return AccountSelection(
                account=None,
                error_message="Preferred account is not available",
                error_code="preferred_account_unavailable",
            )
        return AccountSelection(account=alternate, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del access_token, base_url, session
        connects.append((account_id_header, {key.lower(): value for key, value in dict(headers).items()}))
        if account_id_header == "acc_http_bridge_turn_state_owner":
            return failing_upstream if not failing_upstream.sent_text else owner_recovered_upstream
        return alternate_upstream

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "accepted-replay-soft-row-moves-without-owner-turn-state",
            "stream": True,
        },
        headers={"session_id": "sid-http-bridge-turn-state-soft-row"},
    )

    _assert_single_response_lifecycle_completed(events)
    # The unexcluded accepted replay preferred its owner, found it unselectable
    # and moved through selection to the other account.
    assert [account for account, _ in connects] == [
        "acc_http_bridge_turn_state_owner",
        "acc_http_bridge_turn_state_alternate",
    ]
    assert reattach_selections
    assert all(excluded == frozenset() for _, _, excluded in reattach_selections), reattach_selections
    assert reattach_selections[0][0] == owner.id
    assert len(failing_upstream.sent_text) == 1
    assert len(alternate_upstream.sent_text) == 1
    assert owner_recovered_upstream.sent_text == []
    assert json.loads(alternate_upstream.sent_text[0])["input"] == json.loads(failing_upstream.sent_text[0])["input"]
    # The owner's socket did hand out a turn state, yet the replacement account's
    # handshake carries none of it.
    assert "x-codex-turn-state" not in connects[0][1]
    assert "x-codex-turn-state" not in connects[1][1], connects[1][1]["x-codex-turn-state"]


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["created_only", "model_fallback"])
async def test_backend_responses_http_bridge_fails_a_self_excluded_hard_owner_replay_closed(
    async_client,
    monkeypatch,
    shape,
):
    """#2163 (residual of #2150): the two replays that still exclude the
    account they are moving off -- the created-only pre-created replay
    (upstream died before ``response.created`` reached the client) and the
    model-fallback replay (the account rejected the requested model) -- on a
    native Codex session whose affinity resolves a raw legacy hard
    ``CODEX_SESSION`` owner. That owner is the only account selection may
    return, so the exclusion makes every re-selection report
    ``hard_affinity_saturated``; the reconnect read that as a transient owner
    outage and slept ``_HARD_AFFINITY_RECOVERY_SLEEP_SECONDS`` per attempt
    until the bridge request budget was spent (measured on the pre-fix tree
    with the budget bounded to 15s and the sleep to 50ms: 294 and 295 saturated
    re-selections over the full 15s; production defaults are 2s per attempt to
    a 7200s budget, ~3600 attempts before the client sees anything).

    The selector now reports that the saturation is this request's own
    exclusion, so the wait is refused and the failure is immediate. The turn is
    never handed to the alternate account: a resolved hard row is ownership
    evidence, and the client's own retry reaches the owner unexcluded."""
    legacy_session_key = f"sid-http-bridge-self-excluded-{shape}"
    model = "gpt-5.3-codex-spark" if shape == "model_fallback" else "gpt-5.1"
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(enabled=True).model_copy(
            update={"http_responses_session_bridge_request_budget_seconds": 15.0}
        ),
        dashboard_settings=_make_dashboard_settings(),
    )
    monkeypatch.setattr(proxy_support, "_HARD_AFFINITY_RECOVERY_SLEEP_SECONDS", 0.05)
    monkeypatch.setattr(http_bridge_upstream_events_module, "_ACCOUNT_SELECTION_RECOVERY_DEFAULT_SLEEP_SECONDS", 0.01)
    owner_id = await _import_account(
        async_client,
        f"acc_self_excluded_owner_{shape}",
        f"self-excluded-owner-{shape}@example.com",
    )
    alternate_id = await _import_account(
        async_client,
        f"acc_self_excluded_alternate_{shape}",
        f"self-excluded-alternate-{shape}@example.com",
    )
    owner = await _get_account(owner_id)
    alternate = await _get_account(alternate_id)
    failing_upstream = (
        _ErrorOnlyUpstreamWebSocket("resp_self_excluded_model_rejected")
        if shape == "model_fallback"
        else _PrecreatedCloseUpstreamWebSocket("resp_self_excluded_created_only", close_code=1006)
    )
    owner_second_upstream = _FakeBridgeUpstreamWebSocket("resp_self_excluded_owner_second")
    alternate_upstream = _FakeBridgeUpstreamWebSocket("resp_self_excluded_alternate")
    connect_account_ids, selection_exclusions, selection_legacy_keys = (
        _install_two_account_bridge_failover_with_hard_owner(
            monkeypatch,
            owner=owner,
            alternate=alternate,
            legacy_session_key=legacy_session_key,
            upstreams_by_account_header={
                f"acc_self_excluded_owner_{shape}": [failing_upstream, owner_second_upstream],
                f"acc_self_excluded_alternate_{shape}": [alternate_upstream],
            },
        )
    )

    started_at = time.monotonic()
    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": model,
            "instructions": "Return exactly OK.",
            "input": "self-excluded-hard-owner-replay",
            "stream": True,
        },
        headers={"session_id": legacy_session_key},
    )
    body = response.text
    elapsed_seconds = time.monotonic() - started_at

    if shape == "created_only":
        events = [
            json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ") and line[6:] != "[DONE]"
        ]
        _assert_single_response_lifecycle_completed(events)
        assert connect_account_ids == [f"acc_self_excluded_owner_{shape}"] * 2
        assert all(owner.id not in excluded for excluded in selection_exclusions)
        assert len(owner_second_upstream.sent_text) == 1
        assert alternate_upstream.sent_text == []
        return

    # The bound: ONE saturated re-selection, not one per recovery sleep until
    # the request budget. 5s is two orders of magnitude below the 15s budget
    # this test allows, so a reintroduced spin fails here instead of hanging.
    saturated_selections = [excluded for excluded in selection_exclusions if owner.id in excluded]
    assert len(saturated_selections) == 1, (
        f"the reconnect must not spin on a self-excluded hard owner: {len(saturated_selections)} attempts "
        f"in {elapsed_seconds:.2f}s"
    )
    assert elapsed_seconds < 5.0
    assert selection_legacy_keys[-1] == legacy_session_key
    # The hard owner keeps its turns: the excluded replay is not served by the
    # alternate account, and the owner is not reconnected behind the client's
    # back either -- the request fails closed on its first re-selection.
    assert connect_account_ids == [f"acc_self_excluded_owner_{shape}"]
    assert len(failing_upstream.sent_text) == 1
    assert owner_second_upstream.sent_text == []
    assert alternate_upstream.sent_text == []
    if shape == "created_only":
        # Nothing was visible downstream yet, so the selection failure is the
        # response: a 503 instead of 7200s of keepalives and a 502.
        assert response.status_code == 503
        assert json.loads(body)["error"]["code"] == "hard_affinity_saturated"
        return
    # The model-fallback replay surfaces the upstream rejection that started
    # it, which is the actionable error for a hard owner that cannot serve the
    # requested model.
    assert response.status_code == 200
    events = [
        event
        for line in body.splitlines()
        if line.startswith("data: ") and line[6:] != "[DONE]"
        if (event := json.loads(line[6:])).get("type") != "codex.keepalive"
    ]
    assert [event["type"] for event in events] == ["error"]
    assert events[0]["error"]["code"] == "invalid_request_error"
    assert events[0]["error"]["message"] == (
        f"The '{model}' model is not supported when using Codex with a ChatGPT account."
    )


class _AcceptedOutputItemCapacityErrorUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """Upstream accepts the turn, emits an output item, then fails with a
    capacity error. Once any model output exists the turn is not replay-safe."""

    def __init__(self) -> None:
        super().__init__("resp_accepted_output_capacity_failed")

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        response_id = f"{self.response_id_prefix}_{len(self.sent_text)}"
        for event in (
            {
                "type": "response.created",
                "response": {"id": response_id, "object": "response", "status": "in_progress"},
            },
            {
                "type": "response.in_progress",
                "response": {"id": response_id, "object": "response", "status": "in_progress"},
            },
            {
                "type": "response.output_item.added",
                "response_id": response_id,
                "output_index": 0,
                "item": {
                    "id": "msg_accepted_output",
                    "type": "message",
                    "role": "assistant",
                    "status": "in_progress",
                    "content": [],
                },
            },
            {
                "type": "error",
                "error": {
                    "type": "service_unavailable_error",
                    "code": "server_is_overloaded",
                    "message": "Our servers are currently overloaded. Please try again later.",
                },
            },
        ):
            await self._messages.put(_FakeUpstreamMessage("text", text=json.dumps(event, separators=(",", ":"))))


class _AcceptedBilledCapacityFailureUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """Upstream accepts the turn and fails it with a capacity ``response.failed``
    whose payload reports billed output tokens: the model ran, so no replay."""

    def __init__(self) -> None:
        super().__init__("resp_accepted_billed_capacity_failed")

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        response_id = f"{self.response_id_prefix}_{len(self.sent_text)}"
        for event in (
            {
                "type": "response.created",
                "response": {"id": response_id, "object": "response", "status": "in_progress"},
            },
            {
                "type": "response.in_progress",
                "response": {"id": response_id, "object": "response", "status": "in_progress"},
            },
            {
                "type": "response.failed",
                "response": {
                    "id": response_id,
                    "object": "response",
                    "status": "failed",
                    "error": {
                        "code": "server_is_overloaded",
                        "message": "Our servers are currently overloaded. Please try again later.",
                    },
                    "usage": {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15},
                },
            },
        ):
            await self._messages.put(_FakeUpstreamMessage("text", text=json.dumps(event, separators=(",", ":"))))


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_does_not_replay_accepted_capacity_error_after_output_item(
    async_client,
    monkeypatch,
):
    """Mutant of the output-free replay: a capacity error that arrives after
    ``response.output_item.added`` is not replay-safe and surfaces unchanged
    on the single upstream connect."""
    _install_bridge_settings(monkeypatch, enabled=True)
    first_account_id = await _import_account(
        async_client,
        "acc_http_bridge_accepted_output_a",
        "http-bridge-accepted-output-a@example.com",
    )
    second_account_id = await _import_account(
        async_client,
        "acc_http_bridge_accepted_output_b",
        "http-bridge-accepted-output-b@example.com",
    )
    first_account = await _get_account(first_account_id)
    second_account = await _get_account(second_account_id)
    failing_upstream = _AcceptedOutputItemCapacityErrorUpstreamWebSocket()
    connect_account_ids, selection_exclusions = _install_two_account_bridge_failover(
        monkeypatch,
        first_account=first_account,
        second_account=second_account,
        upstreams=[failing_upstream],
    )

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "accepted-output-then-capacity",
            "prompt_cache_key": "accepted-output-capacity-key",
            "stream": True,
        },
    )

    assert [event["type"] for event in events] == [
        "response.created",
        "response.in_progress",
        "response.output_item.added",
        "error",
    ]
    assert events[-1]["error"]["code"] == "server_is_overloaded"
    assert connect_account_ids == ["acc_http_bridge_accepted_output_a"]
    assert len(selection_exclusions) == 1
    assert len(failing_upstream.sent_text) == 1


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_does_not_replay_accepted_capacity_failure_reporting_billed_output(
    async_client,
    monkeypatch,
):
    """Mutant of the output-free replay: a terminal whose payload reports
    billed output tokens proves the model ran, so the failure surfaces
    unchanged instead of re-sending an already charged turn."""
    _install_bridge_settings(monkeypatch, enabled=True)
    first_account_id = await _import_account(
        async_client,
        "acc_http_bridge_accepted_billed_a",
        "http-bridge-accepted-billed-a@example.com",
    )
    second_account_id = await _import_account(
        async_client,
        "acc_http_bridge_accepted_billed_b",
        "http-bridge-accepted-billed-b@example.com",
    )
    first_account = await _get_account(first_account_id)
    second_account = await _get_account(second_account_id)
    failing_upstream = _AcceptedBilledCapacityFailureUpstreamWebSocket()
    connect_account_ids, _selection_exclusions = _install_two_account_bridge_failover(
        monkeypatch,
        first_account=first_account,
        second_account=second_account,
        upstreams=[failing_upstream],
    )

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "accepted-billed-capacity",
            "prompt_cache_key": "accepted-billed-capacity-key",
            "stream": True,
        },
    )

    assert [event["type"] for event in events] == ["response.created", "response.in_progress", "response.failed"]
    assert events[-1]["response"]["id"] == events[0]["response"]["id"]
    assert events[-1]["response"]["error"]["code"] == "server_is_overloaded"
    assert connect_account_ids == ["acc_http_bridge_accepted_billed_a"]
    assert len(failing_upstream.sent_text) == 1


@pytest.mark.asyncio
async def test_backend_responses_http_bridge_accepted_capacity_replay_failure_surfaces_one_lifecycle(
    async_client,
    monkeypatch,
):
    """The replay is bounded to one attempt: when the replacement account also
    fails the accepted turn, the client sees the single lifecycle it started
    with (one ``response.created``, one ``response.in_progress``) and one
    terminal error; no third upstream attempt is made."""
    _install_bridge_settings(monkeypatch, enabled=True)
    first_account_id = await _import_account(
        async_client,
        "acc_http_bridge_accepted_twice_a",
        "http-bridge-accepted-twice-a@example.com",
    )
    second_account_id = await _import_account(
        async_client,
        "acc_http_bridge_accepted_twice_b",
        "http-bridge-accepted-twice-b@example.com",
    )
    first_account = await _get_account(first_account_id)
    second_account = await _get_account(second_account_id)
    first_upstream = _AcceptedOutputFreeCapacityErrorUpstreamWebSocket()
    second_upstream = _AcceptedOutputFreeCapacityErrorUpstreamWebSocket()
    connect_account_ids, selection_exclusions = _install_two_account_bridge_failover(
        monkeypatch,
        first_account=first_account,
        second_account=second_account,
        upstreams=[first_upstream, second_upstream],
    )

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "accepted-capacity-twice",
            "prompt_cache_key": "accepted-capacity-twice-key",
            "stream": True,
        },
    )

    types = [event["type"] for event in events]
    assert types.count("response.created") == 1, types
    assert types.count("response.in_progress") == 1, types
    assert types[-1] == "error", types
    assert events[-1]["error"]["code"] == "server_is_overloaded"
    assert connect_account_ids == ["acc_http_bridge_accepted_twice_a", "acc_http_bridge_accepted_twice_b"]
    assert first_account.id in selection_exclusions[-1]
    assert len(first_upstream.sent_text) == 1
    assert len(second_upstream.sent_text) == 1


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_retries_accepted_output_free_capacity_error_within_one_lifecycle(
    async_client,
    monkeypatch,
):
    """``/v1/responses`` bridge streams propagate startup HTTP errors, but once
    the response has started an accepted output-free capacity failure is
    replayed like the native path: no keepalive frame leaks into the public
    stream during the capacity wait and the client observes one lifecycle."""
    _install_bridge_settings(monkeypatch, enabled=True)
    monkeypatch.setattr(http_bridge_upstream_events_module, "_ACCOUNT_SELECTION_RECOVERY_DEFAULT_SLEEP_SECONDS", 0.01)
    first_account_id = await _import_account(
        async_client,
        "acc_http_bridge_accepted_v1_a",
        "http-bridge-accepted-v1-a@example.com",
    )
    second_account_id = await _import_account(
        async_client,
        "acc_http_bridge_accepted_v1_b",
        "http-bridge-accepted-v1-b@example.com",
    )
    first_account = await _get_account(first_account_id)
    second_account = await _get_account(second_account_id)
    failing_upstream = _AcceptedOutputFreeCapacityErrorUpstreamWebSocket(
        error_code="model_at_capacity",
        error_message="Selected model is at capacity. Please try a different model.",
    )
    retry_upstream = _FakeBridgeUpstreamWebSocket("resp_accepted_v1_retry")
    connect_account_ids, selection_exclusions = _install_two_account_bridge_failover(
        monkeypatch,
        first_account=first_account,
        second_account=second_account,
        upstreams=[failing_upstream, retry_upstream],
    )

    async with async_client.stream(
        "POST",
        "/v1/responses",
        json={
            "model": "gpt-5.4",
            "instructions": "Return exactly OK.",
            "input": "retry-accepted-capacity-v1",
            "prompt_cache_key": "accepted-capacity-v1-key",
            "stream": True,
        },
    ) as response:
        assert response.status_code == 200
        raw_events = [
            json.loads(line[6:])
            async for line in response.aiter_lines()
            if line.startswith("data: ") and line[6:] != "[DONE]"
        ]

    assert not [event for event in raw_events if event.get("type") == "codex.keepalive"], (
        "a public propagated-error stream received a keepalive during the capacity wait"
    )
    _assert_single_response_lifecycle_completed(raw_events)
    assert [event["type"] for event in raw_events].count("response.in_progress") == 1
    assert connect_account_ids == ["acc_http_bridge_accepted_v1_a", "acc_http_bridge_accepted_v1_b"]
    assert first_account.id in selection_exclusions[-1]
    assert len(failing_upstream.sent_text) == 1
    assert len(retry_upstream.sent_text) == 1


@pytest.mark.parametrize(
    ("accepted", "failover_enabled"),
    [(True, True), (False, True), (False, False)],
    ids=["accepted-capacity-message", "precreated-enabled", "precreated-dashboard-disabled"],
)
@pytest.mark.asyncio
async def test_v1_responses_http_bridge_model_not_found_replay_policy(
    async_client, monkeypatch, accepted, failover_enabled
):
    dashboard_settings = _make_dashboard_settings()
    dashboard_settings.deterministic_failover_enabled = failover_enabled
    app_settings = _make_app_settings(enabled=True)
    app_settings.deterministic_failover_enabled = not failover_enabled
    _install_proxy_settings(
        monkeypatch,
        app_settings=app_settings,
        dashboard_settings=dashboard_settings,
    )
    monkeypatch.setattr(http_bridge_upstream_events_module, "_ACCOUNT_SELECTION_RECOVERY_DEFAULT_SLEEP_SECONDS", 0.01)
    first = await _get_account(await _import_account(async_client, "acc_bridge_missing_a", "bridge-missing-a@test.com"))
    second = await _get_account(
        await _import_account(async_client, "acc_bridge_missing_b", "bridge-missing-b@test.com")
    )
    message = "Selected model is at capacity. Please try a different model."
    if accepted:
        failing_upstream = _AcceptedOutputFreeCapacityErrorUpstreamWebSocket(
            error_code="model_not_found", error_message=message
        )
    else:
        failing_upstream = _ModelNotFoundOnlyUpstreamWebSocket()
        failing_upstream.message = message
    replacement = _FakeBridgeUpstreamWebSocket("resp_bridge_missing_replacement")
    connects, exclusions = _install_two_account_bridge_failover(
        monkeypatch, first_account=first, second_account=second, upstreams=[failing_upstream, replacement]
    )
    response = await async_client.post(
        "/v1/responses",
        json={"model": "gpt-5.5", "input": "hello", "stream": True, "prompt_cache_key": "bridge-missing-replay"},
    )

    assert len(failing_upstream.sent_text) == 1
    if not accepted and failover_enabled:
        assert response.status_code == 200
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        assert _assert_single_response_lifecycle_completed(events) == "resp_bridge_missing_replacement_1"
        assert connects == [first.chatgpt_account_id, second.chatgpt_account_id]
        assert first.id in exclusions[-1]
        assert len(replacement.sent_text) == 1
        return

    assert connects == [first.chatgpt_account_id]
    assert exclusions == [frozenset()]
    assert replacement.sent_text == []
    if accepted:
        assert response.status_code == 200
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]
        assert [event["type"] for event in events] == ["response.created", "response.in_progress", "response.failed"]
        assert events[-1]["response"]["error"] == {
            "code": "model_not_found",
            "message": message,
            "type": "service_unavailable_error",
        }
    else:
        assert response.status_code == 404
        assert response.json()["error"] == {
            "code": "model_not_found",
            "message": message,
            "param": "model",
            "type": "invalid_request_error",
        }


class _PromotionUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        await super().send_text(text)
        created = self._messages.get_nowait()
        completed = self._messages.get_nowait()
        self._messages.put_nowait(created)
        self._messages.put_nowait(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.output_text.delta",
                        "delta": "OK",
                        "output_index": 0,
                        "content_index": 0,
                    }
                ),
            )
        )
        self._messages.put_nowait(completed)


@pytest_asyncio.fixture
async def promotion_transport(async_client, app_instance, monkeypatch):
    """Real routes, bridge/session/accounting; only replace upstream I/O."""
    monkeypatch.delenv("CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_INLINE_IMAGES_ENABLED", raising=False)
    dashboard = _make_dashboard_settings()
    dashboard.http_downstream_transport_policy = "smart"
    _install_proxy_settings(monkeypatch, app_settings=_make_app_settings(enabled=True), dashboard_settings=dashboard)
    account_id = await _import_account(async_client, "acc_promotion", "promotion@example.com")
    account = await _get_account(account_id)
    upstreams = []
    raw_calls = []

    async def select_account(self, *args, **kwargs):
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fresh(self, target, **kwargs):
        return target

    async def connect(*args, **kwargs):
        upstream = _PromotionUpstreamWebSocket(response_id_prefix=f"resp_promoted_{len(upstreams)}")
        upstreams.append(upstream)
        return upstream

    async def raw(payload, *args, upstream_stream_transport_override=None, **kwargs):
        raw_calls.append({**kwargs, "upstream_transport": upstream_stream_transport_override})
        response = {
            "id": "resp_raw",
            "object": "response",
            "status": "in_progress",
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "OK"}]}],
            "usage": {"input_tokens": 24, "output_tokens": 2, "total_tokens": 26},
        }
        yield "data: " + json.dumps({"type": "response.created", "response": response}) + "\n\n"
        yield 'data: {"type":"response.output_text.delta","delta":"OK","output_index":0,"content_index":0}\n\n'
        response["status"] = "completed"
        yield "data: " + json.dumps({"type": "response.completed", "response": response}) + "\n\n"

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    monkeypatch.setattr(proxy_module, "core_stream_responses", raw)
    proxy_support.clear_upstream_websocket_transport_failure()
    yield upstreams, raw_calls, dashboard
    proxy_support.clear_upstream_websocket_transport_failure()
    await get_proxy_service_for_app(app_instance).drain_persistence_tasks(timeout_seconds=5.0)


def _promotion_history(first="task"):
    return [
        {"role": "user", "content": first},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "continue"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/responses", "/v1/responses/", "/backend-api/codex/responses"])
@pytest.mark.parametrize("native", [False, True])
async def test_smart_history_http_promotes_and_reuses_without_dropping_context(
    async_client,
    promotion_transport,
    path,
    native,
    caplog,
):
    upstreams, raw_calls, _ = promotion_transport
    headers = {"user-agent": "codex_exec/0.153.4" if native else "OpenAI/Python"}
    caplog.set_level(logging.INFO)
    history = _promotion_history()
    body = {"model": "gpt-5.4", "instructions": "test", "stream": True, "input": history}
    first = await _collect_sse_events(async_client, path, json_body=body, headers=headers)
    second_history = [*history, {"role": "assistant", "content": "OK"}, {"role": "user", "content": "next"}]
    second = await _collect_sse_events(async_client, path, json_body={**body, "input": second_history}, headers=headers)
    assert first[-1]["type"] == second[-1]["type"] == "response.completed"
    assert len(upstreams) == 1
    assert not raw_calls
    frames = [json.loads(frame) for frame in upstreams[0].sent_text]
    assert len(frames[0]["input"]) == len(history)
    assert len(frames[1]["input"]) == len(second_history)
    assert all("previous_response_id" not in frame for frame in frames)
    assert "reason=smart_history" in caplog.text
    assert "event=reuse" in caplog.text
    # Same first 512 characters do not coalesce different conversations.
    await _collect_sse_events(
        async_client, path, json_body={**body, "input": _promotion_history("different")}, headers=headers
    )
    assert len(upstreams) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/chat/completions/"])
async def test_smart_chat_tool_loop_reuses_bridge_with_chat_contract(
    async_client,
    promotion_transport,
    stream,
    path,
    caplog,
):
    upstreams, raw_calls, _ = promotion_transport
    caplog.set_level(logging.INFO)
    messages = [
        {"role": "user", "content": "read file"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_read", "type": "function", "function": {"name": "read", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_read", "content": "file contents"},
    ]
    body = {"model": "gpt-5.4", "messages": messages, "stream": stream}
    if stream:
        body["stream_options"] = {"include_usage": True}
    for _ in range(2):
        response = await async_client.post(path, json=body)
        assert response.status_code == 200, response.text
        if stream:
            chunks = [
                json.loads(line[6:])
                for line in response.text.splitlines()
                if line.startswith("data: ") and line[6:] != "[DONE]"
            ]
            assert chunks and all(chunk["object"] == "chat.completion.chunk" for chunk in chunks)
            assert chunks[-1]["usage"]["total_tokens"] == 26
            assert "data: [DONE]" in response.text
        else:
            assert response.json()["object"] == "chat.completion"
            assert response.json()["choices"][0]["message"]["content"] == "OK"
            assert response.json()["usage"]["total_tokens"] == 26
    assert len(upstreams) == 1
    assert not raw_calls
    assert "reason=smart_tool_result" in caplog.text
    for frame in upstreams[0].sent_text:
        payload = json.loads(frame)
        assert any(item.get("type") == "function_call_output" for item in payload["input"])
        assert "previous_response_id" not in payload


@pytest.mark.asyncio
async def test_smart_promotion_follows_real_outage_and_recovers(async_client, promotion_transport, caplog):
    upstreams, raw_calls, dashboard = promotion_transport
    caplog.set_level(logging.INFO)
    body = {"model": "gpt-5.4", "input": _promotion_history()}
    headers = {"user-agent": "codex_exec/0.153.4"}
    proxy_support.mark_upstream_websocket_transport_failure()
    response = await async_client.post("/v1/responses", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert not upstreams
    assert raw_calls[-1]["upstream_transport"] == "http"
    assert "reason=recent_ws_failure" in caplog.text
    proxy_support.clear_upstream_websocket_transport_failure()
    response = await async_client.post("/v1/responses", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert len(upstreams) == 1
    dashboard.http_downstream_transport_policy = "always_http"
    await async_client.post("/v1/responses", json=body, headers=headers)
    assert len(upstreams[0].sent_text) == 1
    assert "reason=always_http" in caplog.text


@pytest.mark.asyncio
async def test_smart_conversation_keeps_wire_conversation_and_separates_keys(async_client, promotion_transport):
    upstreams, raw_calls, _ = promotion_transport
    body = {"model": "gpt-5.4", "input": "continue", "conversation": "conv_a"}
    for conversation in ["conv_a", "conv_a", "conv_b"]:
        response = await async_client.post("/v1/responses", json={**body, "conversation": conversation})
        assert response.status_code == 200, response.text
    assert len(upstreams) == 2
    assert not raw_calls
    assert len(upstreams[0].sent_text) == 2
    assert all(json.loads(frame)["conversation"] == "conv_a" for frame in upstreams[0].sent_text)
    assert all("previous_response_id" not in json.loads(frame) for frame in upstreams[0].sent_text)


@pytest.mark.asyncio
async def test_smart_conversation_with_session_never_injects_conflicting_response_anchor(
    async_client, promotion_transport
):
    upstreams, _, _ = promotion_transport
    history = _promotion_history()
    for items in [history, [*history, {"role": "assistant", "content": "OK"}, {"role": "user", "content": "again"}]]:
        response = await async_client.post(
            "/v1/responses",
            json={"model": "gpt-5.4", "input": items, "conversation": "conv_session"},
            headers={"session_id": "explicit-session"},
        )
        assert response.status_code == 200, response.text
    assert len(upstreams) == 1
    frames = [json.loads(frame) for frame in upstreams[0].sent_text]
    assert len(frames) == 2
    assert all(frame["conversation"] == "conv_session" and "previous_response_id" not in frame for frame in frames)
    assert len(frames[-1]["input"]) == 5


@pytest.mark.asyncio
async def test_smart_single_turn_stays_http_before_history_promotes(async_client, promotion_transport, caplog):
    upstreams, raw_calls, _ = promotion_transport
    caplog.set_level(logging.INFO)
    body = {"model": "gpt-5.4", "messages": [{"role": "user", "content": "task"}]}
    first = await async_client.post("/v1/chat/completions", json=body)
    assert first.status_code == 200, first.text
    assert not upstreams
    assert raw_calls[-1]["upstream_transport"] == "http"
    second = await async_client.post("/v1/chat/completions", json={**body, "messages": _promotion_history()})
    assert second.status_code == 200, second.text
    assert len(upstreams) == 1
    assert "reason=smart_single_turn" in caplog.text
    assert "reason=smart_history" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "clean",
        "transient",
        "transport",
        "transport_exception",
        "classified",
        "classified_exception",
        "second_classified_exception",
        "second_transport_exception",
        "second",
        "events",
        "anchor",
        "reconnect",
        "admission",
        "reconnect_error",
    ],
)
@pytest.mark.parametrize("path", ["/v1/responses", "/backend-api/codex/responses"])
async def test_http_bridge_zero_event_replay(async_client, monkeypatch, case, path, caplog):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, instance_id=socket.gethostname())
    account_id = await _import_account(async_client, "zero-event-replay", "zero-event@example.com")
    account = await _get_account(account_id)
    first = _PrecreatedCloseUpstreamWebSocket(close_code=1000 if case != "transient" else 1011)
    if case == "events":
        first = _CreatedThenCloseUpstreamWebSocket()
    elif case == "anchor":
        first = _CompleteThenPrecreatedCloseUpstreamWebSocket()
    elif case in {"transport", "transport_exception", "classified", "classified_exception"}:

        class TransportDrop(_FakeBridgeUpstreamWebSocket):
            async def send_text(self, text):
                self.sent_text.append(text)
                code = "upstream_keepalive_timeout" if case == "classified" else None
                await self._messages.put(
                    _FakeUpstreamMessage("error", error="connection reset", error_code=code, transport_ended=True)
                )

        if case in {"transport_exception", "classified_exception"}:

            class RaisedTransportDrop(TransportDrop):
                async def receive(self):
                    await super().receive()
                    code = "upstream_keepalive_timeout" if case == "classified_exception" else "upstream_unavailable"
                    raise UpstreamWebSocketTransportError("connection reset", error_code=code)

            first = RaisedTransportDrop()
        else:
            first = TransportDrop()
    second = _PrecreatedCloseUpstreamWebSocket(close_code=1000) if case == "second" else _FakeBridgeUpstreamWebSocket()
    if case in {"second_classified_exception", "second_transport_exception"}:

        class ReplacementTransportError(_FakeBridgeUpstreamWebSocket):
            async def receive(self):
                await super().receive()
                if case == "second_classified_exception":
                    raise UpstreamWebSocketTransportError(
                        "replacement keepalive expired", error_code="upstream_keepalive_timeout"
                    )
                raise UpstreamWebSocketTransportError("replacement connection reset", error_code="upstream_unavailable")

        second = ReplacementTransportError()
    fallback_account_id = await _import_account(async_client, "zero-event-fallback", "zero-event-fallback@example.com")
    fallback_account = await _get_account(fallback_account_id)
    selection_preferences: list[str | None] = []
    connects, exclusions = _install_two_account_bridge_failover(
        monkeypatch,
        first_account=account,
        second_account=fallback_account,
        upstreams=[first, second],
        selection_preferences=selection_preferences,
    )
    if case == "reconnect_error":

        async def failing_reconnect(self, session, *, request_state, **kwargs):
            raise ProxyResponseError(503, openai_error("upstream_unavailable", "reconnect failed"))

        monkeypatch.setattr(proxy_module.ProxyService, "_reconnect_http_bridge_session", failing_reconnect)
    reacquired_account_ids: list[str] = []
    if case in {"reconnect", "admission"}:
        reconnect = proxy_module.ProxyService._reconnect_http_bridge_session
        acquire_lease = proxy_module.ProxyService._acquire_account_response_create_lease_or_overload

        async def reconnect_with_expiry(self, session, *, request_state, **kwargs):
            await reconnect(self, session, request_state=request_state, **kwargs)
            deadline = request_state.bridge_request_deadline
            assert deadline is not None and self._clock.monotonic() < deadline
            assert not request_state.response_create_admission_reacquire_required
            if case == "reconnect":
                monkeypatch.setattr(self._clock, "monotonic", lambda: deadline)
            else:
                await self._release_request_state_account_response_create_lease(request_state)

                async def acquire_with_expiry(**lease_kwargs):
                    lease = await acquire_lease(self, **lease_kwargs)
                    reacquired_account_ids.append(lease.account_id)
                    monkeypatch.setattr(self._clock, "monotonic", lambda: deadline)
                    return lease

                monkeypatch.setattr(self, "_acquire_account_response_create_lease_or_overload", acquire_with_expiry)

        monkeypatch.setattr(proxy_module.ProxyService, "_reconnect_http_bridge_session", reconnect_with_expiry)
    payload = {
        "model": "gpt-5.1",
        "instructions": "Return OK",
        "input": "hello",
        "stream": True,
        "prompt_cache_key": f"zero-event-{account_id}",
    }
    if case == "anchor":
        prime = await async_client.post(path, json=payload)
        prime_events = [
            json.loads(line[6:])
            for line in prime.text.splitlines()
            if line.startswith("data: ") and line[6:] != "[DONE]"
        ]
        payload["previous_response_id"] = _assert_single_response_lifecycle_completed(prime_events)
    with caplog.at_level("INFO", logger="app.modules.proxy.service"):
        response = await async_client.post(path, json=payload)
    events = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line[6:] != "[DONE]"
    ]
    if case in {"clean", "transient", "transport", "transport_exception"}:
        assert response.status_code == 200
        _assert_single_response_lifecycle_completed(events)
        assert len(connects) == 2
        assert connects[0] == connects[1] == account.chatgpt_account_id
        assert fallback_account.chatgpt_account_id not in connects
        # The reconnect selection must ask for the original account.
        assert selection_preferences[-1] == account.id
        assert first.closed
        assert len(first.sent_text) == len(second.sent_text) == 1
        assert json.loads(first.sent_text[0]) == json.loads(second.sent_text[0])
        assert "event=zero_event_replay" in caplog.text
        assert "detail=resent" in caplog.text
    elif case in {"classified", "classified_exception"}:
        assert len(connects) == 1
        assert len(first.sent_text) == 1
        assert second.sent_text == []
        if path == "/v1/responses":
            assert response.status_code == 502
            assert response.json()["error"]["code"] == "upstream_keepalive_timeout"
        else:
            assert events[-1]["type"] == "response.failed"
            assert events[-1]["response"]["error"]["code"] == "upstream_keepalive_timeout"
    elif case == "second_classified_exception":
        assert len(connects) == 2
        assert len(first.sent_text) == len(second.sent_text) == 1
        if path == "/v1/responses":
            assert response.status_code == 502
            error = response.json()["error"]
        else:
            assert events[-1]["type"] == "response.failed"
            error = events[-1]["response"]["error"]
        assert error["code"] == "upstream_keepalive_timeout"
        assert error["message"] == "replacement keepalive expired"
    elif case in {"reconnect", "admission"}:
        assert reacquired_account_ids == ([account.id] if case == "admission" else [])
        assert len(connects) == 2
        assert len(first.sent_text) == 1
        assert second.sent_text == []
        if path == "/v1/responses":
            assert response.status_code == 502
            assert response.json()["error"]["code"] == "request_timeout"
        else:
            assert events[-1]["type"] == "response.failed"
            assert events[-1]["response"]["error"]["code"] == "request_timeout"
        assert "event=zero_event_replay" in caplog.text
        assert "detail=refused" in caplog.text
        assert "detail=stream_incomplete" in caplog.text
    elif case == "reconnect_error":
        assert len(connects) == 1
        assert len(first.sent_text) == 1
        assert second.sent_text == []
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "upstream_unavailable"
        assert "event=zero_event_replay" in caplog.text
        assert "detail=failed" in caplog.text
        assert "detail=refused" not in caplog.text
    else:
        if events:
            assert events[-1]["type"] == "response.failed"
            error = events[-1]["response"]["error"]
        else:
            assert response.status_code == 502
            error = response.json()["error"]
        assert error["code"] == "stream_incomplete"
        replacement_sent = case in {"second", "second_transport_exception"}
        assert len(connects) == (2 if replacement_sent else 1)
        assert len(first.sent_text) == (2 if case == "anchor" else 1)
        assert len(second.sent_text) == (1 if replacement_sent else 0)
        if case == "second_transport_exception":
            assert error["message"] == "replacement connection reset"
    assert all(account_id not in excluded for excluded in exclusions)


@pytest.mark.asyncio
@pytest.mark.parametrize("progress", ["queued", "buffered", "acknowledged"])
async def test_http_bridge_idle_lookup_preserves_reader_progress(async_client, app_instance, monkeypatch, progress):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, instance_id=socket.gethostname())
    account_id = await _import_account(async_client, "idle-progress", "idle-progress@example.com")
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)

    class PendingUpstream(_SilentUpstreamWebSocket):
        async def send_text(self, text):
            await super().send_text(text)
            session = next(iter(service._http_bridge_sessions.values()))
            session.pending_requests[0].operation_id = "idle-progress-operation"

    upstream = PendingUpstream()
    connects, _ = _install_two_account_bridge_failover(
        monkeypatch, first_account=account, second_account=account, upstreams=[upstream]
    )
    lookup_called = False
    lookup_release = asyncio.Event()
    lookup_cancelled = asyncio.Event()
    lookup_cleaned_up = asyncio.Event()
    buffered_resumed = False

    async def emit(event):
        await upstream._messages.put(_FakeUpstreamMessage("text", text=json.dumps(event)))

    async def complete_response():
        await emit(
            {
                "type": "response.created",
                "response": {"id": "resp_idle_progress", "object": "response", "status": "in_progress"},
            }
        )
        await emit(
            {
                "type": "response.completed",
                "response": {
                    "id": "resp_idle_progress",
                    "object": "response",
                    "status": "completed",
                    "output": [],
                },
            }
        )

    async def lookup(*, operation_id):
        nonlocal lookup_called
        assert operation_id == "idle-progress-operation"
        lookup_called = True
        if progress == "acknowledged":
            return SimpleNamespace(state="acknowledged")
        if progress == "queued":
            await complete_response()
        else:
            await emit(
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {"id": "rs_idle_progress", "type": "reasoning", "summary": []},
                }
            )
        try:
            await lookup_release.wait()
        finally:
            lookup_cancelled.set()
            await lookup_release.wait()
            lookup_cleaned_up.set()

    scheduler = RealScheduler()
    forced_idle = False

    @contextlib.asynccontextmanager
    async def timeout_for_idle(delay: float):
        nonlocal forced_idle, buffered_resumed
        if not forced_idle:
            forced_idle = True
            raise TimeoutError
        if progress == "buffered" and not buffered_resumed:
            buffered_resumed = True
            await _wait_for_event(lookup_cancelled)
            session = next(iter(service._http_bridge_sessions.values()))
            state = session.pending_requests[0]
            assert state.response_event_count == 0
            assert state.deferred_reasoning_downstream_texts
            assert state.event_queue is not None and state.event_queue.empty()
            await complete_response()
        async with asyncio.timeout(delay) as cm:
            yield cm

    monkeypatch.setattr(scheduler, "timeout", timeout_for_idle)
    monkeypatch.setattr(http_bridge_streaming_module, "scheduler_for", lambda _: scheduler)
    monkeypatch.setattr(http_bridge_streaming_module, "_http_bridge_eventless_max_keepalive_count", lambda *a, **k: 1)
    monkeypatch.setattr(service._durable_bridge, "get_operation", lookup)

    try:
        events = await asyncio.wait_for(
            _collect_sse_events(
                async_client,
                "/backend-api/codex/responses",
                json_body={"model": "gpt-5.1", "instructions": "Return OK", "input": "hello", "stream": True},
                headers={"x-codex-session-id": "idle-progress"},
            ),
            timeout=_TEST_SYNC_TIMEOUT_SECONDS,
        )
        if progress != "acknowledged":
            await _wait_for_event(lookup_cancelled)
            assert not lookup_cleaned_up.is_set()
            assert any(not task.done() for task in service._background_cleanup_tasks)
    finally:
        lookup_release.set()
        if lookup_called and progress != "acknowledged":
            await _wait_for_event(lookup_cleaned_up)
    assert forced_idle and lookup_called
    assert len(connects) == len(upstream.sent_text) == 1
    if progress != "acknowledged":
        assert not upstream.closed
        event_types = [event["type"] for event in events]
        assert event_types.count("response.created") == event_types.count("response.completed") == 1
        assert event_types[-1] == "response.completed"
        if progress == "buffered":
            assert buffered_resumed
            assert event_types.count("response.output_item.added") == 1
        else:
            assert event_types == ["response.created", "response.completed"]
    else:
        assert events[-1]["type"] == "response.failed"
        assert events[-1]["response"]["error"]["code"] == "bridge_eventless_timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["idle-race", "lookup-error"])
async def test_http_bridge_durable_clean_close_replay(async_client, app_instance, monkeypatch, case):
    instance_id = socket.gethostname()
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, instance_id=instance_id)
    account_id = await _import_account(async_client, "durable-clean-close", "durable-close@example.com")
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    operation_id = "durable-clean-close-operation"
    second_retry_entered = asyncio.Event()
    idle_checked = asyncio.Event()
    idle_results: list[bool] = []

    class DurablePrecreatedClose(_PrecreatedCloseUpstreamWebSocket):
        async def send_text(self, text):
            # Seed a submitted durable operation without introducing a continuity anchor.
            session = next(iter(service._http_bridge_sessions.values()))
            assert session.durable_session_id is not None and session.durable_owner_epoch is not None
            operation = await service._durable_bridge.record_operation(
                operation_id=operation_id,
                session_id=session.durable_session_id,
                owner_epoch=session.durable_owner_epoch,
                instance_id=instance_id,
                request_fingerprint=operation_id,
                account_id=account_id,
                model="gpt-5.1",
                parent_response_id=None,
            )
            assert operation is not None and operation.state == "submitted"
            session.pending_requests[0].operation_id = operation_id
            await super().send_text(text)

    first = DurablePrecreatedClose(close_code=1000)
    second = _PrecreatedCloseUpstreamWebSocket(close_code=1000)
    third = _FakeBridgeUpstreamWebSocket()
    connects, _ = _install_two_account_bridge_failover(
        monkeypatch, first_account=account, second_account=account, upstreams=[first, second, third]
    )
    lookup_failed = False
    if case == "lookup-error":
        get_operation = service._durable_bridge.get_operation

        async def lookup(*, operation_id):
            nonlocal lookup_failed
            if not lookup_failed:
                lookup_failed = True
                raise RuntimeError("local durable lookup failed")
            return await get_operation(operation_id=operation_id)

        monkeypatch.setattr(service._durable_bridge, "get_operation", lookup)
    settle = AsyncMock(wraps=service._fail_http_bridge_reader_and_maybe_retire)
    monkeypatch.setattr(service, "_fail_http_bridge_reader_and_maybe_retire", settle)

    if case == "idle-race":
        retry = service._retry_http_bridge_precreated_request

        async def synchronize_retry(session, **kwargs):
            if not kwargs.get("restart_reader"):
                if kwargs.get("zero_event_replay") and second.sent_text:
                    # Pause before the replay-count guard, which skips the durable lookup.
                    second_retry_entered.set()
                    await _wait_for_event(idle_checked)
                return await retry(session, **kwargs)
            assert second_retry_entered.is_set() and not idle_checked.is_set()
            assert session.last_upstream_close_code == 1000
            try:
                retried = await retry(session, **kwargs)
                idle_results.append(retried)
                return retried
            finally:
                idle_checked.set()

        @contextlib.asynccontextmanager
        async def timeout_for_idle(delay: float):
            if not idle_checked.is_set():
                await _wait_for_event(second_retry_entered)
                raise TimeoutError
            async with asyncio.timeout(delay) as cm:
                yield cm

        scheduler = RealScheduler()
        monkeypatch.setattr(scheduler, "timeout", timeout_for_idle)
        monkeypatch.setattr(http_bridge_streaming_module, "scheduler_for", lambda _: scheduler)
        monkeypatch.setattr(
            http_bridge_streaming_module, "_http_bridge_eventless_max_keepalive_count", lambda *a, **k: 1
        )
        monkeypatch.setattr(service, "_http_bridge_clean_close_retry_max_count", lambda: 1)
        monkeypatch.setattr(service, "_http_bridge_clean_close_retry_jitter_seconds", lambda: 0.0)
        monkeypatch.setattr(service, "_retry_http_bridge_precreated_request", synchronize_retry)

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={"model": "gpt-5.1", "instructions": "Return OK", "input": "hello", "stream": True},
        headers={"x-codex-session-id": "durable-clean-close"},
    )
    assert len(first.sent_text) == 1
    assert third.sent_text == []
    assert events[-1]["type"] == "response.failed"
    assert events[-1]["response"]["error"]["code"] == "stream_incomplete"
    if case == "idle-race":
        assert second_retry_entered.is_set()
        assert idle_results == [False]
        assert len(connects) == 2
        assert len(second.sent_text) == 1
    else:
        assert lookup_failed
        assert len(connects) == 1
        assert second.sent_text == []
        settle.assert_awaited_once()
        assert settle.await_args is not None
        assert settle.await_args.kwargs["upstream_close_code"] == 1000
        assert settle.await_args.kwargs["transport_classification"] == "websocket_close_clean"
        assert settle.await_args.kwargs["penalize_account"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["reader", "idle"])
async def test_http_bridge_shared_admission_refuses_acknowledged_operation(app_instance, path):
    service = get_proxy_service_for_app(app_instance)
    request_state = proxy_module._WebSocketRequestState(
        request_id="req-acknowledged-op",
        model="gpt-5.1",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        request_text=json.dumps({"type": "response.create", "model": "gpt-5.1", "input": []}),
        response_create_sent_at=time.monotonic(),
        operation_id="acknowledged-op",
        event_queue=asyncio.Queue(),
    )
    session = SimpleNamespace(
        pending_lock=asyncio.Lock(),
        pending_requests=deque([request_state]),
        send_settlement_claimed=None,
        last_upstream_close_code=None,
        key=SimpleNamespace(affinity_kind="session_header", affinity_key="k", strength="soft"),
        account=SimpleNamespace(id="acct"),
        request_model="gpt-5.1",
    )
    lookups: list[str] = []

    async def get_operation(*, operation_id):
        lookups.append(operation_id)
        return SimpleNamespace(state="completed")

    admitted = AsyncMock(return_value=True)
    fake_service = SimpleNamespace(
        _durable_bridge=SimpleNamespace(get_operation=get_operation),
        _retry_http_bridge_precreated_request_admitted=admitted,
    )
    retried = await type(service)._retry_http_bridge_precreated_request(
        fake_service, cast(Any, session), zero_event_replay=path == "reader", restart_reader=path == "idle"
    )
    assert retried is False
    assert lookups == ["acknowledged-op"]
    admitted.assert_not_awaited()


@pytest.mark.asyncio
async def test_http_bridge_zero_event_replay_waits_for_briefly_saturated_file_owner(async_client, monkeypatch):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, instance_id=socket.gethostname())
    monkeypatch.setattr(proxy_support, "_HARD_AFFINITY_RECOVERY_SLEEP_SECONDS", 0.01)
    account_id = await _import_account(async_client, "zero-event-file-owner", "zero-event-file-owner@example.com")
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(async_client._transport.app)
    await service._pin_file_account("file_zero_event_owner", account.id)
    first = _PrecreatedCloseUpstreamWebSocket(close_code=1000)
    second = _FakeBridgeUpstreamWebSocket()
    upstreams = [first, second]
    connects: list[str | None] = []
    selection_calls: list[dict[str, object]] = []

    async def fake_select_account(**kwargs: object) -> AccountSelection:
        selection_calls.append(dict(kwargs))
        # Initial selection succeeds; the first reconnect selection finds the
        # required owner briefly saturated; the retry succeeds.
        if len(selection_calls) == 2:
            return AccountSelection(
                account=None,
                error_message="Hard affinity owner account is unavailable",
                error_code="hard_affinity_saturated",
            )
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connects.append(account_id_header)
        return upstreams.pop(0)

    monkeypatch.setattr(service._load_balancer, "select_account", fake_select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "Read the file."},
                        {"type": "input_file", "file_id": "file_zero_event_owner"},
                    ],
                }
            ],
            "prompt_cache_key": "zero-event-file-owner-key",
            "stream": True,
        },
    )

    _assert_single_response_lifecycle_completed(events)
    assert len(selection_calls) == 3
    assert all(call["required_account_id"] == account.id for call in selection_calls)
    assert connects == [account.chatgpt_account_id, account.chatgpt_account_id]
    assert len(first.sent_text) == len(second.sent_text) == 1


@pytest.mark.asyncio
async def test_http_bridge_zero_event_replay_respects_active_retry_circuit_cooldown(
    async_client, app_instance, monkeypatch, caplog
):
    _install_bridge_settings_with_limits(monkeypatch, enabled=True, instance_id=socket.gethostname())
    account_id = await _import_account(async_client, "zero-event-cooldown", "zero-event-cooldown@example.com")
    account = await _get_account(account_id)
    service = get_proxy_service_for_app(app_instance)
    monkeypatch.setattr(service, "_load_http_bridge_retry_circuit", AsyncMock(return_value=True))

    class DropIntoCooldown(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text):
            self.sent_text.append(text)
            session = next(iter(service._http_bridge_sessions.values()))
            assert session.key.strength == "hard"
            cast(Any, service)._http_bridge_retry_circuits[session.key] = (
                http_bridge_retry_circuit_module._HTTPBridgeRetryCircuitState(
                    consecutive_failures=2,
                    cooldown_until=time.monotonic() + 60.0,
                    last_detail="stream_incomplete",
                    last_touched_monotonic=time.monotonic(),
                    persisted_updated_at_epoch=0.0,
                )
            )
            await self._messages.put(_FakeUpstreamMessage("error", error="connection reset", transport_ended=True))

    first = DropIntoCooldown()
    second = _FakeBridgeUpstreamWebSocket()
    connects, _ = _install_two_account_bridge_failover(
        monkeypatch,
        first_account=account,
        second_account=account,
        upstreams=[first, second],
    )
    with caplog.at_level("INFO"):
        events = await _collect_sse_events(
            async_client,
            "/backend-api/codex/responses",
            json_body={"model": "gpt-5.1", "instructions": "Return OK", "input": "hello", "stream": True},
            headers={"x-codex-session-id": "zero-event-cooldown-session"},
        )
    assert events[-1]["type"] == "response.failed"
    assert len(connects) == 1
    assert len(first.sent_text) == 1
    assert second.sent_text == []
    assert "event=suppressed" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("framed", [True, False])
async def test_owner_forward_confirmed_retry_give_up_yields_single_failed_event_without_done(
    async_client,
    monkeypatch,
    framed,
):
    """A typed retry-layer give-up crosses the real owner route and client as one failed event.

    The loopback origin forwards the signed request to the real
    ``/internal/bridge/responses`` route and relays its actual body and
    Content-Type. Only the service stream is stubbed, and it carries the typed
    give-up with no JSON marker.
    """
    from aiohttp import web

    from app.core.errors import TransportRetryExhaustedSse, response_failed_event
    from app.core.utils.sse import format_sse_event
    from app.modules.proxy import api as proxy_api_module
    from app.modules.proxy.http_bridge_forwarding import (
        HTTP_BRIDGE_FRAMED_SSE_MEDIA_TYPE,
        HTTP_BRIDGE_INTERNAL_FORWARD_PATH,
        HTTPBridgeForwardContext,
        HTTPBridgeOwnerClient,
        build_owner_forward_headers,
    )

    owner_settings = _make_app_settings(
        enabled=True,
        instance_id="instance-a",
        instance_ring=["instance-a", "instance-b"],
    )
    _install_proxy_settings(
        monkeypatch,
        app_settings=owner_settings,
        dashboard_settings=_make_dashboard_settings(),
    )
    monkeypatch.setattr(proxy_api_module, "get_settings", lambda: owner_settings)
    await _import_account(
        async_client,
        "acc_owner_forward_give_up",
        "owner-forward-give-up@example.com",
    )

    response_id = "resp_owner_give_up_1"
    owner_blocks = [
        format_sse_event(
            {"type": "response.created", "response": {"id": response_id, "object": "response", "status": "in_progress"}}
        ),
        TransportRetryExhaustedSse(
            format_sse_event(
                response_failed_event(
                    "upstream_unavailable", "Owner exhausted upstream retries", response_id=response_id
                )
            )
        ),
    ]

    async def owner_service_stream(self, *args, **kwargs):
        del self, args, kwargs
        for block in owner_blocks:
            yield block

    monkeypatch.setattr(proxy_module.ProxyService, "stream_http_responses", owner_service_stream)

    payload = proxy_module.ResponsesRequest.model_validate(
        {"model": "gpt-5.3-codex-spark", "instructions": "Return exactly OK.", "input": "hello"}
    )
    context = HTTPBridgeForwardContext(
        origin_instance="instance-b",
        target_instance="instance-a",
        codex_session_affinity=False,
        downstream_turn_state=None,
    )
    headers = {"x-request-id": "origin-request", "user-agent": "codex_exec/0.153.4"}
    if not framed:
        with pytest.raises(proxy_module.ProxyResponseError) as exc:
            await async_client.post(
                HTTP_BRIDGE_INTERNAL_FORWARD_PATH,
                json=payload.model_dump_for_forwarding(),
                headers=build_owner_forward_headers(headers=headers, payload=payload, context=context),
            )
        assert exc.value.payload["error"]["code"] == "stream_incomplete"
        return

    seen_accept: list[str] = []
    owner_content_types: list[str] = []
    dropped_headers = {"host", "content-length", "connection", "transfer-encoding", "accept-encoding"}

    async def origin_loopback_handler(request: web.Request) -> web.Response:
        seen_accept.append(request.headers.get("Accept", ""))
        owner_response = await async_client.post(
            HTTP_BRIDGE_INTERNAL_FORWARD_PATH,
            content=await request.read(),
            headers={key: value for key, value in request.headers.items() if key.lower() not in dropped_headers},
        )
        assert owner_response.status_code == 200, owner_response.text
        owner_content_types.append(owner_response.headers["content-type"])
        return web.Response(
            body=owner_response.content, headers={"Content-Type": owner_response.headers["content-type"]}
        )

    loopback_app = web.Application()
    loopback_app.router.add_post(HTTP_BRIDGE_INTERNAL_FORWARD_PATH, origin_loopback_handler)
    runner = web.AppRunner(loopback_app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        owner_stream = HTTPBridgeOwnerClient().stream_responses(
            owner_endpoint=f"http://127.0.0.1:{port}",
            payload=payload,
            headers=headers,
            context=context,
            request_started_at=time.monotonic(),
        )
        blocks = [
            block
            async for block in proxy_api_module._normalize_public_responses_stream(
                owner_stream,
                enforce_openai_sdk_contract=False,
                preserve_native_failure_lifecycle=True,
            )
        ]
    finally:
        await runner.cleanup()

    assert seen_accept == [HTTP_BRIDGE_FRAMED_SSE_MEDIA_TYPE]
    assert [value.split(";", 1)[0] for value in owner_content_types] == [HTTP_BRIDGE_FRAMED_SSE_MEDIA_TYPE]
    assert not any("[DONE]" in block for block in blocks)
    events = [json.loads(block.split("data: ", 1)[1]) for block in blocks]
    failed = [event for event in events if event["type"] == "response.failed"]
    assert len(failed) == 1
    assert failed[0]["response"]["id"] == response_id
    assert failed[0]["response"]["error"]["code"] == "upstream_unavailable"
    assert events[-1] is failed[0]


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_admission_timeout_returns_429_to_creator_and_waiter(
    async_client, app_instance, monkeypatch
):
    _install_bridge_settings_with_limits(
        monkeypatch,
        enabled=True,
        admission_wait_timeout_seconds=0.25,
    )
    await _import_account(async_client, "acc_http_bridge_creator_cancel", "http-bridge-creator-cancel@example.com")
    service = get_proxy_service_for_app(app_instance)
    service._http_bridge_sessions.clear()
    service._http_bridge_inflight_sessions.clear()
    create_started = asyncio.Event()

    async def hanging_create_http_bridge_session(self, key, **_kwargs):
        del self, key
        if create_started.is_set():
            # The waiter's own retry after the creator finalizes.
            raise proxy_module.ProxyResponseError(503, proxy_module.openai_error("no_accounts", "no accounts"))
        create_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(proxy_module.ProxyService, "_create_http_bridge_session", hanging_create_http_bridge_session)

    payload = {
        "model": "gpt-5.1",
        "instructions": "Return exactly OK.",
        "input": "creator-cancel",
        "prompt_cache_key": "http-bridge-creator-cancel",
    }
    creator_task = asyncio.create_task(async_client.post("/v1/responses", json=payload))
    await _wait_for_event(create_started)
    waiter = await asyncio.wait_for(
        async_client.post("/v1/responses", json=payload), timeout=_TEST_SYNC_TIMEOUT_SECONDS
    )
    creator = await asyncio.wait_for(creator_task, timeout=_TEST_SYNC_TIMEOUT_SECONDS)

    assert waiter.status_code == 503
    assert waiter.json()["error"]["code"] == "no_accounts"
    assert creator.status_code == 429
    assert creator.json()["error"]["code"] == "capacity_exhausted_active_sessions"


@pytest.mark.asyncio
async def test_v1_responses_http_bridge_routes_backed_off_hard_continuity_owner(
    async_client,
    app_instance,
    monkeypatch,
):
    """HTTP bridge entry-point regression for #2486: an unexpired transient
    error backoff on a proven hard continuity owner must still admit and route
    the continuation to that owner without selecting a healthy sibling."""
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(
        async_client,
        "acc_http_bridge_backoff_owner",
        "http-bridge-backoff-owner@example.com",
    )
    owner = await _get_account(owner_id)

    owner_turn1_upstream = _FakeBridgeUpstreamWebSocket("resp_backoff_owner_t1")
    owner_turn2_upstream = _FakeBridgeUpstreamWebSocket("resp_backoff_owner_t2")
    sibling_upstream = _FakeBridgeUpstreamWebSocket("resp_backoff_sibling")
    upstreams_by_account: dict[str, deque[_FakeBridgeUpstreamWebSocket]] = {
        "acc_http_bridge_backoff_owner": deque([owner_turn1_upstream, owner_turn2_upstream]),
        "acc_http_bridge_backoff_sibling": deque([sibling_upstream]),
    }
    connect_calls: list[str | None] = []

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_calls.append(account_id_header)
        assert account_id_header is not None
        return upstreams_by_account[account_id_header].popleft()

    async def fail_legacy_stream(*args, **kwargs):
        del args, kwargs
        raise AssertionError("legacy core_stream_responses path must not be used when HTTP bridge is enabled")

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)

    first = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "turn 1",
            "prompt_cache_key": "http-bridge-hard-owner-backoff",
        },
    )
    assert first.status_code == 200, first.text
    first_response_id = first.json()["id"]
    assert first_response_id == "resp_backoff_owner_t1_1"

    service = get_proxy_service_for_app(app_instance)
    assert await service.drain_persistence_tasks(timeout_seconds=_TEST_SYNC_TIMEOUT_SECONDS)

    # Close the in-memory bridge session without releasing the durable owner
    # record so the continuation must re-run bridge session creation and real
    # LoadBalancer selection with proven continuity ownership.
    async with service._http_bridge_lock:
        live_sessions = list(service._http_bridge_sessions.values())
        service._http_bridge_sessions.clear()
        service._http_bridge_turn_state_index.clear()
        service._http_bridge_previous_response_index.clear()
    for live_session in live_sessions:
        await service._close_http_bridge_session(live_session, release_durable_session=False)

    sibling_id = await _import_account(
        async_client,
        "acc_http_bridge_backoff_sibling",
        "http-bridge-backoff-sibling@example.com",
    )
    sibling = await _get_account(sibling_id)
    assert sibling.status == AccountStatus.ACTIVE

    # Arm an unexpired transient error backoff on the proven owner.
    service._load_balancer._runtime[owner.id] = load_balancer_module.RuntimeState(
        error_count=5,
        last_error_at=time.time() - 1.0,
    )

    # Confirm the healthy sibling is preferred for unrelated traffic while the
    # owner is in backoff.
    unrelated = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "unrelated turn",
            "prompt_cache_key": "http-bridge-unrelated-healthy-check",
        },
    )
    assert unrelated.status_code == 200, unrelated.text
    assert unrelated.json()["id"] == "resp_backoff_sibling_1"

    # Now send the continuation referencing the owner's previous_response_id:
    # the HTTP bridge and ProxyService must preserve ownership evidence and
    # admit the backed-off owner instead of selecting the healthy sibling.
    second = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": "turn 2",
            "prompt_cache_key": "http-bridge-hard-owner-backoff",
            "previous_response_id": first_response_id,
        },
    )
    assert second.status_code == 200, second.text
    assert second.json()["id"] == "resp_backoff_owner_t2_1"
    assert connect_calls == [
        "acc_http_bridge_backoff_owner",
        "acc_http_bridge_backoff_sibling",
        "acc_http_bridge_backoff_owner",
    ]
    assert len(sibling_upstream.sent_text) == 1
    assert len(owner_turn2_upstream.sent_text) == 1
    assert json.loads(owner_turn2_upstream.sent_text[0])["previous_response_id"] == first_response_id


def _completed_response_id_from_sse(response_text: str) -> str:
    return next(
        json.loads(line[6:])["response"]["id"]
        for line in response_text.splitlines()
        if line.startswith("data: ")
        and line[6:] != "[DONE]"
        and json.loads(line[6:]).get("type") == "response.completed"
    )


@pytest.mark.asyncio
async def test_native_codex_mid_turn_steer_replaces_retiring_bridge_session_on_same_account(
    async_client,
    app_instance,
    monkeypatch,
) -> None:
    """A mid-turn steer whose checked-out bridge retires pre-submit replaces it on the same account."""
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(
        async_client,
        "acc_http_bridge_steer_retire",
        "http-bridge-steer-retire@example.com",
    )
    owner = await _get_account(owner_id)
    upstreams = [
        _FakeBridgeUpstreamWebSocket("resp_steer_t1"),
        _FakeBridgeUpstreamWebSocket("resp_steer_t2"),
    ]
    connect_accounts: list[str] = []

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline
        assert kwargs.get("preferred_account_id") in (None, owner.id)
        assert owner.id not in (kwargs.get("exclude_account_ids") or set())
        return AccountSelection(account=owner, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, base_url, session
        connect_accounts.append(account_id_header)
        return upstreams[len(connect_accounts) - 1]

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    headers = {
        "session_id": "mid-turn-steer-retire-session",
        "user-agent": "codex_exec/0.153.4",
    }
    first_input = [{"role": "user", "content": [{"type": "input_text", "text": "turn 1"}]}]
    async with _client_reporting_committed_stream_failures(app_instance) as client:
        first = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": first_input},
            headers=headers,
        )
        assert first.status_code == 200, first.text

        service = get_proxy_service_for_app(app_instance)
        original_submit = service._submit_http_bridge_request
        retired_once = False

        async def retire_on_first_steer_submit(session, **kwargs):
            nonlocal retired_once
            if not retired_once:
                retired_once = True
                session.upstream_control.reconnect_requested = True
                session.upstream_control.retire_after_drain = True
                session.closed = True
            return await original_submit(session, **kwargs)

        monkeypatch.setattr(service, "_submit_http_bridge_request", retire_on_first_steer_submit)
        steer_input = [
            *first_input,
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "OK", "annotations": []}],
            },
            {"role": "user", "content": [{"type": "input_text", "text": "steer"}]},
        ]
        second = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": steer_input},
            headers=headers,
        )

    assert second.status_code == 200, second.text
    assert _completed_response_id_from_sse(second.text) == "resp_steer_t2_1"
    assert connect_accounts == [owner.chatgpt_account_id, owner.chatgpt_account_id]


@pytest.mark.asyncio
async def test_native_codex_pre_submit_retiring_refusal_when_replacement_blocked_returns_502_json(
    async_client,
    app_instance,
    monkeypatch,
) -> None:
    """When replacement also hits a pre-submit retiring refusal, return HTTP 502 JSON, never empty 200."""
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(
        async_client,
        "acc_http_bridge_steer_blocked",
        "http-bridge-steer-blocked@example.com",
    )
    owner = await _get_account(owner_id)
    upstreams = [
        _FakeBridgeUpstreamWebSocket("resp_steer_blocked_t1"),
        _FakeBridgeUpstreamWebSocket("resp_steer_blocked_t2"),
    ]
    connect_calls = 0

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=owner, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_calls
        upstream = upstreams[min(connect_calls, len(upstreams) - 1)]
        connect_calls += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    headers = {
        "session_id": "mid-turn-steer-blocked-session",
        "user-agent": "codex_exec/0.153.4",
    }
    first_input = [{"role": "user", "content": [{"type": "input_text", "text": "turn 1"}]}]
    service = get_proxy_service_for_app(app_instance)
    original_submit = service._submit_http_bridge_request
    submit_calls = 0

    async def always_retire_on_steer(session, **kwargs):
        nonlocal submit_calls
        submit_calls += 1
        session.upstream_control.reconnect_requested = True
        session.upstream_control.retire_after_drain = True
        session.closed = True
        async with service._http_bridge_lock:
            service._http_bridge_sessions.pop(session.key, None)
        return await original_submit(session, **kwargs)

    async with _client_reporting_committed_stream_failures(app_instance) as client:
        first = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": first_input},
            headers=headers,
        )
        assert first.status_code == 200, first.text

        monkeypatch.setattr(service, "_submit_http_bridge_request", always_retire_on_steer)
        second = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": [*first_input, "steer"]},
            headers=headers,
        )

    assert second.status_code == 502, f"native client received {second.status_code} with body {second.text!r}"
    assert second.json()["error"]["code"] == "upstream_unavailable"
    assert submit_calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("poison_quarantined", [False, True])
async def test_native_codex_proxy_injected_stale_anchor_recovers_with_same_owner_unanchored_replay(
    async_client,
    app_instance,
    monkeypatch,
    poison_quarantined: bool,
) -> None:
    """Unanchored full Codex history trimmed behind a proxy-injected anchor recovers unanchored on the same owner."""
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(
        async_client,
        f"acc_proxy_anchor_replay_{poison_quarantined}",
        f"proxy-anchor-replay-{poison_quarantined}@example.com",
    )
    owner = await _get_account(owner_id)
    first_upstream = _FakeBridgeUpstreamWebSocket("resp_proxy_injected_dead")
    rejecting_upstream = _DeniesAnchoredTurnUpstreamWebSocket("resp_proxy_anchor_unused")
    replay_upstream = _FakeBridgeUpstreamWebSocket("resp_proxy_anchor_recovered")
    upstreams = [first_upstream, replay_upstream]
    connect_calls = 0

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=owner, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_calls
        upstream = upstreams[min(connect_calls, len(upstreams) - 1)]
        connect_calls += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    headers = {
        "session_id": f"proxy-anchor-replay-session-{poison_quarantined}",
        "user-agent": "codex_exec/0.153.4",
    }
    prefix_history = [
        {"role": "user", "content": [{"type": "input_text", "text": "turn 1"}]},
        {"role": "developer", "content": [{"type": "input_text", "text": "<permissions instructions>"}]},
        {"type": "custom_tool_call", "call_id": "call_pref", "name": "shell", "input": "pwd"},
        {"type": "custom_tool_call_output", "call_id": "call_pref", "output": "/workspace"},
    ]
    full_history = [
        *prefix_history,
        {
            "type": "message",
            "role": "assistant",
            "phase": "commentary",
            "status": "completed",
            "content": [{"type": "output_text", "text": "Running check.", "annotations": []}],
        },
        {"type": "custom_tool_call", "call_id": "call_cur", "name": "shell", "input": "ls"},
        {"type": "custom_tool_call_output", "call_id": "call_cur", "output": "README.md"},
        {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
    ]
    service = get_proxy_service_for_app(app_instance)

    async with _client_reporting_committed_stream_failures(app_instance) as client:
        first = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": prefix_history},
            headers=headers,
        )
        assert first.status_code == 200, first.text
        assert await service.drain_persistence_tasks(timeout_seconds=_TEST_SYNC_TIMEOUT_SECONDS)

        async with service._http_bridge_lock:
            live_session = next(iter(service._http_bridge_sessions.values()))
        await _replace_http_bridge_upstream_reader(
            service,
            live_session,
            cast(proxy_module.UpstreamWebSocket, rejecting_upstream),
        )
        if poison_quarantined:
            http_bridge_quarantine_module._quarantine_http_bridge_session(
                service,
                live_session,
                reason=http_bridge_quarantine_module._HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON,
            )

        second = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": full_history},
            headers=headers,
        )

        assert second.status_code == 200, second.text
        assert _completed_response_id_from_sse(second.text) == "resp_proxy_anchor_recovered_1"
        replay_frame = json.loads(replay_upstream.sent_text[0])
        assert "previous_response_id" not in replay_frame
        expected_effective_history = [item for item in full_history if item.get("role") != "developer"]
        assert len(replay_frame["input"]) == len(expected_effective_history)
        if not poison_quarantined:
            trimmed_frame = json.loads(rejecting_upstream.sent_text[0])
            assert trimmed_frame.get("previous_response_id") == "resp_proxy_injected_dead_1"
            assert len(replay_frame["input"]) > len(trimmed_frame["input"])
        assert replay_frame["input"][0] == full_history[0]
        assert replay_frame["input"][-1] == full_history[-1]

        third = await client.post(
            "/backend-api/codex/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": [*full_history, {"role": "user", "content": [{"type": "input_text", "text": "turn 3"}]}],
            },
            headers=headers,
        )
        assert third.status_code == 200, third.text
        for frame_text in replay_upstream.sent_text:
            assert json.loads(frame_text).get("previous_response_id") != "resp_proxy_injected_dead_1"


@pytest.mark.asyncio
async def test_native_codex_client_supplied_dead_anchor_on_poisoned_bridge_still_returns_404(
    async_client,
    app_instance,
    monkeypatch,
) -> None:
    """Preserve #2423: client-supplied dead previous_response_id on a poisoned bridge returns 404."""
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(
        async_client,
        "acc_client_dead_anchor_2423",
        "client-dead-anchor-2423@example.com",
    )
    owner = await _get_account(owner_id)
    first_upstream = _FakeBridgeUpstreamWebSocket("resp_client_anchor_alive")
    rejecting_upstream = _DeniesAnchoredTurnUpstreamWebSocket("resp_client_anchor_unused")
    upstreams = [first_upstream, rejecting_upstream]
    connect_calls = 0

    async def fake_select_account_with_budget(self, deadline, **kwargs):
        del self, deadline, kwargs
        return AccountSelection(account=owner, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, *, force=False, timeout_seconds):
        del self, force, timeout_seconds
        return target

    async def fake_connect_responses_websocket(
        headers,
        access_token,
        account_id_header,
        *,
        base_url=None,
        session=None,
    ):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connect_calls
        upstream = upstreams[min(connect_calls, len(upstreams) - 1)]
        connect_calls += 1
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fake_connect_responses_websocket)

    headers = {
        "session_id": "client-dead-anchor-2423-session",
        "user-agent": "codex_exec/0.153.4",
    }
    service = get_proxy_service_for_app(app_instance)
    async with _client_reporting_committed_stream_failures(app_instance) as client:
        first = await client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": "turn 1"},
            headers=headers,
        )
        assert first.status_code == 200, first.text
        first_id = _completed_response_id_from_sse(first.text)

        async with service._http_bridge_lock:
            live_session = next(iter(service._http_bridge_sessions.values()))
        await _replace_http_bridge_upstream_reader(
            service,
            live_session,
            cast(proxy_module.UpstreamWebSocket, rejecting_upstream),
        )
        http_bridge_quarantine_module._quarantine_http_bridge_session(
            service,
            live_session,
            reason=http_bridge_quarantine_module._HTTP_BRIDGE_QUARANTINE_POISONED_ANCHOR_REASON,
        )

        second = await client.post(
            "/backend-api/codex/responses",
            json={
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "previous_response_id": first_id,
                "input": "delta follow-up",
            },
            headers=headers,
        )

    assert second.status_code == 404, second.text
    assert second.json()["error"]["code"] == "bridge_previous_response_not_found"


@pytest.mark.asyncio
async def test_http_bridge_injected_anchor_grows_the_api_key_reservation_before_dispatch(
    async_client, app_instance, monkeypatch
):
    """A delta turn the bridge anchors itself is reserved like an anchored turn (#2090).

    The API-key reservation is taken from the client's body before the bridge
    runs. Once the bridge injects the durable ``previous_response_id`` the
    upstream input is opaque, so the persisted reservation must reach the
    anchored budget before the frame goes upstream.
    """
    dashboard = _make_dashboard_settings()
    dashboard.api_key_auth_enabled = True
    _install_proxy_settings(monkeypatch, app_settings=_make_app_settings(enabled=True), dashboard_settings=dashboard)
    key_response = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "injected-anchor-budget",
            "limits": [{"limitType": "total_tokens", "limitWindow": "daily", "maxValue": 1_000_000}],
        },
    )
    assert key_response.status_code == 200, key_response.text
    headers = {
        "Authorization": f"Bearer {key_response.json()['key']}",
        "User-Agent": "codex-tui/0.163.0 (Ubuntu 24.4.0; x86_64)",
        "originator": "codex_cli_rs",
        "session_id": "injected-anchor-process",
        "thread-id": "injected-anchor-thread",
    }
    owner_id = await _import_account(async_client, "acc_injected_anchor", "injected-anchor@example.com")
    owner = await _get_account(owner_id)
    reservation_ids: list[str] = []
    reserved_at_dispatch: list[list[int]] = []
    api_keys_service_cls = proxy_module.ApiKeysService
    original_enforce = api_keys_service_cls._enforce_limits_for_request_once

    async def spy_enforce(self, key_id, **kwargs):
        reservation = await original_enforce(self, key_id, **kwargs)
        if reservation is not None:
            reservation_ids.append(reservation.reservation_id)
        return reservation

    class _ReservationRecordingUpstream(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            async with SessionLocal() as db:
                result = await db.execute(
                    select(ApiKeyUsageReservationItem.reserved_delta).where(
                        ApiKeyUsageReservationItem.reservation_id == reservation_ids[-1]
                    )
                )
                reserved_at_dispatch.append(list(result.scalars()))
            await super().send_text(text)

    upstreams: list[_ReservationRecordingUpstream] = []

    async def fresh_account(self, target, *, force=False, timeout_seconds):
        return target

    async def connect(headers, access_token, account_id_header, *, base_url=None, session=None):
        assert account_id_header == owner.chatgpt_account_id
        upstream = _ReservationRecordingUpstream(f"resp_injected_anchor_{len(upstreams)}")
        upstreams.append(upstream)
        return upstream

    monkeypatch.setattr(api_keys_service_cls, "_enforce_limits_for_request_once", spy_enforce)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fresh_account)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    body = {"model": "gpt-5.1", "instructions": "Return exactly OK.", "stream": True}
    first, first_headers = await _collect_sse_events_with_headers(
        async_client,
        "/v1/responses",
        json_body={**body, "input": [{"role": "user", "content": "original question"}]},
        headers=headers,
    )
    response_id = first[-1]["response"]["id"]
    headers["x-codex-turn-state"] = first_headers["x-codex-turn-state"]
    service = get_proxy_service_for_app(app_instance)
    async with service._http_bridge_lock:
        original = next(iter(service._http_bridge_sessions.values()))
    await service._close_http_bridge_session(original)

    follow_up = await _collect_sse_events(
        async_client,
        "/v1/responses",
        json_body={**body, "input": "continue"},
        headers=headers,
    )

    assert follow_up[-1]["type"] == "response.completed"
    assert "previous_response_id" not in json.loads(upstreams[0].sent_text[0])
    assert json.loads(upstreams[-1].sent_text[0])["previous_response_id"] == response_id
    anchored_budget = API_KEY_USAGE_RESERVATION_DEFAULT_INPUT_TOKENS + API_KEY_USAGE_RESERVATION_DEFAULT_OUTPUT_TOKENS
    first_reserved, follow_up_reserved = reserved_at_dispatch
    # The self-contained first turn keeps the budget sized from its body.
    assert len(first_reserved) == 1
    assert first_reserved[0] < anchored_budget
    # The anchored follow-up reaches the anchored budget before dispatch.
    assert follow_up_reserved == [anchored_budget]
