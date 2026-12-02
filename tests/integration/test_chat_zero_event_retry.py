import asyncio
import json
import time
from collections import deque
from dataclasses import replace

import anyio
import pytest
from sqlalchemy import select

from app.core.clients.proxy_websocket import UpstreamWebSocketMessage
from app.core.openai.parsing import parse_sse_event_payload
from app.core.utils.sse import parse_sse_data_json
from app.db.models import ApiKeyUsageReservation, RequestLog
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import ApiKeysService
from app.modules.proxy._service.http_bridge import upstream_events
from app.modules.proxy._service.http_bridge.zero_event_recovery import (
    ZeroEventAttemptEvidence,
    ZeroEventFailureKind,
    classify_zero_event_failure,
    is_zero_event_retry_eligible,
)
from app.modules.proxy._service.support import _WebSocketRequestState, _WebSocketUpstreamControl
from tests.integration.test_chat_lite_bridge import _chat_sse_objects, _install_bridge, _post_chat
from tests.integration.test_http_responses_bridge import (
    _cleanup_http_bridge_sessions,  # noqa: F401
    _FakeBridgeUpstreamWebSocket,
    _get_account,
    _import_account,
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
        "deny",
        "peer-1011",
        "cancelled",
        "cancelled-after-handoff",
        "expired",
        "no-budget",
        "application-event",
        "business-output",
        "not-sent",
        "accepted",
        "generic-error",
        "local-watchdog",
        "unknown-close",
    ],
)
async def test_zero_event_handoff_precedes_logical_settlement(async_client, app_instance, monkeypatch, decision):
    account_id = await _import_account(async_client, "acc_zero_event_ordering", "ordering@example.com")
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
            order.append("eof" if item is None else "terminal")
            await super().put(item)

    async def snapshot():
        assert await service.drain_persistence_tasks(5)
        async with SessionLocal() as session:
            reservation_status = await session.scalar(
                select(ApiKeyUsageReservation.status).where(ApiKeyUsageReservation.id == reservation.reservation_id)
            )
            rows = await session.scalars(select(RequestLog.status).where(RequestLog.api_key_id == key.id))
            return reservation_status, list(rows)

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
        bridge_request_deadline=time.monotonic() + 30,
        zero_event_retry_allowed=True,
        zero_event_close_origin="none",
    )
    first.zero_event_settlement = future
    error_code = "stream_incomplete"
    error_message = "Upstream websocket closed before response.completed: no close frame received or sent"
    if decision == "peer-1011":
        first.zero_event_close_origin = "peer"
        first.zero_event_close_code = 1011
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
    settled = await service._fail_pending_websocket_requests(
        account=account,
        account_id_value=account_id,
        pending_requests=deque([first]),
        pending_lock=anyio.Lock(),
        error_code=error_code,
        error_message=error_message,
        api_key=key,
        penalize_account=False,
    )
    if decision not in {"allow", "deny", "peer-1011", "cancelled-after-handoff"}:
        assert settled
        assert not first.zero_event_pending_settlement
        assert future.cancelled()
        assert order == ["release", "terminal", "eof", "row_error"]
        assert await snapshot() == ("released", ["error"])
        return

    assert not settled  # The reader must not signal account health before logical settlement.
    assert order == []
    assert queue.empty()
    assert await snapshot() == ("reserved", [])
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

    replacement = _FakeBridgeUpstreamWebSocket()
    order.append("replacement")
    await replacement.send_text('{"type":"response.create"}')
    await replacement.receive()  # response.created
    completed = await replacement.receive()
    payload = json.loads(completed.text)
    assert payload["type"] == "response.completed"
    order.append("terminal_success")
    event = parse_sse_event_payload(payload)
    assert event is not None
    await service._finalize_websocket_request_state(
        replace(first, request_id="replacement-attempt", zero_event_retry_allowed=False),
        account=account,
        account_id_value=account_id,
        event=event,
        event_type="response.completed",
        payload=payload,
        api_key=key,
        upstream_control=_WebSocketUpstreamControl(),
        response_create_gate=asyncio.Semaphore(1),
    )
    assert order == ["evidence", "replacement", "terminal_success", "settle_success", "row_success"]
    assert queue.empty()
    assert await snapshot() == ("finalized", ["success"])
