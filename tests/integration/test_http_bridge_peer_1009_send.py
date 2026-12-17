"""Offline route and adapter regressions for received peer 1009 during send."""

import json
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from app.core.clients import proxy_websocket
from app.core.clients.proxy_websocket import (
    UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE,
    UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE,
    UpstreamWebSocketTransportError,
    WebsocketsUpstreamWebSocket,
)
from app.dependencies import get_proxy_service_for_app
from app.modules.proxy import service as proxy_module
from app.modules.proxy._service import support as proxy_support
from app.modules.proxy.load_balancer import AccountSelection
from tests.integration.test_http_responses_bridge import (
    _cleanup_http_bridge_sessions,  # noqa: F401
    _FakeUpstreamMessage,
    _get_account,
    _import_account,
    _install_proxy_settings,
    _make_app_settings,
    _make_dashboard_settings,
    _PromotionUpstreamWebSocket,
)


@pytest_asyncio.fixture
async def inline_bridge_transport(async_client, app_instance, monkeypatch):
    """Real routes + bridge; NO inline-image flag set (production default).

    Only upstream I/O is faked. ``core_stream_responses`` starts as a hard
    guard: the default contract must serve image requests on the bridge,
    never the raw path (tests that deliberately exercise a fallback re-patch
    it with a recorder).
    """
    monkeypatch.delenv("CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_INLINE_IMAGES_ENABLED", raising=False)
    dashboard = _make_dashboard_settings()
    dashboard.http_downstream_transport_policy = "smart"
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(enabled=True),
        dashboard_settings=dashboard,
    )
    account_id = await _import_account(async_client, "acc_inline_bounded", "inline-bounded@example.com")
    account = await _get_account(account_id)
    upstreams: list[Any] = [_PromotionUpstreamWebSocket(response_id_prefix="resp_inline_bounded")]
    state = SimpleNamespace(connects=0, upstreams=upstreams, account=account)

    async def fake_select_account_with_budget(self, *args, **kwargs):
        del self, args, kwargs
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, **kwargs):
        del self, kwargs
        return target

    async def connect(headers, access_token, account_id_header, *, base_url=None, session=None):
        del headers, access_token, account_id_header, base_url, session
        upstream = upstreams[min(state.connects, len(upstreams) - 1)]
        state.connects += 1
        return upstream

    async def fail_legacy_stream(*args, **kwargs):
        raise AssertionError(
            "raw core_stream_responses path must not be used while the default contract serves the request"
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)
    proxy_support.clear_upstream_websocket_transport_failure()
    yield state
    proxy_support.clear_upstream_websocket_transport_failure()
    await get_proxy_service_for_app(app_instance).drain_persistence_tasks(timeout_seconds=5.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/responses", "/v1/responses/"])
@pytest.mark.parametrize("peer_rejection", [True, False], ids=["peer-rejection", "local-receive-limit"])
async def test_send_close_1009_is_terminal_and_next_image_succeeds(
    async_client, inline_bridge_transport, monkeypatch, path, peer_rejection
):
    state = inline_bridge_transport
    penalty = AsyncMock()
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", penalty)
    rotate = AsyncMock()
    monkeypatch.setattr(proxy_websocket, "_rotate_after_websocket_network_failure", rotate)
    close = Close(1009, "message too big")
    exc = ConnectionClosedError(close if peer_rejection else None, close, True if peer_rejection else None)
    adapter = WebsocketsUpstreamWebSocket(cast(Any, SimpleNamespace(send=AsyncMock(side_effect=exc))))

    class Rejected(_PromotionUpstreamWebSocket):
        async def send_text(self, text):
            self.sent_text.append(text)
            await adapter.send_text(text)

    rejected = Rejected()
    state.upstreams[:] = [rejected, _PromotionUpstreamWebSocket()]
    body = {
        "model": "gpt-5.4",
        "instructions": "Return OK",
        "stream": True,
        "prompt_cache_key": "peer-1009-regression",
        "input": [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "describe"},
                    {
                        "type": "input_image",
                        "image_url": (
                            "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
                            "AAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
                        ),
                    },
                ],
            }
        ],
    }
    response = await async_client.post(path, json=body, follow_redirects=True)
    error = response.json()["error"]
    if peer_rejection:
        assert response.status_code == 400
        assert error["code"] == "payload_too_large"
        assert error["type"] == "invalid_request_error"
    else:
        assert response.status_code == 502
        assert error["code"] == UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE
        assert "Automatic replay was suppressed" in error["message"]
    rotate.assert_not_awaited()
    assert len(rejected.sent_text) == 1
    assert state.connects == 1
    penalty.assert_not_awaited()
    response = await async_client.post(path, json=body, follow_redirects=True)
    assert response.status_code == 200
    assert "response.completed" in response.text
    assert state.connects == 2
    penalty.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("via_read", "write_rejected"),
    [(False, False), (False, True), (True, False)],
    ids=["send-committed", "send-not-committed", "read-committed"],
)
async def test_anchored_full_resend_after_attributed_peer_rejection(
    async_client, app_instance, inline_bridge_transport, monkeypatch, via_read, write_rejected
):
    state = inline_bridge_transport
    close = Close(1009, "message too big")
    adapter = WebsocketsUpstreamWebSocket(
        cast(Any, SimpleNamespace(send=AsyncMock(side_effect=ConnectionClosedError(close, close, True))))
    )

    class RejectFollowup(_PromotionUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            if not self.sent_text:
                await super().send_text(text)
            else:
                self.sent_text.append(text)
                if via_read:
                    await self._messages.put(_FakeUpstreamMessage("close", close_code=1009))
                else:
                    await adapter.send_text(text)

    upstream = RejectFollowup(response_id_prefix="resp_checkpoint_parent")
    replacement = _PromotionUpstreamWebSocket(response_id_prefix="resp_checkpoint_retry")
    state.upstreams[:] = [upstream, replacement]
    durable = get_proxy_service_for_app(app_instance)._durable_bridge
    mark_rejected = (
        AsyncMock(return_value=False) if write_rejected else AsyncMock(wraps=durable.mark_operation_rejected)
    )
    monkeypatch.setattr(durable, "mark_operation_rejected", mark_rejected)

    original_input = {"role": "user", "content": [{"type": "input_text", "text": "first turn"}]}
    body = {
        "model": "gpt-5.4",
        "instructions": "Return OK",
        "prompt_cache_key": "peer-checkpoint-regression",
        "input": [original_input],
    }
    first = await async_client.post("/v1/responses", json=body)
    assert first.status_code == 200, first.text
    anchor = first.json()["id"]
    resend = {
        **body,
        "previous_response_id": anchor,
        "input": [
            original_input,
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "OK"}],
            },
            {"role": "user", "content": [{"type": "input_text", "text": "second turn"}]},
        ],
    }
    rejected = await async_client.post("/v1/responses", json=resend, headers={"x-request-id": "first-send"})
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()["error"]["code"] == "payload_too_large"
    assert len(upstream.sent_text) == 2
    assert len(replacement.sent_text) == 0

    retry = await async_client.post("/v1/responses", json=resend, headers={"x-request-id": "identical-retry"})
    assert len(upstream.sent_text) == 2
    if write_rejected:
        assert "could not record the rejection" in rejected.json()["error"]["message"]
        assert retry.status_code == 502, retry.text
        assert retry.json()["error"]["code"] == "bridge_continuity_persistence_failed"
        assert len(replacement.sent_text) == 0
    else:
        assert retry.status_code == 200, retry.text
        assert retry.json()["status"] == "completed"
        assert len(replacement.sent_text) == 1
        assert json.loads(replacement.sent_text[0])["previous_response_id"] == anchor

    mark_rejected.assert_awaited_once()
    rejected_call = mark_rejected.await_args
    assert rejected_call is not None
    assert rejected_call.kwargs["recovery_checkpoint"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("method,payload", [("send_text", "{}"), ("send_bytes", b"{}")])
@pytest.mark.parametrize("peer", [1009, 1000, 1006, None])
async def test_send_classification_requires_received_peer_1009(method, payload, peer):
    exc = ConnectionClosedError(Close(peer, "") if peer else None, Close(1009, ""), True if peer else None)
    connection = SimpleNamespace(send=AsyncMock(side_effect=exc))
    adapter = WebsocketsUpstreamWebSocket(cast(Any, connection))
    with pytest.raises(UpstreamWebSocketTransportError) as error:
        await getattr(adapter, method)(payload)
    assert (
        error.value.error_code
        == {
            1009: "stream_incomplete",
            1000: "upstream_unavailable",
            1006: "upstream_unavailable",
            None: UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE,
        }[peer]
    )
    assert error.value.close_code == (1009 if peer == 1009 else None)
    connection.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_1009_reply_to_local_heartbeat_close_keeps_liveness_provenance():
    close = ConnectionClosedError(Close(1009, ""), Close(1011, "keepalive ping timeout"), False)
    adapter = WebsocketsUpstreamWebSocket(cast(Any, SimpleNamespace(send=AsyncMock(side_effect=close))))

    with pytest.raises(UpstreamWebSocketTransportError) as error:
        await adapter.send_text("{}")

    assert error.value.error_code == UPSTREAM_WEBSOCKET_LIVENESS_TIMEOUT_CODE
    assert error.value.close_code is None
