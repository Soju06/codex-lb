"""Exercise Chat instruction preservation on the smart HTTP-to-WebSocket bridge."""

import json
from dataclasses import replace

import pytest

from app.core.openai import model_registry
from app.modules.proxy import service as proxy_module
from app.modules.proxy._service.support import clear_upstream_websocket_transport_failure
from tests.integration.test_http_responses_bridge import (
    _cleanup_http_bridge_sessions,  # noqa: F401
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
        return upstreams[len(connected_accounts) - 1]

    async def reject_direct_stream(*args, **kwargs):
        pytest.fail("the Chat request left the real smart HTTP bridge for the direct stream")

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    monkeypatch.setattr(proxy_module, "core_stream_responses", reject_direct_stream)

    return connected_accounts


async def _post_chat(async_client, preference, *, message="Reply now."):
    return await async_client.post(
        "/v1/chat/completions",
        headers={"x-codex-lb-chat-instructions": preference} if preference else {},
        json={
            "model": _MODEL,
            "messages": [{"role": "system", "content": _INSTRUCTIONS}, {"role": "user", "content": message}],
            "tools": [{"type": "function", "function": {key: value for key, value in _TOOL.items() if key != "type"}}],
            "prompt_cache_key": _CACHE_KEY,
            "stream": False,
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
