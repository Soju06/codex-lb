"""Wire and real connector coverage for the local Chat retry budget."""

import asyncio
import json
import os
import socket
from pathlib import Path

import pytest
import uvicorn
from websockets.asyncio.server import serve

from app.core.clients import proxy_websocket
from app.modules.proxy import service as proxy_module
from tests.integration.test_chat_bridge_request_recovery import _chat_key, _install_pool, _reservation_statuses
from tests.integration.test_chat_lite_bridge import (
    _DISPATCH_HEADER,
    _ChatTextThenSpoofedError,
    _install_bridge,
    _local_dial_failure,
    _post_chat,
)
from tests.integration.test_http_responses_bridge import (
    _cleanup_http_bridge_sessions,  # noqa: F401
    _install_proxy_settings,
    _make_app_settings,
    _make_dashboard_settings,
    _PrecreatedCloseUpstreamWebSocket,
    _PromotionUpstreamWebSocket,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
_HEADER = "X-Codex-LB-Pre-Dispatch-Retry"


def _retry(count, ms=0):
    return {_HEADER: f"v=1; retries={count}; initial-backoff-ms={ms}"}


async def test_explicit_zero_retries_keeps_the_first_failure(async_client, monkeypatch):
    upstream = _PromotionUpstreamWebSocket()
    connects = await _install_bridge(async_client, monkeypatch, [_local_dial_failure(), upstream])

    response = await _post_chat(async_client, None, stream=True, headers=_retry(0))

    assert len(connects) == 1
    assert not upstream.sent_text
    assert response.status_code == 502, response.text
    assert "codex_lb_dispatch" not in response.json()["error"]


@pytest.mark.parametrize(
    "headers",
    [
        _retry(6),
        _retry(-1),
        _retry(1, 10001),
        {_HEADER: "v=2; retries=1; initial-backoff-ms=0"},
        {_HEADER: "v=1; retries=1"},
        {_HEADER: "v=1; retries=1; initial-backoff-ms=0; unexpected=1"},
        {_HEADER: "v=1; retries=1; initial-backoff-ms=0, v=1; retries=1; initial-backoff-ms=0"},
        {**_retry(1), **_DISPATCH_HEADER},
    ],
)
async def test_invalid_retry_header_is_rejected_before_dial(async_client, monkeypatch, headers):
    connects = await _install_bridge(async_client, monkeypatch, [_PromotionUpstreamWebSocket()])

    response = await _post_chat(async_client, None, stream=True, headers=headers)

    assert response.status_code == 400, response.text
    assert not connects


async def test_malformed_retry_header_precedes_opportunistic_capacity(async_client, monkeypatch):
    from fastapi.responses import JSONResponse

    from app.modules.proxy import api

    await _install_bridge(async_client, monkeypatch, [])

    async def reject(*_args, **_kwargs):
        return JSONResponse({"error": "fixture capacity"}, status_code=429)

    monkeypatch.setattr(api, "_opportunistic_admission_denial", reject)
    opted_in = await _post_chat(async_client, None, stream=True, headers=_retry(6))
    legacy = await _post_chat(async_client, None, stream=True)
    assert opted_in.status_code == 400 and legacy.status_code == 429


class _LoopbackPeer:
    def __init__(self, *, stall_handshakes):
        self.stall_handshakes = stall_handshakes
        self.handshakes = 0
        self.model_sends = 0
        self.release_stalled = asyncio.Event()

    async def process_request(self, connection, request):
        del connection
        assert request.path == "/backend-api/codex/responses"
        assert _HEADER.lower() not in request.headers
        self.handshakes += 1
        if self.handshakes <= self.stall_handshakes:
            # No response to the upgrade. The actual client open_timeout
            # (not a mocked exception or failure code) closes its socket.
            await self.release_stalled.wait()
        return None

    async def respond(self, ws):
        async for text in ws:
            self.model_sends += 1
            assert json.loads(text)["type"] == "response.create"
            identifier = f"resp_loopback_{self.model_sends}"
            await ws.send(json.dumps({"type": "response.created", "response": {"id": identifier}}))
            await ws.send(
                json.dumps({"type": "response.output_text.delta", "delta": "OK", "output_index": 0, "content_index": 0})
            )
            await ws.send(
                json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": identifier,
                            "object": "response",
                            "status": "completed",
                            "output": [
                                {
                                    "type": "message",
                                    "role": "assistant",
                                    "content": [{"type": "output_text", "text": "OK"}],
                                }
                            ],
                            "usage": {"input_tokens": 4, "output_tokens": 1, "total_tokens": 5},
                        },
                    }
                )
            )


def _loopback_transport(monkeypatch, port):
    settings = proxy_websocket.get_settings().model_copy(
        update={
            "upstream_base_url": f"http://127.0.0.1:{port}/backend-api",
            "upstream_connect_timeout_seconds": 0.2,
            "upstream_websocket_trust_env": False,
        }
    )
    monkeypatch.setattr(proxy_websocket, "get_settings", lambda: settings)
    monkeypatch.setattr(proxy_websocket, "discover_native_egress_client", lambda: None)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", proxy_websocket.connect_responses_websocket)


@pytest.mark.parametrize(
    ("preference", "headers", "path", "stall", "expected_status", "counts"),
    [
        (None, _DISPATCH_HEADER, "/v1/chat/completions", 4, 502, (4, 0)),
        (None, _retry(0), "/v1/chat/completions", 1, 502, (1, 0)),
        (None, _retry(1), "/v1/chat/completions", 1, 200, (2, 1)),
        ("preserve-serial", _retry(1), "/v1/chat/completions/", 1, 200, (2, 1)),
        (None, _retry(1), "/v1/chat/completions", 2, 502, (2, 0)),
    ],
)
async def test_real_loopback_ws_open_timeout(
    async_client, monkeypatch, preference, headers, path, stall, expected_status, counts
):
    await _install_bridge(async_client, monkeypatch, [])
    peer = _LoopbackPeer(stall_handshakes=stall)
    async with serve(peer.respond, "127.0.0.1", 0, process_request=peer.process_request) as server:
        _loopback_transport(monkeypatch, server.sockets[0].getsockname()[1])
        try:
            response = await _post_chat(async_client, preference, stream=True, headers=headers, path=path)
        finally:
            peer.release_stalled.set()
    assert (peer.handshakes, peer.model_sends) == counts, response.text
    assert response.status_code == expected_status, response.text
    if expected_status == 200:
        assert response.text.count("data: [DONE]") == 1 and '"content":"OK"' in response.text
    else:
        error = response.json()["error"]
        assert error["code"] == "upstream_unavailable"
        if headers == _DISPATCH_HEADER:
            assert error["codex_lb_dispatch"] == {"version": 1, "state": "not_dispatched", "retryable": True}
        else:
            assert "codex_lb_dispatch" not in error


async def test_external_sdk_loopback(async_client, app_instance, monkeypatch):
    """Optional single-run fixture for the stock DSH SDK with a temp-directory handoff."""
    target = os.environ.get("CLB_CHAT_RETRY_SDK_EXCHANGE")
    if not target:
        pytest.skip("set CLB_CHAT_RETRY_SDK_EXCHANGE to an isolated, fresh output directory")
    output = Path(target)
    assert output.is_dir() and not any(output.iterdir())
    await _install_bridge(async_client, monkeypatch, [])
    # Use the existing WS policy without asking the new header to route.
    _install_proxy_settings(
        monkeypatch, app_settings=_make_app_settings(enabled=True), dashboard_settings=_make_dashboard_settings()
    )
    peer = _LoopbackPeer(stall_handshakes=1)
    post_count = 0
    retry_header_seen = False
    post_done = asyncio.Event()

    async def app(scope, receive, send):
        nonlocal post_count, retry_header_seen
        if scope["type"] == "http" and scope["method"] == "POST":
            assert scope["path"] in ("/v1/chat/completions", "/v1/chat/completions/")
            post_count += 1
            retry_header_seen = [v for k, v in scope["headers"] if k.decode() == _HEADER.lower()] == [
                b"v=1; retries=1; initial-backoff-ms=100"
            ]
            try:
                await app_instance(scope, receive, send)
            finally:
                post_done.set()
        else:
            await app_instance(scope, receive, send)

    async with serve(peer.respond, "127.0.0.1", 0, process_request=peer.process_request) as server:
        _loopback_transport(monkeypatch, server.sockets[0].getsockname()[1])
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            assert port != 2455
            http = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", lifespan="off", log_level="error"))
            runner = asyncio.create_task(http.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(5):
                    while not http.started:
                        await asyncio.sleep(0.01)
                (output / "endpoint.json").write_text(
                    json.dumps(
                        {
                            "baseURL": f"http://127.0.0.1:{port}/v1",
                            "apiKey": "fixture-only",
                            "model": "gpt-5.4",
                            "maxRetries": 1,
                            "initialBackoffMs": 100,
                        }
                    ),
                    encoding="utf-8",
                )
                await asyncio.wait_for(post_done.wait(), timeout=150)
                await asyncio.sleep(0.5)
            finally:
                http.should_exit = True
                peer.release_stalled.set()
                await runner
    observed = {"post_count": post_count, "handshakes": peer.handshakes, "model_sends": peer.model_sends}
    (output / "counts.json").write_text(json.dumps(observed), encoding="utf-8")
    assert observed == {"post_count": 1, "handshakes": 2, "model_sends": 1}
    assert retry_header_seen


async def test_retry_delay_that_does_not_fit_deadline_keeps_transport_error(async_client, monkeypatch):
    connects = await _install_bridge(async_client, monkeypatch, [_local_dial_failure()])
    from app.modules.proxy._service.http_bridge import streaming

    monkeypatch.setattr(streaming, "_http_bridge_request_budget_seconds", lambda _settings: 1.0)
    response = await _post_chat(async_client, None, stream=True, headers=_retry(5, 10000))

    assert len(connects) == 1
    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "upstream_unavailable"


async def test_sdk_shaped_smart_raw_remains_raw(async_client, monkeypatch):
    connects = await _install_bridge(async_client, monkeypatch, [])
    raw_proofs = []

    async def raw(_payload, headers, *_args, **_kwargs):
        raw_proofs.append(_HEADER.lower() not in headers)
        yield 'data: {"type":"response.created","response":{"id":"resp_raw"}}\n\n'
        yield 'data: {"type":"response.output_text.delta","delta":"OK","output_index":0,"content_index":0}\n\n'
        yield 'data: {"type":"response.completed","response":{"id":"resp_raw","status":"completed"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", raw)
    response = await async_client.post(
        "/v1/chat/completions",
        headers=_retry(5),
        json={
            "model": "gpt-5.4",
            "messages": [{"role": "user", "content": "test"}],
            "stream": True,
            "stream_options": {"include_usage": True},
        },
    )

    assert response.status_code == 200, response.text
    assert response.text.count("data: [DONE]") == 1
    assert raw_proofs == [True] and not connects


@pytest.mark.parametrize("disconnect", [False, True])
async def test_no_reconnect_after_downstream_keepalive_or_disconnect(
    async_client, app_instance, monkeypatch, disconnect
):
    from app.modules.proxy import api

    connects = await _install_bridge(async_client, monkeypatch, [_local_dial_failure()])
    initial_dial = asyncio.Event()
    fixture_connect = proxy_module.connect_responses_websocket

    async def connect(*args, **kwargs):
        try:
            return await fixture_connect(*args, **kwargs)
        finally:
            initial_dial.set()

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    dashboard = _make_dashboard_settings()
    settings = _make_app_settings(enabled=True).model_copy(update={"sse_keepalive_interval_seconds": 0.02})
    _install_proxy_settings(monkeypatch, app_settings=settings, dashboard_settings=dashboard)
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setattr(api, "_CHAT_COMPLETIONS_STARTUP_ERROR_PROBE_SECONDS", 0.03)
    monkeypatch.setattr(api, "_CAPACITY_STARTUP_SIGNAL_DISCOVERY_SECONDS", 0.02)
    from httpx import ASGITransport, AsyncClient

    outputs = []
    gone = asyncio.Event()

    async def transport_app(scope, receive, send):
        # ASGI 2.4 Starlette normally doesn't listen for disconnect unless
        # a send fails, leaving quiet/buffering streams blind between writes.
        scope["asgi"] = {"version": "3.0", "spec_version": "2.4"}
        if disconnect:

            async def receive_disconnect():
                if not getattr(receive_disconnect, "seen_body", False):
                    item = await receive()
                    receive_disconnect.seen_body = not item.get("more_body", False)
                    return item
                await gone.wait()
                return {"type": "http.disconnect"}
        else:
            receive_disconnect = receive

        async def capture(message):
            if disconnect and message["type"] == "http.response.start":
                await initial_dial.wait()
                gone.set()
            if message["type"] == "http.response.body":
                outputs.append(message.get("body", b""))
            await send(message)

        await app_instance(scope, receive_disconnect, capture)
        if disconnect and not outputs:
            # ASGITransport is an in-process collector; real TCP is already
            # gone. Let its harness receive a sentinel to complete normally.
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async with AsyncClient(transport=ASGITransport(app=transport_app), base_url="http://testserver") as client:
        await asyncio.wait_for(_post_chat(client, None, stream=True, headers=_retry(1, 400)), timeout=2)
    assert len(connects) == 1
    if disconnect:
        assert not outputs
    else:
        assert any(chunk.startswith(b":") for chunk in outputs)


@pytest.mark.parametrize("peer_type", [_PrecreatedCloseUpstreamWebSocket, _ChatTextThenSpoofedError])
async def test_configured_retry_does_not_resend_a_sent_frame(async_client, monkeypatch, peer_type):
    upstream = peer_type()
    spare = _PromotionUpstreamWebSocket()
    connects = await _install_bridge(async_client, monkeypatch, [upstream, spare])
    response = await _post_chat(async_client, None, stream=True, headers=_retry(5))

    assert len(connects) == len(upstream.sent_text) == 1
    assert not spare.sent_text
    assert "codex_lb_dispatch" not in response.text
    if peer_type is _PrecreatedCloseUpstreamWebSocket:
        assert response.status_code == 502, response.text
    else:
        assert response.status_code == 200 and response.text.count("data: [DONE]") == 1


async def test_configured_retry_uses_one_reservation(async_client, monkeypatch):
    connects = await _install_bridge(async_client, monkeypatch, [_local_dial_failure(), _PromotionUpstreamWebSocket()])
    key_id, headers = await _chat_key(async_client)
    response = await _post_chat(
        async_client, "preserve-serial", stream=True, headers={"Authorization": headers["Authorization"], **_retry(1)}
    )

    assert response.status_code == 200, response.text
    assert response.text.count("data: [DONE]") == 1
    assert len(connects) == 2
    assert await _reservation_statuses(key_id) == ["finalized"]


@pytest.mark.parametrize("replacement_fails", [False, True])
async def test_configured_retry_does_not_mix_with_quota_account_walk(async_client, monkeypatch, replacement_fails):
    attempts = await _install_pool(async_client, monkeypatch, 2, 1)
    pool_connect = proxy_module.connect_responses_websocket
    dial_failures = 0

    async def connect(*args, **kwargs):
        nonlocal dial_failures
        if replacement_fails and attempts:
            dial_failures += 1
            raise _local_dial_failure()
        return await pool_connect(*args, **kwargs)

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    response = await _post_chat(async_client, None, stream=True, headers=_retry(5 if replacement_fails else 0))

    if replacement_fails:
        assert response.status_code == 502, response.text
        assert dial_failures == 1 and len(attempts) == 1
    else:
        assert response.status_code == 200 and response.text.count("data: [DONE]") == 1
        assert len({account_id for account_id, _ in attempts}) == 2
    assert all(len(upstream.sent_text) == 1 for _, upstream in attempts)


@pytest.mark.parametrize("budget", [0, 1])
async def test_native_timeout_uses_only_the_configured_budget(async_client, monkeypatch, budget):
    from app.core.clients.native_egress import NativeWebSocketOpenTimeout

    native_dials = 0

    class NativePeer:
        async def websocket(self, _request):
            nonlocal native_dials
            native_dials += 1
            raise NativeWebSocketOpenTimeout("fixture timeout", failure_phase="connect", retryable_same_contract=True)

    await _install_pool(async_client, monkeypatch, 2, 0)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", proxy_websocket.connect_responses_websocket)
    monkeypatch.setattr(proxy_websocket, "discover_native_egress_client", NativePeer)
    response = await _post_chat(async_client, None, stream=True, headers=_retry(budget))

    assert response.status_code == 502, response.text
    assert native_dials == 1 + budget


async def test_upgrade_failure_does_not_fall_into_raw_on_configured_bridge(async_client, monkeypatch):
    from app.core.clients.proxy import ProxyResponseError
    from app.core.errors import openai_error

    error = ProxyResponseError(
        503,
        openai_error("upstream_error", "upgrade rejected"),
        failure_phase="connect",
        failure_detail=proxy_websocket.UPSTREAM_WEBSOCKET_TRANSPORT_FAILURE_DETAIL,
    )
    connects = await _install_bridge(async_client, monkeypatch, [error])
    response = await _post_chat(async_client, None, stream=True, headers=_retry(0))

    assert response.status_code == 503, response.text
    assert len(connects) == 1


async def test_disconnect_during_second_dial_stops_before_send(async_client, app_instance, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    upstream = _PromotionUpstreamWebSocket()
    connects = await _install_bridge(async_client, monkeypatch, [_local_dial_failure(), upstream])
    fixture_connect = proxy_module.connect_responses_websocket
    gone = asyncio.Event()

    async def connect(*args, **kwargs):
        opened = await fixture_connect(*args, **kwargs)
        gone.set()
        return opened

    async def transport_app(scope, receive, send):
        async def receive_disconnect():
            if gone.is_set():
                return {"type": "http.disconnect"}
            return await receive()

        await app_instance(scope, receive_disconnect, send)

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    async with AsyncClient(transport=ASGITransport(app=transport_app), base_url="http://testserver") as client:
        with pytest.raises(asyncio.CancelledError):
            await _post_chat(client, None, stream=True, headers=_retry(1))
    assert len(connects) == 2 and not upstream.sent_text
