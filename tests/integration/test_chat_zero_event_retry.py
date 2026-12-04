import asyncio
import json
import os
import socket
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import anyio
import pytest
import uvicorn
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, ConnectionClosedError

from app.core.clients.proxy_websocket import UpstreamWebSocketMessage, WebsocketsUpstreamWebSocket
from app.core.openai.requests import ResponsesRequest
from app.core.utils.sse import parse_sse_data_json
from app.db.models import Account, ApiKeyUsageReservation, RequestLog
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import ApiKeysService
from app.modules.proxy import api as proxy_api
from app.modules.proxy import service as proxy_module
from app.modules.proxy._service.http_bridge import upstream_events
from app.modules.proxy._service.http_bridge.request_submit import _send_http_bridge_request_text_with_archive_id
from app.modules.proxy._service.http_bridge.zero_event_recovery import (
    ZeroEventAttemptEvidence,
    ZeroEventFailureKind,
    classify_zero_event_failure,
    is_zero_event_retry_eligible,
)
from app.modules.proxy._service.support import (
    _HTTPBridgeResponseCreateAttempt,
    _WebSocketRequestState,
    _WebSocketUpstreamControl,
)
from tests.integration.test_chat_bridge_request_recovery import _chat_key, _reservation_statuses
from tests.integration.test_chat_lite_bridge import _assert_frame, _chat_sse_objects, _install_bridge, _post_chat
from tests.integration.test_chat_pre_dispatch_retry import _loopback_transport, _LoopbackPeer
from tests.integration.test_http_responses_bridge import (
    _cleanup_http_bridge_sessions,  # noqa: F401
    _FailingSendThenCloseUpstreamWebSocket,
    _FakeBridgeUpstreamWebSocket,
    _get_account,
    _install_proxy_settings,
    _make_app_settings,
    _make_dashboard_settings,
    _ReasoningThenAbruptCloseUpstreamWebSocket,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_keepalive_comments_do_not_mark_application_event(async_client, monkeypatch):
    class KeepaliveThenNoFrame(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text):
            self.sent_text.append(text)
            await self._messages.put(UpstreamWebSocketMessage(kind="text", text=": keepalive\n\n"))
            await self._messages.put(
                UpstreamWebSocketMessage(kind="error", error="no close frame received or sent", close_origin="none")
            )

    states = []
    original = upstream_events._HTTPBridgeUpstreamEventsMixin._process_http_bridge_upstream_text

    async def capture(self, session, text, **kwargs):
        states.extend(session.pending_requests)
        return await original(self, session, text, **kwargs)

    monkeypatch.setattr(upstream_events._HTTPBridgeUpstreamEventsMixin, "_process_http_bridge_upstream_text", capture)
    upstream = KeepaliveThenNoFrame()
    connects = await _install_bridge(async_client, monkeypatch, [upstream])
    await _post_chat(async_client, "preserve-serial", stream=True)
    assert len(connects) == len(upstream.sent_text) == len(states) == 1
    state = states[0]
    assert state.application_event_seen is False
    kind = classify_zero_event_failure(
        close_origin=state.zero_event_close_origin,
        close_code=state.zero_event_close_code,
        error_message="no close frame received or sent",
    )
    assert kind is ZeroEventFailureKind.NO_CLOSE_FRAME
    evidence = ZeroEventAttemptEvidence(
        failure_kind=kind,
        close_origin=state.zero_event_close_origin,
        close_code=state.zero_event_close_code,
        sent_unconfirmed=True,
        application_event_seen=state.application_event_seen,
        downstream_business_yielded=False,
    )
    assert is_zero_event_retry_eligible(evidence, budget_remaining=True, deadline_live=True, cancelled=False)


async def test_buffered_reasoning_blocks_zero_event_retry(async_client, monkeypatch):
    observed = []
    original_mark = upstream_events._mark_response_create_attempt_observed

    def capture_witness(request_state, event_type):
        observed.append((event_type, request_state.application_event_seen))
        return original_mark(request_state, event_type)

    monkeypatch.setattr(upstream_events, "_mark_response_create_attempt_observed", capture_witness)
    upstream = _ReasoningThenAbruptCloseUpstreamWebSocket()
    connects = await _install_bridge(async_client, monkeypatch, [upstream])
    response = await _post_chat(
        async_client,
        "preserve-serial",
        stream=True,
        headers={"X-Codex-LB-Zero-Event-Retry": "v=1; retries=1; initial-backoff-ms=0"},
    )
    assert len(connects) == 1
    assert len(upstream.sent_text) == 1
    assert ("response.reasoning_summary_text.delta", True) in observed
    assert all(seen for _, seen in observed)
    assert response.status_code == 200
    events = _chat_sse_objects(response)
    assert events[-1]["error"]["code"] == "stream_incomplete"


@pytest.mark.parametrize(
    "decision",
    [
        "allow",
        "allow-with-sibling",
        "deny",
        "peer-1011",
        "peer-1011-wrong-code",
        "cancelled",
        "cancelled-after-handoff",
        "expired",
        "no-budget",
        "application-event",
        "business-output",
        "not-sent",
        "failed-send",
        "accepted",
        "generic-error",
        "local-watchdog",
        "unknown-close",
    ],
)
async def test_zero_event_handoff_precedes_logical_settlement(async_client, app_instance, monkeypatch, decision):
    replacement = _FakeBridgeUpstreamWebSocket()
    connected_accounts = await _install_bridge(async_client, monkeypatch, [replacement])
    async with SessionLocal() as session:
        account_id = (await session.scalars(select(Account.id))).one()
    account = await _get_account(account_id)
    key_response = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "zero-event-ordering",
            "limits": [{"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1_000_000}],
        },
    )
    assert key_response.status_code == 200, key_response.text
    async with SessionLocal() as session:
        key = await ApiKeysService(ApiKeysRepository(session)).validate_key(key_response.json()["key"])
    service = get_proxy_service_for_app(app_instance)
    reservation = await service._reserve_websocket_api_key_usage(
        key, request_model="gpt-5.4", request_service_tier=None
    )
    assert reservation is not None

    order = []

    class TerminalQueue(asyncio.Queue):
        async def put(self, item):
            if item is None:
                order.append("eof")
            else:
                payload = parse_sse_data_json(item)
                if payload and payload["type"] in {"response.failed", "response.completed"}:
                    order.append("terminal_success" if payload["type"] == "response.completed" else "terminal")
            await super().put(item)

    async def snapshot():
        assert await service.drain_persistence_tasks(5)
        async with SessionLocal() as session:
            reservation_status = await session.scalar(
                select(ApiKeyUsageReservation.status).where(ApiKeyUsageReservation.id == reservation.reservation_id)
            )
            rows = await session.execute(
                select(RequestLog.status, RequestLog.account_id).where(RequestLog.api_key_id == key.id)
            )
            statuses = []
            for status, row_account_id in rows:
                assert row_account_id == account_id
                statuses.append(status)
            return reservation_status, sorted(statuses)

    release = ApiKeysService.release_usage_reservation
    finalize = ApiKeysService.finalize_usage_reservation
    write_row = service._write_request_log

    async def capture_release(self, *args, **kwargs):
        order.append("release")
        return await release(self, *args, **kwargs)

    async def capture_settlement(self, *args, **kwargs):
        order.append("settle_success")
        return await finalize(self, *args, **kwargs)

    async def capture_row(**kwargs):
        order.append(f"row_{kwargs['status']}")
        await write_row(**kwargs)

    monkeypatch.setattr(ApiKeysService, "release_usage_reservation", capture_release)
    monkeypatch.setattr(ApiKeysService, "finalize_usage_reservation", capture_settlement)
    monkeypatch.setattr(service, "_write_request_log", capture_row)

    future = asyncio.get_running_loop().create_future()
    queue = TerminalQueue()
    first = _WebSocketRequestState(
        request_id="first-attempt",
        model="gpt-5.4",
        service_tier=None,
        reasoning_effort=None,
        api_key=key,
        api_key_reservation=reservation,
        started_at=time.monotonic(),
        transport="http",
        event_queue=queue,
        awaiting_response_created=True,
        response_create_sent_at=time.monotonic(),
        response_create_attempt_count=1,
        response_create_attempt=_HTTPBridgeResponseCreateAttempt(ordinal=1),
        bridge_request_deadline=time.monotonic() + 30,
        zero_event_retry_allowed=True,
        zero_event_close_origin="none",
    )
    first.zero_event_settlement = future
    error_code = "stream_incomplete"
    error_message = "Upstream websocket closed before response.completed: no close frame received or sent"
    if decision in {"peer-1011", "peer-1011-wrong-code"}:
        first.zero_event_close_origin = "peer"
        first.zero_event_close_code = 1011
        if decision == "peer-1011-wrong-code":
            error_code = "upstream_keepalive_timeout"
        error_message = "received 1011 (internal error) keepalive ping timeout"
    elif decision == "cancelled":
        future.cancel()
    elif decision == "expired":
        first.bridge_request_deadline = time.monotonic() - 1
    elif decision == "no-budget":
        first.zero_event_retry_allowed = False
    elif decision == "application-event":
        first.application_event_seen = True
    elif decision == "business-output":
        first.disconnect_output_yielded = True
    elif decision == "not-sent":
        first.response_create_attempt_count = 0
        first.response_create_attempt = None
        first.response_create_sent_at = None
    elif decision == "failed-send":
        first.response_create_attempt_count = 0
        first.response_create_attempt = None
        send_session = SimpleNamespace(
            account=account,
            upstream=_FailingSendThenCloseUpstreamWebSocket(),
            upstream_control=_WebSocketUpstreamControl(),
            upstream_reader_wakeup=asyncio.Event(),
        )
        with pytest.raises(RuntimeError, match="socket closed during send"):
            await _send_http_bridge_request_text_with_archive_id(send_session, first, '{"type":"response.create"}')
        assert first.response_create_attempt_count == 1
        assert first.response_create_attempt.disarmed
    elif decision == "accepted":
        first.response_id = "resp_already_accepted"
        first.awaiting_response_created = False
    elif decision == "generic-error":
        error_code = "upstream_unavailable"
    elif decision == "local-watchdog":
        first.zero_event_close_origin = "local"
        first.zero_event_close_code = 1011
        error_code = "upstream_keepalive_timeout"
        error_message = "sent 1011 (internal error) keepalive ping timeout"
    elif decision == "unknown-close":
        first.zero_event_close_origin = "unknown"
    pending = deque([first])
    if decision == "allow-with-sibling":
        sibling_reservation = await service._reserve_websocket_api_key_usage(
            key, request_model="gpt-5.4", request_service_tier=None
        )
        assert sibling_reservation is not None
        pending.append(
            replace(
                first,
                request_id="ineligible-sibling",
                event_queue=TerminalQueue(),
                api_key_reservation=sibling_reservation,
                zero_event_settlement=None,
                zero_event_retry_allowed=False,
                application_event_seen=True,
                error_code_override="rate_limit_exceeded",
                error_message_override="Sibling was rate limited",
            )
        )

        async def capture_penalty(penalized_account, error, code):
            assert penalized_account.id == account_id
            assert code == "rate_limit_exceeded"
            assert error["message"] == "Sibling was rate limited"
            async with SessionLocal() as session:
                status = await session.scalar(
                    select(ApiKeyUsageReservation.status).where(
                        ApiKeyUsageReservation.id == sibling_reservation.reservation_id
                    )
                )
            assert status == "released"
            order.append("sibling_penalty")

        monkeypatch.setattr(service, "_handle_stream_error", capture_penalty)

    settled = await service._fail_pending_websocket_requests(
        account=account,
        account_id_value=account_id,
        pending_requests=pending,
        pending_lock=anyio.Lock(),
        error_code=error_code,
        error_message=error_message,
        api_key=key,
        penalize_account=decision == "allow-with-sibling",
    )
    if decision not in {"allow", "allow-with-sibling", "deny", "peer-1011", "cancelled-after-handoff"}:
        assert settled
        assert not first.zero_event_pending_settlement
        assert future.cancelled()
        assert order == ["release", "terminal", "eof", "row_error"]
        assert await snapshot() == ("released", ["error"])
        return

    assert not settled  # The reader must not signal account health before logical settlement.
    sibling_order = (
        ["release", "terminal", "eof", "row_error", "sibling_penalty"] if decision == "allow-with-sibling" else []
    )
    sibling_rows = ["error"] if decision == "allow-with-sibling" else []
    assert order == sibling_order
    assert queue.empty()
    assert await snapshot() == ("reserved", sibling_rows)
    assert first.zero_event_pending_settlement
    handoff = future.result()
    order.append("evidence")
    assert handoff.evidence == ZeroEventAttemptEvidence(
        failure_kind=ZeroEventFailureKind.PEER_1011 if decision == "peer-1011" else ZeroEventFailureKind.NO_CLOSE_FRAME,
        close_origin="peer" if decision == "peer-1011" else "none",
        close_code=1011 if decision == "peer-1011" else None,
        sent_unconfirmed=True,
        application_event_seen=False,
        downstream_business_yielded=False,
    )

    # Simulate only the coordinator's decision; both settlement paths are real.
    first.zero_event_pending_settlement = False
    if decision in {"deny", "peer-1011", "cancelled-after-handoff"}:
        if decision == "cancelled-after-handoff":

            async def cancel_settlement_waiter():
                asyncio.current_task().cancel()
                await handoff.settle_failure()

            with pytest.raises(asyncio.CancelledError):
                await asyncio.create_task(cancel_settlement_waiter())
        assert await handoff.settle_failure()
        assert await handoff.settle_failure()  # Duplicate denial cannot settle twice.
        assert order == ["evidence", "release", "terminal", "eof", "row_error"]
        assert await snapshot() == ("released", ["error"])
        terminal = parse_sse_data_json(queue.get_nowait())
        assert terminal["type"] == "response.failed"
        assert terminal["response"]["error"]["code"] == error_code
        return

    connect = proxy_module.connect_responses_websocket
    prepare = service._prepare_http_bridge_request

    async def capture_connect(*args, **kwargs):
        assert future.result() is handoff
        order.append("replacement_connect")
        return await connect(*args, **kwargs)

    def capture_prepare(*args, **kwargs):
        state, text = prepare(*args, **kwargs)
        state.event_queue = TerminalQueue()
        return state, text

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", capture_connect)
    monkeypatch.setattr(service, "_prepare_http_bridge_request", capture_prepare)
    stream = service.stream_http_responses(
        ResponsesRequest(model="gpt-5.4", instructions="Reply now.", input="Hello", stream=True),
        {},
        api_key=key,
        api_key_reservation=reservation,
        http_bridge_active=True,
    )
    events = [parse_sse_data_json(line) async for line in stream]
    assert any(event and event["type"] == "response.completed" for event in events)
    assert len(connected_accounts) == len(replacement.sent_text) == 1
    assert await snapshot() == ("finalized", [*sibling_rows, "success"])
    assert order == [
        *sibling_order,
        "evidence",
        "replacement_connect",
        "terminal_success",
        "eof",
        "settle_success",
        "row_success",
    ]
    assert queue.empty()


_ZERO_EVENT_HEADER = {"X-Codex-LB-Zero-Event-Retry": "v=1; retries=1; initial-backoff-ms=0"}


@pytest.fixture
def committed_chat_stream(monkeypatch, async_client):
    monkeypatch.setattr(proxy_api, "_CHAT_COMPLETIONS_STARTUP_ERROR_PROBE_SECONDS", 0.001)
    committed = asyncio.Event()
    transport = async_client._transport
    app = transport.app

    async def observe_response_start(scope, receive, send):
        async def capture(message):
            await send(message)
            if message["type"] == "http.response.start" and scope["path"].rstrip("/") == "/v1/chat/completions":
                committed.set()

        await app(scope, receive, capture)

    monkeypatch.setattr(transport, "app", observe_response_start)
    return committed


@pytest.mark.parametrize(
    ("terminal", "expected_code", "expected_message"),
    [
        ("restart-lifecycle", "websocket_service_restart", "service restart fixture"),
        ("fast-restart-lifecycle", "websocket_service_restart", "service restart fixture"),
        ("fast-peer-1000-lifecycle", "websocket_closed_before_completed_1000", "close_code=1000"),
        ("fast-limit-lifecycle", "websocket_connection_limit_reached", "connection expired fixture"),
        ("fast-generic-502-lifecycle", "server_error", "generic upstream fixture"),
        ("type-only-limit", "stream_incomplete", "generic upstream fixture"),
        ("uppercase-limit", "stream_incomplete", "generic upstream fixture"),
        ("restart", "websocket_service_restart", "service restart fixture"),
        ("abort", "websocket_no_close_frame", "no close frame received or sent"),
        ("abort-lifecycle", "websocket_no_close_frame", "no close frame received or sent"),
        ("fast-abort-lifecycle", "websocket_no_close_frame", "no close frame received or sent"),
        ("abort-reasoning", "websocket_no_close_frame", "no close frame received or sent"),
        ("limit", "websocket_connection_limit_reached", "connection expired fixture"),
        ("near-match", "websocket_connection_limit_reached_extra", "websocket_connection_limit_reached"),
        ("forged-code", "stream_incomplete", "no close frame received or sent"),
        ("generic-502", "server_error", "no close frame received or sent"),
        ("generic-503", "server_error", "service restart fixture"),
        ("peer-1000-lifecycle", "websocket_closed_before_completed_1000", "close_code=1000"),
        ("peer-1000-partial", "websocket_closed_before_completed_1000", "close_code=1000"),
        ("forged-1000", "stream_incomplete", "close_code=1000"),
        ("peer-1011", "stream_incomplete", "service restart fixture"),
    ],
)
async def test_public_stream_terminal_retires_socket(
    async_client, app_instance, monkeypatch, committed_chat_stream, terminal, expected_code, expected_message
):
    await _install_bridge(async_client, monkeypatch, [])
    key_id, key_headers = await _chat_key(async_client)
    fast_start = terminal.startswith("fast-")
    if fast_start:
        monkeypatch.setattr(proxy_api, "_CHAT_COMPLETIONS_STARTUP_ERROR_PROBE_SECONDS", 2.0)
    terminal = terminal.removeprefix("fast-")
    lifecycle_only = terminal.endswith("-lifecycle")
    reasoning_only = terminal == "abort-reasoning"
    abrupt = terminal.startswith("abort")
    peer_1000 = terminal.startswith("peer-1000-")
    expect_replacement = terminal in {"restart", "restart-lifecycle", "limit", "limit-lifecycle"} or peer_1000 or abrupt
    old_closed = asyncio.Event()
    old_output_visible = asyncio.Event()
    transport = async_client._transport
    app = transport.app

    async def observe_old_output(scope, receive, send):
        async def capture(message):
            await send(message)
            if b'"content":"OLD"' in message.get("body", b""):
                old_output_visible.set()

        await app(scope, receive, capture)

    monkeypatch.setattr(transport, "app", observe_old_output)
    handshakes = []
    sends = []
    peer = _ZeroEventLoopbackPeer(stall_handshakes=0)

    async def respond(ws):
        sends.append(ws.id)
        frame = await asyncio.wait_for(ws.recv(), timeout=5)
        if len(sends) != 1:
            await peer.send_success(ws, frame)
            await ws.wait_closed()
            return
        if not fast_start:
            await asyncio.wait_for(committed_chat_stream.wait(), timeout=5)
        await ws.send(json.dumps({"type": "response.created", "response": {"id": "resp_old"}}))
        if lifecycle_only:
            await ws.send(json.dumps({"type": "response.in_progress", "response": {"id": "resp_old"}}))
        elif reasoning_only:
            await ws.send(
                json.dumps(
                    {
                        "type": "response.output_item.added",
                        "output_index": 0,
                        "item": {"type": "reasoning", "id": "rs_old"},
                    }
                )
            )
            await ws.send(
                json.dumps(
                    {
                        "type": "response.reasoning_summary_text.delta",
                        "output_index": 0,
                        "summary_index": 0,
                        "item_id": "rs_old",
                        "delta": "OLD_REASONING",
                    }
                )
            )
        else:
            await ws.send(json.dumps({"type": "response.output_text.delta", "delta": "OLD", "output_index": 0}))
            await asyncio.wait_for(old_output_visible.wait(), timeout=5)
        if peer_1000:
            await ws.close(code=1000)
        elif terminal in {"restart", "restart-lifecycle", "peer-1011"}:
            await ws.close(code=1011 if terminal == "peer-1011" else 1012, reason=expected_message)
        elif abrupt:
            ws.transport.abort()
        else:
            code = {
                "limit": "websocket_connection_limit_reached",
                "limit-lifecycle": "websocket_connection_limit_reached",
                "uppercase-limit": "WEBSOCKET_CONNECTION_LIMIT_REACHED",
                "near-match": "websocket_connection_limit_reached_extra",
                "forged-code": "websocket_no_close_frame",
                "forged-1000": "websocket_closed_before_completed_1000",
            }.get(terminal, "server_error")
            error = {"code": code, "type": "server_error", "message": expected_message}
            if terminal == "type-only-limit":
                error.pop("code")
                error["type"] = "websocket_connection_limit_reached"
            status = 502 if terminal in {"generic-502-lifecycle", "type-only-limit", "uppercase-limit"} else 400
            if terminal in {"generic-502", "generic-503"}:
                status = int(terminal[-3:])
            await ws.send(json.dumps({"type": "error", "status": status, "error": error}))
        # The connection-limit peer stays open; CLB must close it itself.
        await ws.wait_closed()
        old_closed.set()

    async def record_handshake(ws, request):
        handshakes.append(ws.id)
        await peer.process_request(ws, request)

    async with serve(respond, "127.0.0.1", 0, process_request=record_handshake) as server:
        _loopback_transport(monkeypatch, server.sockets[0].getsockname()[1])
        original_headers = {**key_headers, **_ZERO_EVENT_HEADER} if abrupt or peer_1000 else key_headers
        original = await asyncio.wait_for(
            _post_chat(async_client, "preserve-serial", stream=True, headers=original_headers), timeout=10
        )
        if terminal == "generic-502-lifecycle":
            assert original.status_code == 502, original.text
            assert original.json()["error"]["code"] == expected_code
            assert sends == handshakes and len(sends) == 1
            return
        assert original.status_code == 200, original.text
        events = _chat_sse_objects(original)
        assert events[-1]["error"]["code"] == expected_code, original.text
        assert expected_message in events[-1]["error"]["message"]
        assert ('"content":"OLD"' in original.text) == (not lifecycle_only and not reasoning_only)
        assert "OLD_REASONING" not in original.text
        assert '"content":"OK"' not in original.text
        assert sends == handshakes and len(sends) == 1
        if expect_replacement:
            await asyncio.wait_for(old_closed.wait(), timeout=5)
            replacement = await asyncio.wait_for(
                _post_chat(async_client, "preserve-serial", stream=True, headers=key_headers), timeout=10
            )
            assert sends == handshakes and len(set(sends)) == 2
            assert replacement.status_code == 200, replacement.text
            assert '"content":"OK"' in replacement.text and '"content":"OLD"' not in replacement.text
            assert not any("error" in event for event in _chat_sse_objects(replacement))
            assert replacement.text.count("data: [DONE]") == 1
    assert await get_proxy_service_for_app(app_instance).drain_persistence_tasks(5)
    expected_statuses = ["finalized", "released"] if expect_replacement else ["released"]
    assert sorted(await _reservation_statuses(key_id)) == expected_statuses


@pytest.mark.parametrize(
    ("origin", "close_code", "error_code", "message", "expected"),
    [
        ("peer", 1000, None, "", "websocket_closed_before_completed_1000"),
        ("local", 1000, None, "close_code=1000", None),
        ("unknown", 1000, None, "close_code=1000", None),
        ("peer", 1000, "invalid_json_schema", "close_code=1000", None),
        ("peer", 1012, None, None, "websocket_service_restart"),
        ("none", None, None, "arbitrary diagnostic", "websocket_no_close_frame"),
        ("local", 1012, None, "service restart", None),
        ("unknown", None, None, "no close frame received or sent", None),
        ("none", None, "upstream_keepalive_timeout", "no close frame received or sent", None),
        ("none", None, "upstream_websocket_liveness_timeout", "no close frame received or sent", None),
        (
            "unknown",
            None,
            "websocket_connection_limit_reached",
            "connection expired",
            "websocket_connection_limit_reached",
        ),
        ("unknown", None, "WEBSOCKET_CONNECTION_LIMIT_REACHED", "connection expired", None),
        ("unknown", None, "websocket_connection_limit_reached_extra", "connection expired", None),
    ],
)
async def test_public_stream_terminal_classifier(origin, close_code, error_code, message, expected):
    assert upstream_events.classify_public_stream_terminal(origin, close_code, error_code, message) == expected


@pytest.mark.parametrize("error_code", ["invalid_json_schema", "invalid_function_parameters"])
async def test_public_stream_terminal_prevalidation_rejects_without_sending(async_client, monkeypatch, error_code):
    connects = await _install_bridge(async_client, monkeypatch, [])
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
    payload = {"model": "gpt-5.4", "messages": [{"role": "user", "content": "Return JSON."}], "stream": True}
    if error_code == "invalid_json_schema":
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "fixture_schema", "strict": True, "schema": schema},
        }
    else:
        payload["tools"] = [
            {"type": "function", "function": {"name": "fixture_tool", "strict": True, "parameters": schema}}
        ]
    response = await async_client.post(
        "/v1/chat/completions",
        json=payload,
        headers={**_ZERO_EVENT_HEADER, "x-codex-lb-chat-instructions": "preserve-serial"},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == error_code
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert not connects


class _ZeroEventLoopbackPeer(_LoopbackPeer):
    async def send_success(self, ws, frame):
        async def messages():
            yield frame

        class Replacement:
            def __aiter__(self):
                return messages()

            async def send(self, message):
                await ws.send(message)

        await self.respond(Replacement())


class _NoCloseAfterSendConnection:
    def __init__(self, committed: asyncio.Event) -> None:
        self.sent_text: list[str] = []
        self.sent = asyncio.Event()
        self.closed = False
        self.committed = committed

    async def send(self, text: str) -> None:
        self.sent_text.append(text)
        self.sent.set()

    async def recv(self) -> str:
        await self.sent.wait()
        await asyncio.wait_for(self.committed.wait(), timeout=5)
        raise ConnectionClosedError(None, None)

    async def close(self, **kwargs) -> None:
        self.closed = True

    def upstream_socket(self) -> WebsocketsUpstreamWebSocket:
        return WebsocketsUpstreamWebSocket(cast(ClientConnection, self))


@pytest.mark.parametrize(
    ("kind", "expected_code"),
    [
        ("peer-1012", "websocket_service_restart"),
        ("no-frame", "websocket_no_close_frame"),
        ("peer-1000", "websocket_closed_before_completed_1000"),
        ("structured-limit", "websocket_connection_limit_reached"),
        ("local-1012", "stream_incomplete"),
        ("unknown", "stream_incomplete"),
        ("multi-pending", "stream_incomplete"),
        ("wrong-archive-owner", "stream_incomplete"),
        ("late-reader-owner", "stream_incomplete"),
        ("late-reader-owner-identity-drift", "stream_incomplete"),
        ("unmatched-event", "stream_incomplete"),
    ],
)
async def test_zero_event_reader_terminal_at_chat_route(
    async_client, app_instance, monkeypatch, committed_chat_stream, caplog, kind, expected_code
):
    from websockets.frames import Close

    service = get_proxy_service_for_app(app_instance)
    archived_owner = None
    real_owner = None
    bridge_session = None
    pending_swap = None
    retry_precreated = service._retry_http_bridge_precreated_request
    original_relay = service._relay_http_bridge_upstream_messages
    late_owner = kind.startswith("late-reader-owner")
    identity_drift = kind == "late-reader-owner-identity-drift"
    sent = asyncio.Event()

    async def relay(session):
        nonlocal bridge_session
        bridge_session = session
        await original_relay(session)

    async def retry(session):
        if archived_owner is not None:
            async with session.pending_lock:
                assert len(session.pending_requests) == 1 and session.pending_requests[0] is archived_owner
                session.pending_requests[0] = real_owner
        return await retry_precreated(session)

    class FixtureConnection(_NoCloseAfterSendConnection):
        unmatched_sent = False

        async def send(self, text):
            await super().send(text)
            sent.set()

        async def recv(self):
            nonlocal archived_owner, real_owner, pending_swap
            await sent.wait()
            await asyncio.wait_for(committed_chat_stream.wait(), timeout=5)
            if kind == "wrong-archive-owner" or late_owner:
                assert bridge_session is not None
                async with bridge_session.pending_lock:
                    assert len(bridge_session.pending_requests) == 1
                    real_owner = bridge_session.pending_requests[0]
                    archived_owner = replace(real_owner)
                    bridge_session.pending_requests[0] = archived_owner
                if late_owner:
                    # Restore a different sole owner after the receive child
                    # returns but before the relay takes its archive snapshot.
                    pending_swap = asyncio.create_task(retry(bridge_session))
            if kind == "structured-limit":
                return json.dumps(
                    {
                        "type": "error",
                        "status": 400,
                        "error": {
                            "type": "invalid_request_error",
                            "code": "websocket_connection_limit_reached",
                            "message": "fixture connection expired",
                        },
                    }
                )
            if kind == "unmatched-event" and not self.unmatched_sent:
                self.unmatched_sent = True
                return json.dumps(
                    {"type": "response.output_text.delta", "response_id": "resp_unmatched", "delta": "fixture"}
                )
            if late_owner or kind in {"no-frame", "multi-pending", "wrong-archive-owner", "unmatched-event"}:
                raise ConnectionClosedError(None, None)
            code = 1000 if kind == "peer-1000" else 1012
            close = Close(code, "fixture close")
            if kind == "local-1012":
                raise ConnectionClosedError(None, close)
            raise ConnectionClosedError(close, None)

    class UnknownClose(_FakeBridgeUpstreamWebSocket):
        async def receive(self):
            await asyncio.wait_for(committed_chat_stream.wait(), timeout=5)
            return await super().receive()

        async def send_text(self, text):
            self.sent_text.append(text)
            await self._messages.put(
                UpstreamWebSocketMessage(
                    kind="error", close_origin="unknown", error="websocket_connection_limit_reached"
                )
            )

    if kind == "multi-pending":

        async def add_sibling(session):
            async with session.pending_lock:
                session.pending_requests.append(
                    _WebSocketRequestState(
                        request_id="fixture-sibling",
                        model="gpt-5.4",
                        service_tier=None,
                        reasoning_effort=None,
                        api_key_reservation=None,
                        started_at=0,
                        skip_request_log=True,
                    )
                )
            return await retry_precreated(session)

        monkeypatch.setattr(service, "_retry_http_bridge_precreated_request", add_sibling)
    elif kind == "wrong-archive-owner" or late_owner:
        monkeypatch.setattr(service, "_relay_http_bridge_upstream_messages", relay)
        if kind == "wrong-archive-owner":
            monkeypatch.setattr(service, "_retry_http_bridge_precreated_request", retry)
    connection = FixtureConnection(asyncio.Event())
    upstream = UnknownClose() if kind == "unknown" else connection.upstream_socket()
    spare = _FakeBridgeUpstreamWebSocket()
    connects = await _install_bridge(async_client, monkeypatch, [upstream, spare])
    key_id, headers = await _chat_key(async_client)
    if identity_drift:
        from app.modules.proxy._service.http_bridge import zero_event_recovery

        match = zero_event_recovery.zero_event_identity_matches

        def drift(original, candidate):
            assert match(original, candidate)
            return match(original, replace(candidate, cache_identity="fixture-mismatch"))

        monkeypatch.setattr(zero_event_recovery, "zero_event_identity_matches", drift)
        headers.update(_ZERO_EVENT_HEADER)
        caplog.set_level("INFO", logger="app.modules.proxy.service")
    response = await asyncio.wait_for(_post_chat(async_client, "preserve-serial", stream=True, headers=headers), 10)

    if pending_swap is not None:
        await pending_swap
    assert len(connects) == (2 if identity_drift else 1)
    assert len(upstream.sent_text if kind == "unknown" else connection.sent_text) == 1
    if identity_drift:
        assert "outcome=ineligible stop_reason=identity_mismatch" in caplog.text
    assert not spare.sent_text
    assert await service.drain_persistence_tasks(5)
    assert await _reservation_statuses(key_id) == ["released"]
    async with SessionLocal() as session:
        assert (await session.scalars(select(RequestLog.status).where(RequestLog.api_key_id == key_id))).all() == [
            "error"
        ]
    if expected_code == "stream_incomplete" and response.status_code != 200:
        assert response.json()["error"]["code"] == expected_code
    else:
        assert response.status_code == 200, response.text
        events = _chat_sse_objects(response)
        assert len(events) == 1, response.text
        assert events[0]["error"]["code"] == expected_code, response.text


@pytest.mark.parametrize(
    ("replacement_terminal", "peer_1011"),
    [(None, False), ("no-frame", False), ("peer-1012", False), ("peer-1011", False), (None, True)],
)
async def test_lite_no_close_frame_retries_once(
    async_client, app_instance, monkeypatch, replacement_terminal, committed_chat_stream, peer_1011, caplog
):
    replacement_succeeds = replacement_terminal is None
    await _install_bridge(async_client, monkeypatch, [])
    key_id, key_headers = await _chat_key(async_client)
    from app.modules.proxy._service.http_bridge import request_submit

    service = get_proxy_service_for_app(app_instance)
    prepare = service._prepare_http_bridge_request
    select_frame = request_submit._maybe_select_chat_lite_bridge_frame
    stamp_installation = service._http_bridge_text_with_account_installation_id
    calls = []
    installation_stamps = []

    def record_prepare(*args, **kwargs):
        calls.append("prepare")
        return prepare(*args, **kwargs)

    def record_selection(*args, **kwargs):
        calls.append("select")
        return select_frame(*args, **kwargs)

    def record_stamp(session, request_state, text_data):
        installation_stamps.append(request_state.is_zero_event_replacement)
        return stamp_installation(session, request_state, text_data)

    monkeypatch.setattr(service, "_http_bridge_text_with_account_installation_id", record_stamp)
    monkeypatch.setattr(service, "_prepare_http_bridge_request", record_prepare)
    monkeypatch.setattr(request_submit, "_maybe_select_chat_lite_bridge_frame", record_selection)
    caplog.set_level("INFO", logger="app.modules.proxy.service")
    peer = _ZeroEventLoopbackPeer(stall_handshakes=0)
    tracked_frames = []
    account_headers = []

    async def record_handshake(ws, request):
        assert "x-codex-lb-zero-event-retry" not in request.headers
        account_headers.append(request.headers["chatgpt-account-id"])
        return await peer.process_request(ws, request)

    async def respond(ws):
        frame = await ws.recv()
        tracked_frames.append(frame)
        if len(tracked_frames) == 1 or not replacement_succeeds:
            await asyncio.wait_for(committed_chat_stream.wait(), timeout=5)
            # Abruptly end the real TCP connection without a close frame or
            # any application event. The production connector decodes it.
            if len(tracked_frames) == 2 and replacement_terminal in {"peer-1012", "peer-1011"}:
                await ws.close(code=int(replacement_terminal[-4:]), reason="replacement fixture")
            elif peer_1011:
                await ws.close(code=1011, reason="peer restarting")
            else:
                ws.transport.abort()
        else:
            await peer.send_success(ws, frame)
            await ws.wait_closed()

    with caplog.at_level("INFO", logger="app.modules.proxy.service"):
        async with serve(respond, "127.0.0.1", 0, process_request=record_handshake) as server:
            _loopback_transport(monkeypatch, server.sockets[0].getsockname()[1])
            response = await _post_chat(
                async_client, "preserve-serial", stream=True, headers={**key_headers, **_ZERO_EVENT_HEADER}
            )
    assert len(account_headers) == 2 and account_headers[0] == account_headers[1]
    original_frame, replacement_frame = tracked_frames
    _assert_frame(original_frame, expect_lite=True)
    assert replacement_frame == original_frame
    assert calls == ["prepare", "select"]
    assert installation_stamps and not any(installation_stamps), installation_stamps
    failure_kind = "peer_1011" if peer_1011 else "no_close_frame"
    assert f"failure_kind={failure_kind}" in caplog.text
    decision_rows = [record.message for record in caplog.records if "chat_bridge_zero_event_retry" in record.message]
    assert len(decision_rows) == 2, decision_rows
    retry_row, final_row = decision_rows
    assert "request_id=" in retry_row and "attempt=1" in retry_row
    assert f"failure_kind={failure_kind}" in retry_row
    assert "close_origin=" in retry_row and "close_code=" in retry_row
    assert "application_event_seen=False" in retry_row and "downstream_business_yielded=False" in retry_row
    assert "outcome=retried" in retry_row
    assert ("outcome=succeeded" in final_row) is replacement_succeeds
    assert ("outcome=exhausted" in final_row) is not replacement_succeeds
    assert ("stop_reason=None" in final_row) is replacement_succeeds
    assert ("stop_reason=replacement_failed" in final_row) is not replacement_succeeds
    assert response.status_code == 200, response.text
    events = _chat_sse_objects(response)
    if replacement_succeeds:
        assert any(
            choice.get("delta", {}).get("content") == "OK" for event in events for choice in event.get("choices", ())
        ), response.text
        assert not any("error" in event for event in events)
        assert response.text.count("data: [DONE]") == 1
    else:
        assert (
            events[-1]["error"]["code"]
            == {
                "no-frame": "websocket_no_close_frame",
                "peer-1012": "websocket_service_restart",
                "peer-1011": "stream_incomplete",
            }[replacement_terminal]
        )
    assert await get_proxy_service_for_app(app_instance).drain_persistence_tasks(5)
    assert await _reservation_statuses(key_id) == ["finalized" if replacement_succeeds else "released"]
    async with SessionLocal() as session:
        assert (await session.scalars(select(RequestLog.status).where(RequestLog.api_key_id == key_id))).all() == [
            "success" if replacement_succeeds else "error"
        ]


@pytest.fixture
def ambiguous_disconnect_owner(app_instance, monkeypatch):
    service = get_proxy_service_for_app(app_instance)
    retry_precreated = service._retry_http_bridge_precreated_request

    async def add_unattributed_sibling(session):
        async with session.pending_lock:
            session.pending_requests.append(
                _WebSocketRequestState(
                    request_id="fixture-unattributed-sibling",
                    model="gpt-5.4",
                    service_tier=None,
                    reasoning_effort=None,
                    api_key_reservation=None,
                    started_at=0,
                    skip_request_log=True,
                )
            )
        return await retry_precreated(session)

    monkeypatch.setattr(service, "_retry_http_bridge_precreated_request", add_unattributed_sibling)


@pytest.mark.parametrize(
    ("field", "commit_before_drop", "attributed"),
    [
        ("account_id", True, True),
        ("lite_frame_digest", True, True),
        ("cache_identity", True, True),
        ("cache_identity", False, True),
        pytest.param("cache_identity", True, False, id="unattributed"),
    ],
)
async def test_identity_mismatch_fails_closed(
    async_client,
    app_instance,
    monkeypatch,
    committed_chat_stream,
    caplog,
    field,
    commit_before_drop,
    attributed,
    request,
):
    from app.modules.proxy._service.http_bridge import zero_event_recovery

    if not attributed:
        request.getfixturevalue("ambiguous_disconnect_owner")

    await _install_bridge(async_client, monkeypatch, [])
    key_id, key_headers = await _chat_key(async_client)
    if not commit_before_drop:
        monkeypatch.setattr(proxy_api, "_CHAT_COMPLETIONS_STARTUP_ERROR_PROBE_SECONDS", 2.0)
    caplog.set_level("INFO", logger="app.modules.proxy.service")
    connection_ids = []
    frames = []
    peer = _ZeroEventLoopbackPeer(stall_handshakes=0)

    async def handshake(ws, request):
        connection_ids.append(ws.id)
        await peer.process_request(ws, request)

    async def disconnect(ws):
        try:
            frame = await asyncio.wait_for(ws.recv(), timeout=5)
        except ConnectionClosed:
            return
        frames.append(frame)
        if len(frames) != 1:
            await peer.send_success(ws, frame)
            return
        if commit_before_drop:
            await asyncio.wait_for(committed_chat_stream.wait(), timeout=5)
        ws.transport.abort()

    identity_matches = zero_event_recovery.zero_event_identity_matches

    def drift_candidate_identity(original, candidate):
        assert identity_matches(original, candidate)
        return identity_matches(original, replace(candidate, **{field: "fixture-mismatch"}))

    monkeypatch.setattr(zero_event_recovery, "zero_event_identity_matches", drift_candidate_identity)
    async with serve(disconnect, "127.0.0.1", 0, process_request=handshake) as server:
        _loopback_transport(monkeypatch, server.sockets[0].getsockname()[1])
        response = await asyncio.wait_for(
            _post_chat(async_client, "preserve-serial", stream=True, headers={**key_headers, **_ZERO_EVENT_HEADER}),
            timeout=10,
        )

    assert len(connection_ids) == 2  # Original and a prepared but unsent replacement.
    assert len(frames) == 1
    _assert_frame(frames[0], expect_lite=True)
    decision_rows = [record.message for record in caplog.records if "chat_bridge_zero_event_retry" in record.message]
    assert len(decision_rows) == 1, decision_rows
    assert "attempt=1 failure_kind=no_close_frame close_origin=none close_code=None" in decision_rows[0]
    assert "application_event_seen=False downstream_business_yielded=False" in decision_rows[0]
    assert "outcome=ineligible stop_reason=identity_mismatch" in decision_rows[0]
    assert await get_proxy_service_for_app(app_instance).drain_persistence_tasks(5)
    assert await _reservation_statuses(key_id) == ["released"]
    async with SessionLocal() as session:
        assert (await session.scalars(select(RequestLog.status).where(RequestLog.api_key_id == key_id))).all() == [
            "error"
        ]
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _chat_sse_objects(response)
    assert len(events) == 1, response.text
    expected_code = "websocket_no_close_frame" if attributed else "stream_incomplete"
    assert events[0]["error"]["code"] == expected_code, response.text
    assert "no close frame received or sent" in events[0]["error"]["message"]


@pytest.mark.parametrize("stop", ["deadline", "cancelled"])
async def test_zero_event_cleans_up_when_replacement_stops(
    async_client, app_instance, monkeypatch, committed_chat_stream, stop
):
    from app.modules.proxy._service.http_bridge import streaming

    first = _NoCloseAfterSendConnection(committed_chat_stream)
    connects = await _install_bridge(async_client, monkeypatch, [first.upstream_socket()])
    key_id, key_headers = await _chat_key(async_client)
    headers = {**key_headers, **_ZERO_EVENT_HEADER}
    if stop == "deadline":
        monkeypatch.setattr(streaming, "_http_bridge_request_budget_seconds", lambda _: 5)
        headers["X-Codex-LB-Zero-Event-Retry"] = "v=1; retries=1; initial-backoff-ms=10000"
        response = await _post_chat(async_client, "preserve-serial", stream=True, headers=headers)
        assert response.status_code == 200, response.text
        assert _chat_sse_objects(response)[-1]["error"]["code"] == "websocket_no_close_frame"
    else:
        backoff_started = asyncio.Event()
        service = get_proxy_service_for_app(app_instance)
        from app.core.openai.dispatch_recovery import ChatZeroEventRetry

        def backoff(self, index):
            assert first.closed
            backoff_started.set()
            return 2.0

        monkeypatch.setattr(ChatZeroEventRetry, "delay", backoff)
        request = asyncio.create_task(_post_chat(async_client, "preserve-serial", stream=True, headers=headers))
        try:
            await asyncio.wait_for(backoff_started.wait(), timeout=5)
        finally:
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        assert await service.drain_persistence_tasks(5)

    assert len(connects) == len(first.sent_text) == 1
    assert await get_proxy_service_for_app(app_instance).drain_persistence_tasks(5)
    assert await _reservation_statuses(key_id) == ["released"]
    async with SessionLocal() as session:
        assert (await session.scalars(select(RequestLog.status).where(RequestLog.api_key_id == key_id))).all() == [
            "error"
        ]


async def test_cancelled_zero_event_replacement_logs_cancelled_stop_reason(
    async_client, app_instance, monkeypatch, committed_chat_stream, caplog
):
    await _install_bridge(async_client, monkeypatch, [])
    key_id, key_headers = await _chat_key(async_client)
    caplog.set_level("INFO", logger="app.modules.proxy.service")
    replacement_dispatched = asyncio.Event()
    handshakes = []

    async def record_handshake(ws, request):
        assert "x-codex-lb-zero-event-retry" not in request.headers
        handshakes.append(ws)

    async def respond(ws):
        await ws.recv()
        if len(handshakes) == 1:
            await asyncio.wait_for(committed_chat_stream.wait(), timeout=5)
            ws.transport.abort()
            return
        replacement_dispatched.set()
        await ws.wait_closed()

    service = get_proxy_service_for_app(app_instance)
    async with serve(respond, "127.0.0.1", 0, process_request=record_handshake) as server:
        _loopback_transport(monkeypatch, server.sockets[0].getsockname()[1])
        request = asyncio.create_task(
            _post_chat(async_client, "preserve-serial", stream=True, headers={**key_headers, **_ZERO_EVENT_HEADER})
        )
        try:
            await asyncio.wait_for(replacement_dispatched.wait(), timeout=10)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        finally:
            if not request.done():
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
    assert len(handshakes) == 2
    assert await service.drain_persistence_tasks(5)
    decision_rows = [record.message for record in caplog.records if "chat_bridge_zero_event_retry" in record.message]
    assert len(decision_rows) == 2, decision_rows
    retry_row, final_row = decision_rows
    assert "outcome=retried" in retry_row
    assert "attempt=2" in final_row
    assert "outcome=cancelled" in final_row
    assert "stop_reason=cancelled" in final_row


@pytest.mark.parametrize("case", ["unmatched-output", "replacement-auth"])
async def test_zero_event_does_not_stack_replay(async_client, app_instance, monkeypatch, committed_chat_stream, case):
    class EarlyEventConnection(_NoCloseAfterSendConnection):
        delivered = False

        async def recv(self) -> str:
            await self.sent.wait()
            if not self.delivered:
                self.delivered = True
                return json.dumps(
                    {"type": "response.output_text.delta", "response_id": "resp_unmatched", "delta": "early"}
                )
            return await super().recv()

    class AuthRejectedConnection(_NoCloseAfterSendConnection):
        async def recv(self) -> str:
            await self.sent.wait()
            return json.dumps(
                {
                    "type": "error",
                    "error": {
                        "type": "authentication_error",
                        "code": "invalid_api_key",
                        "message": "fixture auth rejected",
                    },
                }
            )

    first = (EarlyEventConnection if case == "unmatched-output" else _NoCloseAfterSendConnection)(committed_chat_stream)
    replacement = AuthRejectedConnection(committed_chat_stream) if case == "replacement-auth" else None
    spare = _FakeBridgeUpstreamWebSocket()
    sockets = [first.upstream_socket()]
    if replacement is not None:
        sockets.append(replacement.upstream_socket())
    connects = await _install_bridge(async_client, monkeypatch, [*sockets, spare])

    async def keep_fixture_account(account, **kwargs):
        return account

    service = get_proxy_service_for_app(app_instance)
    monkeypatch.setattr(service, "_ensure_fresh_with_budget", keep_fixture_account)
    response = await _post_chat(async_client, None, stream=True, headers=_ZERO_EVENT_HEADER)
    assert len(connects) == (1 if replacement is None else 2)
    assert len(first.sent_text) == 1 and not spare.sent_text
    _assert_frame(first.sent_text[0], expect_lite=False)
    if replacement is not None:
        assert len(replacement.sent_text) == 1
        assert response.status_code == 200, response.text
        assert "error" in _chat_sse_objects(response)[-1]
    elif response.status_code == 502:
        # On a loaded worker the startup probe can consume the failure before
        # SSE commits. Both envelopes must preserve the terminal error.
        assert response.json()["error"]["code"] == "stream_incomplete"
    else:
        assert response.status_code == 200, response.text
        assert _chat_sse_objects(response)[-1]["error"]["code"] == "stream_incomplete"


async def _emit_stock_tool_response(ws, name):
    identifier = "resp_joint_tool"
    item = {"id": "fc_joint", "type": "function_call", "call_id": "call-stock-zero-event", "name": name}
    completed = {**item, "arguments": "{}", "status": "completed"}
    for event in (
        {"type": "response.created", "response": {"id": identifier}},
        {"type": "response.output_item.added", "output_index": 0, "item": {**item, "arguments": ""}},
        {"type": "response.function_call_arguments.delta", "item_id": item["id"], "output_index": 0, "delta": "{}"},
        {"type": "response.output_item.done", "output_index": 0, "item": completed},
        {"type": "response.completed", "response": {"id": identifier, "status": "completed", "output": [completed]}},
    ):
        await ws.send(json.dumps(event))


@pytest.mark.parametrize("mode", ["default", "keepalive", "disabled", "force-fence", "tool"])
async def test_stock_dsh_zero_event_joint(async_client, app_instance, monkeypatch, committed_chat_stream, caplog, mode):
    """Drive the real plugin and CLB in an isolated SDK/HTTP/WS fixture."""
    joint_script = os.environ.get("CLB_ZERO_EVENT_STOCK_JOINT_SCRIPT")
    if not joint_script:
        pytest.skip("set CLB_ZERO_EVENT_STOCK_JOINT_SCRIPT to the stock DSH joint runner")
    joint_script = Path(joint_script).resolve(strict=True)
    await _install_bridge(async_client, monkeypatch, [])
    # The stock SDK's first turn has no explicit prompt-cache key and the
    # Smart policy can elect raw transport. Select the existing WS policy.
    _install_proxy_settings(
        monkeypatch, app_settings=_make_app_settings(enabled=True), dashboard_settings=_make_dashboard_settings()
    )
    key_id, key_headers = await _chat_key(async_client)
    peer = _ZeroEventLoopbackPeer(stall_handshakes=0)
    frames = []
    requests = []
    account_headers = []
    downstream = bytearray()
    downstream_comment = asyncio.Event()
    if mode == "keepalive":
        settings = proxy_api.get_settings().model_copy(update={"sse_keepalive_interval_seconds": 0.01})
        monkeypatch.setattr(proxy_api, "get_settings", lambda: settings)
    caplog.set_level("INFO", logger="app.modules.proxy.service")

    async def handshake(ws, request):
        assert not any(
            name in request.headers for name in ("x-codex-lb-zero-event-retry", "x-codex-lb-dispatch-recovery")
        )
        account_headers.append(request.headers["chatgpt-account-id"])
        return await peer.process_request(ws, request)

    async def respond(ws):
        for _ in range(3):
            frame = await ws.recv()
            frames.append(frame)
            if len(frames) == 1:
                if mode == "keepalive":
                    await asyncio.wait_for(downstream_comment.wait(), timeout=5)
                else:
                    await asyncio.wait_for(committed_chat_stream.wait(), timeout=5)
                ws.transport.abort()
                return
            if mode == "tool" and len(frames) == 2:
                payload = json.loads(frame)
                bundle = payload["input"][0]
                tools = bundle.get("tools", payload.get("tools", []))
                tool = next(tool for tool in tools if tool["name"] == "working_directory")
                await _emit_stock_tool_response(ws, tool["name"])
                continue
            await peer.send_success(ws, frame)
            await ws.wait_closed()
            return

    async def app(scope, receive, send):
        async def capture(message):
            if message["type"] == "http.response.start":
                committed_chat_stream.set()
            if message["type"] == "http.response.body":
                body = message.get("body", b"")
                if mode == "keepalive" and not downstream_comment.is_set() and body:
                    assert body.startswith(b":"), body
                    downstream_comment.set()
                downstream.extend(body)
            await send(message)

        assert scope["type"] == "http" and scope["method"] == "POST" and scope["path"] == "/v1/chat/completions"
        requests.append(scope["headers"])
        await app_instance(scope, receive, capture)

    async with serve(respond, "127.0.0.1", 0, process_request=handshake) as upstream:
        _loopback_transport(monkeypatch, next(iter(upstream.sockets)).getsockname()[1])
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            assert port != 2455
            http = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", lifespan="off", log_level="error"))
            runner = asyncio.create_task(http.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(5):
                    while not http.started:
                        await asyncio.sleep(0.01)
                child = await asyncio.create_subprocess_exec(
                    "node",
                    str(joint_script),
                    f"http://127.0.0.1:{port}/v1",
                    "gpt-5.4",
                    "OK",
                    "completed" if mode in {"default", "keepalive", "tool"} else "error",
                    "2",
                    "100",
                    "default" if mode == "keepalive" else mode,
                    env={**os.environ, "CLB_JOINT_FIXTURE_KEY": key_headers["Authorization"].removeprefix("Bearer ")},
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                try:
                    output, _ = await asyncio.wait_for(child.communicate(), timeout=45)
                finally:
                    if child.returncode is None:
                        child.kill()
                        await child.wait()
                print(output.decode())
                assert child.returncode == 0, output.decode()
            finally:
                http.should_exit = True
                await runner

    retried = mode in {"default", "keepalive", "tool"}
    if mode == "keepalive":
        assert downstream_comment.is_set()
    assert len(requests) == (2 if mode == "tool" else 1)
    request_headers = requests[0]
    assert [v for k, v in request_headers if k == b"x-codex-lb-zero-event-retry"] == (
        [b"v=1; retries=1; initial-backoff-ms=1000"] if retried else []
    )
    assert [v for k, v in request_headers if k == b"x-codex-lb-pre-dispatch-retry"] == [
        b"v=1; retries=2; initial-backoff-ms=100"
    ]
    assert [v for k, v in request_headers if k == b"x-codex-lb-chat-instructions"] == [b"preserve-serial"]
    assert not any(k == b"x-codex-lb-dispatch-recovery" for k, _ in request_headers)
    assert len(frames) == (3 if mode == "tool" else 2 if retried else 1)
    if mode != "tool":
        assert peer.handshakes == len(frames)
    if retried:
        assert account_headers[0] == account_headers[1]
    for frame in map(json.loads, frames[:2]):
        assert frame["type"] == "response.create"
        assert frame["client_metadata"]["ws_request_header_x_openai_internal_codex_responses_lite"] == "true"
        assert frame.get("instructions", "") == ""
        assert frame["parallel_tool_calls"] is False
    if retried:
        assert frames[0] == frames[1]
        assert downstream.count(b"data: [DONE]") == (2 if mode == "tool" else 1)
        assert b'"content":"OK"' in downstream
        assert "failure_kind=no_close_frame" in caplog.text
        assert "outcome=succeeded" in caplog.text
    else:
        assert b'"code":"websocket_no_close_frame"' in downstream
    assert await get_proxy_service_for_app(app_instance).drain_persistence_tasks(5)
    async with SessionLocal() as session:
        statuses = (await session.scalars(select(RequestLog.status).where(RequestLog.api_key_id == key_id))).all()
    assert statuses == (["success"] * len(requests) if retried else ["error"])
    if mode == "tool":
        tool_outputs = [item for item in json.loads(frames[2])["input"] if item.get("type") == "function_call_output"]
        assert [item["call_id"] for item in tool_outputs] == ["call-stock-zero-event"]
    print(
        json.dumps(
            {
                "mode": mode,
                "posts": len(requests),
                "upstream_sends": len(frames),
                "done": downstream.count(b"data: [DONE]"),
                "rows": list(statuses),
            }
        )
    )


@pytest.mark.parametrize("case", ["business-text", "local-1011", "unknown-close", "upstream-502", "upstream-503"])
async def test_ineligible_sent_lite_stream_is_never_replaced(
    async_client, app_instance, monkeypatch, committed_chat_stream, caplog, case
):
    from websockets.frames import Close

    service = get_proxy_service_for_app(app_instance)
    fail_pending = service._fail_pending_websocket_requests
    business_yielded = []
    downstream_visible = asyncio.Event()

    async def record_pending_failure(**kwargs):
        business_yielded.extend(state.disconnect_output_yielded for state in kwargs["pending_requests"])
        return await fail_pending(**kwargs)

    monkeypatch.setattr(service, "_fail_pending_websocket_requests", record_pending_failure)

    class NegativeConnection(_NoCloseAfterSendConnection):
        events = 0

        async def recv(self):
            await self.sent.wait()
            if case != "business-text":
                await asyncio.wait_for(committed_chat_stream.wait(), timeout=5)
            self.events += 1
            if case == "business-text":
                if self.events == 1:
                    return json.dumps({"type": "response.created", "response": {"id": "resp_fixture"}})
                if self.events == 2:
                    return json.dumps({"type": "response.output_text.delta", "delta": "visible", "output_index": 0})
                await asyncio.wait_for(downstream_visible.wait(), timeout=5)
            elif case == "local-1011":
                if self.events == 1:
                    return json.dumps({"type": "response.created", "response": {"id": "resp_fixture"}})
                raise ConnectionClosedError(None, Close(1011, "keepalive ping timeout"))
            elif case != "unknown-close":
                return json.dumps(
                    {
                        "type": "error",
                        "status": int(case[-3:]),
                        "error": {
                            "type": "server_error",
                            "code": "fixture_upstream_error",
                            "message": "fixture failure",
                        },
                    }
                )
            raise ConnectionClosedError(None, None)

    class UnknownClose(_FakeBridgeUpstreamWebSocket):
        async def send_text(self, text):
            self.sent_text.append(text)
            await self._messages.put(
                UpstreamWebSocketMessage(
                    kind="text", text=json.dumps({"type": "response.created", "response": {"id": "resp_fixture"}})
                )
            )
            await self._messages.put(
                UpstreamWebSocketMessage(kind="error", error="no close frame received or sent", close_origin="unknown")
            )

        async def receive(self):
            message = await super().receive()
            await asyncio.wait_for(committed_chat_stream.wait(), timeout=5)
            return message

    spare = _FakeBridgeUpstreamWebSocket()
    if case == "unknown-close":
        first = upstream = UnknownClose()
    else:
        first = NegativeConnection(committed_chat_stream)
        upstream = first.upstream_socket()
    connects = await _install_bridge(async_client, monkeypatch, [upstream, spare])
    caplog.set_level("INFO", logger="app.modules.proxy.service")

    async def capture_visible(scope, receive, send):
        async def capture(message):
            await send(message)
            if b'"content":"visible"' in message.get("body", b""):
                downstream_visible.set()

        await app_instance(scope, receive, capture)

    if case == "business-text":
        async with AsyncClient(transport=ASGITransport(app=capture_visible), base_url="http://testserver") as client:
            response = await _post_chat(client, "preserve-serial", stream=True, headers=_ZERO_EVENT_HEADER)
        assert downstream_visible.is_set(), response.text
    else:
        response = await _post_chat(async_client, "preserve-serial", stream=True, headers=_ZERO_EVENT_HEADER)
    assert len(connects) == len(first.sent_text) == 1 and not spare.sent_text
    _assert_frame(first.sent_text[0], expect_lite=True)
    assert "outcome=retried" not in caplog.text
    terminal = _chat_sse_objects(response)[-1] if response.status_code == 200 else response.json()
    assert "error" in terminal
    if case == "local-1011":
        assert terminal["error"]["code"] == "upstream_websocket_liveness_timeout", response.text
    elif case == "unknown-close":
        assert terminal["error"]["code"] == "stream_incomplete", response.text
    if case == "business-text":
        assert response.status_code == 200
        assert '"content":"visible"' in response.text
        assert business_yielded == [True]
    assert await service.drain_persistence_tasks(5)
    async with SessionLocal() as session:
        assert (await session.scalars(select(RequestLog.status))).all() == ["error"]


@pytest.mark.parametrize(
    "failure", ["socket-close", "stream-lease", "dial", "setup-deadline", "disconnect", "send-cancel"]
)
async def test_zero_event_replacement_stop_paths(async_client, app_instance, monkeypatch, failure):
    from app.core.clients.proxy import ProxyResponseError
    from app.core.errors import openai_error
    from app.core.openai.dispatch_recovery import ChatZeroEventRetry
    from app.modules.proxy._service.http_bridge import streaming

    committed = asyncio.Event()
    disconnected = asyncio.Event()
    backoff_started = asyncio.Event()
    send_started = asyncio.Event()
    setup_cancelled = asyncio.Event()
    health_statuses = []
    first = _NoCloseAfterSendConnection(committed)

    async def fail_close(**kwargs):
        raise RuntimeError("fixture old socket close failed")

    if failure == "socket-close":
        first.close = fail_close

    class BlockedSend(_NoCloseAfterSendConnection):
        async def send(self, text):
            await super().send(text)
            send_started.set()
            await asyncio.Future()

        async def recv(self):
            await asyncio.Future()

    replacement = BlockedSend(committed) if failure == "send-cancel" else _FakeBridgeUpstreamWebSocket()
    replacement_socket = replacement.upstream_socket() if failure == "send-cancel" else replacement
    if failure == "dial":
        replacement_socket = ProxyResponseError(
            502,
            openai_error("upstream_unavailable", "fixture dial failure"),
            retryable_same_contract=True,
            failure_phase="connect",
        )
    connects = await _install_bridge(async_client, monkeypatch, [first.upstream_socket(), replacement_socket])
    key_id, key_headers = await _chat_key(async_client)
    headers = {"Authorization": key_headers["Authorization"], **_ZERO_EVENT_HEADER}
    service = get_proxy_service_for_app(app_instance)
    monkeypatch.setattr(proxy_api, "_CHAT_COMPLETIONS_STARTUP_ERROR_PROBE_SECONDS", 0.001)

    if failure == "stream-lease":
        release_attempt = service._release_failed_websocket_attempt_ownership

        async def fail_stream_lease(state, gate):
            if state.zero_event_retry_allowed:
                state.websocket_stream_lease = object()
                release_lease = service._load_balancer.release_account_lease

                async def fail_marker(lease):
                    if lease is state_lease:
                        raise RuntimeError("fixture stream lease release failed")
                    await release_lease(lease)

                state_lease = state.websocket_stream_lease
                with monkeypatch.context() as scoped:
                    scoped.setattr(service._load_balancer, "release_account_lease", fail_marker)
                    return await release_attempt(state, gate)
            return await release_attempt(state, gate)

        monkeypatch.setattr(service, "_release_failed_websocket_attempt_ownership", fail_stream_lease)
    elif failure == "dial":

        async def record_backoff(account):
            health_statuses.extend(await _reservation_statuses(key_id))

        monkeypatch.setattr(service._load_balancer, "record_error_backoff", record_backoff)
    elif failure == "setup-deadline":
        submit = service._submit_http_bridge_request
        monkeypatch.setattr(streaming, "_http_bridge_request_budget_seconds", lambda _: 2)

        async def block_replacement_submit(*args, **kwargs):
            if kwargs["request_state"].is_zero_event_replacement:
                try:
                    await asyncio.Future()
                finally:
                    setup_cancelled.set()
            return await submit(*args, **kwargs)

        monkeypatch.setattr(service, "_submit_http_bridge_request", block_replacement_submit)
    elif failure == "disconnect":

        def backoff(self, index):
            backoff_started.set()
            return 30.0

        monkeypatch.setattr(ChatZeroEventRetry, "delay", backoff)
    elif failure == "send-cancel":
        cleanup = service._cleanup_http_bridge_submit_interruption

        async def fail_after_cleanup(session, *, request_state, **kwargs):
            await cleanup(session, request_state=request_state, **kwargs)
            if request_state.is_zero_event_replacement:
                raise RuntimeError("fixture physical cleanup failed after dequeue")

        monkeypatch.setattr(service, "_cleanup_http_bridge_submit_interruption", fail_after_cleanup)

    async def transport_app(scope, receive, send):
        scope["asgi"] = {"version": "3.0", "spec_version": "2.4"}
        body_read = False
        ended = False

        async def receive_disconnect():
            nonlocal body_read
            if not body_read:
                message = await receive()
                body_read = not message.get("more_body", False)
                return message
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def capture(message):
            nonlocal ended
            await send(message)
            if message["type"] == "http.response.start":
                committed.set()
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                ended = True

        await app_instance(scope, receive_disconnect, capture)
        if not ended:
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async with AsyncClient(transport=ASGITransport(app=transport_app), base_url="http://testserver") as client:
        request = asyncio.create_task(_post_chat(client, "preserve-serial", stream=True, headers=headers))
        try:
            if failure == "disconnect":
                await asyncio.wait_for(backoff_started.wait(), timeout=5)
                disconnected.set()
            elif failure == "send-cancel":
                await asyncio.wait_for(send_started.wait(), timeout=5)
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            if failure != "send-cancel":
                response = await asyncio.wait_for(request, timeout=3)
                assert response.status_code == 200, response.text
                if failure != "disconnect":
                    assert _chat_sse_objects(response)[-1]["error"]["code"] == "websocket_no_close_frame"
        finally:
            if not request.done():
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)

    assert len(first.sent_text) == 1
    assert len(connects) == (2 if failure in {"dial", "setup-deadline", "send-cancel"} else 1)
    assert len(replacement.sent_text) == (1 if failure == "send-cancel" else 0)
    if failure == "dial":
        assert connects[0] == connects[1]
        assert health_statuses == ["released"]
    if failure == "setup-deadline":
        assert setup_cancelled.is_set()
    assert await service.drain_persistence_tasks(5)
    assert await _reservation_statuses(key_id) == ["released"]


@pytest.mark.parametrize("before_send", [False, True])
async def test_zero_event_disconnect_during_startup_probe(async_client, app_instance, monkeypatch, before_send):
    # Start with a quiet sent attempt while the HTTP startup probe is still
    # running. The ASGI disconnect is ready before the typed upstream failure.
    disconnect_ready = asyncio.Event()
    disconnect_received = asyncio.Event()
    response_started = asyncio.Event()
    if before_send:
        disconnect_ready.set()

    class StartupClose(_NoCloseAfterSendConnection):
        async def send(self, text):
            await super().send(text)
            disconnect_ready.set()

    first = StartupClose(disconnect_ready)
    spare = _FakeBridgeUpstreamWebSocket()
    connects = await _install_bridge(async_client, monkeypatch, [first.upstream_socket(), spare])
    key_id, key_headers = await _chat_key(async_client)
    headers = {"Authorization": key_headers["Authorization"], **_ZERO_EVENT_HEADER}
    service = get_proxy_service_for_app(app_instance)
    monkeypatch.setattr(proxy_api, "_CHAT_COMPLETIONS_STARTUP_ERROR_PROBE_SECONDS", 5)

    async def transport_app(scope, receive, send):
        scope["asgi"] = {"version": "3.0", "spec_version": "2.4"}
        body_read = False
        ended = False

        async def receive_disconnect():
            nonlocal body_read
            if not body_read:
                message = await receive()
                body_read = not message.get("more_body", False)
                return message
            await disconnect_ready.wait()
            disconnect_received.set()
            return {"type": "http.disconnect"}

        async def capture(message):
            nonlocal ended
            if message["type"] == "http.response.start":
                response_started.set()
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                ended = True
            await send(message)

        await app_instance(scope, receive_disconnect, capture)
        # HTTPX is an in-process collector; a disconnected peer needs no
        # response, so complete only the collector if the app sent nothing.
        if not response_started.is_set():
            await send({"type": "http.response.start", "status": 499, "headers": []})
        if not ended:
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async with AsyncClient(transport=ASGITransport(app=transport_app), base_url="http://testserver") as client:
        await asyncio.wait_for(_post_chat(client, "preserve-serial", stream=True, headers=headers), timeout=8)

    assert disconnect_received.is_set()
    assert len(connects) == len(first.sent_text) == (0 if before_send else 1)
    assert not spare.sent_text
    assert not response_started.is_set()
    assert await service.drain_persistence_tasks(5)
    assert await _reservation_statuses(key_id) == ["released"]
