"""A reply must never reach a request other than the one it answers."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from app.core.usage.account_limits import AccountUsageLimitState
from app.modules.proxy import service as proxy_service
from app.modules.usage.authorization import OwnerAuthorization, OwnerAuthorizationKind
from tests.unit.test_proxy_http_bridge import _make_bridge_session

pytestmark = pytest.mark.unit


def _request(name: str) -> Any:
    return proxy_service._WebSocketRequestState(
        request_id=name,
        model="gpt-6-luna",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=time.monotonic(),
        awaiting_response_created=True,
        event_queue=asyncio.Queue(),
        request_text=json.dumps({"type": "response.create", "model": "gpt-6-luna", "input": name}),
        transport="http",
        skip_request_log=True,
    )


@pytest.fixture
def bridge(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any, list[str]]:
    service = proxy_service.ProxyService(cast(Any, nullcontext()))
    session = _make_bridge_session()
    sent: list[str] = []

    async def send_text(text: str) -> None:
        sent.append(json.loads(text)["input"])

    session.upstream = cast(Any, SimpleNamespace(send_text=send_text, close=AsyncMock()))
    service._http_bridge_sessions[session.key] = session
    monkeypatch.setattr(service, "_ensure_http_bridge_session_stream_lease_locked", AsyncMock())
    monkeypatch.setattr(
        service._load_balancer,
        "authorize_account_fresh",
        AsyncMock(return_value=OwnerAuthorization(OwnerAuthorizationKind.ALLOWED, AccountUsageLimitState.AVAILABLE)),
    )
    monkeypatch.setattr(service, "_http_bridge_reacquire_snapshot", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "_http_bridge_precreated_retry_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(service, "_maybe_prewarm_http_bridge_session", AsyncMock())
    monkeypatch.setattr(service, "_release_websocket_request_state_reservation", AsyncMock())
    monkeypatch.setattr(service, "_handle_stream_error", AsyncMock())

    async def acquire_gate(state: Any, *, response_create_gate: asyncio.Semaphore, **_kwargs: object) -> None:
        state.response_create_gate = response_create_gate
        await response_create_gate.acquire()
        state.response_create_gate_acquired = True
        state.awaiting_response_created = True

    monkeypatch.setattr(service, "_acquire_request_state_response_create_admission", acquire_gate)
    return service, session, sent


async def _submit(service: Any, session: Any, request: Any) -> None:
    await service._submit_http_bridge_request(
        session, request_state=request, text_data=request.request_text, queue_limit=8
    )


async def _upstream(service: Any, session: Any, payload: dict[str, Any]) -> None:
    await service._process_http_bridge_upstream_text(session, json.dumps(payload))


def _created(response_id: str) -> dict[str, Any]:
    return {"type": "response.created", "response": {"id": response_id, "status": "in_progress"}}


_ERROR = {
    "type": "error",
    "status": 400,
    "error": {"type": "invalid_request_error", "code": "invalid_response", "message": "invalid"},
}


@pytest.mark.parametrize("dropped_by", ["anonymous_error", "client_gone"])
@pytest.mark.asyncio
async def test_late_reply_never_reaches_a_waiting_request(bridge: Any, dropped_by: str) -> None:
    service, session, sent = bridge
    first, second = _request("first"), _request("second")
    await _submit(service, session, first)
    waiting = asyncio.create_task(_submit(service, session, second))
    await asyncio.sleep(0.05)
    assert sent == ["first"]

    if dropped_by == "anonymous_error":
        await _upstream(service, session, _ERROR)
    else:
        await service._detach_http_bridge_request(session, request_state=first)
    outcome = (await asyncio.gather(waiting, return_exceptions=True))[0]

    # Upstream still answers the first request.
    await _upstream(service, session, _created("resp-first"))
    assert second.response_id is None
    assert sent == ["first"]
    assert isinstance(outcome, proxy_service.ProxyResponseError)
    assert outcome.status_code == 502


def _completed(response_id: str) -> dict[str, Any]:
    return {"type": "response.completed", "response": {"id": response_id, "status": "completed", "output": []}}


@pytest.mark.asyncio
async def test_completed_response_keeps_the_socket_usable(bridge: Any) -> None:
    service, session, sent = bridge
    first, second = _request("first"), _request("second")
    await _submit(service, session, first)
    await _upstream(service, session, _created("resp-first"))
    await _upstream(service, session, _completed("resp-first"))
    assert not session.replies_uncorrelated()

    await _submit(service, session, second)
    # A reasoning prelude may arrive before upstream names the response.
    assert session.output_owner() == (True, second)
    await _upstream(service, session, _created("resp-second"))
    assert sent == ["first", "second"]
    assert second.response_id == "resp-second"


@pytest.mark.asyncio
async def test_error_without_a_response_id_fences_a_named_request_too(bridge: Any) -> None:
    service, session, sent = bridge
    first, second = _request("first"), _request("second")
    await _submit(service, session, first)
    await _upstream(service, session, _created("resp-first"))
    await _upstream(service, session, _ERROR)
    with pytest.raises(proxy_service.ProxyResponseError):
        await _submit(service, session, second)
    assert sent == ["first"]


@pytest.mark.asyncio
async def test_late_completion_never_falls_back_to_a_waiting_request(bridge: Any) -> None:
    service, session, _sent = bridge
    first, second = _request("first"), _request("second")
    await _submit(service, session, first)
    await _upstream(service, session, _created("resp-first"))
    await _submit(service, session, second)
    async with session.pending_lock:
        session.pending_requests.remove(first)
    await _upstream(service, session, _completed("resp-first"))
    assert second.response_id is None
    assert second in session.pending_requests
    assert second.event_queue.empty()


@pytest.mark.asyncio
async def test_reconnect_clears_the_fence(bridge: Any) -> None:
    service, session, _sent = bridge
    await _submit(service, session, _request("first"))
    assert session.replies_uncorrelated()
    session.upstream = cast(Any, SimpleNamespace(send_text=AsyncMock(), close=AsyncMock()))
    assert not session.replies_uncorrelated()


@pytest.mark.asyncio
async def test_error_naming_an_unknown_response_fences_the_socket(bridge: Any) -> None:
    service, session, sent = bridge
    first, second = _request("first"), _request("second")
    await _submit(service, session, first)
    await _upstream(
        service,
        session,
        {
            "type": "response.failed",
            "response": {"id": "resp-other", "status": "failed", "error": {"code": "server_error", "message": "x"}},
        },
    )
    with pytest.raises(proxy_service.ProxyResponseError):
        await _submit(service, session, second)
    assert sent == ["first"]


@pytest.mark.asyncio
async def test_no_send_path_can_overtake_an_unnamed_request(bridge: Any) -> None:
    """Retries send without holding the create gate; the send itself must refuse."""
    from app.modules.proxy._service.http_bridge.request_submit import _send_http_bridge_request_text_with_archive_id

    service, session, sent = bridge
    first, second = _request("first"), _request("second")
    await _submit(service, session, first)
    session.pending_requests.append(second)
    with pytest.raises(proxy_service.ProxyResponseError):
        await _send_http_bridge_request_text_with_archive_id(session, second, second.request_text)
    assert sent == ["first"]
    assert second.response_create_sent_at is None


@pytest.mark.asyncio
async def test_created_goes_to_the_sent_request_not_the_visible_one(bridge: Any) -> None:
    service, session, _sent = bridge
    first, second = _request("first"), _request("second")
    await _submit(service, session, first)
    first.draining_until_terminal = True
    session.pending_requests.append(second)
    await _upstream(service, session, _created("resp-first"))
    assert (first.response_id, second.response_id) == ("resp-first", None)


@pytest.mark.asyncio
async def test_output_goes_to_the_created_response_not_the_waiting_one(bridge: Any) -> None:
    service, session, _sent = bridge
    first, second = _request("first"), _request("second")
    await _submit(service, session, first)
    await _upstream(service, session, _created("resp-first"))
    await _submit(service, session, second)
    await _upstream(service, session, {"type": "response.output_text.delta", "delta": "for-first"})
    assert "for-first" in "".join(str(first.event_queue.get_nowait()) for _ in range(first.event_queue.qsize()))
    assert second.event_queue.empty()


@pytest.mark.asyncio
async def test_reader_stops_before_ownerless_output_reaches_another_stream(bridge: Any) -> None:
    service, session, _sent = bridge
    first, second = _request("first"), _request("second")
    await _submit(service, session, first)
    await _upstream(service, session, _created("resp-first"))
    await _submit(service, session, second)
    async with session.pending_lock:
        session.note_unanswered_send(second)
        session.pending_requests.remove(second)
    frames = [_created("resp-second"), {"type": "response.output_text.delta", "delta": "for-second"}]

    async def receive() -> Any:
        if frames:
            return SimpleNamespace(kind="text", text=json.dumps(frames.pop(0)), close_code=None, error=None)
        await asyncio.Event().wait()

    session.upstream.receive = receive
    await asyncio.wait_for(service._relay_http_bridge_upstream_messages(session), 5)
    delivered = "".join(str(first.event_queue.get_nowait()) for _ in range(first.event_queue.qsize()))
    assert "for-second" not in delivered
    assert "stream_incomplete" in delivered
    assert session.closed


def _delta(text: str) -> dict[str, Any]:
    return {"type": "response.output_text.delta", "delta": text}


def _drain(request: Any) -> str:
    return "".join(str(request.event_queue.get_nowait()) for _ in range(request.event_queue.qsize()))


@pytest.mark.parametrize("first_gone", [False, True])
@pytest.mark.asyncio
async def test_output_goes_to_the_last_created_response(bridge: Any, first_gone: bool) -> None:
    service, session, _sent = bridge
    first, second, third = _request("first"), _request("second"), _request("third")
    await _submit(service, session, first)
    await _upstream(service, session, _created("resp-first"))
    if first_gone:
        first.draining_until_terminal = True
        await _upstream(service, session, _delta("for-first"))
    await _submit(service, session, second)
    await _upstream(service, session, _created("resp-second"))
    await _submit(service, session, third)
    await _upstream(service, session, _delta("for-second"))
    assert "for-second" not in _drain(first)
    delivered = _drain(second)
    assert "for-second" in delivered
    assert "for-first" not in delivered
    assert third.event_queue.empty()


@pytest.mark.asyncio
async def test_output_after_a_reconnect_skips_streams_of_the_old_socket(bridge: Any) -> None:
    service, session, _sent = bridge
    first, second = _request("first"), _request("second")
    await _submit(service, session, first)
    await _upstream(service, session, _created("resp-first"))
    session.upstream = cast(Any, SimpleNamespace(send_text=AsyncMock(), close=AsyncMock()))
    await _submit(service, session, second)
    _drain(first)
    await _upstream(service, session, _delta("for-second"))
    assert first.event_queue.empty()
    assert "for-second" in _drain(second)


@pytest.mark.asyncio
async def test_reader_stops_on_ownerless_response_after_the_socket_was_replaced(bridge: Any) -> None:
    service, session, _sent = bridge
    first, second = _request("first"), _request("second")
    frames = [_created("resp-second"), _delta("for-second")]
    replacement = SimpleNamespace(send_text=AsyncMock(), close=AsyncMock())

    async def receive_old() -> Any:
        # A clean-close retry swaps the socket while the same reader keeps going.
        session.upstream = replacement
        await _submit(service, session, first)
        await _upstream(service, session, _created("resp-first"))
        await _submit(service, session, second)
        async with session.pending_lock:
            session.note_unanswered_send(second)
            session.pending_requests.remove(second)
        return SimpleNamespace(kind="text", text=json.dumps({"type": "codex.rate_limits"}), close_code=None, error=None)

    async def receive_new() -> Any:
        if frames:
            return SimpleNamespace(kind="text", text=json.dumps(frames.pop(0)), close_code=None, error=None)
        await asyncio.Event().wait()

    session.upstream.receive = receive_old
    replacement.receive = receive_new
    await asyncio.wait_for(service._relay_http_bridge_upstream_messages(session), 5)
    assert "for-second" not in _drain(first)
    assert session.closed


@pytest.mark.asyncio
async def test_input_rejection_keeps_the_socket_usable(bridge: Any) -> None:
    service, session, sent = bridge
    first, second = _request("first"), _request("second")
    await _submit(service, session, first)
    await _upstream(
        service,
        session,
        {
            "type": "error",
            "status": 400,
            "error": {"type": "invalid_request_error", "code": "invalid_image", "message": "bad image"},
        },
    )
    await _submit(service, session, second)
    assert sent == ["first", "second"]
