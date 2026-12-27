from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import deque

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket

import app.modules.proxy.api as proxy_api_module
import app.modules.proxy.service as proxy_module
from app.db.models import Account, AccountStatus, ApiKeyUsageReservation
from app.db.session import SessionLocal
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import ApiKeyCreateData, ApiKeysService, LimitRuleInput
from app.modules.proxy._load_balancer.types import AccountLease
from app.modules.proxy.account_cache import clear_account_routing_unavailable
from tests.integration.test_proxy_websocket_responses import (
    _assert_ws_single_response_lifecycle_completed,
    _completed_first_turn_upstream_batch,
    _FakeUpstreamMessage,
    _receive_until_terminal,
    _SequencedUpstreamWebSocket,
    _websocket_settings,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(20)]

_PATH = "/backend-api/codex/responses"
_FIRST = {"role": "user", "content": [{"type": "input_text", "text": "Remember amber-moon-728."}]}
_DELTA = {"role": "user", "content": [{"type": "input_text", "text": "Repeat the code."}]}
_PARENT = "resp_retained_first"


def _create(items, *, parent=None):
    payload = {"type": "response.create", "model": "gpt-5.4", "input": items, "stream": True}
    if parent is not None:
        payload["previous_response_id"] = parent
    return payload


class _IdleSocketFixture:
    """Keep the API and database real while replacing the external transport."""

    def __init__(self, monkeypatch, upstreams, *, limited=False):
        self.upstreams = deque(upstreams)
        self.connects = []
        self.released_leases = []
        self.keys = {}
        self.account = None
        self.limited = limited
        fixture = self
        original_release = proxy_module.LoadBalancer.release_account_lease

        class SettingsCache:
            async def get(self):
                return _websocket_settings()

        async def allow_firewall(_websocket):
            return None

        async def authenticate(authorization, *, request=None):
            return fixture.keys[authorization]

        async def connect(service, headers, *, request_state, **kwargs):
            assert fixture.account is not None
            lease_id = f"retained-test-{len(fixture.connects)}"
            request_state.websocket_stream_lease = AccountLease(
                lease_id=lease_id,
                account_id=fixture.account.id,
                kind="stream",
                acquired_at=0.0,
                api_key_id=request_state.api_key.id,
            )
            fixture.connects.append(lease_id)
            return fixture.account, fixture.upstreams.popleft()

        async def release(load_balancer, lease):
            if lease is not None and lease.lease_id.startswith("retained-test-"):
                fixture.released_leases.append(lease.lease_id)
                return
            await original_release(load_balancer, lease)

        async def write_request_log(service, **kwargs):
            return None

        monkeypatch.setattr(proxy_api_module, "_websocket_firewall_denial_response", allow_firewall)
        monkeypatch.setattr(proxy_api_module, "validate_proxy_api_key_authorization", authenticate)
        monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: SettingsCache())
        monkeypatch.setattr(proxy_module.ProxyService, "_connect_proxy_websocket", connect)
        monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", write_request_log)
        monkeypatch.setattr(proxy_module.LoadBalancer, "release_account_lease", release)

    async def prepare(self):
        async with SessionLocal() as session:
            account = Account(
                id="retained_socket_owner",
                chatgpt_account_id="retained_socket_owner",
                email="retained-socket@example.com",
                plan_type="plus",
                access_token_encrypted=b"access",
                refresh_token_encrypted=b"refresh",
                id_token_encrypted=b"id",
                last_refresh=proxy_module.utcnow(),
                status=AccountStatus.ACTIVE,
            )
            session.add(account)
            await session.commit()
            await session.refresh(account)
            session.expunge(account)
            self.account = account
            clear_account_routing_unavailable(account.id)
        async with SessionLocal() as session:
            service = ApiKeysService(ApiKeysRepository(session))
            for name in ("first", "second"):
                key = await service.create_key(
                    ApiKeyCreateData(
                        name=f"retained-{name}",
                        allowed_models=None,
                        limits=(
                            [LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000)]
                            if self.limited
                            else []
                        ),
                    )
                )
                self.keys[f"Bearer {name}"] = await service.get_key_by_id(key.id)

    def headers(self, *, key="first", session="retained-session", conversation="retained-conversation"):
        return {"Authorization": f"Bearer {key}", "session_id": session, "thread-id": conversation}


def _complete(websocket, payload, expected):
    websocket.send_json(payload)
    events, disconnect = _receive_until_terminal(websocket)
    assert _assert_ws_single_response_lifecycle_completed(events, disconnect) == expected


def _first_upstream_send_event(upstream):
    sent = threading.Event()
    original_send_text = upstream.send_text

    async def send_text(text):
        await original_send_text(text)
        sent.set()

    upstream.send_text = send_text
    return sent


@pytest.mark.parametrize("close_early", [False, True], ids=["ordered", "B_waiting_when_A_closes"])
def test_clean_upstream_close_replays_before_queued_response_create(app_instance, monkeypatch, close_early):
    """A queued turn survives the clean-close replay boundary exactly once."""

    first = _SequencedUpstreamWebSocket([])
    second = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            _completed_first_turn_upstream_batch("resp_A"),
            _completed_first_turn_upstream_batch("resp_B"),
        ],
    )
    fixture = _IdleSocketFixture(monkeypatch, [first, second])
    first_send = _first_upstream_send_event(first)
    original_admit = proxy_module.ProxyService._acquire_request_state_response_create_admission
    waiting = threading.Event()
    gate_states: list[bool] = []

    async def admit(service, state, **kwargs):
        gate_states.append(kwargs["response_create_gate"].locked())
        if len(gate_states) == 2:
            waiting.set()
        return await original_admit(service, state, **kwargs)

    monkeypatch.setattr(proxy_module.ProxyService, "_acquire_request_state_response_create_admission", admit)

    events: list[tuple[str | None, str | None, str | None]] = []

    def read_terminal(websocket, start):
        for _ in range(12):
            event = websocket.receive_json()
            response = event.get("response") or {}
            error = response.get("error") or event.get("error") or {}
            events.append((event.get("type"), response.get("id"), error.get("code")))
            if event.get("type") in {"error", "response.failed", "response.completed", "response.incomplete"}:
                return
        pytest.fail(f"No terminal event after {time.monotonic() - start:.3f}s")

    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(fixture.prepare)
        with client.websocket_connect(_PATH, headers=fixture.headers()) as websocket:
            websocket.send_json(_create([_FIRST]))
            assert first_send.wait(10)
            assert len(first.sent_text) == 1
            if close_early:
                websocket.send_json(_create([_DELTA]))
                assert waiting.wait(4)
                assert gate_states == [False, True]
            start = time.monotonic()
            client.portal.call(first._messages.put_nowait, _FakeUpstreamMessage(kind="close", close_code=1000))
            read_terminal(websocket, start)
            if not close_early:
                websocket.send_json(_create([_DELTA]))
            read_terminal(websocket, start)

    assert [event_id for event_type, event_id, _error in events if event_type == "response.completed"] == [
        "resp_A",
        "resp_B",
    ]
    sent_payloads = [json.loads(text) for text in second.sent_text]
    assert [payload["input"] for payload in sent_payloads] == [[_FIRST], [_DELTA]]


def test_clean_upstream_close_during_preparation_defers_one_prepared_request(app_instance, monkeypatch):
    """A reader completion during B preparation still replays A before B."""

    first = _SequencedUpstreamWebSocket([])
    created_a, completed_a = _completed_first_turn_upstream_batch("resp_A")
    second = _SequencedUpstreamWebSocket(
        [],
        deferred_message_batches=[
            [created_a],
            # Withhold A's completion until B is sent. A's creation alone must release the gate.
            [completed_a, *_completed_first_turn_upstream_batch("resp_B")],
        ],
    )
    fixture = _IdleSocketFixture(monkeypatch, [first, second], limited=True)
    first_send = _first_upstream_send_event(first)
    original_prepare = proxy_module.ProxyService._prepare_websocket_response_create_request
    original_admit = proxy_module.ProxyService._acquire_request_state_response_create_admission
    preparing = threading.Event()
    replay_ready = threading.Event()
    prepare_resume = asyncio.Event()
    prepare_calls = 0
    prepared_states = []
    reservation_ids: list[str | None] = []
    gate_states: list[bool] = []

    async def prepare(service, *args, **kwargs):
        nonlocal prepare_calls
        result = await original_prepare(service, *args, **kwargs)
        prepare_calls += 1
        prepared_states.append(result.request_state)
        reservation = result.request_state.api_key_reservation
        reservation_ids.append(reservation.reservation_id if reservation is not None else None)
        if prepare_calls == 2:
            preparing.set()
            await prepare_resume.wait()
        return result

    async def admit(service, state, **kwargs):
        gate_states.append(kwargs["response_create_gate"].locked())
        return await original_admit(service, state, **kwargs)

    original_relay = proxy_module.ProxyService._relay_upstream_websocket_messages

    async def relay(service, websocket, upstream, **kwargs):
        await original_relay(service, websocket, upstream, **kwargs)
        if upstream is first:
            replay_ready.set()

    monkeypatch.setattr(proxy_module.ProxyService, "_prepare_websocket_response_create_request", prepare)
    monkeypatch.setattr(proxy_module.ProxyService, "_acquire_request_state_response_create_admission", admit)
    monkeypatch.setattr(proxy_module.ProxyService, "_relay_upstream_websocket_messages", relay)

    events: list[str] = []

    def read_terminal(websocket):
        for _ in range(12):
            event = websocket.receive_json()
            events.append(event.get("type"))
            if event.get("type") in {"error", "response.failed", "response.incomplete"}:
                pytest.fail(f"Unexpected terminal event: {event}")
            if event.get("type") == "response.completed":
                return
        pytest.fail("No terminal event")

    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(fixture.prepare)
        with client.websocket_connect(_PATH, headers=fixture.headers()) as websocket:
            websocket.send_json(_create([_FIRST]))
            assert first_send.wait(10)
            assert len(first.sent_text) == 1
            websocket.send_json(_create([_DELTA]))
            assert preparing.wait(4)
            client.portal.call(first._messages.put_nowait, _FakeUpstreamMessage(kind="close", close_code=1000))
            assert replay_ready.wait(4)
            client.portal.call(prepare_resume.set)
            read_terminal(websocket)
            read_terminal(websocket)

    assert prepare_calls == 2
    assert len({state.request_id for state in prepared_states}) == 2
    assert all(reservation_id is not None for reservation_id in reservation_ids)
    assert len(set(reservation_ids)) == 2
    assert gate_states == [False, False]
    assert events.count("response.completed") == 2
    sent_payloads = [json.loads(text) for text in second.sent_text]
    assert [payload["input"] for payload in sent_payloads] == [[_FIRST], [_DELTA]]


@pytest.mark.parametrize("ending", ["close", "error"])
def test_idle_upstream_loss_signals_reconnect_and_preserves_full_context(app_instance, monkeypatch, ending):
    first = _SequencedUpstreamWebSocket([], deferred_message_batches=[_completed_first_turn_upstream_batch(_PARENT)])
    next_socket = _SequencedUpstreamWebSocket(
        [], deferred_message_batches=[_completed_first_turn_upstream_batch("resp_recovered")]
    )
    fixture = _IdleSocketFixture(monkeypatch, [first, next_socket])
    closed = threading.Event()
    close_codes = []
    original_close = WebSocket.close

    async def close(ws, code=1000, reason=None):
        close_codes.append(code)
        await original_close(ws, code, reason)
        closed.set()

    monkeypatch.setattr(WebSocket, "close", close)
    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(fixture.prepare)
        with client.websocket_connect("/backend-api/codex/responses", headers=fixture.headers()) as downstream:
            _complete(downstream, _create([_FIRST]), _PARENT)
            client.portal.call(first._messages.put_nowait, _FakeUpstreamMessage(kind=ending, close_code=1000))
            assert closed.wait(2), "client was left connected to a lost upstream cache"
            assert close_codes[0] == 1012
        full_context = [_FIRST, {"role": "assistant", "content": [{"type": "output_text", "text": "ACK"}]}, _DELTA]
        with client.websocket_connect("/backend-api/codex/responses", headers=fixture.headers()) as downstream:
            _complete(downstream, _create(full_context), "resp_recovered")
            sent = json.loads(next_socket.sent_text[0])
            assert sent["input"] == full_context
            assert not sent.get("previous_response_id")
    assert fixture.released_leases == ["retained-test-0", "retained-test-1"]


@pytest.mark.parametrize("pause_at", ["preparation", "admission"])
def test_idle_loss_during_request_preparation_never_dispatches_the_late_turn(app_instance, monkeypatch, pause_at):
    first = _SequencedUpstreamWebSocket([], deferred_message_batches=[_completed_first_turn_upstream_batch(_PARENT)])
    replacement = _SequencedUpstreamWebSocket([])
    fixture = _IdleSocketFixture(monkeypatch, [first, replacement], limited=True)
    preparing = threading.Event()
    closed = threading.Event()
    finished = threading.Event()
    resume = asyncio.Event()
    states = []
    reservation_ids = []
    original_prepare = proxy_module.ProxyService._prepare_websocket_response_create_request
    original_admit = proxy_module.ProxyService._acquire_request_state_response_create_admission
    original_proxy = proxy_module.ProxyService.proxy_responses_websocket
    original_close = WebSocket.close

    async def prepare(service, *args, **kwargs):
        result = await original_prepare(service, *args, **kwargs)
        states.append(result.request_state)
        assert result.request_state.api_key_reservation is not None
        reservation_ids.append(result.request_state.api_key_reservation.reservation_id)
        if len(states) == 2 and pause_at == "preparation":
            preparing.set()
            await resume.wait()
        return result

    async def admit(service, state, **kwargs):
        await original_admit(service, state, **kwargs)
        if len(states) == 2 and pause_at == "admission":
            preparing.set()
            await resume.wait()

    async def proxy(service, *args, **kwargs):
        try:
            await original_proxy(service, *args, **kwargs)
        finally:
            finished.set()

    async def assert_reservation_released():
        async with SessionLocal() as session:
            row = await session.get(ApiKeyUsageReservation, reservation_ids[1])
            assert row is not None and row.status == "released"

    async def close(ws, code=1000, reason=None):
        await original_close(ws, code, reason)
        if code == 1012:
            closed.set()

    monkeypatch.setattr(proxy_module.ProxyService, "_prepare_websocket_response_create_request", prepare)
    monkeypatch.setattr(proxy_module.ProxyService, "_acquire_request_state_response_create_admission", admit)
    monkeypatch.setattr(proxy_module.ProxyService, "proxy_responses_websocket", proxy)
    monkeypatch.setattr(WebSocket, "close", close)
    with TestClient(app_instance) as client:
        assert client.portal is not None
        client.portal.call(fixture.prepare)
        with client.websocket_connect(_PATH, headers=fixture.headers()) as downstream:
            _complete(downstream, _create([_FIRST]), _PARENT)
            downstream.send_json(_create([_DELTA]))
            assert preparing.wait(2)
            client.portal.call(first._messages.put_nowait, _FakeUpstreamMessage(kind="close", close_code=1000))
            assert closed.wait(2)
            client.portal.call(resume.set)
            stopped = finished.wait(2)
            assert len(first.sent_text) + len(replacement.sent_text) == 1, (
                "late turn dispatched after the client was told to reconnect"
            )
            assert stopped, "disconnected scope retained the prepared turn"
            assert states[1].api_key_reservation is None
            assert not states[1].response_create_gate_acquired
            client.portal.call(assert_reservation_released)
    assert fixture.released_leases == ["retained-test-0"]
