"""Explicit incomplete reasons preserve circuit and downstream contracts."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from app.core.clients.proxy_websocket import UpstreamWebSocketMessage
from app.modules.proxy import service as proxy_service
from tests.unit.test_proxy_http_bridge import _make_terminal_error_bridge_fixture, _stateful_retry_circuit_persistence

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize("interpreted", [False, True])
@pytest.mark.parametrize(
    "kind", ["stream_reason", "neutral_reason", "explicit_error", "unknown_reason", "missing_reason", "other_error"]
)
async def test_incomplete_reason_preserves_circuit_accounting(
    monkeypatch: pytest.MonkeyPatch, kind: str, interpreted: bool
) -> None:
    service, session, request = _make_terminal_error_bridge_fixture(
        request_id="diagnostic-incomplete",
        key_value=f"reason-{kind}",
        response_event_count=0,
    )
    request.started_at = time.monotonic()
    request.bridge_request_deadline = request.started_at + 7200.0
    request.awaiting_response_created = True
    request.response_create_attempt_count = 1
    request.response_create_sent_at = request.started_at
    session.account.chatgpt_account_id = "diagnostic-workspace"
    service._durable_bridge = SimpleNamespace(**_stateful_retry_circuit_persistence())
    handle_error = AsyncMock()
    monkeypatch.setattr(service, "_handle_stream_error", handle_error)
    monkeypatch.setattr(
        proxy_service,
        "get_settings_cache",
        lambda: SimpleNamespace(get=AsyncMock(return_value=proxy_service.get_settings())),
    )
    reason = {"neutral_reason": "max_output_tokens", "unknown_reason": "unknown_reason"}.get(kind, "stream_incomplete")
    response: dict[str, Any] = {
        "id": "resp-diagnostic",
        "object": "response",
        "status": "incomplete",
        "incomplete_details": {"reason": reason},
    }
    if kind == "explicit_error":
        response["error"] = {"type": "server_error", "code": "stream_incomplete", "message": "stream failed"}
    if kind == "other_error":
        response["error"] = {"type": "invalid_request_error", "code": "permission_denied", "message": "Denied"}
    if kind == "missing_reason":
        response.pop("incomplete_details")
    payload = {"type": "response.incomplete", "response": response}
    processed = asyncio.Event()
    calls = 0

    async def receive() -> UpstreamWebSocketMessage:
        nonlocal calls
        calls += 1
        if calls == 1:
            return UpstreamWebSocketMessage(
                kind="text",
                text=json.dumps(payload),
                responses_interpreted=interpreted,
                event_type="response.incomplete" if interpreted else None,
                payload=cast(Any, payload) if interpreted else None,
            )
        processed.set()
        await asyncio.Event().wait()
        raise AssertionError("Unreachable")

    monkeypatch.setattr(session.upstream, "receive", receive, raising=False)
    queue = request.event_queue
    assert queue is not None
    reader = asyncio.create_task(service._relay_http_bridge_upstream_messages(session))
    session.upstream_reader = reader
    try:
        await asyncio.wait_for(processed.wait(), timeout=2.0)
        terminal_block = queue.get_nowait()
        assert terminal_block is not None
        terminal = proxy_service.parse_sse_data_json(terminal_block)
        assert terminal is not None and terminal["type"] == "response.incomplete"
        terminal_response = cast(dict[str, Any], terminal["response"])
        assert terminal_response.get("incomplete_details") == response.get("incomplete_details")
        assert terminal_response.get("error") == response.get("error")
        assert queue.get_nowait() is None
        assert not session.pending_requests
        circuit = cast(Any, service)._http_bridge_retry_circuits.get(session.key)
        count = circuit.consecutive_failures if circuit is not None else 0
        persisted = service._durable_bridge.persist_retry_circuit.await_count
        if kind not in {"stream_reason", "explicit_error"}:
            assert count == 0
            assert persisted == 0
        else:
            assert count == 1, "Explicit stream_incomplete reason did not consume a circuit strike"
            assert persisted == 1
            # A duplicate terminal cannot charge this physical attempt twice.
            await service._process_http_bridge_upstream_text(session, json.dumps(payload))
            assert circuit.consecutive_failures == count
            assert service._durable_bridge.persist_retry_circuit.await_count == persisted
            assert queue.empty()
        assert request.terminal_settlement_phase is None
        if kind not in {"explicit_error", "other_error"}:
            handle_error.assert_not_awaited()
        if kind in {"stream_reason", "neutral_reason", "unknown_reason"}:
            write_log = cast(AsyncMock, service._write_request_log)
            write_log.assert_awaited_once()
            assert write_log.await_args is not None
            assert write_log.await_args.kwargs["error_code"] == reason
    finally:
        if not reader.done():
            reader.cancel()
        await asyncio.wait_for(asyncio.gather(reader, return_exceptions=True), timeout=2.0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exclusion", ["midstream", "prewarm", "skip_log", "safe_replay", "soft_key", "disarmed", "recorded"]
)
async def test_incomplete_reason_keeps_existing_attempt_exclusions(
    monkeypatch: pytest.MonkeyPatch, exclusion: str
) -> None:
    service, session, request = _make_terminal_error_bridge_fixture(
        request_id="incomplete-excluded", key_value=f"excluded-{exclusion}", response_event_count=0
    )
    request.awaiting_response_created = True
    service._durable_bridge = SimpleNamespace(**_stateful_retry_circuit_persistence())
    handle_error = AsyncMock()
    monkeypatch.setattr(service, "_handle_stream_error", handle_error)
    if exclusion == "midstream":
        request.response_event_count = 1
        request.response_id = "resp-excluded"
    elif exclusion == "prewarm":
        request.request_kind = "prewarm"
    elif exclusion == "skip_log":
        request.skip_request_log = True
    elif exclusion == "safe_replay":
        request.fresh_upstream_request_is_retry_safe = True
        request.fresh_upstream_request_text = '{"type":"response.create","input":"full resend"}'
    elif exclusion == "soft_key":
        session.key = proxy_service._HTTPBridgeSessionKey("prompt_cache", "soft-incomplete", None)
    else:
        assert request.response_create_attempt is not None
        if exclusion == "disarmed":
            request.response_create_attempt.disarmed = True
        else:
            request.response_create_attempt.retry_circuit_failure_recorded = True
    queue = request.event_queue
    assert queue is not None
    await service._process_http_bridge_upstream_text(
        session,
        json.dumps(
            {
                "type": "response.incomplete",
                "response": {
                    "id": "resp-excluded",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "stream_incomplete"},
                },
            }
        ),
    )
    service._durable_bridge.persist_retry_circuit.assert_not_awaited()
    handle_error.assert_not_awaited()
    circuit = cast(Any, service)._http_bridge_retry_circuits.get(session.key)
    assert circuit is None or circuit.consecutive_failures == 0
    terminal_block = queue.get_nowait()
    assert terminal_block is not None
    terminal = proxy_service.parse_sse_data_json(terminal_block)
    assert terminal is not None and terminal["type"] == "response.incomplete"
    assert queue.get_nowait() is None
    assert not session.pending_requests


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expect_strike"),
    [
        ("invalid_error_schema_with_stream_reason", False),
        ("invalid_response_status_with_stream_reason", True),
        ("invalid_response_status_with_raw_error", False),
        ("padded_stream_reason", False),
    ],
)
async def test_incomplete_reason_raw_payload_guards_and_log_detail(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    case: str,
    expect_strike: bool,
) -> None:
    import logging

    service, session, request = _make_terminal_error_bridge_fixture(
        request_id=f"raw-{case}",
        key_value=f"raw-{case}",
        response_event_count=0,
    )
    request.awaiting_response_created = True
    service._durable_bridge = SimpleNamespace(**_stateful_retry_circuit_persistence())
    monkeypatch.setattr(service, "_handle_stream_error", AsyncMock())

    response: dict[str, Any] = {
        "id": "resp-raw-guard",
        "object": "response",
        "status": 42 if case.startswith("invalid_response_status") else "incomplete",
        "incomplete_details": {
            "reason": " stream_incomplete " if case == "padded_stream_reason" else "stream_incomplete"
        },
    }
    if case in {"invalid_error_schema_with_stream_reason", "invalid_response_status_with_raw_error"}:
        response["error"] = {"code": "permission_denied", "param": 42, "message": "Denied"}

    payload = {"type": "response.incomplete", "response": response}
    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.service"):
        await service._process_http_bridge_upstream_text(session, json.dumps(payload))

    circuit = cast(Any, service)._http_bridge_retry_circuits.get(session.key)
    count = circuit.consecutive_failures if circuit is not None else 0
    assert count == (1 if expect_strike else 0)
    assert service._durable_bridge.persist_retry_circuit.await_count == (1 if expect_strike else 0)
    if case == "padded_stream_reason":
        assert "event=terminal_error" in caplog.text
        assert "detail=upstream_error" in caplog.text


@pytest.mark.asyncio
async def test_parsed_reason_only_terminal_keeps_upstream_error_log_detail(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    service, session, request = _make_terminal_error_bridge_fixture(
        request_id="log-detail",
        key_value="log-detail",
        response_event_count=0,
    )
    request.awaiting_response_created = True
    service._durable_bridge = SimpleNamespace(**_stateful_retry_circuit_persistence())
    monkeypatch.setattr(service, "_handle_stream_error", AsyncMock())
    payload = {
        "type": "response.incomplete",
        "response": {
            "id": "resp-log-detail",
            "object": "response",
            "status": "incomplete",
            "incomplete_details": {"reason": "stream_incomplete"},
        },
    }
    with caplog.at_level(logging.WARNING, logger="app.modules.proxy.service"):
        await service._process_http_bridge_upstream_text(session, json.dumps(payload))
    assert "event=terminal_error" in caplog.text
    assert "detail=upstream_error" in caplog.text
    assert "detail=stream_incomplete" not in caplog.text


@pytest.mark.asyncio
async def test_two_reason_only_incomplete_terminals_open_circuit_quarantine_and_abandon_anchor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.proxy._service.http_bridge import quarantine as http_bridge_quarantine_module
    from app.modules.proxy._service.support import _HTTPBridgeResponseCreateAttempt

    service, session, first = _make_terminal_error_bridge_fixture(
        request_id="req-reason-open-1",
        key_value="sid-reason-open",
        response_event_count=0,
    )
    first.awaiting_response_created = True
    session.durable_session_id = "durable-reason-poison"
    session.durable_owner_epoch = 3
    durable = _stateful_retry_circuit_persistence()
    durable["rebind_session_account"] = AsyncMock(return_value=True)
    durable["mark_retry_circuit_poison_cleared"] = AsyncMock(return_value=True)
    service._durable_bridge = SimpleNamespace(**durable)
    monkeypatch.setattr(service, "_handle_stream_error", AsyncMock())

    def _make_frame(response_id: str) -> str:
        return json.dumps(
            {
                "type": "response.incomplete",
                "response": {
                    "id": response_id,
                    "object": "response",
                    "status": "incomplete",
                    "incomplete_details": {"reason": "stream_incomplete"},
                },
            }
        )

    await service._process_http_bridge_upstream_text(session, _make_frame("resp-reason-open-1"))
    assert http_bridge_quarantine_module._http_bridge_session_key_quarantined(service, session.key) is False
    durable["rebind_session_account"].assert_not_awaited()

    second = proxy_service._WebSocketRequestState(
        request_id="req-reason-open-2",
        model="gpt-5.4",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=2.0,
        previous_response_id="resp_dead_anchor",
        event_queue=asyncio.Queue(),
        transport="http",
    )
    second.awaiting_response_created = True
    second.response_create_attempt = _HTTPBridgeResponseCreateAttempt(ordinal=2)
    session.pending_requests.append(second)
    session.queued_request_count = 1
    await service._process_http_bridge_upstream_text(session, _make_frame("resp-reason-open-2"))

    assert http_bridge_quarantine_module._http_bridge_session_key_quarantined(service, session.key) is True
    entry = http_bridge_quarantine_module._http_bridge_quarantine_registry(service)[session.key]
    assert entry.reason == "retry_circuit_poisoned_anchor"
    durable["rebind_session_account"].assert_awaited_once_with(
        session_id="durable-reason-poison",
        api_key_id=None,
        instance_id=proxy_service.get_settings().http_responses_session_bridge_instance_id,
        owner_epoch=3,
        account_id="acc-1",
        clear_continuity=True,
        expected_latest_response_id="resp_poisoned_anchor",
        expected_latest_turn_state=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("first_received_created", [False, True])
async def test_duplicate_reason_only_incomplete_terminal_does_not_strike_next_attempt(
    monkeypatch: pytest.MonkeyPatch,
    first_received_created: bool,
) -> None:
    from app.modules.proxy._service.http_bridge import quarantine as http_bridge_quarantine_module
    from app.modules.proxy._service.support import _HTTPBridgeResponseCreateAttempt

    service, session, first = _make_terminal_error_bridge_fixture(
        request_id="req-reason-dup-1",
        key_value=f"sid-reason-dup-{first_received_created}",
        response_event_count=0,
    )
    first.awaiting_response_created = True
    session.durable_session_id = "durable-reason-dup"
    session.durable_owner_epoch = 3
    durable = _stateful_retry_circuit_persistence()
    durable["rebind_session_account"] = AsyncMock(return_value=True)
    durable["mark_retry_circuit_poison_cleared"] = AsyncMock(return_value=True)
    service._durable_bridge = SimpleNamespace(**durable)
    monkeypatch.setattr(service, "_handle_stream_error", AsyncMock())

    if first_received_created:
        await service._process_http_bridge_upstream_text(
            session,
            json.dumps(
                {
                    "type": "response.created",
                    "response": {"id": "resp-reason-dup-1", "object": "response", "status": "in_progress"},
                }
            ),
        )

    duplicate_frame = json.dumps(
        {
            "type": "response.incomplete",
            "response": {
                "id": "resp-reason-dup-1",
                "object": "response",
                "status": "incomplete",
                "incomplete_details": {"reason": "stream_incomplete"},
            },
        }
    )
    await service._process_http_bridge_upstream_text(session, duplicate_frame)

    expected_count = 0 if first_received_created else 1
    circuit = cast(Any, service)._http_bridge_retry_circuits.get(session.key)
    count = circuit.consecutive_failures if circuit is not None else 0
    assert count == expected_count
    assert service._durable_bridge.persist_retry_circuit.await_count == expected_count
    assert http_bridge_quarantine_module._http_bridge_session_key_quarantined(service, session.key) is False

    second = proxy_service._WebSocketRequestState(
        request_id="req-reason-dup-2",
        model="gpt-5.4",
        service_tier=None,
        reasoning_effort=None,
        api_key_reservation=None,
        started_at=2.0,
        previous_response_id="resp_dead_anchor",
        event_queue=asyncio.Queue(),
        transport="http",
    )
    second.awaiting_response_created = True
    second.response_create_attempt = _HTTPBridgeResponseCreateAttempt(ordinal=2)
    session.pending_requests.append(second)
    session.queued_request_count = 1

    await service._process_http_bridge_upstream_text(session, duplicate_frame)

    circuit = cast(Any, service)._http_bridge_retry_circuits.get(session.key)
    count = circuit.consecutive_failures if circuit is not None else 0
    assert count == expected_count
    assert service._durable_bridge.persist_retry_circuit.await_count == expected_count
    assert http_bridge_quarantine_module._http_bridge_session_key_quarantined(service, session.key) is False
    durable["rebind_session_account"].assert_not_awaited()
