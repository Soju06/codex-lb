import pytest

from app.core.clients.proxy_websocket import UpstreamWebSocketMessage
from app.modules.proxy._service.http_bridge import upstream_events
from app.modules.proxy._service.http_bridge.zero_event_recovery import (
    ZeroEventAttemptEvidence,
    ZeroEventFailureKind,
    classify_zero_event_failure,
    is_zero_event_retry_eligible,
)
from tests.integration.test_chat_lite_bridge import _chat_sse_objects, _install_bridge, _post_chat
from tests.integration.test_http_responses_bridge import (
    _cleanup_http_bridge_sessions,  # noqa: F401
    _FakeBridgeUpstreamWebSocket,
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
