from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import anyio
import pytest
from websockets.asyncio.server import serve

from app.core.clients.native_egress import NativeWebSocketRequest, SubprocessNativeEgressClient
from app.core.clients.proxy_websocket import NativeUpstreamWebSocket
from app.core.clock import REAL_CLOCK, REAL_SCHEDULER
from app.core.openai.parsing import (
    _LIFECYCLE_EVENT_TYPES,
    classify_event_type,
    parse_sse_event_payload,
    parse_websocket_event_payload,
)
from app.core.utils.sse import format_sse_event_from_text
from app.modules.proxy import service as proxy_service
from app.modules.proxy._service.http_bridge import upstream_events as bridge
from app.modules.proxy._service.websocket import mixin

FIXTURES = Path(__file__).resolve().parents[2] / "crates/codex-lb-responses/tests/fixtures/websocket-v1.json"
_IPC_LINE_LIMIT = 24 * 1024 * 1024


@pytest.mark.asyncio
async def test_native_websocket_legacy_v1_receives_whole_messages() -> None:
    binary = os.environ.get("CODEX_LB_NATIVE_EGRESS_TEST_BINARY")
    if not binary:
        pytest.skip("set CODEX_LB_NATIVE_EGRESS_TEST_BINARY to run the native wire probe")
    text = "x" * (4 * 1024 * 1024)
    data = b"b" * (17 * 1024 * 1024)

    async def upstream(websocket: Any) -> None:
        await websocket.send(text)
        # Keep individual upstream frames below tungstenite's 16 MiB frame
        # limit while crossing the native helper's binary IPC chunk size.
        await websocket.send([data[: 9 * 1024 * 1024], data[9 * 1024 * 1024 :]])
        await websocket.send("after")
        await websocket.wait_closed()

    async with serve(upstream, "127.0.0.1", 0, compression=None) as server:
        port = server.sockets[0].getsockname()[1]
        worker = await asyncio.create_subprocess_exec(
            binary,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            limit=_IPC_LINE_LIMIT,
        )
        try:
            assert worker.stdin is not None and worker.stdout is not None
            worker.stdin.write(b'{"type":"client_hello","min_protocol_version":1,"max_protocol_version":1}\n')
            await worker.stdin.drain()
            hello = json.loads(await asyncio.wait_for(worker.stdout.readline(), 10))
            assert hello["protocol_version"] == 1
            worker.stdin.write(
                json.dumps(
                    {
                        "type": "websocket_connect",
                        "request_id": "legacy",
                        "url": f"ws://127.0.0.1:{port}",
                        "headers": [],
                        "connect_timeout_ms": 5000,
                        "max_message_bytes": _IPC_LINE_LIMIT,
                    }
                ).encode()
                + b"\n"
            )
            await worker.stdin.drain()
            opened = json.loads(await asyncio.wait_for(worker.stdout.readline(), 10))
            assert opened["type"] == "websocket_open"
            for kind, field, original in (
                ("websocket_text", "text", text),
                ("websocket_binary", "data", base64.b64encode(data).decode()),
                ("websocket_text", "text", "after"),
            ):
                event = json.loads(await asyncio.wait_for(worker.stdout.readline(), 10))
                assert event["type"] == kind
                assert event["request_id"] == "legacy"
                assert "more" not in event
                assert event[field] == original
        finally:
            if worker.returncode is None:
                worker.kill()
                await worker.communicate()


@pytest.mark.asyncio
async def test_native_websocket_acknowledges_send_before_final_fragment() -> None:
    binary = os.environ.get("CODEX_LB_NATIVE_EGRESS_TEST_BINARY")
    if not binary:
        pytest.skip("set CODEX_LB_NATIVE_EGRESS_TEST_BINARY to run the native wire probe")
    text = "x" * (12 * 1024 * 1024)

    async def upstream(websocket: Any) -> None:
        await websocket.send(text)
        assert await websocket.recv() == "during"
        await websocket.send("after")
        await websocket.wait_closed()

    async with serve(upstream, "127.0.0.1", 0, compression=None) as server:
        worker = await asyncio.create_subprocess_exec(
            binary, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=_IPC_LINE_LIMIT
        )
        try:
            assert worker.stdin is not None and worker.stdout is not None
            reader, writer = worker.stdout, worker.stdin

            async def send(command: dict[str, Any]) -> None:
                writer.write(json.dumps(command).encode() + b"\n")
                await writer.drain()

            async def receive() -> dict[str, Any]:
                return json.loads(await asyncio.wait_for(reader.readline(), 10))

            await send({"type": "client_hello", "min_protocol_version": 1, "max_protocol_version": 1})
            assert (await receive())["protocol_version"] == 1
            await send(
                {
                    "type": "websocket_connect",
                    "request_id": "ws",
                    "url": f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}",
                    "headers": [],
                    "connect_timeout_ms": 5000,
                    "max_message_bytes": _IPC_LINE_LIMIT,
                    "ipc_fragments": True,
                }
            )
            assert (await receive())["type"] == "websocket_open"
            first = await receive()
            assert first["type"] == "websocket_text" and first["more"]
            parts = [first["text"]]
            await send({"type": "websocket_send_text", "request_id": "ws", "command_id": "mid", "text": "during"})
            await send({"type": "cancel", "request_id": "sync"})
            acknowledged = False
            command_accepted = False
            fragment_after_accept = False
            after_event: dict[str, Any] | None = None
            while True:
                event = await receive()
                if event["request_id"] == "sync":
                    assert event["type"] == "cancelled"
                    command_accepted = True
                    continue
                assert event["request_id"] == "ws"
                if event["type"] == "websocket_sent":
                    assert event["command_id"] == "mid" and not acknowledged
                    acknowledged = True
                    continue
                assert event["type"] == "websocket_text"
                parts.append(event["text"])
                if not event.get("more"):
                    break
                if command_accepted:
                    fragment_after_accept = True
            if fragment_after_accept:
                assert acknowledged
            while not (acknowledged and command_accepted):
                event = await receive()
                if event["request_id"] == "sync":
                    assert event["type"] == "cancelled"
                    command_accepted = True
                elif event["type"] == "websocket_sent":
                    assert event["request_id"] == "ws"
                    assert event["command_id"] == "mid" and not acknowledged
                    acknowledged = True
                else:
                    assert event["request_id"] == "ws"
                    assert event["type"] == "websocket_text"
                    assert after_event is None and not event.get("more")
                    after_event = event
            assert "".join(parts) == text
            if after_event is None:
                after_event = await receive()
            assert after_event["text"] == "after"
        finally:
            if worker.returncode is None:
                worker.kill()
                await worker.communicate()


@pytest.mark.asyncio
async def test_native_websocket_large_opaque_messages_preserve_peer_and_delivery_order() -> None:
    binary = os.environ.get("CODEX_LB_NATIVE_EGRESS_TEST_BINARY")
    if not binary:
        pytest.skip("set CODEX_LB_NATIVE_EGRESS_TEST_BINARY to run the native wire probe")
    text = "\x00" * (4 * 1024 * 1024) + "🙂"
    frame = bytes(range(256)) * 4096
    frames = [frame] * 19
    assert len(json.dumps(text).encode()) > _IPC_LINE_LIMIT
    assert 4 * ((sum(map(len, frames)) + 2) // 3) > _IPC_LINE_LIMIT
    peer_received = asyncio.Event()

    async def upstream(websocket: Any) -> None:
        if websocket.request.path == "/peer":
            async for message in websocket:
                await websocket.send(message)
        else:
            await websocket.recv()
            await websocket.send(text)
            await asyncio.wait_for(peer_received.wait(), 10)
            await websocket.send(frames)
            await websocket.send("after")
        await websocket.wait_closed()

    client = SubprocessNativeEgressClient(Path(binary))
    try:
        async with serve(upstream, "127.0.0.1", 0, compression=None) as server:
            port = server.sockets[0].getsockname()[1]
            large, peer = [
                await client.websocket(
                    NativeWebSocketRequest(
                        url=f"ws://127.0.0.1:{port}/{path}",
                        headers={},
                        connect_timeout_seconds=5,
                        max_message_bytes=_IPC_LINE_LIMIT,
                    )
                )
                for path in ("large", "peer")
            ]
            process = client._process
            try:
                await large.send_text("begin")
                await peer.send_text("peer progress")
                first = await asyncio.wait_for(large.receive(), 10)
                assert first.kind == "text" and first.text == text
                reply = await asyncio.wait_for(peer.receive(), 10)
                assert reply.kind == "text" and reply.text == "peer progress"
                peer_received.set()
                second = await asyncio.wait_for(large.receive(), 10)
                assert second.kind == "binary" and second.data == b"".join(frames)
                last = await asyncio.wait_for(large.receive(), 10)
                assert last.kind == "text" and last.text == "after"
                await peer.send_text("peer still connected")
                reply = await asyncio.wait_for(peer.receive(), 10)
                assert reply.kind == "text" and reply.text == "peer still connected"
                assert process is not None and client._process is process and process.returncode is None
            finally:
                await asyncio.gather(large.close(), peer.close(), return_exceptions=True)
    finally:
        await client.aclose()


@pytest.fixture
def bridge_parser_session() -> Any:
    return SimpleNamespace(pending_lock=anyio.Lock())


@pytest.mark.asyncio
async def test_native_websocket_oversized_integers_preserve_peer_exchanges() -> None:
    binary = os.environ.get("CODEX_LB_NATIVE_EGRESS_TEST_BINARY")
    if not binary:
        pytest.skip("set CODEX_LB_NATIVE_EGRESS_TEST_BINARY to run the native wire probe")

    async def echo(websocket: Any) -> None:
        async for text in websocket:
            await websocket.send(text)

    client = SubprocessNativeEgressClient(Path(binary))
    original_limit = sys.get_int_max_str_digits()
    sockets: list[NativeUpstreamWebSocket] = []
    try:
        # The helper must also be safe with Python's smallest enabled limit.
        sys.set_int_max_str_digits(sys.int_info.str_digits_check_threshold)
        async with serve(echo, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            for _ in range(2):
                sockets.append(
                    NativeUpstreamWebSocket(
                        await client.websocket(
                            NativeWebSocketRequest(
                                url=f"ws://127.0.0.1:{port}/responses",
                                headers={},
                                connect_timeout_seconds=5,
                                max_message_bytes=1024 * 1024,
                                interpret_responses=True,
                            )
                        )
                    )
                )
            process = client._process
            assert process is not None
            for digits in (641, 5000):
                token = "-" + "9" * digits
                for fields in (
                    f'"sequence_number":{token}',
                    f'"response":{{"extra":[{token}]}},"sequence_number":1',
                    f'"sequence_number":{token},"sequence_number":1',
                ):
                    text = '{"type":"response.output_text.delta",' + fields + "}"
                    await sockets[0].send_text(text)
                    message = await sockets[0].receive()
                    assert message.kind == "text"
                    assert message.text == text
                    assert not message.responses_interpreted
                    # The legacy parser may reject the affected frame, but it
                    # must not take down the shared IPC reader or its peers.
                    with pytest.raises(ValueError, match="integer string conversion"):
                        mixin._parse_upstream_websocket_text_frame(text, message=message)
                    for websocket in sockets:
                        healthy = '{"type":"response.output_text.delta","sequence_number":' + "9" * 640 + "}"
                        await websocket.send_text(healthy)
                        reply = await websocket.receive()
                        assert reply.kind == "text"
                        assert reply.text == healthy
                        assert reply.responses_interpreted
                        assert reply.routing is not None
                        assert reply.routing.sequence_number == int("9" * 640)
                    assert client._process is process
                    assert process.returncode is None
            for websocket in sockets:
                await websocket.close()
    finally:
        await client.aclose()
        sys.set_int_max_str_digits(original_limit)


@pytest.mark.asyncio
async def test_bridge_parser_finishes_completed_scope_without_native_helper(bridge_parser_session: Any) -> None:
    activated = False

    async def activate_scope(*_args: Any, **kwargs: Any) -> None:
        nonlocal activated
        completed_scope = kwargs["completed_delivery_scope"]
        assert completed_scope is not None
        async with bridge_parser_session.pending_lock:
            completed_scope.active = True
        activated = True

    process = AsyncMock(side_effect=activate_scope)
    harness = SimpleNamespace(_process_parsed_http_bridge_upstream_event=process)
    text = '{"type":"response.completed","response":{"id":"resp-completed"}}'
    await bridge._HTTPBridgeUpstreamEventsMixin._process_http_bridge_upstream_text(
        harness, bridge_parser_session, text, scheduler=REAL_SCHEDULER, clock=REAL_CLOCK
    )
    process.assert_awaited_once()
    assert activated is True
    assert process.await_args is not None
    assert process.await_args.args[0] is bridge_parser_session
    scope = process.await_args.kwargs["completed_delivery_scope"]
    assert scope is not None
    assert scope.active is False
    assert not bridge_parser_session.pending_lock.locked()


@pytest.mark.asyncio
async def test_native_websocket_values_and_policy_match_python(monkeypatch: pytest.MonkeyPatch) -> None:
    binary = os.environ.get("CODEX_LB_NATIVE_EGRESS_TEST_BINARY")
    if not binary:
        pytest.skip("set CODEX_LB_NATIVE_EGRESS_TEST_BINARY to run the native wire probe")
    cases = json.loads(FIXTURES.read_text())
    cases += json.loads(FIXTURES.with_name("websocket-routing-v1.json").read_text())
    prefix = '{"type":"response.output_text.delta","delta":"'
    cases.append(
        {
            "name": "interpretation_size_boundary",
            "text": prefix + "x" * (1024 * 1024 - len(prefix) - 2) + '"}',
            "interpreted": True,
            "event_type": "response.output_text.delta",
        }
    )
    cases.append(
        {
            "name": "large_opaque_object",
            "text": json.dumps({"type": "response.output_text.delta", "delta": "x" * (1024 * 1024)}),
            "interpreted": False,
            "event_type": "response.output_text.delta",
        }
    )

    async def echo(websocket: Any) -> None:
        async for text in websocket:
            await websocket.send(text)

    def reject_decode(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("native policy must reuse the IPC payload")

    client = SubprocessNativeEgressClient(Path(binary))
    try:
        async with serve(echo, "127.0.0.1", 0, max_size=2 * 1024 * 1024) as server:
            port = server.sockets[0].getsockname()[1]
            # False covers the opaque contract also used by Live WebSockets.
            for interpret in (False, True):
                websocket = NativeUpstreamWebSocket(
                    await client.websocket(
                        NativeWebSocketRequest(
                            url=f"ws://127.0.0.1:{port}/responses",
                            headers={},
                            connect_timeout_seconds=5,
                            max_message_bytes=2 * 1024 * 1024,
                            interpret_responses=interpret,
                        )
                    )
                )
                try:
                    for case in cases:
                        text = case["text"]
                        expected = mixin._parse_upstream_websocket_text_frame(text)
                        await websocket.send_text(text)
                        message = await websocket.receive()
                        assert message.kind == "text", case["name"]
                        assert message.text == text, case["name"]
                        interpreted = interpret and case["interpreted"]
                        assert message.responses_interpreted == interpreted, case["name"]
                        if interpreted:
                            assert message.payload == expected.payload, case["name"]
                            assert message.event_type == case["event_type"], case["name"]
                            assert message.routing is not None, case["name"]
                            assert message.routing.payload_response_id == mixin._websocket_response_id(
                                None, expected.payload
                            ), case["name"]
                            assert message.routing.sequence_number == expected.sequence_number, case["name"]
                        with monkeypatch.context() as patch:
                            if interpreted:
                                patch.setattr(mixin, "json", SimpleNamespace(loads=reject_decode))
                            actual = mixin._parse_upstream_websocket_text_frame(text, message=message)
                        # NaN is intentionally opaque and is not equal to itself.
                        assert json.dumps(actual.payload) == json.dumps(expected.payload), case["name"]
                        assert actual.event_type == expected.event_type, case["name"]
                        assert actual.event == expected.event, case["name"]
                        assert actual.response_id == expected.response_id, case["name"]
                        assert actual.sequence_number == expected.sequence_number, case["name"]
                        process = AsyncMock()
                        archive = Mock()
                        harness = SimpleNamespace(_process_parsed_http_bridge_upstream_event=process)
                        session = SimpleNamespace(
                            pending_lock=anyio.Lock(),
                            pending_requests=deque(),
                            upstream=SimpleNamespace(archive_received=archive),
                        )
                        expected_bridge_payload = parse_websocket_event_payload(text)
                        with monkeypatch.context() as patch:
                            if interpreted:
                                patch.setattr(bridge, "parse_websocket_event_payload", reject_decode)
                            await bridge._HTTPBridgeUpstreamEventsMixin._process_http_bridge_upstream_text(
                                harness,
                                cast(Any, session),
                                text,
                                message=message,
                                scheduler=REAL_SCHEDULER,
                                clock=REAL_CLOCK,
                            )
                        if expected_bridge_payload is None:
                            process.assert_not_awaited()
                            archive.assert_called_once()
                            continue
                        assert process.await_args is not None
                        processed = process.await_args.kwargs
                        assert json.dumps(processed["payload"]) == json.dumps(expected_bridge_payload), case["name"]
                        assert processed["text"] == text
                        assert processed["event_block"] == format_sse_event_from_text(expected_bridge_payload, text)
                        bridge_type = classify_event_type(expected_bridge_payload)
                        bridge_event = (
                            parse_sse_event_payload(expected_bridge_payload)
                            if bridge_type in _LIFECYCLE_EVENT_TYPES
                            else None
                        )
                        assert processed["response_id"] == mixin._websocket_response_id(
                            bridge_event, expected_bridge_payload
                        ), case["name"]
                finally:
                    await websocket.close()
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("interpret", [False, True], ids=["opaque", "native"])
@pytest.mark.parametrize("send_failure", [False, True], ids=["delivered", "send-failed"])
async def test_native_websocket_routing_preserves_delivery_watermarks(
    monkeypatch: pytest.MonkeyPatch, interpret: bool, send_failure: bool
) -> None:
    binary = os.environ.get("CODEX_LB_NATIVE_EGRESS_TEST_BINARY")
    if not binary:
        pytest.skip("set CODEX_LB_NATIVE_EGRESS_TEST_BINARY to run the native wire probe")

    async def echo(websocket: Any) -> None:
        async for text in websocket:
            await websocket.send(text)

    service = proxy_service.ProxyService(cast(Any, None))
    monkeypatch.setattr(service, "_touch_active_websocket_thread_affinity", AsyncMock())
    failed = AsyncMock()
    monkeypatch.setattr(service, "_fail_pending_websocket_requests", failed)
    account = cast(Any, SimpleNamespace(id="account"))
    states = [
        proxy_service._WebSocketRequestState(
            request_id=f"request-{i}",
            response_id=f"r{i}",
            archive_request_id=f"archive-{i}",
            model="gpt-5.6-sol",
            service_tier=None,
            reasoning_effort=None,
            api_key_reservation=None,
            started_at=REAL_CLOCK.monotonic(),
        )
        for i in (1, 2)
    ]
    states[1].replay_downstream_response_id = "visible-r2"
    states[1].last_downstream_sequence_number = 5
    pending = deque(states)
    pending_lock = anyio.Lock()
    control = proxy_service._WebSocketUpstreamControl()
    sent: list[str] = []

    async def send_text(text: str) -> None:
        if send_failure and json.loads(text).get("response_id") == "visible-r2":
            raise ConnectionError("downstream disconnected")
        sent.append(text)

    downstream = cast(Any, SimpleNamespace(send_text=send_text))
    client = SubprocessNativeEgressClient(Path(binary))
    try:
        async with serve(echo, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            upstream = NativeUpstreamWebSocket(
                await client.websocket(
                    NativeWebSocketRequest(
                        url=f"ws://127.0.0.1:{port}/responses",
                        headers={},
                        connect_timeout_seconds=5,
                        max_message_bytes=1024 * 1024,
                        interpret_responses=interpret,
                    )
                )
            )
            try:

                async def relay(payload: dict[str, Any], archive_id: str) -> bool:
                    text = json.dumps(payload, separators=(",", ":"))
                    await upstream.send_text(text)
                    message = await upstream.receive()
                    assert message.kind == "text"
                    assert (
                        await mixin._websocket_archive_request_id_for_message(
                            message, pending_requests=pending, pending_lock=pending_lock
                        )
                        == archive_id
                    )
                    return await mixin._process_and_forward_upstream_websocket_text(
                        service,
                        downstream,
                        upstream,
                        message=message,
                        text=text,
                        account=account,
                        account_id_value=account.id,
                        pending_requests=pending,
                        pending_lock=pending_lock,
                        client_send_lock=anyio.Lock(),
                        api_key=None,
                        upstream_control=control,
                        response_create_gate=asyncio.Semaphore(1),
                        downstream_activity=proxy_service._DownstreamWebSocketActivity(),
                        continuity_state=None,
                        codex_session_affinity=False,
                        clock=REAL_CLOCK,
                    )

                assert not await relay(
                    {
                        "type": "response.output_text.delta",
                        "response_id": "r1",
                        "sequence_number": True,
                        "delta": "one",
                    },
                    "archive-1",
                )
                assert states[0].last_downstream_sequence_number is None
                large_sequence = 10**100 + 7
                delta = {
                    "type": "response.output_text.delta",
                    "response_id": " r2 ",
                    "sequence_number": large_sequence,
                    "delta": "two",
                }
                assert await relay(delta, "archive-2") is send_failure
                assert states[1].last_downstream_sequence_number == (5 if send_failure else large_sequence)
                assert states[0].last_downstream_sequence_number is None
                if send_failure:
                    assert len(sent) == 1
                    failed.assert_awaited_once()
                else:
                    assert json.loads(sent[-1])["response_id"] == "visible-r2"
                    states[1].suppress_next_created_downstream = True
                    assert not await relay(
                        {"type": "response.created", "response": {"id": "r2"}, "sequence_number": 0},
                        "archive-2",
                    )
                    assert len(sent) == 2
                    assert states[1].last_downstream_sequence_number == large_sequence
                    with pytest.raises(mixin._WebSocketReplaySequenceRegression):
                        await relay(delta, "archive-2")
                    assert len(sent) == 2
                    failed.assert_not_awaited()
            finally:
                await upstream.close()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_native_websocket_duplicate_key_nonfinite_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    binary = os.environ.get("CODEX_LB_NATIVE_EGRESS_TEST_BINARY")
    if not binary:
        pytest.skip("set CODEX_LB_NATIVE_EGRESS_TEST_BINARY to run the native wire probe")

    async def echo(websocket: Any) -> None:
        async for text in websocket:
            await websocket.send(text)

    def reject_decode(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("native policy must reuse the IPC payload")

    client = SubprocessNativeEgressClient(Path(binary))
    try:
        async with serve(echo, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            websocket = NativeUpstreamWebSocket(
                await client.websocket(
                    NativeWebSocketRequest(
                        url=f"ws://127.0.0.1:{port}/responses",
                        headers={},
                        connect_timeout_seconds=5,
                        max_message_bytes=1024 * 1024,
                        interpret_responses=True,
                    )
                )
            )
            try:
                cases = [
                    ('{"type":"response.output_text.delta","delta":"ok","x":1e400,"x":0}', False),
                    ('{"type":"response.output_text.delta","delta":"first","delta":"last","x":1.5,"x":2.5}', True),
                ]
                for text, expect_accepted in cases:
                    await websocket.send_text(text)
                    message = await websocket.receive()
                    assert message.kind == "text"
                    assert message.responses_interpreted is True
                    assert message.payload_has_finite_numbers is expect_accepted
                    process = AsyncMock()
                    archive = Mock()
                    harness = SimpleNamespace(_process_parsed_http_bridge_upstream_event=process)
                    session = SimpleNamespace(
                        pending_lock=anyio.Lock(),
                        pending_requests=deque(),
                        upstream=SimpleNamespace(archive_received=archive),
                    )
                    expected_bridge_payload = parse_websocket_event_payload(text)
                    with monkeypatch.context() as patch:
                        patch.setattr(bridge, "parse_websocket_event_payload", reject_decode)
                        await bridge._HTTPBridgeUpstreamEventsMixin._process_http_bridge_upstream_text(
                            harness,
                            cast(Any, session),
                            text,
                            message=message,
                            scheduler=REAL_SCHEDULER,
                            clock=REAL_CLOCK,
                        )
                    if expect_accepted:
                        assert expected_bridge_payload is not None
                        process.assert_awaited_once()
                        assert process.await_args is not None
                        assert process.await_args.kwargs["payload"] == expected_bridge_payload
                    else:
                        assert expected_bridge_payload is None
                        process.assert_not_awaited()
                        archive.assert_called_once()
            finally:
                await websocket.close()
    finally:
        await client.aclose()
