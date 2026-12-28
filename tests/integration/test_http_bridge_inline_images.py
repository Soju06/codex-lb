"""Bounded inline-image bridge contract + WS close 1009 (allow-bounded-inline-images-on-bridge,
bypass-oversize-inline-images-to-http).

Real `/v1/responses` and `/backend-api/codex/responses` routes drive the
existing HTTP responses bridge with NO inline-image flag set (the production
default is on): admissible inline images (up to 5,000,000 decoded bytes) ride
the bridge session verbatim (connection reuse, ``prompt_cache_key`` continuity),
shape-valid inline images decoding above 5,000,000 bytes bypass the bridge and
force upstream HTTP (even under ``always_websocket``, with no account penalty
and follow-up text turns staying bridged), an over-budget complete frame for
admitted images is rejected with the explicit 400 ``payload_too_large`` before
any upstream send (lane settled, same account serves the next request), the
explicit-false rollback restores the blanket bypass, and an upstream websocket
close 1009 is terminal (400 for a lone unacknowledged send, SSE
``response.failed`` with ``stream_incomplete`` after acknowledgement) — while a
generic disconnect keeps the legacy ``stream_incomplete`` semantics. Upstream
frames are synthetic: compact single-line JSON only, no production image bytes.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio

import app.modules.proxy._service.http_bridge.helpers as http_bridge_helpers_module
from app.core.clients.proxy_websocket import UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE
from app.core.clients.proxy_websocket import UpstreamWebSocketMessage as _FakeUpstreamMessage
from app.dependencies import get_proxy_service_for_app
from app.modules.proxy import service as proxy_module
from app.modules.proxy._service import observability
from app.modules.proxy._service import support as proxy_support
from app.modules.proxy.load_balancer import AccountSelection
from tests.integration.model_source_helpers import _enable_api_key_auth
from tests.integration.test_http_responses_bridge import (  # noqa: F401 — autouse bridge-session cleanup
    _TEST_SYNC_TIMEOUT_SECONDS,
    _assert_created_text_delta_completed,
    _cleanup_http_bridge_sessions,
    _collect_sse_events,
    _FakeBridgeUpstreamWebSocket,
    _get_account,
    _import_account,
    _install_proxy_settings,
    _install_two_account_bridge_failover,
    _make_app_settings,
    _make_dashboard_settings,
    _PrecreatedOverloadUpstreamWebSocket,
    _PromotionUpstreamWebSocket,
    _SilentUpstreamWebSocket,
)
from tests.integration.test_model_source_dispatch import _reservations

pytestmark = pytest.mark.integration

# Synthetic same-size payload: 132209 bytes of b"J", base64-encoded. NOT a
# real JPEG and no production image bytes; it proves size-class routing and
# verbatim transport only.
_JPEG_SIZED_SYNTHETIC_DATA_URL = "data:image/jpeg;base64," + base64.b64encode(b"J" * 132209).decode("ascii")
# A genuinely valid, deterministic 1x1 PNG so the positive route test proves a
# decodable image rides the bridge verbatim.
_VALID_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
_VALID_PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(_VALID_PNG_BYTES).decode("ascii")
# Shape-only fixture (truncated PNG header): fine for bypass-shape tests.
_PNG_SHAPE_DATA_URL = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg=="
# ~4.9 MB decoded: the operator-observed working shape (frame ~6.55 MB).
_UNDER_BUDGET_IMAGE_URL = "data:image/jpeg;base64," + base64.b64encode(b"J" * 4_900_000).decode("ascii")
# One decoded byte over the inclusive per-image budget.
_OVER_BUDGET_IMAGE_URL = "data:image/jpeg;base64," + base64.b64encode(b"J" * 5_000_001).decode("ascii")
# Production-size repro from the wedged Codex session (5,623,872 decoded bytes).
_REPRO_5_6MB_IMAGE_URL = "data:image/jpeg;base64," + base64.b64encode(b"J" * 5_623_872).decode("ascii")
_SMALL_LEGAL_IMAGE_URL = "data:image/png;base64," + base64.b64encode(b"P" * 2048).decode("ascii")
# WebP is admitted by this consolidation alongside JPEG and PNG. Admission
# checks the data-URL prefix, strict base64 and the decoded byte budget (it
# does not parse RIFF structure), so a synthetic payload is enough here.
_VALID_WEBP_DATA_URL = "data:image/webp;base64," + base64.b64encode(b"W" * 2048).decode("ascii")
_THREAD_KEY = "inline-bounded-thread"


class _Close1009UpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """Accepts the frame, then closes 1009 (message too big) before events.

    ``close_after_events`` streams ``response.created`` plus one delta first,
    proving the committed-stream branch (SSE error envelope, no replay).
    """

    def __init__(self, *, close_after_events: bool = False) -> None:
        super().__init__(response_id_prefix="resp_bridge_1009")
        self._close_after_events = close_after_events

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        if self._close_after_events:
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.created",
                            "response": {"id": "resp_1009_late", "object": "response", "status": "in_progress"},
                        },
                        separators=(",", ":"),
                    ),
                )
            )
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.output_text.delta",
                            "response_id": "resp_1009_late",
                            "delta": "partial",
                        },
                        separators=(",", ":"),
                    ),
                )
            )
        await self._messages.put(_FakeUpstreamMessage("close", close_code=1009, close_reason="message too big"))


class _GenericDisconnectUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """Accepts the frame, then drops the socket without a close frame."""

    def __init__(self, message: _FakeUpstreamMessage) -> None:
        super().__init__()
        self._disconnect_message = message

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        await self._messages.put(self._disconnect_message)


class _ImageRejectUpstreamWebSocket(_FakeBridgeUpstreamWebSocket):
    """Rejects image-bearing frames before ``response.created``.

    Text-only frames get the healthy lifecycle, so one rejected image does
    not poison the socket. ``frame_style`` selects the real upstream failure
    frame; both are compact single-line JSON (the stock parser handles them
    without any multiline-JSON handling).
    """

    def __init__(self, *, frame_style: str = "error") -> None:
        super().__init__(response_id_prefix="resp_bridge")
        self._frame_style = frame_style

    async def send_text(self, text: str) -> None:
        if _collect_input_image_urls(text):
            self.sent_text.append(text)
            error = {
                "type": "invalid_request_error",
                "code": "invalid_image",
                "message": "Invalid image: the image payload could not be processed.",
            }
            if self._frame_style == "error":
                frame: dict[str, Any] = {"type": "error", "status": 400, "error": error}
            else:
                frame = {"type": "response.failed", "response": {"id": "resp_failed_image", "error": error}}
            await self._messages.put(_FakeUpstreamMessage("text", text=json.dumps(frame, separators=(",", ":"))))
            return
        await super().send_text(text)


def _text_turn(text: str) -> dict[str, Any]:
    return {"role": "user", "content": text}


def _image_turn(*image_urls: str) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "input_text", "text": "describe the image"}]
    content.extend({"type": "input_image", "image_url": url} for url in image_urls)
    return {"role": "user", "content": content}


def _body(*input_items: dict[str, Any], tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": "gpt-5.4",
        "instructions": "Return exactly OK.",
        "input": list(input_items),
        "prompt_cache_key": _THREAD_KEY,
        "stream": True,
    }
    if tools is not None:
        body["tools"] = tools
    return body


def _collect_input_image_urls(frame_text: str) -> list[str]:
    urls: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("type") == "input_image" and isinstance(value.get("image_url"), str):
                urls.append(value["image_url"])
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(json.loads(frame_text))
    return urls


def _raw_stream_recorder(monkeypatch: pytest.MonkeyPatch, raw_transports: list[str | None]) -> None:
    async def raw_stream(payload, *args, upstream_stream_transport_override=None, **kwargs):
        del payload, args, kwargs
        raw_transports.append(upstream_stream_transport_override)
        yield (
            "data: "
            + json.dumps({"type": "response.completed", "response": {"id": "resp_raw", "status": "completed"}})
            + "\n\n"
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", raw_stream)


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
    selection_exclusions: list[set[str]] = []
    stream_error_codes: list[str] = []
    state = SimpleNamespace(
        connects=0,
        upstreams=upstreams,
        account=account,
        app_instance=app_instance,
        selection_exclusions=selection_exclusions,
        stream_error_codes=stream_error_codes,
    )

    async def fake_select_account_with_budget(self, *args, **kwargs):
        del self, args
        selection_exclusions.append(set(kwargs.get("exclude_account_ids") or ()))
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, **kwargs):
        del self, kwargs
        return target

    orig_handle_stream_error = proxy_module.ProxyService._handle_stream_error

    async def spy_handle_stream_error(self, target_account, error, code, *args, **kwargs):
        stream_error_codes.append(code)
        return await orig_handle_stream_error(self, target_account, error, code, *args, **kwargs)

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
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", spy_handle_stream_error)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_legacy_stream)
    proxy_support.clear_upstream_websocket_transport_failure()
    yield state
    proxy_support.clear_upstream_websocket_transport_failure()
    await get_proxy_service_for_app(app_instance).drain_persistence_tasks(timeout_seconds=5.0)


@pytest.mark.asyncio
async def test_default_on_text_image_text_reuses_one_bridge_connection_verbatim(async_client, inline_bridge_transport):
    assert _VALID_PNG_BYTES[:8] == b"\x89PNG\r\n\x1a\n" and _VALID_PNG_BYTES[-8:-4] == b"IEND"
    state = inline_bridge_transport
    upstream = state.upstreams[0]

    first = await _collect_sse_events(async_client, "/v1/responses", json_body=_body(_text_turn("hello")))
    second = await _collect_sse_events(
        async_client, "/v1/responses", json_body=_body(_text_turn("hello"), _image_turn(_VALID_PNG_DATA_URL))
    )
    third = await _collect_sse_events(
        async_client,
        "/v1/responses",
        json_body=_body(
            _text_turn("hello"),
            _image_turn(_VALID_PNG_DATA_URL),
            _image_turn(_VALID_PNG_DATA_URL, _JPEG_SIZED_SYNTHETIC_DATA_URL),
            _text_turn("continue"),
        ),
    )

    _assert_created_text_delta_completed(first)
    _assert_created_text_delta_completed(second)
    _assert_created_text_delta_completed(third)
    # One upstream websocket connection carried all three turns — the image
    # turn opened no new bridge connection and no raw connection.
    assert state.connects == 1
    assert len(upstream.sent_text) == 3
    assert all(json.loads(frame).get("prompt_cache_key") == _THREAD_KEY for frame in upstream.sent_text)
    # The genuinely valid PNG bytes and the production-size synthetic segment
    # both arrive upstream verbatim, and only on the image-bearing turns.
    assert _collect_input_image_urls(upstream.sent_text[0]) == []
    assert _collect_input_image_urls(upstream.sent_text[1]) == [_VALID_PNG_DATA_URL]
    assert _collect_input_image_urls(upstream.sent_text[2]) == [
        _VALID_PNG_DATA_URL,
        _VALID_PNG_DATA_URL,
        _JPEG_SIZED_SYNTHETIC_DATA_URL,
    ]
    assert upstream.closed is False


@pytest.mark.asyncio
async def test_five_legal_images_and_long_history_fit_the_retained_budget(async_client, inline_bridge_transport):
    # Multiple individually legal images plus long history: the serialized
    # frame crosses the stock 16 MiB websocket budget but stays under the
    # 64 MiB image frame cap, so it is locally admitted without slimming.
    state = inline_bridge_transport
    history = "long context " * 250_000
    events = await _collect_sse_events(
        async_client,
        "/v1/responses",
        json_body=_body(_text_turn(history), _image_turn(*([_UNDER_BUDGET_IMAGE_URL] * 5))),
    )
    _assert_created_text_delta_completed(events)
    assert state.connects == 1
    frame = state.upstreams[0].sent_text[0]
    assert 16 * 1024 * 1024 < len(frame.encode("utf-8")) < 64 * 1024 * 1024
    assert _collect_input_image_urls(frame) == [_UNDER_BUDGET_IMAGE_URL] * 5
    sent = json.loads(frame)
    assert sent["input"][0]["content"] == history
    assert sent["prompt_cache_key"] == _THREAD_KEY


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses", "/backend-api/codex/responses"])
@pytest.mark.parametrize(
    ("image_url", "replayed"),
    [
        pytest.param(_OVER_BUDGET_IMAGE_URL, False, id="5mb_plus_one_current_turn"),
        pytest.param(_REPRO_5_6MB_IMAGE_URL, False, id="5_62mb_current_turn"),
        pytest.param(_REPRO_5_6MB_IMAGE_URL, True, id="5_62mb_replayed_history"),
    ],
)
async def test_over_budget_image_bypasses_bridge_to_upstream_http_and_preserves_follow_up(
    async_client, inline_bridge_transport, monkeypatch, route, image_url, replayed
):
    state = inline_bridge_transport
    dashboard = _make_dashboard_settings()
    dashboard.http_downstream_transport_policy = "always_websocket"
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(enabled=True),
        dashboard_settings=dashboard,
    )
    routing_counter = Mock()
    monkeypatch.setattr(observability, "http_bridge_routing_total", routing_counter)
    raw_transports: list[str | None] = []
    _raw_stream_recorder(monkeypatch, raw_transports)

    items: list[dict[str, Any]] = [_image_turn(image_url)]
    if replayed:
        items.extend(
            [
                {"role": "assistant", "content": [{"type": "output_text", "text": "seen"}]},
                _text_turn("continue"),
            ]
        )

    response = await async_client.post(route, json=_body(*items))
    assert response.status_code == 200, response.text
    # Bypassed the bridge and forced raw upstream HTTP even under always_websocket.
    assert state.connects == 0
    assert state.upstreams[0].sent_text == []
    assert raw_transports == ["http"]
    routing_counter.labels.assert_any_call(stage="bypass", reason="image")
    assert state.stream_error_codes == []
    assert all(state.account.id not in excluded for excluded in state.selection_exclusions)
    runtime = get_proxy_service_for_app(state.app_instance)._load_balancer._runtime.get(state.account.id)
    assert runtime is None or runtime.error_count == 0

    # A subsequent text-only turn without the oversize image still uses the bridge.
    follow_up = await _collect_sse_events(async_client, route, json_body=_body(_text_turn("after bypass")))
    _assert_created_text_delta_completed(follow_up)
    assert state.connects == 1


@pytest.mark.asyncio
async def test_over_budget_image_over_ws_budget_records_payload_size_and_forces_http(
    async_client, inline_bridge_transport, monkeypatch
):
    state = inline_bridge_transport
    dashboard = _make_dashboard_settings()
    dashboard.http_downstream_transport_policy = "always_websocket"
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(enabled=True),
        dashboard_settings=dashboard,
    )
    routing_counter = Mock()
    monkeypatch.setattr(observability, "http_bridge_routing_total", routing_counter)
    raw_transports: list[str | None] = []
    _raw_stream_recorder(monkeypatch, raw_transports)

    # Pad history so serialized payload exceeds the 14 MiB stock WS payload budget.
    long_history = "x" * (9 * 1024 * 1024)
    response = await async_client.post(
        "/backend-api/codex/responses",
        json=_body(_text_turn(long_history), _image_turn(_REPRO_5_6MB_IMAGE_URL)),
    )
    assert response.status_code == 200, response.text
    assert state.connects == 0
    assert raw_transports == ["http"]
    routing_counter.labels.assert_any_call(stage="bypass", reason="payload_size")


@pytest.mark.asyncio
async def test_multiple_legal_images_cannot_exceed_the_frame_cap(async_client, inline_bridge_transport, monkeypatch):
    state = inline_bridge_transport
    monkeypatch.setattr(http_bridge_helpers_module, "_HTTP_BRIDGE_IMAGE_REQUEST_MAX_FRAME_BYTES", 512)
    # Two individually legal images; the serialized frame is far over the
    # shrunk cap — the explicit frame-budget 400, not a bypass.
    response = await async_client.post(
        "/v1/responses", json=_body(_image_turn(_SMALL_LEGAL_IMAGE_URL, _SMALL_LEGAL_IMAGE_URL))
    )
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "payload_too_large"
    assert error["param"] == "input"
    assert state.connects == 0


@pytest.mark.asyncio
async def test_explicit_false_rollback_restores_the_image_bypass(async_client, inline_bridge_transport, monkeypatch):
    state = inline_bridge_transport
    dashboard = _make_dashboard_settings()
    dashboard.http_downstream_transport_policy = "smart"
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(enabled=True, inline_images_enabled=False),
        dashboard_settings=dashboard,
    )
    routing_counter = Mock()
    monkeypatch.setattr(observability, "http_bridge_routing_total", routing_counter)
    raw_transports: list[str | None] = []
    _raw_stream_recorder(monkeypatch, raw_transports)
    response = await async_client.post("/v1/responses", json=_body(_image_turn(_UNDER_BUDGET_IMAGE_URL)))
    assert response.status_code == 200, response.text
    assert state.connects == 0
    # The raw path resolves the transport by the ordinary precedence ("auto"
    # under the smart dashboard policy), with no image-driven HTTP pin.
    assert raw_transports == ["auto"]
    routing_counter.labels.assert_any_call(stage="bypass", reason="image")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("input_items", "tools", "expected_raw_transport"),
    [
        pytest.param(
            [_image_turn(_PNG_SHAPE_DATA_URL, "https://example.com/shot.png")],
            None,
            "http",
            id="mixed_safe_and_external",
        ),
        pytest.param(
            [
                _text_turn("look"),
                {
                    "type": "function_call_output",
                    "call_id": "call_shot",
                    "output": [{"type": "input_image", "image_url": "https://example.com/shot.png"}],
                },
            ],
            None,
            "http",
            id="external_nested_in_tool_output",
        ),
        # WebP is admitted by this consolidation (the trial admitted only
        # JPEG/PNG), so the unsupported-media case uses GIF; see the
        # allow-bounded-inline-images-on-bridge delta spec.
        pytest.param([_image_turn("data:image/gif;base64,iVBORw0KGgo=")], None, "auto", id="unsupported_media_type"),
        pytest.param([_image_turn("data:image/png;base64,")], None, "auto", id="malformed_data_url"),
        pytest.param([_image_turn(_PNG_SHAPE_DATA_URL)], [{"type": "image_generation"}], "http", id="image_generation"),
    ],
)
async def test_unsupported_shapes_keep_the_bypass(
    async_client, inline_bridge_transport, monkeypatch, input_items, tools, expected_raw_transport
):
    state = inline_bridge_transport
    routing_counter = Mock()
    monkeypatch.setattr(observability, "http_bridge_routing_total", routing_counter)
    # Unsafe shapes fall back to the raw path by design: record it instead of
    # failing (overrides the fixture's raw-path guard).
    raw_transports: list[str | None] = []
    _raw_stream_recorder(monkeypatch, raw_transports)
    response = await async_client.post("/v1/responses", json=_body(*input_items, tools=tools))
    assert response.status_code == 200, response.text
    # The bridge was never connected; the blanket image bypass decided.
    assert state.connects == 0
    assert raw_transports == [expected_raw_transport]
    routing_counter.labels.assert_any_call(stage="bypass", reason="image")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "image_part",
    [
        pytest.param({"type": "input_image", "file_id": "file_img"}, id="file_id"),
        pytest.param({"type": "input_image", "image_url": "sediment://file_img"}, id="sediment_url"),
    ],
)
async def test_unsupported_uploaded_image_references_still_rejected_locally(
    async_client, inline_bridge_transport, image_part
):
    state = inline_bridge_transport
    body = _body({"role": "user", "content": [{"type": "input_text", "text": "see file"}, image_part]})
    response = await async_client.post("/v1/responses", json=body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "unsupported_input_image_format"
    assert state.connects == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "frame_style",
    [pytest.param("error", id="error_frame"), pytest.param("response_failed", id="response_failed_frame")],
)
async def test_precreated_image_rejection_surfaces_and_releases_the_bridge(
    async_client, inline_bridge_transport, frame_style
):
    # An upstream that rejects the image BEFORE response.created — in either
    # real failure frame — surfaces the upstream error, settles the pending
    # slot, and the next good request on the same thread proceeds on the
    # SAME bridge connection.
    state = inline_bridge_transport
    rejecting = _ImageRejectUpstreamWebSocket(frame_style=frame_style)
    state.upstreams[0] = rejecting

    rejected = await async_client.post("/v1/responses", json=_body(_image_turn(_JPEG_SIZED_SYNTHETIC_DATA_URL)))
    assert rejected.status_code == 400
    assert rejected.json()["error"]["code"] == "invalid_image"

    follow_up = await _collect_sse_events(async_client, "/v1/responses", json_body=_body(_text_turn("still there")))
    _assert_created_text_delta_completed(follow_up)
    # The rejecting upstream saw exactly the image frame, then the healthy
    # text follow-up on the SAME connection: the failed image released its
    # pending slot and opened no replacement connection.
    assert state.connects == 1
    assert len(rejecting.sent_text) == 2
    assert _collect_input_image_urls(rejecting.sent_text[0]) == [_JPEG_SIZED_SYNTHETIC_DATA_URL]
    assert _collect_input_image_urls(rejecting.sent_text[1]) == []


@pytest.mark.asyncio
async def test_close_1009_before_events_is_terminal_400_without_retry(async_client, inline_bridge_transport):
    state = inline_bridge_transport
    closing = _Close1009UpstreamWebSocket()
    state.upstreams[0] = closing

    response = await async_client.post("/v1/responses", json=_body(_image_turn(_SMALL_LEGAL_IMAGE_URL)))
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "payload_too_large"
    assert error["type"] == "invalid_request_error"
    assert error["param"] == "input"
    assert "1009" in error["message"]
    # Exactly one dispatch: no identical retry, no account rotation (the
    # replacement connection was never opened), no no_accounts mask.
    assert state.connects == 1
    assert len(closing.sent_text) == 1

    # Settlement + account availability: the follow-up text turn proceeds on
    # a fresh bridge connection with the SAME account.
    state.upstreams.append(_PromotionUpstreamWebSocket(response_id_prefix="resp_after_1009"))
    follow_up = await _collect_sse_events(async_client, "/v1/responses", json_body=_body(_text_turn("after 1009")))
    _assert_created_text_delta_completed(follow_up)
    assert state.connects == 2
    assert state.stream_error_codes == []
    assert all(state.account.id not in excluded for excluded in state.selection_exclusions)
    runtime = get_proxy_service_for_app(state.app_instance)._load_balancer._runtime.get(state.account.id)
    assert runtime is None or runtime.error_count == 0


@pytest.mark.asyncio
async def test_close_1009_after_events_terminates_sse_without_replay(async_client, inline_bridge_transport):
    state = inline_bridge_transport
    closing = _Close1009UpstreamWebSocket(close_after_events=True)
    state.upstreams[0] = closing

    events = await _collect_sse_events(
        async_client, "/v1/responses", json_body=_body(_image_turn(_SMALL_LEGAL_IMAGE_URL))
    )
    event_types = [event["type"] for event in events]
    assert event_types == ["response.created", "response.output_text.delta", "response.failed"]
    terminal = events[-1]["response"]["error"]
    assert terminal["code"] == "stream_incomplete"
    assert terminal["type"] == "server_error"
    assert terminal.get("param") is None
    # The streamed events appear exactly once — no duplicate output, no
    # replayed dispatch on a replacement socket.
    assert state.connects == 1
    assert len(closing.sent_text) == 1

    state.upstreams.append(_PromotionUpstreamWebSocket(response_id_prefix="resp_after_late_1009"))
    follow_up = await _collect_sse_events(async_client, "/v1/responses", json_body=_body(_text_turn("after late 1009")))
    _assert_created_text_delta_completed(follow_up)
    assert state.connects == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        pytest.param(_FakeUpstreamMessage("close"), id="frameless"),
        pytest.param(
            _FakeUpstreamMessage(
                "error",
                error="Upstream websocket response exceeded the local receive limit",
                error_code=UPSTREAM_WEBSOCKET_RECEIVE_LIMIT_CODE,
                transport_ended=True,
            ),
            id="local-receive-limit",
        ),
    ],
)
async def test_ambiguous_disconnect_warns_without_retry(async_client, inline_bridge_transport, message):
    # Control for the 1009 classification: a socket dropped without a close
    # frame keeps the legacy ``stream_incomplete`` semantics — never the
    # payload_too_large client error.
    state = inline_bridge_transport
    dropping = _GenericDisconnectUpstreamWebSocket(message)
    state.upstreams[0] = dropping

    response = await async_client.post("/v1/responses", json=_body(_image_turn(_SMALL_LEGAL_IMAGE_URL)))
    if response.status_code == 200:
        terminal_events = [
            line for line in response.text.splitlines() if line.startswith("data: ") and "response.failed" in line
        ]
        assert terminal_events, response.text
        error = json.loads(terminal_events[-1][6:])["response"]["error"]
    else:
        assert response.status_code in (502, 503), response.text
        error = response.json()["error"]
    assert error["code"] == "stream_incomplete"
    assert "may still be executing" in error["message"]
    assert "Automatic replay was suppressed" in error["message"]
    assert "may duplicate upstream work" in error["message"]
    assert state.connects == 1
    assert len(dropping.sent_text) == 1


@pytest.mark.asyncio
async def test_silent_image_send_terminates_without_using_the_replacement(
    async_client, inline_bridge_transport, monkeypatch
):
    # An admitted image send that goes silent is ambiguous: no created event
    # is not proof of non-execution. The bounded eventless deadline ends the
    # request after ONE send attempt and never uses the healthy replacement
    # connection, because a resend could duplicate upstream work. The error
    # discloses that risk. (The trial PR2534 tests expected the pre-created
    # retry to recover here; the consolidated contract suppresses that
    # replay — see the allow-bounded-inline-images-on-bridge delta,
    # "Unacknowledged image sends are not blindly replayed".)
    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_STUCK_GATE_RETIRE_AFTER_SECONDS", 0.01)
    state = inline_bridge_transport
    silent = _SilentUpstreamWebSocket()
    recovered = _PromotionUpstreamWebSocket(response_id_prefix="resp_inline_silent_recovered")
    state.upstreams[0] = silent
    state.upstreams.append(recovered)

    terminal = await async_client.post("/v1/responses", json=_body(_image_turn(_JPEG_SIZED_SYNTHETIC_DATA_URL)))
    assert terminal.status_code == 502, terminal.text
    terminal_body = terminal.json()
    assert terminal_body["error"]["code"] == "upstream_request_timeout"
    assert terminal_body["error"]["message"] == (
        "Upstream did not acknowledge the image request before the deadline; it may still be executing. "
        "Automatic replay was suppressed because retrying may duplicate upstream work."
    )
    # Exactly one send attempt: the replacement connection is never used.
    assert state.connects == 1
    # The retired session closes its silent upstream; retirement races the
    # terminal response, so allow the bounded settle window.
    deadline = time.monotonic() + _TEST_SYNC_TIMEOUT_SECONDS
    while time.monotonic() < deadline and not silent.closed:
        await asyncio.sleep(0.05)
    assert silent.closed is True
    assert len(silent.sent_text) == 1
    assert _collect_input_image_urls(silent.sent_text[0]) == [_JPEG_SIZED_SYNTHETIC_DATA_URL]
    assert len(recovered.sent_text) == 0

    # The next good request on the same thread proceeds on a fresh
    # connection — no leaked pending slot.
    follow_up = await _collect_sse_events(async_client, "/v1/responses", json_body=_body(_text_turn("after silence")))
    _assert_created_text_delta_completed(follow_up)
    assert state.connects == 2
    assert len(recovered.sent_text) == 1


@pytest.mark.asyncio
async def test_capacity_refusal_then_silent_image_does_not_send_a_third_time(
    async_client, inline_bridge_transport, monkeypatch
):
    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_STUCK_GATE_RETIRE_AFTER_SECONDS", 0.05)
    first_account = inline_bridge_transport.account
    second_id = await _import_account(async_client, "acc_image_retry", "image-retry@example.com")
    second_account = await _get_account(second_id)
    overloaded = _PrecreatedOverloadUpstreamWebSocket("capacity")
    silent = _SilentUpstreamWebSocket()
    healthy = _PromotionUpstreamWebSocket(response_id_prefix="third")
    connects, _ = _install_two_account_bridge_failover(
        monkeypatch, first_account=first_account, second_account=second_account, upstreams=[overloaded, silent, healthy]
    )

    response = await asyncio.wait_for(
        async_client.post("/v1/responses", json=_body(_image_turn(_SMALL_LEGAL_IMAGE_URL))),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )

    assert [len(socket.sent_text) for socket in (overloaded, silent, healthy)] == [1, 1, 0]
    assert connects == [first_account.chatgpt_account_id, second_account.chatgpt_account_id]
    assert all(
        _collect_input_image_urls(socket.sent_text[0]) == [_SMALL_LEGAL_IMAGE_URL] for socket in (overloaded, silent)
    )
    assert response.status_code == 502, response.text
    error = response.json()["error"]
    assert error["code"] == "upstream_request_timeout"
    assert "Automatic replay was suppressed" in error["message"]


@pytest.mark.asyncio
async def test_permanently_silent_image_terminates_bounded_then_recovers(app_instance, async_client, monkeypatch):
    # Every upstream connection stays silent: the request must TERMINATE via
    # the product's own bounded eventless deadline after ONE send attempt
    # (ambiguous image sends are never blindly replayed), settle its bridge
    # state, and a later request must proceed once the upstream turns
    # healthy again.
    monkeypatch.delenv("CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_INLINE_IMAGES_ENABLED", raising=False)
    monkeypatch.setattr(http_bridge_helpers_module, "HTTP_BRIDGE_STUCK_GATE_RETIRE_AFTER_SECONDS", 0.01)
    dashboard = _make_dashboard_settings()
    dashboard.http_downstream_transport_policy = "smart"
    _install_proxy_settings(
        monkeypatch,
        app_settings=_make_app_settings(enabled=True, inline_images_enabled=True),
        dashboard_settings=dashboard,
    )
    account_id = await _import_account(async_client, "acc_inline_perm_silent", "inline-perm-silent@example.com")
    account = await _get_account(account_id)

    healthy = _PromotionUpstreamWebSocket(response_id_prefix="resp_inline_perm_silent_recovered")
    silent_upstreams: list[_SilentUpstreamWebSocket] = []
    mode = {"silent": True}
    connects = 0

    async def fake_select_account_with_budget(self, *args, **kwargs):
        del self, args, kwargs
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, **kwargs):
        del self, kwargs
        return target

    async def connect(headers, access_token, account_id_header, *, base_url=None, session=None):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connects
        connects += 1
        if mode["silent"]:
            silent_upstreams.append(_SilentUpstreamWebSocket())
            return silent_upstreams[-1]
        return healthy

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    proxy_support.clear_upstream_websocket_transport_failure()

    terminal = await async_client.post("/v1/responses", json=_body(_image_turn(_JPEG_SIZED_SYNTHETIC_DATA_URL)))
    # The product's own terminal path: the pre-created eventless deadline
    # fails the request after the initial send plus the single precreated
    # retry, surfaced as the typed upstream-unavailable envelope — never a
    # loop until the 7200 s request budget.
    assert terminal.status_code == 502, terminal.text
    terminal_body = terminal.json()
    assert terminal_body["error"]["code"] == "upstream_request_timeout"
    assert terminal_body["error"]["message"] == (
        "Upstream did not acknowledge the image request before the deadline; it may still be executing. "
        "Automatic replay was suppressed because retrying may duplicate upstream work."
    )
    # One send attempt only: an ambiguous image send is not replayed, so the
    # healthy replacement connection is never opened for this request.
    assert connects == 1, f"expected a single send attempt, saw {connects} connections"
    assert len(silent_upstreams) == 1
    assert all(len(upstream.sent_text) == 1 for upstream in silent_upstreams)

    service = get_proxy_service_for_app(app_instance)

    async def _bridge_settled() -> bool:
        async with service._http_bridge_lock:
            sessions = list(service._http_bridge_sessions.values())
        for session in sessions:
            async with session.pending_lock:
                if session.pending_requests or session.queued_request_count:
                    return False
        return True

    deadline = time.monotonic() + _TEST_SYNC_TIMEOUT_SECONDS
    while time.monotonic() < deadline and not await _bridge_settled():
        await asyncio.sleep(0.05)
    assert await _bridge_settled(), "terminally failed image request left bridge pending state unsettled"

    # Upstream turns healthy; the same thread proceeds on a fresh connection.
    mode["silent"] = False
    follow_up = await _collect_sse_events(async_client, "/v1/responses", json_body=_body(_text_turn("after silence")))
    _assert_created_text_delta_completed(follow_up)
    assert connects == 2
    assert len(healthy.sent_text) == 1


@pytest.mark.asyncio
async def test_client_cancellation_while_image_pending_settles(app_instance, async_client, monkeypatch):
    monkeypatch.delenv("CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_INLINE_IMAGES_ENABLED", raising=False)
    dashboard = _make_dashboard_settings()
    dashboard.http_downstream_transport_policy = "smart"
    app_settings = _make_app_settings(enabled=True, inline_images_enabled=True)
    # Emit pre-created keepalives quickly so the test can cancel mid-wait.
    default_keepalive_interval = app_settings.sse_keepalive_interval_seconds
    app_settings.sse_keepalive_interval_seconds = 0.05
    _install_proxy_settings(monkeypatch, app_settings=app_settings, dashboard_settings=dashboard)
    account_id = await _import_account(async_client, "acc_inline_cancel", "inline-cancel@example.com")
    account = await _get_account(account_id)
    silent = _SilentUpstreamWebSocket()
    recovered = _PromotionUpstreamWebSocket(response_id_prefix="resp_inline_cancel_recovered")

    async def fake_select_account_with_budget(self, *args, **kwargs):
        del self, args, kwargs
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fake_ensure_fresh_with_budget(self, target, **kwargs):
        del self, kwargs
        return target

    connects = 0

    async def connect(headers, access_token, account_id_header, *, base_url=None, session=None):
        del headers, access_token, account_id_header, base_url, session
        nonlocal connects
        connects += 1
        return silent if connects == 1 else recovered

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account_with_budget)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh_with_budget)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    proxy_support.clear_upstream_websocket_transport_failure()

    service = get_proxy_service_for_app(app_instance)
    payload = proxy_module.ResponsesRequest(
        model="gpt-5.4",
        instructions="Return exactly OK.",
        input=[_image_turn(_JPEG_SIZED_SYNTHETIC_DATA_URL)],
        prompt_cache_key=_THREAD_KEY,
    )
    stream = service._stream_via_http_bridge(
        payload,
        {},
        codex_session_affinity=False,
        propagate_http_errors=False,
        openai_cache_affinity=True,
        api_key=None,
        api_key_reservation=None,
        suppress_text_done_events=False,
        idle_ttl_seconds=120.0,
        codex_idle_ttl_seconds=900.0,
        max_sessions=128,
        queue_limit=8,
    )
    # First downstream frame before response.created is a keepalive; closing
    # the generator here models the client disconnecting while the image is
    # still pending upstream.
    first_frame = await asyncio.wait_for(stream.__anext__(), timeout=_TEST_SYNC_TIMEOUT_SECONDS)
    assert "keepalive" in first_frame
    await stream.aclose()

    session_key = proxy_module._HTTPBridgeSessionKey(
        affinity_kind="prompt_cache",
        affinity_key=_THREAD_KEY,
        api_key_id=None,
    )

    async def _bridge_settled() -> bool:
        async with service._http_bridge_lock:
            session = service._http_bridge_sessions.get(session_key)
        if session is None:
            return silent.closed
        async with session.pending_lock:
            settled = not session.pending_requests and session.queued_request_count == 0
        return settled and (session.closed or not session.pending_requests) and silent.closed

    deadline = time.monotonic() + _TEST_SYNC_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if await _bridge_settled():
            break
        await asyncio.sleep(0.05)
    assert await _bridge_settled(), "cancelled image request left bridge state unsettled"
    assert silent.closed is True

    # The subsequent good request proceeds on a fresh upstream.
    app_settings.sse_keepalive_interval_seconds = default_keepalive_interval
    follow_up = await _collect_sse_events(async_client, "/v1/responses", json_body=_body(_text_turn("after cancel")))
    _assert_created_text_delta_completed(follow_up)
    assert connects == 2
    assert len(recovered.sent_text) == 1


@pytest.mark.asyncio
async def test_final_metadata_crossing_the_cap_fails_before_send(async_client, inline_bridge_transport, monkeypatch):
    # A request whose ESTIMATE fits the image-frame budget but whose FINAL
    # frame - after the account installation stamp - crosses it must fail
    # with the terminal 400 before any send, and release the bridge slot so
    # the next request proceeds. (allow-bounded-inline-images-on-bridge
    # delta, "Metadata crosses the frame limit".)
    state = inline_bridge_transport
    # A non-empty installation id makes the final stamp change the frame.
    state.account.codex_installation_id = "installation-stamp-0123456789abcdef"

    # Control run under the production budget: capture the final frame.
    control = await _collect_sse_events(
        async_client, "/v1/responses", json_body=_body(_image_turn(_SMALL_LEGAL_IMAGE_URL))
    )
    _assert_created_text_delta_completed(control)
    final_frame = state.upstreams[0].sent_text[0]
    final_len = len(final_frame.encode("utf-8"))
    sent_before = [len(upstream.sent_text) for upstream in state.upstreams]

    # Pin the cap one byte below the final frame: the pre-stamp estimate
    # still fits, so admission passes and the stamped frame is what crosses.
    monkeypatch.setattr(http_bridge_helpers_module, "_HTTP_BRIDGE_IMAGE_REQUEST_MAX_FRAME_BYTES", final_len - 1)
    response = await async_client.post("/v1/responses", json=_body(_image_turn(_SMALL_LEGAL_IMAGE_URL)))
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "payload_too_large"
    assert error["type"] == "invalid_request_error"
    assert error["param"] == "input"
    # The rejection reports the FINAL (stamped) size, which proves the
    # estimate passed admission and the metadata-inclusive frame crossed.
    assert f"{final_len} bytes >" in error["message"]
    # Nothing was dispatched on any connection.
    assert [len(upstream.sent_text) for upstream in state.upstreams] == sent_before

    # Settlement: the next request on the same thread proceeds normally.
    follow_up = await _collect_sse_events(async_client, "/v1/responses", json_body=_body(_text_turn("after cap")))
    _assert_created_text_delta_completed(follow_up)


@pytest.mark.asyncio
async def test_final_cache_identity_crosses_cap_and_releases_key_reservation(
    async_client, inline_bridge_transport, monkeypatch
):
    state = inline_bridge_transport
    settings = await proxy_module.get_settings_cache().get()
    settings.thread_cache_identity_mode = "isolated"
    await _enable_api_key_auth(async_client)
    created = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "late-image-cap",
            "limits": [{"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 100000}],
        },
    )
    assert created.status_code == 200, created.text
    key = created.json()
    headers = {"Authorization": f"Bearer {key['key']}"}
    body = _body(_image_turn(_SMALL_LEGAL_IMAGE_URL))
    control = await _collect_sse_events(async_client, "/v1/responses", headers=headers, json_body=body)
    _assert_created_text_delta_completed(control)
    frame = state.upstreams[0].sent_text[-1]
    frame_bytes = len(frame.encode("utf-8"))
    scoped_key = json.loads(frame)["prompt_cache_key"]
    assert scoped_key.startswith(_THREAD_KEY) and len(scoped_key) > len(_THREAD_KEY)
    # Only the per-account suffix is added at the last send boundary. Even the
    # frame with all other metadata fits until the cache identity is applied.
    cap = frame_bytes - 1
    assert frame_bytes - len(scoped_key.encode("utf-8")) + len(_THREAD_KEY.encode("utf-8")) <= cap
    before = {row.id for row in await _reservations(key["id"])}
    assert before
    monkeypatch.setattr(http_bridge_helpers_module, "_HTTP_BRIDGE_IMAGE_REQUEST_MAX_FRAME_BYTES", cap)
    sent_before = sum(len(ws.sent_text) for ws in state.upstreams)
    response = await async_client.post("/v1/responses", headers=headers, json=body)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "payload_too_large"
    assert f"{frame_bytes} bytes >" in response.json()["error"]["message"]
    assert sum(len(ws.sent_text) for ws in state.upstreams) == sent_before
    reserved = [row for row in await _reservations(key["id"]) if row.id not in before]
    assert [row.status for row in reserved] == ["released"]


@pytest.mark.asyncio
async def test_webp_image_rides_the_bridge_verbatim(async_client, inline_bridge_transport):
    # The consolidation admits WebP alongside JPEG and PNG (the trial PR
    # admitted only JPEG/PNG), so a WebP turn is served by the bridge and
    # its bytes arrive upstream verbatim. (allow-bounded-inline-images-on-
    # bridge delta: "all-inline JPEG/PNG/WebP input images ... SHALL use
    # the HTTP responses bridge".)
    state = inline_bridge_transport
    upstream = state.upstreams[0]

    events = await _collect_sse_events(
        async_client, "/v1/responses", json_body=_body(_image_turn(_VALID_WEBP_DATA_URL))
    )
    _assert_created_text_delta_completed(events)
    # No raw connection was opened and no second bridge socket either.
    assert state.connects == 1
    assert len(upstream.sent_text) == 1
    assert _collect_input_image_urls(upstream.sent_text[0]) == [_VALID_WEBP_DATA_URL]
    assert upstream.closed is False


@pytest.mark.asyncio
async def test_owner_pinned_inline_image_precreated_quota_switches_accounts(
    async_client, inline_bridge_transport, monkeypatch
):
    """Pre-created usage_limit_reached on an owner-pinned inline image retries on another account."""
    first_account = inline_bridge_transport.account
    second_id = await _import_account(async_client, "acc_image_quota_b", "image-quota-b@example.com")
    second_account = await _get_account(second_id)

    class _QuotaOnSecondTurn(_PromotionUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            if not self.sent_text:
                await super().send_text(text)
                return
            self.sent_text.append(text)
            await self._messages.put(
                _FakeUpstreamMessage(
                    "text",
                    text=json.dumps(
                        {
                            "type": "response.failed",
                            "response": {
                                "error": {
                                    "code": "usage_limit_reached",
                                    "message": "The usage limit has been reached",
                                }
                            },
                        },
                        separators=(",", ":"),
                    ),
                )
            )

    owner_upstream = _QuotaOnSecondTurn(response_id_prefix="resp_inline_quota_owner")
    replacement_upstream = _PromotionUpstreamWebSocket(response_id_prefix="resp_inline_quota_backup")
    connects, _ = _install_two_account_bridge_failover(
        monkeypatch,
        first_account=first_account,
        second_account=second_account,
        upstreams=[owner_upstream, replacement_upstream],
    )

    first_turn = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.4",
            "instructions": "Return OK",
            "prompt_cache_key": _THREAD_KEY,
            "input": [_text_turn("hello")],
            "stream": True,
        },
    )
    assert first_turn.status_code == 200, first_turn.text
    assert len(owner_upstream.sent_text) == 1

    second_turn_events = await _collect_sse_events(
        async_client,
        "/backend-api/codex/responses",
        json_body={
            "model": "gpt-5.4",
            "instructions": "Return OK",
            "prompt_cache_key": _THREAD_KEY,
            "stream": True,
            "input": [
                _text_turn("hello"),
                {
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "OK"}],
                },
                _image_turn(_SMALL_LEGAL_IMAGE_URL),
            ],
        },
    )
    _assert_created_text_delta_completed(second_turn_events)
    assert connects == [first_account.chatgpt_account_id, second_account.chatgpt_account_id]
    assert len(owner_upstream.sent_text) == 2
    assert len(replacement_upstream.sent_text) == 1
    assert _collect_input_image_urls(replacement_upstream.sent_text[0]) == [_SMALL_LEGAL_IMAGE_URL]


@pytest.mark.asyncio
async def test_local_close_reply_1009_does_not_mark_operation_rejected(
    app_instance, async_client, inline_bridge_transport, monkeypatch
):
    """A peer 1009 reply to a locally initiated close keeps operation status unknown instead of rejected."""

    class _LocalCloseReply1009Upstream(_PromotionUpstreamWebSocket):
        async def send_text(self, text: str) -> None:
            if not self.sent_text:
                await super().send_text(text)
                return
            self.sent_text.append(text)
            await self._messages.put(
                _FakeUpstreamMessage(
                    "close",
                    close_code=1009,
                    close_reason="message too big",
                    local_close_initiated=True,
                )
            )

    state = inline_bridge_transport
    upstream = _LocalCloseReply1009Upstream(response_id_prefix="resp_local_close_parent")
    replacement = _PromotionUpstreamWebSocket(response_id_prefix="resp_after_local_close_1009")
    state.upstreams[:] = [upstream, replacement]
    durable = get_proxy_service_for_app(app_instance)._durable_bridge
    mark_rejected = AsyncMock(wraps=durable.mark_operation_rejected)
    monkeypatch.setattr(durable, "mark_operation_rejected", mark_rejected)

    first_turn = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.4",
            "instructions": "Return OK",
            "prompt_cache_key": _THREAD_KEY,
            "input": [_text_turn("hello")],
        },
    )
    assert first_turn.status_code == 200, first_turn.text
    anchor = first_turn.json()["id"]

    followup_body = {
        "model": "gpt-5.4",
        "instructions": "Return OK",
        "prompt_cache_key": _THREAD_KEY,
        "previous_response_id": anchor,
        "input": [_image_turn(_SMALL_LEGAL_IMAGE_URL)],
    }
    first = await async_client.post("/v1/responses", json=followup_body, headers={"x-request-id": "local-close-1009-1"})
    assert first.status_code == 502, first.text
    assert first.json()["error"]["code"] == "stream_incomplete"
    mark_rejected.assert_not_awaited()
    assert len(replacement.sent_text) == 0

    retry = await async_client.post("/v1/responses", json=followup_body, headers={"x-request-id": "local-close-1009-2"})
    assert retry.status_code == 503, retry.text
    assert retry.json()["error"]["code"] == "upstream_operation_status_unknown"
    assert len(replacement.sent_text) == 0
