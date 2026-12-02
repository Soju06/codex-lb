import asyncio
import json
import time
from collections import deque
from dataclasses import replace
from types import SimpleNamespace
from typing import cast

import anyio
import pytest
from sqlalchemy import select
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosedError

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
def committed_chat_stream(monkeypatch):
    monkeypatch.setattr(proxy_api, "_CHAT_COMPLETIONS_STARTUP_ERROR_PROBE_SECONDS", 0.001)
    # Keep the first upstream result behind the startup probe so failure must
    # be delivered through the committed Chat stream rather than HTTP startup.
    return 0.04


class _NoCloseAfterSendConnection:
    def __init__(self, close_delay: float) -> None:
        self.sent_text: list[str] = []
        self.sent = asyncio.Event()
        self.closed = False
        self.close_delay = close_delay

    async def send(self, text: str) -> None:
        self.sent_text.append(text)
        self.sent.set()

    async def recv(self) -> str:
        await self.sent.wait()
        await asyncio.sleep(self.close_delay)
        raise ConnectionClosedError(None, None)

    async def close(self, **kwargs) -> None:
        self.closed = True

    def upstream_socket(self) -> WebsocketsUpstreamWebSocket:
        return WebsocketsUpstreamWebSocket(cast(ClientConnection, self))


@pytest.mark.parametrize(("replacement_succeeds", "peer_1011"), [(True, False), (False, False), (True, True)])
async def test_lite_no_close_frame_retries_once(
    async_client, app_instance, monkeypatch, replacement_succeeds, committed_chat_stream, peer_1011, caplog
):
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
    peer = _LoopbackPeer(stall_handshakes=0)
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
            await asyncio.sleep(committed_chat_stream)
            # Abruptly end the real TCP connection without a close frame or
            # any application event. The production connector decodes it.
            if peer_1011:
                await ws.close(code=1011, reason="keepalive ping timeout")
            else:
                ws.transport.abort()
        else:

            async def messages():
                yield frame

            class Replacement:
                def __aiter__(self):
                    return messages()

                async def send(self, message):
                    await ws.send(message)

            await peer.respond(Replacement())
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
        assert events[-1]["error"]["code"] == "stream_incomplete"
    assert await get_proxy_service_for_app(app_instance).drain_persistence_tasks(5)
    assert await _reservation_statuses(key_id) == ["finalized" if replacement_succeeds else "released"]
    async with SessionLocal() as session:
        assert (await session.scalars(select(RequestLog.status).where(RequestLog.api_key_id == key_id))).all() == [
            "success" if replacement_succeeds else "error"
        ]


async def test_identity_mismatch_fails_closed(async_client, app_instance, monkeypatch, committed_chat_stream):
    from app.modules.proxy._service.http_bridge import zero_event_recovery

    first = _NoCloseAfterSendConnection(committed_chat_stream)
    replacement = _FakeBridgeUpstreamWebSocket()
    await _install_bridge(async_client, monkeypatch, [first.upstream_socket(), replacement])
    checks = []

    def reject_identity(original, candidate):
        checks.append((original, candidate))
        return False

    monkeypatch.setattr(zero_event_recovery, "zero_event_identity_matches", reject_identity)
    response = await _post_chat(async_client, "preserve-serial", stream=True, headers=_ZERO_EVENT_HEADER)
    assert checks and checks[-1][0] is not None
    assert len(first.sent_text) == 1 and not replacement.sent_text
    assert response.status_code == 200, response.text
    assert _chat_sse_objects(response)[-1]["error"]["code"] == "stream_incomplete"
    assert await get_proxy_service_for_app(app_instance).drain_persistence_tasks(5)
    async with SessionLocal() as session:
        assert (await session.scalars(select(RequestLog.status))).all() == ["error"]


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
        assert _chat_sse_objects(response)[-1]["error"]["code"] == "stream_incomplete"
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
            await asyncio.sleep(committed_chat_stream)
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
    assert response.status_code == 200, response.text
    assert len(connects) == (1 if replacement is None else 2)
    assert len(first.sent_text) == 1 and not spare.sent_text
    _assert_frame(first.sent_text[0], expect_lite=False)
    if replacement is not None:
        assert len(replacement.sent_text) == 1
    assert "error" in _chat_sse_objects(response)[-1]
