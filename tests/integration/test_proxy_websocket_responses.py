from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import threading
import time
import tomllib
from collections import deque
from collections.abc import Callable, Collection
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from httpx import Headers
from sqlalchemy import select, update
from starlette.testclient import WebSocketDenialResponse
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import connect as websocket_connect
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

import app.modules.proxy.api as proxy_api_module
import app.modules.proxy.service as proxy_module
from app.core import shutdown as shutdown_state
from app.core.auth.refresh import RefreshError
from app.core.clients.proxy_websocket import (
    UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE,
    UpstreamWebSocketTransportError,
    WebsocketsUpstreamWebSocket,
)
from app.core.config.settings_cache import get_settings_cache
from app.core.crypto import TokenEncryptor
from app.core.usage.account_limits import AccountUsageLimitState
from app.core.utils.request_id import get_request_id
from app.core.utils.time import utcnow
from app.db.models import (
    Account,
    AccountStatus,
    ApiKeyLimit,
    ApiKeyUsageReservation,
    LimitType,
    RequestLog,
    StickySessionKind,
    UsageHistory,
)
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.accounts.repository import AccountsRepository
from app.modules.api_keys.pool_share import PoolShare
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import (
    ApiKeyCreateData,
    ApiKeyData,
    ApiKeysService,
    ApiKeyUpdateData,
    ApiKeyUsageReservationData,
    LimitRuleInput,
)
from app.modules.model_sources.selection import ResponsesModelSourceOwnership
from app.modules.proxy import subagent_preference as subagent_preference_module
from app.modules.proxy._service.websocket import mixin as websocket_mixin_module
from app.modules.proxy.affinity import (
    _codex_backend_identity,
    _codex_session_selection_key,
    _response_bound_thread_marker_key,
)
from app.modules.proxy.capability_routing import (
    REQUIRED_CAPABILITY_HEADER,
    _capability_lineage_unavailable_error,
)
from app.modules.proxy.load_balancer import SECURITY_WORK_AUTHORIZED_ACCOUNTS_EXHAUSTED
from app.modules.proxy.sticky_repository import StickySessionsRepository
from app.modules.usage.authorization import OwnerAuthorization, OwnerAuthorizationKind
from app.modules.usage.repository import UsageRepository

pytestmark = pytest.mark.integration

_REAL_WRITE_REQUEST_LOG = proxy_module.ProxyService._write_request_log
_CODEX_CLIENT_CONFIG = Path(__file__).resolve().parents[2] / "docs/examples/codex/config.toml"
_CODEX_DAYBREAK_PROFILE = Path(__file__).resolve().parents[2] / "docs/examples/codex/daybreak-blue.config.toml"


@pytest.fixture(autouse=True)
def _mock_selected_accounts_are_available(monkeypatch):
    # These transport tests select invented accounts without persisting them.
    # Real pause/deletion visibility is exercised with the database and routing
    # cache in test_websocket_paused_account.py and test_cache_invalidation_bus.py.
    monkeypatch.setattr(websocket_mixin_module, "is_account_routing_unavailable", lambda _account_id: False)


@pytest.mark.asyncio
async def test_real_websockets_keepalive_expiry_preserves_liveness_classification() -> None:
    async def accept_without_answering_frames(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            websocket_key = next(
                line.split(b":", 1)[1].strip()
                for line in request.split(b"\r\n")
                if line.lower().startswith(b"sec-websocket-key:")
            )
            accept = base64.b64encode(hashlib.sha1(websocket_key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
            writer.write(
                b"HTTP/1.1 101 Switching Protocols\r\n"
                b"Upgrade: websocket\r\n"
                b"Connection: Upgrade\r\n"
                b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n"
            )
            await writer.drain()
            # Read and discard every frame. In particular, never answer pings,
            # so the production client watchdog must terminate the connection.
            while await reader.read(65536):
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass

    server = await asyncio.start_server(accept_without_answering_frames, "127.0.0.1", 0)
    async with server:
        assert server.sockets
        port = server.sockets[0].getsockname()[1]
        async with websocket_connect(
            f"ws://127.0.0.1:{port}",
            ping_interval=0.05,
            ping_timeout=0.05,
            close_timeout=0.05,
            proxy=None,
        ) as connection:
            upstream = WebsocketsUpstreamWebSocket(connection)
            message = await asyncio.wait_for(upstream.receive(), timeout=1.0)

    # This assertion pins the actual close code/reason emitted by the installed
    # websockets watchdog to the adapter's stable, account-neutral classifier.
    assert message.kind == "error"
    assert message.error_code == UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE


def _assert_previous_response_not_found_error(error: dict[str, object]) -> None:
    assert error["code"] == proxy_module.PREVIOUS_RESPONSE_NOT_FOUND_CODE
    assert error["message"] == proxy_module.PREVIOUS_RESPONSE_NOT_FOUND_MESSAGE
    # The sanitized error must never carry the raw upstream "param" field
    # (upstream sends "param": "previous_response_id"); its absence is what
    # distinguishes the sanitized canonical code from a raw envelope leak.
    assert error.get("param") is None


def _without_installation_metadata(value: Any) -> Any:
    if isinstance(value, list):
        return [_without_installation_metadata(item) for item in value]
    if not isinstance(value, dict):
        return value
    normalized = {key: _without_installation_metadata(item) for key, item in value.items()}
    client_metadata = normalized.get("client_metadata")
    if isinstance(client_metadata, dict):
        metadata = dict(client_metadata)
        metadata.pop("x-codex-installation-id", None)
        if metadata:
            normalized["client_metadata"] = metadata
        else:
            normalized.pop("client_metadata", None)
    return normalized


def _assert_upstream_payloads(sent_text: list[str], expected: list[dict[str, Any]]) -> None:
    actual = [json.loads(message) for message in sent_text]
    assert _without_installation_metadata(actual) == expected


@pytest.fixture(autouse=True)
def _stub_request_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_write_request_log(self, **kwargs):
        del self, kwargs
        return None

    async def authorize_account_fresh(_self: object, _account_id: str) -> OwnerAuthorization:
        return OwnerAuthorization(OwnerAuthorizationKind.ALLOWED, AccountUsageLimitState.DISABLED)

    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)
    monkeypatch.setattr(proxy_module.LoadBalancer, "authorize_account_fresh", authorize_account_fresh)


class _FakeUpstreamMessage:
    def __init__(
        self,
        kind: str,
        *,
        text: str | None = None,
        data: bytes | None = None,
        close_code: int | None = None,
        error: str | None = None,
        error_code: str | None = None,
    ) -> None:
        self.kind = kind
        self.text = text
        self.data = data
        self.close_code = close_code
        self.error = error
        self.error_code = error_code


class _FakeUpstreamWebSocket:
    def __init__(self, messages: list[_FakeUpstreamMessage]) -> None:
        self.sent_text: list[str] = []
        self.sent_text_request_ids: list[str | None] = []
        self.sent_bytes: list[bytes] = []
        self.sent_bytes_request_ids: list[str | None] = []
        self.receive_request_ids: list[str | None] = []
        self.archived_receive_request_ids: list[str | None] = []
        self.archived_receive_texts: list[str] = []
        self.closed = False
        self.closed_event = threading.Event()
        self._messages: asyncio.Queue[_FakeUpstreamMessage] = asyncio.Queue()
        for message in messages:
            self._messages.put_nowait(message)

    async def send_text(self, text: str) -> None:
        self.sent_text_request_ids.append(get_request_id())
        self.sent_text.append(text)

    async def send_bytes(self, data: bytes) -> None:
        self.sent_bytes_request_ids.append(get_request_id())
        self.sent_bytes.append(data)

    async def receive(self) -> _FakeUpstreamMessage:
        self.receive_request_ids.append(get_request_id())
        return await self._messages.get()

    def archive_received(self, message: _FakeUpstreamMessage) -> None:
        self.archived_receive_request_ids.append(get_request_id())
        if message.text is not None:
            self.archived_receive_texts.append(message.text)

    async def close(self) -> None:
        self.closed = True
        self.closed_event.set()


class _SequencedUpstreamWebSocket(_FakeUpstreamWebSocket):
    def __init__(
        self,
        messages: list[_FakeUpstreamMessage],
        *,
        deferred_message_batches: list[list[_FakeUpstreamMessage]] | None = None,
    ) -> None:
        super().__init__(messages)
        self._deferred_message_batches = deque(deferred_message_batches or [])

    async def send_text(self, text: str) -> None:
        await super().send_text(text)
        if not self._deferred_message_batches:
            return
        for message in self._deferred_message_batches.popleft():
            self._messages.put_nowait(message)


class _FailingSendUpstreamWebSocket(_FakeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        await super().send_text(text)
        raise RuntimeError("socket closed during send")


class _DelayedUpstreamWebSocket(_FakeUpstreamWebSocket):
    def __init__(self, messages: list[_FakeUpstreamMessage], *, delays: list[float]) -> None:
        super().__init__(messages)
        self._delays = deque(delays)

    async def receive(self) -> _FakeUpstreamMessage:
        if self._delays:
            await asyncio.sleep(self._delays.popleft())
        return await super().receive()


def _websocket_settings(**overrides):
    values = {
        "prefer_earlier_reset_accounts": False,
        "sticky_threads_enabled": False,
        "openai_cache_affinity_max_age_seconds": 300,
        "routing_strategy": "usage_weighted",
        "proxy_request_budget_seconds": 75.0,
        "stream_idle_timeout_seconds": 300.0,
        "proxy_downstream_websocket_idle_timeout_seconds": 120.0,
        "http_responses_session_bridge_instance_id": "test-instance",
        "sse_keepalive_interval_seconds": 10.0,
        "trace_channels": frozenset(),
        "proxy_account_stream_recovery_reserve": 1,
        "proxy_api_key_fair_share_congestion_threshold_pct": 0,
        "proxy_response_create_limit": 64,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.parametrize("terminal_status", ["failed", "incomplete"])
@pytest.mark.parametrize(("include_usage", "fail_write"), [(True, False), (False, False), (True, True)])
def test_websocket_failed_usage_matches_credit_backfill(
    app_instance, monkeypatch, terminal_status, include_usage, fail_write
):
    response_id = "resp_partial_credit"
    terminal: dict[str, Any] = {"id": response_id, "status": terminal_status}
    if include_usage:
        terminal["usage"] = {"input_tokens": 1_000, "output_tokens": 0, "total_tokens": 1_000}
    upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}}
                    ),
                ),
                _FakeUpstreamMessage(
                    "text", text=json.dumps({"type": f"response.{terminal_status}", "response": terminal})
                ),
            ]
        ],
    )

    async def fake_connect(self, headers, **kwargs):
        return SimpleNamespace(id="acct_partial_credit"), upstream

    async def authorize(_authorization, *, request=None):
        return key

    async def prepare():
        async with SessionLocal() as session:
            session.add(
                Account(
                    id="acct_partial_credit",
                    chatgpt_account_id="acct_partial_credit",
                    email="partial-credit@example.com",
                    plan_type="plus",
                    access_token_encrypted=b"access",
                    refresh_token_encrypted=b"refresh",
                    id_token_encrypted=b"id",
                    last_refresh=proxy_module.utcnow(),
                    status=AccountStatus.ACTIVE,
                )
            )
            await session.commit()
            return await ApiKeysService(ApiKeysRepository(session)).create_key(
                ApiKeyCreateData(
                    name="partial credit",
                    allowed_models=None,
                    limits=[
                        LimitRuleInput(limit_type="credits", limit_window="5h", max_value=1),
                        LimitRuleInput(limit_type="total_tokens", limit_window="5h", max_value=10_000),
                    ],
                )
            )

    async def check_settlement(key_id):
        async with SessionLocal() as session:
            reservation = (
                await session.scalars(select(ApiKeyUsageReservation).where(ApiKeyUsageReservation.api_key_id == key_id))
            ).one()
            limits = (await session.scalars(select(ApiKeyLimit).where(ApiKeyLimit.api_key_id == key_id))).all()
            counters = {limit.limit_type: limit.current_value for limit in limits}
            logs = (await session.scalars(select(RequestLog).where(RequestLog.api_key_id == key_id))).all()
            assert [(log.status, log.input_tokens) for log in logs] == [("error", 1_000 if include_usage else None)]
            assert counters == {LimitType.CREDITS: 10_000_000 if include_usage else 0, LimitType.TOTAL_TOKENS: 0}
            assert reservation.status == ("failed" if include_usage else "released")
            return counters[LimitType.CREDITS]

    async def backfill(key_id):
        async with SessionLocal() as session:
            service = ApiKeysService(ApiKeysRepository(session))
            await service.update_key(key_id, ApiKeyUpdateData(limits=[], limits_set=True))
            await service.update_key(
                key_id,
                ApiKeyUpdateData(
                    limits=[LimitRuleInput(limit_type="credits", limit_window="5h", max_value=1)], limits_set=True
                ),
            )
            return await session.scalar(select(ApiKeyLimit.current_value).where(ApiKeyLimit.api_key_id == key_id))

    attempts = 0
    original_settlement = ApiKeysRepository.settle_usage_reservation

    async def settle_usage(repo, reservation_id, **kwargs):
        nonlocal attempts
        if kwargs["status"] == "failed":
            attempts += 1
            if fail_write and attempts == 1:
                raise RuntimeError("temporary failure before settlement commit")
        await original_settlement(repo, reservation_id, **kwargs)

    monkeypatch.setattr(ApiKeysRepository, "settle_usage_reservation", settle_usage)
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", _REAL_WRITE_REQUEST_LOG)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", authorize)
    with TestClient(app_instance) as client:
        assert client.portal is not None
        key = client.portal.call(prepare)
        with client.websocket_connect(
            "/backend-api/codex/responses", headers={"Authorization": f"Bearer {key.key}"}
        ) as websocket:
            websocket.send_json(
                {"type": "response.create", "model": "gpt-5.6-sol", "instructions": "", "input": "hi", "stream": True}
            )
            assert websocket.receive_json()["type"] == "response.created"
            assert websocket.receive_json()["type"] == f"response.{terminal_status}"

    async def verify():
        live_credits = await check_settlement(key.id)
        assert await backfill(key.id) == live_credits

    asyncio.run(verify())
    assert attempts == (1 + int(fail_write) if include_usage else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("age", ["fresh", "stale-heartbeat", "hard-ceiling"])
async def test_reported_usage_retry_charges_once_after_reclaim(async_client, monkeypatch, age):
    reclaim = age != "fresh"
    async with SessionLocal() as session:
        service = ApiKeysService(ApiKeysRepository(session))
        key = await service.create_key(
            ApiKeyCreateData(
                name="aged credit reservation",
                allowed_models=None,
                limits=[LimitRuleInput(limit_type="credits", limit_window="5h", max_value=1)],
            )
        )
        reservation = await service.enforce_limits_for_request(key.id, request_model="gpt-5.6-sol")
        assert reservation is not None
        reservation_id = reservation.reservation_id
        now = proxy_module.utcnow()
        if reclaim:
            await session.execute(
                update(ApiKeyUsageReservation)
                .where(ApiKeyUsageReservation.id == reservation_id)
                .values(
                    created_at=now - timedelta(hours=25 if age == "hard-ceiling" else 8),
                    updated_at=now - timedelta(hours=7 if age == "stale-heartbeat" else 0),
                )
            )
            await session.commit()

    attempts = 0
    original_fail = ApiKeysService.fail_usage_reservation

    async def fail(service, res_id, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            async with SessionLocal() as session:
                reclaimed = await ApiKeysRepository(session).release_stale_usage_reservations(
                    cutoff=now - timedelta(hours=6), max_age_cutoff=now - timedelta(hours=24)
                )
                assert reclaimed == int(reclaim)
            raise RuntimeError("temporary settlement failure")
        return await original_fail(service, res_id, **kwargs)

    monkeypatch.setattr(ApiKeysService, "fail_usage_reservation", fail)
    proxy = get_proxy_service_for_app(async_client._transport.app)
    settlement = proxy_module._StreamSettlement(
        status="error", model="gpt-5.6-sol", input_tokens=1_000, output_tokens=0
    )
    for _ in range(2):
        settled = await proxy._settle_stream_api_key_usage(
            key, reservation, settlement, "aged-credit-reservation", wait_for_settlement=True
        )
        assert settled
    assert attempts == 3
    async with SessionLocal() as session:
        stored = await session.get(ApiKeyUsageReservation, reservation_id)
        assert stored is not None
        assert stored.status == "failed"
        current = await session.scalar(select(ApiKeyLimit.current_value).where(ApiKeyLimit.api_key_id == key.id))
        assert current == 10_000_000


def test_responses_websocket_route_drain_preserves_terminal_ownership_and_rejects_late_admission(
    app_instance,
    monkeypatch,
):
    """Preserve settlement ownership while denying late upgrades with retryable errors."""
    terminal_release = threading.Event()
    terminal_waiting = threading.Event()
    settlement_started = threading.Event()
    settlement_release = threading.Event()
    cleanup_timer = threading.Timer(
        5.0,
        lambda: (terminal_release.set(), settlement_release.set()),
    )
    cleanup_timer.daemon = True

    class _ControlledUpstreamWebSocket:
        def __init__(self) -> None:
            self.request_sent = asyncio.Event()
            self.receive_count = 0
            self.sent_text: list[str] = []
            self.closed = False

        async def send_text(self, text: str) -> None:
            self.sent_text.append(text)
            self.request_sent.set()

        async def send_bytes(self, _data: bytes) -> None:
            return None

        async def receive(self) -> _FakeUpstreamMessage:
            await self.request_sent.wait()
            self.receive_count += 1
            if self.receive_count == 1:
                return _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {
                                "id": "resp_route_drain",
                                "status": "in_progress",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            if self.receive_count == 2:
                terminal_waiting.set()
                await asyncio.to_thread(terminal_release.wait)
                return _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_route_drain",
                                "status": "completed",
                                "usage": {
                                    "input_tokens": 3,
                                    "output_tokens": 2,
                                    "total_tokens": 5,
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def close(self) -> None:
            self.closed = True

    upstream = _ControlledUpstreamWebSocket()
    api_key: ApiKeyData | None = None
    reservation: ApiKeyUsageReservationData | None = None

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings(
                proxy_downstream_websocket_idle_timeout_seconds=0.2,
            )

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(
        _authorization: str | None,
        *,
        request: object | None = None,
    ):
        del request
        assert api_key is not None
        return api_key

    async def fake_connect_proxy_websocket(self, headers, **kwargs):
        del self, headers, kwargs
        return SimpleNamespace(id="acct_route_drain"), upstream

    async def fake_refresh_api_key(self, current_api_key):
        del self
        assert api_key is not None
        assert current_api_key is api_key
        return api_key

    async def fake_reserve_api_key(self, current_api_key, **kwargs):
        del self, kwargs
        assert api_key is not None
        assert reservation is not None
        assert current_api_key is api_key
        return reservation

    original_finalize_usage_reservation = ApiKeysService.finalize_usage_reservation

    async def gated_finalize_usage_reservation(
        self: ApiKeysService,
        reservation_id: str,
        *,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cached_input_tokens: int = 0,
        service_tier: str | None = None,
        cost_microdollars: int | None = None,
        cache_write_input_tokens: int = 0,
    ) -> None:
        settlement_started.set()
        await asyncio.to_thread(settlement_release.wait)
        await original_finalize_usage_reservation(
            self,
            reservation_id,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached_input_tokens,
            service_tier=service_tier,
            cost_microdollars=cost_microdollars,
            cache_write_input_tokens=cache_write_input_tokens,
        )

    async def prepare_persistence_rows() -> tuple[ApiKeyData, ApiKeyUsageReservationData]:
        async with SessionLocal() as session:
            session.add(
                Account(
                    id="acct_route_drain",
                    chatgpt_account_id="acct_route_drain",
                    email="route-drain@example.com",
                    plan_type="plus",
                    access_token_encrypted=b"access",
                    refresh_token_encrypted=b"refresh",
                    id_token_encrypted=b"id",
                    last_refresh=proxy_module.utcnow(),
                    status=AccountStatus.ACTIVE,
                )
            )
            await session.commit()

        async with SessionLocal() as session:
            service = ApiKeysService(ApiKeysRepository(session))
            created_key = await service.create_key(
                ApiKeyCreateData(
                    name="route drain",
                    allowed_models=None,
                    # Limit-free keys skip the reservation ledger entirely, and
                    # this test asserts drain-time settlement ownership of a
                    # real reservation, so give the key an applicable limit.
                    limits=[
                        LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000),
                    ],
                )
            )
            usage_reservation = await service.enforce_limits_for_request(
                created_key.id,
                request_model="gpt-5.6-sol",
            )
            assert usage_reservation is not None
        return created_key, usage_reservation

    async def read_persisted_results(
        reservation_id: str,
    ) -> tuple[RequestLog | None, ApiKeyUsageReservation | None]:
        async with SessionLocal() as session:
            request_log = await session.scalar(select(RequestLog).where(RequestLog.request_id == "resp_route_drain"))
            reservation_row = await session.get(ApiKeyUsageReservation, reservation_id)
            return request_log, reservation_row

    async def fake_record_success(_self, _account):
        return None

    def no_api_key_heartbeat(self, request_state, **kwargs):
        del self, request_state, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module,
        "get_settings",
        lambda: _websocket_settings(
            proxy_downstream_websocket_idle_timeout_seconds=0.2,
        ),
    )
    monkeypatch.setattr(proxy_module, "_DOWNSTREAM_WEBSOCKET_RECEIVE_POLL_SECONDS", 0.01)
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_refresh_websocket_api_key_policy", fake_refresh_api_key)
    monkeypatch.setattr(proxy_module.ProxyService, "_reserve_websocket_api_key_usage", fake_reserve_api_key)
    monkeypatch.setattr(ApiKeysService, "finalize_usage_reservation", gated_finalize_usage_reservation)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", _REAL_WRITE_REQUEST_LOG)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_start_request_state_api_key_reservation_heartbeat",
        no_api_key_heartbeat,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_cancel_request_state_api_key_reservation_heartbeat",
        no_api_key_heartbeat,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "record_success", fake_record_success)

    cleanup_timer.start()
    shutdown_state.reset()
    try:
        with TestClient(app_instance) as client:
            assert client.portal is not None
            api_key, reservation = client.portal.call(prepare_persistence_rows)
            with client.websocket_connect("/backend-api/codex/responses") as websocket:
                assert shutdown_state.get_in_flight() == 1
                websocket.send_text(
                    json.dumps(
                        {
                            "type": "response.create",
                            "model": "gpt-5.6-sol",
                            "input": "finish during drain",
                            "stream": True,
                        }
                    )
                )
                created = json.loads(websocket.receive_text())
                assert created["type"] == "response.created"
                assert terminal_waiting.wait(timeout=1)

                shutdown_state.set_draining(True)
                assert shutdown_state.get_in_flight() == 1
                terminal_release.set()
                assert settlement_started.wait(timeout=1)

                with pytest.raises(WebSocketDenialResponse) as late_denial:
                    with client.websocket_connect("/backend-api/codex/responses"):
                        pytest.fail("late websocket admission unexpectedly succeeded")
                # The upgrade is denied with a retryable 503, not a pre-handshake
                # close that ASGI servers would surface as an opaque 403.
                assert late_denial.value.status_code == 503
                assert late_denial.value.headers["retry-after"] == "5"
                assert late_denial.value.json()["error"]["code"] == "proxy_unavailable"
                assert shutdown_state.get_in_flight() == 1

                settlement_release.set()
                completed = json.loads(websocket.receive_text())
                assert completed["type"] == "response.completed"

                with pytest.raises(WebSocketDisconnect) as drained_disconnect:
                    websocket.receive_text()
                assert drained_disconnect.value.code == 1012
        assert shutdown_state.get_in_flight() == 0
        assert reservation is not None
        persisted_log, persisted_reservation = asyncio.run(read_persisted_results(reservation.reservation_id))
    finally:
        terminal_release.set()
        settlement_release.set()
        cleanup_timer.cancel()
        shutdown_state.reset()

    assert upstream.closed is True
    assert api_key is not None
    assert persisted_reservation is not None
    assert persisted_reservation.api_key_id == api_key.id
    assert persisted_reservation.status == "finalized"
    assert persisted_reservation.input_tokens == 3
    assert persisted_reservation.output_tokens == 2
    assert persisted_log is not None
    assert persisted_log.account_id == "acct_route_drain"
    assert persisted_log.api_key_id == api_key.id
    assert persisted_log.status == "success"
    assert persisted_log.transport == "websocket"
    assert persisted_log.input_tokens == 3
    assert persisted_log.output_tokens == 2


def test_responses_websocket_route_drain_interrupts_blocked_idle_receive(
    app_instance,
    monkeypatch,
):
    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings(
                proxy_downstream_websocket_idle_timeout_seconds=0.05,
            )

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(
        _authorization: str | None,
        *,
        request: object | None = None,
    ):
        del request
        return None

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module,
        "get_settings",
        lambda: _websocket_settings(
            proxy_downstream_websocket_idle_timeout_seconds=0.05,
        ),
    )
    monkeypatch.setattr(proxy_module, "_DOWNSTREAM_WEBSOCKET_RECEIVE_POLL_SECONDS", 0.01)

    shutdown_state.reset()
    try:
        with TestClient(app_instance) as client:
            with client.websocket_connect("/backend-api/codex/responses") as websocket:
                assert shutdown_state.get_in_flight() == 1
                shutdown_state.set_draining(True)
                with pytest.raises(WebSocketDisconnect) as disconnect:
                    websocket.receive_text()
                assert disconnect.value.code == 1012
        assert shutdown_state.get_in_flight() == 0
    finally:
        shutdown_state.reset()


def _capability_test_api_key(key_id: str) -> ApiKeyData:
    return ApiKeyData(
        id=key_id,
        name="Capability routing test",
        key_prefix="sk-capability",
        allowed_models=None,
        enforced_model=None,
        enforced_reasoning_effort=None,
        enforced_service_tier=None,
        expires_at=None,
        is_active=True,
        created_at=datetime(2026, 7, 29, tzinfo=timezone.utc),
        last_used_at=None,
    )


def test_responses_websocket_route_rejects_disallowed_reasoning_before_upstream(app_instance, monkeypatch):
    async def create_key():
        async with SessionLocal() as session:
            service = ApiKeysService(ApiKeysRepository(session))
            created = await service.create_key(
                ApiKeyCreateData(
                    name="websocket-reasoning-policy",
                    allowed_models=None,
                    allowed_reasoning_efforts=["low"],
                )
            )
            return created.key, await service.get_key_by_id(created.id)

    with TestClient(app_instance) as client:
        assert client.portal is not None
        key, api_key = client.portal.call(create_key)

        async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
            del request
            return api_key

        monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)

        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": f"Bearer {key}"},
        ) as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "model-alpha",
                        "input": "hi",
                        "reasoning": {"effort": "max"},
                    }
                )
            )
            event = json.loads(websocket.receive_text())

    assert event["type"] == "error"
    assert event["status"] == 403
    assert event["error"]["code"] == "reasoning_effort_not_allowed"


def _websocket_response_batch(
    response_id: str,
    *,
    completed: bool = True,
) -> list[_FakeUpstreamMessage]:
    messages = [
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.created",
                    "response": {"id": response_id, "status": "in_progress"},
                },
                separators=(",", ":"),
            ),
        )
    ]
    if completed:
        messages.append(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {"id": response_id, "status": "completed"},
                    },
                    separators=(",", ":"),
                ),
            )
        )
    return messages


def _websocket_response_create(text: str) -> dict[str, object]:
    return {
        "type": "response.create",
        "model": "gpt-5.4",
        "input": text,
        "stream": True,
    }


@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
def test_websocket_pinned_owner_preserves_pool_usage_exhaustion(app_instance, monkeypatch, path):
    owner = "acct_ws_quota_owner"
    reset_at = int(time.time()) + 3600

    async def seed_owner():
        await _seed_subagent_ws_accounts(owner)
        async with SessionLocal() as session:
            await session.execute(
                update(Account)
                .where(Account.id == owner)
                .values(status=AccountStatus.QUOTA_EXCEEDED, reset_at=reset_at)
            )
            await UsageRepository(session).add_entry(
                owner, 100.0, window="primary", window_minutes=300, reset_at=reset_at
            )

    asyncio.run(seed_owner())
    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        service = get_proxy_service_for_app(app_instance)
        service._remember_websocket_previous_response_owner(
            previous_response_id="resp_ws_quota", api_key_id=None, account_id=owner
        )
        connect = AsyncMock(side_effect=AssertionError("exhausted owner must not dispatch"))
        monkeypatch.setattr(service, "_open_upstream_websocket_with_budget", connect)
        with client.websocket_connect("ws://localhost" + path) as websocket:
            websocket.send_json({**_websocket_response_create("continue"), "previous_response_id": "resp_ws_quota"})
            event = websocket.receive_json()

    connect.assert_not_awaited()
    assert event["type"] == "error"
    assert event["status"] == 429, event
    assert event["error"]["type"] == event["error"]["code"] == "usage_limit_reached"
    assert event["error"]["resets_at"] == reset_at


@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
def test_reused_websocket_pinned_owner_preserves_pool_usage_exhaustion(app_instance, monkeypatch, path):
    owner = "acct_ws_reuse_quota"
    reset_at = int(time.time()) + 3600

    async def exhaust_owner():
        async with SessionLocal() as session:
            await session.execute(
                update(Account)
                .where(Account.id == owner)
                .values(status=AccountStatus.QUOTA_EXCEEDED, reset_at=reset_at)
            )
            await UsageRepository(session).add_entry(
                owner, 100.0, window="secondary", window_minutes=10_080, reset_at=reset_at
            )

    asyncio.run(_seed_subagent_ws_accounts(owner))
    upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _websocket_response_batch("resp_ws_before_quota"),
            _websocket_response_batch("unexpected"),
        ],
    )
    cache = SimpleNamespace(get=AsyncMock(return_value=_websocket_settings(routing_strategy="weekly_first")))
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: cache)
    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        service = get_proxy_service_for_app(app_instance)
        connect = AsyncMock(return_value=(SimpleNamespace(id=owner, security_work_authorized=False), upstream))
        monkeypatch.setattr(service, "_connect_proxy_websocket", connect)
        with client.websocket_connect("ws://localhost" + path) as websocket:
            websocket.send_json(_websocket_response_create("first"))
            assert websocket.receive_json()["type"] == "response.created"
            assert websocket.receive_json()["type"] == "response.completed"
            asyncio.run(exhaust_owner())
            websocket.send_json(
                {**_websocket_response_create("continue"), "previous_response_id": "resp_ws_before_quota"}
            )
            event = websocket.receive_json()

    connect.assert_awaited_once()
    assert len(upstream.sent_text) == 1
    assert event["type"] == "response.failed", event
    error = event["response"]["error"]
    assert error["code"] == error["type"] == "usage_limit_reached", error
    assert error["resets_at"] == reset_at


def test_backend_responses_websocket_preserves_recorded_previous_response_account_owner(
    app_instance,
    monkeypatch,
):
    model = "external-ws-recorded-owner"
    previous_response_id = "resp_c5ca4bbf04a26678c9ec342f00fe90fe69f3940780f7556092"
    account = SimpleNamespace(id="acct_ws_recorded_previous_owner", security_work_authorized=False)
    upstream = _FakeUpstreamWebSocket(_websocket_response_batch("resp_ws_recorded_owner_completed"))
    owner_lookups: list[str] = []

    async def recorded_owner(
        self,
        *,
        previous_response_id,
        api_key,
        session_id=None,
        surface,
        request_state=None,
        **kwargs,
    ):
        del self, api_key, session_id, surface, request_state, kwargs
        owner_lookups.append(previous_response_id)
        return account.id

    async def fail_if_source_guard_runs(*args, **kwargs):
        del args, kwargs
        pytest.fail("recorded subscription ownership must bypass the model-source WebSocket fallback")

    async def select_recorded_owner(self, *args, request_state, preferred_account_id=None, **kwargs):
        del self, args, kwargs
        assert request_state.previous_response_owner_account_id == account.id
        assert preferred_account_id == account.id
        return account

    async def open_recorded_owner(self, selected_account, headers, **kwargs):
        del self, headers, kwargs
        assert selected_account.id == account.id
        return selected_account, upstream

    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        recorded_owner,
    )
    monkeypatch.setattr(
        websocket_mixin_module,
        "resolve_responses_model_source_ownership",
        fail_if_source_guard_runs,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        select_recorded_owner,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        open_recorded_owner,
    )

    response_create = _websocket_response_create("continue the recorded subscription turn")
    response_create.update({"model": model, "previous_response_id": previous_response_id})

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        with client.websocket_connect("ws://localhost/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(response_create))
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["type"] == "response.created"
    assert completed["type"] == "response.completed"
    assert owner_lookups
    assert json.loads(upstream.sent_text[0])["previous_response_id"] == previous_response_id
    assert not any("model_source_requires_http_transport" in event for event in upstream.sent_text)


@pytest.mark.parametrize(
    ("owner_status", "expected_status", "expected_code", "expected_type"),
    [
        (AccountStatus.ACTIVE, 429, "account_usage_limit_reached", "rate_limit_error"),
        (AccountStatus.PAUSED, 502, "previous_response_owner_unavailable", "server_error"),
    ],
)
def test_backend_responses_websocket_required_owner_connect_denial(
    app_instance, monkeypatch, owner_status, expected_status, expected_code, expected_type
):
    owner_id = "acct_ws_required_owner"
    response_id = "resp_ws_required_owner"

    async def seed_accounts() -> None:
        async with SessionLocal() as session:
            for account_id, status in [(owner_id, owner_status), ("acct_ws_healthy_sibling", AccountStatus.ACTIVE)]:
                session.add(
                    Account(
                        id=account_id,
                        email=f"{account_id}@example.test",
                        plan_type="plus",
                        access_token_encrypted=b"test",
                        refresh_token_encrypted=b"test",
                        id_token_encrypted=b"test",
                        last_refresh=utcnow(),
                        status=status,
                        usage_limit_enabled=account_id == owner_id,
                        usage_limit_percent=10.0 if account_id == owner_id else None,
                    )
                )
            session.add_all(
                [
                    UsageHistory(
                        account_id=owner_id,
                        window=window,
                        used_percent=10.0,
                        window_minutes=minutes,
                        recorded_at=utcnow(),
                    )
                    for window, minutes in [("primary", 300), ("secondary", 10080)]
                ]
            )
            await session.commit()

    async def recorded_owner(self, *, previous_response_id, **_kwargs):
        assert previous_response_id == response_id
        return owner_id

    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", recorded_owner)
    open_upstream = AsyncMock(side_effect=AssertionError("a required-owner denial must not open an upstream"))
    monkeypatch.setattr(proxy_module.ProxyService, "_try_open_websocket_connect_attempt", open_upstream)
    request = _websocket_response_create("continue the previous response")
    request["previous_response_id"] = response_id

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        assert client.portal is not None
        client.portal.call(seed_accounts)
        with client.websocket_connect("ws://localhost/backend-api/codex/responses") as websocket:
            websocket.send_json(request)
            event = websocket.receive_json()

    assert event["type"] == "error"
    assert event["status"] == expected_status
    assert event["error"]["code"] == expected_code
    assert event["error"]["type"] == expected_type
    open_upstream.assert_not_awaited()


def test_backend_responses_websocket_owner_bound_model_not_found_surfaces_original_404(app_instance, monkeypatch):
    """A continuation owner cannot be excluded and replaced after its own rejection."""
    account = SimpleNamespace(id="acct_ws_model_not_found_owner", security_work_authorized=False)
    selection_calls: list[str | None] = []

    async def recorded_owner(self, **kwargs):
        del self, kwargs
        return account.id

    async def select_owner(self, *args, preferred_account_id=None, **kwargs):
        del self, args, kwargs
        selection_calls.append(preferred_account_id)
        if len(selection_calls) > 1:
            pytest.fail("owner-bound model rejection must not select a replacement account")
        return account

    async def reject_owner(self, selected_account, headers, **kwargs):
        del self, headers, kwargs
        assert selected_account.id == account.id
        raise proxy_module.ProxyResponseError(
            404,
            proxy_module.openai_error(
                "model_not_found",
                "The model `gpt-5.5` does not exist or you do not have access to it.",
                error_type="invalid_request_error",
            ),
            failure_phase="connect",
        )

    async def classify_connect_error(self, selected_account, exc):
        del self, selected_account, exc
        return {"failure_class": "retryable_transient"}

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", recorded_owner)
    monkeypatch.setattr(proxy_module.ProxyService, "_select_websocket_connect_account", select_owner)
    monkeypatch.setattr(proxy_module.ProxyService, "_try_open_websocket_connect_attempt", reject_owner)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_websocket_connect_error", classify_connect_error)

    response_create = _websocket_response_create("continue the owner-bound turn")
    response_create.update({"model": "gpt-5.5", "previous_response_id": "resp_ws_model_not_found_owner"})

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(response_create))
            event = json.loads(websocket.receive_text())

    assert selection_calls == [account.id]
    assert event["type"] == "error"
    assert event["status"] == 404
    assert event["error"]["code"] == "model_not_found"


def test_backend_responses_websocket_canonical_source_previous_response_requires_http(
    app_instance,
    monkeypatch,
):
    model = "external-ws-canonical-source-owner"
    previous_response_id = "resp_d6db5cc015b37789dafd453f11af01af70a4051891a8667103"
    owner_lookups: list[str] = []
    source_checks: list[str | None] = []

    async def no_subscription_owner(
        self,
        *,
        previous_response_id,
        api_key,
        session_id=None,
        surface,
        request_state=None,
        **kwargs,
    ):
        del self, api_key, session_id, surface, request_state, kwargs
        owner_lookups.append(previous_response_id)
        return None

    async def configured_source(source_model, api_key, *, raw_model=None):
        del api_key, raw_model
        source_checks.append(source_model)
        return (
            ResponsesModelSourceOwnership.SOURCE_OWNED
            if source_model == model
            else ResponsesModelSourceOwnership.NOT_SOURCE_OWNED
        )

    async def fail_before_subscription_selection(*args, **kwargs):
        del args, kwargs
        pytest.fail("canonical source-owned continuation must not select a subscription account")

    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        no_subscription_owner,
    )
    monkeypatch.setattr(
        websocket_mixin_module,
        "resolve_responses_model_source_ownership",
        configured_source,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fail_before_subscription_selection,
    )

    response_create = _websocket_response_create("continue the canonical source turn")
    response_create.update({"model": model, "previous_response_id": previous_response_id})

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        with client.websocket_connect("ws://localhost/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(response_create))
            event = json.loads(websocket.receive_text())

    assert event["type"] == "error"
    assert event["status"] == 503
    assert event["error"]["code"] == "model_source_requires_http_transport"


def test_websocket_pool_share_source_priced_model_reaches_http_transport_refusal(
    app_instance,
    monkeypatch,
):
    model = "source-only-priced-ws-model"
    fake_source = SimpleNamespace(
        id="src-ws-priced",
        models=[
            SimpleNamespace(
                model=model,
                is_enabled=True,
                input_per_1m=2.0,
                cached_input_per_1m=1.0,
                output_per_1m=10.0,
                audio_per_minute=None,
            )
        ],
    )

    async def seed_key_and_account() -> ApiKeyData:
        async with SessionLocal() as session:
            session.add(
                Account(
                    id="acct-ws-pool-source",
                    email="ws-pool-source@example.com",
                    plan_type="plus",
                    access_token_encrypted=b"enc-access",
                    refresh_token_encrypted=b"enc-refresh",
                    id_token_encrypted=b"enc-id",
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                )
            )
            await session.commit()
            return await ApiKeysService(ApiKeysRepository(session)).create_key(
                ApiKeyCreateData(
                    name="ws-pool-source-key",
                    allowed_models=None,
                    limits=[
                        LimitRuleInput(
                            limit_type="cost_usd",
                            limit_window="7d",
                            max_value=1_000_000,
                            pool_share=PoolShare(percent=100, capacity_by_plan={"plus": 1_000_000}),
                        )
                    ],
                )
            )

    api_key = asyncio.run(seed_key_and_account())

    async def allow_firewall(_request):
        return None

    async def allow_proxy_api_key(_authorization, **_kwargs):
        return api_key

    async def fake_select_source(requested_model, _api_key, *, raw_model=None, require_streaming=False):
        del raw_model, require_streaming
        return (fake_source, model) if requested_model == model else None

    async def fake_ownership(requested_model, _api_key, *, raw_model=None):
        del raw_model
        return (
            ResponsesModelSourceOwnership.SOURCE_OWNED
            if requested_model == model
            else ResponsesModelSourceOwnership.NOT_SOURCE_OWNED
        )

    async def fail_before_subscription_selection(*args, **kwargs):
        del args, kwargs
        pytest.fail("source-owned websocket request must not select a subscription account")

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(websocket_mixin_module, "select_responses_model_source", fake_select_source)
    monkeypatch.setattr(websocket_mixin_module, "resolve_responses_model_source_ownership", fake_ownership)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fail_before_subscription_selection,
    )

    response_create = _websocket_response_create("hello from pooled key")
    response_create["model"] = model

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        with client.websocket_connect("ws://localhost/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(response_create))
            event = json.loads(websocket.receive_text())

    assert event["type"] == "error"
    assert event["status"] == 503
    assert event["error"]["code"] == "model_source_requires_http_transport"


def test_websocket_pool_share_subscription_continuation_ignores_unpriced_assigned_source(
    app_instance,
    monkeypatch,
):
    model = "gpt-5.4"
    account = SimpleNamespace(id="acct-ws-pool-owner", security_work_authorized=False)
    selection_calls: list[str | None] = []
    source_lookups: list[str] = []

    async def seed_key_and_account() -> ApiKeyData:
        async with SessionLocal() as session:
            session.add(
                Account(
                    id=account.id,
                    email="ws-pool-owner@example.com",
                    plan_type="plus",
                    access_token_encrypted=b"enc-access",
                    refresh_token_encrypted=b"enc-refresh",
                    id_token_encrypted=b"enc-id",
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                )
            )
            await session.commit()
            return await ApiKeysService(ApiKeysRepository(session)).create_key(
                ApiKeyCreateData(
                    name="ws-pool-owner-key",
                    allowed_models=None,
                    limits=[
                        LimitRuleInput(
                            limit_type="cost_usd",
                            limit_window="7d",
                            max_value=1_000_000,
                            pool_share=PoolShare(percent=100, capacity_by_plan={"plus": 1_000_000}),
                        )
                    ],
                )
            )

    api_key = asyncio.run(seed_key_and_account())
    unpriced_source = SimpleNamespace(
        id="src-ws-unpriced",
        models=[
            SimpleNamespace(
                model=model,
                is_enabled=True,
                input_per_1m=None,
                cached_input_per_1m=None,
                output_per_1m=None,
                audio_per_minute=None,
            )
        ],
    )

    async def allow_firewall(_request):
        return None

    async def allow_proxy_api_key(_authorization, **_kwargs):
        return api_key

    async def recorded_owner(self, **kwargs):
        del self, kwargs
        return account.id

    async def fake_select_source(requested_model, _api_key, *, raw_model=None, require_streaming=False):
        del raw_model, require_streaming
        source_lookups.append(requested_model)
        return (unpriced_source, model) if requested_model == model else None

    async def select_owner(self, *args, preferred_account_id=None, **kwargs):
        del self, args, kwargs
        selection_calls.append(preferred_account_id)
        return account

    async def reject_owner(self, selected_account, headers, **kwargs):
        del self, headers, kwargs
        assert selected_account.id == account.id
        raise proxy_module.ProxyResponseError(
            404,
            proxy_module.openai_error(
                "model_not_found",
                "reached subscription owner",
                error_type="invalid_request_error",
            ),
            failure_phase="connect",
        )

    async def classify_connect_error(self, selected_account, exc):
        del self, selected_account, exc
        return {"failure_class": "retryable_transient"}

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", recorded_owner)
    monkeypatch.setattr(websocket_mixin_module, "select_responses_model_source", fake_select_source)
    monkeypatch.setattr(proxy_module.ProxyService, "_select_websocket_connect_account", select_owner)
    monkeypatch.setattr(proxy_module.ProxyService, "_try_open_websocket_connect_attempt", reject_owner)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_websocket_connect_error", classify_connect_error)

    response_create = _websocket_response_create("continue subscription turn")
    response_create.update({"model": model, "previous_response_id": "resp_ws_owner_global_model"})

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        with client.websocket_connect("ws://localhost/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(response_create))
            event = json.loads(websocket.receive_text())

    assert event["type"] == "error"
    assert event["status"] == 404
    assert selection_calls == [account.id]
    assert source_lookups == []


def test_websocket_pool_share_subscription_continuation_rejects_uncataloged_source_priced_model(
    app_instance,
    monkeypatch,
):
    model = "source-only-priced-ws-sub-model"
    account = SimpleNamespace(id="acct-ws-pool-sub-uncataloged", security_work_authorized=False)

    async def seed_key_and_account() -> ApiKeyData:
        async with SessionLocal() as session:
            session.add(
                Account(
                    id=account.id,
                    email="ws-pool-sub-uncataloged@example.com",
                    plan_type="plus",
                    access_token_encrypted=b"enc-access",
                    refresh_token_encrypted=b"enc-refresh",
                    id_token_encrypted=b"enc-id",
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                )
            )
            await session.commit()
            return await ApiKeysService(ApiKeysRepository(session)).create_key(
                ApiKeyCreateData(
                    name="ws-pool-sub-uncataloged-key",
                    allowed_models=None,
                    limits=[
                        LimitRuleInput(
                            limit_type="cost_usd",
                            limit_window="7d",
                            max_value=1_000_000,
                            pool_share=PoolShare(percent=100, capacity_by_plan={"plus": 1_000_000}),
                        )
                    ],
                )
            )

    api_key = asyncio.run(seed_key_and_account())
    priced_source = SimpleNamespace(
        id="src-ws-priced-sub-fallback",
        models=[
            SimpleNamespace(
                model=model,
                is_enabled=True,
                input_per_1m=2.0,
                cached_input_per_1m=1.0,
                output_per_1m=10.0,
                audio_per_minute=None,
            )
        ],
    )

    async def allow_firewall(_request):
        return None

    async def allow_proxy_api_key(_authorization, **_kwargs):
        return api_key

    async def recorded_owner(self, **kwargs):
        del self, kwargs
        return account.id

    async def fake_select_source(requested_model, _api_key, *, raw_model=None, require_streaming=False):
        del raw_model, require_streaming
        return (priced_source, model) if requested_model == model else None

    async def fail_before_subscription_selection(*args, **kwargs):
        del args, kwargs
        pytest.fail("uncataloged source-priced pooled request must not dispatch to a subscription account")

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", recorded_owner)
    monkeypatch.setattr(websocket_mixin_module, "select_responses_model_source", fake_select_source)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fail_before_subscription_selection,
    )

    response_create = _websocket_response_create("continue uncataloged source turn")
    response_create.update({"model": model, "previous_response_id": "resp_ws_owner_uncataloged_source"})

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        with client.websocket_connect("ws://localhost/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(response_create))
            event = json.loads(websocket.receive_text())

    assert event["type"] == "error"
    assert event["status"] == 429
    assert event["error"]["code"] == "rate_limit_exceeded"
    assert "Pool share requires a priced model" in event["error"]["message"]

    async def reservation_statuses() -> list[str]:
        async with SessionLocal() as session:
            rows = (await session.execute(select(ApiKeyUsageReservation))).scalars().all()
            return [row.status for row in rows]

    assert asyncio.run(reservation_statuses()) == ["released"]


def test_websocket_pool_share_reused_subscription_socket_rejects_uncataloged_source_priced_model(
    app_instance,
    monkeypatch,
):
    model = "source-only-priced-ws-reused-model"
    account = SimpleNamespace(
        id="acct-ws-pool-reused-veto",
        email="ws-pool-reused-veto@example.com",
        plan_type="plus",
        status=AccountStatus.ACTIVE,
        security_work_authorized=False,
    )
    fake_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _ws_event({"type": "response.created", "response": {"id": "resp_reused_t1", "status": "in_progress"}}),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_reused_t1",
                            "status": "completed",
                            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                        },
                    }
                ),
            ],
            [
                _ws_event({"type": "response.created", "response": {"id": "resp_reused_t3", "status": "in_progress"}}),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_reused_t3",
                            "status": "completed",
                            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                        },
                    }
                ),
            ],
        ],
    )

    async def seed_key_and_account() -> ApiKeyData:
        async with SessionLocal() as session:
            session.add(
                Account(
                    id=account.id,
                    email=account.email,
                    plan_type="plus",
                    access_token_encrypted=b"enc-access",
                    refresh_token_encrypted=b"enc-refresh",
                    id_token_encrypted=b"enc-id",
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                )
            )
            await session.commit()
            return await ApiKeysService(ApiKeysRepository(session)).create_key(
                ApiKeyCreateData(
                    name="ws-pool-reused-veto-key",
                    allowed_models=None,
                    limits=[
                        LimitRuleInput(
                            limit_type="cost_usd",
                            limit_window="7d",
                            max_value=1_000_000,
                            pool_share=PoolShare(percent=100, capacity_by_plan={"plus": 1_000_000}),
                        )
                    ],
                )
            )

    api_key = asyncio.run(seed_key_and_account())
    priced_source = SimpleNamespace(
        id="src-ws-priced-reused-veto",
        models=[
            SimpleNamespace(
                model=model,
                is_enabled=True,
                input_per_1m=2.0,
                cached_input_per_1m=1.0,
                output_per_1m=10.0,
                audio_per_minute=None,
            )
        ],
    )

    async def allow_firewall(_request):
        return None

    async def allow_proxy_api_key(_authorization, **_kwargs):
        return api_key

    async def fake_connect_proxy_websocket(self, *args, **kwargs):
        del self, args, kwargs
        return account, fake_upstream

    async def recorded_owner(self, **kwargs):
        del self, kwargs
        return account.id

    async def fake_select_source(requested_model, _api_key, *, raw_model=None, require_streaming=False):
        del raw_model, require_streaming
        return (priced_source, model) if requested_model == model else None

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", recorded_owner)
    monkeypatch.setattr(websocket_mixin_module, "select_responses_model_source", fake_select_source)

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        with client.websocket_connect("ws://localhost/backend-api/codex/responses") as websocket:
            turn1 = _websocket_response_create("first subscription turn")
            turn1["model"] = "gpt-5.4"
            websocket.send_text(json.dumps(turn1))
            t1_events = [json.loads(websocket.receive_text()) for _ in range(2)]
            assert [e["type"] for e in t1_events] == ["response.created", "response.completed"]
            assert len(fake_upstream.sent_text) == 1

            turn2 = _websocket_response_create("vetoed uncataloged source turn")
            turn2.update({"model": model, "previous_response_id": "resp_reused_t1"})
            websocket.send_text(json.dumps(turn2))
            t2_event = json.loads(websocket.receive_text())
            assert t2_event["type"] == "error"
            assert t2_event["status"] == 429
            assert t2_event["error"]["code"] == "rate_limit_exceeded"
            assert "Pool share requires a priced model" in t2_event["error"]["message"]
            assert len(fake_upstream.sent_text) == 1

            turn3 = _websocket_response_create("socket remains healthy")
            turn3.update({"model": "gpt-5.4", "previous_response_id": "resp_reused_t1"})
            websocket.send_text(json.dumps(turn3))
            t3_events = [json.loads(websocket.receive_text()) for _ in range(2)]
            assert [e["type"] for e in t3_events] == ["response.created", "response.completed"]
            assert len(fake_upstream.sent_text) == 2

    async def reservation_statuses_for_model() -> list[str]:
        async with SessionLocal() as session:
            rows = (
                (await session.execute(select(ApiKeyUsageReservation).where(ApiKeyUsageReservation.model == model)))
                .scalars()
                .all()
            )
            return [row.status for row in rows]

    assert asyncio.run(reservation_statuses_for_model()) == ["released"]


def _codex_profile_provider(profile_name: str | None) -> tuple[str, str, dict[str, Any]]:
    base_config = tomllib.loads(_CODEX_CLIENT_CONFIG.read_text(encoding="utf-8"))
    profile_config = (
        tomllib.loads(_CODEX_DAYBREAK_PROFILE.read_text(encoding="utf-8")) if profile_name is not None else {}
    )
    provider_id = profile_config.get("model_provider", base_config["model_provider"])
    model = profile_config.get("model", base_config["model"])
    provider = base_config["model_providers"][provider_id]
    return provider_id, model, provider


async def _create_profile_authorization(name: str) -> str:
    settings = await get_settings_cache().get()
    assert settings.api_key_auth_enabled is False
    async with SessionLocal() as session:
        created_key = await ApiKeysService(ApiKeysRepository(session)).create_key(
            ApiKeyCreateData(
                name=name,
                allowed_models=None,
            )
        )
    return f"Bearer {created_key.key}"


@pytest.mark.parametrize(
    ("profile_name", "expected_provider_id", "expected_model", "model_override", "expected_security_requirement"),
    [
        (None, "codex-lb", "gpt-6-astra", None, False),
        (None, "codex-lb", "gpt-6-astra", "gpt-5.6-sol", False),
        ("daybreak-blue", "codex-lb-daybreak-blue", "gpt-5.6-sol", None, True),
    ],
    ids=["ordinary", "ordinary-with-sol", "daybreak-blue"],
)
@pytest.mark.parametrize(
    "path",
    [
        "ws://localhost/backend-api/codex/responses",
        "ws://localhost/backend-api/codex/v1/responses",
    ],
    ids=["native", "native-v1-alias"],
)
def test_codex_provider_profiles_route_before_first_account_attempt(
    app_instance,
    monkeypatch,
    path,
    profile_name,
    expected_provider_id,
    expected_model,
    model_override,
    expected_security_requirement,
):
    provider_id, model, provider = _codex_profile_provider(profile_name)
    provider_headers = cast(dict[str, str], provider.get("http_headers", {}))
    normalized_provider_headers = {name.lower(): value for name, value in provider_headers.items()}

    assert provider_id == expected_provider_id
    assert model == expected_model
    assert provider["name"] == "openai"
    assert provider["base_url"].endswith("/backend-api/codex")
    assert provider["wire_api"] == "responses"
    assert provider["supports_websockets"] is True
    assert provider["requires_openai_auth"] is True
    if expected_security_requirement:
        assert provider["env_key"] == "CODEX_LB_API_KEY"
        assert normalized_provider_headers == {REQUIRED_CAPABILITY_HEADER: "trusted_cyber"}
    else:
        assert "env_key" not in provider
        assert REQUIRED_CAPABILITY_HEADER not in normalized_provider_headers

    upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_websocket_response_batch(f"resp_profile_{profile_name or 'ordinary'}")],
    )
    selection_requirements: list[bool] = []
    opened_account_ids: list[str] = []
    forwarded_capability_headers: list[bool] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def prepare_profile_authorization() -> str | None:
        if not expected_security_requirement:
            return None
        return await _create_profile_authorization("Inert Daybreak profile")

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        if expected_security_requirement:
            assert current_api_key is not None
            assert current_api_key.name == "Inert Daybreak profile"
        else:
            assert current_api_key is None
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        if expected_security_requirement:
            assert current_api_key is not None
            assert current_api_key.name == "Inert Daybreak profile"
        else:
            assert current_api_key is None
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        require_security_work_authorized,
        **_kwargs,
    ):
        del self, deadline, request_state, _kwargs
        selection_requirements.append(require_security_work_authorized)
        account_kind = "cyber" if require_security_work_authorized else "ordinary"
        return SimpleNamespace(
            id=f"acct_profile_{account_kind}",
            security_work_authorized=require_security_work_authorized,
        )

    async def fake_try_open_websocket_connect_attempt(self, account, headers, **_kwargs):
        del self, _kwargs
        opened_account_ids.append(account.id)
        forwarded_capability_headers.append(any(name.lower() == REQUIRED_CAPABILITY_HEADER for name in headers))
        return account, upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )

    response_create = _websocket_response_create("inert profile routing check")
    response_create["model"] = model_override or model

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        assert client.portal is not None
        websocket_headers = dict(provider_headers)
        authorization = client.portal.call(prepare_profile_authorization)
        if authorization is not None:
            websocket_headers["Authorization"] = authorization
        with client.websocket_connect(
            path,
            headers=websocket_headers,
        ) as websocket:
            websocket.send_text(json.dumps(response_create))
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["response"]["id"] == f"resp_profile_{profile_name or 'ordinary'}"
    assert completed["type"] == "response.completed"
    assert selection_requirements == [expected_security_requirement]
    expected_account_kind = "cyber" if expected_security_requirement else "ordinary"
    assert opened_account_ids == [f"acct_profile_{expected_account_kind}"]
    assert forwarded_capability_headers == [False]


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        (
            "/backend-api/codex/responses",
            {"model": "gpt-5.6-sol", "input": "inert fallback check", "stream": True},
        ),
        (
            "/backend-api/codex/v1/responses",
            {"model": "gpt-5.6-sol", "input": "inert fallback check", "stream": True},
        ),
        (
            "/v1/responses",
            {"model": "gpt-5.6-sol", "input": "inert fallback check", "stream": True},
        ),
        (
            "/backend-api/codex/responses/compact",
            {"model": "gpt-5.6-sol", "instructions": "", "input": "inert fallback check"},
        ),
        (
            "/v1/responses/compact",
            {"model": "gpt-5.6-sol", "instructions": "", "input": "inert fallback check"},
        ),
    ],
    ids=["backend", "backend-v1-alias", "v1", "backend-compact", "v1-compact"],
)
def test_daybreak_profile_http_fallback_fails_closed_before_routing(
    app_instance,
    monkeypatch,
    path,
    payload,
):
    _provider_id, _model, provider = _codex_profile_provider("daybreak-blue")
    provider_headers = cast(dict[str, str], provider["http_headers"])

    async def fail_before_routing(*_args, **_kwargs):
        pytest.fail("capability-bearing HTTP fallback must fail before routing")

    monkeypatch.setattr(proxy_api_module, "_select_responses_model_source", fail_before_routing)
    monkeypatch.setattr(proxy_api_module, "_stream_responses", fail_before_routing)
    monkeypatch.setattr(proxy_api_module, "_compact_responses", fail_before_routing)

    with TestClient(
        app_instance,
        base_url="http://lb.example",
        client=("203.0.113.10", 50000),
    ) as client:
        assert client.portal is not None
        authorization = client.portal.call(_create_profile_authorization, "Inert Daybreak HTTP fallback")
        response = client.post(
            path,
            json=payload,
            headers={"Authorization": authorization, **provider_headers},
        )

    assert response.status_code == 400
    assert response.json() == {
        "error": {
            "code": "required_capability_transport_unsupported",
            "message": "Required capability routing is only supported over the Responses WebSocket transport.",
            "type": "invalid_request_error",
        }
    }


@pytest.mark.parametrize("authorization", [None, "Bearer invalid-profile-key"], ids=["missing", "invalid"])
def test_daybreak_profile_http_fallback_requires_valid_api_key_before_transport_denial(
    app_instance,
    monkeypatch,
    authorization,
):
    _provider_id, _model, provider = _codex_profile_provider("daybreak-blue")
    provider_headers = cast(dict[str, str], provider["http_headers"])

    async def fail_before_routing(*_args, **_kwargs):
        pytest.fail("unauthenticated capability-bearing HTTP fallback must not route")

    monkeypatch.setattr(proxy_api_module, "_select_responses_model_source", fail_before_routing)
    monkeypatch.setattr(proxy_api_module, "_stream_responses", fail_before_routing)
    headers = dict(provider_headers)
    if authorization is not None:
        headers["Authorization"] = authorization

    with TestClient(
        app_instance,
        base_url="http://lb.example",
        client=("203.0.113.10", 50000),
    ) as client:
        response = client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.6-sol", "input": "inert fallback auth check", "stream": True},
            headers=headers,
        )

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_api_key"


@pytest.mark.parametrize("authorization", [None, "Bearer invalid-profile-key"], ids=["missing", "invalid"])
def test_daybreak_profile_websocket_requires_valid_api_key_before_selection(
    app_instance,
    monkeypatch,
    authorization,
):
    _provider_id, _model, provider = _codex_profile_provider("daybreak-blue")
    provider_headers = cast(dict[str, str], provider["http_headers"])

    async def fail_before_selection(*_args, **_kwargs):
        pytest.fail("unauthenticated Daybreak WebSocket must not select an account")

    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fail_before_selection,
    )
    headers = dict(provider_headers)
    if authorization is not None:
        headers["Authorization"] = authorization

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        with pytest.raises(WebSocketDenialResponse) as denial:
            with client.websocket_connect(
                "ws://localhost/backend-api/codex/responses",
                headers=headers,
            ):
                pytest.fail("unauthenticated Daybreak WebSocket must not connect")

    assert denial.value.status_code == 401
    assert denial.value.json()["error"]["code"] == "invalid_api_key"


def test_ordinary_profile_http_path_remains_unauthenticated_and_unconstrained(
    app_instance,
    monkeypatch,
):
    _provider_id, _model, provider = _codex_profile_provider(None)
    provider_headers = cast(dict[str, str], provider.get("http_headers", {}))
    normalized_headers = {name.lower(): value for name, value in provider_headers.items()}
    assert REQUIRED_CAPABILITY_HEADER not in normalized_headers

    async def no_source(*_args, **_kwargs):
        return None

    async def ordinary_stream(_request, _payload, _context, api_key, **_kwargs):
        assert api_key is None
        return JSONResponse({"ordinary": True})

    monkeypatch.setattr(proxy_api_module, "_select_responses_model_source", no_source)
    monkeypatch.setattr(proxy_api_module, "_stream_responses", ordinary_stream)

    with TestClient(
        app_instance,
        base_url="http://localhost",
        client=("127.0.0.1", 50000),
    ) as client:
        response = client.post(
            "/backend-api/codex/responses",
            json={"model": "gpt-5.6-sol", "input": "ordinary path check", "stream": True},
        )

    assert response.status_code == 200
    assert response.json() == {"ordinary": True}


def test_backend_responses_websocket_fails_over_confirmed_proxy_connect_before_dispatch(
    app_instance,
    monkeypatch,
):
    upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": "resp_ws_proxy_failover", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_proxy_failover",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    accounts = [SimpleNamespace(id="acct_ws_proxy_a"), SimpleNamespace(id="acct_ws_proxy_b")]
    selection_exclusions: list[set[str]] = []
    connect_accounts: list[str] = []
    backed_off_accounts: list[str] = []
    settlement_order: list[str] = []
    settlement_wait_flags: list[bool] = []
    handle_connect_error = AsyncMock()
    reservation = proxy_module.ApiKeyUsageReservationData(
        reservation_id="resv_ws_proxy_failover",
        key_id="key_ws_proxy_failover",
        model="gpt-5.4",
    )
    proxy_connect_error = proxy_module.ProxyResponseError(
        502,
        proxy_module.openai_error("upstream_unavailable", "sanitized websocket proxy failure"),
        failure_phase="connect",
        retryable_same_contract=True,
        failure_detail="proxy_connect_pre_dispatch",
        failure_exception_type="ClientProxyConnectionError",
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_select_websocket_connect_account(self, deadline, **kwargs):
        del self, deadline
        excluded = set(cast(set[str], kwargs["exclude_account_ids"]))
        selection_exclusions.append(excluded)
        return accounts[1] if accounts[0].id in excluded else accounts[0]

    async def fake_try_open_websocket_connect_attempt(self, account, headers, **kwargs):
        del self, headers, kwargs
        connect_accounts.append(account.id)
        if account.id == accounts[0].id:
            raise proxy_connect_error
        return account, upstream

    async def fake_record_error_backoff(self, account):
        del self
        assert settlement_order == ["settle"]
        settlement_order.append("backoff")
        backed_off_accounts.append(account.id)

    async def fake_reserve_websocket_api_key_usage(self, *_args, **_kwargs):
        del self
        return reservation

    async def fake_settle_stream_api_key_usage(self, *_args, **kwargs):
        del self
        settlement_wait_flags.append(bool(kwargs.get("wait_for_settlement")))
        settlement_order.append("settle")
        return True

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_websocket_connect_error", handle_connect_error)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        fake_reserve_websocket_api_key_usage,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_settle_stream_api_key_usage",
        fake_settle_stream_api_key_usage,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "record_error_backoff", fake_record_error_backoff)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "retry safely"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            first_event = json.loads(websocket.receive_text())
            second_event = json.loads(websocket.receive_text())

    assert first_event["type"] == "response.created"
    assert second_event["type"] == "response.completed"
    assert connect_accounts == [accounts[0].id, accounts[1].id]
    assert selection_exclusions == [set(), {accounts[0].id}]
    assert backed_off_accounts == [accounts[0].id]
    assert settlement_order == ["settle", "backoff"]
    assert settlement_wait_flags == [True]
    # The confirmed dead route skips the generic single-error health write.
    handle_connect_error.assert_not_awaited()


def test_backend_responses_websocket_session_ended_auth_failure_fails_over_before_visible_output(
    app_instance,
    monkeypatch,
):
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 401,
                            "error": {
                                "type": "authentication_error",
                                "code": "invalid_api_key",
                                "message": "Your session has ended. Please log in again.",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            ]
        ],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_session_recovered", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_session_recovered", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ]
        ],
    )
    connect_accounts: list[str] = []
    permanent_failures: list[tuple[str, str]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            api_key,
            client_send_lock,
            websocket,
        )
        excluded = getattr(request_state, "excluded_account_ids", set())
        if "acct_ws_expired" in excluded:
            connect_accounts.append("acct_ws_recovered")
            return SimpleNamespace(id="acct_ws_recovered"), recovered_upstream
        connect_accounts.append("acct_ws_expired")
        return SimpleNamespace(id="acct_ws_expired"), first_upstream

    async def fake_mark_permanent_failure(self, account, error_code):
        del self
        permanent_failures.append((account.id, error_code))

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.LoadBalancer, "mark_permanent_failure", fake_mark_permanent_failure)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                    }
                )
            )
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["type"] == "response.created"
    assert completed["type"] == "response.completed"
    assert completed["response"]["id"] == "resp_ws_session_recovered"
    assert connect_accounts == ["acct_ws_expired", "acct_ws_recovered"]
    assert permanent_failures == [("acct_ws_expired", "account_session_expired")]


def test_backend_responses_websocket_id_bearing_auth_failure_is_forwarded_without_replay(
    app_instance,
    monkeypatch,
):
    failure = {
        "type": "response.failed",
        "response": {
            "id": "resp_ws_id_bearing_auth_failure",
            "status": "failed",
            "error": {
                "type": "authentication_error",
                "code": "invalid_api_key",
                "message": "Authentication token expired",
            },
        },
    }
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[[_FakeUpstreamMessage("text", text=json.dumps(failure, separators=(",", ":")))]],
    )
    connect_accounts: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        connect_accounts.append("acct_ws_id_bearing_auth_failure")
        return SimpleNamespace(id="acct_ws_id_bearing_auth_failure"), first_upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "do not replay",
                        "stream": True,
                    }
                )
            )
            forwarded = json.loads(websocket.receive_text())

    assert forwarded == failure
    assert connect_accounts == ["acct_ws_id_bearing_auth_failure"]


def test_backend_responses_websocket_generic_auth_failure_refreshes_once_then_fails_over(
    app_instance,
    monkeypatch,
):
    auth_failure_batch = [
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "error",
                    "status": 401,
                    "error": {
                        "type": "authentication_error",
                        "code": "invalid_api_key",
                        "message": "token invalidated",
                    },
                },
                separators=(",", ":"),
            ),
        )
    ]
    first_upstream = _SequencedUpstreamWebSocket([], deferred_message_batches=[auth_failure_batch])
    refreshed_upstream = _SequencedUpstreamWebSocket([], deferred_message_batches=[auth_failure_batch])
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_auth_recovered", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_auth_recovered", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ]
        ],
    )
    connect_accounts: list[str] = []
    forced_refresh_markers: list[str | None] = []
    permanent_failures: list[tuple[str, str]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            api_key,
            client_send_lock,
            websocket,
        )
        forced_refresh_markers.append(getattr(request_state, "force_refresh_account_id", None))
        excluded = getattr(request_state, "excluded_account_ids", set())
        if "acct_ws_auth" in excluded:
            connect_accounts.append("acct_ws_auth_recovered")
            return SimpleNamespace(id="acct_ws_auth_recovered"), recovered_upstream
        connect_accounts.append("acct_ws_auth")
        if len(connect_accounts) == 1:
            return SimpleNamespace(id="acct_ws_auth"), first_upstream
        return SimpleNamespace(id="acct_ws_auth"), refreshed_upstream

    async def fake_mark_permanent_failure(self, account, error_code):
        del self
        permanent_failures.append((account.id, error_code))

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.LoadBalancer, "mark_permanent_failure", fake_mark_permanent_failure)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                    }
                )
            )
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["type"] == "response.created"
    assert completed["type"] == "response.completed"
    assert completed["response"]["id"] == "resp_ws_auth_recovered"
    assert connect_accounts == ["acct_ws_auth", "acct_ws_auth", "acct_ws_auth_recovered"]
    assert forced_refresh_markers[1] == "acct_ws_auth"
    assert permanent_failures == [("acct_ws_auth", "account_auth_invalidated")]


def test_backend_responses_websocket_generic_auth_refresh_budget_is_per_account(
    app_instance,
    monkeypatch,
):
    auth_failure_batch = [
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "error",
                    "status": 401,
                    "error": {
                        "type": "authentication_error",
                        "code": "invalid_api_key",
                        "message": "token invalidated",
                    },
                },
                separators=(",", ":"),
            ),
        )
    ]
    account_a_first = _SequencedUpstreamWebSocket([], deferred_message_batches=[auth_failure_batch])
    account_a_refreshed = _SequencedUpstreamWebSocket([], deferred_message_batches=[auth_failure_batch])
    account_b_first = _SequencedUpstreamWebSocket([], deferred_message_batches=[auth_failure_batch])
    account_b_refreshed = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_auth_recovered", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_auth_recovered", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ]
        ],
    )
    connect_accounts: list[str] = []
    forced_refresh_markers: list[str | None] = []
    permanent_failures: list[tuple[str, str]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            api_key,
            client_send_lock,
            websocket,
        )
        forced_refresh_markers.append(getattr(request_state, "force_refresh_account_id", None))
        excluded = getattr(request_state, "excluded_account_ids", set())
        if "acct_ws_auth_a" not in excluded:
            connect_accounts.append("acct_ws_auth_a")
            if len([account for account in connect_accounts if account == "acct_ws_auth_a"]) == 1:
                return SimpleNamespace(id="acct_ws_auth_a"), account_a_first
            return SimpleNamespace(id="acct_ws_auth_a"), account_a_refreshed
        connect_accounts.append("acct_ws_auth_b")
        if getattr(request_state, "force_refresh_account_id", None) == "acct_ws_auth_b":
            return SimpleNamespace(id="acct_ws_auth_b"), account_b_refreshed
        return SimpleNamespace(id="acct_ws_auth_b"), account_b_first

    async def fake_mark_permanent_failure(self, account, error_code):
        del self
        permanent_failures.append((account.id, error_code))

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.LoadBalancer, "mark_permanent_failure", fake_mark_permanent_failure)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                    }
                )
            )
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["type"] == "response.created"
    assert completed["type"] == "response.completed"
    assert completed["response"]["id"] == "resp_ws_auth_recovered"
    assert connect_accounts == [
        "acct_ws_auth_a",
        "acct_ws_auth_a",
        "acct_ws_auth_b",
        "acct_ws_auth_b",
    ]
    assert forced_refresh_markers == [None, "acct_ws_auth_a", None, "acct_ws_auth_b"]
    assert permanent_failures == [("acct_ws_auth_a", "account_auth_invalidated")]


def test_backend_responses_websocket_transient_refresh_claim_fails_over_instead_of_401(
    app_instance,
    monkeypatch,
):
    """Regression for the WebSocket connect path (cross-replica claim contention).

    A transient ``refresh_claim_timeout`` (``transport_error=True``, non-permanent)
    from ``_ensure_fresh_with_budget`` must not surface as a bogus 401
    ``invalid_api_key``. Instead, mirroring the streaming/unary retry loops, the
    connect loop must release the skipped account's stream lease, exclude it, and
    fail over to a healthy account. Before the fix,
    ``_try_open_websocket_connect_attempt`` caught any ``RefreshError`` and emitted
    a 401 that terminated the request without failover.
    """
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_claim_recovered", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_claim_recovered", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ]
        ],
    )

    selected_accounts: list[str] = []
    freshened_accounts: list[str] = []
    opened_accounts: list[str] = []
    released_lease_account_ids: list[str | None] = []
    permanent_failures: list[tuple[str, str]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        exclude_account_ids,
        **_rest,
    ):
        del self, deadline, _rest
        for account_id in ("acct_ws_claim_a", "acct_ws_claim_b"):
            if account_id in exclude_account_ids:
                continue
            selected_accounts.append(account_id)
            request_state.websocket_stream_lease = SimpleNamespace(account_id=account_id)
            return SimpleNamespace(id=account_id)
        return None

    async def fake_ensure_fresh(self, account, *, force=False, timeout_seconds=None):
        del self, force, timeout_seconds
        freshened_accounts.append(account.id)
        if account.id == "acct_ws_claim_a":
            raise RefreshError(
                "refresh_claim_timeout",
                "refresh claim held by another replica",
                False,
                transport_error=True,
            )
        return account

    async def fake_open_upstream_with_budget(self, account, headers, *, timeout_seconds, request_state=None):
        del self, headers, timeout_seconds, request_state
        opened_accounts.append(account.id)
        return recovered_upstream

    async def spy_release_account_lease(self, lease):
        del self
        if lease is not None:
            released_lease_account_ids.append(getattr(lease, "account_id", None))
        return None

    async def fake_mark_permanent_failure(self, account, error_code):
        del self
        permanent_failures.append((account.id, error_code))

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_open_upstream_websocket_with_budget",
        fake_open_upstream_with_budget,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "release_account_lease", spy_release_account_lease)
    monkeypatch.setattr(proxy_module.LoadBalancer, "mark_permanent_failure", fake_mark_permanent_failure)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                    }
                )
            )
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["type"] == "response.created"
    assert completed["type"] == "response.completed"
    assert completed["response"]["id"] == "resp_ws_claim_recovered"
    # The claimed account was selected first, then excluded and failed over to a
    # healthy account rather than surfacing a 401.
    assert selected_accounts == ["acct_ws_claim_a", "acct_ws_claim_b"]
    # The transient-claim account never opened an upstream websocket.
    assert opened_accounts == ["acct_ws_claim_b"]
    # The skipped account's stream lease was released before failover.
    assert "acct_ws_claim_a" in released_lease_account_ids
    # A transient claim timeout must not be recorded as a permanent failure.
    assert permanent_failures == []


def test_backend_responses_websocket_genuine_transport_error_penalizes_and_fails_over(
    app_instance,
    monkeypatch,
):
    """Regression for the WebSocket connect path (GENUINE OAuth transport error).

    Unlike cross-replica refresh-claim contention (``refresh_claim_timeout``), a
    ``code == "transport_error"`` ``RefreshError`` means the OAuth refresh request
    itself failed — that IS the account/route's fault. It must be treated as a
    real transport failure: routed through ``_handle_websocket_connect_error`` (the
    account-health penalty / failover-decision path, via a retryable 502
    ``upstream_unavailable``) rather than the unpenalized
    ``_WebSocketTransientRefreshFailover`` claim-contention path, and NOT a
    terminal 401 ``invalid_api_key``.
    """
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_transport_recovered", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_transport_recovered", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ]
        ],
    )

    selected_accounts: list[str] = []
    opened_accounts: list[str] = []
    penalized_account_ids: list[str] = []
    permanent_failures: list[tuple[str, str]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        exclude_account_ids,
        **_rest,
    ):
        del self, deadline, _rest
        for account_id in ("acct_ws_transport_a", "acct_ws_transport_b"):
            if account_id in exclude_account_ids:
                continue
            selected_accounts.append(account_id)
            request_state.websocket_stream_lease = SimpleNamespace(account_id=account_id)
            return SimpleNamespace(id=account_id)
        return None

    async def fake_ensure_fresh(self, account, *, force=False, timeout_seconds=None):
        del self, force, timeout_seconds
        if account.id == "acct_ws_transport_a":
            raise RefreshError(
                "transport_error",
                "Transport error during token refresh: connection reset",
                False,
                transport_error=True,
            )
        return account

    async def fake_open_upstream_with_budget(self, account, headers, *, timeout_seconds, request_state=None):
        del self, headers, timeout_seconds, request_state
        opened_accounts.append(account.id)
        return recovered_upstream

    async def noop_release_account_lease(self, lease):
        del self, lease
        return None

    async def fake_mark_permanent_failure(self, account, error_code):
        del self
        permanent_failures.append((account.id, error_code))

    async def spy_handle_connect_error(self, account, exc):
        # The connect-error penalty path (which records the account-health
        # penalty). Claim contention NEVER reaches here; a genuine transport
        # error MUST. Return a retryable classification so the loop fails over.
        del self, exc
        penalized_account_ids.append(account.id)
        return {
            "failure_class": "retryable_transient",
            "phase": "connect",
            "error_code": "upstream_unavailable",
            "error": {"message": "transport"},
            "http_status": 502,
        }

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_open_upstream_websocket_with_budget",
        fake_open_upstream_with_budget,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_handle_websocket_connect_error",
        spy_handle_connect_error,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "release_account_lease", noop_release_account_lease)
    monkeypatch.setattr(proxy_module.LoadBalancer, "mark_permanent_failure", fake_mark_permanent_failure)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                    }
                )
            )
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["type"] == "response.created"
    assert completed["type"] == "response.completed"
    assert completed["response"]["id"] == "resp_ws_transport_recovered"
    # The genuine-transport account was routed through the connect-error penalty
    # path (NOT the unpenalized claim-contention failover), then failed over.
    assert penalized_account_ids == ["acct_ws_transport_a"]
    assert opened_accounts == ["acct_ws_transport_b"]
    assert selected_accounts == ["acct_ws_transport_a", "acct_ws_transport_b"]
    # A genuine transport error is not a permanent failure.
    assert permanent_failures == []


def test_backend_responses_websocket_transient_refresh_exhaustion_emits_error_not_silence(
    app_instance,
    monkeypatch,
):
    """Regression for WebSocket transient-refresh failover exhaustion.

    When every selected account (up to the WebSocket max-account-attempts of 3)
    hits a transient transport ``RefreshError`` from a held refresh claim, the
    connect loop previously excluded each account and ``continue``d without
    recording a failure. After the loop, ``last_failover_exc`` stayed ``None``,
    so ``_connect_proxy_websocket`` returned ``(None, None)`` silently and the
    client got no error frame. The loop must instead surface a proper terminal
    error (a 503/capacity-style upstream error, NOT a bogus 401
    ``invalid_api_key``).
    """
    selected_accounts: list[str] = []
    freshened_accounts: list[str] = []
    opened_accounts: list[str] = []
    permanent_failures: list[tuple[str, str]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        exclude_account_ids,
        **_rest,
    ):
        del self, deadline, _rest
        for account_id in ("acct_ws_exhaust_a", "acct_ws_exhaust_b", "acct_ws_exhaust_c"):
            if account_id in exclude_account_ids:
                continue
            selected_accounts.append(account_id)
            request_state.websocket_stream_lease = SimpleNamespace(account_id=account_id)
            return SimpleNamespace(id=account_id)
        return None

    async def fake_ensure_fresh(self, account, *, force=False, timeout_seconds=None):
        del self, force, timeout_seconds
        freshened_accounts.append(account.id)
        # Every account's refresh claim is held by another replica: transient,
        # non-permanent, transport-level failure.
        raise RefreshError(
            "refresh_claim_timeout",
            "refresh claim held by another replica",
            False,
            transport_error=True,
        )

    async def fake_open_upstream_with_budget(self, account, headers, *, timeout_seconds, request_state=None):
        del self, headers, timeout_seconds, request_state
        opened_accounts.append(account.id)
        raise AssertionError("no upstream should open when every account transient-fails")

    async def noop_release_account_lease(self, lease):
        del self, lease
        return None

    async def fake_mark_permanent_failure(self, account, error_code):
        del self
        permanent_failures.append((account.id, error_code))

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_open_upstream_websocket_with_budget",
        fake_open_upstream_with_budget,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "release_account_lease", noop_release_account_lease)
    monkeypatch.setattr(proxy_module.LoadBalancer, "mark_permanent_failure", fake_mark_permanent_failure)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                    }
                )
            )
            event = json.loads(websocket.receive_text())

    # The client received a proper terminal error frame, not silence.
    assert event["type"] == "error"
    error = event["error"]
    # A held refresh claim is a capacity/availability failure, not bad
    # credentials: it must NOT be surfaced as a 401 invalid_api_key.
    assert event.get("status") == 503
    assert error["code"] == "upstream_unavailable"
    assert error["type"] == "server_error"
    assert error["code"] != "invalid_api_key"
    # All three account attempts were tried and excluded before giving up.
    assert selected_accounts == ["acct_ws_exhaust_a", "acct_ws_exhaust_b", "acct_ws_exhaust_c"]
    # No upstream websocket opened for a transient-claim account.
    assert opened_accounts == []
    # Transient claim contention must never be recorded as a permanent failure.
    assert permanent_failures == []


def test_backend_responses_websocket_pinned_transient_refresh_claim_emits_retryable_not_401(
    app_instance,
    monkeypatch,
):
    """Regression for the WebSocket connect path on a PINNED request.

    When a request is hard-pinned to its owner account (``previous_response_id``
    sets ``preferred_account_id`` and ``require_preferred_account``),
    ``can_transient_failover`` is False -- a pinned request must never cross
    accounts. But the owner's credentials are healthy; a transient
    ``refresh_claim_timeout`` (``transport_error=True``, non-permanent) merely
    means a peer replica holds the refresh claim. Before the fix, the pinned
    transient case fell through to a terminal 401 ``invalid_api_key``. It must
    instead surface a RETRYABLE 503 ``upstream_unavailable`` so the client can
    retry once the claim clears, while staying on the owner account (no
    crossing), releasing the acquired stream lease, and never marking a
    permanent failure.
    """
    owner_id = "acct_ws_pinned_owner"
    selected_accounts: list[str] = []
    freshened_accounts: list[str] = []
    opened_accounts: list[str] = []
    released_lease_account_ids: list[str | None] = []
    permanent_failures: list[tuple[str, str]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_resolve_owner(self, *, previous_response_id, api_key, session_id=None, surface, request_state=None):
        del self, previous_response_id, api_key, session_id, surface, request_state
        return owner_id

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        exclude_account_ids,
        preferred_account_id=None,
        require_preferred_account=False,
        **_rest,
    ):
        del self, deadline, _rest
        # A pinned request must never be offered any account other than its
        # owner, and the owner must never be excluded.
        assert require_preferred_account is True
        assert preferred_account_id == owner_id
        if owner_id in exclude_account_ids:
            return None
        selected_accounts.append(owner_id)
        request_state.websocket_stream_lease = SimpleNamespace(account_id=owner_id)
        return SimpleNamespace(id=owner_id)

    async def fake_ensure_fresh(self, account, *, force=False, timeout_seconds=None):
        del self, force, timeout_seconds
        freshened_accounts.append(account.id)
        raise RefreshError(
            "refresh_claim_timeout",
            "refresh claim held by another replica",
            False,
            transport_error=True,
        )

    async def fake_open_upstream_with_budget(self, account, headers, *, timeout_seconds, request_state=None):
        del self, headers, timeout_seconds, request_state
        opened_accounts.append(account.id)
        raise AssertionError("no upstream should open for a pinned transient-claim account")

    async def spy_release_account_lease(self, lease):
        del self
        if lease is not None:
            released_lease_account_ids.append(getattr(lease, "account_id", None))
        return None

    async def fake_mark_permanent_failure(self, account, error_code):
        del self
        permanent_failures.append((account.id, error_code))

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_owner,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_open_upstream_websocket_with_budget",
        fake_open_upstream_with_budget,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "release_account_lease", spy_release_account_lease)
    monkeypatch.setattr(proxy_module.LoadBalancer, "mark_permanent_failure", fake_mark_permanent_failure)

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "session_id": "thread-ws-pinned-1",
                "openai-beta": "responses_websockets=2026-02-06",
            },
        ) as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "instructions": "",
                        "previous_response_id": "resp_ws_pinned_prev",
                        "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
                        "stream": True,
                    }
                )
            )
            event = json.loads(websocket.receive_text())

    # A pinned transient claim timeout must surface a retryable capacity-style
    # error, NOT a terminal 401 invalid_api_key.
    assert event["type"] == "error"
    error = event["error"]
    assert event.get("status") == 503
    assert error["code"] == "upstream_unavailable"
    assert error["type"] == "server_error"
    assert error["code"] != "invalid_api_key"
    # The pinned owner was selected once and never crossed to another account.
    assert selected_accounts == [owner_id]
    assert freshened_accounts == [owner_id]
    # No upstream websocket opened for the held-claim owner.
    assert opened_accounts == []
    # The owner's stream lease was released rather than leaked.
    assert owner_id in released_lease_account_ids
    # A held refresh claim is transient: never a permanent failure.
    assert permanent_failures == []


@pytest.mark.parametrize(
    ("output_event_type", "output_event_fields", "followup_events"),
    [
        ("response.output_text.delta", {"delta": "hello"}, []),
        ("response.function_call_arguments.delta", {"delta": "hello"}, []),
        (
            "response.output_item.added",
            {
                "item": {
                    "type": "custom_tool_call",
                    "call_id": "call_shell_1",
                    "name": "shell",
                    "input": "pwd",
                }
            },
            [],
        ),
        (
            "response.output_item.added",
            {
                "item": {
                    "type": "custom_tool_call",
                    "call_id": "call_shell_1",
                    "name": "shell",
                    "input": "",
                }
            },
            [
                (
                    "response.output_item.done",
                    {
                        "item": {
                            "type": "custom_tool_call",
                            "call_id": "call_shell_1",
                            "name": "shell",
                            "input": "pwd",
                        }
                    },
                )
            ],
        ),
    ],
)
@pytest.mark.parametrize("incomplete_reason", [None, "interrupted", "max_output_tokens"])
def test_backend_responses_websocket_proxies_and_persists_conversation_id(
    app_instance,
    monkeypatch,
    output_event_type: str,
    output_event_fields: dict[str, object],
    followup_events: list[tuple[str, dict[str, object]]],
    incomplete_reason: str | None,
):
    upstream_messages = [
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.created",
                    "response": {"id": "resp_ws_1", "object": "response", "status": "in_progress"},
                },
                separators=(",", ":"),
            ),
        ),
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": output_event_type,
                    "response_id": "resp_ws_1",
                    **output_event_fields,
                },
                separators=(",", ":"),
            ),
        ),
    ]
    for followup_event_type, followup_event_fields in followup_events:
        upstream_messages.append(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": followup_event_type,
                        "response_id": "resp_ws_1",
                        **followup_event_fields,
                    },
                    separators=(",", ":"),
                ),
            )
        )
    upstream_messages.append(
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.incomplete" if incomplete_reason else "response.completed",
                    "response": {
                        "id": "resp_ws_1",
                        "object": "response",
                        "status": "incomplete" if incomplete_reason else "completed",
                        "incomplete_details": {"reason": incomplete_reason} if incomplete_reason else None,
                        "service_tier": "fast",
                        "usage": {
                            "input_tokens": 3,
                            "output_tokens": 5,
                            "total_tokens": 8,
                            "input_tokens_details": {"cached_tokens": 1, "cache_write_tokens": 2},
                        },
                    },
                },
                separators=(",", ":"),
            ),
        )
    )
    fake_upstream = _FakeUpstreamWebSocket(upstream_messages)
    seen: dict[str, object] = {}
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        assert authorization == "Bearer external-token"
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del api_key, reallocate_sticky, sticky_max_age_seconds
        seen["headers"] = dict(headers)
        seen["sticky_key"] = sticky_key
        seen["sticky_kind"] = sticky_kind
        seen["prefer_earlier_reset"] = prefer_earlier_reset
        seen["routing_strategy"] = routing_strategy
        seen["model"] = model
        seen["request_id"] = request_state.request_id
        return SimpleNamespace(id="acct_ws_proxy", codex_installation_id="account-installation"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    additional_tools = {
        "type": "additional_tools",
        "role": "developer",
        "tools": [{"type": "custom", "name": "shell"}],
    }
    custom_tool_call = {
        "type": "custom_tool_call",
        "call_id": "call_shell_1",
        "name": "shell",
        "input": "pwd",
    }
    custom_tool_output = {
        "type": "custom_tool_call_output",
        "call_id": "call_shell_1",
        "output": "/repo",
    }
    request_payload = {
        "type": "response.create",
        "model": "gpt-5.6-sol",
        "instructions": "",
        "client_metadata": {
            "x-codex-installation-id": "client-installation",
            "x-codex-turn-metadata": (
                '{"installation_id":"client-installation","turn_id":"turn_123","sandbox":"workspace-write"}'
            ),
            "ws_request_header_x_openai_internal_codex_responses_lite": "stale",
        },
        "service_tier": "fast",
        "reasoning": {"effort": "high"},
        "input": [
            additional_tools,
            {"type": "message", "role": "developer", "content": "use repository tools"},
            custom_tool_call,
            custom_tool_output,
            {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "chatgpt-account-id": "external-account",
                "session_id": "thread-ws-1",
                "user-agent": "opencode/1.0",
                "x-opencode-session": "conv-ws-response-create",
                "openai-beta": "responses_websockets=2026-02-06",
            },
        ) as websocket:
            websocket.send_text(json.dumps(request_payload))
            events = [json.loads(websocket.receive_text()) for _ in range(3 + len(followup_events))]

    assert events[0]["type"] == "response.created"
    expected_output_events = [(output_event_type, output_event_fields), *followup_events]
    for event, (expected_type, expected_fields) in zip(events[1:-1], expected_output_events, strict=True):
        assert event["type"] == expected_type
        assert event["response_id"] == "resp_ws_1"
        for field, expected_value in expected_fields.items():
            assert event[field] == expected_value
    assert events[-1]["type"] == ("response.incomplete" if incomplete_reason else "response.completed")
    if incomplete_reason:
        assert events[-1]["response"]["incomplete_details"] == {"reason": incomplete_reason}
    seen_headers = cast(dict[str, str], seen["headers"])
    assert seen_headers["session_id"] == "thread-ws-1"
    assert seen_headers["openai-beta"] == "responses_websockets=2026-02-06"
    assert "x-codex-turn-state" not in seen_headers
    assert seen["sticky_key"] == _codex_session_selection_key("thread-ws-1")
    assert seen["sticky_kind"] == proxy_module.StickySessionKind.CODEX_SESSION
    assert seen["prefer_earlier_reset"] is False
    assert seen["routing_strategy"] == "usage_weighted"
    assert seen["model"] == "gpt-5.6-sol"
    _assert_upstream_payloads(
        fake_upstream.sent_text,
        [
            {
                "model": "gpt-5.6-sol",
                "instructions": "",
                "input": [
                    additional_tools,
                    {"type": "message", "role": "developer", "content": "use repository tools"},
                    custom_tool_call,
                    custom_tool_output,
                    {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                ],
                "reasoning": {"effort": "high", "context": "all_turns"},
                "parallel_tool_calls": False,
                "client_metadata": {
                    "x-codex-turn-metadata": (
                        '{"installation_id":"account-installation","turn_id":"turn_123","sandbox":"workspace-write"}'
                    ),
                    "ws_request_header_x_openai_internal_codex_responses_lite": "true",
                },
                "service_tier": "priority",
                "store": False,
                "include": [],
                "type": "response.create",
            }
        ],
    )
    assert len(log_calls) == 1
    log = log_calls[0]
    assert log["account_id"] == "acct_ws_proxy"
    assert log["request_id"] == "resp_ws_1"
    assert log["archive_request_id"] == seen["request_id"]
    assert fake_upstream.sent_text_request_ids == [log["archive_request_id"]]
    assert fake_upstream.archived_receive_request_ids[0] == log["archive_request_id"]
    assert log["model"] == "gpt-5.6-sol"
    assert log["service_tier"] == "priority"
    assert log["transport"] == "websocket"
    assert log["status"] == (
        "cancelled" if incomplete_reason == "interrupted" else "error" if incomplete_reason else "success"
    )
    assert log["error_code"] == incomplete_reason
    assert log["error_message"] == incomplete_reason
    assert log["conversation_id"] == "conv-ws-response-create"
    assert log["input_tokens"] == 3
    assert log["output_tokens"] == 5
    assert log["cached_input_tokens"] == 1
    assert log["cache_write_input_tokens"] == 2
    latency_first_upstream_event_ms = log["latency_first_upstream_event_ms"]
    latency_response_created_ms = log["latency_response_created_ms"]
    latency_first_token_ms = log["latency_first_token_ms"]
    assert isinstance(latency_first_upstream_event_ms, int)
    assert isinstance(latency_response_created_ms, int)
    assert isinstance(latency_first_token_ms, int)
    assert latency_first_upstream_event_ms <= latency_response_created_ms <= latency_first_token_ms


def test_backend_responses_websocket_forwards_client_tools_byte_identical(app_instance, monkeypatch):
    # Regression for issue #1184: client-sent top-level tools must reach the
    # upstream ``response.create`` frame byte-identical — array order, object
    # key order, unknown keys, and array-value order all preserved. The
    # fixture mirrors the gpt-5.6 ``multi_agent_version: v2`` reserved
    # collaboration namespace tool (codex-rs rust-v0.144.1): ``strict: false``,
    # a non-standard ``encrypted`` marker, non-alphabetical ``required`` order,
    # and leading whitespace in the description.
    upstream_messages = [
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.created",
                    "response": {"id": "resp_ws_tools_bytes", "object": "response", "status": "in_progress"},
                },
                separators=(",", ":"),
            ),
        ),
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_ws_tools_bytes",
                        "object": "response",
                        "status": "completed",
                        "usage": {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8},
                    },
                },
                separators=(",", ":"),
            ),
        ),
    ]
    fake_upstream = _FakeUpstreamWebSocket(upstream_messages)

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del authorization, request
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_tools_bytes", codex_installation_id="account-installation"), fake_upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    client_tools = [
        {
            "type": "namespace",
            "name": "collaboration",
            "description": "Tools for spawning and managing sub-agents.",
            "tools": [
                {
                    "type": "function",
                    "name": "spawn_agent",
                    "strict": False,
                    "description": "\n        \n        Spawn a sub-agent for the given task.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "message": {"type": "string", "encrypted": True},
                            "task_name": {"type": "string"},
                        },
                        "required": ["task_name", "message"],
                        "additionalProperties": False,
                    },
                }
            ],
        },
        {
            "type": "function",
            "name": "zeta_tool",
            "parameters": {"required": [], "type": "object", "properties": {}},
            "description": "later",
        },
    ]
    request_payload = {
        "type": "response.create",
        "model": "gpt-5.6",
        "instructions": "hi",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "tools": client_tools,
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            first = json.loads(websocket.receive_text())
            second = json.loads(websocket.receive_text())

    assert first["type"] == "response.created"
    assert second["type"] == "response.completed"
    assert len(fake_upstream.sent_text) == 1
    frame = fake_upstream.sent_text[0]
    expected_tools_bytes = '"tools":' + json.dumps(client_tools, ensure_ascii=True, separators=(",", ":"))
    assert expected_tools_bytes in frame


def test_backend_responses_websocket_strips_replayed_tool_call_namespaces(app_instance, monkeypatch):
    upstream_messages = [
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.created",
                    "response": {
                        "id": "resp_ws_replayed_namespaced_call",
                        "object": "response",
                        "status": "in_progress",
                    },
                },
                separators=(",", ":"),
            ),
        ),
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_ws_replayed_namespaced_call",
                        "object": "response",
                        "status": "completed",
                        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                    },
                },
                separators=(",", ":"),
            ),
        ),
    ]
    fake_upstream = _FakeUpstreamWebSocket(upstream_messages)

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del authorization, request
        return None

    async def fake_connect_proxy_websocket(self, headers, **kwargs):
        del self, headers, kwargs
        return SimpleNamespace(id="acct_ws_namespaced_call", codex_installation_id=None), fake_upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.6-sol",
        "instructions": "continue",
        "input": [
            {
                "type": "function_call",
                "namespace": "collaboration",
                "name": "spawn_agent",
                "arguments": '{"message":"same task"}',
                "call_id": "call_123",
            },
            {
                "type": "custom_tool_call",
                "namespace": "exec",
                "name": "exec",
                "input": "git status --short",
                "call_id": "call_456",
            },
        ],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            assert json.loads(websocket.receive_text())["type"] == "response.created"
            assert json.loads(websocket.receive_text())["type"] == "response.completed"

    assert len(fake_upstream.sent_text) == 1
    upstream_frame = json.loads(fake_upstream.sent_text[0])
    assert upstream_frame["type"] == "response.create"
    assert upstream_frame["input"] == [
        {
            "type": "function_call",
            "name": "spawn_agent",
            "arguments": '{"message":"same task"}',
            "call_id": "call_123",
        },
        {
            "type": "custom_tool_call",
            "name": "exec",
            "input": "git status --short",
            "call_id": "call_456",
        },
    ]


def test_backend_responses_websocket_lite_marker_requires_previous_response_linkage(app_instance, monkeypatch):
    def _response_batch(response_id: str) -> list[_FakeUpstreamMessage]:
        return [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]

    fake_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _response_batch("resp_ws_lite_1"),
            _response_batch("resp_ws_lite_2"),
            _response_batch("resp_ws_lite_3"),
            _response_batch("resp_ws_lite_4"),
            _response_batch("resp_ws_lite_5"),
        ],
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del self, headers, sticky_key, sticky_kind, reallocate_sticky, sticky_max_age_seconds
        del prefer_earlier_reset, prefer_earlier_reset_window, routing_strategy, model
        del request_state, api_key, client_send_lock, websocket
        return SimpleNamespace(id="acct_ws_lite_linkage"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del self, api_key, session_id, surface, request_state
        if previous_response_id in {"resp_ws_lite_1", "resp_ws_lite_2"}:
            return "acct_ws_lite_linkage"
        assert previous_response_id == "resp_ws_other"
        return None

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    marker = "ws_request_header_x_openai_internal_codex_responses_lite"
    lite_request = {
        "type": "response.create",
        "model": "gpt-5.6-sol",
        "parallel_tool_calls": True,
        "instructions": "",
        "input": [
            {
                "type": "additional_tools",
                "role": "developer",
                "tools": [{"type": "custom", "name": "shell"}],
            },
            {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ],
        "stream": True,
    }

    def _incremental_request(previous_response_id: str | None) -> dict[str, object]:
        request: dict[str, object] = {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "parallel_tool_calls": True,
            "instructions": "",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
            "client_metadata": {marker: "true"},
            "reasoning": {"context": "last_turn", "effort": "high"},
            "stream": True,
        }
        if previous_response_id is not None:
            request["previous_response_id"] = previous_response_id
        return request

    requests = [
        lite_request,
        # Trusted: references the accepted Lite response.
        _incremental_request("resp_ws_lite_1"),
        # Untrusted: references a foreign response id.
        _incremental_request("resp_ws_other"),
        # Untrusted: no previous_response_id at all.
        _incremental_request(None),
        # Trusted again: the untrusted frames must not have clobbered the
        # recorded Lite continuity (last Lite acceptance was resp_ws_lite_2).
        _incremental_request("resp_ws_lite_2"),
    ]

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "chatgpt-account-id": "external-account",
                "session_id": "thread-ws-lite-linkage",
                "openai-beta": "responses_websockets=2026-02-06",
            },
        ) as websocket:
            for index, request in enumerate(requests):
                websocket.send_text(json.dumps(request))
                if index == 2:
                    event = json.loads(websocket.receive_text())
                    assert event["type"] == "response.failed"
                    assert event["response"]["error"]["code"] == "previous_response_owner_unavailable"
                    assert event["response"]["error"]["message"] == (
                        "Previous response owner account is unavailable; retry later."
                    )
                    assert "resp_ws_other" not in json.dumps(event)
                else:
                    events = [json.loads(websocket.receive_text()) for _ in range(2)]
                    assert [event["type"] for event in events] == ["response.created", "response.completed"]

    sent_payloads = [json.loads(text) for text in fake_upstream.sent_text]
    assert len(sent_payloads) == 4
    assert [sent["parallel_tool_calls"] for sent in sent_payloads] == [False, False, True, False]
    assert cast(dict[str, object], sent_payloads[0]["client_metadata"])[marker] == "true"
    assert sent_payloads[0]["reasoning"] == {"context": "all_turns"}
    assert cast(dict[str, object], sent_payloads[1]["client_metadata"])[marker] == "true"
    assert sent_payloads[1]["reasoning"] == {"context": "all_turns", "effort": "high"}
    assert sent_payloads[1]["previous_response_id"] == "resp_ws_lite_1"
    assert marker not in cast(dict[str, object], sent_payloads[2].get("client_metadata", {}))
    assert sent_payloads[2]["reasoning"] == {"context": "last_turn", "effort": "high"}
    assert "previous_response_id" not in sent_payloads[2]
    assert cast(dict[str, object], sent_payloads[3]["client_metadata"])[marker] == "true"
    assert sent_payloads[3]["reasoning"] == {"context": "all_turns", "effort": "high"}
    assert sent_payloads[3]["previous_response_id"] == "resp_ws_lite_2"
    assert "resp_ws_other" not in "".join(fake_upstream.sent_text)


def test_backend_responses_websocket_lite_restated_delta_is_not_replayed_after_previous_response_miss(
    app_instance,
    monkeypatch,
):
    def _response_batch(response_id: str) -> list[_FakeUpstreamMessage]:
        return [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]

    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _response_batch("resp_ws_lite_a1"),
            _response_batch("resp_ws_lite_a2"),
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": "Previous response with id 'resp_ws_lite_a2' not found.",
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            ],
        ],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _response_batch("resp_ws_lite_replay"),
            _response_batch("resp_ws_lite_b2"),
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del self, headers, sticky_key, sticky_kind, reallocate_sticky, sticky_max_age_seconds
        del prefer_earlier_reset, prefer_earlier_reset_window, routing_strategy, model
        del request_state, api_key, client_send_lock, websocket
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return SimpleNamespace(id="acct_ws_lite_replay"), first_upstream
        return SimpleNamespace(id="acct_ws_lite_replay"), recovered_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    marker = "ws_request_header_x_openai_internal_codex_responses_lite"
    user_continue = {"role": "user", "content": [{"type": "input_text", "text": "continue"}]}
    assistant_ok = {"role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}
    user_more = {"role": "user", "content": [{"type": "input_text", "text": "more"}]}
    requests = [
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [{"type": "custom", "name": "shell"}],
                },
                {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            ],
            "stream": True,
        },
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "instructions": "",
            "previous_response_id": "resp_ws_lite_a1",
            "input": [user_continue],
            "client_metadata": {marker: "true"},
            "stream": True,
        },
        # Restates the previous delta plus new items. The anchor's stored
        # prefix came from a client-anchored delta, so this input does not
        # restate the tool bundle and "hi" from the first turn: it must not be
        # replayed without the anchor after previous_response_not_found.
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "instructions": "",
            "previous_response_id": "resp_ws_lite_a2",
            "input": [user_continue, assistant_ok, user_more],
            "client_metadata": {marker: "true"},
            "stream": True,
        },
        # The marker-stripped replay was accepted as a non-Lite request, so a
        # later frame referencing the replay's response id must NOT be trusted.
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "instructions": "",
            "previous_response_id": "resp_ws_lite_replay",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "after replay"}]}],
            "client_metadata": {marker: "true"},
            "stream": True,
        },
    ]

    all_events = []
    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "chatgpt-account-id": "external-account",
                "session_id": "thread-ws-lite-replay",
                "openai-beta": "responses_websockets=2026-02-06",
            },
        ) as websocket:
            for request in requests[:2]:
                websocket.send_text(json.dumps(request))
                events = [json.loads(websocket.receive_text()) for _ in range(2)]
                assert [event["type"] for event in events] == ["response.created", "response.completed"]
                all_events.append(events)
            websocket.send_text(json.dumps(requests[2]))
            error_event = json.loads(websocket.receive_text())

    assert error_event["type"] == "response.failed"
    _assert_previous_response_not_found_error(error_event["response"]["error"])
    assert connect_count == 1

    first_payloads = [json.loads(text) for text in first_upstream.sent_text]
    assert len(first_payloads) == 3
    assert first_payloads[2]["previous_response_id"] == "resp_ws_lite_a2"
    assert first_payloads[2]["input"] == [user_continue, assistant_ok, user_more]
    assert all("previous_response_id" in payload for payload in first_payloads[1:])
    assert recovered_upstream.sent_text == []


def test_backend_responses_websocket_body_lite_fresh_replay_keeps_marker_and_continuity(
    app_instance,
    monkeypatch,
):
    def _response_batch(response_id: str) -> list[_FakeUpstreamMessage]:
        return [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]

    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _response_batch("resp_ws_lite_a1"),
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": "Previous response with id 'resp_ws_lite_a1' not found.",
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            ],
        ],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _response_batch("resp_ws_lite_replay"),
            _response_batch("resp_ws_lite_b2"),
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del self, headers, sticky_key, sticky_kind, reallocate_sticky, sticky_max_age_seconds
        del prefer_earlier_reset, prefer_earlier_reset_window, routing_strategy, model
        del request_state, api_key, client_send_lock, websocket
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return SimpleNamespace(id="acct_ws_lite_body_replay"), first_upstream
        return SimpleNamespace(id="acct_ws_lite_body_replay"), recovered_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    marker = "ws_request_header_x_openai_internal_codex_responses_lite"
    additional_tools = {
        "type": "additional_tools",
        "role": "developer",
        "tools": [{"type": "custom", "name": "shell"}],
    }
    user_hi = {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    assistant_ok = {"role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}
    user_continue = {"role": "user", "content": [{"type": "input_text", "text": "continue"}]}
    body_lite_full_resend = [additional_tools, user_hi, assistant_ok, user_continue]
    requests = [
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [additional_tools, user_hi],
            "stream": True,
        },
        # Body-Lite full resend: its fresh replay keeps the additional_tools
        # prefix, so the replay retains the canonical marker and its
        # acceptance re-establishes trusted Lite continuity.
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "instructions": "",
            "previous_response_id": "resp_ws_lite_a1",
            "input": body_lite_full_resend,
            "client_metadata": {marker: "stale"},
            "stream": True,
        },
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "instructions": "",
            "previous_response_id": "resp_ws_lite_replay",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "after replay"}]}],
            "client_metadata": {marker: "true"},
            "stream": True,
        },
    ]

    all_events = []
    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "chatgpt-account-id": "external-account",
                "session_id": "thread-ws-lite-body-replay",
                "openai-beta": "responses_websockets=2026-02-06",
            },
        ) as websocket:
            for request in requests:
                websocket.send_text(json.dumps(request))
                events = [json.loads(websocket.receive_text()) for _ in range(2)]
                assert [event["type"] for event in events] == ["response.created", "response.completed"]
                all_events.append(events)

    assert all_events[1][0]["response"]["id"] == "resp_ws_lite_replay"
    assert "previous_response_not_found" not in json.dumps(all_events)
    assert connect_count == 2

    recovered_payloads = [json.loads(text) for text in recovered_upstream.sent_text]
    assert len(recovered_payloads) == 2
    replay_payload = recovered_payloads[0]
    assert "previous_response_id" not in replay_payload
    assert replay_payload["input"] == body_lite_full_resend
    assert cast(dict[str, object], replay_payload["client_metadata"])[marker] == "true"
    assert replay_payload["reasoning"] == {"context": "all_turns"}
    after_replay_payload = recovered_payloads[1]
    assert after_replay_payload["previous_response_id"] == "resp_ws_lite_replay"
    assert cast(dict[str, object], after_replay_payload["client_metadata"])[marker] == "true"
    assert after_replay_payload["reasoning"] == {"context": "all_turns"}


def test_backend_responses_websocket_lite_visible_replay_trusts_downstream_response_id(
    app_instance,
    monkeypatch,
):
    def _response_batch(response_id: str) -> list[_FakeUpstreamMessage]:
        return [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]

    # The first upstream accepts the Lite request (``response.created`` is
    # forwarded downstream with the visible id) and then closes before
    # completing, forcing a transparent replay with a suppressed created.
    first_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_lite_visible", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage("close", close_code=1000),
        ]
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _response_batch("resp_ws_lite_hidden"),
            _response_batch("resp_ws_lite_b2"),
            _response_batch("resp_ws_lite_b3"),
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del self, headers, sticky_key, sticky_kind, reallocate_sticky, sticky_max_age_seconds
        del prefer_earlier_reset, prefer_earlier_reset_window, routing_strategy, model
        del request_state, api_key, client_send_lock, websocket
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return SimpleNamespace(id="acct_ws_lite_visible_replay"), first_upstream
        return SimpleNamespace(id="acct_ws_lite_visible_replay"), recovered_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    marker = "ws_request_header_x_openai_internal_codex_responses_lite"
    requests = [
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [{"type": "custom", "name": "shell"}],
                },
                {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            ],
            "stream": True,
        },
        # The hidden upstream replay id was never exposed downstream, so a
        # frame referencing it must not receive trusted Lite treatment.
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "instructions": "",
            "previous_response_id": "resp_ws_lite_hidden",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
            "client_metadata": {marker: "true"},
            "stream": True,
        },
        # The client can only reference the visible id it actually received;
        # that reference must keep the trusted Lite marker.
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "instructions": "",
            "previous_response_id": "resp_ws_lite_visible",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "more"}]}],
            "client_metadata": {marker: "true"},
            "stream": True,
        },
    ]

    all_events = []
    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "chatgpt-account-id": "external-account",
                "session_id": "thread-ws-lite-visible-replay",
                "openai-beta": "responses_websockets=2026-02-06",
            },
        ) as websocket:
            for request in requests:
                websocket.send_text(json.dumps(request))
                events = [json.loads(websocket.receive_text()) for _ in range(2)]
                assert [event["type"] for event in events] == ["response.created", "response.completed"]
                all_events.append(events)

    # The replay's created is suppressed and its events keep the visible id.
    assert all_events[0][0]["response"]["id"] == "resp_ws_lite_visible"
    assert all_events[0][1]["response"]["id"] == "resp_ws_lite_visible"
    assert connect_count == 2

    recovered_payloads = [json.loads(text) for text in recovered_upstream.sent_text]
    assert len(recovered_payloads) == 3
    replay_payload = recovered_payloads[0]
    assert cast(dict[str, object], replay_payload["client_metadata"])[marker] == "true"
    hidden_reference_payload = recovered_payloads[1]
    assert hidden_reference_payload["previous_response_id"] == "resp_ws_lite_hidden"
    assert marker not in cast(dict[str, object], hidden_reference_payload.get("client_metadata", {}))
    visible_reference_payload = recovered_payloads[2]
    assert visible_reference_payload["previous_response_id"] == "resp_ws_lite_visible"
    assert cast(dict[str, object], visible_reference_payload["client_metadata"])[marker] == "true"


def test_backend_responses_websocket_keeps_same_response_distinct_tool_call_ids(
    app_instance,
    monkeypatch,
):
    duplicate_arguments = json.dumps(
        {"session_id": 41288, "chars": "", "yield_time_ms": 30000, "max_output_tokens": 6000},
        separators=(",", ":"),
    )
    upstream_messages = [
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.created",
                    "response": {"id": "resp_ws_duplicate_tool", "status": "in_progress"},
                },
                separators=(",", ":"),
            ),
        ),
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "id": "fc_first",
                        "type": "function_call",
                        "status": "completed",
                        "arguments": duplicate_arguments,
                        "call_id": "call_first",
                        "name": "write_stdin",
                    },
                    "output_index": 0,
                },
                separators=(",", ":"),
            ),
        ),
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "id": "fc_replay",
                        "type": "function_call",
                        "status": "completed",
                        "arguments": duplicate_arguments,
                        "call_id": "call_replay",
                        "name": "write_stdin",
                    },
                    "output_index": 0,
                },
                separators=(",", ":"),
            ),
        ),
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_ws_duplicate_tool",
                        "status": "completed",
                        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                    },
                },
                separators=(",", ":"),
            ),
        ),
    ]
    fake_upstream = _FakeUpstreamWebSocket(upstream_messages)
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_duplicate_tool"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            created_event = json.loads(websocket.receive_text())
            tool_event = json.loads(websocket.receive_text())
            replay_tool_event = json.loads(websocket.receive_text())
            terminal_event = json.loads(websocket.receive_text())

    assert created_event["type"] == "response.created"
    assert tool_event["type"] == "response.output_item.done"
    assert tool_event["item"]["call_id"] == "call_first"
    assert replay_tool_event["type"] == "response.output_item.done"
    assert replay_tool_event["item"]["call_id"] == "call_replay"
    assert terminal_event["type"] == "response.completed"
    assert terminal_event["response"]["id"] == "resp_ws_duplicate_tool"
    assert len(log_calls) == 1
    assert log_calls[0]["status"] == "success"


def test_backend_responses_websocket_preserves_image_generation_tool_advertisement(app_instance, monkeypatch):
    upstream_messages = [
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.created",
                    "response": {"id": "resp_ws_tools", "object": "response", "status": "in_progress"},
                },
                separators=(",", ":"),
            ),
        ),
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_ws_tools",
                        "object": "response",
                        "status": "completed",
                        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                    },
                },
                separators=(",", ":"),
            ),
        ),
    ]
    fake_upstream = _FakeUpstreamWebSocket(upstream_messages)

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        assert authorization == "Bearer external-token"
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_proxy"), fake_upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    function_tool = {
        "type": "function",
        "name": "lookup_weather",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
    }
    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "tools": [{"type": "image_generation", "output_format": "png"}, function_tool],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer external-token"},
        ) as websocket:
            websocket.send_text(json.dumps(request_payload))
            first = json.loads(websocket.receive_text())
            second = json.loads(websocket.receive_text())

    assert first["type"] == "response.created"
    assert second["type"] == "response.completed"
    _assert_upstream_payloads(
        fake_upstream.sent_text,
        [
            {
                "model": "gpt-5.4",
                "instructions": "",
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
                "tools": [{"type": "image_generation", "output_format": "png"}, function_tool],
                "store": False,
                "include": [],
                "type": "response.create",
            }
        ],
    )


def test_backend_responses_websocket_accepts_and_reuses_generated_turn_state(app_instance, monkeypatch):
    def upstream_messages(response_id: str) -> list[_FakeUpstreamMessage]:
        return [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]

    first_upstream = _FakeUpstreamWebSocket(upstream_messages("resp_turn_state_first"))
    second_upstream = _FakeUpstreamWebSocket(upstream_messages("resp_turn_state_second"))
    upstreams = deque([first_upstream, second_upstream])
    selections: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        assert authorization == "Bearer external-token"
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        selections.append({"headers": dict(headers), "sticky_key": sticky_key, "sticky_kind": sticky_kind})
        return SimpleNamespace(id="acct_turn_state"), upstreams.popleft()

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    first_input = {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    second_input = {"role": "user", "content": [{"type": "input_text", "text": "continue"}]}
    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [first_input],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer external-token"},
        ) as websocket:
            raw_extra_headers = cast(list[tuple[bytes, bytes]], websocket.extra_headers)
            extra_headers = {key.decode(): value.decode() for key, value in raw_extra_headers}
            turn_state = extra_headers["x-codex-turn-state"]
            websocket.send_text(json.dumps(request_payload))
            assert json.loads(websocket.receive_text())["type"] == "response.created"
            assert json.loads(websocket.receive_text())["type"] == "response.completed"

        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer external-token", "x-codex-turn-state": turn_state},
        ) as websocket:
            websocket.send_text(json.dumps({**request_payload, "input": [first_input, second_input]}))
            assert json.loads(websocket.receive_text())["type"] == "response.created"
            assert json.loads(websocket.receive_text())["type"] == "response.completed"

    assert turn_state
    selection_headers = [cast(dict[str, str], selection["headers"]) for selection in selections]
    assert "x-codex-turn-state" not in selection_headers[0]
    assert selection_headers[1]["x-codex-turn-state"] == turn_state
    assert selections[1]["sticky_key"] == turn_state
    assert selections[1]["sticky_kind"] == proxy_module.StickySessionKind.CODEX_SESSION
    second_payload = json.loads(second_upstream.sent_text[0])
    assert second_payload["previous_response_id"] == "resp_turn_state_first"
    assert second_payload["input"] == [second_input]


def test_backend_responses_websocket_echoed_generated_turn_state_reuses_continuity_anchor(
    app_instance,
    monkeypatch,
):
    def upstream_messages(response_id: str) -> list[_FakeUpstreamMessage]:
        return [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]

    first_upstream = _FakeUpstreamWebSocket(upstream_messages("resp_generated_anchor"))
    second_upstream = _FakeUpstreamWebSocket(upstream_messages("resp_generated_followup"))
    upstreams = deque([first_upstream, second_upstream])
    selections: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        assert authorization == "Bearer external-token"
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        selections.append({"headers": dict(headers), "key": sticky_key, "kind": sticky_kind})
        return SimpleNamespace(id=f"acct_generated_echo_{len(selections)}"), upstreams.popleft()

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    first_input = {"role": "user", "content": [{"type": "input_text", "text": "first"}]}
    second_input = {"role": "user", "content": [{"type": "input_text", "text": "second"}]}
    first_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [first_input],
        "stream": True,
    }
    echoed_full_resend_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [first_input, second_input],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer external-token"},
        ) as websocket:
            raw_extra_headers = cast(list[tuple[bytes, bytes]], websocket.extra_headers)
            extra_headers = {key.decode(): value.decode() for key, value in raw_extra_headers}
            turn_state = extra_headers["x-codex-turn-state"]
            websocket.send_text(json.dumps(first_payload))
            assert json.loads(websocket.receive_text())["type"] == "response.created"
            assert json.loads(websocket.receive_text())["type"] == "response.completed"

        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "x-codex-turn-state": turn_state,
            },
        ) as websocket:
            raw_extra_headers = cast(list[tuple[bytes, bytes]], websocket.extra_headers)
            extra_headers = {key.decode(): value.decode() for key, value in raw_extra_headers}
            assert extra_headers["x-codex-turn-state"] == turn_state
            websocket.send_text(json.dumps(echoed_full_resend_payload))
            assert json.loads(websocket.receive_text())["type"] == "response.created"
            assert json.loads(websocket.receive_text())["type"] == "response.completed"

    first_upstream_payload = json.loads(first_upstream.sent_text[0])
    second_upstream_payload = json.loads(second_upstream.sent_text[0])
    assert "previous_response_id" not in first_upstream_payload
    assert second_upstream_payload["previous_response_id"] == "resp_generated_anchor"
    assert second_upstream_payload["input"] == [second_input]
    selection_headers = [cast(dict[str, str], selection["headers"]) for selection in selections]
    assert "x-codex-turn-state" not in selection_headers[0]
    assert selection_headers[1]["x-codex-turn-state"] == turn_state


def test_backend_responses_websocket_goal_restart_retires_reused_socket_and_keeps_full_resend(
    app_instance,
    monkeypatch,
):
    def upstream_messages(response_id: str) -> list[_FakeUpstreamMessage]:
        return [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]

    owner_upstream = _FakeUpstreamWebSocket(upstream_messages("resp_goal_owner"))
    replacement_upstream = _FakeUpstreamWebSocket(upstream_messages("resp_goal_replacement"))
    upstreams = deque([owner_upstream, replacement_upstream])
    selections: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer external-token"
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            api_key,
            client_send_lock,
            websocket,
        )
        selections.append(
            {
                "headers": dict(headers),
                "sticky_key": sticky_key,
                "sticky_kind": sticky_kind,
                "abandon_unavailable_legacy_owner": (request_state.affinity_policy.abandon_unavailable_legacy_owner),
            }
        )
        account_id = "acct_goal_owner" if len(selections) == 1 else "acct_goal_replacement"
        return SimpleNamespace(id=account_id), upstreams.popleft()

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    first_input = {"role": "user", "content": [{"type": "input_text", "text": "first"}]}
    continued_input = {
        "role": "user",
        "content": [{"type": "input_text", "text": "continue the goal"}],
    }
    retained_output = {
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "first answer"}],
    }
    first_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "Work on the task.",
        "input": [first_input],
        "stream": True,
    }
    restart_payload = {
        **first_payload,
        "instructions": ('<codex_internal_context source="goal">\nContinue working toward the active thread goal.'),
        "input": [first_input, retained_output, continued_input],
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer external-token", "session_id": "goal-restart-direct"},
        ) as websocket:
            websocket.send_text(json.dumps(first_payload))
            assert json.loads(websocket.receive_text())["type"] == "response.created"
            assert json.loads(websocket.receive_text())["type"] == "response.completed"

            websocket.send_text(json.dumps(restart_payload))
            assert json.loads(websocket.receive_text())["type"] == "response.created"
            assert json.loads(websocket.receive_text())["type"] == "response.completed"

    assert len(selections) == 2
    assert selections[0]["abandon_unavailable_legacy_owner"] is False
    assert selections[1]["abandon_unavailable_legacy_owner"] is True
    assert "x-codex-turn-state" not in cast(dict[str, str], selections[1]["headers"])
    assert owner_upstream.closed is True
    assert len(owner_upstream.sent_text) == 1
    assert len(replacement_upstream.sent_text) == 1
    replacement_payload = json.loads(replacement_upstream.sent_text[0])
    assert "previous_response_id" not in replacement_payload
    assert replacement_payload["input"] == [first_input, retained_output, continued_input]


def test_backend_responses_websocket_reconnect_keeps_session_affinity_with_fresh_generated_turn_states(
    app_instance,
    monkeypatch,
):
    def upstream_messages(response_id: str) -> list[_FakeUpstreamMessage]:
        return [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]

    upstreams = deque(
        [
            _FakeUpstreamWebSocket(upstream_messages("resp_reconnect_one")),
            _FakeUpstreamWebSocket(upstream_messages("resp_reconnect_two")),
        ]
    )
    selections: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        assert authorization == "Bearer external-token"
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        selections.append({"headers": dict(headers), "key": sticky_key, "kind": sticky_kind})
        return SimpleNamespace(id=f"acct_reconnect_{len(selections)}"), upstreams.popleft()

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "reconnect"}]}],
        "stream": True,
    }
    turn_states: list[str] = []

    with TestClient(app_instance) as client:
        for _ in range(2):
            with client.websocket_connect(
                "/backend-api/codex/responses",
                headers={"Authorization": "Bearer external-token", "session_id": "session-reconnect"},
            ) as websocket:
                raw_extra_headers = cast(list[tuple[bytes, bytes]], websocket.extra_headers)
                extra_headers = {key.decode(): value.decode() for key, value in raw_extra_headers}
                turn_states.append(extra_headers["x-codex-turn-state"])
                websocket.send_text(json.dumps(request_payload))
                assert json.loads(websocket.receive_text())["type"] == "response.created"
                assert json.loads(websocket.receive_text())["type"] == "response.completed"

    assert turn_states[0] != turn_states[1]
    assert [selection["key"] for selection in selections] == [
        _codex_session_selection_key("session-reconnect"),
        _codex_session_selection_key("session-reconnect"),
    ]
    assert [selection["kind"] for selection in selections] == [
        proxy_module.StickySessionKind.CODEX_SESSION,
        proxy_module.StickySessionKind.CODEX_SESSION,
    ]
    assert all("x-codex-turn-state" not in cast(dict[str, str], selection["headers"]) for selection in selections)


def test_backend_responses_websocket_echoes_existing_turn_state_header(app_instance, monkeypatch):
    fake_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_existing_turn", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_existing_turn",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    seen: dict[str, object] = {}

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        assert authorization == "Bearer external-token"
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        seen["headers"] = dict(headers)
        seen["sticky_key"] = sticky_key
        seen["sticky_kind"] = sticky_kind
        return SimpleNamespace(id="acct_turn_state"), fake_upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_compact_turn_state_owner",
        AsyncMock(return_value="acct_turn_state"),
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
    }
    existing_turn_state = "turn_0123456789abcdef0123456789abcdef"

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "x-codex-turn-state": existing_turn_state,
                "session_id": "broader-session-id",
            },
        ) as websocket:
            raw_extra_headers = cast(list[tuple[bytes, bytes]], websocket.extra_headers)
            extra_headers = {key.decode(): value.decode() for key, value in raw_extra_headers}
            assert extra_headers["x-codex-turn-state"] == existing_turn_state
            websocket.send_text(json.dumps(request_payload))
            _ = json.loads(websocket.receive_text())
            _ = json.loads(websocket.receive_text())

    seen_headers = cast(dict[str, str], seen["headers"])
    assert seen_headers["x-codex-turn-state"] == existing_turn_state
    assert seen["sticky_key"] == existing_turn_state
    assert seen["sticky_kind"] == proxy_module.StickySessionKind.CODEX_SESSION


def test_v1_responses_websocket_reuses_upstream_for_sequential_requests(app_instance, monkeypatch):
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.created", "response": {"id": "resp_ws_first", "status": "in_progress"}},
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_ws_first",
                                "status": "completed",
                                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.created", "response": {"id": "resp_ws_second", "status": "in_progress"}},
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_ws_second",
                                "status": "completed",
                                "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    connect_calls: list[dict[str, object]] = []
    dispatch_owner_snapshots: list[tuple[str | None, str | None]] = []
    original_bind_dispatch_owner = websocket_mixin_module._bind_websocket_request_dispatch_owner

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del self, headers, request_state, api_key, client_send_lock, websocket
        connect_calls.append(
            {
                "sticky_key": sticky_key,
                "sticky_kind": sticky_kind,
                "reallocate_sticky": reallocate_sticky,
                "sticky_max_age_seconds": sticky_max_age_seconds,
                "prefer_earlier_reset": prefer_earlier_reset,
                "routing_strategy": routing_strategy,
                "model": model,
            }
        )
        return SimpleNamespace(id="acct_ws_proxy_owner"), first_upstream

    def capture_dispatch_owner(*args, **kwargs):
        bound = original_bind_dispatch_owner(*args, **kwargs)
        request_state = args[0] if args else kwargs["request_state"]
        dispatch_owner_snapshots.append(
            (
                request_state.preferred_account_id,
                request_state.replay_required_account_id,
            )
        )
        return bound

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)
    monkeypatch.setattr(
        websocket_mixin_module,
        "_bind_websocket_request_dispatch_owner",
        capture_dispatch_owner,
    )

    first_request = {
        "type": "response.create",
        "model": "gpt-5.4",
        "input": "first",
        "promptCacheKey": "thread_a",
        "service_tier": "priority",
        "stream": True,
    }
    second_request = {
        "type": "response.create",
        "model": "gpt-5.5",
        "input": "second",
        "account_bound_probe": "owner-bound",
        "promptCacheKey": "thread_b",
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            websocket.send_text(json.dumps(first_request))
            first_events = [json.loads(websocket.receive_text()) for _ in range(2)]

            websocket.send_text(json.dumps(second_request))
            second_events = [json.loads(websocket.receive_text()) for _ in range(2)]

    assert [event["type"] for event in first_events] == ["response.created", "response.completed"]
    assert [event["type"] for event in second_events] == ["response.created", "response.completed"]
    assert len(connect_calls) == 1
    assert connect_calls[0]["sticky_key"] == "thread_a"
    assert connect_calls[0]["sticky_kind"] == proxy_module.StickySessionKind.PROMPT_CACHE
    assert connect_calls[0]["model"] == "gpt-5.4"
    assert dispatch_owner_snapshots == [
        (None, None),
        ("acct_ws_proxy_owner", "acct_ws_proxy_owner"),
    ]
    _assert_upstream_payloads(
        first_upstream.sent_text,
        [
            {
                "model": "gpt-5.4",
                "instructions": "",
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "first"}]}],
                "service_tier": "priority",
                "store": False,
                "include": [],
                "prompt_cache_key": "thread_a",
                "type": "response.create",
            },
            {
                "model": "gpt-5.5",
                "instructions": "",
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "second"}]}],
                "account_bound_probe": "owner-bound",
                "store": False,
                "include": [],
                "prompt_cache_key": "thread_b",
                "type": "response.create",
            },
        ],
    )


def _install_pinned_websocket(
    monkeypatch: pytest.MonkeyPatch,
    *,
    account: object,
    upstreams: Callable[[], object],
    **settings_overrides: object,
) -> None:
    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings(**settings_overrides)

    async def allow(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_connect_proxy_websocket(self, headers, **kwargs):
        del self, headers, kwargs
        return account, upstreams()

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)


@pytest.mark.parametrize(
    ("blocked_state", "expected_error_code", "reauth_expiry_offset"),
    [
        (AccountUsageLimitState.REACHED, "account_usage_limit_reached", None),
        (None, "preferred_account_unavailable", None),
        (AccountUsageLimitState.AVAILABLE, None, 60),
        (AccountUsageLimitState.AVAILABLE, "preferred_account_unavailable", -60),
        (AccountUsageLimitState.REACHED, "account_usage_limit_reached", 60),
    ],
)
def test_v1_responses_websocket_revalidates_account_before_each_request(
    app_instance,
    monkeypatch,
    blocked_state,
    expected_error_code,
    reauth_expiry_offset,
):
    upstream = _SequencedUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_first", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_first",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ],
        deferred_message_batches=[
            [],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.created", "response": {"id": "resp_ws_second", "status": "in_progress"}},
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_ws_second",
                                "status": "completed",
                                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    token_payload = base64.urlsafe_b64encode(
        json.dumps({"exp": int(time.time()) + (reauth_expiry_offset or 60)}).encode()
    ).rstrip(b"=")
    account = SimpleNamespace(
        id="acct_ws_usage_limit",
        access_token_encrypted=TokenEncryptor().encrypt(f"e30.{token_payload.decode()}."),
    )
    usage_limit_state = AccountUsageLimitState.DISABLED
    owner_status = AccountStatus.ACTIVE

    async def authorize_account_fresh(self, account_id):
        del self
        assert account_id == account.id
        if usage_limit_state is None:
            return OwnerAuthorization(OwnerAuthorizationKind.OWNER_UNAVAILABLE)
        return OwnerAuthorization(
            OwnerAuthorizationKind.USAGE_POLICY_BLOCKED
            if usage_limit_state.blocks_account_use
            else OwnerAuthorizationKind.ALLOWED,
            usage_limit_state,
            owner_status=owner_status,
        )

    _install_pinned_websocket(monkeypatch, account=account, upstreams=lambda: upstream)
    monkeypatch.setattr(proxy_module.LoadBalancer, "authorize_account_fresh", authorize_account_fresh)

    request = {"type": "response.create", "model": "gpt-5.4", "input": "turn", "stream": True}
    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            websocket.send_text(json.dumps(request))
            first_events = [json.loads(websocket.receive_text()) for _ in range(2)]

            usage_limit_state = blocked_state
            if reauth_expiry_offset is not None:
                owner_status = AccountStatus.REAUTH_REQUIRED
            websocket.send_text(json.dumps(request))
            second_event_count = 2 if expected_error_code is None else 1
            second_events = [json.loads(websocket.receive_text()) for _ in range(second_event_count)]

    assert [event["type"] for event in first_events] == ["response.created", "response.completed"]
    if expected_error_code is None:
        assert [event["type"] for event in second_events] == ["response.created", "response.completed"]
        assert len(upstream.sent_text) == 2
    else:
        assert second_events[0]["type"] == "response.failed"
        assert second_events[0]["response"]["error"]["code"] == expected_error_code
        assert len(upstream.sent_text) == 1


@pytest.mark.parametrize(
    ("second_check", "expected_error_code"),
    [
        (AccountUsageLimitState.REACHED, "account_usage_limit_reached"),
        (None, "account_usage_limit_authorization_failed"),
    ],
)
@pytest.mark.parametrize(("block_phase", "create_limit"), [("before", 1), ("before", 4), ("during", 4)])
def test_v1_responses_websocket_usage_limit_revalidation_rejects_only_new_request(
    app_instance,
    monkeypatch,
    second_check,
    expected_error_code,
    create_limit,
    block_phase,
) -> None:
    release_first_response = threading.Event()

    class _OverlappingUpstreamWebSocket(_FakeUpstreamWebSocket):
        def __init__(self) -> None:
            super().__init__([])
            self._receive_count = 0

        async def receive(self) -> _FakeUpstreamMessage:
            self._receive_count += 1
            if self._receive_count == 1:
                return _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.created", "response": {"id": "resp_ws_first", "status": "in_progress"}},
                        separators=(",", ":"),
                    ),
                )
            if self._receive_count > 2:
                await asyncio.to_thread(self.closed_event.wait)
                return _FakeUpstreamMessage("close", close_code=1000)
            await asyncio.to_thread(release_first_response.wait)
            return _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_first",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            )

    upstream = _OverlappingUpstreamWebSocket()
    account = SimpleNamespace(id="acct_ws_usage_limit_read_failure")
    policy_blocked = False
    failure_logs: list[dict[str, object]] = []
    released_create_leases: list[object] = []
    original_release_create_lease = proxy_module.LoadBalancer.release_account_lease
    original_acquire_create_lease = proxy_module.ProxyService._acquire_account_response_create_lease_or_overload

    async def acquire_create_lease(self, **kwargs):
        nonlocal policy_blocked
        if create_limit == 1 and upstream.sent_text:
            raise proxy_module.ProxyResponseError(
                503,
                proxy_module.openai_error(
                    "account_response_create_cap", "Account response-create cap reached", error_type="server_error"
                ),
            )
        lease = await original_acquire_create_lease(self, **kwargs)
        if upstream.sent_text and block_phase == "during":
            policy_blocked = True
        return lease

    async def authorize_account_fresh(self, account_id):
        del self
        assert account_id == account.id
        if policy_blocked:
            if second_check is None:
                return OwnerAuthorization(OwnerAuthorizationKind.AUTHORIZATION_FAILED)
            return OwnerAuthorization(OwnerAuthorizationKind.USAGE_POLICY_BLOCKED, second_check)
        return OwnerAuthorization(OwnerAuthorizationKind.ALLOWED, AccountUsageLimitState.DISABLED)

    async def record_connect_failure(self, **kwargs):
        del self
        failure_logs.append(kwargs)

    async def track_release_create_lease(self, lease):
        await original_release_create_lease(self, lease)
        if lease is not None and lease.kind == "response_create":
            released_create_leases.append(lease)

    _install_pinned_websocket(
        monkeypatch,
        account=account,
        upstreams=lambda: upstream,
        proxy_account_response_create_limit=create_limit,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService, "_acquire_account_response_create_lease_or_overload", acquire_create_lease
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_write_websocket_connect_failure", record_connect_failure)
    monkeypatch.setattr(
        proxy_module.LoadBalancer,
        "release_account_lease",
        track_release_create_lease,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "authorize_account_fresh", authorize_account_fresh)

    request = {"type": "response.create", "model": "gpt-5.4", "input": "turn", "stream": True}
    try:
        with TestClient(app_instance) as client:
            with client.websocket_connect("/v1/responses") as websocket:
                websocket.send_text(json.dumps(request))
                first_created = json.loads(websocket.receive_text())

                released_before_rejection = len(released_create_leases)
                policy_blocked = block_phase == "before"
                websocket.send_text(json.dumps(request))
                rejected = json.loads(websocket.receive_text())

                try:
                    assert first_created["type"] == "response.created"
                    assert rejected["type"] == "response.failed"
                    assert rejected["response"]["error"]["code"] == expected_error_code
                    assert len(upstream.sent_text) == 1
                    assert upstream.closed is False
                    assert failure_logs[-1]["error_code"] == expected_error_code
                    assert failure_logs[-1]["account_id"] == account.id
                    assert len(released_create_leases) == released_before_rejection + (block_phase == "during")

                finally:
                    release_first_response.set()
                first_completed = json.loads(websocket.receive_text())
                assert first_completed["type"] == "response.completed"
                assert first_completed["response"]["id"] == "resp_ws_first"
    finally:
        release_first_response.set()


def test_v1_responses_websocket_owner_authorization_timeout_fails_frame(app_instance, monkeypatch) -> None:
    upstream = _FakeUpstreamWebSocket([])
    account = SimpleNamespace(id="acct_ws_auth_timeout")

    async def stalled_authorization(self, account_id):
        del self
        assert account_id == account.id
        await asyncio.Event().wait()

    _install_pinned_websocket(monkeypatch, account=account, upstreams=lambda: upstream)
    monkeypatch.setattr(proxy_module.LoadBalancer, "authorize_account_fresh", stalled_authorization)
    monkeypatch.setattr(websocket_mixin_module, "_WEBSOCKET_OWNER_AUTHORIZATION_TIMEOUT_SECONDS", 0.01)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            websocket.send_text(json.dumps(_websocket_response_create("timeout")))
            failed = json.loads(websocket.receive_text())

    assert failed["type"] == "response.failed"
    assert failed["response"]["error"]["code"] == "account_usage_limit_authorization_failed"
    assert upstream.sent_text == []


@pytest.mark.parametrize("stall_phase", ["initial_authorization", "lease", "final_authorization"])
@pytest.mark.parametrize("denied", [False, True])
def test_v1_responses_websocket_expiry_during_owner_authorization_does_not_dispatch(
    app_instance,
    monkeypatch,
    stall_phase,
    denied,
) -> None:
    release_authorization = threading.Event()
    final_authorization_started = threading.Event()

    class _ClosingSequencedUpstreamWebSocket(_SequencedUpstreamWebSocket):
        async def receive(self) -> _FakeUpstreamMessage:
            while not self.closed_event.is_set():
                try:
                    return await asyncio.wait_for(super().receive(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass
            return _FakeUpstreamMessage("close", close_code=1000)

    upstream = _ClosingSequencedUpstreamWebSocket(
        [], deferred_message_batches=[_websocket_response_batch("resp_ws_after_expiry")]
    )
    account = SimpleNamespace(id="acct_ws_expired_before_dispatch")
    authorization_calls = 0
    terminal_errors: list[str] = []
    acquired_leases = []
    released_leases = []
    failure_logs = []
    original_acquire = proxy_module.ProxyService._acquire_account_response_create_lease_or_overload
    original_release = proxy_module.LoadBalancer.release_account_lease
    original_emit_error = proxy_module.ProxyService._emit_websocket_terminal_error

    async def authorize_account_fresh(self, account_id):
        nonlocal authorization_calls
        del self
        assert account_id == account.id
        authorization_calls += 1
        if authorization_calls == (1 if stall_phase == "initial_authorization" else 2):
            if stall_phase != "lease":
                final_authorization_started.set()
                await asyncio.to_thread(release_authorization.wait)
            if denied:
                return OwnerAuthorization(OwnerAuthorizationKind.USAGE_POLICY_BLOCKED, AccountUsageLimitState.REACHED)
        return OwnerAuthorization(OwnerAuthorizationKind.ALLOWED, AccountUsageLimitState.DISABLED)

    async def acquire_create_lease(self, **kwargs):
        if stall_phase == "lease" and not acquired_leases:
            final_authorization_started.set()
            await asyncio.to_thread(release_authorization.wait)
        lease = await original_acquire(self, **kwargs)
        acquired_leases.append(lease)
        return lease

    async def release_create_lease(self, lease):
        if lease is not None:
            released_leases.append(lease)
        await original_release(self, lease)

    async def record_failure(self, **kwargs):
        failure_logs.append(kwargs)

    async def record_terminal_error(self, websocket, **kwargs):
        terminal_errors.append(kwargs["error_code"])
        await original_emit_error(self, websocket, **kwargs)

    _install_pinned_websocket(
        monkeypatch,
        account=account,
        upstreams=lambda: upstream,
        proxy_request_budget_seconds=0.05,
        stream_idle_timeout_seconds=1.0,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "authorize_account_fresh", authorize_account_fresh)
    monkeypatch.setattr(proxy_module.ProxyService, "_emit_websocket_terminal_error", record_terminal_error)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_websocket_connect_failure", record_failure)
    monkeypatch.setattr(
        proxy_module.ProxyService, "_acquire_account_response_create_lease_or_overload", acquire_create_lease
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "release_account_lease", release_create_lease)
    monkeypatch.setattr(proxy_module, "_stream_request_budget_seconds", lambda _settings, *, request_transport: 0.05)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            try:
                websocket.send_text(json.dumps(_websocket_response_create("expired")))
                assert final_authorization_started.wait(timeout=2)
                expired = json.loads(websocket.receive_text())
                assert expired["type"] == "response.failed"
                assert expired["response"]["error"]["code"] == "upstream_request_timeout"
                release_authorization.set()

                websocket.send_text(json.dumps(_websocket_response_create("next")))
                events = [json.loads(websocket.receive_text()) for _ in range(2)]
                assert [event["type"] for event in events] == ["response.created", "response.completed"]
            finally:
                release_authorization.set()
                upstream.closed_event.set()

    assert len(upstream.sent_text) == 1
    assert _without_installation_metadata(json.loads(upstream.sent_text[0]))["input"][0]["content"][0]["text"] == "next"
    assert terminal_errors == ["upstream_request_timeout"]
    assert failure_logs == []
    assert acquired_leases
    assert sorted(lease.lease_id for lease in released_leases) == sorted(lease.lease_id for lease in acquired_leases)


def test_v1_responses_websocket_reconnects_when_owner_auth_outlives_socket(app_instance, monkeypatch) -> None:
    close_first = threading.Event()

    class _ClosingUpstreamWebSocket(_FakeUpstreamWebSocket):
        async def receive(self) -> _FakeUpstreamMessage:
            closed = await asyncio.to_thread(close_first.wait, 5)
            assert closed, "the test must request upstream closure"
            return _FakeUpstreamMessage("close", close_code=1000)

    first_upstream = _ClosingUpstreamWebSocket([])
    second_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_websocket_response_batch("resp_ws_reconnected_after_auth")],
    )
    upstreams = deque([first_upstream, second_upstream])
    account = SimpleNamespace(id="acct_ws_auth_reconnect")
    authorization_calls = 0

    async def authorize_account_fresh(self, account_id):
        nonlocal authorization_calls
        del self
        assert account_id == account.id
        authorization_calls += 1
        if authorization_calls == 2:
            close_first.set()
            closed = await asyncio.to_thread(first_upstream.closed_event.wait, 2)
            assert closed, "the proxy must retire the first upstream while owner authorization is pending"
        return OwnerAuthorization(OwnerAuthorizationKind.ALLOWED, AccountUsageLimitState.DISABLED)

    _install_pinned_websocket(monkeypatch, account=account, upstreams=upstreams.popleft)
    monkeypatch.setattr(proxy_module.LoadBalancer, "authorize_account_fresh", authorize_account_fresh)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            try:
                websocket.send_text(json.dumps(_websocket_response_create("reconnect after auth")))
                for expected_type in ("response.created", "response.completed"):
                    assert json.loads(websocket.receive_text())["type"] == expected_type
            finally:
                close_first.set()
                first_upstream.closed_event.set()

    assert first_upstream.sent_text == []
    assert len(second_upstream.sent_text) == 1
    assert authorization_calls >= 3


def test_v1_responses_websocket_archives_multiplexed_upstream_frames_by_response_id(app_instance, monkeypatch):
    fake_upstream = _SequencedUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_first", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
        ],
        deferred_message_batches=[
            [],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.created", "response": {"id": "resp_ws_second", "status": "in_progress"}},
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_ws_second",
                                "status": "completed",
                                "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_ws_first",
                                "status": "completed",
                                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_proxy"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    first_request = {
        "type": "response.create",
        "model": "gpt-5.4",
        "input": "first",
        "promptCacheKey": "thread_a",
        "stream": True,
    }
    second_request = {
        "type": "response.create",
        "model": "gpt-5.5",
        "input": "second",
        "promptCacheKey": "thread_b",
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            websocket.send_text(json.dumps(first_request))
            first_created = json.loads(websocket.receive_text())
            websocket.send_text(json.dumps(second_request))
            second_created = json.loads(websocket.receive_text())
            second_completed = json.loads(websocket.receive_text())
            first_completed = json.loads(websocket.receive_text())

    assert first_created["response"]["id"] == "resp_ws_first"
    assert second_created["response"]["id"] == "resp_ws_second"
    assert second_completed["response"]["id"] == "resp_ws_second"
    assert first_completed["response"]["id"] == "resp_ws_first"

    first_archive_request_id, second_archive_request_id = fake_upstream.sent_text_request_ids
    assert first_archive_request_id is not None
    assert second_archive_request_id is not None
    assert fake_upstream.archived_receive_request_ids == [
        first_archive_request_id,
        second_archive_request_id,
        second_archive_request_id,
        first_archive_request_id,
    ]

    logs_by_request_id = {cast(str, log["request_id"]): log for log in log_calls}
    assert logs_by_request_id["resp_ws_first"]["archive_request_id"] == first_archive_request_id
    assert logs_by_request_id["resp_ws_second"]["archive_request_id"] == second_archive_request_id


def test_v1_responses_websocket_accepts_and_reuses_generated_turn_state(app_instance, monkeypatch):
    fake_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_v1_turn_state", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_v1_turn_state",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    seen: dict[str, object] = {}

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        seen["headers"] = dict(headers)
        seen["sticky_key"] = sticky_key
        seen["sticky_kind"] = sticky_kind
        return SimpleNamespace(id="acct_v1_turn_state"), fake_upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "input": "hi",
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            raw_extra_headers = cast(list[tuple[bytes, bytes]], websocket.extra_headers)
            extra_headers = {key.decode(): value.decode() for key, value in raw_extra_headers}
            turn_state = extra_headers["x-codex-turn-state"]
            websocket.send_text(json.dumps(request_payload))
            created = json.loads(websocket.receive_text())
            assert created["type"] == "response.created"
            _ = json.loads(websocket.receive_text())

    seen_headers = cast(dict[str, str], seen["headers"])
    assert turn_state
    assert "x-codex-turn-state" not in seen_headers
    assert seen["sticky_key"] != turn_state
    assert seen["sticky_kind"] == proxy_module.StickySessionKind.PROMPT_CACHE


@pytest.mark.parametrize("route", ["/backend-api/codex/responses", "/v1/responses"])
def test_responses_websocket_compaction_accepts_unregistered_synthetic_turn_state(
    app_instance,
    monkeypatch,
    route,
):
    """A generated marker remains compatible after local continuity eviction.

    The first handshake issues a marker, then clearing the bounded local cache
    models eviction, restart, or a reconnect landing on another replica. The
    echoed marker is therefore unregistered when the compact continuation
    arrives and must still use the sole-candidate compatibility path.
    """
    from app.dependencies import get_proxy_service_for_app

    account = Account(id="acct_v1_turn_state_reconnect")
    upstream = _FakeUpstreamWebSocket(_websocket_response_batch("resp_v1_turn_state_reconnect"))
    candidate_lookups: list[Collection[str] | None] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        del request
        return None

    async def no_previous_response_owner(self, **kwargs):
        del self, kwargs
        return None

    async def no_turn_state_owner(self, *, turn_state, api_key, fail_on_missing):
        del self, api_key
        assert turn_state.startswith("turn_")
        assert len(turn_state) == len("turn_") + 32
        assert fail_on_missing is False
        return None

    async def one_candidate(
        self: proxy_module.LoadBalancer, *, account_ids: Collection[str] | None = None
    ) -> tuple[Account, ...]:
        del self
        candidate_lookups.append(account_ids)
        return (account,)

    async def connect_subscription_upstream(self, *args, request_state, **kwargs):
        del self, args, kwargs
        assert request_state.preferred_account_id == account.id
        return account, upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        no_previous_response_owner,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_compact_turn_state_owner",
        no_turn_state_owner,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "list_continuity_owner_candidates", one_candidate)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_connect_proxy_websocket",
        connect_subscription_upstream,
    )

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"type": "compaction_trigger"}],
        "previous_response_id": "resp_v1_unresolved_owner",
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(route) as initial_websocket:
            accepted_headers = {
                key.decode(): value.decode()
                for key, value in cast(list[tuple[bytes, bytes]], initial_websocket.extra_headers)
            }
            turn_state = accepted_headers["x-codex-turn-state"]

        # The follow-up intentionally lands without the process-local state
        # that the first handshake may have created.
        get_proxy_service_for_app(app_instance)._websocket_continuity_index.clear()

        with client.websocket_connect(
            route,
            headers={"x-codex-turn-state": turn_state},
        ) as reconnect_websocket:
            accepted_headers = {
                key.decode(): value.decode()
                for key, value in cast(list[tuple[bytes, bytes]], reconnect_websocket.extra_headers)
            }
            assert accepted_headers["x-codex-turn-state"] == turn_state
            reconnect_websocket.send_text(json.dumps(request_payload))
            created = json.loads(reconnect_websocket.receive_text())
            completed = json.loads(reconnect_websocket.receive_text())

    assert created["type"] == "response.created"
    assert completed["type"] == "response.completed"
    assert candidate_lookups == [None]
    assert json.loads(upstream.sent_text[0])["previous_response_id"] == "resp_v1_unresolved_owner"


@pytest.mark.parametrize("route", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize("blank_turn_state", ["", "   "])
def test_responses_websocket_blank_turn_state_is_client_input(
    app_instance,
    monkeypatch,
    route,
    blank_turn_state,
):
    account = Account(id="acct_blank_turn_state_fallback")
    upstream = _FakeUpstreamWebSocket(_websocket_response_batch("resp_blank_turn_state_unexpected"))
    candidate_lookups: list[Collection[str] | None] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        del request
        return None

    async def no_previous_response_owner(self, **kwargs):
        del self, kwargs
        return None

    async def no_source_owner(model, api_key, *, raw_model=None):
        del model, api_key, raw_model
        return ResponsesModelSourceOwnership.NOT_SOURCE_OWNED

    async def one_candidate(
        self: proxy_module.LoadBalancer, *, account_ids: Collection[str] | None = None
    ) -> tuple[Account, ...]:
        del self
        candidate_lookups.append(account_ids)
        return (account,)

    async def connect_subscription_upstream(self, *args, request_state, **kwargs):
        del self, args, request_state, kwargs
        return account, upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        no_previous_response_owner,
    )
    monkeypatch.setattr(websocket_mixin_module, "resolve_responses_model_source_ownership", no_source_owner)
    monkeypatch.setattr(proxy_module.LoadBalancer, "list_continuity_owner_candidates", one_candidate)
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", connect_subscription_upstream)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "continue",
        "input": [{"type": "input_text", "text": "next"}],
        "previous_response_id": "resp_blank_turn_state_owner_miss",
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(route, headers={"x-codex-turn-state": blank_turn_state}) as websocket:
            websocket.send_text(json.dumps(request_payload))
            error = json.loads(websocket.receive_text())

    assert error["type"] == "response.failed"
    assert error["response"]["error"]["code"] == "previous_response_owner_unavailable"
    assert candidate_lookups == []


def test_v1_responses_websocket_normalizes_payload_before_forwarding(app_instance, monkeypatch):
    upstream_messages = [
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {"type": "response.created", "response": {"id": "resp_ws_v1", "status": "in_progress"}},
                separators=(",", ":"),
            ),
        ),
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_ws_v1",
                        "status": "completed",
                        "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
                    },
                },
                separators=(",", ":"),
            ),
        ),
    ]
    fake_upstream = _FakeUpstreamWebSocket(upstream_messages)
    seen: dict[str, object] = {}

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del self, headers, request_state, api_key, client_send_lock, websocket
        seen["sticky_key"] = sticky_key
        seen["sticky_kind"] = sticky_kind
        seen["reallocate_sticky"] = reallocate_sticky
        seen["sticky_max_age_seconds"] = sticky_max_age_seconds
        seen["prefer_earlier_reset"] = prefer_earlier_reset
        seen["prefer_earlier_reset_window"] = prefer_earlier_reset_window
        seen["routing_strategy"] = routing_strategy
        seen["model"] = model
        return SimpleNamespace(id="acct_ws_proxy_v1"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "input": "cache me",
        "promptCacheKey": "thread_alias",
        "promptCacheRetention": "12h",
        "tools": [{"type": "web_search_preview"}],
        "service_tier": "priority",
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            first = json.loads(websocket.receive_text())
            second = json.loads(websocket.receive_text())

    assert first["type"] == "response.created"
    assert second["type"] == "response.completed"
    assert seen["sticky_key"] == "thread_alias"
    assert seen["sticky_kind"] == proxy_module.StickySessionKind.PROMPT_CACHE
    assert seen["reallocate_sticky"] is False
    assert seen["sticky_max_age_seconds"] == 300
    assert seen["prefer_earlier_reset_window"] == "secondary"
    assert seen["model"] == "gpt-5.4"
    _assert_upstream_payloads(
        fake_upstream.sent_text,
        [
            {
                "model": "gpt-5.4",
                "instructions": "",
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "cache me"}]}],
                "tools": [{"type": "web_search"}],
                "service_tier": "priority",
                "store": False,
                "include": [],
                "prompt_cache_key": "thread_alias",
                "type": "response.create",
            }
        ],
    )


def test_v1_responses_websocket_rejects_invalid_payload_before_connect(app_instance, monkeypatch):
    called = {"connect": False}

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fail_connect_proxy_websocket(*args, **kwargs):
        del args, kwargs
        called["connect"] = True
        raise AssertionError("invalid websocket payload must not open upstream")

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fail_connect_proxy_websocket)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hi",
                        "truncation": "middle",
                    }
                )
            )
            json.loads(websocket.receive_text())

    assert called["connect"] is False


def test_backend_responses_websocket_forwards_previous_response_id(app_instance, monkeypatch):
    fake_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_prev", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.completed", "response": {"id": "resp_ws_prev", "status": "completed"}},
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    seen: dict[str, object] = {}

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
        reallocate_sticky=False,
        sticky_max_age_seconds=None,
    ):
        del self, sticky_key, sticky_kind, prefer_earlier_reset, routing_strategy, model
        del request_state, api_key, client_send_lock, websocket, reallocate_sticky, sticky_max_age_seconds
        seen["headers"] = dict(headers)
        return SimpleNamespace(id="acct_ws_prev"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del self, previous_response_id, api_key, session_id, surface, request_state
        return "acct_ws_prev"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "previous_response_id": "resp_prev_123",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "session_id": "thread-ws-prev-1",
                "openai-beta": "responses_websockets=2026-02-06",
            },
        ) as websocket:
            websocket.send_text(json.dumps(request_payload))
            first = json.loads(websocket.receive_text())
            second = json.loads(websocket.receive_text())

    assert first["type"] == "response.created"
    assert second["type"] == "response.completed"
    _assert_upstream_payloads(
        fake_upstream.sent_text,
        [
            {
                "model": "gpt-5.4",
                "instructions": "",
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
                "store": False,
                "include": [],
                "previous_response_id": "resp_prev_123",
                "type": "response.create",
            }
        ],
    )


def test_backend_responses_websocket_injects_interrupted_custom_tool_output_on_followup(app_instance, monkeypatch):
    fake_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_custom_interrupt", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.output_item.done",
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
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_ws_custom_interrupt",
                                "status": "completed",
                                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_custom_followup", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_ws_custom_followup",
                                "status": "completed",
                                "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
        reallocate_sticky=False,
        sticky_max_age_seconds=None,
    ):
        del self, sticky_key, sticky_kind, prefer_earlier_reset, routing_strategy, model
        del request_state, api_key, client_send_lock, websocket, reallocate_sticky, sticky_max_age_seconds
        del headers
        return SimpleNamespace(id="acct_ws_custom_interrupt"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    first_user_message = {"role": "user", "content": [{"type": "input_text", "text": "run the shell tool"}]}
    interrupted_user_message = {
        "role": "user",
        "content": [
            {
                "type": "input_text",
                "text": "<turn_aborted>\nThe user interrupted the previous turn on purpose.\n</turn_aborted>",
            }
        ],
    }
    first_request = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [first_user_message],
        "stream": True,
    }
    followup_request = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "previous_response_id": "resp_ws_custom_interrupt",
        "input": [interrupted_user_message],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "session_id": "thread-ws-custom-interrupt-1",
                "openai-beta": "responses_websockets=2026-02-06",
            },
        ) as websocket:
            websocket.send_text(json.dumps(first_request))
            first_events = [json.loads(websocket.receive_text()) for _ in range(3)]

            websocket.send_text(json.dumps(followup_request))
            second_events = [json.loads(websocket.receive_text()) for _ in range(2)]

    assert [event["type"] for event in first_events] == [
        "response.created",
        "response.output_item.done",
        "response.completed",
    ]
    assert [event["type"] for event in second_events] == ["response.created", "response.completed"]
    interrupted_tool_output = (
        "Tool call was not executed because the previous turn was interrupted before tool output was available."
    )
    _assert_upstream_payloads(
        fake_upstream.sent_text,
        [
            {
                "model": "gpt-5.4",
                "instructions": "",
                "input": [first_user_message],
                "store": False,
                "include": [],
                "type": "response.create",
            },
            {
                "model": "gpt-5.4",
                "instructions": "",
                "input": [
                    {
                        "type": "custom_tool_call_output",
                        "call_id": "call_custom_shell",
                        "output": interrupted_tool_output,
                    },
                    interrupted_user_message,
                ],
                "store": False,
                "include": [],
                "previous_response_id": "resp_ws_custom_interrupt",
                "type": "response.create",
            },
        ],
    )


@pytest.mark.parametrize(
    ("case_id", "first_input", "expected_first_upstream_input"),
    [
        # String inputs are normalized to a single user message at request
        # validation, so the continuity anchor sees a one-item list.
        (
            "str",
            "run the shell tool",
            [{"role": "user", "content": [{"type": "input_text", "text": "run the shell tool"}]}],
        ),
        # An empty input list is the valid Responses shape that leaves
        # input_item_count at 0; the completed turn's continuity anchor and
        # pending tool-call metadata must survive it.
        ("empty", [], []),
    ],
)
def test_backend_responses_websocket_injects_interrupted_custom_tool_output_after_unfingerprinted_input_turn(
    app_instance,
    monkeypatch,
    case_id,
    first_input,
    expected_first_upstream_input,
):
    # The completed turn's continuity anchor and pending tool-call metadata
    # must survive input shapes that do not produce a prefix fingerprint so
    # the anchored follow-up still receives the synthetic interrupted output.
    first_response_id = f"resp_ws_custom_interrupt_{case_id}"
    followup_response_id = f"resp_ws_custom_followup_{case_id}"
    pending_call_id = f"call_custom_shell_{case_id}"
    fake_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": first_response_id, "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.output_item.done",
                            "item": {
                                "id": f"ctc_shell_{case_id}",
                                "type": "custom_tool_call",
                                "status": "completed",
                                "call_id": pending_call_id,
                                "name": "shell",
                                "input": "pwd",
                            },
                            "output_index": 0,
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": first_response_id,
                                "status": "completed",
                                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": followup_response_id, "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": followup_response_id,
                                "status": "completed",
                                "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
        reallocate_sticky=False,
        sticky_max_age_seconds=None,
    ):
        del self, sticky_key, sticky_kind, prefer_earlier_reset, routing_strategy, model
        del request_state, api_key, client_send_lock, websocket, reallocate_sticky, sticky_max_age_seconds
        del headers
        return SimpleNamespace(id=f"acct_ws_custom_interrupt_{case_id}"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    interrupted_user_message = {
        "role": "user",
        "content": [
            {
                "type": "input_text",
                "text": "<turn_aborted>\nThe user interrupted the previous turn on purpose.\n</turn_aborted>",
            }
        ],
    }
    first_request = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": first_input,
        "stream": True,
    }
    followup_request = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "previous_response_id": first_response_id,
        "input": [interrupted_user_message],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "session_id": f"thread-ws-custom-interrupt-{case_id}-1",
                "openai-beta": "responses_websockets=2026-02-06",
            },
        ) as websocket:
            websocket.send_text(json.dumps(first_request))
            first_events = [json.loads(websocket.receive_text()) for _ in range(3)]

            websocket.send_text(json.dumps(followup_request))
            second_events = [json.loads(websocket.receive_text()) for _ in range(2)]

    assert [event["type"] for event in first_events] == [
        "response.created",
        "response.output_item.done",
        "response.completed",
    ]
    assert [event["type"] for event in second_events] == ["response.created", "response.completed"]
    interrupted_tool_output = (
        "Tool call was not executed because the previous turn was interrupted before tool output was available."
    )
    _assert_upstream_payloads(
        fake_upstream.sent_text,
        [
            {
                "model": "gpt-5.4",
                "instructions": "",
                "input": expected_first_upstream_input,
                "store": False,
                "include": [],
                "type": "response.create",
            },
            {
                "model": "gpt-5.4",
                "instructions": "",
                "input": [
                    {
                        "type": "custom_tool_call_output",
                        "call_id": pending_call_id,
                        "output": interrupted_tool_output,
                    },
                    interrupted_user_message,
                ],
                "store": False,
                "include": [],
                "previous_response_id": first_response_id,
                "type": "response.create",
            },
        ],
    )


@pytest.mark.parametrize(
    ("tool_search_output_call_id", "reverse_search_outputs"),
    [
        pytest.param(None, False, id="function-call"),
        pytest.param("call_ws_tool_search", False, id="matching-tool-search-pair"),
        pytest.param("call_other_tool_search", False, id="mismatched-tool-search-pair"),
        pytest.param("call_ws_tool_search", True, id="misordered-search-outputs-across-prefix"),
    ],
)
def test_backend_responses_websocket_trims_replayed_tool_call_items_with_previous_response_id(
    app_instance,
    monkeypatch,
    tool_search_output_call_id,
    reverse_search_outputs,
):
    fake_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_tool_output", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.completed", "response": {"id": "resp_ws_tool_output", "status": "completed"}},
                    separators=(",", ":"),
                ),
            ),
        ]
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
        reallocate_sticky=False,
        sticky_max_age_seconds=None,
    ):
        del self, headers, sticky_key, sticky_kind, prefer_earlier_reset, routing_strategy, model
        del request_state, api_key, client_send_lock, websocket, reallocate_sticky, sticky_max_age_seconds
        return SimpleNamespace(id="acct_ws_tool_output"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del self, previous_response_id, api_key, session_id, surface, request_state
        return "acct_ws_tool_output"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    if tool_search_output_call_id is None:
        request_input_items = [
            {"type": "reasoning", "summary": []},
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "running command"}],
            },
            {
                "type": "function_call",
                "call_id": "call_repeat",
                "name": "exec_command",
                "arguments": '{"cmd":"date"}',
            },
            {
                "type": "function_call_output",
                "call_id": "call_repeat",
                "output": "Wed May 6 16:00:00 UTC 2026",
            },
        ]
        expected_input = [request_input_items[-1]]
    else:
        tool_search_call = {
            "type": "tool_search_call",
            "id": "tsc_ws_previous",
            "call_id": "call_ws_tool_search",
            "arguments": {"query": "lookup a result"},
            "execution": "client",
            "status": "completed",
        }
        tool_search_output = {
            "type": "tool_search_output",
            "id": "tso_ws_previous",
            "call_id": tool_search_output_call_id,
            "tools": [
                {
                    "type": "function",
                    "name": "lookup",
                    "description": "Look up a result.",
                    "strict": False,
                    "parameters": {"type": "object", "properties": {}},
                    "defer_loading": True,
                }
            ],
            "execution": "client",
            "status": "completed",
        }
        following_input = {"role": "user", "content": [{"type": "input_text", "text": "continue"}]}
        request_input_items = [tool_search_call, tool_search_output, following_input]
        sanitized_tool_search_call = {key: value for key, value in tool_search_call.items() if key != "id"}
        sanitized_tool_search_output = {key: value for key, value in tool_search_output.items() if key != "id"}
        expected_input = (
            [sanitized_tool_search_output, following_input]
            if tool_search_output_call_id == tool_search_call["call_id"]
            else [sanitized_tool_search_call, sanitized_tool_search_output, following_input]
        )
        if reverse_search_outputs:
            function_call = {
                "type": "function_call",
                "id": "fc_ws_previous",
                "status": "completed",
                "call_id": "call_ws_function",
                "name": "lookup",
                "arguments": "{}",
            }
            function_output = {"type": "function_call_output", "call_id": "call_ws_function", "output": "OK"}
            second_search_call = {**tool_search_call, "id": "tsc_ws_second", "call_id": "call_ws_second"}
            second_search_output = {**tool_search_output, "id": "tso_ws_second", "call_id": "call_ws_second"}
            request_input_items = [
                function_call,
                tool_search_call,
                function_output,
                second_search_call,
                second_search_output,
                tool_search_output,
                following_input,
            ]
            expected_input = [
                function_call,
                sanitized_tool_search_call,
                function_output,
                {**sanitized_tool_search_call, "call_id": "call_ws_second"},
                {**sanitized_tool_search_output, "call_id": "call_ws_second"},
                sanitized_tool_search_output,
                following_input,
            ]

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "previous_response_id": "resp_prev_tool_call",
        "input": request_input_items,
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            first = json.loads(websocket.receive_text())
            second = json.loads(websocket.receive_text())

    assert first["type"] == "response.created"
    assert second["type"] == "response.completed"
    sent_payload = json.loads(fake_upstream.sent_text[0])
    assert sent_payload["previous_response_id"] == "resp_prev_tool_call"
    assert sent_payload["input"] == expected_input


def test_backend_responses_websocket_session_anchor_trims_replayed_completed_outputs(
    app_instance,
    monkeypatch,
):
    rs_1 = {"id": "rs_ws_sa_1", "type": "reasoning", "summary": []}
    fc_1 = {
        "id": "fc_ws_sa_1",
        "type": "function_call",
        "call_id": "call_ws_sa_1",
        "name": "exec_command",
        "arguments": '{"cmd":"date"}',
    }
    rs_2 = {"id": "rs_ws_sa_2", "type": "reasoning", "summary": []}
    msg_2 = {
        "id": "msg_ws_sa_2",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "It is Wednesday."}],
    }
    msg_3 = {
        "id": "msg_ws_sa_3",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "Confirmed."}],
    }
    msg_4 = {
        "id": "msg_ws_sa_4",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "Ready."}],
    }
    fake_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _ws_event({"type": "response.created", "response": {"id": "resp_ws_sa_1", "status": "in_progress"}}),
                _ws_event(
                    {
                        "type": "response.output_item.done",
                        "response_id": "resp_ws_sa_1",
                        "output_index": 0,
                        "item": rs_1,
                    }
                ),
                _ws_event(
                    {
                        "type": "response.output_item.done",
                        "response_id": "resp_ws_sa_1",
                        "output_index": 1,
                        "item": fc_1,
                    }
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {"id": "resp_ws_sa_1", "status": "completed", "output": [rs_1, fc_1]},
                    }
                ),
            ],
            [
                _ws_event({"type": "response.created", "response": {"id": "resp_ws_sa_2", "status": "in_progress"}}),
                _ws_event(
                    {
                        "type": "response.output_item.done",
                        "response_id": "resp_ws_sa_2",
                        "output_index": 0,
                        "item": rs_2,
                    }
                ),
                _ws_event(
                    {
                        "type": "response.output_item.done",
                        "response_id": "resp_ws_sa_2",
                        "output_index": 1,
                        "item": msg_2,
                    }
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {"id": "resp_ws_sa_2", "status": "completed", "output": [rs_2, msg_2]},
                    }
                ),
            ],
            [
                _ws_event({"type": "response.created", "response": {"id": "resp_ws_sa_3", "status": "in_progress"}}),
                _ws_event(
                    {
                        "type": "response.output_item.done",
                        "response_id": "resp_ws_sa_3",
                        "output_index": 0,
                        "item": msg_3,
                    }
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {"id": "resp_ws_sa_3", "status": "completed", "output": [msg_3]},
                    }
                ),
            ],
            [
                _ws_event({"type": "response.created", "response": {"id": "resp_ws_sa_4", "status": "in_progress"}}),
                _ws_event(
                    {
                        "type": "response.output_item.done",
                        "response_id": "resp_ws_sa_4",
                        "output_index": 0,
                        "item": msg_4,
                    }
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {"id": "resp_ws_sa_4", "status": "completed", "output": [msg_4]},
                    }
                ),
            ],
            [
                _ws_event({"type": "response.created", "response": {"id": "resp_ws_sa_5", "status": "in_progress"}}),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {"id": "resp_ws_sa_5", "status": "completed", "output": []},
                    }
                ),
            ],
        ],
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(self, headers, **kwargs):
        del self, headers, kwargs
        return SimpleNamespace(id="acct_ws_session_anchor_trim"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    user_1 = {"role": "user", "content": [{"type": "input_text", "text": "check date"}]}
    fco_1 = {"type": "function_call_output", "call_id": "call_ws_sa_1", "output": "Wed"}
    user_3 = {"role": "user", "content": [{"type": "input_text", "text": "thanks"}]}
    synthetic_msg = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "local"}]}
    user_4 = {"role": "user", "content": [{"type": "input_text", "text": "done"}]}
    new_id_call = {
        "id": "fc_ws_client_new_1",
        "type": "function_call",
        "call_id": "call_ws_client_new_1",
        "name": "exec_command",
        "arguments": '{"cmd":"pwd"}',
    }
    new_call_output = {"type": "function_call_output", "call_id": "call_ws_client_new_1", "output": "/workspace"}
    user_5 = {"role": "user", "content": [{"type": "input_text", "text": "continue"}]}

    turn_1_input = [user_1]
    turn_2_input = [*turn_1_input, rs_1, fc_1, fco_1]
    turn_3_input = [*turn_2_input, rs_2, msg_2, user_3]
    turn_4_input = [*turn_3_input, msg_3, synthetic_msg, user_4]
    turn_5_input = [*turn_4_input, msg_4, new_id_call, new_call_output, user_5]

    headers = {"session-id": "ws-session-anchor-trim-1", "thread-id": "ws-thread-anchor-trim-1"}
    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses", headers=headers) as websocket:
            for turn_input in (turn_1_input, turn_2_input, turn_3_input, turn_4_input, turn_5_input):
                websocket.send_text(
                    json.dumps(
                        {
                            "type": "response.create",
                            "model": "gpt-5.4",
                            "instructions": "",
                            "input": turn_input,
                            "stream": True,
                        }
                    )
                )
                while json.loads(websocket.receive_text())["type"] != "response.completed":
                    pass

    assert len(fake_upstream.sent_text) == 5
    sent_2 = json.loads(fake_upstream.sent_text[1])
    assert sent_2["previous_response_id"] == "resp_ws_sa_1"
    assert sent_2["input"] == [fco_1]

    sent_3 = json.loads(fake_upstream.sent_text[2])
    assert sent_3["previous_response_id"] == "resp_ws_sa_2"
    assert sent_3["input"] == [user_3]

    sent_4 = json.loads(fake_upstream.sent_text[3])
    assert sent_4["previous_response_id"] == "resp_ws_sa_3"
    assert sent_4["input"] == [synthetic_msg, user_4]

    sent_5 = json.loads(fake_upstream.sent_text[4])
    assert sent_5["previous_response_id"] == "resp_ws_sa_4"
    assert sent_5["input"] == [new_id_call, new_call_output, user_5]


def test_v1_responses_websocket_forwards_previous_response_id(app_instance, monkeypatch):
    fake_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_v1_prev", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.completed", "response": {"id": "resp_ws_v1_prev", "status": "completed"}},
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    seen: dict[str, object] = {}

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
        reallocate_sticky=False,
        sticky_max_age_seconds=None,
    ):
        del self, headers, sticky_key, sticky_kind, prefer_earlier_reset, routing_strategy, model
        del request_state, api_key, client_send_lock, websocket, reallocate_sticky, sticky_max_age_seconds
        seen["connected"] = True
        return SimpleNamespace(id="acct_ws_v1_prev"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del self, previous_response_id, api_key, session_id, surface, request_state
        return "acct_ws_v1_prev"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "input": "continue",
        "previous_response_id": "resp_prev_v1_123",
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            first = json.loads(websocket.receive_text())
            second = json.loads(websocket.receive_text())

    assert seen["connected"] is True
    assert first["type"] == "response.created"
    assert second["type"] == "response.completed"
    _assert_upstream_payloads(
        fake_upstream.sent_text,
        [
            {
                "model": "gpt-5.4",
                "instructions": "",
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
                "store": False,
                "include": [],
                "previous_response_id": "resp_prev_v1_123",
                "type": "response.create",
            }
        ],
    )


def test_v1_responses_websocket_masks_short_previous_response_not_found_without_retry(
    app_instance,
    monkeypatch,
):
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_anchor", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_anchor", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": ("Previous response with id 'resp_ws_prev_anchor' not found."),
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            ],
        ],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.created", "response": {"id": "resp_ws_prev_retry", "status": "in_progress"}},
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.completed", "response": {"id": "resp_ws_prev_retry", "status": "completed"}},
                        separators=(",", ":"),
                    ),
                ),
            ]
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return SimpleNamespace(id="acct_ws_prev_mask", codex_installation_id="account-installation"), first_upstream
        return SimpleNamespace(id="acct_ws_prev_mask", codex_installation_id="account-installation"), recovered_upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                    }
                )
            )
            created_1 = json.loads(websocket.receive_text())
            completed_1 = json.loads(websocket.receive_text())
            assert created_1["type"] == "response.created"
            assert completed_1["type"] == "response.completed"

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue",
                        "previous_response_id": "resp_ws_prev_anchor",
                        "stream": True,
                    }
                )
            )
            failed_2 = json.loads(websocket.receive_text())

    assert failed_2["type"] == "response.failed"
    assert failed_2["response"]["error"]["code"] == "stream_incomplete"
    assert failed_2["response"]["error"]["message"] == "Upstream websocket closed before response.completed"
    assert "previous_response_not_found" not in json.dumps(failed_2)
    assert "resp_ws_prev_anchor" not in json.dumps(failed_2)
    assert connect_count == 1


def test_v1_responses_websocket_marks_fresh_turn_as_retry_safe_at_prep_time(
    app_instance,
    monkeypatch,
):
    """Regression for the codex-review P1 on the original branch revision.

    A direct WebSocket turn whose semantic payload does **not** depend on the
    upstream anchor (no client-supplied ``previous_response_id``, no
    proxy-injected anchor) must be classified as retry-safe at
    request-preparation time, with ``fresh_upstream_request_text`` and
    ``fresh_upstream_request_is_retry_safe`` populated on the request state.

    Without that classification, the single-previous-response-miss masking
    path in ``_process_upstream_websocket_text`` (which gates its
    reconnect-and-replay on exactly those two flags) would short-circuit
    every direct-WebSocket recovery into ``stream_incomplete`` -- the
    regression the codex review on this PR flagged. The HTTP-bridge path
    already populates these fields at prep time; this test pins that the
    direct WebSocket path now mirrors that classification.
    """

    upstream_socket = _SequencedUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {
                            "id": "resp_ws_fresh_turn_ok",
                            "status": "in_progress",
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_fresh_turn_ok",
                            "status": "completed",
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ],
    )
    connect_count = 0
    connect_record: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        # Pin the retry-safety classification at the moment the upstream
        # is being connected. The masking path in
        # ``_process_upstream_websocket_text`` reads these flags after a
        # ``previous_response_not_found`` error and only reconnects when
        # they are populated for this request.
        connect_record.append(
            {
                "connect_count": connect_count,
                "fresh_upstream_request_is_retry_safe": request_state.fresh_upstream_request_is_retry_safe,
                "fresh_upstream_request_text_set": bool(request_state.fresh_upstream_request_text),
            }
        )
        return SimpleNamespace(id="acct_ws_fresh_turn"), upstream_socket

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                        # No client-supplied previous_response_id. This is a
                        # full-resend / fresh-turn shape, so the direct
                        # WebSocket prep path must mark it retry-safe.
                    }
                )
            )
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["type"] == "response.created"
    assert completed["type"] == "response.completed"
    # The direct-WebSocket retry-safety classification must run at request
    # prep time so the masking path in
    # ``_process_upstream_websocket_text`` (which gates its
    # reconnect-and-replay on exactly these two fields) can recover the
    # turn instead of short-circuiting to ``stream_incomplete``.
    assert len(connect_record) == 1
    assert connect_record[0]["fresh_upstream_request_is_retry_safe"] is True
    assert connect_record[0]["fresh_upstream_request_text_set"] is True


@pytest.mark.parametrize("endpoint", ["/v1/responses", "/backend-api/codex/responses"])
def test_responses_websocket_replays_client_full_resend_previous_response_miss_without_anchor(
    endpoint,
    app_instance,
    monkeypatch,
):
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_anchor", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_anchor", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "message": "Invalid `previous_response_id`.",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            ],
        ],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_retry", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_retry", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ]
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return SimpleNamespace(id="acct_ws_prev_mask", codex_installation_id="account-installation"), first_upstream
        return SimpleNamespace(id="acct_ws_prev_mask", codex_installation_id="account-installation"), recovered_upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    full_resend_input = [
        {"role": "user", "content": [{"type": "input_text", "text": "first"}]},
        {"role": "assistant", "content": [{"type": "output_text", "text": "first response"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
    ]

    with TestClient(app_instance) as client:
        with client.websocket_connect(endpoint) as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": [full_resend_input[0]],
                        "stream": True,
                    }
                )
            )
            created_1 = json.loads(websocket.receive_text())
            completed_1 = json.loads(websocket.receive_text())
            assert created_1["type"] == "response.created"
            assert completed_1["type"] == "response.completed"

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": full_resend_input,
                        "previous_response_id": "resp_ws_prev_anchor",
                        "client_metadata": {"x-codex-installation-id": "client-installation"},
                        "stream": True,
                    }
                )
            )
            created_2 = json.loads(websocket.receive_text())
            completed_2 = json.loads(websocket.receive_text())

    assert created_2["type"] == "response.created"
    assert created_2["response"]["id"] == "resp_ws_prev_retry"
    assert completed_2["type"] == "response.completed"
    assert "previous_response_not_found" not in json.dumps(created_2)
    assert connect_count == 2
    first_payload = json.loads(first_upstream.sent_text[-1])
    assert first_payload["previous_response_id"] == "resp_ws_prev_anchor"
    assert first_payload["client_metadata"] == {"x-codex-installation-id": "account-installation"}
    replay_payload = json.loads(recovered_upstream.sent_text[-1])
    assert "previous_response_id" not in replay_payload
    assert replay_payload["input"] == full_resend_input
    assert replay_payload["client_metadata"] == {"x-codex-installation-id": "account-installation"}


def test_backend_responses_websocket_preserves_client_history_after_sanitized_anchor_retry(
    app_instance,
    monkeypatch,
):
    anchor_id = "resp_ws_client_search_anchor"
    retry_id = "resp_ws_client_search_retry"
    next_id = "resp_ws_client_search_next"
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _websocket_response_batch(anchor_id),
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "message": "Invalid `previous_response_id`.",
                            },
                        }
                    ),
                )
            ],
        ],
    )
    retry_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_websocket_response_batch(retry_id), _websocket_response_batch(next_id)],
    )
    account = SimpleNamespace(id="acct_ws_client_search_retry", codex_installation_id="account-installation")
    connect = AsyncMock(side_effect=[(account, first_upstream), (account, retry_upstream)])
    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", AsyncMock(return_value=None))
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", AsyncMock(return_value=None))
    settings_cache = SimpleNamespace(get=AsyncMock(return_value=_websocket_settings()))
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: settings_cache)
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", connect)

    historical_input = {"role": "user", "content": [{"type": "input_text", "text": "find release notes"}]}
    search_call = {
        "type": "tool_search_call",
        "call_id": "call_ws_client_search",
        "arguments": {"query": "release notes"},
        "execution": "client",
        "status": "completed",
    }
    search_output = {
        "type": "tool_search_output",
        "call_id": "call_ws_client_search",
        "tools": [],
        "execution": "client",
        "status": "completed",
    }
    prior_answer = {
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "Release notes found."}],
    }
    retry_input = {"role": "user", "content": [{"type": "input_text", "text": "summarize them"}]}
    next_input = {"role": "user", "content": [{"type": "input_text", "text": "list the fixes"}]}
    raw_history = [
        historical_input,
        {**search_call, "id": "tsc_ws_client_search"},
        {**search_output, "id": "tso_ws_client_search"},
        prior_answer,
        retry_input,
    ]
    request = {"type": "response.create", "model": "gpt-5.4", "stream": True}

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses", headers={"session_id": "sid-ws-client-search-retry"}
        ) as websocket:
            for payload, response_id in (
                ({**request, "input": [historical_input]}, anchor_id),
                ({**request, "previous_response_id": anchor_id, "input": raw_history}, retry_id),
                ({**request, "input": [*raw_history, next_input]}, next_id),
            ):
                websocket.send_text(json.dumps(payload))
                for event_type in ("response.created", "response.completed"):
                    event = json.loads(websocket.receive_text())
                    assert event["type"] == event_type
                    assert event["response"]["id"] == response_id

    assert connect.await_count == 2
    assert len(first_upstream.sent_text) == len(retry_upstream.sent_text) == 2
    assert json.loads(first_upstream.sent_text[1])["previous_response_id"] == anchor_id
    replay_payload, next_payload = map(json.loads, retry_upstream.sent_text)
    assert "previous_response_id" not in replay_payload
    assert replay_payload["input"] == [historical_input, search_call, search_output, prior_answer, retry_input]
    # An unanchored resend can only become a delta if the original IDs match the stored history.
    assert next_payload["previous_response_id"] == retry_id
    assert next_payload["input"] == [next_input]


def test_backend_responses_websocket_replays_tool_search_pair_to_replacement_account(
    app_instance,
    monkeypatch,
):
    owner_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _websocket_response_batch("resp_ws_tool_search_anchor"),
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.failed",
                            "response": {
                                "id": "resp_ws_tool_search_owner_failed",
                                "status": "failed",
                                "error": {
                                    "type": "rate_limit_error",
                                    "code": "usage_limit_reached",
                                    "message": "owner quota exhausted",
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            ],
        ],
    )
    replacement_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _websocket_response_batch("resp_ws_tool_search_replay"),
            _websocket_response_batch("resp_ws_tool_search_followup"),
        ],
    )
    accounts = {
        "owner": SimpleNamespace(id="acct_ws_tool_search_owner", codex_installation_id="owner-installation"),
        "replacement": SimpleNamespace(
            id="acct_ws_tool_search_replacement",
            codex_installation_id="replacement-installation",
        ),
    }
    selection_exclusions: list[set[str]] = []
    opened_accounts: list[str] = []
    handled_stream_errors: list[tuple[str, str]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        exclude_account_ids,
        **kwargs,
    ):
        del self, deadline, request_state, kwargs
        excluded = set(cast(set[str], exclude_account_ids))
        selection_exclusions.append(excluded)
        return accounts["replacement"] if accounts["owner"].id in excluded else accounts["owner"]

    async def fake_try_open_websocket_connect_attempt(self, account, headers, **kwargs):
        del self, headers, kwargs
        opened_accounts.append(account.id)
        if account.id == accounts["owner"].id:
            return account, owner_upstream
        return account, replacement_upstream

    async def fake_handle_stream_error(self, account, error, error_code, **kwargs):
        del self, error, kwargs
        handled_stream_errors.append((account.id, error_code))

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)

    historical_input = {"role": "user", "content": [{"type": "input_text", "text": "find release notes"}]}
    tool_search_call = {
        "type": "tool_search_call",
        "id": "tsc_owner_scoped",
        "call_id": "call_ws_tool_search",
        "arguments": {"query": "codex-lb tool search replay"},
        "execution": "client",
        "status": "completed",
    }
    tool_search_output = {
        "type": "tool_search_output",
        "id": "tso_owner_scoped",
        "call_id": "call_ws_tool_search",
        "tools": [
            {
                "type": "namespace",
                "name": "mcp__codex_apps__calendar",
                "description": "Plan events",
                "tools": [
                    {
                        "type": "function",
                        "name": "create_event",
                        "description": "Create a calendar event.",
                        "strict": False,
                        "defer_loading": True,
                        "parameters": {"type": "object", "properties": {}},
                    }
                ],
            }
        ],
        "execution": "client",
        "status": "completed",
    }
    followup_input = {"role": "user", "content": [{"type": "input_text", "text": "continue with that result"}]}
    next_followup_input = {"role": "user", "content": [{"type": "input_text", "text": "continue to the next step"}]}
    expected_replay_input = [
        historical_input,
        {key: value for key, value in tool_search_call.items() if key != "id"},
        {key: value for key, value in tool_search_output.items() if key != "id"},
        followup_input,
    ]

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"session_id": "sid-ws-tool-search-replay"},
        ) as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": [historical_input],
                        "stream": True,
                    }
                )
            )
            first_created = json.loads(websocket.receive_text())
            first_completed = json.loads(websocket.receive_text())
            assert first_created["type"] == "response.created"
            assert first_completed["type"] == "response.completed"

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": [
                            historical_input,
                            tool_search_call,
                            tool_search_output,
                            followup_input,
                        ],
                        "stream": True,
                    }
                )
            )
            replay_created = json.loads(websocket.receive_text())
            replay_completed = json.loads(websocket.receive_text())
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": [
                            historical_input,
                            tool_search_call,
                            tool_search_output,
                            followup_input,
                            next_followup_input,
                        ],
                        "stream": True,
                    }
                )
            )
            next_created = json.loads(websocket.receive_text())
            next_completed = json.loads(websocket.receive_text())

    assert replay_created["type"] == "response.created"
    assert replay_created["response"]["id"] == "resp_ws_tool_search_replay"
    assert replay_completed["type"] == "response.completed"
    assert opened_accounts == [
        accounts["owner"].id,
        accounts["replacement"].id,
    ]
    assert selection_exclusions == [
        set(),
        {accounts["owner"].id},
    ]
    assert handled_stream_errors == [(accounts["owner"].id, "usage_limit_reached")]
    owner_followup_payload = json.loads(owner_upstream.sent_text[1])
    assert owner_followup_payload["previous_response_id"] == "resp_ws_tool_search_anchor"
    assert owner_followup_payload["input"] == [
        tool_search_call,
        tool_search_output,
        followup_input,
    ]
    replay_payload = json.loads(replacement_upstream.sent_text[0])
    assert "previous_response_id" not in replay_payload
    assert replay_payload["input"] == expected_replay_input
    assert replay_payload["client_metadata"] == {"x-codex-installation-id": "replacement-installation"}
    assert next_created["type"] == "response.created"
    assert next_created["response"]["id"] == "resp_ws_tool_search_followup"
    assert next_completed["type"] == "response.completed"
    next_turn_payload = json.loads(replacement_upstream.sent_text[1])
    assert next_turn_payload["previous_response_id"] == "resp_ws_tool_search_replay"
    assert next_turn_payload["input"] == [next_followup_input]


def test_v1_responses_websocket_masks_invalid_request_previous_response_not_found_without_retry(
    app_instance,
    monkeypatch,
):
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_anchor", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_anchor", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "message": "Invalid `previous_response_id`.",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            ],
        ],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.created", "response": {"id": "resp_ws_prev_retry", "status": "in_progress"}},
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.completed", "response": {"id": "resp_ws_prev_retry", "status": "completed"}},
                        separators=(",", ":"),
                    ),
                ),
            ]
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return SimpleNamespace(id="acct_ws_prev_mask"), first_upstream
        return SimpleNamespace(id="acct_ws_prev_mask"), recovered_upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/v1/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                    }
                )
            )
            created_1 = json.loads(websocket.receive_text())
            completed_1 = json.loads(websocket.receive_text())
            assert created_1["type"] == "response.created"
            assert completed_1["type"] == "response.completed"

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue",
                        "previous_response_id": "resp_ws_prev_anchor",
                        "stream": True,
                    }
                )
            )
            failed_2 = json.loads(websocket.receive_text())

    assert failed_2["type"] == "response.failed"
    assert failed_2["response"]["error"]["code"] == "stream_incomplete"
    assert failed_2["response"]["error"]["message"] == "Upstream websocket closed before response.completed"
    assert "previous_response_not_found" not in json.dumps(failed_2)
    assert "resp_ws_prev_anchor" not in json.dumps(failed_2)
    assert connect_count == 1


def test_backend_responses_websocket_connect_failure_masks_previous_response_not_found(
    app_instance,
    monkeypatch,
):
    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        sticky_key,
        sticky_kind,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
        downstream_activity,
        reallocate_sticky,
        sticky_max_age_seconds,
        exclude_account_ids,
        preferred_account_id,
        require_security_work_authorized,
        require_preferred_account,
        defer_no_account_error,
        headers=None,
    ):
        del (
            self,
            deadline,
            sticky_key,
            sticky_kind,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            api_key,
            client_send_lock,
            websocket,
            downstream_activity,
            reallocate_sticky,
            sticky_max_age_seconds,
            exclude_account_ids,
            preferred_account_id,
            require_security_work_authorized,
            require_preferred_account,
            defer_no_account_error,
            headers,
        )
        assert request_state.previous_response_id == "resp_ws_prev_anchor"
        return SimpleNamespace(id="acct_ws_prev_connect_failure")

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del self, api_key, session_id, surface, request_state
        assert previous_response_id == "resp_ws_prev_anchor"
        return "acct_ws_prev_connect_failure"

    async def fake_try_open_websocket_connect_attempt(
        self,
        account,
        headers,
        *,
        deadline,
        api_key,
        request_state,
        client_send_lock,
        websocket,
        force_refresh,
        can_transient_failover=False,
    ):
        del self, account, headers, deadline, api_key, request_state, client_send_lock, websocket, force_refresh
        del can_transient_failover
        payload = proxy_module.openai_error(
            "previous_response_not_found",
            "Previous response with id 'resp_ws_prev_anchor' not found.",
            error_type="invalid_request_error",
        )
        payload["error"]["param"] = "previous_response_id"
        raise proxy_module.ProxyResponseError(400, payload)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_decide_websocket_failover_action",
        lambda *args, **kwargs: asyncio.sleep(0, result="surface"),
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_release_websocket_reservation",
        lambda *args, **kwargs: asyncio.sleep(0),
    )

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.1",
        "instructions": "",
        "previous_response_id": "resp_ws_prev_anchor",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            event = json.loads(websocket.receive_text())

    assert event["type"] == "error"
    assert event["status"] == 502
    _assert_previous_response_not_found_error(event["error"])


@pytest.mark.parametrize(
    "upstream_error",
    [
        {
            "type": "invalid_request_error",
            "code": "previous_response_not_found",
            "message": "Previous response with id 'resp_ws_prev_anchor' not found.",
            "param": "previous_response_id",
        },
        {
            "type": "invalid_request_error",
            "message": "Invalid `previous_response_id`.",
        },
    ],
    ids=["canonical-not-found", "parameterless-invalid-id"],
)
def test_backend_responses_websocket_masks_short_previous_response_not_found_without_retry(
    app_instance,
    monkeypatch,
    upstream_error,
):
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_anchor", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_anchor", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": upstream_error,
                        },
                        separators=(",", ":"),
                    ),
                )
            ],
        ],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_retry", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_retry", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ]
        ],
    )
    connect_count = 0
    captured_preferred_accounts: list[str | None] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        captured_preferred_accounts.append(request_state.preferred_account_id)
        if connect_count == 1:
            return SimpleNamespace(id="acct_ws_prev_mask"), first_upstream
        return SimpleNamespace(id="acct_ws_prev_mask"), recovered_upstream

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del request_state
        del self, api_key, session_id, surface
        assert previous_response_id == "resp_ws_prev_anchor"
        return "acct_ws_prev_mask"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                    }
                )
            )
            created_1 = json.loads(websocket.receive_text())
            completed_1 = json.loads(websocket.receive_text())
            assert created_1["type"] == "response.created"
            assert completed_1["type"] == "response.completed"

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue",
                        "previous_response_id": "resp_ws_prev_anchor",
                        "stream": True,
                    }
                )
            )
            failed_2 = json.loads(websocket.receive_text())

    assert failed_2["type"] == "response.failed"
    _assert_previous_response_not_found_error(failed_2["response"]["error"])
    assert "resp_ws_prev_anchor" not in json.dumps(failed_2)
    assert connect_count == 1
    assert captured_preferred_accounts == [None]


def test_backend_responses_websocket_masks_anonymous_previous_response_not_found_with_inflight_request(
    app_instance,
    monkeypatch,
):
    fake_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_inflight", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                )
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": "Previous response with id 'resp_ws_prev_anchor' not found.",
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_ws_inflight",
                                "status": "completed",
                                "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_prev_followup"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del request_state
        del self, api_key, session_id, surface
        assert previous_response_id == "resp_ws_prev_anchor"
        return "acct_ws_prev_followup"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    first_request = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "first"}]}],
        "stream": True,
    }
    followup_request = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "previous_response_id": "resp_ws_prev_anchor",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer external-token"},
        ) as websocket:
            websocket.send_text(json.dumps(first_request))
            created_event = json.loads(websocket.receive_text())

            websocket.send_text(json.dumps(followup_request))
            failed_event = json.loads(websocket.receive_text())
            completed_event = json.loads(websocket.receive_text())

            # Deliver the client disconnect explicitly and wait for the
            # session teardown to retire the upstream socket before leaving
            # the context. Relying on ``WebSocketTestSession.__exit__`` is
            # racy: it cancels the application's cancel scope right after
            # queueing the disconnect, so the session cleanup can be
            # cancelled between the reader-task shutdown and
            # ``upstream.close()``, leaving ``fake_upstream.closed`` unset.
            # Real servers deliver client disconnects without cancelling the
            # handler mid-cleanup.
            websocket.close(1000)
            deadline = time.monotonic() + 5.0
            while not fake_upstream.closed and time.monotonic() < deadline:
                time.sleep(0.01)

    assert created_event["type"] == "response.created"
    assert created_event["response"]["id"] == "resp_ws_inflight"
    assert failed_event["type"] == "response.failed"
    _assert_previous_response_not_found_error(failed_event["response"]["error"])
    assert "resp_ws_prev_anchor" not in json.dumps(failed_event)
    assert completed_event["type"] == "response.completed"
    assert completed_event["response"]["id"] == "resp_ws_inflight"
    assert any(
        call["status"] == "error" and call["error_code"] == proxy_module.PREVIOUS_RESPONSE_NOT_FOUND_CODE
        for call in log_calls
    )
    assert any(call["status"] == "success" and call["request_id"] == "resp_ws_inflight" for call in log_calls)
    # TestClient runs the ASGI task in a worker thread. Wait for its owned
    # cancellation cleanup instead of racing that thread on the plain flag.
    assert fake_upstream.closed_event.wait(timeout=1.0)
    assert fake_upstream.closed is True


def test_backend_responses_websocket_masks_top_level_previous_response_not_found_from_chatgpt_backend(
    app_instance,
    monkeypatch,
):
    fake_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status_code": 400,
                            "error_type": "invalid_request_error",
                            "code": "previous_response_not_found",
                            "message": "Previous response with id 'resp_chatgpt_prev_anchor' not found.",
                            "param": "previous_response_id",
                        },
                        separators=(",", ":"),
                    ),
                )
            ],
        ],
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_chatgpt_prev_top_level"), fake_upstream

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del request_state
        del self, api_key, session_id, surface
        assert previous_response_id == "resp_chatgpt_prev_anchor"
        return "acct_ws_chatgpt_prev_top_level"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer external-token"},
        ) as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "instructions": "",
                        "previous_response_id": "resp_chatgpt_prev_anchor",
                        "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
                        "stream": True,
                    }
                )
            )
            failed_event = json.loads(websocket.receive_text())

    assert failed_event["type"] == "response.failed"
    _assert_previous_response_not_found_error(failed_event["response"]["error"])
    serialized = json.dumps(failed_event)
    assert "resp_chatgpt_prev_anchor" not in serialized


def test_backend_responses_websocket_masks_pretty_previous_response_not_found_from_chatgpt_backend(
    app_instance,
    monkeypatch,
):
    upstream_socket = _SequencedUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "error",
                        "error": {
                            "type": "invalid_request_error",
                            "code": "previous_response_not_found",
                            "message": "Previous response with id 'resp_chatgpt_pretty_prev_anchor' not found.",
                            "param": "previous_response_id",
                        },
                        "status": 400,
                    },
                    indent=2,
                ),
            )
        ]
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, **_kwargs):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_pretty_prev_mask"), upstream_socket

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del self, api_key, session_id, surface, request_state
        assert previous_response_id == "resp_chatgpt_pretty_prev_anchor"
        return "acct_ws_pretty_prev_mask"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue",
                        "previous_response_id": "resp_chatgpt_pretty_prev_anchor",
                        "stream": True,
                    }
                )
            )
            failed_event = json.loads(websocket.receive_text())

    assert failed_event["type"] == "response.failed"
    _assert_previous_response_not_found_error(failed_event["response"]["error"])
    serialized = json.dumps(failed_event)
    assert "resp_chatgpt_pretty_prev_anchor" not in serialized


def test_backend_responses_websocket_masks_previous_response_not_found_when_message_omits_response_id(
    app_instance,
    monkeypatch,
):
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_anchor", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_anchor", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": "Previous response not found.",
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_followup_replayed", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_followup_replayed", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return SimpleNamespace(id="acct_ws_prev_nf_omitted_id"), first_upstream
        return SimpleNamespace(id="acct_ws_prev_nf_omitted_id"), recovered_upstream

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del request_state
        del self, api_key, session_id, surface
        assert previous_response_id == "resp_ws_prev_anchor"
        return "acct_ws_prev_nf_omitted_id"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps({"type": "response.create", "model": "gpt-5.4", "input": "hello"}))
            created_1 = json.loads(websocket.receive_text())
            completed_1 = json.loads(websocket.receive_text())
            assert created_1["type"] == "response.created"
            assert completed_1["type"] == "response.completed"

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue",
                        "previous_response_id": "resp_ws_prev_anchor",
                        "stream": True,
                    }
                )
            )
            failed_2 = json.loads(websocket.receive_text())

    assert failed_2["type"] == "response.failed"
    _assert_previous_response_not_found_error(failed_2["response"]["error"])
    assert "resp_ws_prev_anchor" not in json.dumps(failed_2)
    assert connect_count == 1


def test_backend_responses_websocket_never_exposes_raw_previous_response_id_to_client(
    app_instance,
    monkeypatch,
):
    upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": "Previous response with id 'resp_live_anchor' not found.",
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            ]
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        del request
        return None

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del request_state
        del self, api_key, session_id, surface
        assert previous_response_id == "resp_live_anchor"
        return "acct_live_anchor"

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        return SimpleNamespace(id="acct_live_anchor"), upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "previous_response_id": "resp_live_anchor",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "Continue."}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "session_id": "thread-live-leak",
                "openai-beta": "responses_websockets=2026-02-06",
            },
        ) as websocket:
            websocket.send_text(json.dumps(request_payload))
            event = json.loads(websocket.receive_text())

    serialized_event = json.dumps(event)
    assert event["type"] == "response.failed"
    _assert_previous_response_not_found_error(event["response"]["error"])
    assert "resp_live_anchor" not in serialized_event
    assert connect_count == 1


def test_backend_responses_websocket_keeps_session_alive_after_foreign_previous_response_not_found(
    app_instance,
    monkeypatch,
):
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_anchor", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_anchor", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_followup_created", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.failed",
                            "response": {
                                "id": "resp_ws_foreign_prev_nf",
                                "status": "failed",
                                "error": {
                                    "type": "invalid_request_error",
                                    "code": "previous_response_not_found",
                                    "message": "Previous response with id 'resp_ws_prev_anchor' not found.",
                                    "param": "previous_response_id",
                                },
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_after_error", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_after_error", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ]
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return SimpleNamespace(id="acct_ws_followup_prev_nf"), first_upstream
        return SimpleNamespace(id="acct_ws_followup_prev_nf"), recovered_upstream

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del request_state
        del self, api_key, session_id, surface
        assert previous_response_id == "resp_ws_prev_anchor"
        return "acct_ws_followup_prev_nf"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                    }
                )
            )
            created_1 = json.loads(websocket.receive_text())
            completed_1 = json.loads(websocket.receive_text())
            assert created_1["type"] == "response.created"
            assert completed_1["type"] == "response.completed"

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue",
                        "previous_response_id": "resp_ws_prev_anchor",
                        "stream": True,
                    }
                )
            )
            created_2 = json.loads(websocket.receive_text())
            failed_2 = json.loads(websocket.receive_text())

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "after error",
                        "stream": True,
                    }
                )
            )
            created_3 = json.loads(websocket.receive_text())
            completed_3 = json.loads(websocket.receive_text())

    assert created_2["type"] == "response.created"
    assert created_2["response"]["id"] == "resp_ws_followup_created"
    assert failed_2["type"] == "response.failed"
    assert failed_2["response"]["id"] == "resp_ws_followup_created"
    _assert_previous_response_not_found_error(failed_2["response"]["error"])
    assert "resp_ws_prev_anchor" not in json.dumps(failed_2)
    assert created_3["type"] == "response.created"
    assert completed_3["type"] == "response.completed"
    assert created_3["response"]["id"] == "resp_ws_after_error"
    assert completed_3["response"]["id"] == "resp_ws_after_error"
    assert connect_count == 2
    assert first_upstream.closed is True


def test_backend_responses_websocket_keeps_session_alive_after_anonymous_prev_nf_created_followup(
    app_instance,
    monkeypatch,
):
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_anchor", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_anchor", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_inflight", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_followup_created", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": "Previous response with id 'resp_ws_prev_anchor' not found.",
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_inflight", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_after_error", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_after_error", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ]
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return SimpleNamespace(id="acct_ws_followup_prev_nf"), first_upstream
        return SimpleNamespace(id="acct_ws_followup_prev_nf"), recovered_upstream

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del request_state
        del self, api_key, session_id, surface
        assert previous_response_id == "resp_ws_prev_anchor"
        return "acct_ws_followup_prev_nf"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                    }
                )
            )
            created_1 = json.loads(websocket.receive_text())
            completed_1 = json.loads(websocket.receive_text())
            assert created_1["type"] == "response.created"
            assert completed_1["type"] == "response.completed"

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "first inflight",
                        "stream": True,
                    }
                )
            )
            created_2 = json.loads(websocket.receive_text())

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue",
                        "previous_response_id": "resp_ws_prev_anchor",
                        "stream": True,
                    }
                )
            )
            created_3 = json.loads(websocket.receive_text())
            failed_3 = json.loads(websocket.receive_text())
            completed_2 = json.loads(websocket.receive_text())

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "after error",
                        "stream": True,
                    }
                )
            )
            created_4 = json.loads(websocket.receive_text())
            completed_4 = json.loads(websocket.receive_text())

    assert created_2["type"] == "response.created"
    assert created_2["response"]["id"] == "resp_ws_inflight"
    assert created_3["type"] == "response.created"
    assert created_3["response"]["id"] == "resp_ws_followup_created"
    assert failed_3["type"] == "response.failed"
    assert failed_3["response"]["id"] == "resp_ws_followup_created"
    _assert_previous_response_not_found_error(failed_3["response"]["error"])
    assert "resp_ws_prev_anchor" not in json.dumps(failed_3)
    assert completed_2["type"] == "response.completed"
    assert completed_2["response"]["id"] == "resp_ws_inflight"
    assert created_4["type"] == "response.created"
    assert created_4["response"]["id"] == "resp_ws_after_error"
    assert completed_4["type"] == "response.completed"
    assert completed_4["response"]["id"] == "resp_ws_after_error"
    assert connect_count == 2
    assert first_upstream.closed is True


def test_backend_responses_websocket_matches_previous_response_error_to_anchor_with_two_followups(
    app_instance,
    monkeypatch,
):
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_anchor_a", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_anchor_a", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_anchor_b", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_anchor_b", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_followup_a", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_followup_b", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": "Cannot continue conversation because upstream lost resp_ws_prev_anchor_a.",
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_followup_b", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_after_error", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_after_error", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ]
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return SimpleNamespace(id="acct_ws_followup_prev_nf"), first_upstream
        return SimpleNamespace(id="acct_ws_followup_prev_nf"), recovered_upstream

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del request_state
        del self, api_key, session_id, surface
        assert previous_response_id in {"resp_ws_prev_anchor_a", "resp_ws_prev_anchor_b"}
        return "acct_ws_followup_prev_nf"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps({"type": "response.create", "model": "gpt-5.4", "input": "anchor-a"}))
            created_1 = json.loads(websocket.receive_text())
            completed_1 = json.loads(websocket.receive_text())

            websocket.send_text(json.dumps({"type": "response.create", "model": "gpt-5.4", "input": "anchor-b"}))
            created_2 = json.loads(websocket.receive_text())
            completed_2 = json.loads(websocket.receive_text())

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue-a",
                        "previous_response_id": "resp_ws_prev_anchor_a",
                        "stream": True,
                    }
                )
            )
            created_3 = json.loads(websocket.receive_text())

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue-b",
                        "previous_response_id": "resp_ws_prev_anchor_b",
                        "stream": True,
                    }
                )
            )
            created_4 = json.loads(websocket.receive_text())
            failed_3 = json.loads(websocket.receive_text())
            completed_4 = json.loads(websocket.receive_text())

            websocket.send_text(json.dumps({"type": "response.create", "model": "gpt-5.4", "input": "after-error"}))
            created_5 = json.loads(websocket.receive_text())
            completed_5 = json.loads(websocket.receive_text())

    assert created_1["response"]["id"] == "resp_ws_prev_anchor_a"
    assert completed_1["response"]["id"] == "resp_ws_prev_anchor_a"
    assert created_2["response"]["id"] == "resp_ws_prev_anchor_b"
    assert completed_2["response"]["id"] == "resp_ws_prev_anchor_b"
    assert created_3["response"]["id"] == "resp_ws_followup_a"
    assert created_4["response"]["id"] == "resp_ws_followup_b"
    assert failed_3["type"] == "response.failed"
    assert failed_3["response"]["id"] == "resp_ws_followup_a"
    _assert_previous_response_not_found_error(failed_3["response"]["error"])
    assert "resp_ws_prev_anchor_a" not in json.dumps(failed_3)
    assert completed_4["type"] == "response.completed"
    assert completed_4["response"]["id"] == "resp_ws_followup_b"
    assert created_5["response"]["id"] == "resp_ws_after_error"
    assert completed_5["response"]["id"] == "resp_ws_after_error"
    assert connect_count == 2
    assert first_upstream.closed is True


def test_backend_responses_websocket_same_owner_followup_skips_selector_revalidation(
    app_instance,
    monkeypatch,
):
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_anchor", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_anchor", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_followup", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_followup", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        return SimpleNamespace(id="acct_ws_same_owner"), first_upstream

    async def fake_resolve_previous_response_owner(
        self,
        *,
        previous_response_id,
        api_key,
        session_id=None,
        surface,
        request_state=None,
    ):
        del self, api_key, session_id, surface, request_state
        assert previous_response_id == "resp_ws_prev_anchor"
        return "acct_ws_same_owner"

    async def fail_revalidate(
        self,
        current_account,
        *,
        request_state,
        api_key,
    ):
        del self, current_account, request_state, api_key
        raise AssertionError("same-owner followup should not hit selector revalidation")

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_revalidate_open_websocket_account", fail_revalidate)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps({"type": "response.create", "model": "gpt-5.4", "input": "anchor"}))
            created_1 = json.loads(websocket.receive_text())
            completed_1 = json.loads(websocket.receive_text())

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue",
                        "previous_response_id": "resp_ws_prev_anchor",
                        "stream": True,
                    }
                )
            )
            created_2 = json.loads(websocket.receive_text())
            completed_2 = json.loads(websocket.receive_text())

    assert created_1["response"]["id"] == "resp_ws_prev_anchor"
    assert completed_1["response"]["id"] == "resp_ws_prev_anchor"
    assert created_2["response"]["id"] == "resp_ws_followup"
    assert completed_2["response"]["id"] == "resp_ws_followup"
    assert connect_count == 1
    _assert_upstream_payloads(
        first_upstream.sent_text,
        [
            {
                "model": "gpt-5.4",
                "instructions": "",
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "anchor"}]}],
                "store": False,
                "include": [],
                "type": "response.create",
            },
            {
                "model": "gpt-5.4",
                "instructions": "",
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
                "previous_response_id": "resp_ws_prev_anchor",
                "store": False,
                "include": [],
                "type": "response.create",
            },
        ],
    )


def test_backend_responses_websocket_masks_anonymous_previous_response_not_found_for_same_anchor_followups_and_recovers(
    app_instance,
    monkeypatch,
):
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_prev_anchor_shared", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_prev_anchor_shared", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_followup_same_anchor_a", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_followup_same_anchor_b", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": "Previous response with id 'resp_ws_prev_anchor_shared' not found.",
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_after_same_anchor_error", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_after_same_anchor_error", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    connect_count = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        if connect_count == 1:
            return SimpleNamespace(id="acct_ws_same_anchor"), first_upstream
        return SimpleNamespace(id="acct_ws_same_anchor"), recovered_upstream

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del request_state
        del self, api_key, session_id, surface
        assert previous_response_id == "resp_ws_prev_anchor_shared"
        return "acct_ws_same_anchor"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps({"type": "response.create", "model": "gpt-5.4", "input": "anchor"}))
            created_1 = json.loads(websocket.receive_text())
            completed_1 = json.loads(websocket.receive_text())

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue-a",
                        "previous_response_id": "resp_ws_prev_anchor_shared",
                        "stream": True,
                    }
                )
            )
            created_2 = json.loads(websocket.receive_text())

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue-b",
                        "previous_response_id": "resp_ws_prev_anchor_shared",
                        "stream": True,
                    }
                )
            )
            created_3 = json.loads(websocket.receive_text())
            failed_2 = json.loads(websocket.receive_text())
            failed_3 = json.loads(websocket.receive_text())

            websocket.send_text(json.dumps({"type": "response.create", "model": "gpt-5.4", "input": "after-error"}))
            created_4 = json.loads(websocket.receive_text())
            completed_4 = json.loads(websocket.receive_text())

    assert created_1["response"]["id"] == "resp_ws_prev_anchor_shared"
    assert completed_1["response"]["id"] == "resp_ws_prev_anchor_shared"
    assert created_2["response"]["id"] == "resp_ws_followup_same_anchor_a"
    assert created_3["response"]["id"] == "resp_ws_followup_same_anchor_b"
    assert failed_2["type"] == "response.failed"
    assert failed_3["type"] == "response.failed"
    assert failed_2["response"]["id"] == "resp_ws_followup_same_anchor_a"
    assert failed_3["response"]["id"] == "resp_ws_followup_same_anchor_b"
    _assert_previous_response_not_found_error(failed_2["response"]["error"])
    _assert_previous_response_not_found_error(failed_3["response"]["error"])
    assert "resp_ws_prev_anchor_shared" not in json.dumps(failed_2)
    assert "resp_ws_prev_anchor_shared" not in json.dumps(failed_3)
    assert created_4["response"]["id"] == "resp_ws_after_same_anchor_error"
    assert completed_4["response"]["id"] == "resp_ws_after_same_anchor_error"
    assert connect_count == 2
    assert first_upstream.closed is True


def _deeply_nested_response_create_frame() -> str:
    # Past pydantic-core's ~250-level serializer limit: the depth guard must
    # yield a 400 event instead of raising out of the per-frame handler.
    deep: object = {"leaf": 1}
    for _ in range(300):
        deep = [deep]
    item = {"role": "user", "content": [{"type": "input_text", "text": "x", "n": deep}]}
    return json.dumps({"type": "response.create", "model": "gpt-5.6-sol", "instructions": "", "input": [item]})


@pytest.mark.parametrize(
    "frame",
    ['{"type":"response.create"', "[]", _deeply_nested_response_create_frame()],
    ids=["truncated-json", "array", "deeply-nested-input"],
)
def test_backend_responses_websocket_rejects_malformed_first_frame_as_invalid_payload(app_instance, monkeypatch, frame):
    called = {"connect": False}

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fail_connect_proxy_websocket(*args, **kwargs):
        del args, kwargs
        called["connect"] = True
        raise AssertionError("malformed initial websocket frame must not open upstream")

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fail_connect_proxy_websocket)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(frame)
            event = json.loads(websocket.receive_text())

    assert called["connect"] is False
    assert event["type"] == "error"
    assert event["status"] == 400
    assert event["error"]["type"] == "invalid_request_error"
    assert event["error"]["message"] == "Invalid request payload"


def test_backend_responses_websocket_emits_timeout_failure_for_stalled_upstream(app_instance, monkeypatch):
    fake_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_idle", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    log_calls: list[dict[str, object]] = []
    handled_error_codes: list[str] = []
    connect_attempts = {"count": 0}

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    runtime_settings = _websocket_settings(
        proxy_request_budget_seconds=5.0,
        stream_idle_timeout_seconds=0.01,
    )

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del self, headers, sticky_key, sticky_kind, reallocate_sticky, sticky_max_age_seconds
        del prefer_earlier_reset, routing_strategy, model, api_key
        connect_attempts["count"] += 1
        if connect_attempts["count"] == 1:
            del client_send_lock, websocket, request_state
            return (
                proxy_module.Account(
                    id="acct_ws_proxy",
                    chatgpt_account_id="acct_ws_proxy",
                    email="acct_ws_proxy@example.com",
                    plan_type="plus",
                    access_token_encrypted=b"access",
                    refresh_token_encrypted=b"refresh",
                    id_token_encrypted=b"id",
                    last_refresh=proxy_module.utcnow(),
                    status=proxy_module.AccountStatus.ACTIVE,
                ),
                fake_upstream,
            )
        async with client_send_lock:
            await websocket.send_text(json.dumps({"type": "error", "status": 503, "error": {"code": "no_accounts"}}))
        return None, None

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    async def fake_handle_stream_error(self, account, error, code, **_kwargs):
        del self, account, error
        handled_error_codes.append(code)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module, "get_settings", lambda: runtime_settings)
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            created_event = json.loads(websocket.receive_text())
            failed_event = json.loads(websocket.receive_text())

            websocket.send_text(json.dumps(request_payload))
            followup_event = json.loads(websocket.receive_text())

    assert created_event["type"] == "response.created"
    assert failed_event["type"] == "response.failed"
    assert failed_event["response"]["id"] == "resp_ws_idle"
    assert failed_event["response"]["error"]["code"] == "stream_idle_timeout"
    assert failed_event["response"]["error"]["message"] == "Upstream stream idle timeout"
    assert fake_upstream.closed is True
    assert connect_attempts["count"] == 2
    assert handled_error_codes == ["stream_idle_timeout"]
    assert followup_event["type"] == "error"
    assert followup_event["status"] == 503
    assert followup_event["error"]["code"] == "no_accounts"
    assert len(log_calls) == 1
    assert log_calls[0]["request_id"] == "resp_ws_idle"
    assert log_calls[0]["error_code"] == "stream_idle_timeout"
    assert log_calls[0]["error_message"] == "Upstream stream idle timeout"


def test_backend_responses_websocket_treats_typeless_upstream_error_as_terminal(app_instance, monkeypatch):
    fake_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_raw_error", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "error": {
                            "type": "invalid_request_error",
                            "message": "No tool output found for function call call_missing.",
                            "param": "input",
                        },
                        "status": 400,
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    log_calls: list[dict[str, object]] = []
    connect_attempts = {"count": 0}

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del self, headers, sticky_key, sticky_kind, reallocate_sticky, sticky_max_age_seconds
        del prefer_earlier_reset, routing_strategy, model, request_state, api_key
        del client_send_lock, websocket
        connect_attempts["count"] += 1
        return SimpleNamespace(id="acct_ws_proxy"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            created_event = json.loads(websocket.receive_text())
            error_event = json.loads(websocket.receive_text())

    assert created_event["type"] == "response.created"
    assert error_event["status"] == 400
    assert error_event["error"]["type"] == "invalid_request_error"
    assert error_event["error"]["param"] == "input"
    assert connect_attempts["count"] == 1
    assert len(log_calls) == 1
    assert log_calls[0]["request_id"] == "resp_ws_raw_error"
    assert log_calls[0]["status"] == "error"
    assert log_calls[0]["error_code"] == "invalid_request_error"
    assert log_calls[0]["error_message"] == "No tool output found for function call call_missing."


def test_backend_responses_websocket_emits_terminal_failure_when_upstream_send_breaks(app_instance, monkeypatch):
    fake_upstream = _FailingSendUpstreamWebSocket([])
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_proxy"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            failed_event = json.loads(websocket.receive_text())

    assert failed_event["type"] == "response.failed"
    assert failed_event["response"]["error"]["code"] == "stream_incomplete"
    assert failed_event["response"]["error"]["message"] == "Upstream websocket closed before response.completed"
    assert len(log_calls) == 1
    assert log_calls[0]["error_code"] == "stream_incomplete"
    assert log_calls[0]["status"] == "error"


@pytest.mark.parametrize("phase", ["consumer_backpressure", "websocket_receive", "unknown-secret-phase"])
@pytest.mark.parametrize("existing_phase", [None, "upstream"])
def test_backend_responses_websocket_logs_native_receive_failure_phase(
    app_instance, monkeypatch, phase, existing_phase
):
    from app.core.clients.native_egress import NativeEgressTransportError, NativeWebSocketMessage
    from app.core.clients.proxy_websocket import NativeUpstreamWebSocket

    class FailingNativeSocket:
        def __init__(self):
            self.sent = asyncio.Event()
            self.received_created = False

        async def send_text(self, text):
            self.sent.set()

        async def receive(self) -> NativeWebSocketMessage:
            await self.sent.wait()
            if not self.received_created:
                self.received_created = True
                return NativeWebSocketMessage(
                    kind="text",
                    text=json.dumps(
                        {"type": "response.created", "response": {"id": "resp_failure_phase", "status": "in_progress"}}
                    ),
                )
            raise NativeEgressTransportError("private helper detail", failure_phase=phase)

        async def close(self, **kwargs):
            pass

        def response_header(self, name):
            return None

    fake_upstream = NativeUpstreamWebSocket(cast(Any, FailingNativeSocket()))
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        request_state.failure_phase_override = existing_phase
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_proxy"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            assert json.loads(websocket.receive_text())["type"] == "response.created"
            failed_event = json.loads(websocket.receive_text())

    assert failed_event["type"] == "response.failed"
    assert failed_event["response"]["error"]["code"] == "stream_incomplete"
    assert (
        failed_event["response"]["error"]["message"]
        == "Upstream websocket closed before response.completed: Upstream websocket receive failed"
    )
    assert len(log_calls) == 1
    assert log_calls[0]["error_code"] == "stream_incomplete"
    assert log_calls[0]["status"] == "error"
    assert log_calls[0]["failure_phase"] == (existing_phase or (None if phase == "unknown-secret-phase" else phase))
    assert "private helper detail" not in json.dumps(failed_event)
    assert "private helper detail" not in repr(log_calls)


@pytest.mark.parametrize("interpret", [False, True], ids=["opaque", "interpreted"])
def test_backend_responses_websocket_native_burst_reaches_completion(app_instance, monkeypatch, interpret):
    from unittest.mock import Mock

    from app.core.clients.native_egress import NativeEgressWebSocket
    from app.core.clients.proxy_websocket import NativeUpstreamWebSocket

    sockets = []
    log_calls = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def fake_connect(self, headers, **kwargs):
        events = asyncio.Queue()

        async def send_command(process, generation, command):
            request_id = command["request_id"]
            if command["type"] == "websocket_send_text":
                frames: list[dict[str, Any]] = [
                    {"type": "response.created", "response": {"id": "resp_burst", "status": "in_progress"}}
                ]
                frames += [
                    {
                        "type": "response.output_text.delta",
                        "response_id": "resp_burst",
                        "delta": f"{i},",
                        "output_index": 0,
                        "content_index": 0,
                    }
                    for i in range(512)
                ]
                frames += [{"type": "response.completed", "response": {"id": "resp_burst", "status": "completed"}}]
                for sequence, payload in enumerate(frames):
                    events.put_nowait(
                        {
                            "type": "websocket_responses_text" if interpret else "websocket_text",
                            "request_id": request_id,
                            "text": json.dumps(payload),
                            **(
                                {
                                    "event_type": payload["type"],
                                    "payload": payload,
                                    "payload_response_id": "resp_burst",
                                    "sequence_number": sequence,
                                }
                                if interpret
                                else {}
                            ),
                        }
                    )
            # A real helper may flush a burst before the send acknowledgment.
            events.put_nowait({"type": "websocket_sent", "command_id": command["command_id"]})
            if command["type"] == "websocket_close":
                events.put_nowait({"type": "websocket_close", "code": 1000, "reason": ""})

        native = NativeEgressWebSocket(
            client=cast(
                Any,
                SimpleNamespace(
                    _send_command=send_command,
                    _finish_request=Mock(),
                    _abort_request=AsyncMock(),
                    _cancel_request=AsyncMock(),
                ),
            ),
            process=cast(Any, object()),
            request_id="native-burst",
            generation=1,
            status=101,
            headers=(),
            events=events,
            max_message_bytes=1024 * 1024,
        )
        sockets.append(native)
        return SimpleNamespace(id="acct_ws_proxy"), NativeUpstreamWebSocket(native)

    async def fake_write_log(self, **kwargs):
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", AsyncMock(return_value=None))
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", AsyncMock(return_value=None))
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_log)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_json(
                {
                    "type": "response.create",
                    "model": "gpt-5.4",
                    "instructions": "",
                    "input": [{"role": "user", "content": [{"type": "input_text", "text": "burst"}]}],
                }
            )
            assert websocket.receive_json()["type"] == "response.created"
            for index in range(512):
                frame = websocket.receive_json()
                assert frame["type"] == "response.output_text.delta"
                assert frame["delta"] == f"{index},"
            assert websocket.receive_json()["type"] == "response.completed"

    assert len(log_calls) == 1
    assert log_calls[0]["status"] == "success"
    assert all(socket._pump_task.done() for socket in sockets)


_HOSTED_SCREENSHOT_TURN: list[dict[str, Any]] = [
    {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
    {"type": "computer_call", "call_id": "call-screenshot", "action": {"type": "screenshot"}},
    {
        "type": "computer_call_output",
        "call_id": "call-screenshot",
        "output": {"type": "computer_screenshot", "image_url": "data:image/png;base64," + "A" * 256},
    },
]


@pytest.mark.parametrize(
    ("request_input", "names_hosted_screenshot"),
    [
        ([{"role": "user", "content": [{"type": "input_text", "text": "x" * 256}]}], False),
        # Slimming leaves a hosted computer screenshot in place, so the error names it (#1950).
        (_HOSTED_SCREENSHOT_TURN, True),
    ],
    ids=["text", "hosted-screenshot"],
)
def test_backend_responses_websocket_rejects_oversized_response_create_before_upstream(
    app_instance,
    monkeypatch,
    tmp_path,
    request_input,
    names_hosted_screenshot,
):
    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fail_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        raise AssertionError("oversized response.create must fail before upstream websocket connect")

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module, "_UPSTREAM_RESPONSE_CREATE_WARN_BYTES", 64)
    monkeypatch.setattr(proxy_module, "_UPSTREAM_RESPONSE_CREATE_MAX_BYTES", 128)
    monkeypatch.setattr(proxy_module, "_OVERSIZED_RESPONSE_CREATE_DUMP_DIR", tmp_path)
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fail_connect_proxy_websocket)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": request_input,
        "stream": True,
    }

    def send_oversized_request() -> dict[str, Any]:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            return json.loads(websocket.receive_text())

    with TestClient(app_instance) as client:
        error_event = send_oversized_request()
    assert error_event["type"] == "error"
    assert error_event["status"] == 400
    assert error_event["error"]["code"] == "payload_too_large"
    assert error_event["error"]["type"] == "invalid_request_error"
    assert error_event["error"]["param"] == "input"
    assert "response.create is too large for upstream websocket" in error_event["error"]["message"]
    screenshot_note = "a hosted computer screenshot (computer_call_output with a computer_screenshot output)"
    assert (screenshot_note in error_event["error"]["message"]) is names_hosted_screenshot

    meta_files = list(tmp_path.glob("*.meta.json"))
    assert len(meta_files) == 1
    meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
    assert meta["reason"]["error_code"] == "payload_too_large"
    assert meta["request"]["transport"] == "websocket"
    assert meta["request"]["request_text_bytes"] > 128

    with TestClient(app_instance) as client:
        duplicate_event = send_oversized_request()
    assert duplicate_event["status"] == 400
    assert len(list(tmp_path.glob("*.response-create.json.gz"))) == 1
    assert len(list(tmp_path.glob("*.meta.json"))) == 1
    meta_files[0].unlink()
    with TestClient(app_instance) as client:
        orphan_retry_event = send_oversized_request()
    assert orphan_retry_event["status"] == 400
    complete_pairs = [
        dump_path
        for dump_path in tmp_path.glob("*.response-create.json.gz")
        if (tmp_path / f"{dump_path.name[: -len('.response-create.json.gz')]}.meta.json").exists()
    ]
    assert complete_pairs


def test_backend_responses_websocket_rejects_non_terminal_compaction_trigger_before_upstream(
    app_instance,
    monkeypatch,
):
    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fail_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        raise AssertionError("malformed compaction trigger must fail before upstream websocket connect")

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fail_connect_proxy_websocket)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
            {"type": "compaction_trigger"},
            {"role": "developer", "content": [{"type": "input_text", "text": "still trailing"}]},
        ],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            error_event = json.loads(websocket.receive_text())

    assert error_event["type"] == "error"
    assert error_event["status"] == 400
    assert error_event["error"]["code"] == "invalid_request_error"
    assert error_event["error"]["type"] == "invalid_request_error"
    assert error_event["error"]["param"] == "input"
    assert (
        "compaction_trigger must appear exactly once as the final top-level input item"
        in error_event["error"]["message"]
    )


def test_backend_responses_websocket_slims_historical_inline_artifacts_and_succeeds(
    app_instance,
    monkeypatch,
):
    fake_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": "resp_ws_slim", "object": "response", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_slim",
                            "object": "response",
                            "status": "completed",
                            "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_proxy"), fake_upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module, "_UPSTREAM_RESPONSE_CREATE_WARN_BYTES", 64)
    monkeypatch.setattr(proxy_module, "_UPSTREAM_RESPONSE_CREATE_MAX_BYTES", 512)
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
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
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            created_event = json.loads(websocket.receive_text())
            completed_event = json.loads(websocket.receive_text())

    assert created_event["type"] == "response.created"
    assert completed_event["type"] == "response.completed"
    sent_payload = json.loads(fake_upstream.sent_text[0])
    assert sent_payload["input"][-1]["content"][0]["text"] == "ping"
    assert "data:image/" not in json.dumps(sent_payload["input"], ensure_ascii=True)
    assert "historical tool output" in json.dumps(sent_payload["input"], ensure_ascii=True)


@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
def test_websocket_clean_idle_close_notifies_only_codex_clients(app_instance, monkeypatch, path):
    first_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_first", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_first",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage("close", close_code=1000),
        ]
    )
    second_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_second", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_second",
                            "status": "completed",
                            "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    upstreams = [first_upstream, second_upstream]
    connect_models: list[str | None] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        connect_models.append(model)
        return SimpleNamespace(id=f"acct_ws_proxy_{len(connect_models)}"), upstreams[len(connect_models) - 1]

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
    }
    second_request = {
        "type": "response.create",
        "model": "gpt-5.5",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "again"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(path) as websocket:
            websocket.send_text(json.dumps(request_payload))
            first_events = [json.loads(websocket.receive_text()) for _ in range(2)]

            if path == "/backend-api/codex/responses":
                with pytest.raises(WebSocketDisconnect) as closed:
                    websocket.receive_text()
                assert closed.value.code == 1012
            else:
                websocket.send_text(json.dumps(second_request))
                second_events = [json.loads(websocket.receive_text()) for _ in range(2)]
                assert [event["type"] for event in second_events] == ["response.created", "response.completed"]

    assert [event["type"] for event in first_events] == ["response.created", "response.completed"]
    assert connect_models == (["gpt-5.4"] if path == "/backend-api/codex/responses" else ["gpt-5.4", "gpt-5.5"])


def test_backend_responses_websocket_reclaims_idle_downstream_session_and_upstream(app_instance, monkeypatch):
    fake_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_idle_client", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_idle_client",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    runtime_settings = _websocket_settings(proxy_downstream_websocket_idle_timeout_seconds=0.1)

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_proxy"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module, "get_settings", lambda: runtime_settings)
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            created_event = json.loads(websocket.receive_text())
            completed_event = json.loads(websocket.receive_text())

            with pytest.raises(WebSocketDisconnect) as exc_info:
                websocket.receive_text()

    assert created_event["type"] == "response.created"
    assert completed_event["type"] == "response.completed"
    assert exc_info.value.code == 1001
    assert exc_info.value.reason == "Idle downstream websocket timeout"
    assert fake_upstream.closed is True
    assert len(log_calls) == 1
    assert log_calls[0]["request_id"] == "resp_ws_idle_client"
    assert log_calls[0]["status"] == "success"


def test_backend_responses_websocket_does_not_expire_downstream_while_request_pending(app_instance, monkeypatch):
    fake_upstream = _DelayedUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": "resp_ws_pending", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_pending",
                            "status": "completed",
                            "usage": {"input_tokens": 2, "output_tokens": 3, "total_tokens": 5},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ],
        delays=[0.12, 0.12],
    )
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    runtime_settings = _websocket_settings(
        proxy_downstream_websocket_idle_timeout_seconds=0.1,
        # Keep the upstream stream budget above both delayed messages. The
        # assertion targets the downstream idle guard, not an upstream idle
        # timeout; a slower CI runner must not turn the fixture into a race.
        stream_idle_timeout_seconds=0.5,
    )

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_proxy"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module, "get_settings", lambda: runtime_settings)
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            created_event = json.loads(websocket.receive_text())
            completed_event = json.loads(websocket.receive_text())

    assert created_event["type"] == "response.created"
    assert completed_event["type"] == "response.completed"
    assert fake_upstream.closed is True
    assert len(log_calls) == 1
    assert log_calls[0]["request_id"] == "resp_ws_pending"
    assert log_calls[0]["status"] == "success"


def test_backend_responses_websocket_reconnects_after_account_health_failure(app_instance, monkeypatch):
    first_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_fail", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.failed",
                        "response": {
                            "id": "resp_ws_fail",
                            "status": "failed",
                            "error": {"code": "rate_limit_exceeded", "message": "slow down"},
                            "usage": {"input_tokens": 1, "output_tokens": 0, "total_tokens": 1},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    second_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_ok", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_ok",
                            "status": "completed",
                            "usage": {"input_tokens": 2, "output_tokens": 3, "total_tokens": 5},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    upstreams = [first_upstream, second_upstream]
    connect_models: list[str | None] = []
    handled_error_codes: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        upstream = upstreams[len(connect_models)]
        connect_models.append(model)
        return SimpleNamespace(id=f"acct_ws_proxy_{len(connect_models)}"), upstream

    async def fake_handle_stream_error(self, account, error, code, **_kwargs):
        del self, account, error
        handled_error_codes.append(code)

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    first_request = {
        "type": "response.create",
        "model": "gpt-5.1",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "first"}]}],
        "stream": True,
    }
    second_request = {
        "type": "response.create",
        "model": "gpt-5.2",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "second"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(first_request))
            failed_events = [json.loads(websocket.receive_text()) for _ in range(2)]

            websocket.send_text(json.dumps(second_request))
            success_events = [json.loads(websocket.receive_text()) for _ in range(2)]

    assert [event["type"] for event in failed_events] == ["response.created", "response.failed"]
    assert failed_events[1]["response"]["error"]["code"] == "rate_limit_exceeded"
    assert [event["type"] for event in success_events] == ["response.created", "response.completed"]
    assert connect_models == ["gpt-5.1", "gpt-5.2"]
    assert handled_error_codes == ["rate_limit_exceeded"]
    assert first_upstream.closed is True
    _assert_upstream_payloads(
        first_upstream.sent_text,
        [
            {
                "model": "gpt-5.1",
                "instructions": "",
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "first"}]}],
                "store": False,
                "include": [],
                "type": "response.create",
            }
        ],
    )
    _assert_upstream_payloads(
        second_upstream.sent_text,
        [
            {
                "model": "gpt-5.2",
                "instructions": "",
                "input": [{"role": "user", "content": [{"type": "input_text", "text": "second"}]}],
                "store": False,
                "include": [],
                "type": "response.create",
            }
        ],
    )


def test_backend_responses_websocket_transparently_retries_precreated_usage_limit_reached(app_instance, monkeypatch):
    first_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.failed",
                        "response": {
                            "id": "resp_ws_quota_fail",
                            "status": "failed",
                            "error": {"code": "usage_limit_reached", "message": "usage limit reached"},
                            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        ]
    )
    second_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_quota_ok", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_quota_ok",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    upstreams = [first_upstream, second_upstream]
    connect_models: list[str | None] = []
    handled_error_codes: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        upstream = upstreams[len(connect_models)]
        connect_models.append(model)
        return SimpleNamespace(id=f"acct_ws_proxy_{len(connect_models)}"), upstream

    async def fake_handle_stream_error(self, account, error, code, **_kwargs):
        del self, account, error
        handled_error_codes.append(code)

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.1",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "retry once"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            first_event = json.loads(websocket.receive_text())
            assert first_event["type"] == "response.created"
            second_event = json.loads(websocket.receive_text())

    assert second_event["type"] == "response.completed"
    assert connect_models == ["gpt-5.1", "gpt-5.1"]
    assert handled_error_codes == ["usage_limit_reached"]
    assert len(first_upstream.sent_text) == 1
    assert len(second_upstream.sent_text) == 1
    assert _without_installation_metadata(json.loads(first_upstream.sent_text[0])) == _without_installation_metadata(
        json.loads(second_upstream.sent_text[0])
    )


def test_backend_responses_websocket_transparently_retries_precreated_error_usage_limit_reached(
    app_instance,
    monkeypatch,
):
    first_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "error",
                        "status": 429,
                        "error": {
                            "type": "invalid_request_error",
                            "code": "usage_limit_reached",
                            "message": "The usage limit has been reached",
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        ]
    )
    second_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {"type": "response.created", "response": {"id": "resp_ws_quota_ok_err", "status": "in_progress"}},
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_quota_ok_err",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    upstreams = [first_upstream, second_upstream]
    connect_models: list[str | None] = []
    handled_error_codes: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        upstream = upstreams[len(connect_models)]
        connect_models.append(model)
        return SimpleNamespace(id=f"acct_ws_proxy_{len(connect_models)}"), upstream

    async def fake_handle_stream_error(self, account, error, code, **_kwargs):
        del self, account, error
        handled_error_codes.append(code)

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.1",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "retry once"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            first_event = json.loads(websocket.receive_text())
            second_event = json.loads(websocket.receive_text())

    assert first_event["type"] == "response.created"
    assert second_event["type"] == "response.completed"
    assert connect_models == ["gpt-5.1", "gpt-5.1"]
    assert handled_error_codes == ["usage_limit_reached"]
    assert len(first_upstream.sent_text) == 1
    assert len(second_upstream.sent_text) == 1
    assert _without_installation_metadata(json.loads(first_upstream.sent_text[0])) == _without_installation_metadata(
        json.loads(second_upstream.sent_text[0])
    )


def test_backend_responses_websocket_retries_stale_account_model_route_on_another_account(
    app_instance,
    monkeypatch,
):
    first_upstream = _FakeUpstreamWebSocket(
        [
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
                                "The 'gpt-5.6-sol' model is not supported when using Codex with a ChatGPT account."
                            ),
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        ]
    )
    second_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": "resp_ws_model_supported", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_model_supported",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    upstreams = [first_upstream, second_upstream]
    account_ids = ["acct_ws_model_rejected", "acct_ws_model_supported"]
    connect_models: list[str | None] = []
    excluded_snapshots: list[set[str]] = []
    handled_error_codes: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            api_key,
            client_send_lock,
            websocket,
        )
        index = len(connect_models)
        connect_models.append(model)
        excluded_snapshots.append(set(request_state.excluded_account_ids))
        return SimpleNamespace(id=account_ids[index]), upstreams[index]

    async def fake_handle_stream_error(self, account, error, code, **_kwargs):
        del self, account, error
        handled_error_codes.append(code)

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "retry safely"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            first_event = json.loads(websocket.receive_text())
            second_event = json.loads(websocket.receive_text())

    assert first_event["type"] == "response.created"
    assert second_event["type"] == "response.completed"
    assert connect_models == ["gpt-5.6-sol", "gpt-5.6-sol"]
    assert excluded_snapshots == [set(), {account_ids[0]}]
    assert handled_error_codes == []
    assert first_upstream.closed is True
    assert len(first_upstream.sent_text) == 1
    assert len(second_upstream.sent_text) == 1
    assert _without_installation_metadata(json.loads(first_upstream.sent_text[0])) == _without_installation_metadata(
        json.loads(second_upstream.sent_text[0])
    )


@pytest.mark.parametrize("ws_route", ["/backend-api/codex/responses", "/v1/responses"], ids=["native", "v1"])
@pytest.mark.parametrize("failover_enabled", [True, False], ids=["enabled", "dashboard_disabled"])
def test_backend_responses_websocket_model_not_found_failover(app_instance, monkeypatch, ws_route, failover_enabled):
    error = {
        "type": "invalid_request_error",
        "code": "model_not_found",
        "message": "The selected model is at capacity.",
        "param": "model",
    }
    first_upstream = _SequencedUpstreamWebSocket(
        [], deferred_message_batches=[[_ws_event({"type": "error", "status": 404, "error": error})]]
    )
    second_upstream = _FakeUpstreamWebSocket(_websocket_response_batch("resp_ws_model_not_found_retried"))
    upstreams = [first_upstream, second_upstream]
    account_ids = ["acct_ws_model_not_found_a", "acct_ws_model_not_found_b"]
    selected_accounts: list[str] = []
    excluded_snapshots: list[set[str]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings(deterministic_failover_enabled=failover_enabled)

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self, headers, *, request_state, model, api_key, client_send_lock, websocket, **kwargs
    ):
        del self, headers, model, api_key, client_send_lock, websocket, kwargs
        index = len(selected_accounts)
        selected_accounts.append(account_ids[index])
        excluded_snapshots.append(set(request_state.excluded_account_ids))
        return SimpleNamespace(id=account_ids[index]), upstreams[index]

    async def fake_handle_stream_error(self, account, error, code):
        del self, account, error
        assert code == "model_not_found"

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    with TestClient(app_instance) as client:
        with client.websocket_connect(ws_route) as websocket:
            websocket.send_text(json.dumps(_websocket_response_create("retry model rejection")))
            events, disconnect = _receive_until_terminal(websocket)

    assert disconnect is None
    if failover_enabled:
        assert [event["type"] for event in events] == ["response.created", "response.completed"]
        assert selected_accounts == account_ids
        assert excluded_snapshots == [set(), {account_ids[0]}]
    else:
        assert [event["type"] for event in events] == ["error"]
        assert events[-1]["status"] == 404
        assert events[-1]["error"] == error
        assert selected_accounts == account_ids[:1]
        assert excluded_snapshots == [set()]
        assert not second_upstream.sent_text
    assert len(first_upstream.sent_text) == 1


@pytest.mark.parametrize("ws_route", ["/backend-api/codex/responses", "/v1/responses"], ids=["native", "v1"])
def test_backend_responses_websocket_model_not_found_after_created_surfaces_unchanged(
    app_instance, monkeypatch, ws_route
):
    """Exact model_not_found after response.created must fail closed even with capacity wording."""
    error = {
        "type": "invalid_request_error",
        "code": "model_not_found",
        "message": "The selected model is at capacity.",
        "param": "model",
    }
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _ws_event({"type": "response.created", "response": {"id": "resp_ws_model_accepted"}}),
                _ws_event({"type": "error", "status": 404, "error": error}),
            ]
        ],
    )
    connect_calls: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings(deterministic_failover_enabled=True)

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self, headers, *, request_state, model, api_key, client_send_lock, websocket, **kwargs
    ):
        del self, headers, request_state, model, api_key, client_send_lock, websocket, kwargs
        connect_calls.append("acct_ws_model_after_created")
        return SimpleNamespace(id="acct_ws_model_after_created"), first_upstream

    async def fake_handle_stream_error(self, account, error_payload, code):
        del self, account, error_payload, code

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    with TestClient(app_instance) as client:
        with client.websocket_connect(ws_route) as websocket:
            websocket.send_text(json.dumps(_websocket_response_create("after created")))
            events, disconnect = _receive_until_terminal(websocket)

    assert disconnect is None
    assert [event["type"] for event in events] == ["response.created", "error"]
    assert events[-1]["status"] == 404
    assert events[-1]["error"] == error
    assert connect_calls == ["acct_ws_model_after_created"]
    assert len(first_upstream.sent_text) == 1


@pytest.mark.parametrize(
    ("replacement_rejects", "auth_requires_reauth", "replacement_refreshes"),
    [(False, False, False), (True, False, False), (True, False, True), (False, True, False)],
    ids=["recovers", "bounded_rejection", "bounded_after_replacement_refresh", "reauth_without_refresh"],
)
def test_backend_responses_websocket_retries_model_not_found_after_temporary_preference(
    app_instance,
    monkeypatch,
    replacement_rejects,
    auth_requires_reauth,
    replacement_refreshes,
):
    """Only a completed auth refresh preserves the movable model-rejection budget."""
    auth_rejection = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 401,
                            "error": {
                                "type": "authentication_error",
                                "code": "invalid_api_key",
                                "message": (
                                    "Your session has ended. Please log in again."
                                    if auth_requires_reauth
                                    else "token invalidated"
                                ),
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            ]
        ],
    )
    model_rejection_batch = [
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "error",
                    "status": 404,
                    "error": {
                        "type": "invalid_request_error",
                        "code": "model_not_found",
                        "message": "The model `gpt-5.5` does not exist or you do not have access to it.",
                    },
                },
                separators=(",", ":"),
            ),
        )
    ]
    replacement_model_rejection_batch = [
        _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "error",
                    "status": 404,
                    "error": {
                        "type": "invalid_request_error",
                        "code": "model_not_found",
                        "message": "Replacement model unavailable after refresh.",
                    },
                },
                separators=(",", ":"),
            ),
        )
    ]
    model_rejection = _SequencedUpstreamWebSocket([], deferred_message_batches=[model_rejection_batch])
    if replacement_refreshes:
        replacement_auth_rejection = _SequencedUpstreamWebSocket(
            [],
            deferred_message_batches=[
                [
                    _FakeUpstreamMessage(
                        "text",
                        text=json.dumps(
                            {
                                "type": "error",
                                "status": 401,
                                "error": {
                                    "type": "authentication_error",
                                    "code": "invalid_api_key",
                                    "message": "token invalidated on replacement",
                                },
                            },
                            separators=(",", ":"),
                        ),
                    )
                ]
            ],
        )
        recovered = _SequencedUpstreamWebSocket([], deferred_message_batches=[replacement_model_rejection_batch])
        upstreams = [auth_rejection, model_rejection, replacement_auth_rejection, recovered]
    else:
        recovered = _SequencedUpstreamWebSocket(
            [],
            deferred_message_batches=[
                model_rejection_batch
                if replacement_rejects
                else _websocket_response_batch("resp_ws_model_not_found_after_refresh")
            ],
        )
        upstreams = [auth_rejection, model_rejection, recovered]
    account_ids = ["acct_ws_refresh_a", "acct_ws_refresh_b"]
    accounts = [SimpleNamespace(id=account_id, security_work_authorized=False) for account_id in account_ids]
    selections: list[tuple[str, str | None, str | None, set[str], bool]] = []
    refreshes: list[tuple[str, bool]] = []
    opened_accounts: list[str] = []
    permanent_failures: list[tuple[str, str]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def select_account(
        self, *args, request_state, preferred_account_id, require_preferred_account, exclude_account_ids, **kwargs
    ):
        del self, args, kwargs
        if preferred_account_id in {account.id for account in accounts} and (
            preferred_account_id not in exclude_account_ids
        ):
            account = next(item for item in accounts if item.id == preferred_account_id)
        else:
            candidates = [item for item in accounts if item.id not in exclude_account_ids]
            assert candidates, f"unexpected third selection attempt with excluded={exclude_account_ids}"
            account = candidates[0]
        selections.append(
            (
                account.id,
                preferred_account_id,
                request_state.force_refresh_account_id,
                set(exclude_account_ids),
                require_preferred_account,
            )
        )
        return account

    async def ensure_fresh(self, account, *, force=False, timeout_seconds=None):
        del self, timeout_seconds
        refreshes.append((account.id, force))
        return account

    async def open_upstream(self, account, headers, *, timeout_seconds, request_state=None):
        del self, headers, timeout_seconds, request_state
        opened_accounts.append(account.id)
        return upstreams[len(opened_accounts) - 1]

    async def fake_handle_stream_error(self, account, error, code):
        del self, account, error
        assert code == "model_not_found"

    async def mark_permanent_failure(self, account, error_code):
        del self
        permanent_failures.append((account.id, error_code))

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_select_websocket_connect_account", select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module.ProxyService, "_open_upstream_websocket_with_budget", open_upstream)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)
    monkeypatch.setattr(proxy_module.LoadBalancer, "mark_permanent_failure", mark_permanent_failure)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(_websocket_response_create("retry after refresh")))
            first_event = json.loads(websocket.receive_text())
            if not replacement_rejects and not auth_requires_reauth:
                completed = json.loads(websocket.receive_text())

    if replacement_rejects or auth_requires_reauth:
        assert first_event["type"] == "error"
        assert first_event["status"] == 404
        assert first_event["error"]["code"] == "model_not_found"
        if replacement_refreshes:
            assert first_event["error"]["message"] == "Replacement model unavailable after refresh."
    else:
        assert first_event["type"] == "response.created"
        assert completed["type"] == "response.completed"
    if auth_requires_reauth:
        assert opened_accounts == [account_ids[0], account_ids[1]]
        assert refreshes == [(account_ids[0], False), (account_ids[1], False)]
        assert selections == [
            (account_ids[0], None, None, set(), False),
            (account_ids[1], None, None, {account_ids[0]}, False),
        ]
        assert permanent_failures == [(account_ids[0], "account_session_expired")]
    elif replacement_refreshes:
        assert opened_accounts == [account_ids[0], account_ids[0], account_ids[1], account_ids[1]]
        assert refreshes == [
            (account_ids[0], False),
            (account_ids[0], True),
            (account_ids[1], False),
            (account_ids[1], True),
        ]
        assert selections == [
            (account_ids[0], None, None, set(), False),
            (account_ids[0], account_ids[0], account_ids[0], set(), False),
            (account_ids[1], account_ids[0], None, {account_ids[0]}, False),
            (account_ids[1], account_ids[1], account_ids[1], {account_ids[0]}, False),
        ]
        assert permanent_failures == []
    else:
        assert opened_accounts == [account_ids[0], account_ids[0], account_ids[1]]
        assert refreshes == [(account_ids[0], False), (account_ids[0], True), (account_ids[1], False)]
        assert selections == [
            (account_ids[0], None, None, set(), False),
            (account_ids[0], account_ids[0], account_ids[0], set(), False),
            (account_ids[1], account_ids[0], None, {account_ids[0]}, False),
        ]
        assert permanent_failures == []


def test_backend_responses_websocket_exhausted_model_not_found_preserves_original_envelope(
    app_instance,
    monkeypatch,
):
    """A movable pre-created retry must not replace its 404 with no_accounts."""
    rejected_account = "acct_ws_model_not_found_only"
    message = "The model `gpt-5.5` does not exist or you do not have access to it."
    rejected = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "error",
                        "status": 404,
                        "error": {
                            "type": "invalid_request_error",
                            "code": "model_not_found",
                            "message": message,
                            "param": "model",
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        ]
    )
    selections: list[set[str]] = []
    opened_accounts: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def select_account(self, deadline, **kwargs):
        del self, deadline
        excluded = set(kwargs["exclude_account_ids"])
        selections.append(excluded)
        if rejected_account not in excluded:
            return proxy_module.AccountSelection(
                account=Account(id=rejected_account, security_work_authorized=False),
                error_message=None,
            )
        return proxy_module.AccountSelection(
            account=None,
            error_message="No active accounts available",
            error_code="no_accounts",
        )

    async def ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    async def open_upstream(self, account, headers, *, timeout_seconds, request_state=None):
        del self, headers, timeout_seconds, request_state
        opened_accounts.append(account.id)
        return rejected

    async def fake_handle_stream_error(self, account, error, code):
        del self, account, error, code

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget_compatible", select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module.ProxyService, "_open_upstream_websocket_with_budget", open_upstream)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(_websocket_response_create("retry only account")))
            event = json.loads(websocket.receive_text())

    assert selections == [set(), {rejected_account}]
    assert opened_accounts == [rejected_account]
    assert event == {
        "type": "error",
        "status": 404,
        "error": {
            "type": "invalid_request_error",
            "code": "model_not_found",
            "message": message,
            "param": "model",
        },
    }


def test_backend_responses_websocket_rechecks_owner_after_account_selection(app_instance, monkeypatch):
    account = SimpleNamespace(id="acct_ws_non_neutral_owner", security_work_authorized=False)
    selections: list[tuple[set[str], bool]] = []
    message = "The model `gpt-5.5` does not exist or you do not have access to it."

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def select_account(self, deadline, **kwargs):
        del self, deadline
        excluded = set(kwargs.get("exclude_account_ids") or set())
        require_preferred_account = not kwargs.get("fallback_on_preferred_account_unavailable", True)
        selections.append((excluded, require_preferred_account))
        if excluded:
            return SimpleNamespace(
                account=None,
                error_code="no_accounts",
                error_message="No active accounts available",
                lease=None,
                hard_affinity_owner_excluded=False,
            )
        return SimpleNamespace(
            account=account,
            error_code=None,
            error_message=None,
            lease=None,
            hard_affinity_owner_excluded=False,
        )

    async def reject_connect(self, selected_account, headers, **kwargs):
        del headers, kwargs
        assert selected_account.id == account.id
        payload = proxy_module.openai_error("model_not_found", message, error_type="invalid_request_error")
        payload["error"]["param"] = "model"
        raise proxy_module.ProxyResponseError(404, payload)

    async def classify_connect_error(self, selected_account, exc):
        del selected_account, exc
        return {"failure_class": "retryable_transient"}

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget_compatible", select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_try_open_websocket_connect_attempt", reject_connect)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_websocket_connect_error", classify_connect_error)

    request = _websocket_response_create("keep this reasoning request on its selected account")
    request["input"] = [{"type": "reasoning", "id": "rs_owner", "encrypted_content": "owner-bound"}]
    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request))
            event = json.loads(websocket.receive_text())

    assert event == {
        "type": "error",
        "status": 404,
        "error": {
            "type": "invalid_request_error",
            "code": "model_not_found",
            "message": message,
            "param": "model",
        },
    }
    assert selections == [(set(), False)]


def test_backend_responses_websocket_previous_response_usage_limit_returns_upstream_unavailable(
    app_instance,
    monkeypatch,
):
    first_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "error",
                        "status": 429,
                        "error": {
                            "type": "invalid_request_error",
                            "code": "usage_limit_reached",
                            "message": "The usage limit has been reached",
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        ]
    )
    connect_models: list[str | None] = []
    captured_preferred_accounts: list[str | None] = []
    handled_error_codes: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del request_state
        del self, previous_response_id, api_key, session_id, surface
        return "acct_ws_proxy_owner"

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            api_key,
            client_send_lock,
            websocket,
        )
        connect_models.append(model)
        captured_preferred_accounts.append(request_state.preferred_account_id)
        return SimpleNamespace(id="acct_ws_proxy_owner"), first_upstream

    async def fake_handle_stream_error(self, account, error, code, **_kwargs):
        del self, account, error
        handled_error_codes.append(code)

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.1",
        "instructions": "",
        "previous_response_id": "resp_ws_prev_anchor",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "continue"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            event = json.loads(websocket.receive_text())

    assert event["type"] == "response.failed"
    assert event["response"]["error"]["code"] == "upstream_unavailable"
    assert event["response"]["error"]["message"] == "Previous response owner account is unavailable; retry later."
    assert connect_models == ["gpt-5.1"]
    assert captured_preferred_accounts == ["acct_ws_proxy_owner"]
    assert handled_error_codes == ["usage_limit_reached"]


def test_backend_responses_websocket_transparent_replay_emits_no_accounts_when_reconnect_fails(
    app_instance,
    monkeypatch,
):
    first_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.failed",
                        "response": {
                            "id": "resp_ws_quota_fail_no_accounts",
                            "status": "failed",
                            "error": {"code": "usage_limit_reached", "message": "usage limit reached"},
                            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        ]
    )
    connect_models: list[str | None] = []
    handled_error_codes: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            request_state,
            api_key,
        )
        connect_models.append(model)
        if len(connect_models) == 1:
            del client_send_lock, websocket
            return SimpleNamespace(id="acct_ws_proxy_1"), first_upstream
        async with client_send_lock:
            await websocket.send_text(
                json.dumps(
                    {
                        "type": "error",
                        "status": 503,
                        "error": {"code": "no_accounts", "message": "No active accounts available"},
                    }
                )
            )
        return None, None

    async def fake_handle_stream_error(self, account, error, code, **_kwargs):
        del self, account, error
        handled_error_codes.append(code)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.1",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "retry once"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            event = json.loads(websocket.receive_text())

    assert event["type"] == "error"
    assert event["status"] == 503
    assert event["error"]["code"] == "no_accounts"
    assert connect_models == ["gpt-5.1", "gpt-5.1"]
    assert handled_error_codes == ["usage_limit_reached"]
    assert first_upstream.closed is True


@pytest.mark.parametrize(
    "frame_error",
    [
        # No code and no type, which normalizes to ``upstream_error``.
        {"message": "The usage limit has been reached"},
        # The same rejection in the second-person wording, still code-less.
        {"message": "You've hit your usage limit."},
        # The coded form, which the code table already answered for.
        {"code": "usage_limit_reached", "message": "The usage limit has been reached"},
    ],
)
def test_backend_responses_websocket_usage_limit_frame_benches_the_account_without_a_code(
    app_instance,
    monkeypatch,
    frame_error,
):
    """The transport most of the fleet runs must read the frame the same way the HTTP path does.

    Upstream serializes the usage-limit rejection into a ``response.failed`` frame that carries no
    status and, at its own discretion, no error code. The account-health write is what retires this
    socket and lets the turn be replayed elsewhere, so a gate that reads only the code leaves the
    spent account both unbenched and still connected -- and the next turn is handed straight back
    to it. Whether the code was attached decides nothing about what the account can serve.
    """
    first_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.failed",
                        "response": {
                            "id": "resp_ws_frame_limit",
                            "status": "failed",
                            "error": frame_error,
                            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        ]
    )
    connect_models: list[str | None] = []
    handled_error_codes: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            request_state,
            api_key,
        )
        connect_models.append(model)
        if len(connect_models) == 1:
            del client_send_lock, websocket
            return SimpleNamespace(id="acct_ws_frame_limit_1"), first_upstream
        async with client_send_lock:
            await websocket.send_text(
                json.dumps(
                    {
                        "type": "error",
                        "status": 503,
                        "error": {"code": "no_accounts", "message": "No active accounts available"},
                    }
                )
            )
        return None, None

    async def fake_handle_stream_error(self, account, error, code, **_kwargs):
        del self, account, error
        handled_error_codes.append(code)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.1",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "retry once"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            event = json.loads(websocket.receive_text())

    assert handled_error_codes == ["usage_limit_reached"]
    assert event["type"] == "error"
    assert event["status"] == 503
    assert connect_models == ["gpt-5.1", "gpt-5.1"]
    assert first_upstream.closed is True


@pytest.mark.parametrize(
    ("frame_error", "expected_health_code"),
    [
        ({"message": "The usage limit has been reached"}, "upstream_error"),
        ({"code": "usage_limit_reached", "message": "The usage limit has been reached"}, "usage_limit_reached"),
    ],
)
def test_backend_responses_websocket_usage_limit_frame_after_a_visible_event_still_benches_it(
    app_instance,
    monkeypatch,
    frame_error,
    expected_health_code,
):
    """Downstream visibility forbids moving the turn, not recording what upstream said.

    ``response.created`` is already relayed, so the turn is committed to this account and the
    rejection is surfaced as-is -- replay is off the table and the account-health write is the only
    remedy left for the next turn. That write must not depend on upstream having attached the code.
    """
    first_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "response": {"id": "resp_ws_frame_visible", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.failed",
                        "response": {
                            "id": "resp_ws_frame_visible",
                            "status": "failed",
                            "error": frame_error,
                            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    connect_models: list[str | None] = []
    handled_error_codes: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        connect_models.append(model)
        return SimpleNamespace(id="acct_ws_frame_visible_1"), first_upstream

    async def fake_handle_stream_error(self, account, error, code, **_kwargs):
        del self, account, error
        handled_error_codes.append(code)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.1",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "committed"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            created_event = json.loads(websocket.receive_text())
            failed_event = json.loads(websocket.receive_text())

    assert created_event["type"] == "response.created"
    assert failed_event["type"] == "response.failed"
    assert connect_models == ["gpt-5.1"]
    # The code the health write is recorded under is whatever upstream sent; that it happens at
    # all is what the code table got wrong.
    assert handled_error_codes == [expected_health_code]


def test_backend_responses_websocket_unrelated_frame_without_a_code_leaves_the_account_alone(
    app_instance,
    monkeypatch,
):
    """The predicate is consulted, not bypassed: a code-less frame that says nothing about the
    account's usage limit is still surfaced on the spot, so no other rejection is widened into a
    bench-and-reconnect."""
    first_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.failed",
                        "response": {
                            "id": "resp_ws_frame_safety",
                            "status": "failed",
                            "error": {"message": "Your request was rejected as a result of our safety system."},
                            "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
                        },
                    },
                    separators=(",", ":"),
                ),
            )
        ]
    )
    connect_models: list[str | None] = []
    handled_error_codes: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        connect_models.append(model)
        return SimpleNamespace(id="acct_ws_frame_safety_1"), first_upstream

    async def fake_handle_stream_error(self, account, error, code, **_kwargs):
        del self, account, error
        handled_error_codes.append(code)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fake_handle_stream_error)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.1",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "no retry"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            event = json.loads(websocket.receive_text())

    assert handled_error_codes == []
    assert event["type"] == "response.failed"
    assert connect_models == ["gpt-5.1"]


def test_backend_responses_websocket_emits_no_accounts_error(app_instance, monkeypatch):
    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
    }

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        assert authorization is None
        return None

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            self,
        )
        async with client_send_lock:
            await websocket.send_text(json.dumps({"type": "error", "status": 503, "error": {"code": "no_accounts"}}))
        return None, None

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            event = json.loads(websocket.receive_text())

    assert event["type"] == "error"
    assert event["status"] == 503
    assert event["error"]["code"] == "no_accounts"


def test_backend_responses_websocket_attributes_generated_turns_on_prewarm_connection_as_normal(
    app_instance, monkeypatch
):
    fake_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.created", "response": {"id": "resp_ws_a", "status": "in_progress"}},
                        separators=(",", ":"),
                    ),
                )
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {"type": "response.created", "response": {"id": "resp_ws_b", "status": "in_progress"}},
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_ws_b",
                                "status": "completed",
                                "usage": {"input_tokens": 7, "output_tokens": 11, "total_tokens": 18},
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {
                                "id": "resp_ws_a",
                                "status": "completed",
                                "usage": {"input_tokens": 3, "output_tokens": 5, "total_tokens": 8},
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_proxy"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    first_request = {
        "type": "response.create",
        "model": "gpt-5.1",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "first"}]}],
        "stream": True,
    }
    second_request = {
        "type": "response.create",
        "model": "gpt-5.2",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "second"}]}],
        "stream": True,
    }

    headers = {
        "x-codex-turn-metadata": json.dumps(
            {"request_kind": "prewarm", "turn_id": "turn_connection_prewarm"},
            separators=(",", ":"),
        )
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses", headers=headers) as websocket:
            websocket.send_text(json.dumps(first_request))
            websocket.send_text(json.dumps(second_request))
            events = [json.loads(websocket.receive_text()) for _ in range(4)]

    assert [event["type"] for event in events] == [
        "response.created",
        "response.created",
        "response.completed",
        "response.completed",
    ]
    assert len(log_calls) == 2
    assert log_calls[0]["request_id"] == "resp_ws_b"
    assert log_calls[0]["model"] == "gpt-5.2"
    assert log_calls[0]["input_tokens"] == 7
    assert log_calls[0]["request_kind"] == "normal"
    assert log_calls[0]["connection_request_kind"] == "prewarm"
    assert log_calls[1]["request_id"] == "resp_ws_a"
    assert log_calls[1]["model"] == "gpt-5.1"
    assert log_calls[1]["input_tokens"] == 3
    assert log_calls[1]["request_kind"] == "normal"
    assert log_calls[1]["connection_request_kind"] == "prewarm"


def test_backend_responses_websocket_emits_response_failed_before_close_on_upstream_eof(app_instance, monkeypatch):
    def upstream_created_then_eof(
        response_id: str,
        *,
        sequence_number: int | None = None,
    ) -> _FakeUpstreamWebSocket:
        created_payload: dict[str, object] = {
            "type": "response.created",
            "response": {"id": response_id, "status": "in_progress"},
        }
        if sequence_number is not None:
            created_payload["sequence_number"] = sequence_number
        return _FakeUpstreamWebSocket(
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(created_payload, separators=(",", ":")),
                ),
                _FakeUpstreamMessage("close", close_code=1011),
            ]
        )

    upstreams = [
        upstream_created_then_eof("resp_ws_eof"),
        upstream_created_then_eof("resp_ws_eof_retry", sequence_number=1),
    ]
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_proxy"), upstreams.pop(0)

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            created_event = json.loads(websocket.receive_text())
            failed_event = json.loads(websocket.receive_text())

    assert created_event["type"] == "response.created"
    assert failed_event["type"] == "response.failed"
    assert failed_event["response"]["id"] == "resp_ws_eof"
    assert failed_event["response"]["error"]["code"] == "stream_incomplete"
    assert "close_code=1011" in failed_event["response"]["error"]["message"]
    assert len(log_calls) == 1
    assert log_calls[0]["request_id"] == "resp_ws_eof_retry"
    assert log_calls[0]["status"] == "error"
    assert log_calls[0]["error_code"] == "stream_incomplete"


def test_backend_responses_websocket_closes_before_replaying_exposed_sequence(
    app_instance,
    monkeypatch,
):
    first_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "sequence_number": 5,
                        "response": {"id": "resp_ws_sequenced_first", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage("close", close_code=1000),
        ]
    )
    replay_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "sequence_number": 0,
                        "response": {"id": "resp_ws_sequenced_replay", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.output_text.delta",
                        "sequence_number": 1,
                        "response_id": "resp_ws_sequenced_replay",
                        "item_id": "msg_replayed",
                        "output_index": 0,
                        "content_index": 0,
                        "delta": "replayed output",
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    upstreams = [first_upstream, replay_upstream]
    connect_calls = 0
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(self, headers, **kwargs):
        nonlocal connect_calls
        del self, headers, kwargs
        connect_calls += 1
        return SimpleNamespace(id="acct_ws_sequenced_close"), upstreams.pop(0)

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(json.dumps(request_payload))
            created_event = json.loads(websocket.receive_text())
            with pytest.raises(WebSocketDisconnect) as disconnect:
                websocket.receive_text()

    assert created_event["type"] == "response.created"
    assert created_event["sequence_number"] == 5
    assert disconnect.value.code == 1011
    assert connect_calls == 1
    assert upstreams == [replay_upstream]
    assert len(log_calls) == 1
    assert log_calls[0]["request_id"] == "resp_ws_sequenced_first"
    assert log_calls[0]["status"] == "error"
    assert log_calls[0]["error_code"] == "stream_incomplete"


@pytest.mark.parametrize(("terminal_sequence", "expect_recovery"), [(1, True), (0, False)])
def test_backend_responses_websocket_recovers_created_only_sequenced_prewarm(
    app_instance,
    monkeypatch,
    terminal_sequence: int,
    expect_recovery: bool,
):
    first_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "sequence_number": 0,
                        "response": {"id": "resp_ws_prewarm_first", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "error",
                error="no close frame received or sent",
            ),
        ]
    )
    replay_upstream = _FakeUpstreamWebSocket(
        [
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.created",
                        "sequence_number": 0,
                        "response": {"id": "resp_ws_prewarm_replay", "status": "in_progress"},
                    },
                    separators=(",", ":"),
                ),
            ),
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "response.completed",
                        "sequence_number": terminal_sequence,
                        "response": {
                            "id": "resp_ws_prewarm_replay",
                            "status": "completed",
                            "usage": {
                                "input_tokens": 12,
                                "output_tokens": 0,
                                "total_tokens": 12,
                            },
                        },
                    },
                    separators=(",", ":"),
                ),
            ),
        ]
    )
    upstreams = [first_upstream, replay_upstream]
    connect_calls = 0
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(self, headers, **kwargs):
        nonlocal connect_calls
        del self, headers, kwargs
        connect_calls += 1
        return SimpleNamespace(id="acct_ws_prewarm_replay"), upstreams.pop(0)

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.6-sol",
        "instructions": "",
        "generate": False,
        "input": [
            {
                "type": "additional_tools",
                "role": "developer",
                "tools": [{"type": "custom", "name": "shell"}],
            }
        ],
        "stream": True,
    }
    headers = {
        "x-codex-turn-metadata": json.dumps(
            {"request_kind": "prewarm", "turn_id": "turn_sequenced_prewarm"},
            separators=(",", ":"),
        )
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses", headers=headers) as websocket:
            websocket.send_text(json.dumps(request_payload))
            created_event = json.loads(websocket.receive_text())
            if expect_recovery:
                terminal_event = json.loads(websocket.receive_text())
                disconnect = None
            else:
                terminal_event = None
                with pytest.raises(WebSocketDisconnect) as disconnect_info:
                    websocket.receive_text()
                disconnect = disconnect_info.value

    assert created_event["type"] == "response.created"
    assert created_event["response"]["id"] == "resp_ws_prewarm_first"
    assert created_event["sequence_number"] == 0
    assert connect_calls == 2
    assert upstreams == []
    assert len(first_upstream.sent_text) == 1
    assert len(replay_upstream.sent_text) == 1
    assert json.loads(first_upstream.sent_text[0])["generate"] is False
    assert json.loads(replay_upstream.sent_text[0])["generate"] is False
    assert len(log_calls) == 1
    assert log_calls[0]["request_kind"] == "prewarm"
    assert log_calls[0]["connection_request_kind"] == "prewarm"

    if expect_recovery:
        assert terminal_event is not None
        assert terminal_event["type"] == "response.completed"
        assert terminal_event["response"]["id"] == "resp_ws_prewarm_first"
        assert terminal_event["sequence_number"] == 1
        assert log_calls[0]["request_id"] == "resp_ws_prewarm_replay"
        assert log_calls[0]["status"] == "success"
        assert log_calls[0]["output_tokens"] == 0
        assert disconnect is None
    else:
        assert terminal_event is None
        assert disconnect is not None
        assert disconnect.code == 1011
        assert log_calls[0]["request_id"] == "resp_ws_prewarm_replay"
        assert log_calls[0]["status"] == "error"
        assert log_calls[0]["error_code"] == "stream_incomplete"


def test_backend_responses_websocket_connect_failure_logs_client_supplied_stale_anchor_metadata(
    app_instance,
    monkeypatch,
    caplog,
):
    log_calls: list[dict[str, object]] = []
    owner_requested_at = proxy_module.utcnow() - timedelta(seconds=180)
    full_resend_input = [
        {"role": "user", "content": [{"type": "input_text", "text": "first"}]},
        {"role": "assistant", "content": [{"type": "output_text", "text": "first response"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
    ]

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        sticky_key,
        sticky_kind,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
        downstream_activity,
        reallocate_sticky,
        sticky_max_age_seconds,
        exclude_account_ids,
        preferred_account_id,
        require_security_work_authorized,
        require_preferred_account,
        defer_no_account_error,
        headers=None,
    ):
        del (
            self,
            deadline,
            sticky_key,
            sticky_kind,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            api_key,
            client_send_lock,
            websocket,
            downstream_activity,
            reallocate_sticky,
            sticky_max_age_seconds,
            exclude_account_ids,
            preferred_account_id,
            require_security_work_authorized,
            require_preferred_account,
            defer_no_account_error,
            headers,
        )
        assert request_state.previous_response_id == "resp_ws_prev_anchor_client"
        # This connection never completed the client's anchor, so the
        # input cannot be proven to restate its context and is not replayed anchorless.
        assert request_state.fresh_upstream_request_is_retry_safe is False
        assert request_state.fresh_upstream_request_text is None
        return SimpleNamespace(id="acct_ws_prev_connect_failure")

    async def fake_try_open_websocket_connect_attempt(
        self,
        account,
        headers,
        *,
        deadline,
        api_key,
        request_state,
        client_send_lock,
        websocket,
        force_refresh,
        can_transient_failover=False,
    ):
        del self, account, headers, deadline, api_key, request_state, client_send_lock, websocket, force_refresh
        del can_transient_failover
        payload = proxy_module.openai_error(
            "previous_response_not_found",
            "Previous response with id 'resp_ws_prev_anchor_client' not found.",
            error_type="invalid_request_error",
        )
        payload["error"]["param"] = "previous_response_id"
        raise proxy_module.ProxyResponseError(400, payload)

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del self, api_key, session_id, surface
        assert previous_response_id == "resp_ws_prev_anchor_client"
        assert request_state is not None
        request_state.previous_response_owner_lookup_source = "request_logs"
        request_state.previous_response_owner_lookup_outcome = "hit"
        request_state.previous_response_owner_requested_at = owner_requested_at
        request_state.previous_response_owner_session_id = request_state.session_id
        return "acct_ws_prev_connect_failure"

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_decide_websocket_failover_action",
        lambda *args, **kwargs: asyncio.sleep(0, result="surface"),
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_release_websocket_reservation",
        lambda *args, **kwargs: asyncio.sleep(0),
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )

    caplog.set_level(logging.WARNING, logger="app.modules.proxy.service")

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "session_id": "sid-client-stale",
                "x-codex-turn-metadata": json.dumps({"request_kind": "prewarm"}, separators=(",", ":")),
            },
        ) as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "instructions": "",
                        "previous_response_id": "resp_ws_prev_anchor_client",
                        "input": full_resend_input,
                        "stream": True,
                    }
                )
            )
            event = json.loads(websocket.receive_text())

    assert event["type"] == "error"
    assert event["status"] == 502
    _assert_previous_response_not_found_error(event["error"])
    error_logs = [call for call in log_calls if call.get("status") == "error"]
    assert len(error_logs) == 1
    assert error_logs[0]["request_kind"] == "normal"
    assert error_logs[0]["connection_request_kind"] == "prewarm"
    failure_detail = error_logs[0]["failure_detail"]
    assert isinstance(failure_detail, str)
    assert failure_detail.startswith("previous_response_not_found ")
    assert "previous_response_source=client_supplied" in failure_detail
    assert "fresh_replay_available=false" in failure_detail
    assert "owner_lookup_source=request_logs" in failure_detail
    assert "owner_lookup_outcome=hit" in failure_detail
    assert "previous_response_age_seconds=" in failure_detail
    assert "same_session=true" in failure_detail
    assert "resp_ws_prev_anchor_client" not in failure_detail
    assert "continuity_fail_closed surface=websocket_connect reason=previous_response_not_found" in caplog.text
    assert "previous_response_source=client_supplied" in caplog.text
    assert "fresh_replay_available=false" in caplog.text
    assert "owner_lookup_source=request_logs" in caplog.text
    assert "owner_lookup_outcome=hit" in caplog.text
    assert "previous_response_age_seconds=" in caplog.text
    assert "same_session=true" in caplog.text
    assert "resp_ws_prev_anchor_client" not in caplog.text


def test_backend_responses_websocket_logs_proxy_injected_stale_anchor_metadata(
    app_instance,
    monkeypatch,
    caplog,
):
    upstream_socket = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_proxy_injected_anchor", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_proxy_injected_anchor", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": ("Previous response with id 'resp_ws_proxy_injected_anchor' not found."),
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            ],
        ],
    )
    connect_count = 0
    log_calls: list[dict[str, object]] = []
    historical_input = {"role": "user", "content": [{"type": "input_text", "text": "first"}]}
    next_input = {"role": "user", "content": [{"type": "input_text", "text": "continue"}]}

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        nonlocal connect_count
        connect_count += 1
        return SimpleNamespace(id="acct_ws_proxy_injected"), upstream_socket

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(
        websocket_mixin_module,
        "_websocket_input_items_are_self_contained_fresh_replay",
        lambda _input_items: False,
    )
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    caplog.set_level(logging.WARNING, logger="app.modules.proxy.service")

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer external-token", "session_id": "sid-proxy-injected"},
        ) as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "instructions": "",
                        "input": [historical_input],
                        "stream": True,
                    }
                )
            )
            first_created = json.loads(websocket.receive_text())
            first_completed = json.loads(websocket.receive_text())

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "instructions": "",
                        "input": [historical_input, next_input],
                        "stream": True,
                    }
                )
            )
            failed_event = json.loads(websocket.receive_text())
            while failed_event["type"] == "codex.keepalive":
                failed_event = json.loads(websocket.receive_text())

    assert first_created["type"] == "response.created"
    assert first_completed["type"] == "response.completed"
    assert failed_event["type"] == "response.failed"
    _assert_previous_response_not_found_error(failed_event["response"]["error"])
    assert connect_count == 1
    first_payload = json.loads(upstream_socket.sent_text[0])
    second_payload = json.loads(upstream_socket.sent_text[1])
    assert "previous_response_id" not in first_payload
    assert second_payload["previous_response_id"] == "resp_ws_proxy_injected_anchor"
    assert second_payload["input"] == [next_input]
    error_logs = [call for call in log_calls if call.get("status") == "error"]
    assert len(error_logs) == 1
    failure_detail = error_logs[0]["failure_detail"]
    assert isinstance(failure_detail, str)
    assert failure_detail.startswith("previous_response_not_found ")
    assert "previous_response_source=proxy_injected" in failure_detail
    assert "fresh_replay_available=false" in failure_detail
    assert "owner_lookup_source=request_cache" in failure_detail
    assert "owner_lookup_outcome=hit" in failure_detail
    assert "previous_response_age_seconds=unknown" in failure_detail
    assert "same_session=unknown" in failure_detail
    assert "resp_ws_proxy_injected_anchor" not in failure_detail
    assert "continuity_fail_closed surface=websocket_stream reason=previous_response_not_found" in caplog.text
    assert "previous_response_source=proxy_injected" in caplog.text
    assert "fresh_replay_available=false" in caplog.text
    assert "owner_lookup_source=request_cache" in caplog.text
    assert "owner_lookup_outcome=hit" in caplog.text
    assert "previous_response_age_seconds=unknown" in caplog.text
    assert "same_session=unknown" in caplog.text
    assert "resp_ws_proxy_injected_anchor" not in caplog.text


def test_backend_responses_websocket_grouped_anonymous_stale_anchor_persists_diagnostics(
    app_instance,
    monkeypatch,
    caplog,
):
    """One anonymous previous_response_not_found matching multiple same-anchor
    pending requests must record stale-anchor diagnostics for each request.
    """
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_grouped_anchor", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.completed",
                            "response": {"id": "resp_ws_grouped_anchor", "status": "completed"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_grouped_followup_a", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_ws_grouped_followup_b", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "previous_response_not_found",
                                "message": "Previous response with id 'resp_ws_grouped_anchor' not found.",
                                "param": "previous_response_id",
                            },
                        },
                        separators=(",", ":"),
                    ),
                ),
            ],
        ],
    )
    log_calls: list[dict[str, object]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_grouped_stale"), first_upstream

    async def fake_resolve_previous_response_owner(
        self, *, previous_response_id, api_key, session_id=None, surface, request_state=None
    ):
        del self, api_key, session_id, surface, request_state
        assert previous_response_id == "resp_ws_grouped_anchor"
        return "acct_ws_grouped_stale"

    async def fake_write_request_log(self, **kwargs):
        del self
        log_calls.append(kwargs)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        fake_resolve_previous_response_owner,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    caplog.set_level(logging.WARNING, logger="app.modules.proxy.service")

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer external-token", "session_id": "sid-grouped-stale"},
        ) as websocket:
            websocket.send_text(json.dumps({"type": "response.create", "model": "gpt-5.4", "input": "anchor"}))
            created_1 = json.loads(websocket.receive_text())
            completed_1 = json.loads(websocket.receive_text())

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue-a",
                        "previous_response_id": "resp_ws_grouped_anchor",
                        "stream": True,
                    }
                )
            )
            created_2 = json.loads(websocket.receive_text())

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "continue-b",
                        "previous_response_id": "resp_ws_grouped_anchor",
                        "stream": True,
                    }
                )
            )
            created_3 = json.loads(websocket.receive_text())
            failed_2 = json.loads(websocket.receive_text())
            while failed_2["type"] == "codex.keepalive":
                failed_2 = json.loads(websocket.receive_text())
            failed_3 = json.loads(websocket.receive_text())
            while failed_3["type"] == "codex.keepalive":
                failed_3 = json.loads(websocket.receive_text())

    assert created_1["response"]["id"] == "resp_ws_grouped_anchor"
    assert completed_1["response"]["id"] == "resp_ws_grouped_anchor"
    assert created_2["response"]["id"] == "resp_ws_grouped_followup_a"
    assert created_3["response"]["id"] == "resp_ws_grouped_followup_b"
    assert failed_2["type"] == "response.failed"
    assert failed_3["type"] == "response.failed"
    _assert_previous_response_not_found_error(failed_2["response"]["error"])
    _assert_previous_response_not_found_error(failed_3["response"]["error"])
    assert "resp_ws_grouped_anchor" not in json.dumps(failed_2)
    assert "resp_ws_grouped_anchor" not in json.dumps(failed_3)

    error_logs = [call for call in log_calls if call.get("status") == "error"]
    assert len(error_logs) == 2
    for error_log in error_logs:
        failure_detail = error_log["failure_detail"]
        assert isinstance(failure_detail, str)
        assert failure_detail.startswith("previous_response_not_found ")
        assert "previous_response_source=client_supplied" in failure_detail
        assert "fresh_replay_available=" in failure_detail
        assert "owner_lookup_source=" in failure_detail
        assert "owner_lookup_outcome=" in failure_detail
        assert "previous_response_age_seconds=" in failure_detail
        assert "same_session=" in failure_detail
        assert "resp_ws_grouped_anchor" not in failure_detail
        assert error_log["upstream_error_code"] == "previous_response_not_found"
        assert error_log["failure_phase"] == "upstream"

    fail_closed = [
        record.getMessage()
        for record in caplog.records
        if "continuity_fail_closed" in record.getMessage()
        and "reason=previous_response_not_found" in record.getMessage()
    ]
    assert len(fail_closed) >= 2
    for message in fail_closed:
        assert "surface=websocket_stream" in message
        assert "previous_response_source=client_supplied" in message or "diagnostics=" in message
        assert "resp_ws_grouped_anchor" not in message


@pytest.mark.parametrize("capability_carrier", ["handshake", "response_create"])
def test_backend_responses_websocket_trusted_capability_routes_before_first_account_attempt(
    app_instance,
    monkeypatch,
    capability_carrier,
):
    api_key = _capability_test_api_key("key_ws_capability_upfront")
    cyber_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_websocket_response_batch("resp_ws_capability_upfront")],
    )
    selection_requirements: list[bool] = []
    opened_account_ids: list[str] = []
    forwarded_capability_headers: list[bool] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer capability-upfront"
        return api_key

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        assert current_api_key == api_key
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        assert current_api_key == api_key
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        require_security_work_authorized,
        **_kwargs,
    ):
        del self, deadline, request_state, _kwargs
        selection_requirements.append(require_security_work_authorized)
        account_kind = "cyber" if require_security_work_authorized else "ordinary"
        return SimpleNamespace(
            id=f"acct_ws_capability_{account_kind}",
            security_work_authorized=require_security_work_authorized,
        )

    async def fake_try_open_websocket_connect_attempt(self, account, headers, **_kwargs):
        del self, _kwargs
        opened_account_ids.append(account.id)
        forwarded_capability_headers.append(any(name.lower() == REQUIRED_CAPABILITY_HEADER for name in headers))
        return account, cyber_upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_api_module, "validate_required_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )

    websocket_headers = {
        "Authorization": "Bearer capability-upfront",
    }
    response_create = _websocket_response_create("security task")
    if capability_carrier == "handshake":
        websocket_headers.update(
            {
                "x-codex-window-id": "task-ws-capability-upfront:1",
                REQUIRED_CAPABILITY_HEADER: "trusted_cyber",
            }
        )
    else:
        response_create["client_metadata"] = {
            "x-codex-window-id": "task-ws-capability-upfront:1",
            REQUIRED_CAPABILITY_HEADER: "trusted_cyber",
        }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers=websocket_headers,
        ) as websocket:
            websocket.send_text(json.dumps(response_create))
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["response"]["id"] == "resp_ws_capability_upfront"
    assert completed["type"] == "response.completed"
    assert selection_requirements == [True]
    assert opened_account_ids == ["acct_ws_capability_cyber"]
    assert forwarded_capability_headers == [False]
    forwarded_payload = json.loads(cyber_upstream.sent_text[0])
    assert REQUIRED_CAPABILITY_HEADER not in {key.lower() for key in forwarded_payload.get("client_metadata", {})}


@pytest.mark.parametrize(
    "echo_turn_state",
    [False, True],
    ids=["same-session-no-echo", "echoed-turn-state"],
)
def test_backend_responses_websocket_trusted_capability_survives_session_reconnect_before_selection(
    app_instance,
    monkeypatch,
    echo_turn_state,
):
    api_key = _capability_test_api_key(
        f"key_ws_capability_session_reconnect_{'echo' if echo_turn_state else 'no_echo'}"
    )
    upstreams = deque(
        [
            _SequencedUpstreamWebSocket(
                [],
                deferred_message_batches=[_websocket_response_batch("resp_ws_capability_session_first")],
            ),
            _SequencedUpstreamWebSocket(
                [],
                deferred_message_batches=[_websocket_response_batch("resp_ws_capability_session_reconnect")],
            ),
        ]
    )
    selection_requirements: list[bool] = []
    opened_account_ids: list[str] = []
    account = Account(
        id="acct_ws_capability_session",
        chatgpt_account_id="acct_ws_capability_session",
        email="capability-session@example.com",
        plan_type="plus",
        access_token_encrypted=b"access",
        refresh_token_encrypted=b"refresh",
        id_token_encrypted=b"id",
        last_refresh=proxy_module.utcnow(),
        status=AccountStatus.ACTIVE,
        security_work_authorized=True,
    )

    async def store_subscription_owner():
        async with SessionLocal() as session:
            session.add(account)
            await session.commit()

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer capability-session-reconnect"
        return api_key

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        assert current_api_key == api_key
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        assert current_api_key == api_key
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        require_security_work_authorized,
        **_kwargs,
    ):
        del self, deadline
        selection_requirements.append(require_security_work_authorized)
        return account

    async def fake_try_open_websocket_connect_attempt(self, account, headers, **_kwargs):
        del self, _kwargs
        assert not any(name.lower() == REQUIRED_CAPABILITY_HEADER for name in headers)
        opened_account_ids.append(account.id)
        return account, upstreams.popleft()

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )

    session_headers = {
        "Authorization": "Bearer capability-session-reconnect",
        "session_id": "session-capability-reconnect",
    }
    marker_request = _websocket_response_create("establish session capability")
    marker_request["client_metadata"] = {REQUIRED_CAPABILITY_HEADER: "trusted_cyber"}

    with TestClient(app_instance) as client:
        # An unregistered placeholder on a stateless reconnect still carries
        # the session's capability requirement through normal selection.
        assert client.portal is not None
        client.portal.call(store_subscription_owner)
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers=session_headers,
        ) as marker_websocket:
            accepted_headers = {
                key.decode(): value.decode()
                for key, value in cast(list[tuple[bytes, bytes]], marker_websocket.extra_headers)
            }
            first_turn_state = accepted_headers["x-codex-turn-state"]
            marker_websocket.send_text(json.dumps(marker_request))
            first_created = json.loads(marker_websocket.receive_text())
            first_completed = json.loads(marker_websocket.receive_text())

        reconnect_headers = dict(session_headers)
        if echo_turn_state:
            reconnect_headers["x-codex-turn-state"] = first_turn_state
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers=reconnect_headers,
        ) as reconnect_websocket:
            accepted_headers = {
                key.decode(): value.decode()
                for key, value in cast(list[tuple[bytes, bytes]], reconnect_websocket.extra_headers)
            }
            reconnect_turn_state = accepted_headers["x-codex-turn-state"]
            reconnect_websocket.send_text(json.dumps(_websocket_response_create("continue session capability")))
            reconnect_created = json.loads(reconnect_websocket.receive_text())
            assert reconnect_created["type"] == "response.created", reconnect_created
            reconnect_completed = json.loads(reconnect_websocket.receive_text())

    assert first_created["response"]["id"] == "resp_ws_capability_session_first"
    assert first_completed["type"] == "response.completed"
    assert reconnect_created["response"]["id"] == "resp_ws_capability_session_reconnect"
    assert reconnect_completed["type"] == "response.completed"
    assert selection_requirements == [True, True]
    assert opened_account_ids == [account.id, account.id]
    assert (reconnect_turn_state == first_turn_state) is echo_turn_state


@pytest.mark.parametrize(
    "endpoint",
    ["/backend-api/codex/responses", "/v1/responses"],
    ids=["backend-responses", "v1-responses"],
)
def test_backend_responses_websocket_trusted_capability_survives_response_only_reconnect(
    app_instance,
    monkeypatch,
    endpoint,
):
    api_key = _capability_test_api_key("key_ws_capability_response_reconnect")
    upstreams = deque(
        [
            _SequencedUpstreamWebSocket(
                [],
                deferred_message_batches=[_websocket_response_batch("resp_ws_capability_response_first")],
            ),
            _SequencedUpstreamWebSocket(
                [],
                deferred_message_batches=[_websocket_response_batch("resp_ws_capability_response_reconnect")],
            ),
        ]
    )
    selection_requirements: list[bool] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer capability-response-reconnect"
        return api_key

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        assert current_api_key == api_key
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        assert current_api_key == api_key
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        require_security_work_authorized,
        **_kwargs,
    ):
        del self, deadline, request_state, _kwargs
        selection_requirements.append(require_security_work_authorized)
        return SimpleNamespace(
            id="acct_ws_capability_response",
            security_work_authorized=require_security_work_authorized,
        )

    async def fake_try_open_websocket_connect_attempt(self, account, headers, **_kwargs):
        del self, _kwargs
        assert not any(name.lower() == REQUIRED_CAPABILITY_HEADER for name in headers)
        return account, upstreams.popleft()

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )

    marker_request = _websocket_response_create("establish response lineage")
    marker_request["client_metadata"] = {REQUIRED_CAPABILITY_HEADER: "trusted_cyber"}

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            endpoint,
            headers={"Authorization": "Bearer capability-response-reconnect"},
        ) as marker_websocket:
            marker_websocket.send_text(json.dumps(marker_request))
            first_created = json.loads(marker_websocket.receive_text())
            first_completed = json.loads(marker_websocket.receive_text())

        reconnect_request = _websocket_response_create("continue from response only")
        reconnect_request["previous_response_id"] = first_created["response"]["id"]
        with client.websocket_connect(
            endpoint,
            headers={"Authorization": "Bearer capability-response-reconnect"},
        ) as reconnect_websocket:
            reconnect_websocket.send_text(json.dumps(reconnect_request))
            reconnect_created = json.loads(reconnect_websocket.receive_text())
            reconnect_completed = json.loads(reconnect_websocket.receive_text())

    assert first_created["response"]["id"] == "resp_ws_capability_response_first"
    assert first_completed["type"] == "response.completed"
    assert reconnect_created["response"]["id"] == "resp_ws_capability_response_reconnect"
    assert reconnect_completed["type"] == "response.completed"
    assert selection_requirements == [True, True]


def test_backend_responses_websocket_capability_response_lineage_write_failure_fails_before_created_is_visible(
    app_instance,
    monkeypatch,
):
    api_key = _capability_test_api_key("key_ws_capability_response_write_failure")
    upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_websocket_response_batch("resp_ws_capability_must_not_leak")],
    )
    selection_requirements: list[bool] = []
    health_penalties: list[str] = []
    original_route = proxy_module.CapabilityRouter.route

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer capability-response-write-failure"
        return api_key

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        assert current_api_key == api_key
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        assert current_api_key == api_key
        return None

    async def fail_response_lineage_write(self, intent, *, api_key_id, aliases):
        if any(alias.kind == "previous_response" for alias in aliases):
            raise _capability_lineage_unavailable_error()
        return await original_route(
            self,
            intent,
            api_key_id=api_key_id,
            aliases=aliases,
        )

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        require_security_work_authorized,
        **_kwargs,
    ):
        del self, deadline, request_state, _kwargs
        selection_requirements.append(require_security_work_authorized)
        return SimpleNamespace(
            id="acct_ws_capability_response_write_failure",
            security_work_authorized=True,
        )

    async def fake_try_open_websocket_connect_attempt(self, account, headers, **_kwargs):
        del self, _kwargs
        assert not any(name.lower() == REQUIRED_CAPABILITY_HEADER for name in headers)
        return account, upstream

    async def reject_account_health_penalty(self, account, error, error_code, **_kwargs):
        del self, account, error, _kwargs
        health_penalties.append(error_code)
        raise AssertionError("capability lineage persistence must not penalize the upstream account")

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.CapabilityRouter, "route", fail_response_lineage_write)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_handle_stream_error",
        reject_account_health_penalty,
    )

    marker_request = _websocket_response_create("establish response lineage")
    marker_request["client_metadata"] = {REQUIRED_CAPABILITY_HEADER: "trusted_cyber"}

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer capability-response-write-failure"},
        ) as websocket:
            websocket.send_text(json.dumps(marker_request))
            terminal = json.loads(websocket.receive_text())

    assert terminal["type"] == "response.failed"
    assert terminal["response"]["error"]["code"] == "capability_lineage_unavailable"
    assert "resp_ws_capability_must_not_leak" not in json.dumps(terminal)
    assert selection_requirements == [True]
    assert health_penalties == []
    assert upstream.closed is True


def test_backend_responses_websocket_trusted_capability_empty_pool_fails_closed_before_upstream(
    app_instance,
    monkeypatch,
):
    api_key = _capability_test_api_key("key_ws_capability_empty_pool")
    selection_requirements: list[bool] = []
    upstream_opened = False

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer capability-empty-pool"
        return api_key

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        assert current_api_key == api_key
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        assert current_api_key == api_key
        return None

    async def empty_capability_pool(self, deadline, **kwargs):
        del self, deadline
        selection_requirements.append(bool(kwargs["require_security_work_authorized"]))
        return proxy_module.AccountSelection(
            account=None,
            error_message="No available accounts. Service is operating in degraded mode",
            error_code=None,
        )

    async def reject_upstream_open(*_args, **_kwargs):
        nonlocal upstream_opened
        upstream_opened = True
        raise AssertionError("empty trusted-cyber pool must fail before upstream open")

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_account_with_budget_compatible",
        empty_capability_pool,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        reject_upstream_open,
    )

    response_create = _websocket_response_create("security task")
    response_create["client_metadata"] = {
        "x-codex-window-id": "task-ws-capability-empty-pool:1",
        REQUIRED_CAPABILITY_HEADER: "trusted_cyber",
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer capability-empty-pool"},
        ) as websocket:
            websocket.send_text(json.dumps(response_create))
            warning = json.loads(websocket.receive_text())
            terminal = json.loads(websocket.receive_text())

    assert warning["type"] == "codex_lb.warning"
    assert warning["warning"]["code"] == "no_security_work_authorized_accounts"
    assert warning["warning"]["action"] == "fail_closed_capability_routing"
    assert "did not fall back to an ordinary account" in warning["warning"]["message"]
    assert terminal["type"] == "error"
    assert terminal["status"] == 503
    assert terminal["error"]["code"] == "no_security_work_authorized_accounts"
    assert terminal["error"]["message"] == warning["warning"]["message"]
    assert selection_requirements == [True]
    assert upstream_opened is False


def test_backend_responses_websocket_durable_capability_model_rejection_surfaces_original_error(
    app_instance,
    monkeypatch,
):
    api_key = _capability_test_api_key("key_ws_capability_model_rejection")
    model_rejecting_account = proxy_module.Account(
        id="acct_ws_capability_model_rejection",
        chatgpt_account_id="acct_ws_capability_model_rejection",
        email="capability-model-rejection@example.com",
        plan_type="plus",
        access_token_encrypted=b"access",
        refresh_token_encrypted=b"refresh",
        id_token_encrypted=b"id",
        last_refresh=proxy_module.utcnow(),
        status=proxy_module.AccountStatus.ACTIVE,
        security_work_authorized=True,
    )
    model_rejection_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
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
                                    "The 'gpt-5.4' model is not supported when using Codex with a ChatGPT account."
                                ),
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            ]
        ],
    )
    selection_requirements: list[bool] = []
    selection_exclusions: list[set[str]] = []
    opened_account_ids: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer capability-model-rejection"
        return api_key

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        assert current_api_key == api_key
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        assert current_api_key == api_key
        return None

    async def select_capability_pool(self, deadline, **kwargs):
        del self, deadline
        selection_requirements.append(bool(kwargs["require_security_work_authorized"]))
        selection_exclusions.append(set(kwargs["exclude_account_ids"]))
        if len(selection_requirements) == 1:
            return proxy_module.AccountSelection(
                account=model_rejecting_account,
                error_message=None,
            )
        return proxy_module.AccountSelection(
            account=None,
            error_message="All accounts marked as authorized for security work were excluded",
            error_code=SECURITY_WORK_AUTHORIZED_ACCOUNTS_EXHAUSTED,
        )

    async def open_model_rejecting_upstream(self, account, headers, **_kwargs):
        del self, headers, _kwargs
        opened_account_ids.append(account.id)
        return account, model_rejection_upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_account_with_budget_compatible",
        select_capability_pool,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        open_model_rejecting_upstream,
    )

    request = _websocket_response_create("security task on a model-capable account")
    request["client_metadata"] = {REQUIRED_CAPABILITY_HEADER: "trusted_cyber"}

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer capability-model-rejection"},
        ) as websocket:
            websocket.send_text(json.dumps(request))
            terminal = json.loads(websocket.receive_text())

    assert terminal["type"] == "error"
    assert terminal["status"] == 400
    assert terminal["error"]["code"] == "invalid_request_error"
    assert terminal["error"]["message"] == (
        "The 'gpt-5.4' model is not supported when using Codex with a ChatGPT account."
    )
    assert selection_requirements == [True, True]
    assert selection_exclusions == [set(), {"acct_ws_capability_model_rejection"}]
    assert opened_account_ids == ["acct_ws_capability_model_rejection"]
    assert len(model_rejection_upstream.sent_text) == 1


@pytest.mark.parametrize("websocket_path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize(
    "invalid_carrier_kind",
    ["header_and_metadata", "raw_headers", "raw_metadata_containers", "raw_metadata_keys", "top_level"],
)
def test_direct_responses_websocket_ambiguous_or_misplaced_capability_carriers_fail_before_selection(
    app_instance,
    monkeypatch,
    invalid_carrier_kind,
    websocket_path,
):
    api_key = _capability_test_api_key("key_ws_capability_duplicate")
    selection_attempted = False
    upstream_opened = False

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer capability-duplicate"
        return api_key

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        assert current_api_key == api_key
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        assert current_api_key == api_key
        return None

    async def reject_selection(*_args, **_kwargs):
        nonlocal selection_attempted
        selection_attempted = True
        raise AssertionError("ambiguous capability carriers must fail before account selection")

    async def reject_upstream_open(*_args, **_kwargs):
        nonlocal upstream_opened
        upstream_opened = True
        raise AssertionError("ambiguous capability carriers must fail before upstream open")

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_api_module, "validate_required_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        reject_selection,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        reject_upstream_open,
    )

    response_create = _websocket_response_create("security task")
    websocket_headers: dict[str, str] | Headers
    request_text = json.dumps(response_create, separators=(",", ":"))
    if invalid_carrier_kind == "header_and_metadata":
        response_create["client_metadata"] = {REQUIRED_CAPABILITY_HEADER: "trusted_cyber"}
        request_text = json.dumps(response_create, separators=(",", ":"))
        websocket_headers = {
            "Authorization": "Bearer capability-duplicate",
            REQUIRED_CAPABILITY_HEADER: "trusted_cyber",
        }
    elif invalid_carrier_kind == "raw_headers":
        websocket_headers = Headers(
            [
                ("Authorization", "Bearer capability-duplicate"),
                (REQUIRED_CAPABILITY_HEADER, "trusted_cyber"),
                (REQUIRED_CAPABILITY_HEADER, "trusted_cyber"),
            ]
        )
    else:
        websocket_headers = {"Authorization": "Bearer capability-duplicate"}
        marker_json = json.dumps(
            {REQUIRED_CAPABILITY_HEADER: "trusted_cyber"},
            separators=(",", ":"),
        )
        if invalid_carrier_kind == "raw_metadata_containers":
            request_text = request_text[:-1] + ',"client_metadata":' + marker_json + ',"client_metadata":{}}'
        elif invalid_carrier_kind == "raw_metadata_keys":
            capability_key = json.dumps(REQUIRED_CAPABILITY_HEADER)
            lowercase_key = json.dumps(REQUIRED_CAPABILITY_HEADER.lower())
            metadata_json = "{" + capability_key + ':"trusted_cyber",' + lowercase_key + ':"trusted_cyber"}'
            request_text = request_text[:-1] + ',"client_metadata":' + metadata_json + "}"
        else:
            response_create[REQUIRED_CAPABILITY_HEADER] = "trusted_cyber"
            request_text = json.dumps(response_create, separators=(",", ":"))

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            websocket_path,
            headers=websocket_headers,
        ) as websocket:
            websocket.send_text(request_text)
            error = json.loads(websocket.receive_text())

    assert error["type"] == "error"
    assert error["status"] == 400
    assert error["error"]["code"] == "unsupported_required_capability"
    assert selection_attempted is False
    assert upstream_opened is False


@pytest.mark.parametrize("websocket_path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize(
    ("frame_kind", "expected_error_code"),
    [
        ("valid_wrong_frame", "unsupported_required_capability"),
        ("malformed_wrong_frame", "invalid_request_error"),
        ("binary_response_create", "invalid_request_error"),
    ],
)
def test_direct_responses_websocket_rejects_capability_carrier_on_unsupported_frame(
    app_instance,
    monkeypatch,
    websocket_path,
    frame_kind,
    expected_error_code,
):
    api_key = _capability_test_api_key("key_ws_capability_wrong_frame")
    upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_websocket_response_batch("resp_ws_capability_wrong_frame")],
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer capability-wrong-frame"
        return api_key

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        assert current_api_key == api_key
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        assert current_api_key == api_key
        return None

    async def select_ordinary_account(self, deadline, *, require_security_work_authorized, **_kwargs):
        del self, deadline, _kwargs
        assert require_security_work_authorized is False
        return SimpleNamespace(
            id="acct_ws_capability_wrong_frame",
            security_work_authorized=False,
        )

    async def open_upstream(self, account, headers, **_kwargs):
        del self, headers, _kwargs
        return account, upstream

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        select_ordinary_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        open_upstream,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            websocket_path,
            headers={"Authorization": "Bearer capability-wrong-frame"},
        ) as websocket:
            websocket.send_text(json.dumps(_websocket_response_create("open ordinary socket")))
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

            if frame_kind == "valid_wrong_frame":
                wrong_frame_text = json.dumps(
                    {
                        "type": "session.update",
                        "client_metadata": {REQUIRED_CAPABILITY_HEADER: "trusted_cyber"},
                    }
                )
                websocket.send_text(wrong_frame_text)
            elif frame_kind == "malformed_wrong_frame":
                wrong_frame_text = (
                    '{"type":"session.update","client_metadata":{'
                    + json.dumps(REQUIRED_CAPABILITY_HEADER)
                    + ':"trusted_cyber"},}'
                )
                websocket.send_text(wrong_frame_text)
            else:
                binary_request = _websocket_response_create("must not bypass capability routing")
                binary_request["client_metadata"] = {REQUIRED_CAPABILITY_HEADER: "trusted_cyber"}
                websocket.send_bytes(json.dumps(binary_request).encode())
            error = json.loads(websocket.receive_text())

    assert created["response"]["id"] == "resp_ws_capability_wrong_frame"
    assert completed["type"] == "response.completed"
    assert error["type"] == "error"
    assert error["status"] == 400
    assert error["error"]["code"] == expected_error_code
    assert len(upstream.sent_text) == 1


def test_backend_responses_websocket_trusted_capability_inheritance_retires_idle_ordinary_socket(
    app_instance,
    monkeypatch,
):
    api_key = _capability_test_api_key("key_ws_capability_inheritance")

    class _TurnStateUpstreamWebSocket(_SequencedUpstreamWebSocket):
        def response_header(self, name: str) -> str | None:
            return "ordinary-account-turn-state" if name.lower() == "x-codex-turn-state" else None

    ordinary_upstream = _TurnStateUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _websocket_response_batch("resp_ws_capability_ordinary"),
            _websocket_response_batch("resp_ws_capability_leaked_ordinary"),
        ],
    )
    marker_cyber_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_websocket_response_batch("resp_ws_capability_marker")],
    )
    inherited_cyber_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_websocket_response_batch("resp_ws_capability_inherited")],
    )
    ordinary_upstreams = deque([ordinary_upstream])
    cyber_upstreams = deque([marker_cyber_upstream, inherited_cyber_upstream])
    selection_requirements: list[bool] = []
    opened_account_ids: list[str] = []
    opened_headers: list[dict[str, str]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer capability-inheritance"
        return api_key

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        assert current_api_key == api_key
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        assert current_api_key == api_key
        return None

    async def resolve_marker_owner(self, payload, _headers):
        del self
        return "acct_ws_capability_cyber_1" if getattr(payload, "input", None) == "establish requirement" else None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        require_security_work_authorized,
        **_kwargs,
    ):
        del self, deadline, request_state, _kwargs
        selection_requirements.append(require_security_work_authorized)
        account_kind = "cyber" if require_security_work_authorized else "ordinary"
        account_index = selection_requirements.count(require_security_work_authorized)
        return SimpleNamespace(
            id=f"acct_ws_capability_{account_kind}_{account_index}",
            # An ordinary selection may happen to land on a capable account.
            # Socket reuse must follow the selection contract, not this flag.
            security_work_authorized=True,
        )

    async def fake_try_open_websocket_connect_attempt(self, account, headers, **_kwargs):
        del self, _kwargs
        assert not any(name.lower() == REQUIRED_CAPABILITY_HEADER for name in headers)
        opened_account_ids.append(account.id)
        opened_headers.append(dict(headers))
        upstreams = cyber_upstreams if "_cyber_" in account.id else ordinary_upstreams
        return account, upstreams.popleft()

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_file_account_for_responses",
        resolve_marker_owner,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer capability-inheritance",
                "x-codex-window-id": "task-ws-capability-inheritance:1",
            },
        ) as ordinary_websocket:
            ordinary_websocket.send_text(json.dumps(_websocket_response_create("ordinary first frame")))
            ordinary_created = json.loads(ordinary_websocket.receive_text())
            ordinary_completed = json.loads(ordinary_websocket.receive_text())

            marker_request = _websocket_response_create("establish requirement")
            marker_request["client_metadata"] = {
                "x-codex-window-id": "task-ws-capability-inheritance:2",
                REQUIRED_CAPABILITY_HEADER: "trusted_cyber",
            }
            ordinary_websocket.send_text(json.dumps(marker_request))
            marker_created = json.loads(ordinary_websocket.receive_text())
            marker_completed = json.loads(ordinary_websocket.receive_text())

            assert ordinary_upstream.closed is True
            assert len(ordinary_upstream.sent_text) == 1
            assert not any(name.lower() == "x-codex-turn-state" for name in opened_headers[1])

            with client.websocket_connect(
                "/backend-api/codex/responses",
                headers={
                    "Authorization": "Bearer capability-inheritance",
                    "x-codex-window-id": "task-ws-capability-inheritance:3",
                },
            ) as inherited_websocket:
                inherited_websocket.send_text(json.dumps(_websocket_response_create("inherited requirement")))
                inherited_created = json.loads(inherited_websocket.receive_text())
                inherited_completed = json.loads(inherited_websocket.receive_text())

    assert ordinary_created["response"]["id"] == "resp_ws_capability_ordinary"
    assert ordinary_completed["type"] == "response.completed"
    assert marker_created["response"]["id"] == "resp_ws_capability_marker"
    assert marker_completed["type"] == "response.completed"
    assert inherited_created["response"]["id"] == "resp_ws_capability_inherited"
    assert inherited_completed["type"] == "response.completed"
    assert selection_requirements == [False, True, True]
    assert opened_account_ids == [
        "acct_ws_capability_ordinary_1",
        "acct_ws_capability_cyber_1",
        "acct_ws_capability_cyber_2",
    ]
    assert len(inherited_cyber_upstream.sent_text) == 1


def test_backend_responses_websocket_revalidates_required_socket_after_grant_revocation(
    app_instance,
    monkeypatch,
):
    api_key = _capability_test_api_key("key_ws_capability_revoked_socket")
    revoked_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _websocket_response_batch("resp_ws_capability_before_revocation"),
            _websocket_response_batch("resp_ws_capability_revoked_leak"),
        ],
    )
    replacement_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_websocket_response_batch("resp_ws_capability_after_revocation")],
    )
    upstreams = deque([revoked_upstream, replacement_upstream])
    selection_requirements: list[bool] = []
    revalidation_requirements: list[bool] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer capability-revoked-socket"
        return api_key

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        assert current_api_key == api_key
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        assert current_api_key == api_key
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        require_security_work_authorized,
        **_kwargs,
    ):
        del self, deadline, request_state, _kwargs
        selection_requirements.append(require_security_work_authorized)
        return SimpleNamespace(
            id=f"acct_ws_capability_revocation_{len(selection_requirements)}",
            security_work_authorized=True,
        )

    async def revoked_preferred_account(self, deadline, **kwargs):
        del self, deadline
        revalidation_requirements.append(bool(kwargs["require_security_work_authorized"]))
        assert kwargs["api_key"] == api_key
        assert kwargs["model"] == "gpt-5.4"
        assert kwargs["service_tier"] is None
        assert kwargs["preferred_account_id"] == "acct_ws_capability_revocation_1"
        assert kwargs["fallback_on_preferred_account_unavailable"] is False
        return proxy_module.AccountSelection(
            account=None,
            error_message="Preferred account capability grant was revoked",
            error_code="no_security_work_authorized_accounts",
        )

    async def fake_try_open_websocket_connect_attempt(self, account, headers, **_kwargs):
        del self, _kwargs
        assert not any(name.lower() == REQUIRED_CAPABILITY_HEADER for name in headers)
        return account, upstreams.popleft()

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_account_with_budget_compatible",
        revoked_preferred_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer capability-revoked-socket",
                "x-codex-window-id": "task-ws-capability-revoked:1",
            },
        ) as websocket:
            marker_request = _websocket_response_create("establish required socket")
            marker_request["client_metadata"] = {REQUIRED_CAPABILITY_HEADER: "trusted_cyber"}
            websocket.send_text(json.dumps(marker_request))
            first_created = json.loads(websocket.receive_text())
            first_completed = json.loads(websocket.receive_text())

            websocket.send_text(json.dumps(_websocket_response_create("continue after grant revocation")))
            second_created = json.loads(websocket.receive_text())
            second_completed = json.loads(websocket.receive_text())

    assert first_created["response"]["id"] == "resp_ws_capability_before_revocation"
    assert first_completed["type"] == "response.completed"
    assert second_created["response"]["id"] == "resp_ws_capability_after_revocation"
    assert second_completed["type"] == "response.completed"
    assert revalidation_requirements == [True]
    assert selection_requirements == [True, True]
    assert revoked_upstream.closed is True
    assert len(revoked_upstream.sent_text) == 1


@pytest.mark.parametrize(
    ("failure_kind", "expected_error_code"),
    [
        ("typed", "capability_lineage_unavailable"),
        ("unexpected", "capability_routing_unavailable"),
    ],
)
def test_backend_responses_websocket_capability_revalidation_error_releases_frame_reservation(
    app_instance,
    monkeypatch,
    failure_kind,
    expected_error_code,
):
    api_key = _capability_test_api_key("key_ws_capability_revalidation_error")
    upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _websocket_response_batch("resp_ws_capability_before_revalidation_error"),
            _websocket_response_batch("resp_ws_capability_revalidation_error_leak"),
        ],
    )
    selection_requirements: list[bool] = []
    released_request_ids: list[str] = []
    original_release = proxy_module.ProxyService._release_websocket_request_state_reservation

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer capability-revalidation-error"
        return api_key

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        assert current_api_key == api_key
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        assert current_api_key == api_key
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        require_security_work_authorized,
        **_kwargs,
    ):
        del self, deadline, request_state, _kwargs
        selection_requirements.append(require_security_work_authorized)
        return SimpleNamespace(
            id="acct_ws_capability_revalidation_error",
            security_work_authorized=True,
        )

    async def fail_capability_revalidation(self, deadline, **kwargs):
        del self, deadline
        assert kwargs["api_key"] == api_key
        assert kwargs["require_security_work_authorized"] is True
        assert kwargs["preferred_account_id"] == "acct_ws_capability_revalidation_error"
        if failure_kind == "typed":
            raise _capability_lineage_unavailable_error()
        raise RuntimeError("capability selector boundary failed")

    async def fake_try_open_websocket_connect_attempt(self, account, headers, **_kwargs):
        del self, _kwargs
        assert not any(name.lower() == REQUIRED_CAPABILITY_HEADER for name in headers)
        return account, upstream

    async def track_reservation_release(self, request_state):
        released_request_ids.append(request_state.request_id)
        await original_release(self, request_state)

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_account_with_budget_compatible",
        fail_capability_revalidation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_release_websocket_request_state_reservation",
        track_reservation_release,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer capability-revalidation-error",
                "x-codex-window-id": "task-ws-capability-revalidation-error:1",
            },
        ) as websocket:
            marker_request = _websocket_response_create("establish required socket")
            marker_request["client_metadata"] = {REQUIRED_CAPABILITY_HEADER: "trusted_cyber"}
            websocket.send_text(json.dumps(marker_request))
            first_created = json.loads(websocket.receive_text())
            first_completed = json.loads(websocket.receive_text())
            releases_after_first_turn = len(released_request_ids)

            websocket.send_text(json.dumps(_websocket_response_create("trigger typed revalidation failure")))
            terminal = json.loads(websocket.receive_text())

    assert first_created["response"]["id"] == "resp_ws_capability_before_revalidation_error"
    assert first_completed["type"] == "response.completed"
    assert terminal["type"] == "response.failed"
    assert terminal["response"]["error"]["code"] == expected_error_code
    assert len(released_request_ids) == releases_after_first_turn + 1
    assert selection_requirements == [True]
    assert len(upstream.sent_text) == 1


def test_backend_responses_websocket_trusted_capability_pending_conflict_keeps_ordinary_socket(
    app_instance,
    monkeypatch,
):
    api_key = _capability_test_api_key("key_ws_capability_pending_conflict")
    ordinary_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _websocket_response_batch("resp_ws_capability_pending", completed=False),
            _websocket_response_batch("resp_ws_capability_conflict_leak", completed=False),
        ],
    )
    reopened_ordinary_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_websocket_response_batch("resp_ws_capability_conflict_reopened")],
    )
    marker_cyber_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_websocket_response_batch("resp_ws_capability_conflict_marker")],
    )
    unexpected_cyber_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_websocket_response_batch("resp_ws_capability_conflict_reconnected")],
    )
    ordinary_upstreams = deque([ordinary_upstream, reopened_ordinary_upstream])
    cyber_upstreams = deque([marker_cyber_upstream, unexpected_cyber_upstream])
    selection_requirements: list[bool] = []
    opened_account_ids: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(authorization: str | None, *, request: object | None = None):
        del request
        assert authorization == "Bearer capability-pending-conflict"
        return api_key

    async def keep_authenticated_api_key_policy(self, current_api_key):
        del self
        assert current_api_key == api_key
        return current_api_key

    async def bypass_api_key_usage_reservation(self, current_api_key, **_kwargs):
        del self, _kwargs
        assert current_api_key == api_key
        return None

    async def fake_select_websocket_connect_account(
        self,
        deadline,
        *,
        request_state,
        require_security_work_authorized,
        **_kwargs,
    ):
        del self, deadline, request_state, _kwargs
        selection_requirements.append(require_security_work_authorized)
        account_kind = "cyber" if require_security_work_authorized else "ordinary"
        account_index = selection_requirements.count(require_security_work_authorized)
        return SimpleNamespace(
            id=f"acct_ws_capability_conflict_{account_kind}_{account_index}",
            # This socket was selected under the ordinary contract even though
            # the selected account itself currently has the capability grant.
            security_work_authorized=True,
        )

    async def fake_try_open_websocket_connect_attempt(self, account, headers, **_kwargs):
        del self, _kwargs
        assert not any(name.lower() == REQUIRED_CAPABILITY_HEADER for name in headers)
        opened_account_ids.append(account.id)
        upstreams = cyber_upstreams if "_cyber_" in account.id else ordinary_upstreams
        return account, upstreams.popleft()

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_api_module, "validate_required_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_refresh_websocket_api_key_policy",
        keep_authenticated_api_key_policy,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_reserve_websocket_api_key_usage",
        bypass_api_key_usage_reservation,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        fake_select_websocket_connect_account,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer capability-pending-conflict",
                "x-codex-window-id": "task-ws-capability-pending-conflict:1",
            },
        ) as ordinary_websocket:
            ordinary_websocket.send_text(json.dumps(_websocket_response_create("long ordinary response")))
            pending_created = json.loads(ordinary_websocket.receive_text())

            with client.websocket_connect(
                "/backend-api/codex/responses",
                headers={
                    "Authorization": "Bearer capability-pending-conflict",
                    "x-codex-window-id": "task-ws-capability-pending-conflict:2",
                    REQUIRED_CAPABILITY_HEADER: "trusted_cyber",
                },
            ) as marker_websocket:
                marker_websocket.send_text(json.dumps(_websocket_response_create("establish requirement")))
                marker_created = json.loads(marker_websocket.receive_text())
                marker_completed = json.loads(marker_websocket.receive_text())

            ordinary_websocket.send_text(json.dumps(_websocket_response_create("must not cross accounts")))
            conflict = json.loads(ordinary_websocket.receive_text())

            assert conflict["type"] == "response.failed"
            assert conflict["response"]["error"]["code"] == "continuity_owner_conflict"
            assert ordinary_upstream.closed is False
            assert len(ordinary_upstream.sent_text) == 1
            assert selection_requirements == [False, True]

    assert pending_created["response"]["id"] == "resp_ws_capability_pending"
    assert marker_created["response"]["id"] == "resp_ws_capability_conflict_marker"
    assert marker_completed["type"] == "response.completed"
    assert opened_account_ids == [
        "acct_ws_capability_conflict_ordinary_1",
        "acct_ws_capability_conflict_cyber_1",
    ]


# --- Reproduction for #1384 takeover (narrowed scope): accepted, output-free capacity failure ---


def _ws_event(payload: dict[str, object]) -> _FakeUpstreamMessage:
    return _FakeUpstreamMessage("text", text=json.dumps(payload, separators=(",", ":")))


def _accepted_output_free_prelude(response_id: str) -> list[_FakeUpstreamMessage]:
    """Upstream ACCEPTED the turn: created + in_progress, still no output."""
    return [
        _ws_event({"type": "response.created", "response": {"id": response_id, "status": "in_progress"}}),
        _ws_event({"type": "response.in_progress", "response": {"id": response_id, "status": "in_progress"}}),
    ]


def _recovered_upstream(response_id: str) -> _SequencedUpstreamWebSocket:
    return _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _ws_event({"type": "response.created", "response": {"id": response_id, "status": "in_progress"}}),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "status": "completed",
                            "output": [
                                {
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [{"type": "output_text", "text": "OK"}],
                                }
                            ],
                        },
                    }
                ),
            ]
        ],
    )


def _receive_until_terminal(websocket, *, limit: int = 12) -> tuple[list[dict[str, Any]], WebSocketDisconnect | None]:
    """Collect downstream frames (keepalives dropped) until a terminal event,
    a disconnect, or ``limit`` frames (bounded so a missing retry cannot hang)."""
    events: list[dict[str, Any]] = []
    for _ in range(limit):
        try:
            event = json.loads(websocket.receive_text())
        except WebSocketDisconnect as exc:
            return events, exc
        if event.get("type") == "codex.keepalive":
            continue
        events.append(event)
        if event.get("type") in {"response.completed", "response.failed", "response.incomplete", "error"}:
            break
    return events, None


class _TwoAccountWebSocketFailover:
    """Two selectable accounts for the direct websocket surface.

    ``acct_ws_accepted_a`` serves ``first_upstream`` and ``acct_ws_accepted_b``
    serves ``recovered_upstream``. The fake connect honors what the real
    selection honors -- ``excluded_account_ids``, a hard owner requirement
    (bound replay owner, anchored or file-pinned or turn-state preferred
    account), and a raw legacy ``CODEX_SESSION`` row resolved for the request's
    ``legacy_selection_key`` (``hard_sticky_owner_by_legacy_key``, the
    ``hard_sticky`` narrowing of real sticky selection) -- and refuses the
    connect with the same ``previous_response_owner_unavailable`` failure
    ``_connect_proxy_websocket`` emits when no account satisfies all of them. A
    replay that never excludes the failing account lands on that account again
    (whose upstream is spent), a replay that excludes the account it still
    requires has no candidate, and a replay that excludes a hard sticky owner
    is refused as ``hard_affinity_saturated`` (real selection re-selects into
    the same exclusion until the connect budget is spent); none is silently
    handed the recovery upstream any more."""

    FIRST_ACCOUNT_ID = "acct_ws_accepted_a"
    SECOND_ACCOUNT_ID = "acct_ws_accepted_b"

    def __init__(self, first_upstream: _FakeUpstreamWebSocket, recovered_upstream: _FakeUpstreamWebSocket) -> None:
        self.upstreams_by_account: dict[str, deque[_FakeUpstreamWebSocket]] = {
            self.FIRST_ACCOUNT_ID: deque([first_upstream]),
            self.SECOND_ACCOUNT_ID: deque([recovered_upstream]),
        }
        self.connect_accounts: list[str] = []
        self.excluded_at_connect: list[set[str]] = []
        self.required_at_connect: list[str | None] = []
        self.refused_connects: list[dict[str, Any]] = []
        # Raw ``CODEX_SESSION`` rows an old replica persisted for a bare session
        # header are hard ownership in real selection: the owner is the only
        # candidate and no request-state pin records it. Keyed by the raw
        # lookup key (``_AffinityPolicy.legacy_selection_key``).
        self.hard_sticky_owner_by_legacy_key: dict[str, str] = {}
        self.stream_errors: list[tuple[str, str]] = []
        self.turn_events: list[list[dict[str, Any]]] = []
        self.request_logs: list[dict[str, Any]] = []

    @staticmethod
    def _required_account_id(request_state: Any) -> str | None:
        """Mirror the ``require_preferred_account`` owner of ``_connect_proxy_websocket``."""
        if request_state.replay_required_account_id is not None:
            return request_state.replay_required_account_id
        preferred_account_id = request_state.preferred_account_id
        if preferred_account_id is not None and (
            request_state.previous_response_id is not None
            or request_state.file_required_preferred_account
            or request_state.affinity_policy.codex_session_source == "turn_state"
        ):
            return preferred_account_id
        return None

    def _hard_sticky_owner_id(self, request_state: Any) -> str | None:
        """Mirror ``hard_sticky``: the raw legacy row resolved for the request's lookup key."""
        legacy_key = request_state.affinity_policy.legacy_selection_key
        if legacy_key is None:
            return None
        return self.hard_sticky_owner_by_legacy_key.get(legacy_key)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        failover = self
        real_handle_stream_error = proxy_module.ProxyService._handle_stream_error

        class _FakeSettingsCache:
            async def get(self):
                return _websocket_settings(sse_keepalive_interval_seconds=0.5)

        async def allow_firewall(_websocket):
            return None

        async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
            return None

        async def fake_connect_proxy_websocket(
            self,
            headers,
            *,
            request_state,
            websocket,
            client_send_lock,
            api_key,
            **kwargs,
        ):
            del headers, kwargs
            excluded_account_ids = set(request_state.excluded_account_ids)
            required_account_id = failover._required_account_id(request_state)
            hard_sticky_owner_id = failover._hard_sticky_owner_id(request_state)
            failover.excluded_at_connect.append(excluded_account_ids)
            failover.required_at_connect.append(required_account_id)
            candidates = [
                account_id
                for account_id in failover.upstreams_by_account
                if account_id not in excluded_account_ids
                and (required_account_id is None or account_id == required_account_id)
                and (hard_sticky_owner_id is None or account_id == hard_sticky_owner_id)
            ]
            selected_account_id = candidates[0] if candidates else None
            if selected_account_id is None or not failover.upstreams_by_account[selected_account_id]:
                if selected_account_id is not None:
                    reason = "account_upstream_spent"
                elif hard_sticky_owner_id is not None and hard_sticky_owner_id in excluded_account_ids:
                    reason = "hard_affinity_saturated"
                else:
                    reason = "no_candidate"
                failover.refused_connects.append(
                    {
                        "excluded": excluded_account_ids,
                        "required": required_account_id,
                        "hard_sticky_owner": hard_sticky_owner_id,
                        "selected": selected_account_id,
                        "reason": reason,
                    }
                )
                message = "Previous response owner account is unavailable; retry later."
                await self._emit_websocket_connect_failure(
                    websocket,
                    client_send_lock=client_send_lock,
                    account_id=required_account_id,
                    api_key=api_key,
                    request_state=request_state,
                    status_code=502,
                    payload=proxy_module.openai_error(
                        "previous_response_owner_unavailable",
                        message,
                        error_type="server_error",
                    ),
                    error_code="previous_response_owner_unavailable",
                    error_message=message,
                )
                return None, None
            failover.connect_accounts.append(selected_account_id)
            return SimpleNamespace(id=selected_account_id), failover.upstreams_by_account[selected_account_id].popleft()

        async def spy_handle_stream_error(self, account, error, code, http_status=None):
            failover.stream_errors.append((account.id, code))
            return await real_handle_stream_error(self, account, error, code, http_status)

        async def fake_write_request_log(self, **kwargs):
            del self
            failover.request_logs.append(kwargs)

        monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
        monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
        monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
        monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
        monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", spy_handle_stream_error)
        monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    @staticmethod
    def response_create(input_items: list[dict[str, Any]]) -> dict[str, Any]:
        return {"type": "response.create", "model": "gpt-5.4", "input": input_items, "stream": True}

    HISTORICAL_INPUT: dict[str, Any] = {"role": "user", "content": [{"type": "input_text", "text": "hello"}]}
    FOLLOW_UP_INPUT: dict[str, Any] = {"role": "user", "content": [{"type": "input_text", "text": "continue"}]}

    def run(
        self,
        app_instance,
        *,
        requests: list[dict[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]], WebSocketDisconnect | None]:
        """Send each ``response.create`` in turn on one client socket and return
        the last turn's frames; every turn's frames are kept in ``turn_events``."""
        payloads = requests if requests is not None else [self.response_create([self.HISTORICAL_INPUT])]
        connect_kwargs: dict[str, Any] = {"headers": headers} if headers is not None else {}
        result: tuple[list[dict[str, Any]], WebSocketDisconnect | None] = ([], None)
        with TestClient(app_instance) as client:
            with client.websocket_connect("/backend-api/codex/responses", **connect_kwargs) as websocket:
                for payload in payloads:
                    websocket.send_text(json.dumps(payload))
                    result = _receive_until_terminal(websocket)
                    self.turn_events.append(result[0])
                    if result[1] is not None:
                        break
                return result

    def run_anchored_follow_up(
        self,
        app_instance,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]], WebSocketDisconnect | None]:
        """First turn completes, then a follow-up that repeats the history: the
        proxy injects the completed id as ``previous_response_id`` (Lite
        continuity, per connection) and retains the full resend as the
        retry-safe fresh body. Without a ``session_id`` header the connection
        carries no Codex session affinity, so an account-neutral replay may
        leave the owner; pass ``BARE_SESSION_HEADERS`` for a session whose raw
        legacy row may be a hard owner."""
        return self.run(
            app_instance,
            requests=[
                self.response_create([self.HISTORICAL_INPUT]),
                self.response_create([self.HISTORICAL_INPUT, self.FOLLOW_UP_INPUT]),
            ],
            headers=headers if headers is not None else {"Authorization": "Bearer external-token"},
        )

    BARE_SESSION_ID = "sid-ws-legacy-hard-owner"
    BARE_SESSION_HEADERS: dict[str, str] = {
        "Authorization": "Bearer external-token",
        "session_id": BARE_SESSION_ID,
    }

    def bind_bare_session_hard_owner(self, owner_recovered_upstream: _FakeUpstreamWebSocket) -> None:
        """Make ``acct_ws_accepted_a`` the hard owner of the raw legacy row for
        ``BARE_SESSION_ID`` and give it the socket the replay reconnects on."""
        self.hard_sticky_owner_by_legacy_key[self.BARE_SESSION_ID] = self.FIRST_ACCOUNT_ID
        self.upstreams_by_account[self.FIRST_ACCOUNT_ID].append(owner_recovered_upstream)

    def assert_re_sent_to_bare_session_hard_owner(self) -> None:
        assert not self.refused_connects, self.refused_connects
        assert self.connect_accounts == [self.FIRST_ACCOUNT_ID, self.FIRST_ACCOUNT_ID], self.connect_accounts
        # No request-state pin records the raw row's owner, so the reconnect is
        # steered by leaving the owner eligible: nothing excluded, no requirement.
        assert self.excluded_at_connect[-1] == set(), self.excluded_at_connect
        assert self.required_at_connect[-1] is None, self.required_at_connect

    TURN_STATE_SESSION_HEADERS: dict[str, str] = {
        "Authorization": "Bearer external-token",
        "session_id": "sid-ws-accepted-turn-state",
    }

    def run_turn_state_follow_up(self, app_instance) -> tuple[list[dict[str, Any]], WebSocketDisconnect | None]:
        """Native Codex turn-state flow: the first connection (no header)
        completes turn 1 and the handshake hands the client a synthesized
        ``x-codex-turn-state``; the second connection echoes it and repeats the
        history, so the request is classified ``turn_state`` (hard owner) while
        the proxy injects the completed id as ``previous_response_id`` and
        retains the full resend as the retry-safe fresh body. Each connection
        opens its own upstream socket, so the owner's upstreams are consumed
        one per connect."""
        result: tuple[list[dict[str, Any]], WebSocketDisconnect | None] = ([], None)
        with TestClient(app_instance) as client:
            with client.websocket_connect(
                "/backend-api/codex/responses",
                headers=self.TURN_STATE_SESSION_HEADERS,
            ) as first_socket:
                accept_headers = {
                    key.decode(): value.decode()
                    for key, value in cast(list[tuple[bytes, bytes]], first_socket.extra_headers)
                }
                turn_state = accept_headers["x-codex-turn-state"]
                first_socket.send_text(json.dumps(self.response_create([self.HISTORICAL_INPUT])))
                result = _receive_until_terminal(first_socket)
                self.turn_events.append(result[0])
                if result[1] is not None:
                    return result
            with client.websocket_connect(
                "/backend-api/codex/responses",
                headers={**self.TURN_STATE_SESSION_HEADERS, "x-codex-turn-state": turn_state},
            ) as second_socket:
                second_socket.send_text(json.dumps(self.response_create([self.HISTORICAL_INPUT, self.FOLLOW_UP_INPUT])))
                result = _receive_until_terminal(second_socket)
                self.turn_events.append(result[0])
                return result

    def assert_retried_on_another_account(self) -> None:
        assert not self.refused_connects, self.refused_connects
        assert self.connect_accounts == [self.FIRST_ACCOUNT_ID, self.SECOND_ACCOUNT_ID], self.connect_accounts
        # The replacement connect must be steered by the request state itself
        # (spec: the failing account MUST be excluded from the replacement
        # selection), with no owner pin left behind for the exclusion to
        # contradict. A load-balancer penalty alone does not count.
        assert self.excluded_at_connect[-1] == {self.FIRST_ACCOUNT_ID}, self.excluded_at_connect
        assert self.required_at_connect[-1] is None, self.required_at_connect


def _assert_ws_single_response_lifecycle_completed(
    events: list[dict[str, Any]],
    disconnect: WebSocketDisconnect | None,
) -> str:
    types = [event["type"] for event in events]
    assert disconnect is None, f"unexpected disconnect code={disconnect.code} after {types}"
    created_ids = [event["response"]["id"] for event in events if event["type"] == "response.created"]
    assert len(created_ids) == 1, f"client must observe exactly one response.created, got {types}"
    assert not any(event_type in {"error", "response.failed", "response.incomplete"} for event_type in types), types
    assert types[-1] == "response.completed", types
    assert events[-1]["response"]["id"] == created_ids[0]
    return created_ids[0]


@pytest.mark.parametrize(
    ("error_code", "error_message"),
    [
        ("server_is_overloaded", "Our servers are currently overloaded. Please try again later."),
        ("model_at_capacity", "Selected model is at capacity. Please try a different model."),
    ],
)
def test_backend_responses_websocket_retries_accepted_output_free_capacity_error_on_another_account(
    app_instance,
    monkeypatch,
    error_code,
    error_message,
):
    """#1384 (narrowed scope): upstream accepts the turn (``response.created``
    + ``response.in_progress``) and then fails it with an output-free capacity
    terminal ``error``. The proxy must retry on another account while the
    client observes a single response lifecycle."""
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                *_accepted_output_free_prelude("resp_ws_accepted_capacity_failed"),
                _ws_event(
                    {
                        "type": "error",
                        "error": {
                            "type": "service_unavailable_error",
                            "code": error_code,
                            "message": error_message,
                        },
                    }
                ),
            ]
        ],
    )
    recovered_upstream = _recovered_upstream("resp_ws_accepted_capacity_recovered")
    failover = _TwoAccountWebSocketFailover(first_upstream, recovered_upstream)
    failover.install(monkeypatch)

    events, disconnect = failover.run(app_instance)

    _assert_ws_single_response_lifecycle_completed(events, disconnect)
    failover.assert_retried_on_another_account()
    assert len(first_upstream.sent_text) == 1
    assert len(recovered_upstream.sent_text) == 1
    assert json.loads(recovered_upstream.sent_text[0])["input"] == json.loads(first_upstream.sent_text[0])["input"]


def test_backend_responses_websocket_retries_accepted_output_free_abrupt_close_on_another_account(
    app_instance,
    monkeypatch,
):
    """#1384 (narrowed scope): upstream accepts the turn (``response.created``
    + ``response.in_progress``) and then the transport closes abruptly before
    any output. Unanchored first turn only: anchored (``previous_response_id``)
    replay without an idempotency proof is out of scope."""
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                *_accepted_output_free_prelude("resp_ws_accepted_abrupt_closed"),
                _FakeUpstreamMessage("close", close_code=1011),
            ]
        ],
    )
    recovered_upstream = _recovered_upstream("resp_ws_accepted_close_recovered")
    failover = _TwoAccountWebSocketFailover(first_upstream, recovered_upstream)
    failover.install(monkeypatch)

    events, disconnect = failover.run(app_instance)

    _assert_ws_single_response_lifecycle_completed(events, disconnect)
    failover.assert_retried_on_another_account()
    assert len(first_upstream.sent_text) == 1
    assert len(recovered_upstream.sent_text) == 1
    assert json.loads(recovered_upstream.sent_text[0])["input"] == json.loads(first_upstream.sent_text[0])["input"]


def _sequenced_ws_event(payload: dict[str, object], sequence_number: int) -> _FakeUpstreamMessage:
    return _ws_event({**payload, "sequence_number": sequence_number})


def _sequenced_accepted_capacity_failure_upstream(response_id: str) -> _SequencedUpstreamWebSocket:
    """Native sequenced frames: created 0, in_progress 1, then a capacity error."""
    return _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _sequenced_ws_event(
                    {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}}, 0
                ),
                _sequenced_ws_event(
                    {"type": "response.in_progress", "response": {"id": response_id, "status": "in_progress"}}, 1
                ),
                _sequenced_ws_event(
                    {
                        "type": "error",
                        "error": {
                            "type": "service_unavailable_error",
                            "code": "server_is_overloaded",
                            "message": "Our servers are currently overloaded. Please try again later.",
                        },
                    },
                    2,
                ),
            ]
        ],
    )


def test_backend_responses_websocket_sequenced_accepted_capacity_error_is_not_replayed(
    app_instance,
    monkeypatch,
):
    """#2127 round 4 P2-B: native Codex frames carry ``sequence_number``. Once
    created(0) and in_progress(1) reached the client, the existing requirement
    "Direct WebSocket replay never mixes numeric response sequences" (scenario
    "Sequenced retryable terminal event is not replayed") governs: the
    accepted capacity terminal is finalized and surfaced unchanged on the
    single connect, exactly as on ``main``; the accepted-lifecycle replay does
    not widen that contract."""
    first_upstream = _sequenced_accepted_capacity_failure_upstream("resp_ws_seq_accepted_failed")
    recovered_upstream = _recovered_upstream("resp_ws_seq_accepted_unused")
    failover = _TwoAccountWebSocketFailover(first_upstream, recovered_upstream)
    failover.install(monkeypatch)

    events, disconnect = failover.run(app_instance)

    assert disconnect is None, f"unexpected disconnect code={disconnect.code}"
    assert [(event["type"], event["sequence_number"]) for event in events] == [
        ("response.created", 0),
        ("response.in_progress", 1),
        ("error", 2),
    ]
    assert events[0]["response"]["id"] == "resp_ws_seq_accepted_failed"
    assert events[-1]["error"]["code"] == "server_is_overloaded"
    assert failover.connect_accounts == [failover.FIRST_ACCOUNT_ID]
    assert failover.excluded_at_connect == [set()]
    assert not failover.refused_connects
    assert len(first_upstream.sent_text) == 1
    assert recovered_upstream.sent_text == []


@pytest.mark.parametrize("close_code", [1011, 1009])
def test_backend_responses_websocket_sequenced_accepted_abrupt_close_fails_closed_without_replay(
    app_instance,
    monkeypatch,
    close_code,
):
    """#2127 round 4 P2-B, transport-close twin: after a sequenced accepted
    prelude the abrupt close keeps the existing contract (scenario "sequenced
    direct websocket closes before completion"): the request is recorded as
    ``stream_incomplete``, no synthetic terminal is emitted under the visible
    id, no replacement account is connected, and the downstream socket closes
    with 1011 so the client retries on a fresh transport."""
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _sequenced_ws_event(
                    {
                        "type": "response.created",
                        "response": {"id": "resp_ws_seq_accepted_closed", "status": "in_progress"},
                    },
                    0,
                ),
                _sequenced_ws_event(
                    {
                        "type": "response.in_progress",
                        "response": {"id": "resp_ws_seq_accepted_closed", "status": "in_progress"},
                    },
                    1,
                ),
                _FakeUpstreamMessage("close", close_code=close_code),
            ]
        ],
    )
    recovered_upstream = _recovered_upstream("resp_ws_seq_close_unused")
    failover = _TwoAccountWebSocketFailover(first_upstream, recovered_upstream)
    failover.install(monkeypatch)

    events, disconnect = failover.run(app_instance)

    assert [(event["type"], event["sequence_number"]) for event in events] == [
        ("response.created", 0),
        ("response.in_progress", 1),
    ]
    assert disconnect is not None and disconnect.code == 1011
    assert failover.connect_accounts == [failover.FIRST_ACCOUNT_ID]
    assert not failover.refused_connects
    assert len(first_upstream.sent_text) == 1
    assert recovered_upstream.sent_text == []
    assert len(failover.request_logs) == 1
    assert failover.request_logs[0]["request_id"] == "resp_ws_seq_accepted_closed"
    assert failover.request_logs[0]["status"] == "error"
    assert failover.request_logs[0]["error_code"] == "stream_incomplete"


class _Peer1009Upstream(_SequencedUpstreamWebSocket):
    def __init__(self, previous_batches, *, closes_on_send):
        close = _FakeUpstreamMessage("close", close_code=1009)
        super().__init__([], deferred_message_batches=[*previous_batches, [] if closes_on_send else [close]])
        self._send_ending_at = len(previous_batches) + 1 if closes_on_send else None

    async def send_text(self, text: str) -> None:
        await super().send_text(text)
        if len(self.sent_text) == self._send_ending_at:
            close = Close(1009, "message too big")
            adapter = WebsocketsUpstreamWebSocket(
                cast(Any, SimpleNamespace(send=AsyncMock(side_effect=ConnectionClosedError(close, close, True))))
            )
            await adapter.send_text(text)


@pytest.mark.parametrize("closes_on_send", [False, True], ids=["read", "send"])
def test_backend_responses_websocket_peer_1009_identifies_lone_unacknowledged_dispatch(
    app_instance,
    monkeypatch,
    closes_on_send,
):
    upstream = _Peer1009Upstream([], closes_on_send=closes_on_send)
    recovered_upstream = _recovered_upstream("resp_unused_lone_1009")
    failover = _TwoAccountWebSocketFailover(upstream, recovered_upstream)
    failover.install(monkeypatch)

    events, _ = failover.run(app_instance)

    assert len(events) == 1
    terminal = events[0]
    envelope = terminal.get("error") or terminal["response"]["error"]
    assert (envelope["code"], envelope["type"], envelope["param"]) == (
        "payload_too_large",
        "invalid_request_error",
        "input",
    )
    assert len(upstream.sent_text) == 1
    assert recovered_upstream.sent_text == []
    assert failover.stream_errors == []


@pytest.mark.parametrize("closes_on_send", [False, True], ids=["read", "send"])
def test_backend_responses_websocket_peer_1009_preserves_sequence_with_two_pending_requests(
    app_instance,
    monkeypatch,
    closes_on_send,
):
    first_response_id = "resp_seq_before_two_pending_1009"
    upstream = _Peer1009Upstream(
        [
            [
                _sequenced_ws_event(
                    {"type": "response.created", "response": {"id": first_response_id, "status": "in_progress"}},
                    0,
                ),
            ],
        ],
        closes_on_send=closes_on_send,
    )
    recovered_upstream = _recovered_upstream("resp_unused_two_pending_1009")
    failover = _TwoAccountWebSocketFailover(upstream, recovered_upstream)
    failover.install(monkeypatch)

    with TestClient(app_instance) as client, client.websocket_connect("/backend-api/codex/responses") as websocket:
        websocket.send_json(failover.response_create([failover.HISTORICAL_INPUT]))
        created = websocket.receive_json()
        assert (created["type"], created["sequence_number"]) == ("response.created", 0)
        assert created["response"]["id"] == first_response_id
        websocket.send_json(failover.response_create([failover.FOLLOW_UP_INPUT]))

        events, _ = _receive_until_terminal(websocket)
        assert len(events) == 1
        terminal = events[0]
        assert terminal["type"] in {"error", "response.failed"}
        envelope = terminal.get("error") or terminal["response"]["error"]
        assert envelope["code"] == "stream_incomplete"
        assert (terminal.get("response") or {}).get("id") != first_response_id
        more_events, disconnect = _receive_until_terminal(websocket)
        assert more_events == []
        assert disconnect is not None and disconnect.code == 1011

    assert len(upstream.sent_text) == 2
    assert recovered_upstream.sent_text == []
    assert failover.connect_accounts == [failover.FIRST_ACCOUNT_ID]
    assert failover.stream_errors == []
    assert [row["error_code"] for row in failover.request_logs] == ["stream_incomplete"] * 2


def test_backend_responses_websocket_does_not_replay_accepted_capacity_error_after_output_item(
    app_instance,
    monkeypatch,
):
    """Mutant: once ``response.output_item.added`` reached the client the turn
    is not replay-safe; the capacity error surfaces on the single connect."""
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                *_accepted_output_free_prelude("resp_ws_accepted_output_failed"),
                _ws_event(
                    {
                        "type": "response.output_item.added",
                        "response_id": "resp_ws_accepted_output_failed",
                        "output_index": 0,
                        "item": {
                            "id": "msg_ws_accepted_output",
                            "type": "message",
                            "role": "assistant",
                            "status": "in_progress",
                            "content": [],
                        },
                    }
                ),
                _ws_event(
                    {
                        "type": "error",
                        "error": {
                            "type": "service_unavailable_error",
                            "code": "server_is_overloaded",
                            "message": "Our servers are currently overloaded. Please try again later.",
                        },
                    }
                ),
            ]
        ],
    )
    recovered_upstream = _recovered_upstream("resp_ws_accepted_output_unused")
    failover = _TwoAccountWebSocketFailover(first_upstream, recovered_upstream)
    failover.install(monkeypatch)

    events, _disconnect = failover.run(app_instance)

    assert [event["type"] for event in events] == [
        "response.created",
        "response.in_progress",
        "response.output_item.added",
        "error",
    ]
    assert events[-1]["error"]["code"] == "server_is_overloaded"
    assert failover.connect_accounts == ["acct_ws_accepted_a"]
    assert recovered_upstream.sent_text == []


@pytest.mark.parametrize(
    ("terminal", "expected_terminal_type"),
    [
        pytest.param(
            _ws_event(
                {
                    "type": "error",
                    "error": {
                        "type": "service_unavailable_error",
                        "code": "server_is_overloaded",
                        "message": "Our servers are currently overloaded. Please try again later.",
                    },
                }
            ),
            "error",
            id="capacity_error",
        ),
        pytest.param(_FakeUpstreamMessage("close", close_code=1011), "response.failed", id="abrupt_close"),
    ],
)
def test_backend_responses_websocket_does_not_replay_output_item_when_upstream_skips_in_progress(
    app_instance,
    monkeypatch,
    terminal,
    expected_terminal_type,
):
    """Mutant: upstream skips ``response.in_progress``, so ``response.created``
    + ``response.output_item.added`` is two counted events -- the shape the
    lifecycle-only predicate accepts unless the relay records model output.
    The forwarded tool call makes the turn non-replayable on both the capacity
    error and the abrupt-close path: one connect, the failure surfaces, and the
    recovery upstream is never used."""
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _ws_event(
                    {"type": "response.created", "response": {"id": "resp_ws_no_in_progress", "status": "in_progress"}}
                ),
                _ws_event(
                    {
                        "type": "response.output_item.added",
                        "response_id": "resp_ws_no_in_progress",
                        "output_index": 0,
                        "item": {
                            "id": "fc_ws_no_in_progress",
                            "type": "function_call",
                            "call_id": "call_ws_no_in_progress",
                            "name": "shell",
                            "arguments": "",
                            "status": "in_progress",
                        },
                    }
                ),
                terminal,
            ]
        ],
    )
    recovered_upstream = _recovered_upstream("resp_ws_no_in_progress_unused")
    failover = _TwoAccountWebSocketFailover(first_upstream, recovered_upstream)
    failover.install(monkeypatch)

    events, disconnect = failover.run(app_instance)

    types = [event["type"] for event in events]
    assert disconnect is None, f"unexpected disconnect code={disconnect.code} after {types}"
    assert types == ["response.created", "response.output_item.added", expected_terminal_type]
    assert events[1]["item"]["id"] == "fc_ws_no_in_progress"
    if expected_terminal_type == "error":
        assert events[-1]["error"]["code"] == "server_is_overloaded"
    else:
        # The abrupt close fails the visible response closed under its own id.
        assert events[-1]["response"]["id"] == "resp_ws_no_in_progress"
    assert failover.connect_accounts == ["acct_ws_accepted_a"]
    assert recovered_upstream.sent_text == []


def _completed_first_turn_upstream_batch(response_id: str) -> list[_FakeUpstreamMessage]:
    return [
        _ws_event({"type": "response.created", "response": {"id": response_id, "status": "in_progress"}}),
        _ws_event(
            {
                "type": "response.completed",
                "response": {
                    "id": response_id,
                    "status": "completed",
                    "output": [
                        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]}
                    ],
                },
            }
        ),
    ]


@pytest.mark.parametrize(
    "resend_kind",
    [
        "complete",
        "lite",
        "keyed",
        "settlement_failure",
        "missing_reply",
        "item_reference",
        "client_anchor",
        "visible_output",
        "same_account_capacity",
        "same_account_close",
        "stale_anchor",
    ],
)
def test_backend_responses_websocket_quota_replay_projects_verified_full_resend(
    app_instance,
    monkeypatch,
    resend_kind,
):
    """Replay only a complete portable transcript after a pre-output quota failure."""
    monkeypatch.setattr(proxy_module.LoadBalancer, "mark_rate_limit", AsyncMock())
    monkeypatch.setattr(proxy_module.LoadBalancer, "record_error", AsyncMock())
    reasoning = {"type": "reasoning", "id": "rs_prior", "summary": [], "encrypted_content": "owner-ciphertext"}
    assistant = {
        "type": "message",
        "id": "msg_prior",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "hi"}],
    }
    first_turn = _completed_first_turn_upstream_batch("resp_quota_anchor")
    completed = json.loads(cast(str, first_turn[-1].text))
    completed["response"]["output"] = [reasoning, assistant]
    first_turn[-1] = _ws_event(completed)
    failure = [_ws_event({"type": "error", "error": {"code": "usage_limit_reached", "message": "Quota exhausted"}})]
    if resend_kind == "visible_output":
        failure = [
            _ws_event({"type": "response.created", "response": {"id": "resp_partial", "status": "in_progress"}}),
            _ws_event({"type": "response.output_text.delta", "response_id": "resp_partial", "delta": "partial"}),
            *failure,
        ]
    elif resend_kind == "same_account_close":
        failure = [*_accepted_output_free_prelude("resp_accepted"), _FakeUpstreamMessage("close", close_code=1011)]
    elif resend_kind == "same_account_capacity":
        failure = [
            *_accepted_output_free_prelude("resp_accepted"),
            _ws_event({"type": "error", "error": {"code": "server_is_overloaded", "message": "Overloaded"}}),
        ]
    elif resend_kind == "stale_anchor":
        failure = [
            _ws_event(
                {
                    "type": "error",
                    "error": {
                        "code": "previous_response_not_found",
                        "param": "previous_response_id",
                        "message": "Previous response not found",
                    },
                }
            )
        ]
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[first_turn, failure],
    )
    recovered_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _completed_first_turn_upstream_batch("resp_quota_recovered"),
            _completed_first_turn_upstream_batch("resp_next_turn"),
        ],
    )
    failover = _TwoAccountWebSocketFailover(first_upstream, recovered_upstream)
    if resend_kind in {"same_account_capacity", "same_account_close", "stale_anchor"}:
        failover.upstreams_by_account[failover.FIRST_ACCOUNT_ID].append(recovered_upstream)
    if resend_kind == "same_account_capacity":
        monkeypatch.setattr(
            proxy_module.ProxyService,
            "_resolve_file_account_for_responses",
            AsyncMock(return_value=failover.FIRST_ACCOUNT_ID),
        )
    failover.install(monkeypatch)
    settlement_attempts = []
    if resend_kind in {"keyed", "settlement_failure"}:
        reservation = proxy_module.ApiKeyUsageReservationData(
            reservation_id="resv_quota_projection", key_id="key_quota_projection", model="gpt-5.4"
        )
        monkeypatch.setattr(
            proxy_module.ProxyService, "_reserve_websocket_api_key_usage", AsyncMock(return_value=reservation)
        )

        async def settle_usage(self, *args, **kwargs):
            assert failover.stream_errors == []
            settlement_attempts.append(kwargs.get("wait_for_settlement"))
            return resend_kind != "settlement_failure"

        monkeypatch.setattr(proxy_module.ProxyService, "_settle_stream_api_key_usage", settle_usage)
    suffix = [reasoning, assistant, failover.FOLLOW_UP_INPUT]
    if resend_kind == "missing_reply":
        suffix.remove(assistant)
    elif resend_kind == "item_reference":
        suffix.insert(1, {"type": "item_reference", "id": "msg_elsewhere"})
    follow_up = failover.response_create([failover.HISTORICAL_INPUT, *suffix])
    if resend_kind == "client_anchor":
        follow_up["previous_response_id"] = "resp_quota_anchor"
    requests = [failover.response_create([failover.HISTORICAL_INPUT]), follow_up]
    if resend_kind == "lite":
        for request in requests:
            request["input"].insert(0, {"type": "additional_tools", "role": "developer", "tools": []})
    next_suffix = [{**assistant, "id": "msg_recovered"}, {"role": "user", "content": "next turn"}]
    if resend_kind == "complete":
        requests.append(failover.response_create([failover.HISTORICAL_INPUT, *suffix, *next_suffix]))

    events, disconnect = failover.run(
        app_instance,
        requests=requests,
        headers={"Authorization": "Bearer external-token"},
    )

    assert disconnect is None
    assert len(first_upstream.sent_text) == 2
    anchored_payload = json.loads(first_upstream.sent_text[1])
    assert anchored_payload["previous_response_id"] == "resp_quota_anchor"
    expected_anchored_input = (
        [{"type": "item_reference", "id": "msg_elsewhere"}, assistant, failover.FOLLOW_UP_INPUT]
        if resend_kind == "item_reference"
        else [failover.FOLLOW_UP_INPUT]
    )
    if resend_kind != "client_anchor":
        assert anchored_payload["input"] == expected_anchored_input
    if resend_kind in {"same_account_capacity", "same_account_close", "stale_anchor"}:
        _assert_ws_single_response_lifecycle_completed(events, disconnect)
        assert failover.connect_accounts == [failover.FIRST_ACCOUNT_ID, failover.FIRST_ACCOUNT_ID]
        replay = json.loads(recovered_upstream.sent_text[0])
        if resend_kind == "same_account_capacity":
            assert replay["previous_response_id"] == "resp_quota_anchor"
            assert replay["input"] == expected_anchored_input
            return
        assert "previous_response_id" not in replay
        assert replay["input"] == [failover.HISTORICAL_INPUT, *suffix]
        return
    if resend_kind not in {"complete", "lite", "keyed", "settlement_failure"}:
        if resend_kind == "visible_output":
            assert [event["type"] for event in events] == ["response.created", "response.output_text.delta", "error"]
            assert events[-1]["error"]["code"] == "usage_limit_reached"
        else:
            assert events[-1]["response"]["error"]["code"] == "upstream_unavailable"
        assert failover.connect_accounts == [failover.FIRST_ACCOUNT_ID]
        assert recovered_upstream.sent_text == []
        return

    assert _assert_ws_single_response_lifecycle_completed(failover.turn_events[1], None) == "resp_quota_recovered"
    if resend_kind in {"lite", "keyed", "settlement_failure"}:
        failover.assert_retried_on_another_account()
        replay = json.loads(recovered_upstream.sent_text[0])
        assert "previous_response_id" not in replay
        assert all(item.get("type") != "reasoning" for item in replay["input"])
        if resend_kind == "lite":
            assert replay["reasoning"] == {"context": "all_turns"}
        else:
            assert settlement_attempts and all(settlement_attempts)
            assert failover.stream_errors == (
                [] if resend_kind == "settlement_failure" else [(failover.FIRST_ACCOUNT_ID, "usage_limit_reached")]
            )
        return
    assert _assert_ws_single_response_lifecycle_completed(events, disconnect) == "resp_next_turn"
    failover.assert_retried_on_another_account()
    assert len(recovered_upstream.sent_text) == 2
    replay = json.loads(recovered_upstream.sent_text[0])
    assert "previous_response_id" not in replay
    assert replay["input"] == [
        failover.HISTORICAL_INPUT,
        {key: value for key, value in assistant.items() if key != "id"},
        failover.FOLLOW_UP_INPUT,
    ]
    next_payload = json.loads(recovered_upstream.sent_text[1])
    assert next_payload["previous_response_id"] == "resp_quota_recovered"
    assert next_payload["input"] == next_suffix
    assert (failover.FIRST_ACCOUNT_ID, "usage_limit_reached") in failover.stream_errors


def test_backend_responses_websocket_keyed_precreated_soft_affinity_quota_selects_account_b(
    app_instance,
    monkeypatch,
):
    """Keyed anchorless pre-created quota failure with soft affinity to A must
    avoid re-selecting A on reconnect (while A's health penalty stays deferred
    until settlement) and select healthy account B via real sticky selection."""
    from app.db.models import StickySession, StickySessionKind
    from app.modules.proxy.sticky_repository import StickySessionsRepository

    account_a_id = "acct_ws_keyed_soft_a"
    account_b_id = "acct_ws_keyed_soft_b"
    sticky_key = "pck_ws_keyed_precreated_soft_affinity"

    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _ws_event(
                    {
                        "type": "error",
                        "error": {"code": "usage_limit_reached", "message": "Quota exhausted"},
                    }
                )
            ]
        ],
    )
    recovered_upstream = _recovered_upstream("resp_ws_keyed_soft_recovered")
    upstreams_by_account: dict[str, deque[_FakeUpstreamWebSocket]] = {
        account_a_id: deque([first_upstream]),
        account_b_id: deque([recovered_upstream]),
    }
    connect_accounts: list[str] = []
    excluded_at_connect: list[set[str]] = []
    reallocate_at_connect: list[bool] = []
    order_events: list[str] = []
    account_a_status_at_reconnect: list[AccountStatus | None] = []
    created_api_key: list[ApiKeyData] = []

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        del request
        return created_api_key[0]

    original_settle = proxy_module.ProxyService._settle_stream_api_key_usage
    original_handle_stream_error = proxy_module.ProxyService._handle_stream_error

    async def spy_settle(self, *args, **kwargs):
        order_events.append("settle")
        return await original_settle(self, *args, **kwargs)

    async def spy_handle_stream_error(self, account, error, code, http_status=None):
        order_events.append(f"health:{account.id}:{code}")
        return await original_handle_stream_error(self, account, error, code, http_status)

    async def fake_try_open_websocket_connect_attempt(
        self,
        account,
        headers,
        *,
        request_state,
        **kwargs,
    ):
        del self, headers, kwargs
        connect_accounts.append(account.id)
        excluded_at_connect.append(set(request_state.excluded_account_ids))
        reallocate_at_connect.append(request_state.affinity_policy.reallocate_sticky)
        if len(connect_accounts) == 2:
            # At reconnect, reservation has not settled and A's penalty has not drained yet.
            assert order_events == []
            async with SessionLocal() as session:
                row = await session.get(Account, account_a_id)
                account_a_status_at_reconnect.append(row.status if row is not None else None)
        return account, upstreams_by_account[account.id].popleft()

    async def prepare_rows() -> ApiKeyData:
        now = proxy_module.utcnow()
        async with SessionLocal() as session:
            for account_id, email in ((account_a_id, "soft-a@example.com"), (account_b_id, "soft-b@example.com")):
                session.add(
                    Account(
                        id=account_id,
                        chatgpt_account_id=account_id,
                        email=email,
                        plan_type="plus",
                        access_token_encrypted=b"access",
                        refresh_token_encrypted=b"refresh",
                        id_token_encrypted=b"id",
                        last_refresh=now,
                        status=AccountStatus.ACTIVE,
                    )
                )
            await session.flush()
            session.add(
                StickySession(
                    key=sticky_key,
                    kind=StickySessionKind.PROMPT_CACHE,
                    account_id=account_a_id,
                )
            )
            await session.commit()

        async with SessionLocal() as session:
            service = ApiKeysService(ApiKeysRepository(session))
            return await service.create_key(
                ApiKeyCreateData(
                    name="ws keyed soft affinity",
                    allowed_models=None,
                    limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000)],
                )
            )

    async def read_sticky_owner() -> str | None:
        async with SessionLocal() as session:
            return await StickySessionsRepository(session).get_account_id(
                sticky_key,
                kind=StickySessionKind.PROMPT_CACHE,
            )

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module.ProxyService, "_settle_stream_api_key_usage", spy_settle)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", spy_handle_stream_error)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "prompt_cache_key": sticky_key,
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        assert client.portal is not None
        created_api_key.append(client.portal.call(prepare_rows))
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={"Authorization": "Bearer keyed-soft-affinity"},
        ) as websocket:
            websocket.send_text(json.dumps(request_payload))
            events, disconnect = _receive_until_terminal(websocket)
        sticky_owner = client.portal.call(read_sticky_owner)

    created_id = _assert_ws_single_response_lifecycle_completed(events, disconnect)
    assert created_id == "resp_ws_keyed_soft_recovered"
    assert connect_accounts == [account_a_id, account_b_id]
    assert excluded_at_connect == [set(), {account_a_id}]
    assert reallocate_at_connect == [False, True]
    assert account_a_status_at_reconnect == [AccountStatus.ACTIVE]
    assert order_events == ["settle", f"health:{account_a_id}:usage_limit_reached"]
    assert sticky_owner == account_b_id
    assert len(first_upstream.sent_text) == 1
    assert len(recovered_upstream.sent_text) == 1


@pytest.mark.parametrize("control_kind", ["turn_state", "file_pinned"])
def test_backend_responses_websocket_keyed_precreated_owner_pinned_controls_stay_on_owner(
    app_instance,
    monkeypatch,
    control_kind,
):
    """Hard-owner (turn_state) and file-pinned keyed pre-created replays must
    stay on their owner without exclusion or sticky reallocation."""
    from app.db.models import StickySession, StickySessionKind

    owner_id = f"acct_ws_keyed_{control_kind}_owner"
    other_id = f"acct_ws_keyed_{control_kind}_other"
    turn_state_key = f"turn_keyed_{control_kind}_0123456789abcdef"

    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _ws_event(
                    {
                        "type": "error",
                        "error": {
                            "type": "service_unavailable_error",
                            "code": "server_is_overloaded",
                            "message": "Our servers are currently overloaded. Please try again later.",
                        },
                    }
                )
            ]
        ],
    )
    owner_recovered_upstream = _recovered_upstream(f"resp_ws_keyed_{control_kind}_recovered")
    other_upstream = _recovered_upstream(f"resp_ws_keyed_{control_kind}_unused")
    upstreams_by_account: dict[str, deque[_FakeUpstreamWebSocket]] = {
        owner_id: deque([first_upstream, owner_recovered_upstream]),
        other_id: deque([other_upstream]),
    }
    connect_accounts: list[str] = []
    excluded_at_connect: list[set[str]] = []
    reallocate_at_connect: list[bool] = []
    order_events: list[str] = []
    created_api_key: list[ApiKeyData] = []

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        del request
        return created_api_key[0]

    original_settle = proxy_module.ProxyService._settle_stream_api_key_usage
    original_handle_stream_error = proxy_module.ProxyService._handle_stream_error

    async def spy_settle(self, *args, **kwargs):
        order_events.append("settle")
        return await original_settle(self, *args, **kwargs)

    async def spy_handle_stream_error(self, account, error, code, http_status=None):
        order_events.append(f"health:{account.id}:{code}")
        return await original_handle_stream_error(self, account, error, code, http_status)

    async def fake_try_open_websocket_connect_attempt(
        self,
        account,
        headers,
        *,
        request_state,
        **kwargs,
    ):
        del self, headers, kwargs
        connect_accounts.append(account.id)
        excluded_at_connect.append(set(request_state.excluded_account_ids))
        reallocate_at_connect.append(request_state.affinity_policy.reallocate_sticky)
        return account, upstreams_by_account[account.id].popleft()

    async def prepare_rows() -> ApiKeyData:
        now = proxy_module.utcnow()
        async with SessionLocal() as session:
            for account_id, email in (
                (owner_id, f"{control_kind}-a@example.com"),
                (other_id, f"{control_kind}-b@example.com"),
            ):
                session.add(
                    Account(
                        id=account_id,
                        chatgpt_account_id=account_id,
                        email=email,
                        plan_type="plus",
                        access_token_encrypted=b"access",
                        refresh_token_encrypted=b"refresh",
                        id_token_encrypted=b"id",
                        last_refresh=now,
                        status=AccountStatus.ACTIVE,
                    )
                )
            await session.flush()
            if control_kind == "turn_state":
                session.add(
                    StickySession(
                        key=turn_state_key,
                        kind=StickySessionKind.CODEX_SESSION,
                        account_id=owner_id,
                    )
                )
            await session.commit()

        async with SessionLocal() as session:
            service = ApiKeysService(ApiKeysRepository(session))
            return await service.create_key(
                ApiKeyCreateData(
                    name=f"ws keyed {control_kind}",
                    allowed_models=None,
                    limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000)],
                )
            )

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module.ProxyService, "_settle_stream_api_key_usage", spy_settle)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", spy_handle_stream_error)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_try_open_websocket_connect_attempt",
        fake_try_open_websocket_connect_attempt,
    )
    if control_kind == "turn_state":
        monkeypatch.setattr(
            proxy_module.ProxyService,
            "_resolve_compact_turn_state_owner",
            AsyncMock(return_value=owner_id),
        )
        headers = {
            "Authorization": f"Bearer keyed-{control_kind}",
            "x-codex-turn-state": turn_state_key,
        }
        input_items: list[dict[str, Any]] = [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}]
    else:
        monkeypatch.setattr(
            proxy_module.ProxyService,
            "_resolve_file_account_for_responses",
            AsyncMock(return_value=owner_id),
        )
        headers = {"Authorization": f"Bearer keyed-{control_kind}"}
        input_items = [{"role": "user", "content": [{"type": "input_file", "file_id": "file_keyed_owner"}]}]

    request_payload = {
        "type": "response.create",
        "model": "gpt-5.4",
        "prompt_cache_key": f"pck_keyed_{control_kind}",
        "input": input_items,
        "stream": True,
    }

    with TestClient(app_instance) as client:
        assert client.portal is not None
        created_api_key.append(client.portal.call(prepare_rows))
        with client.websocket_connect("/backend-api/codex/responses", headers=headers) as websocket:
            websocket.send_text(json.dumps(request_payload))
            events, disconnect = _receive_until_terminal(websocket)

    created_id = _assert_ws_single_response_lifecycle_completed(events, disconnect)
    assert created_id == f"resp_ws_keyed_{control_kind}_recovered"
    assert connect_accounts == [owner_id, owner_id]
    assert excluded_at_connect == [set(), set()]
    assert reallocate_at_connect == [False, False]
    assert order_events == ["settle", f"health:{owner_id}:server_is_overloaded"]
    assert other_upstream.sent_text == []
    assert len(owner_recovered_upstream.sent_text) == 1


def _assert_anchored_follow_up_replayed_with_fresh_body(
    failover: _TwoAccountWebSocketFailover,
    *,
    first_upstream: _FakeUpstreamWebSocket,
    recovered_upstream: _FakeUpstreamWebSocket,
    anchor_response_id: str,
) -> None:
    """The follow-up went upstream anchored (proxy-injected Lite continuity) and
    was replayed on the other account as the retained full resend."""
    assert [event["type"] for event in failover.turn_events[0]] == ["response.created", "response.completed"]
    failover.assert_retried_on_another_account()
    assert len(first_upstream.sent_text) == 2
    anchored_payload = json.loads(first_upstream.sent_text[1])
    assert anchored_payload["previous_response_id"] == anchor_response_id
    assert anchored_payload["input"] == [failover.FOLLOW_UP_INPUT]
    assert len(recovered_upstream.sent_text) == 1
    fresh_payload = json.loads(recovered_upstream.sent_text[0])
    assert "previous_response_id" not in fresh_payload
    assert fresh_payload["input"] == [failover.HISTORICAL_INPUT, failover.FOLLOW_UP_INPUT]


def test_backend_responses_websocket_retries_anchored_accepted_abrupt_close_with_the_fresh_body(
    app_instance,
    monkeypatch,
):
    """#2127 P1: a follow-up turn whose ``previous_response_id`` the proxy
    injected is bound to the anchor's owner at dispatch. When upstream accepts
    it and drops the transport before any output, the replay swaps in the
    retained full resend and must release that owner pin with the anchor, so
    the reconnect that excludes the failing account still has an eligible
    account. With the pin left behind the replay excluded the account it
    required and the reconnect failed closed."""
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _completed_first_turn_upstream_batch("resp_ws_anchor_turn_1"),
            [
                *_accepted_output_free_prelude("resp_ws_anchored_accepted_closed"),
                _FakeUpstreamMessage("close", close_code=1011),
            ],
        ],
    )
    recovered_upstream = _recovered_upstream("resp_ws_anchored_close_recovered")
    failover = _TwoAccountWebSocketFailover(first_upstream, recovered_upstream)
    failover.install(monkeypatch)

    events, disconnect = failover.run_anchored_follow_up(app_instance)

    created_id = _assert_ws_single_response_lifecycle_completed(events, disconnect)
    assert created_id == "resp_ws_anchored_accepted_closed"
    _assert_anchored_follow_up_replayed_with_fresh_body(
        failover,
        first_upstream=first_upstream,
        recovered_upstream=recovered_upstream,
        anchor_response_id="resp_ws_anchor_turn_1",
    )


@pytest.mark.parametrize(
    ("error_code", "error_message"),
    [
        ("server_is_overloaded", "Our servers are currently overloaded. Please try again later."),
        ("model_at_capacity", "Selected model is at capacity. Please try a different model."),
    ],
)
def test_backend_responses_websocket_retries_anchored_accepted_capacity_error_with_the_fresh_body(
    app_instance,
    monkeypatch,
    error_code,
    error_message,
):
    """#2127 P2: the accepted anchored follow-up fails output-free with a
    capacity terminal. Both capacity codes must take the owner-switch path: the
    retained full resend replaces the anchored body and the replay lands on
    the other account. With ``model_at_capacity`` reported raw the replay kept
    the anchored body and its owner pin, so the reconnect either had to reuse
    the spent owner or was refused."""
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _completed_first_turn_upstream_batch("resp_ws_anchor_capacity_turn_1"),
            [
                *_accepted_output_free_prelude("resp_ws_anchored_accepted_capacity_failed"),
                _ws_event(
                    {
                        "type": "error",
                        "error": {
                            "type": "service_unavailable_error",
                            "code": error_code,
                            "message": error_message,
                        },
                    }
                ),
            ],
        ],
    )
    recovered_upstream = _recovered_upstream("resp_ws_anchored_capacity_recovered")
    failover = _TwoAccountWebSocketFailover(first_upstream, recovered_upstream)
    failover.install(monkeypatch)

    events, disconnect = failover.run_anchored_follow_up(app_instance)

    created_id = _assert_ws_single_response_lifecycle_completed(events, disconnect)
    assert created_id == "resp_ws_anchored_accepted_capacity_failed"
    _assert_anchored_follow_up_replayed_with_fresh_body(
        failover,
        first_upstream=first_upstream,
        recovered_upstream=recovered_upstream,
        anchor_response_id="resp_ws_anchor_capacity_turn_1",
    )
    assert (failover.FIRST_ACCOUNT_ID, "server_is_overloaded") in failover.stream_errors


_PRECREATED_MODEL_REJECTIONS = [
    pytest.param(
        400,
        {
            "type": "invalid_request_error",
            "code": "invalid_request_error",
            "message": "The 'gpt-5.4' model is not supported when using Codex with a ChatGPT account.",
        },
        id="account_model_unsupported",
    ),
    pytest.param(
        404,
        {
            "type": "invalid_request_error",
            "code": "model_not_found",
            "message": "The model `gpt-5.4` does not exist or you do not have access to it.",
        },
        id="model_not_found",
    ),
]


@pytest.mark.parametrize("production_connector", [False, True], ids=["fake_connector", "production_connector"])
@pytest.mark.parametrize(("status", "error"), _PRECREATED_MODEL_REJECTIONS)
def test_backend_responses_websocket_retries_anchored_precreated_model_rejection_with_the_fresh_body(
    app_instance,
    monkeypatch,
    status,
    error,
    production_connector,
):
    """A follow-up turn goes upstream anchored on the proxy-injected
    ``previous_response_id`` and is therefore pinned to the anchor's owner at
    dispatch. When that owner rejects the model before ``response.created``,
    the pre-created replay must still swap in the retained full resend, release
    the pin with the anchor and land on the other account: the owner decision
    belongs after the body prep, once the pin is reconciled with the body that
    is actually sent. Gating on the pre-replay pin surfaced the rejection on
    every continuation turn, for the legacy entitlement message and for
    ``model_not_found`` alike."""
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _completed_first_turn_upstream_batch("resp_ws_anchor_model_turn_1"),
            [_ws_event({"type": "error", "status": status, "error": error})],
        ],
    )
    recovered_upstream = _recovered_upstream("resp_ws_anchored_model_recovered")
    failover = _TwoAccountWebSocketFailover(first_upstream, recovered_upstream)
    real_connector = proxy_module.ProxyService._connect_proxy_websocket
    failover.install(monkeypatch)

    if production_connector:
        # Keep both the connector and its account-selection policy real; only
        # replace the load-balancer boundary and credential/network I/O.
        async def select_account(self, deadline, **kwargs):
            del self, deadline
            excluded = set(kwargs["exclude_account_ids"])
            preferred = kwargs["preferred_account_id"]
            required = preferred if not kwargs["fallback_on_preferred_account_unavailable"] else None
            failover.excluded_at_connect.append(excluded)
            failover.required_at_connect.append(required)
            candidates = [
                account_id
                for account_id in failover.upstreams_by_account
                if account_id not in excluded and (required is None or account_id == required)
            ]
            assert candidates, "fresh-body replay must release the rejected anchor owner"
            account = Account(id=candidates[0], security_work_authorized=False)
            return proxy_module.AccountSelection(account=account, error_message=None)

        async def ensure_fresh(self, account, **kwargs):
            del self, kwargs
            return account

        async def open_upstream(self, account, headers, **kwargs):
            del self, headers, kwargs
            failover.connect_accounts.append(account.id)
            return failover.upstreams_by_account[account.id].popleft()

        monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", real_connector)
        monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget_compatible", select_account)
        monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
        monkeypatch.setattr(proxy_module.ProxyService, "_open_upstream_websocket_with_budget", open_upstream)

    events, disconnect = failover.run_anchored_follow_up(app_instance)

    created_id = _assert_ws_single_response_lifecycle_completed(events, disconnect)
    assert created_id == "resp_ws_anchored_model_recovered"
    _assert_anchored_follow_up_replayed_with_fresh_body(
        failover,
        first_upstream=first_upstream,
        recovered_upstream=recovered_upstream,
        anchor_response_id="resp_ws_anchor_model_turn_1",
    )


@pytest.mark.parametrize("has_replacement", [True, False], ids=["replacement_rejects", "no_candidate"])
@pytest.mark.parametrize(("status", "error"), _PRECREATED_MODEL_REJECTIONS)
def test_backend_responses_websocket_preserves_exhausted_precreated_model_rejection(
    app_instance,
    monkeypatch,
    status,
    error,
    has_replacement,
):
    """Exhausted movable model replay returns the latest rejected account's envelope.

    The first rejection moves to one sibling account; when that account rejects
    the same model with a distinct envelope, the real connector clears A's
    fallback and surfaces B's exact envelope. When selection finds no replacement,
    A's original envelope survives.
    """
    second_error = {
        **error,
        "message": f"Replacement rejection: {error['message']}",
        "param": "reasoning.effort",
    }
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[[_ws_event({"type": "error", "status": status, "error": error})]],
    )
    second_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[[_ws_event({"type": "error", "status": status, "error": second_error})]],
    )
    failover = _TwoAccountWebSocketFailover(first_upstream, second_upstream)
    real_connector = proxy_module.ProxyService._connect_proxy_websocket
    failover.install(monkeypatch)
    available_accounts = (
        [failover.FIRST_ACCOUNT_ID, failover.SECOND_ACCOUNT_ID] if has_replacement else [failover.FIRST_ACCOUNT_ID]
    )

    async def select_account(self, deadline, **kwargs):
        del self, deadline
        excluded = set(kwargs["exclude_account_ids"])
        preferred = kwargs["preferred_account_id"]
        required = preferred if not kwargs["fallback_on_preferred_account_unavailable"] else None
        failover.excluded_at_connect.append(excluded)
        failover.required_at_connect.append(required)
        candidates = [
            account_id
            for account_id in available_accounts
            if account_id not in excluded and (required is None or account_id == required)
        ]
        if not candidates:
            return proxy_module.AccountSelection(
                account=None,
                error_message="No active accounts available",
                error_code="no_accounts",
            )
        return proxy_module.AccountSelection(
            account=Account(id=candidates[0], security_work_authorized=False),
            error_message=None,
        )

    async def ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    async def open_upstream(self, account, headers, **kwargs):
        del self, headers, kwargs
        failover.connect_accounts.append(account.id)
        return failover.upstreams_by_account[account.id].popleft()

    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", real_connector)
    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget_compatible", select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module.ProxyService, "_open_upstream_websocket_with_budget", open_upstream)

    events, disconnect = failover.run(app_instance)

    assert disconnect is None
    if has_replacement:
        assert events == [{"type": "error", "status": status, "error": second_error}]
        assert failover.connect_accounts == [failover.FIRST_ACCOUNT_ID, failover.SECOND_ACCOUNT_ID]
        assert len(first_upstream.sent_text) == 1
        assert len(second_upstream.sent_text) == 1
    else:
        assert events == [{"type": "error", "status": status, "error": error}]
        assert failover.connect_accounts == [failover.FIRST_ACCOUNT_ID]
        assert len(first_upstream.sent_text) == 1
        assert not second_upstream.sent_text


@pytest.mark.parametrize(("status", "error"), _PRECREATED_MODEL_REJECTIONS)
def test_backend_responses_websocket_surfaces_a_turn_state_owner_precreated_model_rejection(
    app_instance,
    monkeypatch,
    status,
    error,
):
    """Negative control: in a native ``x-codex-turn-state`` session the
    follow-up is owner-bound by the turn state, which the fresh-body prep
    cannot release. Re-sending the same model to the same owner would only be
    rejected again, so the original rejection is surfaced as-is: no account is
    excluded and no replacement connect is attempted."""
    first_turn_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_completed_first_turn_upstream_batch("resp_ws_turn_state_model_turn_1")],
    )
    rejecting_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[[_ws_event({"type": "error", "status": status, "error": error})]],
    )
    owner_unused_upstream = _recovered_upstream("resp_ws_turn_state_model_owner_unused")
    other_account_upstream = _recovered_upstream("resp_ws_turn_state_model_other_account")
    failover = _TwoAccountWebSocketFailover(first_turn_upstream, other_account_upstream)
    failover.upstreams_by_account[failover.FIRST_ACCOUNT_ID].extend([rejecting_upstream, owner_unused_upstream])
    failover.install(monkeypatch)

    events, disconnect = failover.run_turn_state_follow_up(app_instance)

    assert disconnect is None
    assert [event["type"] for event in failover.turn_events[0]] == ["response.created", "response.completed"]
    assert [event["type"] for event in events] == ["error"]
    assert events[0]["status"] == status
    assert events[0]["error"]["code"] == error["code"]
    assert events[0]["error"]["message"] == error["message"]
    assert not failover.refused_connects, failover.refused_connects
    assert failover.connect_accounts == [failover.FIRST_ACCOUNT_ID, failover.FIRST_ACCOUNT_ID], (
        failover.connect_accounts
    )
    assert owner_unused_upstream.sent_text == []
    assert other_account_upstream.sent_text == []


def test_backend_responses_websocket_replays_a_client_anchored_accepted_capacity_error_on_its_owner(
    app_instance,
    monkeypatch,
):
    """#2127 round 2 P2: the client anchors its follow-up on the first turn's
    id itself and repeats the history (a proof-gated, retry-safe full resend).
    The owner-switch prep only strips proxy-injected anchors, so this accepted
    turn cannot leave the anchor's owner. When upstream accepts it and fails it
    output-free with a capacity terminal, the proxy must re-send the anchored
    body once to that owner -- not fail the turn closed as
    ``previous_response_owner_unavailable`` (what the pre-created anchored
    branch did) and not move it to the other account."""
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _completed_first_turn_upstream_batch("resp_ws_client_anchor_turn_1"),
            [
                *_accepted_output_free_prelude("resp_ws_client_anchored_accepted_capacity_failed"),
                _ws_event(
                    {
                        "type": "error",
                        "error": {
                            "type": "service_unavailable_error",
                            "code": "server_is_overloaded",
                            "message": "Our servers are currently overloaded. Please try again later.",
                        },
                    }
                ),
            ],
        ],
    )
    owner_recovered_upstream = _recovered_upstream("resp_ws_client_anchored_owner_recovered")
    other_account_upstream = _recovered_upstream("resp_ws_client_anchored_other_account")
    failover = _TwoAccountWebSocketFailover(first_upstream, other_account_upstream)
    # The owner serves the replay on a fresh socket; the other account must stay idle.
    failover.upstreams_by_account[failover.FIRST_ACCOUNT_ID].append(owner_recovered_upstream)
    failover.install(monkeypatch)

    events, disconnect = failover.run(
        app_instance,
        requests=[
            failover.response_create([failover.HISTORICAL_INPUT]),
            {
                **failover.response_create([failover.HISTORICAL_INPUT, failover.FOLLOW_UP_INPUT]),
                "previous_response_id": "resp_ws_client_anchor_turn_1",
            },
        ],
        headers={"Authorization": "Bearer external-token", "session_id": "sid-ws-client-anchored-accepted"},
    )

    created_id = _assert_ws_single_response_lifecycle_completed(events, disconnect)
    assert created_id == "resp_ws_client_anchored_accepted_capacity_failed"
    assert [event["type"] for event in failover.turn_events[0]] == ["response.created", "response.completed"]
    assert not failover.refused_connects, failover.refused_connects
    assert failover.connect_accounts == [failover.FIRST_ACCOUNT_ID, failover.FIRST_ACCOUNT_ID], (
        failover.connect_accounts
    )
    assert failover.excluded_at_connect[-1] == set(), failover.excluded_at_connect
    assert failover.required_at_connect[-1] == failover.FIRST_ACCOUNT_ID, failover.required_at_connect
    assert len(first_upstream.sent_text) == 2
    anchored_payload = json.loads(first_upstream.sent_text[1])
    assert anchored_payload["previous_response_id"] == "resp_ws_client_anchor_turn_1"
    assert len(owner_recovered_upstream.sent_text) == 1
    replayed_payload = json.loads(owner_recovered_upstream.sent_text[0])
    assert replayed_payload["previous_response_id"] == "resp_ws_client_anchor_turn_1"
    assert replayed_payload["input"] == anchored_payload["input"]
    assert other_account_upstream.sent_text == []
    assert (failover.FIRST_ACCOUNT_ID, "server_is_overloaded") in failover.stream_errors


def _turn_state_owner_failover(
    accepted_failure: list[_FakeUpstreamMessage],
) -> tuple[
    _TwoAccountWebSocketFailover, _SequencedUpstreamWebSocket, _SequencedUpstreamWebSocket, _SequencedUpstreamWebSocket
]:
    """Owner ``acct_ws_accepted_a`` serves turn 1, then accepts and fails the
    follow-up, then serves the replay on a fresh socket; ``acct_ws_accepted_b``
    must stay idle."""
    first_turn_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[_completed_first_turn_upstream_batch("resp_ws_turn_state_turn_1")],
    )
    accepted_upstream = _SequencedUpstreamWebSocket([], deferred_message_batches=[accepted_failure])
    owner_recovered_upstream = _recovered_upstream("resp_ws_turn_state_owner_recovered")
    other_account_upstream = _recovered_upstream("resp_ws_turn_state_other_account")
    failover = _TwoAccountWebSocketFailover(first_turn_upstream, other_account_upstream)
    failover.upstreams_by_account[failover.FIRST_ACCOUNT_ID].extend([accepted_upstream, owner_recovered_upstream])
    return failover, accepted_upstream, owner_recovered_upstream, other_account_upstream


def _assert_turn_state_follow_up_re_sent_to_its_owner(
    failover: _TwoAccountWebSocketFailover,
    *,
    accepted_upstream: _SequencedUpstreamWebSocket,
    owner_recovered_upstream: _SequencedUpstreamWebSocket,
    other_account_upstream: _SequencedUpstreamWebSocket,
) -> None:
    assert [event["type"] for event in failover.turn_events[0]] == ["response.created", "response.completed"]
    assert not failover.refused_connects, failover.refused_connects
    # Turn 1, the accepted follow-up, and its replay all connect to the owner;
    # the turn-state owner is required on the reconnect, so it is never excluded.
    assert failover.connect_accounts == [failover.FIRST_ACCOUNT_ID] * 3, failover.connect_accounts
    assert failover.excluded_at_connect[-1] == set(), failover.excluded_at_connect
    assert failover.required_at_connect[-1] == failover.FIRST_ACCOUNT_ID, failover.required_at_connect
    anchored_payload = json.loads(accepted_upstream.sent_text[0])
    assert anchored_payload["previous_response_id"] == "resp_ws_turn_state_turn_1"
    assert anchored_payload["input"] == [failover.FOLLOW_UP_INPUT]
    assert len(owner_recovered_upstream.sent_text) == 1
    replayed_payload = json.loads(owner_recovered_upstream.sent_text[0])
    assert "previous_response_id" not in replayed_payload
    assert replayed_payload["input"] == [failover.HISTORICAL_INPUT, failover.FOLLOW_UP_INPUT]
    assert other_account_upstream.sent_text == []


@pytest.mark.parametrize(
    ("error_code", "error_message"),
    [
        ("server_is_overloaded", "Our servers are currently overloaded. Please try again later."),
        ("model_at_capacity", "Selected model is at capacity. Please try a different model."),
    ],
)
def test_backend_responses_websocket_re_sends_a_turn_state_accepted_capacity_error_to_its_owner(
    app_instance,
    monkeypatch,
    error_code,
    error_message,
):
    """#2127 round 3 P1 (capacity path): in a native ``x-codex-turn-state``
    session the accepted follow-up is owner-bound by the turn state itself.
    The fresh-body install cleared the owner pin, the exclusion predicate saw
    a movable replay and excluded the owner, and the session loop then
    re-resolved and hard-required that same owner: ``previous_response_owner_
    unavailable`` reached the client after ``response.created``, with no
    replay. The replay must go back to the owner on a fresh socket."""
    failover, accepted_upstream, owner_recovered_upstream, other_account_upstream = _turn_state_owner_failover(
        [
            *_accepted_output_free_prelude("resp_ws_turn_state_accepted_capacity_failed"),
            _ws_event(
                {
                    "type": "error",
                    "error": {"type": "service_unavailable_error", "code": error_code, "message": error_message},
                }
            ),
        ]
    )
    failover.install(monkeypatch)

    events, disconnect = failover.run_turn_state_follow_up(app_instance)

    created_id = _assert_ws_single_response_lifecycle_completed(events, disconnect)
    assert created_id == "resp_ws_turn_state_accepted_capacity_failed"
    _assert_turn_state_follow_up_re_sent_to_its_owner(
        failover,
        accepted_upstream=accepted_upstream,
        owner_recovered_upstream=owner_recovered_upstream,
        other_account_upstream=other_account_upstream,
    )
    assert (failover.FIRST_ACCOUNT_ID, "server_is_overloaded") in failover.stream_errors


def test_backend_responses_websocket_re_sends_a_turn_state_accepted_abrupt_close_to_its_owner(
    app_instance,
    monkeypatch,
):
    """#2127 round 3 P1 (transport-close path): same turn-state session, the
    owner drops the socket after accepting the follow-up. The replay reconnects
    to the owner with the fresh body instead of excluding it."""
    failover, accepted_upstream, owner_recovered_upstream, other_account_upstream = _turn_state_owner_failover(
        [
            *_accepted_output_free_prelude("resp_ws_turn_state_accepted_closed"),
            _FakeUpstreamMessage("close", close_code=1011),
        ]
    )
    failover.install(monkeypatch)

    events, disconnect = failover.run_turn_state_follow_up(app_instance)

    created_id = _assert_ws_single_response_lifecycle_completed(events, disconnect)
    assert created_id == "resp_ws_turn_state_accepted_closed"
    _assert_turn_state_follow_up_re_sent_to_its_owner(
        failover,
        accepted_upstream=accepted_upstream,
        owner_recovered_upstream=owner_recovered_upstream,
        other_account_upstream=other_account_upstream,
    )


def test_backend_responses_websocket_reconnects_a_client_anchored_accepted_abrupt_close_to_its_owner(
    app_instance,
    monkeypatch,
):
    """#2127 round 3 P2 (transport-close path): the client anchors its
    follow-up on the first turn's id itself and repeats the history. When the
    owner accepts the turn and drops the socket before any output, the replay
    swaps the retained full resend in but the anchor was the client's, so the
    owner pin stays: the proxy reconnects to the owner without excluding it
    (spec: a client-supplied anchor cannot release the pin; the capacity path
    already keeps the turn on its owner). The pin reconciliation had released
    it and moved the client's continuation to the other account."""
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _completed_first_turn_upstream_batch("resp_ws_client_anchor_close_turn_1"),
            [
                *_accepted_output_free_prelude("resp_ws_client_anchored_accepted_closed"),
                _FakeUpstreamMessage("close", close_code=1011),
            ],
        ],
    )
    owner_recovered_upstream = _recovered_upstream("resp_ws_client_anchored_close_owner_recovered")
    other_account_upstream = _recovered_upstream("resp_ws_client_anchored_close_other_account")
    failover = _TwoAccountWebSocketFailover(first_upstream, other_account_upstream)
    failover.upstreams_by_account[failover.FIRST_ACCOUNT_ID].append(owner_recovered_upstream)
    failover.install(monkeypatch)

    events, disconnect = failover.run(
        app_instance,
        requests=[
            failover.response_create([failover.HISTORICAL_INPUT]),
            {
                **failover.response_create([failover.HISTORICAL_INPUT, failover.FOLLOW_UP_INPUT]),
                "previous_response_id": "resp_ws_client_anchor_close_turn_1",
            },
        ],
        headers={"Authorization": "Bearer external-token", "session_id": "sid-ws-client-anchored-close"},
    )

    created_id = _assert_ws_single_response_lifecycle_completed(events, disconnect)
    assert created_id == "resp_ws_client_anchored_accepted_closed"
    assert [event["type"] for event in failover.turn_events[0]] == ["response.created", "response.completed"]
    assert not failover.refused_connects, failover.refused_connects
    assert failover.connect_accounts == [failover.FIRST_ACCOUNT_ID, failover.FIRST_ACCOUNT_ID], (
        failover.connect_accounts
    )
    assert failover.excluded_at_connect[-1] == set(), failover.excluded_at_connect
    assert failover.required_at_connect[-1] == failover.FIRST_ACCOUNT_ID, failover.required_at_connect
    assert len(first_upstream.sent_text) == 2
    anchored_payload = json.loads(first_upstream.sent_text[1])
    assert anchored_payload["previous_response_id"] == "resp_ws_client_anchor_close_turn_1"
    # The owner receives the client's full resend with the anchor stripped
    # (the transport close leaves the anchor's fate unknown, so the
    # self-contained history is what goes upstream, as on ``main``).
    assert len(owner_recovered_upstream.sent_text) == 1
    replayed_payload = json.loads(owner_recovered_upstream.sent_text[0])
    assert "previous_response_id" not in replayed_payload
    assert replayed_payload["input"] == [failover.HISTORICAL_INPUT, failover.FOLLOW_UP_INPUT]
    assert other_account_upstream.sent_text == []


_BARE_SESSION_ACCEPTED_TERMINALS = [
    pytest.param(
        _ws_event(
            {
                "type": "error",
                "error": {
                    "type": "service_unavailable_error",
                    "code": "server_is_overloaded",
                    "message": "Our servers are currently overloaded. Please try again later.",
                },
            }
        ),
        id="capacity_error",
    ),
    pytest.param(
        _ws_event(
            {
                "type": "error",
                "error": {
                    "type": "service_unavailable_error",
                    "code": "model_at_capacity",
                    "message": "Selected model is at capacity. Please try a different model.",
                },
            }
        ),
        id="model_at_capacity",
    ),
    pytest.param(_FakeUpstreamMessage("close", close_code=1011), id="abrupt_close"),
]


@pytest.mark.parametrize("terminal", _BARE_SESSION_ACCEPTED_TERMINALS)
def test_backend_responses_websocket_re_sends_a_bare_session_accepted_failure_to_its_hard_sticky_owner(
    app_instance,
    monkeypatch,
    terminal,
):
    """#2127 round 7 P2: a native Codex connection carries ``session_id``; an
    old replica may have persisted that raw value as a hard ``CODEX_SESSION``
    row naming ``acct_ws_accepted_a``. The unanchored first turn is
    account-neutral and carries no owner pin, so the accepted replay used to
    exclude the owner and ask for a sticky reallocation -- and the hard row then
    failed every re-selection with ``hard_affinity_saturated`` until the connect
    budget ran out (``main`` reconnected the created-only replay to the owner).
    The replay must leave the owner eligible and go back to it on a fresh
    socket, still within the single lifecycle the client is reading."""
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[[*_accepted_output_free_prelude("resp_ws_bare_session_accepted_failed"), terminal]],
    )
    owner_recovered_upstream = _recovered_upstream("resp_ws_bare_session_owner_recovered")
    other_account_upstream = _recovered_upstream("resp_ws_bare_session_other_account")
    failover = _TwoAccountWebSocketFailover(first_upstream, other_account_upstream)
    failover.bind_bare_session_hard_owner(owner_recovered_upstream)
    failover.install(monkeypatch)

    events, disconnect = failover.run(app_instance, headers=failover.BARE_SESSION_HEADERS)

    created_id = _assert_ws_single_response_lifecycle_completed(events, disconnect)
    assert created_id == "resp_ws_bare_session_accepted_failed"
    failover.assert_re_sent_to_bare_session_hard_owner()
    assert len(first_upstream.sent_text) == 1
    assert len(owner_recovered_upstream.sent_text) == 1
    replayed_payload = json.loads(owner_recovered_upstream.sent_text[0])
    assert replayed_payload["input"] == json.loads(first_upstream.sent_text[0])["input"]
    assert other_account_upstream.sent_text == []
    if terminal.kind == "text":
        # The owner still takes the capacity penalty; only the exclusion is refused.
        assert (failover.FIRST_ACCOUNT_ID, "server_is_overloaded") in failover.stream_errors


@pytest.mark.parametrize("terminal", _BARE_SESSION_ACCEPTED_TERMINALS)
def test_backend_responses_websocket_re_sends_an_anchored_accepted_failure_in_a_bare_session_to_its_hard_owner(
    app_instance,
    monkeypatch,
    terminal,
):
    """Session-header twin of the anchored account-switch tests: the fresh body
    still replaces the proxy-injected anchored body and releases the anchor
    owner's body pin, but the bare session's raw row may be a hard owner, so the
    replay reconnects to that owner unexcluded instead of moving the
    continuation to the other account."""
    first_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _completed_first_turn_upstream_batch("resp_ws_bare_session_anchor_turn_1"),
            [*_accepted_output_free_prelude("resp_ws_bare_session_anchored_accepted_failed"), terminal],
        ],
    )
    owner_recovered_upstream = _recovered_upstream("resp_ws_bare_session_anchored_owner_recovered")
    other_account_upstream = _recovered_upstream("resp_ws_bare_session_anchored_other_account")
    failover = _TwoAccountWebSocketFailover(first_upstream, other_account_upstream)
    failover.bind_bare_session_hard_owner(owner_recovered_upstream)
    failover.install(monkeypatch)

    events, disconnect = failover.run_anchored_follow_up(app_instance, headers=failover.BARE_SESSION_HEADERS)

    created_id = _assert_ws_single_response_lifecycle_completed(events, disconnect)
    assert created_id == "resp_ws_bare_session_anchored_accepted_failed"
    assert [event["type"] for event in failover.turn_events[0]] == ["response.created", "response.completed"]
    failover.assert_re_sent_to_bare_session_hard_owner()
    assert len(first_upstream.sent_text) == 2
    anchored_payload = json.loads(first_upstream.sent_text[1])
    assert anchored_payload["previous_response_id"] == "resp_ws_bare_session_anchor_turn_1"
    assert anchored_payload["input"] == [failover.FOLLOW_UP_INPUT]
    assert len(owner_recovered_upstream.sent_text) == 1
    replayed_payload = json.loads(owner_recovered_upstream.sent_text[0])
    assert "previous_response_id" not in replayed_payload
    assert replayed_payload["input"] == [failover.HISTORICAL_INPUT, failover.FOLLOW_UP_INPUT]
    assert other_account_upstream.sent_text == []


async def _seed_subagent_ws_accounts(*account_ids: str) -> None:
    encryptor = TokenEncryptor()
    async with SessionLocal() as session:
        repo = AccountsRepository(session)
        for account_id in account_ids:
            await repo.upsert(
                Account(
                    id=account_id,
                    email=f"{account_id}@example.com",
                    plan_type="plus",
                    access_token_encrypted=encryptor.encrypt("access"),
                    refresh_token_encrypted=encryptor.encrypt("refresh"),
                    id_token_encrypted=encryptor.encrypt("id"),
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                    deactivation_reason=None,
                )
            )


async def _read_subagent_ws_marker(marker_key: str) -> str | None:
    async with SessionLocal() as session:
        return await StickySessionsRepository(session).get_account_id(
            marker_key,
            kind=StickySessionKind.CODEX_SESSION,
        )


@pytest.mark.parametrize(
    ("preference_mode", "expected_child_account", "expected_child_exclusions"),
    [
        pytest.param("parent_bound_only", "acct_ws_child_b", {"acct_ws_parent_a"}, id="parent-bound-excludes-parent"),
        pytest.param("off", "acct_ws_parent_a", set(), id="off-gate-skips-marker-and-exclusion"),
    ],
)
def test_backend_responses_websocket_reused_socket_records_parent_marker_and_excludes_for_child(
    app_instance,
    monkeypatch,
    preference_mode: str,
    expected_child_account: str,
    expected_child_exclusions: set[str],
):
    parent_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _ws_event(
                    {"type": "response.created", "response": {"id": "resp_ws_parent_1", "status": "in_progress"}}
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_parent_1",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    }
                ),
            ],
            [
                _ws_event(
                    {"type": "response.created", "response": {"id": "resp_ws_parent_2", "status": "in_progress"}}
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_parent_2",
                            "status": "completed",
                            "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
                        },
                    }
                ),
            ],
        ],
    )
    child_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _ws_event({"type": "response.created", "response": {"id": "resp_ws_child_1", "status": "in_progress"}}),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_child_1",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    }
                ),
            ]
        ],
    )
    selection_calls: list[dict[str, object]] = []
    open_calls: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings(subagent_account_preference=preference_mode)

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_select_account_with_budget(
        self,
        _deadline: float,
        *,
        exclude_account_ids=None,
        preferred_account_id=None,
        **kwargs,
    ):
        del self, kwargs
        excluded = set(exclude_account_ids or ())
        selection_calls.append({"excluded": excluded, "preferred": preferred_account_id})
        if preferred_account_id is not None:
            selected_id = preferred_account_id
        elif "acct_ws_parent_a" not in excluded:
            selected_id = "acct_ws_parent_a"
        else:
            selected_id = "acct_ws_child_b"
        return proxy_module.AccountSelection(
            account=cast(Any, SimpleNamespace(id=selected_id, security_work_authorized=False)),
            error_message=None,
        )

    async def fake_open_connect(self, selected_account, headers, **kwargs):
        del self, headers, kwargs
        open_calls.append(selected_account.id)
        upstream = (
            parent_upstream if selected_account.id == "acct_ws_parent_a" and len(open_calls) == 1 else child_upstream
        )
        return selected_account, upstream

    async def fake_previous_response_owner(
        self,
        *,
        previous_response_id,
        api_key,
        session_id=None,
        surface,
        request_state=None,
        **kwargs,
    ):
        del self, api_key, session_id, surface, request_state, kwargs
        if previous_response_id == "resp_ws_parent_1":
            return "acct_ws_parent_a"
        return None

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(subagent_preference_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_try_open_websocket_connect_attempt", fake_open_connect)
    monkeypatch.setattr(
        proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", fake_previous_response_owner
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    parent_headers = {
        "session-id": "proc-ws-reused",
        "thread-id": "parent-ws-thread",
    }
    child_headers = {
        "session-id": "proc-ws-reused",
        "thread-id": "child-ws-thread",
        "x-openai-subagent": "collab_spawn",
        "x-codex-parent-thread-id": "parent-ws-thread",
    }
    parent_key = _codex_backend_identity(parent_headers).thread_selection_key
    assert parent_key is not None
    marker_key = _response_bound_thread_marker_key(parent_key)
    asyncio.run(_seed_subagent_ws_accounts("acct_ws_parent_a", "acct_ws_child_b"))

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        with client.websocket_connect(
            "ws://localhost/backend-api/codex/responses", headers=parent_headers
        ) as ws_parent:
            turn_1 = _websocket_response_create("parent turn 1")
            turn_1["model"] = "gpt-5.6-sol"
            ws_parent.send_text(json.dumps(turn_1))
            assert json.loads(ws_parent.receive_text())["type"] == "response.created"
            assert json.loads(ws_parent.receive_text())["type"] == "response.completed"

            # Unanchored turn 1 must not write a response-bound marker.
            assert asyncio.run(_read_subagent_ws_marker(marker_key)) is None

            turn_2 = _websocket_response_create("parent turn 2")
            turn_2.update({"model": "gpt-5.6-sol", "previous_response_id": "resp_ws_parent_1"})
            ws_parent.send_text(json.dumps(turn_2))
            assert json.loads(ws_parent.receive_text())["type"] == "response.created"
            assert json.loads(ws_parent.receive_text())["type"] == "response.completed"

        # Socket reuse means upstream was only opened once for both parent turns.
        assert open_calls == ["acct_ws_parent_a"]
        expected_marker = "acct_ws_parent_a" if preference_mode == "parent_bound_only" else None
        assert asyncio.run(_read_subagent_ws_marker(marker_key)) == expected_marker

        with client.websocket_connect("ws://localhost/backend-api/codex/responses", headers=child_headers) as ws_child:
            child_turn = _websocket_response_create("child turn 1")
            child_turn["model"] = "gpt-5.6-sol"
            ws_child.send_text(json.dumps(child_turn))
            assert json.loads(ws_child.receive_text())["type"] == "response.created"
            assert json.loads(ws_child.receive_text())["type"] == "response.completed"

    assert open_calls == ["acct_ws_parent_a", expected_child_account]
    assert selection_calls[-1]["excluded"] == expected_child_exclusions


def test_backend_responses_websocket_reused_socket_hard_owner_conflict_records_no_marker(
    app_instance,
    monkeypatch,
):
    parent_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _ws_event(
                    {"type": "response.created", "response": {"id": "resp_ws_parent_1", "status": "in_progress"}}
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_parent_1",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    }
                ),
            ]
        ],
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings(subagent_account_preference="parent_bound_only")

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_select_account_with_budget(self, _deadline: float, **kwargs):
        del self, kwargs
        return proxy_module.AccountSelection(
            account=cast(Any, SimpleNamespace(id="acct_ws_parent_a", security_work_authorized=False)),
            error_message=None,
        )

    async def fake_open_connect(self, selected_account, headers, **kwargs):
        del self, headers, kwargs
        return selected_account, parent_upstream

    async def fake_previous_response_owner(
        self,
        *,
        previous_response_id,
        api_key,
        session_id=None,
        surface,
        request_state=None,
        **kwargs,
    ):
        del self, api_key, session_id, surface, request_state, kwargs
        return "acct_ws_parent_a" if previous_response_id == "resp_ws_parent_1" else None

    file_owners = deque([None, "acct_ws_conflict_b"])

    async def fake_resolve_file_account(self, payload, headers):
        del self, payload, headers
        return file_owners.popleft()

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(subagent_preference_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_try_open_websocket_connect_attempt", fake_open_connect)
    monkeypatch.setattr(
        proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", fake_previous_response_owner
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_file_account_for_responses", fake_resolve_file_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    parent_headers = {
        "session-id": "proc-ws-conflict",
        "thread-id": "parent-ws-conflict-thread",
    }
    parent_key = _codex_backend_identity(parent_headers).thread_selection_key
    assert parent_key is not None
    marker_key = _response_bound_thread_marker_key(parent_key)
    asyncio.run(_seed_subagent_ws_accounts("acct_ws_parent_a"))

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        with client.websocket_connect(
            "ws://localhost/backend-api/codex/responses", headers=parent_headers
        ) as ws_parent:
            turn_1 = _websocket_response_create("parent turn 1")
            turn_1["model"] = "gpt-5.6-sol"
            ws_parent.send_text(json.dumps(turn_1))
            assert json.loads(ws_parent.receive_text())["type"] == "response.created"
            assert json.loads(ws_parent.receive_text())["type"] == "response.completed"

            turn_2 = _websocket_response_create("parent turn 2 conflicting")
            turn_2.update({"model": "gpt-5.6-sol", "previous_response_id": "resp_ws_parent_1"})
            ws_parent.send_text(json.dumps(turn_2))
            terminal = json.loads(ws_parent.receive_text())
            assert terminal["type"] == "response.failed"

    assert len(parent_upstream.sent_text) == 1
    assert asyncio.run(_read_subagent_ws_marker(marker_key)) is None


def test_backend_responses_websocket_reused_socket_reconnects_unsent_turn_when_upstream_retires_during_marker_write(
    app_instance,
    monkeypatch,
):
    class _RetiringOnClosedSendUpstream(_SequencedUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            if self.closed:
                raise UpstreamWebSocketTransportError("send on retired upstream", error_code="upstream_unavailable")
            await super().send_text(text)

    parent_upstream_1 = _RetiringOnClosedSendUpstream(
        [],
        deferred_message_batches=[
            [
                _ws_event(
                    {"type": "response.created", "response": {"id": "resp_ws_parent_1", "status": "in_progress"}}
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_parent_1",
                            "status": "completed",
                            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
                        },
                    }
                ),
            ]
        ],
    )
    parent_upstream_2 = _RetiringOnClosedSendUpstream(
        [],
        deferred_message_batches=[
            [
                _ws_event(
                    {"type": "response.created", "response": {"id": "resp_ws_parent_2", "status": "in_progress"}}
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_ws_parent_2",
                            "status": "completed",
                            "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
                        },
                    }
                ),
            ]
        ],
    )
    upstreams = deque([parent_upstream_1, parent_upstream_2])
    open_calls: list[str] = []
    marker_writes = 0

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings(subagent_account_preference="parent_bound_only")

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_select_account_with_budget(
        self,
        _deadline: float,
        *,
        preferred_account_id=None,
        **kwargs,
    ):
        del self, kwargs
        return proxy_module.AccountSelection(
            account=cast(
                Any,
                SimpleNamespace(id=preferred_account_id or "acct_ws_parent_a", security_work_authorized=False),
            ),
            error_message=None,
        )

    async def fake_open_connect(self, selected_account, headers, **kwargs):
        del self, headers, kwargs
        open_calls.append(selected_account.id)
        return selected_account, upstreams.popleft()

    async def fake_previous_response_owner(
        self,
        *,
        previous_response_id,
        api_key,
        session_id=None,
        surface,
        request_state=None,
        **kwargs,
    ):
        del self, api_key, session_id, surface, request_state, kwargs
        return "acct_ws_parent_a" if previous_response_id == "resp_ws_parent_1" else None

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    original_record_marker = websocket_mixin_module.record_response_bound_thread_marker

    async def retiring_record_marker(*args, **kwargs):
        nonlocal marker_writes
        marker_writes += 1
        result = await original_record_marker(*args, **kwargs)
        if marker_writes == 1:
            parent_upstream_1._messages.put_nowait(_FakeUpstreamMessage("close", close_code=1000))
            for _ in range(100):
                if parent_upstream_1.closed:
                    break
                await asyncio.sleep(0.005)
            assert parent_upstream_1.closed
        return result

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(subagent_preference_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(websocket_mixin_module, "record_response_bound_thread_marker", retiring_record_marker)
    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_try_open_websocket_connect_attempt", fake_open_connect)
    monkeypatch.setattr(
        proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", fake_previous_response_owner
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    parent_headers = {
        "session-id": "proc-ws-retire-during-marker",
        "thread-id": "parent-ws-retire-during-marker",
    }
    parent_key = _codex_backend_identity(parent_headers).thread_selection_key
    assert parent_key is not None
    marker_key = _response_bound_thread_marker_key(parent_key)
    asyncio.run(_seed_subagent_ws_accounts("acct_ws_parent_a"))

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        with client.websocket_connect(
            "ws://localhost/backend-api/codex/responses", headers=parent_headers
        ) as ws_parent:
            turn_1 = _websocket_response_create("parent turn 1")
            turn_1["model"] = "gpt-5.6-sol"
            ws_parent.send_text(json.dumps(turn_1))
            assert json.loads(ws_parent.receive_text())["type"] == "response.created"
            assert json.loads(ws_parent.receive_text())["type"] == "response.completed"

            turn_2 = _websocket_response_create("parent turn 2")
            turn_2.update({"model": "gpt-5.6-sol", "previous_response_id": "resp_ws_parent_1"})
            ws_parent.send_text(json.dumps(turn_2))
            created = json.loads(ws_parent.receive_text())
            completed = json.loads(ws_parent.receive_text())
            assert created["type"] == "response.created"
            assert created["response"]["id"] == "resp_ws_parent_2"
            assert completed["type"] == "response.completed"
            assert completed["response"]["id"] == "resp_ws_parent_2"

    assert marker_writes == 1
    assert open_calls == ["acct_ws_parent_a", "acct_ws_parent_a"]
    assert len(parent_upstream_1.sent_text) == 1
    assert len(parent_upstream_2.sent_text) == 1
    assert asyncio.run(_read_subagent_ws_marker(marker_key)) == "acct_ws_parent_a"


@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
def test_pool_share_websocket_denies_empty_pool_before_forwarding(app_instance, path):
    async def create_key() -> str:
        async with SessionLocal() as session:
            key = await ApiKeysService(ApiKeysRepository(session)).create_key(
                ApiKeyCreateData(
                    name="empty pool",
                    allowed_models=None,
                    limits=[
                        LimitRuleInput(
                            limit_type="total_tokens",
                            limit_window="5h",
                            max_value=1000,
                            pool_share=PoolShare(percent=50, capacity_by_plan={"plus": 1000}),
                        ),
                    ],
                )
            )
            return key.key

    with TestClient(app_instance, client=("127.0.0.1", 50000)) as client:
        assert client.portal is not None
        headers = {"Authorization": f"Bearer {client.portal.call(create_key)}"}
        with client.websocket_connect(f"ws://localhost{path}", headers=headers) as websocket:
            websocket.send_json(_websocket_response_create("empty pool"))
            event = websocket.receive_json()
            assert event["error"]["code"] == "rate_limit_exceeded"


def test_backend_responses_websocket_skips_token_expired_reauth_account_with_future_exp(
    app_instance,
    monkeypatch,
):
    future_exp = int(time.time()) + 7 * 24 * 3600
    payload = base64.urlsafe_b64encode(json.dumps({"exp": future_exp}, separators=(",", ":")).encode()).rstrip(b"=")
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=")
    future_jwt = f"{header.decode()}.{payload.decode()}."

    async def _seed_ws_reauth_accounts(*, blocked_reason: str | None, include_healthy: bool) -> None:
        encryptor = TokenEncryptor()
        async with SessionLocal() as session:
            repo = AccountsRepository(session)
            await repo.upsert(
                Account(
                    id="acct_ws_reauth_expired",
                    chatgpt_account_id="acct_ws_reauth_expired",
                    email="ws-reauth-expired@example.com",
                    plan_type="pro",
                    access_token_encrypted=encryptor.encrypt(future_jwt),
                    refresh_token_encrypted=encryptor.encrypt("refresh-expired"),
                    id_token_encrypted=encryptor.encrypt("id-expired"),
                    last_refresh=utcnow(),
                    status=AccountStatus.REAUTH_REQUIRED,
                    deactivation_reason=blocked_reason,
                )
            )
            if include_healthy:
                await repo.upsert(
                    Account(
                        id="acct_ws_reauth_healthy",
                        chatgpt_account_id="acct_ws_reauth_healthy",
                        email="ws-reauth-healthy@example.com",
                        plan_type="pro",
                        access_token_encrypted=encryptor.encrypt(future_jwt),
                        refresh_token_encrypted=encryptor.encrypt("refresh-healthy"),
                        id_token_encrypted=encryptor.encrypt("id-healthy"),
                        last_refresh=utcnow(),
                        status=AccountStatus.ACTIVE,
                        deactivation_reason=None,
                    )
                )

    opened_accounts: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_open_upstream(self, account, headers, *, timeout_seconds, request_state=None):
        del self, headers, timeout_seconds, request_state
        opened_accounts.append(account.id)
        return _SequencedUpstreamWebSocket(
            [],
            deferred_message_batches=[
                [
                    _FakeUpstreamMessage(
                        "text",
                        text=json.dumps(
                            {
                                "type": "response.created",
                                "response": {"id": f"resp_ws_{account.id}", "status": "in_progress"},
                            },
                            separators=(",", ":"),
                        ),
                    ),
                    _FakeUpstreamMessage(
                        "text",
                        text=json.dumps(
                            {
                                "type": "response.completed",
                                "response": {
                                    "id": f"resp_ws_{account.id}",
                                    "status": "completed",
                                    "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
                                },
                            },
                            separators=(",", ":"),
                        ),
                    ),
                ]
            ],
        )

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_open_upstream_websocket_with_budget", fake_open_upstream)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    asyncio.run(
        _seed_ws_reauth_accounts(
            blocked_reason="Authentication token expired - re-login required",
            include_healthy=True,
        )
    )

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                    }
                )
            )
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["type"] == "response.created"
    assert completed["type"] == "response.completed"
    assert completed["response"]["id"] == "resp_ws_acct_ws_reauth_healthy"
    assert opened_accounts == ["acct_ws_reauth_healthy"]

    # Negative control: refresh-token-only warning with future JWT exp remains routable.
    opened_accounts.clear()

    async def _switch_to_refresh_only_and_drop_healthy() -> None:
        async with SessionLocal() as session:
            reauth_account = await session.get(Account, "acct_ws_reauth_expired")
            assert reauth_account is not None
            reauth_account.deactivation_reason = "Refresh token expired - re-login required"
            healthy = await session.get(Account, "acct_ws_reauth_healthy")
            if healthy is not None:
                await session.delete(healthy)
            await session.commit()

    asyncio.run(_switch_to_refresh_only_and_drop_healthy())

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello again",
                        "stream": True,
                    }
                )
            )
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["type"] == "response.created"
    assert completed["type"] == "response.completed"
    assert completed["response"]["id"] == "resp_ws_acct_ws_reauth_expired"
    assert opened_accounts == ["acct_ws_reauth_expired"]


@pytest.mark.parametrize("rotate_credentials", [False, True])
def test_backend_responses_websocket_effective_code_upgrades_stale_snapshot_only_for_matching_generation(
    app_instance,
    monkeypatch,
    rotate_credentials: bool,
):
    from app.core.auth.refresh import RefreshError
    from app.db.models import StickySession, StickySessionKind

    encryptor = TokenEncryptor()
    rt_v1 = encryptor.encrypt("ws-stale-rt-v1")
    at_v1 = encryptor.encrypt("ws-stale-at-v1")
    stale_id = f"acct_ws_stale_{'neg' if rotate_credentials else 'pos'}"
    healthy_id = f"acct_ws_stale_healthy_{'neg' if rotate_credentials else 'pos'}"

    async def _seed() -> None:
        async with SessionLocal() as session:
            repo = AccountsRepository(session)
            await repo.upsert(
                Account(
                    id=stale_id,
                    chatgpt_account_id=stale_id,
                    email=f"{stale_id}@example.com",
                    plan_type="pro",
                    access_token_encrypted=at_v1,
                    refresh_token_encrypted=rt_v1,
                    id_token_encrypted=encryptor.encrypt("ws-stale-id"),
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                    deactivation_reason=None,
                )
            )
            await repo.upsert(
                Account(
                    id=healthy_id,
                    chatgpt_account_id=healthy_id,
                    email=f"{healthy_id}@example.com",
                    plan_type="pro",
                    access_token_encrypted=encryptor.encrypt("ws-healthy-at"),
                    refresh_token_encrypted=encryptor.encrypt("ws-healthy-rt"),
                    id_token_encrypted=encryptor.encrypt("ws-healthy-id"),
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                    deactivation_reason=None,
                )
            )
            session.add(
                StickySession(
                    key="ws-stale-pcache",
                    kind=StickySessionKind.PROMPT_CACHE,
                    account_id=stale_id,
                )
            )
            await session.commit()

    asyncio.run(_seed())
    opened_accounts: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_ensure_fresh(self, account, *, force: bool = False, timeout_seconds=None, **_kwargs):
        del self, timeout_seconds
        if account.id == stale_id and force:
            async with SessionLocal() as session:
                row = await session.get(Account, stale_id)
                assert row is not None
                if rotate_credentials:
                    row.status = AccountStatus.ACTIVE
                    row.deactivation_reason = None
                    row.refresh_token_encrypted = encryptor.encrypt("ws-stale-rt-v2")
                    row.access_token_encrypted = encryptor.encrypt("ws-stale-at-v2")
                else:
                    row.status = AccountStatus.REAUTH_REQUIRED
                    row.deactivation_reason = "Refresh token invalidated - re-login required"
                await session.commit()
            raise RefreshError("refresh_token_invalidated", "Refresh token was revoked", True)
        return account

    async def fake_open_upstream(self, account, headers, *, timeout_seconds, request_state=None):
        del self, headers, timeout_seconds, request_state
        opened_accounts.append(account.id)
        if account.id == stale_id:
            raise proxy_module.ProxyResponseError(
                401,
                {
                    "error": {
                        "code": "token_expired",
                        "type": "authentication_error",
                        "message": "Provided authentication token is expired.",
                    }
                },
            )
        return _SequencedUpstreamWebSocket(
            [],
            deferred_message_batches=[
                [
                    _FakeUpstreamMessage(
                        "text",
                        text=json.dumps(
                            {
                                "type": "response.created",
                                "response": {"id": f"resp_{account.id}", "status": "in_progress"},
                            },
                            separators=(",", ":"),
                        ),
                    ),
                    _FakeUpstreamMessage(
                        "text",
                        text=json.dumps(
                            {
                                "type": "response.completed",
                                "response": {
                                    "id": f"resp_{account.id}",
                                    "status": "completed",
                                    "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
                                },
                            },
                            separators=(",", ":"),
                        ),
                    ),
                ]
            ],
        )

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(proxy_module.ProxyService, "_open_upstream_websocket_with_budget", fake_open_upstream)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                        "prompt_cache_key": "ws-stale-pcache",
                    }
                )
            )
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["type"] == "response.created"
    assert completed["type"] == "response.completed"
    assert completed["response"]["id"] == f"resp_{healthy_id}"
    assert opened_accounts == [stale_id, healthy_id]

    async def _read_final_row() -> Account:
        async with SessionLocal() as session:
            row = await session.get(Account, stale_id)
            assert row is not None
            return row

    final_row = asyncio.run(_read_final_row())
    if rotate_credentials:
        assert final_row.status == AccountStatus.ACTIVE
        assert final_row.deactivation_reason is None
    else:
        assert final_row.status == AccountStatus.REAUTH_REQUIRED
        assert final_row.deactivation_reason == "Authentication token expired - re-login required"


def test_backend_responses_websocket_post_401_permanent_refresh_failure_pinned_fails_closed(
    app_instance,
    monkeypatch,
):
    """Hard-pinned requests (previous_response_id owner) stay fail-closed on post-401 permanent refresh failure."""
    encryptor = TokenEncryptor()
    owner_id = "acct_ws_pinned_perm_owner"
    healthy_id = "acct_ws_pinned_perm_healthy"
    previous_response_id = "resp_ws_pinned_perm_prev"

    async def _seed() -> None:
        async with SessionLocal() as session:
            repo = AccountsRepository(session)
            await repo.upsert(
                Account(
                    id=owner_id,
                    chatgpt_account_id=owner_id,
                    email=f"{owner_id}@example.com",
                    plan_type="pro",
                    access_token_encrypted=encryptor.encrypt("ws-pinned-at-v1"),
                    refresh_token_encrypted=encryptor.encrypt("ws-pinned-rt-v1"),
                    id_token_encrypted=encryptor.encrypt("ws-pinned-id"),
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                    deactivation_reason=None,
                )
            )
            await repo.upsert(
                Account(
                    id=healthy_id,
                    chatgpt_account_id=healthy_id,
                    email=f"{healthy_id}@example.com",
                    plan_type="pro",
                    access_token_encrypted=encryptor.encrypt("ws-pinned-healthy-at"),
                    refresh_token_encrypted=encryptor.encrypt("ws-pinned-healthy-rt"),
                    id_token_encrypted=encryptor.encrypt("ws-pinned-healthy-id"),
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                    deactivation_reason=None,
                )
            )
            session.add(
                RequestLog(
                    account_id=owner_id,
                    request_id=previous_response_id,
                    model="gpt-5.4",
                    status="success",
                )
            )
            await session.commit()

    asyncio.run(_seed())
    opened_accounts: list[str] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_ensure_fresh(self, account, *, force: bool = False, timeout_seconds=None, **_kwargs):
        del self, timeout_seconds
        if account.id == owner_id and force:
            raise RefreshError("refresh_token_invalidated", "Refresh token was revoked", True)
        return account

    async def fake_open_upstream(self, account, headers, *, timeout_seconds, request_state=None):
        del self, headers, timeout_seconds, request_state
        opened_accounts.append(account.id)
        if account.id == owner_id:
            raise proxy_module.ProxyResponseError(
                401,
                {
                    "error": {
                        "code": "token_expired",
                        "type": "authentication_error",
                        "message": "Provided authentication token is expired.",
                    }
                },
            )
        raise AssertionError("hard-pinned request must never open another account")

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(proxy_module.ProxyService, "_open_upstream_websocket_with_budget", fake_open_upstream)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "previous_response_id": previous_response_id,
                        "input": "continue",
                        "stream": True,
                    }
                )
            )
            failure_frame = json.loads(websocket.receive_text())

    assert failure_frame["type"] == "error"
    assert failure_frame["status"] == 401
    assert failure_frame["error"]["code"] == "invalid_api_key"
    assert opened_accounts == [owner_id]

    async def _read_owner_row() -> Account:
        async with SessionLocal() as session:
            row = await session.get(Account, owner_id)
            assert row is not None
            return row

    owner_row = asyncio.run(_read_owner_row())
    assert owner_row.status == AccountStatus.REAUTH_REQUIRED
    assert owner_row.deactivation_reason == "Authentication token expired - re-login required"


def test_backend_responses_websocket_precreated_auth_replay_permanent_refresh_failover_releases_create_lease(
    app_instance,
    monkeypatch,
):
    """Pre-created auth replay that fails permanent refresh releases A's create lease before acquiring B's."""
    from app.core.auth.refresh import RefreshError
    from app.db.models import StickySession, StickySessionKind

    encryptor = TokenEncryptor()
    stale_id = "acct_ws_auth_replay_perm_a"
    healthy_id = "acct_ws_auth_replay_perm_b"

    async def _seed() -> None:
        async with SessionLocal() as session:
            repo = AccountsRepository(session)
            await repo.upsert(
                Account(
                    id=stale_id,
                    chatgpt_account_id=stale_id,
                    email=f"{stale_id}@example.com",
                    plan_type="pro",
                    access_token_encrypted=encryptor.encrypt("ws-auth-replay-at-a"),
                    refresh_token_encrypted=encryptor.encrypt("ws-auth-replay-rt-a"),
                    id_token_encrypted=encryptor.encrypt("ws-auth-replay-id-a"),
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                    deactivation_reason=None,
                )
            )
            await repo.upsert(
                Account(
                    id=healthy_id,
                    chatgpt_account_id=healthy_id,
                    email=f"{healthy_id}@example.com",
                    plan_type="pro",
                    access_token_encrypted=encryptor.encrypt("ws-auth-replay-at-b"),
                    refresh_token_encrypted=encryptor.encrypt("ws-auth-replay-rt-b"),
                    id_token_encrypted=encryptor.encrypt("ws-auth-replay-id-b"),
                    last_refresh=utcnow(),
                    status=AccountStatus.ACTIVE,
                    deactivation_reason=None,
                )
            )
            session.add(
                StickySession(
                    key="ws-auth-replay-perm-lease",
                    kind=StickySessionKind.PROMPT_CACHE,
                    account_id=stale_id,
                )
            )
            await session.commit()

    asyncio.run(_seed())
    opened_accounts: list[str] = []
    lease_events: list[tuple[str, str, str]] = []
    stale_create_pressure_on_retry_select: list[tuple[int, int, float]] = []
    stale_create_pressure_when_healthy_acquired: list[tuple[int, int, float]] = []

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_ensure_fresh(self, account, *, force: bool = False, timeout_seconds=None, **_kwargs):
        del self, timeout_seconds
        if account.id == stale_id and force:
            async with SessionLocal() as session:
                row = await session.get(Account, stale_id)
                assert row is not None
                row.status = AccountStatus.REAUTH_REQUIRED
                row.deactivation_reason = "Refresh token invalidated - re-login required"
                await session.commit()
            raise RefreshError("refresh_token_invalidated", "Refresh token was revoked", True)
        return account

    async def fake_open_upstream(self, account, headers, *, timeout_seconds, request_state=None):
        del self, headers, timeout_seconds, request_state
        opened_accounts.append(account.id)
        if account.id == stale_id:
            return _SequencedUpstreamWebSocket(
                [],
                deferred_message_batches=[
                    [
                        _FakeUpstreamMessage(
                            "text",
                            text=json.dumps(
                                {
                                    "type": "error",
                                    "status": 401,
                                    "error": {
                                        "type": "authentication_error",
                                        "code": "invalid_api_key",
                                        "message": "token invalidated",
                                    },
                                },
                                separators=(",", ":"),
                            ),
                        )
                    ]
                ],
            )
        return _SequencedUpstreamWebSocket(
            [],
            deferred_message_batches=[
                [
                    _FakeUpstreamMessage(
                        "text",
                        text=json.dumps(
                            {
                                "type": "response.created",
                                "response": {"id": f"resp_{account.id}", "status": "in_progress"},
                            },
                            separators=(",", ":"),
                        ),
                    ),
                    _FakeUpstreamMessage(
                        "text",
                        text=json.dumps(
                            {
                                "type": "response.completed",
                                "response": {
                                    "id": f"resp_{account.id}",
                                    "status": "completed",
                                    "usage": {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
                                },
                            },
                            separators=(",", ":"),
                        ),
                    ),
                ]
            ],
        )

    original_select = proxy_module.ProxyService._select_websocket_connect_account
    original_acquire = proxy_module.ProxyService._acquire_account_response_create_lease_or_overload
    original_release = proxy_module.LoadBalancer.release_account_lease

    async def spy_select_connect_account(self, deadline, *, exclude_account_ids, **kwargs):
        if stale_id in exclude_account_ids:
            stale_create_pressure_on_retry_select.append(await self._load_balancer.account_pressure_snapshot(stale_id))
        return await original_select(
            self,
            deadline,
            exclude_account_ids=exclude_account_ids,
            **kwargs,
        )

    async def spy_acquire_create_lease(self, *, account_id, request_id, surface, concurrency_caps, **kwargs):
        lease = await original_acquire(
            self,
            account_id=account_id,
            request_id=request_id,
            surface=surface,
            concurrency_caps=concurrency_caps,
            **kwargs,
        )
        lease_events.append(("acquire", lease.kind, lease.account_id))
        if account_id == healthy_id:
            stale_create_pressure_when_healthy_acquired.append(
                await self._load_balancer.account_pressure_snapshot(stale_id)
            )
        return lease

    async def spy_release_lease(self, lease):
        if lease is not None:
            lease_events.append(("release", lease.kind, lease.account_id))
        await original_release(self, lease)

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_select_websocket_connect_account",
        spy_select_connect_account,
    )
    monkeypatch.setattr(proxy_module.ProxyService, "_open_upstream_websocket_with_budget", fake_open_upstream)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_acquire_account_response_create_lease_or_overload",
        spy_acquire_create_lease,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "release_account_lease", spy_release_lease)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    with TestClient(app_instance) as client:
        with client.websocket_connect("/backend-api/codex/responses") as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "input": "hello",
                        "stream": True,
                        "prompt_cache_key": "ws-auth-replay-perm-lease",
                    }
                )
            )
            created = json.loads(websocket.receive_text())
            completed = json.loads(websocket.receive_text())

    assert created["type"] == "response.created"
    assert completed["type"] == "response.completed"
    assert completed["response"]["id"] == f"resp_{healthy_id}"
    assert opened_accounts == [stale_id, healthy_id]
    assert stale_create_pressure_on_retry_select == [(0, 0, 0.0)]
    assert stale_create_pressure_when_healthy_acquired == [(0, 0, 0.0)]
    create_events = [(action, acct) for action, kind, acct in lease_events if kind == "response_create"]
    assert create_events == [
        ("acquire", stale_id),
        ("release", stale_id),
        ("acquire", healthy_id),
        ("release", healthy_id),
    ]


def test_backend_responses_websocket_preserves_developer_messages_after_prewarm_and_tool_outputs(
    app_instance,
    monkeypatch,
):
    """Regression for #2563: prewarm + chained turn with developer messages + tool output turn."""

    def _ws_event(payload: dict[str, object]) -> _FakeUpstreamMessage:
        return _FakeUpstreamMessage("text", text=json.dumps(payload, separators=(",", ":")))

    fake_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _ws_event(
                    {"type": "response.created", "response": {"id": "resp_prewarm_2563", "status": "in_progress"}}
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_prewarm_2563",
                            "status": "completed",
                            "usage": {"input_tokens": 10, "output_tokens": 0, "total_tokens": 10},
                        },
                    }
                ),
            ],
            [
                _ws_event({"type": "response.created", "response": {"id": "resp_turn1_2563", "status": "in_progress"}}),
                _ws_event(
                    {
                        "type": "response.output_item.done",
                        "item": {
                            "type": "function_call",
                            "call_id": "call_2563",
                            "name": "exec",
                            "arguments": '{"cmd":"pwd"}',
                        },
                    }
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_turn1_2563",
                            "status": "completed",
                            "usage": {"input_tokens": 50, "output_tokens": 5, "total_tokens": 55},
                        },
                    }
                ),
            ],
            [
                _ws_event({"type": "response.created", "response": {"id": "resp_turn2_2563", "status": "in_progress"}}),
                _ws_event(
                    {
                        "type": "response.output_item.done",
                        "item": {
                            "type": "message",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": "OK"}],
                        },
                    }
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_turn2_2563",
                            "status": "completed",
                            "usage": {"input_tokens": 60, "output_tokens": 2, "total_tokens": 62},
                        },
                    }
                ),
            ],
        ],
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_2563"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    marker = "ws_request_header_x_openai_internal_codex_responses_lite"
    additional_tools = {
        "type": "additional_tools",
        "role": "developer",
        "tools": [{"type": "custom", "name": "exec"}],
    }
    base_developer = {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": "Base sandbox instructions"}],
    }
    agents_developer = {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": "AGENTS.md: obey project rules"}],
    }
    skills_developer = {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": "Available skills: test-runner"}],
    }
    user_message = {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Run pwd"}]}
    tool_output = {"type": "function_call_output", "call_id": "call_2563", "output": "/workspace"}

    frames = [
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "generate": False,
            "instructions": "",
            "input": [additional_tools, base_developer],
            "client_metadata": {marker: "true"},
            "stream": True,
        },
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "instructions": "",
            "previous_response_id": "resp_prewarm_2563",
            "input": [agents_developer, skills_developer, user_message],
            "client_metadata": {marker: "true"},
            "stream": True,
        },
        {
            "type": "response.create",
            "model": "gpt-5.6-sol",
            "instructions": "",
            "previous_response_id": "resp_turn1_2563",
            "input": [tool_output],
            "client_metadata": {marker: "true"},
            "stream": True,
        },
    ]

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "chatgpt-account-id": "external-account",
                "session_id": "thread-ws-2563-prewarm-chain",
                "openai-beta": "responses_websockets=2026-02-06",
            },
        ) as websocket:
            websocket.send_text(json.dumps(frames[0]))
            prewarm_events = [json.loads(websocket.receive_text()) for _ in range(2)]
            assert [e["type"] for e in prewarm_events] == ["response.created", "response.completed"]

            websocket.send_text(json.dumps(frames[1]))
            turn1_events = [json.loads(websocket.receive_text()) for _ in range(3)]
            assert [e["type"] for e in turn1_events] == [
                "response.created",
                "response.output_item.done",
                "response.completed",
            ]

            websocket.send_text(json.dumps(frames[2]))
            turn2_events = [json.loads(websocket.receive_text()) for _ in range(3)]
            assert [e["type"] for e in turn2_events] == [
                "response.created",
                "response.output_item.done",
                "response.completed",
            ]

    sent_payloads = [json.loads(text) for text in fake_upstream.sent_text]
    assert len(sent_payloads) == 3

    assert sent_payloads[0]["instructions"] == ""
    assert sent_payloads[0]["input"] == [additional_tools, base_developer]
    assert sent_payloads[0]["generate"] is False

    # Turn 1 has no additional_tools item; both developer messages MUST stay in
    # input rather than being hoisted into per-request instructions.
    assert sent_payloads[1]["previous_response_id"] == "resp_prewarm_2563"
    assert sent_payloads[1]["instructions"] == ""
    assert sent_payloads[1]["input"] == [agents_developer, skills_developer, user_message]

    assert sent_payloads[2]["previous_response_id"] == "resp_turn1_2563"
    assert sent_payloads[2]["instructions"] == ""
    assert sent_payloads[2]["input"] == [tool_output]


def test_backend_responses_websocket_preserves_developer_messages_in_non_lite_prewarm_chain(
    app_instance,
    monkeypatch,
):
    """Regression for #2563: non-Lite prewarm without additional_tools keeps developer message in input."""

    def _ws_event(payload: dict[str, object]) -> _FakeUpstreamMessage:
        return _FakeUpstreamMessage("text", text=json.dumps(payload, separators=(",", ":")))

    fake_upstream = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [
                _ws_event(
                    {"type": "response.created", "response": {"id": "resp_nonlite_prewarm", "status": "in_progress"}}
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_nonlite_prewarm",
                            "status": "completed",
                            "usage": {"input_tokens": 20, "output_tokens": 0, "total_tokens": 20},
                        },
                    }
                ),
            ],
            [
                _ws_event(
                    {"type": "response.created", "response": {"id": "resp_nonlite_turn1", "status": "in_progress"}}
                ),
                _ws_event(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_nonlite_turn1",
                            "status": "completed",
                            "usage": {"input_tokens": 25, "output_tokens": 2, "total_tokens": 27},
                        },
                    }
                ),
            ],
        ],
    )

    class _FakeSettingsCache:
        async def get(self):
            return _websocket_settings()

    async def allow_firewall(_websocket):
        return None

    async def allow_proxy_api_key(_authorization: str | None, *, request: object | None = None):
        return None

    async def fake_connect_proxy_websocket(
        self,
        headers,
        *,
        sticky_key,
        sticky_kind,
        reallocate_sticky,
        sticky_max_age_seconds,
        prefer_earlier_reset,
        prefer_earlier_reset_window,
        routing_strategy,
        model,
        request_state,
        api_key,
        client_send_lock,
        websocket,
    ):
        del (
            self,
            headers,
            sticky_key,
            sticky_kind,
            reallocate_sticky,
            sticky_max_age_seconds,
            prefer_earlier_reset,
            prefer_earlier_reset_window,
            routing_strategy,
            model,
            request_state,
            api_key,
            client_send_lock,
            websocket,
        )
        return SimpleNamespace(id="acct_ws_nonlite_2563"), fake_upstream

    async def fake_write_request_log(self, **kwargs):
        del self, kwargs

    monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
    monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", allow_proxy_api_key)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _FakeSettingsCache())
    monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", fake_connect_proxy_websocket)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)

    reference_developer = {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": "Reference line 17: key-17 is 34620."}],
    }
    question_user = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "What is the value of key-17?"}],
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(
            "/backend-api/codex/responses",
            headers={
                "Authorization": "Bearer external-token",
                "chatgpt-account-id": "external-account",
                "session_id": "thread-ws-2563-nonlite-chain",
                "openai-beta": "responses_websockets=2026-02-06",
            },
        ) as websocket:
            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "generate": False,
                        "instructions": "Answer using the reference data.",
                        "input": [reference_developer],
                        "stream": True,
                    }
                )
            )
            prewarm_events = [json.loads(websocket.receive_text()) for _ in range(2)]
            assert [e["type"] for e in prewarm_events] == ["response.created", "response.completed"]

            websocket.send_text(
                json.dumps(
                    {
                        "type": "response.create",
                        "model": "gpt-5.4",
                        "instructions": "Answer using the reference data.",
                        "previous_response_id": "resp_nonlite_prewarm",
                        "input": [question_user],
                        "stream": True,
                    }
                )
            )
            turn1_events = [json.loads(websocket.receive_text()) for _ in range(2)]
            assert [e["type"] for e in turn1_events] == ["response.created", "response.completed"]

    sent_payloads = [json.loads(text) for text in fake_upstream.sent_text]
    assert len(sent_payloads) == 2
    assert sent_payloads[0]["instructions"] == "Answer using the reference data."
    assert sent_payloads[0]["input"] == [reference_developer]
    assert sent_payloads[1]["previous_response_id"] == "resp_nonlite_prewarm"
    assert sent_payloads[1]["input"] == [question_user]
