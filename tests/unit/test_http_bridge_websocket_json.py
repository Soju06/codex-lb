from __future__ import annotations

import json
import sys
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import anyio
import pytest

from app.core.clients.native_egress import (
    NativeWebSocketRequest,
    NativeWebSocketRoutingMetadata,
    SubprocessNativeEgressClient,
)
from app.core.clients.proxy_websocket import NativeUpstreamWebSocket, UpstreamWebSocketMessage
from app.core.clock import REAL_CLOCK, REAL_SCHEDULER
from app.core.openai.parsing import parse_websocket_event_payload, websocket_event_payload_has_finite_numbers
from app.core.types import JsonValue
from app.core.utils.sse import parse_sse_data_json
from app.modules.proxy._service.http_bridge.upstream_events import _HTTPBridgeUpstreamEventsMixin

pytestmark = pytest.mark.unit

ERROR: dict[str, JsonValue] = {
    "type": "error",
    "status": 400,
    "error": {
        "type": "invalid_request_error",
        "code": "unsupported_value",
        "param": "parallel_tool_calls",
        "message": "Responses-Lite requires parallel_tool_calls=false.",
    },
}


def _frame_text(payload: dict[str, JsonValue], style: str) -> str:
    if style == "compact":
        return json.dumps(payload, separators=(",", ":"))
    text = json.dumps(payload, indent=2)
    if style == "crlf":
        return text.replace("\n", "\r\n")
    if style == "leading-whitespace":
        return " \t\r\n" + text + "\r\n "
    return text


@pytest.mark.asyncio
@pytest.mark.parametrize("style", ["compact", "pretty", "crlf", "leading-whitespace"])
@pytest.mark.parametrize("native", [False, True], ids=["opaque", "native"])
@pytest.mark.parametrize(
    "payload",
    [
        ERROR,
        {"type": "response.created", "response": {"id": "resp_json", "status": "in_progress"}},
        {"type": "response.completed", "response": {"id": "resp_json", "status": "completed"}},
    ],
)
async def test_bridge_parses_complete_websocket_json_documents(
    payload: dict[str, JsonValue], style: str, native: bool
) -> None:
    text = _frame_text(payload, style)
    process = AsyncMock()
    harness = SimpleNamespace(_process_parsed_http_bridge_upstream_event=process)
    response = payload.get("response")
    response_id = response.get("id") if isinstance(response, dict) else None
    assert response_id is None or isinstance(response_id, str)
    message = UpstreamWebSocketMessage(
        kind="text",
        text=text,
        responses_interpreted=native,
        payload=payload if native else None,
        event_type=cast(str, payload["type"]) if native else None,
        routing=NativeWebSocketRoutingMetadata(response_id, None) if native else None,
    )

    session = SimpleNamespace(pending_lock=anyio.Lock())
    await _HTTPBridgeUpstreamEventsMixin._process_http_bridge_upstream_text(
        harness, cast(Any, session), text, message=message, scheduler=REAL_SCHEDULER, clock=REAL_CLOCK
    )

    process.assert_awaited_once()
    assert process.await_args is not None
    parsed = process.await_args.kwargs
    assert parsed["payload"] == payload
    assert parsed["event_type"] == payload["type"]
    assert parsed["response_id"] == response_id
    assert parsed["text"] == text
    assert parse_sse_data_json(parsed["event_block"]) == payload


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["", "[DONE]", "[]", "true", "1", "null", '{"type":', 'data: {"type":"error"}\n\n'])
async def test_bridge_non_object_messages_do_not_fabricate_events(text: str) -> None:
    process = AsyncMock()
    harness = SimpleNamespace(_process_parsed_http_bridge_upstream_event=process)
    archive = Mock()
    session = SimpleNamespace(
        pending_lock=anyio.Lock(), pending_requests=deque(), upstream=SimpleNamespace(archive_received=archive)
    )

    await _HTTPBridgeUpstreamEventsMixin._process_http_bridge_upstream_text(
        harness, cast(Any, session), text, scheduler=REAL_SCHEDULER, clock=REAL_CLOCK
    )

    process.assert_not_awaited()
    archive.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e400", "-1e400"])
@pytest.mark.parametrize("native", [False, True], ids=["opaque", "native"])
async def test_non_finite_frame_never_enters_downstream_relay(number: str, native: bool) -> None:
    text = '{"type":"response.output_text.delta","nested":{"values":[' + number + "]}}"
    payload = json.loads(text)
    process, archive = AsyncMock(), Mock()
    harness = SimpleNamespace(_process_parsed_http_bridge_upstream_event=process)
    pending = SimpleNamespace(archive_request_id="rejected-frame-test")
    session = SimpleNamespace(
        pending_lock=anyio.Lock(), pending_requests=deque([pending]), upstream=SimpleNamespace(archive_received=archive)
    )
    message = UpstreamWebSocketMessage(
        kind="text",
        text=text,
        responses_interpreted=native,
        payload=payload if native else None,
        event_type="response.output_text.delta" if native else None,
        routing=NativeWebSocketRoutingMetadata(None, None) if native else None,
    )

    await _HTTPBridgeUpstreamEventsMixin._process_http_bridge_upstream_text(
        harness, cast(Any, session), text, message=message, scheduler=REAL_SCHEDULER, clock=REAL_CLOCK
    )

    process.assert_not_awaited()
    assert list(session.pending_requests) == [pending]
    archive.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True], ids=["opaque", "native"])
async def test_finite_numbers_and_nonfinite_words_in_strings_are_preserved(native: bool) -> None:
    payload: dict[str, JsonValue] = {
        "type": "response.output_text.delta",
        "delta": "NaN Infinity -Infinity",
        "nested": {"values": [1.5, -0.0, 1e300, 10**100, True, None]},
    }
    process = AsyncMock()
    harness = SimpleNamespace(_process_parsed_http_bridge_upstream_event=process)
    text = json.dumps(payload, indent=2)
    message = UpstreamWebSocketMessage(
        kind="text",
        text=text,
        responses_interpreted=native,
        payload=payload if native else None,
        event_type="response.output_text.delta" if native else None,
        routing=NativeWebSocketRoutingMetadata(None, None) if native else None,
    )

    session = SimpleNamespace(pending_lock=anyio.Lock())
    await _HTTPBridgeUpstreamEventsMixin._process_http_bridge_upstream_text(
        harness, cast(Any, session), text, message=message, scheduler=REAL_SCHEDULER, clock=REAL_CLOCK
    )

    process.assert_awaited_once()
    assert process.await_args is not None
    assert process.await_args.kwargs["payload"] == payload
    assert parse_sse_data_json(process.await_args.kwargs["event_block"]) == payload


@pytest.mark.asyncio
async def test_deeply_nested_native_payload_checks_finite_numbers_without_recursion_error() -> None:
    depth = sys.getrecursionlimit() + 50

    def _nest(leaf: JsonValue) -> dict[str, JsonValue]:
        node: JsonValue = leaf
        for i in range(depth):
            node = [node] if i % 2 == 0 else {"nested": node}
        return {"type": "response.output_text.delta", "delta": "ok", "deep": node}

    valid_payload = _nest(1.5)
    nonfinite_payload = _nest(float("inf"))

    assert websocket_event_payload_has_finite_numbers(valid_payload) is True
    assert websocket_event_payload_has_finite_numbers(nonfinite_payload) is False

    process = AsyncMock()
    archive = Mock()
    harness = SimpleNamespace(_process_parsed_http_bridge_upstream_event=process)
    session = SimpleNamespace(
        pending_lock=anyio.Lock(), pending_requests=deque(), upstream=SimpleNamespace(archive_received=archive)
    )
    valid_text = '{"type":"response.output_text.delta","delta":"ok"}'
    await _HTTPBridgeUpstreamEventsMixin._process_http_bridge_upstream_text(
        harness,
        cast(Any, session),
        valid_text,
        message=UpstreamWebSocketMessage(
            kind="text",
            text=valid_text,
            responses_interpreted=True,
            payload=valid_payload,
            event_type="response.output_text.delta",
            routing=NativeWebSocketRoutingMetadata(None, None),
        ),
        scheduler=REAL_SCHEDULER,
        clock=REAL_CLOCK,
    )
    process.assert_awaited_once()
    archive.assert_not_called()

    process.reset_mock()
    await _HTTPBridgeUpstreamEventsMixin._process_http_bridge_upstream_text(
        harness,
        cast(Any, session),
        valid_text,
        message=UpstreamWebSocketMessage(
            kind="text",
            text=valid_text,
            responses_interpreted=True,
            payload=nonfinite_payload,
            event_type="response.output_text.delta",
            routing=NativeWebSocketRoutingMetadata(None, None),
        ),
        scheduler=REAL_SCHEDULER,
        clock=REAL_CLOCK,
    )
    process.assert_not_awaited()
    archive.assert_called_once()


@pytest.mark.asyncio
async def test_native_ipc_duplicate_key_nonfinite_rejected_and_finite_preserved(tmp_path: Path) -> None:
    nonfinite_dup = '{"type":"response.output_text.delta","delta":"ok","x":1e400,"x":0}'
    finite_dup = '{"type":"response.output_text.delta","delta":"first","delta":"last","x":1.5,"x":2.5}'
    string_nonfinite = '{"type":"response.output_text.delta","delta":"1e400 NaN","x":1.5,"x":2.5}'
    helper = tmp_path / "native-helper"
    helper.write_text(
        f"""#!/usr/bin/env python3
import json
import sys

json.loads(sys.stdin.readline())
print(json.dumps({{
    "type": "server_hello",
    "protocol_version": 1,
    "capabilities": [
        "failure_provenance_v1",
        "http",
        "http2_profile_v1",
        "http_compact_collect_v1",
        "http_compact_sse_v1",
        "http_sse_v1",
        "http_responses_events_v1",
        "http_responses_completion_v1",
        "websocket",
        "websocket_responses_events_v1",
        "websocket_responses_routing_v1",
        "websocket_close_frame_provenance_v1",
        "websocket_ipc_fragments_v1",
        "websocket_send_ack",
    ],
}}), flush=True)

frames = [{nonfinite_dup!r}, {finite_dup!r}, {string_nonfinite!r}]
for line in sys.stdin:
    cmd = json.loads(line)
    req_id = cmd["request_id"]
    if cmd["type"] == "websocket_connect":
        print(json.dumps({{
            "type": "websocket_open",
            "request_id": req_id,
            "status": 101,
            "headers": [],
        }}), flush=True)
        for frame in frames:
            ipc_line = (
                '{{"type":"websocket_responses_text","request_id":'
                + json.dumps(req_id)
                + ',"text":'
                + json.dumps(frame)
                + ',"event_type":"response.output_text.delta","payload":'
                + frame
                + ',"payload_response_id":null,"sequence_number":null}}'
            )
            print(ipc_line, flush=True)
        print(json.dumps({{
            "type": "websocket_close",
            "request_id": req_id,
            "code": 1000,
            "reason": None,
            "close_frame_received": True,
        }}), flush=True)
""",
        encoding="utf-8",
    )
    helper.chmod(0o755)

    client = SubprocessNativeEgressClient(helper)
    try:
        upstream = NativeUpstreamWebSocket(
            await client.websocket(
                NativeWebSocketRequest(
                    url="ws://127.0.0.1:1/responses",
                    headers={},
                    connect_timeout_seconds=5,
                    max_message_bytes=1024 * 1024,
                    interpret_responses=True,
                )
            )
        )
        msg_nonfinite = await upstream.receive()
        msg_finite = await upstream.receive()
        msg_string = await upstream.receive()

        assert msg_nonfinite.responses_interpreted is True
        assert msg_nonfinite.payload_has_finite_numbers is False
        assert msg_finite.responses_interpreted is True
        assert msg_finite.payload_has_finite_numbers is True
        assert msg_string.responses_interpreted is True
        assert msg_string.payload_has_finite_numbers is True

        process = AsyncMock()
        archive = Mock()
        harness = SimpleNamespace(_process_parsed_http_bridge_upstream_event=process)
        pending = SimpleNamespace(archive_request_id="dup-key-test")
        session = SimpleNamespace(
            pending_lock=anyio.Lock(),
            pending_requests=deque([pending]),
            upstream=SimpleNamespace(archive_received=archive),
        )

        # Non-finite overwritten duplicate key is rejected identically to opaque.
        assert parse_websocket_event_payload(nonfinite_dup) is None
        await _HTTPBridgeUpstreamEventsMixin._process_http_bridge_upstream_text(
            harness,
            cast(Any, session),
            nonfinite_dup,
            message=msg_nonfinite,
            scheduler=REAL_SCHEDULER,
            clock=REAL_CLOCK,
        )
        process.assert_not_awaited()
        archive.assert_called_once()

        # Ordinary finite duplicate keys and strings mentioning non-finite words are accepted identically to opaque.
        for raw_text, msg in ((finite_dup, msg_finite), (string_nonfinite, msg_string)):
            process.reset_mock()
            expected_payload = parse_websocket_event_payload(raw_text)
            assert expected_payload is not None
            await _HTTPBridgeUpstreamEventsMixin._process_http_bridge_upstream_text(
                harness, cast(Any, session), raw_text, message=msg, scheduler=REAL_SCHEDULER, clock=REAL_CLOCK
            )
            process.assert_awaited_once()
            assert process.await_args is not None
            assert process.await_args.kwargs["payload"] == expected_payload
    finally:
        await client.aclose()
