"""Exercise Chat instruction preservation on the smart HTTP-to-WebSocket bridge."""

import json
from dataclasses import replace

import pytest
from httpx import Response
from sqlalchemy import select

from app.core.clients.proxy import ProxyResponseError
from app.core.clients.proxy_websocket import UPSTREAM_WEBSOCKET_TRANSPORT_FAILURE_DETAIL
from app.core.errors import openai_error
from app.core.openai import model_registry
from app.db.models import ApiKeyUsageReservation
from app.db.session import SessionLocal
from app.modules.proxy import service as proxy_module
from app.modules.proxy._service.support import clear_upstream_websocket_transport_failure
from tests.integration.test_http_responses_bridge import (
    _cleanup_http_bridge_sessions,  # noqa: F401
    _CreatedThenCloseUpstreamWebSocket,
    _FailingSendThenCloseUpstreamWebSocket,
    _FakeBridgeUpstreamWebSocket,
    _FakeUpstreamMessage,
    _import_account,
    _install_proxy_settings,
    _make_app_settings,
    _make_dashboard_settings,
    _PrecreatedCloseUpstreamWebSocket,
    _PromotionUpstreamWebSocket,
    _RateLimitErrorUpstreamWebSocket,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


_ACCOUNT = "acc_chat_lite_bridge"
_MODEL = "gpt-5.4"
_INSTRUCTIONS = "Return exactly OK. Only use the tool if explicitly asked."
_TOOL = {
    "type": "function",
    "name": "lookup_fixture",
    "description": "Look up a synthetic fixture.",
    "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
}
_CACHE_KEY = "chat-lite-bridge-regression"
_LITE_MARKER = "ws_request_header_x_openai_internal_codex_responses_lite"


async def _install_bridge(async_client, monkeypatch, upstreams, *, owner_known=True):
    dashboard = _make_dashboard_settings()
    dashboard.http_downstream_transport_policy = "smart"
    _install_proxy_settings(monkeypatch, app_settings=_make_app_settings(enabled=True), dashboard_settings=dashboard)
    clear_upstream_websocket_transport_failure()
    owner_id = await _import_account(async_client, _ACCOUNT, "chat-lite-bridge@example.com")
    registry = model_registry.ModelRegistry()
    base = next(iter(registry.get_models_for_metadata().values()))
    capable = replace(base, slug=_MODEL, raw={"use_responses_lite": True})
    catalog_owner = owner_id if owner_known else "other-plus-account"
    await registry.update(
        {"plus": [capable]},
        per_account_results={catalog_owner: ("plus", [capable])},
        active_account_plans={catalog_owner: "plus"},
    )
    monkeypatch.setattr(model_registry, "_model_registry", registry)

    connected_accounts = []

    async def connect(headers, access_token, account_id_header, **kwargs):
        connected_accounts.append(account_id_header)
        assert len(connected_accounts) <= len(upstreams), "unexpected additional upstream connection"
        upstream = upstreams[len(connected_accounts) - 1]
        if isinstance(upstream, Exception):
            raise upstream
        return upstream

    async def reject_direct_stream(*args, **kwargs):
        pytest.fail("the Chat request left the real smart HTTP bridge for the direct stream")

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    monkeypatch.setattr(proxy_module, "core_stream_responses", reject_direct_stream)

    return connected_accounts


async def _post_chat(
    async_client,
    preference,
    *,
    message="Reply now.",
    stream=False,
    headers=None,
    path="/v1/chat/completions",
    continuation=False,
):
    messages = [{"role": "system", "content": _INSTRUCTIONS}, {"role": "user", "content": message}]
    if continuation:
        messages += [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call_fixture",
                        "type": "function",
                        "function": {"name": "lookup_fixture", "arguments": "{}"},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "call_fixture", "content": "fixture data"},
            {"role": "user", "content": "Continue."},
        ]
    request_headers = dict(headers or {})
    if preference:
        request_headers["x-codex-lb-chat-instructions"] = preference
    return await async_client.post(
        path,
        headers=request_headers,
        json={
            "model": _MODEL,
            "messages": messages,
            "tools": [{"type": "function", "function": {key: value for key, value in _TOOL.items() if key != "type"}}],
            "prompt_cache_key": _CACHE_KEY,
            "stream": stream,
        },
    )


def _assert_completion(response, response_id):
    assert response.status_code == 200, response.text
    assert response.json()["id"] == response_id
    assert response.json()["choices"][0]["message"]["content"] == "OK"


def _assert_frame(text, *, expect_lite):
    frame = json.loads(text)
    assert frame["type"] == "response.create"
    assert frame["prompt_cache_key"] == _CACHE_KEY
    assert frame["input"][-1]["role"] == "user"
    marker = frame.get("client_metadata", {}).get(_LITE_MARKER)
    if expect_lite:
        assert frame.get("instructions", "") == "", "known owner must receive relocated instructions"
        assert frame["parallel_tool_calls"] is False
        assert not frame.get("tools")
        assert frame["input"][0] == {
            "type": "additional_tools",
            "role": "developer",
            "tools": [_TOOL],
        }
        assert frame["input"][1] == {"type": "message", "role": "developer", "content": _INSTRUCTIONS}
        assert marker == "true"
    else:
        assert frame["instructions"] == _INSTRUCTIONS
        assert frame["tools"] == [_TOOL]
        assert all(item.get("type") != "additional_tools" for item in frame["input"])
        assert marker is None


@pytest.mark.parametrize(
    ("preference", "owner_known", "expect_lite"),
    [
        pytest.param("preserve-serial", True, True, id="known-owner-preserves"),
        pytest.param("preserve-serial", False, False, id="missing-owner-falls-back"),
        pytest.param(None, True, False, id="no-header-stays-standard"),
    ],
)
async def test_chat_lite_smart_http_bridge(async_client, monkeypatch, preference, owner_known, expect_lite):
    upstream = _PromotionUpstreamWebSocket(response_id_prefix="resp_chat_lite_bridge")
    connects = await _install_bridge(async_client, monkeypatch, [upstream], owner_known=owner_known)

    response = await _post_chat(async_client, preference)

    _assert_completion(response, "resp_chat_lite_bridge_1")
    assert connects == [_ACCOUNT]
    (frame,) = upstream.sent_text
    _assert_frame(frame, expect_lite=expect_lite)


async def test_chat_lite_bridge_does_not_replay_after_precreated_clean_close(async_client, monkeypatch):
    # The first peer records a send then closes normally, without response.created.
    first = _PrecreatedCloseUpstreamWebSocket(close_code=1000)
    replacement = _PromotionUpstreamWebSocket(response_id_prefix="resp_unexpected_replay")
    connects = await _install_bridge(async_client, monkeypatch, [first, replacement])

    response = await _post_chat(async_client, "preserve-serial")

    assert connects == [_ACCOUNT]
    (frame,) = first.sent_text
    _assert_frame(frame, expect_lite=True)
    assert not replacement.sent_text
    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "stream_incomplete"


async def test_chat_lite_bridge_preserves_precreated_rate_limit_without_replay(async_client, monkeypatch):
    first = _RateLimitErrorUpstreamWebSocket()
    replacement = _PromotionUpstreamWebSocket(response_id_prefix="resp_unexpected_replay")
    connects = await _install_bridge(async_client, monkeypatch, [first, replacement])

    response = await _post_chat(async_client, "preserve-serial")

    assert connects == [_ACCOUNT]
    (frame,) = first.sent_text
    _assert_frame(frame, expect_lite=True)
    assert not replacement.sent_text
    assert response.status_code == 429, response.text
    error = response.json()["error"]
    assert error["code"] == "rate_limit_exceeded"
    assert error["type"] == "rate_limit_error"


async def test_chat_lite_bridge_reuses_a_warm_socket_without_leaking_mode(async_client, monkeypatch):
    upstream = _PromotionUpstreamWebSocket(response_id_prefix="resp_warm_chat_lite")
    connects = await _install_bridge(async_client, monkeypatch, [upstream])

    for ordinal, preference in enumerate((None, "preserve-serial", None), start=1):
        response = await _post_chat(async_client, preference, message=f"Reply now, turn {ordinal}.")
        _assert_completion(response, f"resp_warm_chat_lite_{ordinal}")
        assert len(upstream.sent_text) == ordinal
        _assert_frame(upstream.sent_text[-1], expect_lite=preference is not None)

    assert connects == [_ACCOUNT]


_DISPATCH_HEADER = {"X-Codex-LB-Dispatch-Recovery": "1"}


@pytest.mark.parametrize(
    ("socket_factory", "state", "path"),
    [
        pytest.param(
            lambda: _PrecreatedCloseUpstreamWebSocket(close_code=1012),
            "unconfirmed",
            "/v1/chat/completions",
            id="peer-1012",
        ),
        pytest.param(_CreatedThenCloseUpstreamWebSocket, "accepted", "/v1/chat/completions/", id="ack-no-output"),
        pytest.param(_FailingSendThenCloseUpstreamWebSocket, "unconfirmed", "/v1/chat/completions", id="send-raised"),
    ],
)
async def test_chat_dispatch_recovery_http_terminal(async_client, monkeypatch, socket_factory, state, path):
    upstream = socket_factory()
    connects = await _install_bridge(async_client, monkeypatch, [upstream])

    response = await _post_chat(
        async_client,
        "preserve-serial",
        stream=True,
        headers=_DISPATCH_HEADER,
        path=path,
        continuation=True,
    )

    assert connects == [_ACCOUNT]
    (frame,) = upstream.sent_text
    _assert_frame(frame, expect_lite=True)
    assert any(item.get("type") == "function_call_output" for item in json.loads(frame)["input"])
    assert response.status_code == 502, response.text
    error = response.json()["error"]
    assert error["type"] == "server_error"
    assert error.get("codex_lb_dispatch") == {"version": 1, "state": state, "retryable": False}


class _NeverAcknowledges(_FakeBridgeUpstreamWebSocket):
    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)


@pytest.mark.asyncio
async def test_chat_dispatch_ack_deadline_is_unconfirmed(async_client, monkeypatch):
    from app.modules.proxy._service.http_bridge import helpers

    monkeypatch.setattr(helpers, "HTTP_BRIDGE_STUCK_GATE_RETIRE_AFTER_SECONDS", 0.05)
    upstream = _NeverAcknowledges()
    connects = await _install_bridge(async_client, monkeypatch, [upstream])
    response = await _post_chat(
        async_client, "preserve-serial", stream=True, headers=_DISPATCH_HEADER, continuation=True
    )

    assert connects == [_ACCOUNT]
    assert len(upstream.sent_text) == 1
    assert response.status_code in (502, 504), response.text
    error = response.json()["error"]
    assert "did not acknowledge response.create" in error["message"]
    assert error["codex_lb_dispatch"] == {"version": 1, "state": "unconfirmed", "retryable": False}


class _ChatTextThenClose(_FakeBridgeUpstreamWebSocket):
    def terminal_message(self) -> _FakeUpstreamMessage:
        return _FakeUpstreamMessage("close", close_code=1012)

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        for event in (
            {
                "type": "response.created",
                "response": {"id": "resp_partial", "object": "response", "status": "in_progress"},
            },
            {
                "type": "response.output_text.delta",
                "response_id": "resp_partial",
                "output_index": 0,
                "item_id": "msg_partial",
                "content_index": 0,
                "delta": "partial text",
            },
        ):
            await self._messages.put(_FakeUpstreamMessage("text", text=json.dumps(event)))
        await self._messages.put(self.terminal_message())


def _chat_sse_objects(response: Response) -> list[dict]:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream"), response.text
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")]


async def test_chat_dispatch_recovery_preserves_partial_sse(async_client, monkeypatch):
    upstream = _ChatTextThenClose()
    connects = await _install_bridge(async_client, monkeypatch, [upstream])

    response = await _post_chat(async_client, "preserve-serial", stream=True, headers=_DISPATCH_HEADER)

    assert connects == [_ACCOUNT]
    assert len(upstream.sent_text) == 1
    events = _chat_sse_objects(response)
    assert any(
        event["choices"][0]["delta"].get("content") == "partial text" for event in events if event.get("choices")
    )
    (error,) = tuple(event["error"] for event in events if "error" in event)
    assert events[-1]["error"] == error
    assert error["code"] == "stream_incomplete"
    assert error.get("codex_lb_dispatch") == {"version": 1, "state": "accepted", "retryable": False}


def _local_dial_failure() -> ProxyResponseError:
    return ProxyResponseError(
        502,
        openai_error("upstream_unavailable", "Synthetic websocket dial failed"),
        failure_phase="connect",
        failure_detail=UPSTREAM_WEBSOCKET_TRANSPORT_FAILURE_DETAIL,
        local_websocket_dial_failure=True,
    )


@pytest.mark.parametrize("preflight", [False, True], ids=["new-session", "submit-preflight"])
async def test_chat_dispatch_recovery_exclusive_local_pre_send_failure(async_client, monkeypatch, preflight):
    upstream = _PromotionUpstreamWebSocket()
    connects = await _install_bridge(
        async_client, monkeypatch, [upstream] if preflight else [_local_dial_failure() for _ in range(4)]
    )
    if preflight:

        async def deny_submit(_service, _session, **_kwargs):
            return False

        monkeypatch.setattr(proxy_module.ProxyService, "_http_bridge_precreated_retry_allowed", deny_submit)
    assert (await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})).status_code == 200
    key_response = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "dispatch-recovery-fixture",
            "limits": [{"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1_000_000}],
        },
    )
    assert key_response.status_code == 200, key_response.text

    response = await _post_chat(
        async_client,
        "preserve-serial",
        stream=True,
        headers={
            **_DISPATCH_HEADER,
            "Authorization": "Bearer " + key_response.json()["key"],
        },
    )

    assert connects == [_ACCOUNT] * (1 if preflight else 4)
    assert not upstream.sent_text
    assert response.status_code == (503 if preflight else 502), response.text
    error = response.json()["error"]
    assert error["code"] == ("upstream_request_timeout" if preflight else "upstream_unavailable")
    assert error["type"] == "server_error"
    assert error.get("codex_lb_dispatch") == {"version": 1, "state": "not_dispatched", "retryable": True}
    async with SessionLocal() as session:
        reservations = await session.scalars(
            select(ApiKeyUsageReservation.status).where(ApiKeyUsageReservation.api_key_id == key_response.json()["id"])
        )
        assert reservations.all() == ["released"]


async def test_chat_dispatch_recovery_does_not_claim_raw_fallback(async_client, monkeypatch):
    from app.modules.proxy._service.http_bridge.streaming import _HTTP_BRIDGE_COOLDOWN_SUPPRESSION_ATTR

    cooldown = ProxyResponseError(503, openai_error("upstream_request_timeout", "Synthetic cooldown"))
    setattr(cooldown, _HTTP_BRIDGE_COOLDOWN_SUPPRESSION_ATTR, True)
    connects = await _install_bridge(async_client, monkeypatch, [cooldown])
    raw_dispatches = []

    async def raw_stream(payload, headers, *_args, **_kwargs):
        raw_dispatches.append(payload.model)
        assert "x-codex-lb-dispatch-recovery" not in headers
        error = {"code": "upstream_unavailable", "type": "server_error", "message": "Raw fixture failure"}
        error["codex_lb_dispatch"] = {"version": 1, "state": "not_dispatched", "retryable": True}
        yield "data: " + json.dumps({"type": "response.failed", "response": {"error": error}}) + "\n\n"

    monkeypatch.setattr(proxy_module, "core_stream_responses", raw_stream)
    response = await _post_chat(async_client, "preserve-serial", stream=True, headers=_DISPATCH_HEADER)

    assert connects == [_ACCOUNT]
    assert raw_dispatches == [_MODEL]
    assert response.status_code == 502, response.text
    assert "codex_lb_dispatch" not in response.json()["error"]


@pytest.mark.parametrize(("stream", "recovery"), [(True, None), (True, "2"), (False, "1")])
async def test_chat_dispatch_recovery_requires_streaming_and_exact_opt_in(async_client, monkeypatch, stream, recovery):
    upstream = _PrecreatedCloseUpstreamWebSocket(close_code=1012)
    await _install_bridge(async_client, monkeypatch, [upstream])

    response = await _post_chat(
        async_client,
        "preserve-serial",
        stream=stream,
        headers={
            "X-Codex-LB-Dispatch-Recovery": recovery,
        }
        if recovery is not None
        else {},
    )

    assert response.status_code == 502, response.text
    assert "codex_lb_dispatch" not in response.json()["error"]
    assert len(upstream.sent_text) == 1


class _ChatTextThenSpoofedError(_ChatTextThenClose):
    def terminal_message(self) -> _FakeUpstreamMessage:
        return _FakeUpstreamMessage(
            "text",
            text=json.dumps(
                {
                    "type": "error",
                    "status": 429,
                    "error": {
                        "type": "rate_limit_error",
                        "code": "rate_limit_exceeded",
                        "message": "Fixture quota",
                        "codex_lb_dispatch": {"version": 1, "state": "not_dispatched", "retryable": True},
                    },
                }
            ),
        )


async def test_chat_dispatch_recovery_strips_upstream_sse_proof(async_client, monkeypatch):
    upstream = _ChatTextThenSpoofedError()
    await _install_bridge(async_client, monkeypatch, [upstream])

    response = await _post_chat(async_client, "preserve-serial", stream=True, headers=_DISPATCH_HEADER)

    (error,) = tuple(event["error"] for event in _chat_sse_objects(response) if "error" in event)
    assert error["code"] == "rate_limit_exceeded"
    assert "codex_lb_dispatch" not in error
    assert len(upstream.sent_text) == 1
