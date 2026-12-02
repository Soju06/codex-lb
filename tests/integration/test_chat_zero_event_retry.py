import pytest

from app.modules.proxy._service.http_bridge import upstream_events
from tests.integration.test_chat_lite_bridge import _chat_sse_objects, _install_bridge, _post_chat
from tests.integration.test_http_responses_bridge import (
    _cleanup_http_bridge_sessions,  # noqa: F401
    _ReasoningThenAbruptCloseUpstreamWebSocket,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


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
