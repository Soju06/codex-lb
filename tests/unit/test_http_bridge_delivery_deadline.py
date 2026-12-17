from __future__ import annotations

import asyncio

import pytest

from app.core.utils.sse import parse_sse_data_json
from app.modules.proxy import service as proxy_service
from app.modules.proxy._service.http_bridge.request_submit import (
    _HTTPBridgeLiveEventQueue,
    _HTTPBridgeLiveEventQueueByteBudget,
)
from app.modules.proxy._service.http_bridge.streaming import (
    _HTTPBridgeLiveEventQueueBudgetExceeded,
    _next_http_bridge_event_block,
)
from app.modules.proxy._service.http_bridge.upstream_events import _enqueue_http_bridge_event
from tests.simulation.virtual_time import VirtualClock, VirtualScheduler

pytestmark = pytest.mark.unit


def _state(queue: _HTTPBridgeLiveEventQueue, deadline: float) -> proxy_service._WebSocketRequestState:
    return proxy_service._WebSocketRequestState(
        request_id="deadline",
        response_id="resp-deadline",
        model="gpt-5.4",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=100.0,
        event_queue=queue,
        event_queue_revoked=queue.revoked,
        event_queue_consumer_started=True,
        bridge_request_deadline=deadline,
        transport="http",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("full", [False, True])
async def test_expired_payload_latches_failure_after_terminal_is_consumed(full: bool) -> None:
    clock = VirtualClock(monotonic_value=100.0)
    scheduler = VirtualScheduler(clock)
    budget = _HTTPBridgeLiveEventQueueByteBudget(max_bytes=4096)
    queue = _HTTPBridgeLiveEventQueue(maxsize=2, revoked=asyncio.Event(), byte_budget=budget, scheduler=scheduler)
    state = _state(queue, 100.0)
    if full:
        queue.put_nowait("one")
        queue.put_nowait("two")
    assert not await _enqueue_http_bridge_event(state, queue, "lost", scheduler=scheduler, clock=clock)
    if full:
        assert await queue.get() == "one"
        assert await queue.get() == "two"
    failure_block = await queue.get()
    assert failure_block is not None
    failure = parse_sse_data_json(failure_block)
    assert failure is not None
    assert failure["type"] == "response.failed"
    failure_response = failure["response"]
    assert isinstance(failure_response, dict)
    failure_error = failure_response["error"]
    assert isinstance(failure_error, dict)
    assert failure_error["code"] == "request_timeout"
    assert await queue.get() is None
    assert not await _enqueue_http_bridge_event(
        state, queue, 'data: {"type":"response.completed"}\n\n', terminal=True, scheduler=scheduler, clock=clock
    )
    assert await queue.get() is None
    queue.discard()
    assert budget.used_bytes == 0
    assert scheduler.pending_timers == 0
    assert not scheduler.owned_tasks


@pytest.mark.asyncio
async def test_full_live_queue_keeps_accepted_completion_and_eos() -> None:
    clock = VirtualClock(monotonic_value=100.0)
    scheduler = VirtualScheduler(clock)
    queue = _HTTPBridgeLiveEventQueue(maxsize=1, revoked=asyncio.Event(), scheduler=scheduler)
    state = _state(queue, 101.0)
    prefix = 'data: {"type":"response.output_text.delta"}\n\n'
    queue.put_nowait(prefix)
    completed = 'data: {"type":"response.completed"}\n\n'
    assert await _enqueue_http_bridge_event(state, queue, completed, terminal=True, scheduler=scheduler, clock=clock)
    assert await queue.get() == prefix
    assert await queue.get() == completed
    assert await queue.get() is None
    queue.discard()
    await scheduler.drain()


@pytest.mark.asyncio
async def test_preconsumer_terminal_checks_deadline_unless_queue_already_revoked() -> None:
    clock = VirtualClock(monotonic_value=100.0)
    scheduler = VirtualScheduler(clock)
    budget = _HTTPBridgeLiveEventQueueByteBudget(max_bytes=4096)

    # Unrevoked pre-consumer queue rejects a late completion past the request deadline.
    unrevoked_queue = _HTTPBridgeLiveEventQueue(
        maxsize=2, revoked=asyncio.Event(), byte_budget=budget, scheduler=scheduler
    )
    unrevoked_state = _state(unrevoked_queue, 100.0)
    unrevoked_state.event_queue_consumer_started = False
    assert not await _enqueue_http_bridge_event(
        unrevoked_state,
        unrevoked_queue,
        'data: {"type":"response.completed"}\n\n',
        terminal=True,
        scheduler=scheduler,
        clock=clock,
    )
    failure_block = unrevoked_queue.get_nowait()
    assert failure_block is not None
    failure = parse_sse_data_json(failure_block)
    assert failure is not None
    assert failure["type"] == "response.failed"
    failure_response = failure["response"]
    assert isinstance(failure_response, dict)
    failure_error = failure_response["error"]
    assert isinstance(failure_error, dict)
    assert failure_error["code"] == "request_timeout"
    assert unrevoked_queue.get_nowait() is None
    unrevoked_queue.discard()

    # Already-revoked pre-consumer queue preserves the already-selected terminal payload.
    revoked_queue = _HTTPBridgeLiveEventQueue(
        maxsize=2, revoked=asyncio.Event(), byte_budget=budget, scheduler=scheduler
    )
    revoked_queue.revoked.set()
    revoked_state = _state(revoked_queue, 100.0)
    revoked_state.event_queue_consumer_started = False
    selected_terminal = (
        'data: {"type":"response.failed","response":{"id":"resp-deadline",'
        '"error":{"code":"upstream_websocket_liveness_timeout"}}}\n\n'
    )
    assert await _enqueue_http_bridge_event(
        revoked_state,
        revoked_queue,
        selected_terminal,
        terminal=True,
        scheduler=scheduler,
        clock=clock,
    )
    assert revoked_queue.get_nowait() == selected_terminal
    assert revoked_queue.get_nowait() is None
    revoked_queue.discard()
    assert budget.used_bytes == 0
    await scheduler.drain()
    assert scheduler.pending_timers == 0
    assert all(task.done() for task in scheduler.owned_tasks)


@pytest.mark.asyncio
async def test_deadline_failure_that_cannot_fit_budget_still_fails_closed() -> None:
    clock = VirtualClock(monotonic_value=100.0)
    budget = _HTTPBridgeLiveEventQueueByteBudget(max_bytes=3)
    queue = _HTTPBridgeLiveEventQueue(maxsize=2, revoked=asyncio.Event(), byte_budget=budget)
    queue.put_nowait("one")
    state = _state(queue, 99.0)
    assert not await _enqueue_http_bridge_event(state, queue, "lost", clock=clock)
    assert await _next_http_bridge_event_block(queue, timeout=None) == "one"
    with pytest.raises(_HTTPBridgeLiveEventQueueBudgetExceeded):
        await _next_http_bridge_event_block(queue, timeout=None)
    assert not queue.enqueue_terminal_event_nowait('data: {"type":"response.completed"}\n\n')
    queue.discard()
    assert budget.used_bytes == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer_started", [False, True])
async def test_finalize_claimed_websocket_requests_honors_expired_deadline_regardless_of_consumer_start(
    consumer_started: bool,
) -> None:
    from contextlib import nullcontext
    from typing import Any, cast

    import anyio

    clock = VirtualClock(monotonic_value=100.0)
    scheduler = VirtualScheduler(clock)
    service = proxy_service.ProxyService(cast(Any, nullcontext()), clock=clock, scheduler=scheduler)
    budget = _HTTPBridgeLiveEventQueueByteBudget(max_bytes=4096)
    queue = _HTTPBridgeLiveEventQueue(maxsize=2, revoked=asyncio.Event(), byte_budget=budget, scheduler=scheduler)
    request_state = _state(queue, 100.0)
    request_state.event_queue_consumer_started = consumer_started
    request_state.skip_request_log = True

    await service._finalize_claimed_websocket_requests(
        account=None,
        account_id_value=None,
        remaining=[request_state],
        pending_lock=anyio.Lock(),
        error_code="stream_incomplete",
        error_message="Upstream websocket closed before response.completed",
        api_key=None,
        websocket=None,
        client_send_lock=None,
        response_create_gate=None,
        downstream_activity=None,
        status="error",
        penalize_account=False,
        suppress_sequenced_downstream_errors=False,
    )

    failure_block = queue.get_nowait()
    assert failure_block is not None
    failure = parse_sse_data_json(failure_block)
    assert failure is not None
    assert failure["type"] == "response.failed"
    failure_response = failure["response"]
    assert isinstance(failure_response, dict)
    failure_error = failure_response["error"]
    assert isinstance(failure_error, dict)
    assert failure_error["code"] == "request_timeout"
    assert queue.get_nowait() is None
    queue.discard()
    assert budget.used_bytes == 0
    await scheduler.drain()


@pytest.mark.asyncio
async def test_overflow_releases_downstream_credits_while_retaining_upstream_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from collections import deque
    from contextlib import nullcontext
    from types import SimpleNamespace
    from typing import Any, cast
    from unittest.mock import AsyncMock

    import anyio

    from app.core.config.settings import Settings
    from app.modules.proxy._service.support import _clear_websocket_deferred_reasoning_downstream_texts

    clock = VirtualClock(monotonic_value=100.0)
    scheduler = VirtualScheduler(clock)
    service = proxy_service.ProxyService(cast(Any, nullcontext()), clock=clock, scheduler=scheduler)
    settings = Settings(
        http_responses_session_bridge_enabled=True,
        http_responses_session_bridge_request_budget_seconds=60.0,
        stream_idle_timeout_seconds=60.0,
    )
    monkeypatch.setattr(proxy_service, "get_settings", lambda: settings)
    monkeypatch.setattr(service, "_http_bridge_precreated_retry_cooldown_seconds", AsyncMock(return_value=0.0))
    settled_calls: list[tuple[str, str]] = []
    released_calls: list[str] = []

    async def fake_settle(_api_key: Any, reservation: Any, settlement: Any, _req_id: Any, **_kw: Any) -> bool:
        if reservation is not None:
            settled_calls.append((reservation.reservation_id, settlement.status))
        return True

    async def fake_release(req_state: Any) -> None:
        if req_state.api_key_reservation is not None:
            released_calls.append(req_state.api_key_reservation.reservation_id)

    async def fake_finalize(rs: Any, **_kw: Any) -> None:
        await fake_settle(None, rs.api_key_reservation, SimpleNamespace(status="success"), rs.request_id)
        rs.api_key_reservation = None

    monkeypatch.setattr(service, "_settle_stream_api_key_usage", fake_settle)
    monkeypatch.setattr(service, "_release_websocket_request_state_reservation", fake_release)
    monkeypatch.setattr(service, "_finalize_websocket_request_state", fake_finalize)

    budget = _HTTPBridgeLiveEventQueueByteBudget(max_bytes=512)
    queue = _HTTPBridgeLiveEventQueue(
        maxsize=0,
        max_bytes=64,
        revoked=asyncio.Event(),
        byte_budget=budget,
        scheduler=scheduler,
    )
    reservation = proxy_service.ApiKeyUsageReservationData(
        reservation_id="res-overflow", key_id="key-1", model="gpt-5.4"
    )
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-overflow",
        response_id="resp-overflow",
        model="gpt-5.4",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=reservation,
        started_at=100.0,
        event_queue=queue,
        event_queue_revoked=queue.revoked,
        awaiting_response_created=False,
        transport="http",
        skip_request_log=True,
    )
    session = proxy_service._HTTPBridgeSession(
        key=proxy_service._HTTPBridgeSessionKey("session_header", "overflow-owner", None),
        headers={},
        affinity=proxy_service._AffinityPolicy(
            key="overflow-owner", kind=proxy_service.StickySessionKind.CODEX_SESSION
        ),
        request_model="gpt-5.4",
        account=cast(Any, SimpleNamespace(id="acc-overflow", chatgpt_account_id=None)),
        upstream=cast(Any, SimpleNamespace(close=AsyncMock())),
        upstream_control=proxy_service._WebSocketUpstreamControl(),
        pending_requests=deque([request_state]),
        pending_lock=anyio.Lock(),
        response_create_gate=asyncio.Semaphore(1),
        queued_request_count=1,
        last_used_at=100.0,
        idle_ttl_seconds=60.0,
    )

    async def fake_submit(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(service, "_submit_http_bridge_request", fake_submit)

    queue.put_nowait('data: {"type":"response.created","response":{"id":"resp-overflow"}}\n\n'[:60])
    # Overflow via oversized delta before upstream terminal arrives.
    assert not await _enqueue_http_bridge_event(
        request_state,
        queue,
        'data: {"type":"response.output_text.delta","delta":"' + ("x" * 100) + '"}\n\n',
        scheduler=scheduler,
        clock=clock,
    )

    stream = service._stream_http_bridge_session_events(
        session,
        request_state=request_state,
        text_data="{}",
        queue_limit=8,
        propagate_http_errors=False,
        downstream_turn_state=None,
    )
    events = [block async for block in stream]
    await stream.aclose()

    assert len(events) == 2
    assert "upstream_unavailable" in events[1]
    assert budget.used_bytes == 0
    assert request_state.event_queue is None
    # Upstream ownership must still be intact waiting for upstream terminal.
    assert request_state in session.pending_requests
    assert session.queued_request_count == 1
    assert request_state.draining_until_terminal is False
    assert not session.closed
    assert not session.upstream_control.retire_after_drain
    assert request_state.api_key_reservation is reservation
    assert released_calls == []

    # Now upstream terminal arrives and settles normally.
    await service._process_http_bridge_upstream_text(
        session,
        json.dumps({"type": "response.completed", "response": {"id": "resp-overflow", "status": "completed"}}),
    )
    assert request_state not in session.pending_requests
    assert session.queued_request_count == 0
    assert settled_calls == [("res-overflow", "success")]
    assert released_calls == []
    _clear_websocket_deferred_reasoning_downstream_texts(request_state)


@pytest.mark.asyncio
async def test_idle_timeout_delivers_queued_upstream_failure_instead_of_discarding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections import deque
    from contextlib import nullcontext
    from types import SimpleNamespace
    from typing import Any, cast
    from unittest.mock import AsyncMock

    import anyio

    from app.core.config.settings import Settings

    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    monkeypatch.setattr(
        proxy_service,
        "get_settings",
        lambda: Settings(sse_keepalive_interval_seconds=0.005, stream_idle_timeout_seconds=0.005),
    )
    monkeypatch.setattr(proxy_service, "_HTTP_BRIDGE_STARTUP_KEEPALIVE_GRACE_SECONDS", 0.001)
    monkeypatch.setattr(proxy_service, "_STREAM_KEEPALIVE_MAX_COUNT", 1)

    event_queue: asyncio.Queue[str | None] = asyncio.Queue()
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-idle-race",
        response_id="resp-idle-race",
        model="gpt-5.4",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=100.0,
        event_queue=event_queue,
        event_queue_revoked=asyncio.Event(),
        awaiting_response_created=False,
        transport="http",
        skip_request_log=True,
    )
    session = proxy_service._HTTPBridgeSession(
        key=proxy_service._HTTPBridgeSessionKey("session_header", "idle-race", None),
        headers={},
        affinity=proxy_service._AffinityPolicy(key="idle-race", kind=proxy_service.StickySessionKind.CODEX_SESSION),
        request_model="gpt-5.4",
        account=cast(Any, SimpleNamespace(id="acc-idle", chatgpt_account_id=None)),
        upstream=cast(Any, SimpleNamespace(close=AsyncMock())),
        upstream_control=proxy_service._WebSocketUpstreamControl(),
        pending_requests=deque(),
        pending_lock=anyio.Lock(),
        response_create_gate=asyncio.Semaphore(1),
        queued_request_count=0,
        last_used_at=100.0,
        idle_ttl_seconds=60.0,
    )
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
    await session.pending_lock.acquire()
    delivered: list[str] = []

    async def consume() -> None:
        async for block in stream:
            delivered.append(block)

    consumer_task = asyncio.create_task(consume())
    try:
        # Let the stream hit idle timeout and block on pending_lock before scope check.
        await asyncio.sleep(0.03)
        # Cleanup publishes upstream response.failed into event_queue while lock is held.
        event_queue.put_nowait(
            'data: {"type":"response.failed","response":{"id":"resp-idle-race",'
            '"error":{"code":"upstream_err","message":"real failure"}}}\n\n'
        )
        event_queue.put_nowait(None)
        session.pending_lock.release()
        await asyncio.wait_for(consumer_task, timeout=1.0)
    finally:
        if session.pending_lock.locked():
            session.pending_lock.release()
        if not consumer_task.done():
            consumer_task.cancel()
            await asyncio.gather(consumer_task, return_exceptions=True)
        await stream.aclose()

    parsed_types: list[tuple[Any, Any]] = []
    for block in delivered:
        parsed = parse_sse_data_json(block)
        if parsed is None or parsed.get("type") == "codex.keepalive":
            continue
        response_obj = parsed.get("response")
        error_obj = response_obj.get("error") if isinstance(response_obj, dict) else None
        error_code = error_obj.get("code") if isinstance(error_obj, dict) else None
        parsed_types.append((parsed.get("type"), error_code))
    assert ("response.failed", "upstream_err") in parsed_types
    assert all(code != "stream_idle_timeout" for _, code in parsed_types)


@pytest.mark.asyncio
async def test_deferred_reasoning_prelude_reserves_and_releases_bytes() -> None:
    import json
    from collections import deque
    from contextlib import nullcontext
    from types import SimpleNamespace
    from typing import Any, cast
    from unittest.mock import AsyncMock

    import anyio

    from app.modules.proxy._service.support import _clear_websocket_deferred_reasoning_downstream_texts

    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    budget = _HTTPBridgeLiveEventQueueByteBudget(max_bytes=1024)
    queue = _HTTPBridgeLiveEventQueue(maxsize=0, max_bytes=512, revoked=asyncio.Event(), byte_budget=budget)
    request_state = proxy_service._WebSocketRequestState(
        request_id="req-deferred-budget",
        response_id="resp-deferred-budget",
        model="gpt-5.4",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=100.0,
        event_queue=queue,
        event_queue_revoked=queue.revoked,
        awaiting_response_created=False,
        transport="http",
        skip_request_log=True,
    )
    session = proxy_service._HTTPBridgeSession(
        key=proxy_service._HTTPBridgeSessionKey("session_header", "deferred-budget", None),
        headers={},
        affinity=proxy_service._AffinityPolicy(
            key="deferred-budget", kind=proxy_service.StickySessionKind.CODEX_SESSION
        ),
        request_model="gpt-5.4",
        account=cast(Any, SimpleNamespace(id="acc-def", chatgpt_account_id=None)),
        upstream=cast(Any, SimpleNamespace(close=AsyncMock())),
        upstream_control=proxy_service._WebSocketUpstreamControl(),
        pending_requests=deque([request_state]),
        pending_lock=anyio.Lock(),
        response_create_gate=asyncio.Semaphore(1),
        queued_request_count=1,
        last_used_at=100.0,
        idle_ttl_seconds=60.0,
    )

    added = json.dumps(
        {
            "type": "response.output_item.added",
            "response_id": "resp-deferred-budget",
            "item": {"id": "rs1", "type": "reasoning"},
        },
        separators=(",", ":"),
    )
    delta = json.dumps(
        {"type": "response.reasoning_summary_text.delta", "response_id": "resp-deferred-budget", "delta": "hi"},
        separators=(",", ":"),
    )
    await service._process_http_bridge_upstream_text(session, added)
    await service._process_http_bridge_upstream_text(session, delta)

    assert len(request_state.deferred_reasoning_downstream_texts) == 2
    expected_bytes = sum(len(t.encode("utf-8")) for t in request_state.deferred_reasoning_downstream_texts)
    assert queue.queued_bytes == expected_bytes
    assert budget.used_bytes == expected_bytes

    # Clear releases reserved bytes cleanly.
    _clear_websocket_deferred_reasoning_downstream_texts(request_state)
    assert queue.queued_bytes == 0
    assert budget.used_bytes == 0

    # Re-retain and flush via output_text.delta transfers reservations without double-charging.
    request_state.upstream_model_output_seen = False
    await service._process_http_bridge_upstream_text(session, added)
    await service._process_http_bridge_upstream_text(session, delta)
    assert budget.used_bytes == expected_bytes
    out_delta = json.dumps(
        {"type": "response.output_text.delta", "response_id": "resp-deferred-budget", "delta": "ok"},
        separators=(",", ":"),
    )
    await service._process_http_bridge_upstream_text(session, out_delta)
    assert request_state.deferred_reasoning_downstream_texts == []
    out_sse = f"event: response.output_text.delta\ndata: {out_delta}\n\n"
    assert budget.used_bytes == expected_bytes + len(out_sse.encode("utf-8"))
    queue.discard()
    assert budget.used_bytes == 0
