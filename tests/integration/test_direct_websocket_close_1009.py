from __future__ import annotations

import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.core.usage.account_limits import AccountUsageLimitState
from app.dependencies import get_proxy_service_for_app
from app.modules.proxy import api as proxy_api
from app.modules.proxy import service as proxy_service
from app.modules.proxy._service.websocket import mixin as websocket_mixin_module
from app.modules.usage.authorization import OwnerAuthorization, OwnerAuthorizationKind
from tests.integration.test_proxy_websocket_responses import (
    _FakeUpstreamMessage,
    _SequencedUpstreamWebSocket,
    _websocket_settings,
)

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("path", ["/v1/responses", "/backend-api/codex/responses"])
@pytest.mark.parametrize("after_output", [False, True])
@pytest.mark.parametrize("retry_override", [False, True])
def test_direct_close_1009_is_terminal_without_replay_or_account_penalty(
    app_instance, monkeypatch, path: str, after_output: bool, retry_override: bool
) -> None:
    events = []
    if after_output:
        events.extend(
            [
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_size", "status": "in_progress"},
                        }
                    ),
                ),
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.output_text.delta",
                            "response_id": "resp_size",
                            "delta": "partial",
                            "output_index": 0,
                            "content_index": 0,
                        }
                    ),
                ),
            ]
        )
    events.append(_FakeUpstreamMessage("close", close_code=1009))
    upstream = _SequencedUpstreamWebSocket([], deferred_message_batches=[events])

    async def connect_upstream(*_args, request_state, **_kwargs):
        # The existing security-work retry carries these fallback fields onto
        # the replacement socket. Simulate that state at the adapter boundary.
        if retry_override:
            request_state.error_code_override = proxy_service._SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE
            request_state.error_message_override = "earlier authorization error"
            request_state.error_type_override = "authorization_error"
            request_state.error_param_override = "account"
        return SimpleNamespace(id="only-account"), upstream

    async def authorize_account_fresh(_self: object, _account_id: str) -> OwnerAuthorization:
        return OwnerAuthorization(OwnerAuthorizationKind.ALLOWED, AccountUsageLimitState.DISABLED)

    connect = AsyncMock(side_effect=connect_upstream)
    health = AsyncMock()
    logs = AsyncMock()
    monkeypatch.setattr(proxy_api, "_websocket_firewall_denial_response", AsyncMock(return_value=None))
    monkeypatch.setattr(proxy_api, "validate_proxy_api_key_authorization", AsyncMock(return_value=None))
    monkeypatch.setattr(
        proxy_service, "get_settings_cache", lambda: SimpleNamespace(get=AsyncMock(return_value=_websocket_settings()))
    )
    monkeypatch.setattr(proxy_service.LoadBalancer, "authorize_account_fresh", authorize_account_fresh)
    monkeypatch.setattr(proxy_service.ProxyService, "_connect_proxy_websocket", connect)
    monkeypatch.setattr(proxy_service.ProxyService, "_handle_stream_error", health)
    monkeypatch.setattr(proxy_service.ProxyService, "_write_request_log", logs)
    monkeypatch.setattr(websocket_mixin_module, "is_account_routing_unavailable", lambda _account_id: False)
    body = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": "hello"}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(path) as websocket:
            websocket.send_text(json.dumps(body))
            received = [json.loads(websocket.receive_text()) for _ in range(3 if after_output else 1)]
        assert client.portal is not None
        client.portal.call(partial(get_proxy_service_for_app(app_instance).drain_persistence_tasks, timeout_seconds=5))

    terminal = received[-1]
    error = terminal["response"]["error"] if terminal["type"] == "response.failed" else terminal["error"]
    if after_output:
        assert error["code"] == "stream_incomplete"
        assert error["type"] == "server_error"
        assert error.get("param") is None
    else:
        assert error["code"] == "payload_too_large"
        assert error["type"] == "invalid_request_error"
        assert error["param"] == "input"
    assert error["message"] != "earlier authorization error"
    if after_output:
        assert [e["delta"] for e in received if e["type"] == "response.output_text.delta"] == ["partial"]
    assert len(upstream.sent_text) == 1
    connect.assert_awaited_once()
    health.assert_not_awaited()
    assert logs.await_count == 1
    assert logs.await_args is not None
    assert logs.await_args.kwargs["error_code"] == ("stream_incomplete" if after_output else "payload_too_large")
    assert upstream.closed


@pytest.mark.parametrize("path", ["/v1/responses", "/backend-api/codex/responses"])
def test_direct_send_close_1009_clears_security_work_authorization_override(
    app_instance, monkeypatch, path: str
) -> None:
    from app.core.clients.proxy_websocket import UpstreamWebSocketTransportError

    class Send1009Upstream(_SequencedUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            self.sent_text.append(text)
            raise UpstreamWebSocketTransportError(
                "Upstream websocket closed before response.completed",
                error_code="stream_incomplete",
                close_code=1009,
            )

    upstream = Send1009Upstream([])

    async def connect_upstream(*_args, request_state, **_kwargs):
        request_state.error_code_override = proxy_service._SECURITY_WORK_AUTHORIZATION_REQUIRED_CODE
        request_state.error_message_override = "earlier authorization error"
        request_state.error_type_override = "authorization_error"
        request_state.error_param_override = "account"
        return SimpleNamespace(id="only-account"), upstream

    connect = AsyncMock(side_effect=connect_upstream)
    health = AsyncMock()
    logs = AsyncMock()
    monkeypatch.setattr(proxy_api, "_websocket_firewall_denial_response", AsyncMock(return_value=None))
    monkeypatch.setattr(proxy_api, "validate_proxy_api_key_authorization", AsyncMock(return_value=None))
    monkeypatch.setattr(
        proxy_service, "get_settings_cache", lambda: SimpleNamespace(get=AsyncMock(return_value=_websocket_settings()))
    )
    monkeypatch.setattr(proxy_service.ProxyService, "_connect_proxy_websocket", connect)
    monkeypatch.setattr(proxy_service.ProxyService, "_handle_stream_error", health)
    monkeypatch.setattr(proxy_service.ProxyService, "_write_request_log", logs)
    monkeypatch.setattr(websocket_mixin_module, "is_account_routing_unavailable", lambda _account_id: False)

    async def authorize_account_fresh(_self: object, _account_id: str) -> OwnerAuthorization:
        return OwnerAuthorization(OwnerAuthorizationKind.ALLOWED, AccountUsageLimitState.DISABLED)

    monkeypatch.setattr(proxy_service.LoadBalancer, "authorize_account_fresh", authorize_account_fresh)
    body = {
        "type": "response.create",
        "model": "gpt-5.4",
        "instructions": "",
        "input": [{"role": "user", "content": "hello"}],
        "stream": True,
    }

    with TestClient(app_instance) as client:
        with client.websocket_connect(path) as websocket:
            websocket.send_text(json.dumps(body))
            terminal = json.loads(websocket.receive_text())
        assert client.portal is not None
        client.portal.call(partial(get_proxy_service_for_app(app_instance).drain_persistence_tasks, timeout_seconds=5))

    error = terminal["response"]["error"] if terminal["type"] == "response.failed" else terminal["error"]
    assert error["code"] == "payload_too_large"
    assert error["type"] == "invalid_request_error"
    assert error["param"] == "input"
    assert error["message"] != "earlier authorization error"
    assert len(upstream.sent_text) == 1
    connect.assert_awaited_once()
    health.assert_not_awaited()
    assert logs.await_args is not None
    assert logs.await_args.kwargs["error_code"] == "payload_too_large"
