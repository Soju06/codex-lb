from __future__ import annotations

import asyncio
import json
from collections import deque
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import anyio
import pytest

from app.core.clients.proxy_websocket import UpstreamWebSocketMessage
from app.core.clock import REAL_CLOCK, REAL_SCHEDULER
from app.core.config.settings import Settings
from app.modules.proxy import service as proxy_service
from app.modules.proxy._service.http_bridge.request_submit import _HTTPBridgeLiveEventQueue
from tests.simulation.virtual_time import VirtualClock, VirtualScheduler

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize("virtual", [False, True])
async def test_full_live_queue_does_not_block_healthy_sibling(
    monkeypatch: pytest.MonkeyPatch,
    virtual: bool,
) -> None:
    clock = VirtualClock(monotonic_value=100.0) if virtual else REAL_CLOCK
    scheduler = VirtualScheduler(clock) if isinstance(clock, VirtualClock) else REAL_SCHEDULER
    service = proxy_service.ProxyService(cast(Any, nullcontext()), clock=clock, scheduler=scheduler)
    settings = Settings(
        http_responses_session_bridge_enabled=True,
        http_responses_session_bridge_request_budget_seconds=60.0,
        stream_idle_timeout_seconds=60.0,
    )
    monkeypatch.setattr(proxy_service, "get_settings", lambda: settings)
    monkeypatch.setattr(service, "_retry_http_bridge_precreated_request", AsyncMock(return_value=False))
    monkeypatch.setattr(service, "_handle_stream_error", AsyncMock())
    monkeypatch.setattr(service, "_write_request_log", AsyncMock())
    monkeypatch.setattr(service, "_retire_stale_pending_http_bridge_session", AsyncMock())
    monkeypatch.setattr(service, "_retire_http_bridge_after_drain_if_ready", AsyncMock(return_value=False))

    frames: asyncio.Queue[UpstreamWebSocketMessage] = asyncio.Queue()
    upstream = SimpleNamespace(receive=frames.get, close=AsyncMock())
    paused_queue = _HTTPBridgeLiveEventQueue(
        maxsize=0, max_bytes=len("buffered-onebuffered-two"), revoked=asyncio.Event(), scheduler=scheduler
    )
    paused_queue.put_nowait("buffered-one")
    paused_queue.put_nowait("buffered-two")
    sibling_queue: asyncio.Queue[str | None] = asyncio.Queue()
    now = clock.monotonic()
    paused = proxy_service._WebSocketRequestState(
        request_id="paused",
        model="gpt-5.5",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=now,
        transport="http",
        response_id="resp-paused",
        event_queue=paused_queue,
        event_queue_revoked=paused_queue.revoked,
        event_queue_consumer_started=True,
        bridge_request_deadline=now + 60.0,
        skip_request_log=True,
    )
    sibling = proxy_service._WebSocketRequestState(
        request_id="sibling",
        model="gpt-5.5",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=now,
        transport="http",
        response_id="resp-sibling",
        event_queue=sibling_queue,
        event_queue_consumer_started=True,
        skip_request_log=True,
    )
    session = proxy_service._HTTPBridgeSession(
        key=proxy_service._HTTPBridgeSessionKey("session_header", "deadline-test", None),
        headers={},
        affinity=proxy_service._AffinityPolicy(key="deadline-test", kind=proxy_service.StickySessionKind.CODEX_SESSION),
        request_model="gpt-5.5",
        account=cast(Any, SimpleNamespace(id="acc-deadline", chatgpt_account_id=None)),
        upstream=cast(Any, upstream),
        upstream_control=proxy_service._WebSocketUpstreamControl(),
        pending_requests=deque([paused, sibling]),
        pending_lock=anyio.Lock(),
        response_create_gate=asyncio.Semaphore(1),
        queued_request_count=2,
        last_used_at=now,
        idle_ttl_seconds=60.0,
    )
    frames.put_nowait(
        UpstreamWebSocketMessage(
            kind="text",
            text=json.dumps({"type": "response.output_text.delta", "response_id": "resp-paused", "delta": "x"}),
        )
    )
    frames.put_nowait(
        UpstreamWebSocketMessage(
            kind="text",
            text=json.dumps({"type": "response.completed", "response": {"id": "resp-sibling", "status": "completed"}}),
        )
    )
    reader = scheduler.create_task(service._relay_http_bridge_upstream_messages(session))
    try:
        if isinstance(scheduler, VirtualScheduler):
            await scheduler.advance(0)
        terminal = await asyncio.wait_for(sibling_queue.get(), timeout=0.2)
        assert terminal is not None
        assert "response.completed" in terminal
        assert await asyncio.wait_for(sibling_queue.get(), timeout=0.1) is None
        assert paused_queue.revoked.is_set()
        assert paused_queue.get_nowait() == "buffered-one"
        assert paused_queue.get_nowait() == "buffered-two"
        failure = paused_queue.get_nowait()
        assert failure is not None and "upstream_unavailable" in failure
        assert paused_queue.get_nowait() is None
        assert paused_queue.queued_bytes == 0
        assert not session.closed
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        paused_queue.discard()
