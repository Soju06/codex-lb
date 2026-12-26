from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from fastapi import WebSocket
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

import app.core.clients.proxy as proxy_client_module
import app.modules.proxy.api as proxy_api_module
import app.modules.proxy.downstream_delivery as downstream_delivery_module
import app.modules.proxy.service as proxy_module
from app.core.auth import generate_unique_account_id
from app.core.auth.refresh import RefreshError, TokenRefreshResult
from app.core.balancer import HEALTH_TIER_PROBING
from app.core.clients.http import get_http_client
from app.core.config.settings import Settings, get_settings
from app.core.crypto import TokenEncryptor
from app.core.http_protocol import HTTP_DISCONNECTED_STATE
from app.core.openai.models import CompactResponsePayload
from app.core.openai.requests import ResponsesRequest
from app.core.types import JsonValue
from app.core.utils.time import utcnow
from app.db.models import (
    Account,
    AccountStatus,
    ApiKeyLimit,
    ApiKeyUsageReservation,
    DashboardSettings,
    RequestLog,
    StickySession,
    StickySessionKind,
)
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.accounts import auth_manager as auth_manager_module
from app.modules.api_keys.repository import ApiKeysRepository
from app.modules.api_keys.service import ApiKeyCreateData, ApiKeysService, ApiKeyUsageReservationData, LimitRuleInput
from app.modules.proxy._load_balancer.types import RuntimeState
from app.modules.proxy._service import request_log as request_log_module
from app.modules.proxy._service.streaming import helpers as streaming_helpers_module
from app.modules.proxy._service.streaming import retry as streaming_retry_module
from app.modules.proxy.affinity import _extract_model_class
from app.modules.proxy.downstream_delivery import (
    OUTCOME_TERMINAL_AFTER_DISCONNECT,
    OUTCOME_TERMINAL_WRITTEN,
    DeliveryTracedStreamingResponse,
)
from app.modules.proxy.sticky_repository import StickySessionsRepository
from app.modules.request_logs.repository import RequestLogsRepository
from app.modules.usage.repository import AdditionalUsageRepository, UsageRepository
from tests.integration.model_source_helpers import stub_source_upstreams
from tests.simulation.virtual_time import VirtualClock

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "distinct_phases",
        "retry",
        "zero_created",
        "missing_created",
        "mismatched_created",
        "keepalive_token",
        "empty",
        "no_headers",
        "oversized",
        "upstream_error",
        "normalized_upstream_error",
        "normalized_keepalive_error",
    ],
)
async def test_http_phase_timings_use_observed_upstream_events_and_persist(
    async_client, app_instance, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    auth = _make_auth_json("phase-account", "phase-timing@example.com")
    imported = await async_client.post(
        "/api/accounts/import", files={"auth_json": ("auth.json", json.dumps(auth), "application/json")}
    )
    assert imported.status_code == 200
    dashboard_settings = await proxy_module.get_settings_cache().get()
    dashboard_settings.upstream_stream_transport = "http"
    proxy_module.get_settings().proxy_request_budget_seconds = 4.0
    monkeypatch.setattr(proxy_client_module, "discover_native_egress_client", lambda: None)

    # Inject the service clock used by the production timing seam; asyncio's
    # scheduler and real deadlines remain untouched.
    started_at = time.monotonic()
    clock = VirtualClock(monotonic_value=started_at, epoch_value=time.time())
    service = get_proxy_service_for_app(app_instance)
    service._clock = clock
    admission = service._get_work_admission()
    acquire = admission.acquire_response_create
    calls = 0

    if case == "retry":
        retry_auth = _make_auth_json("phase-retry-account", "phase-retry@example.com")
        imported = await async_client.post(
            "/api/accounts/import", files={"auth_json": ("auth.json", json.dumps(retry_auth), "application/json")}
        )
        assert imported.status_code == 200

    async def timed_admission(*args, **kwargs):
        lease = await acquire(*args, **kwargs)
        clock.step_to(started_at + 0.5 + (0.75 * calls if case == "retry" else 0))
        return lease

    monkeypatch.setattr(admission, "acquire_response_create", timed_admission)
    created = 'event: response.created\ndata: {"type":"response.created","response":{"id":"resp_http_phase"}}\n\n'
    delta = 'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"hello"}\n\n'
    fast_delta = (
        'event: response.output_text.delta\ndata: {"type":"response.output_text.delta", "delta":" world\\n"}\n\n'
    )
    completed = (
        'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_http_phase",'
        '"object":"response","status":"completed","usage":{"input_tokens":2,"output_tokens":2}}}\n\n'
    )
    blocks = [(1.5, delta), (1.75, fast_delta), (2.0, completed)]
    expected_first, expected_created, expected_ttft = 250, None, 1000
    if case in {"distinct_phases", "retry"}:
        blocks[:0] = [
            (0.75, 'event: response.in_progress\ndata: {"type":"response.in_progress"}\n\n'),
            (1.0, created),
        ]
        expected_created = 500
        if case == "distinct_phases":
            blocks[:0] = [
                (0.55, "event: codex.keepalive\ndata: {}\n\n"),
                (0.575, "event:codex.keepalive\ndata: {}\n\n"),
                (0.6, "event: codex.keepalive\r\ndata: {}\r\n\r\n"),
                (0.625, "data: {}\nevent: codex.keepalive\n\n"),
            ]
        if case == "retry":
            blocks = [(offset + 1.0, block) for offset, block in blocks]
            expected_first, expected_created, expected_ttft = 500, 750, 1250
    elif case == "zero_created":
        blocks[:0] = [(0.5, created), (0.75, created)]
        expected_first = expected_created = 0
    elif case in {"missing_created", "mismatched_created", "keepalive_token"}:
        blocks[0] = (0.75, delta)
        expected_ttft = 250
        if case == "mismatched_created":
            blocks.insert(1, (1.0, created.replace("event: response.created", "event: response.output_text.delta")))
            expected_created = 500
        if case == "keepalive_token":
            blocks[:0] = [
                (0.625, 'event: codex.keepalive\ndata: {"type":"response.output_text.delta","delta":"heartbeat"}\n\n'),
                (0.6875, 'event: codex.keepalive\ndata: {"type":"response.output_text.delta","delta":"heartbeat"}\n\n'),
            ]
            expected_ttft = 125
    elif case in {"empty", "no_headers"}:
        blocks = []
        expected_first = expected_ttft = None
    elif case == "oversized":
        monkeypatch.setattr(proxy_client_module, "MAX_SSE_EVENT_BYTES", 1024)
        blocks = [(0.75, 'data: {"type":"response.output_text.delta","delta":"' + "x" * 2048 + '"}\n\n')]
        expected_first = expected_ttft = None
    elif case in {"normalized_upstream_error", "normalized_keepalive_error"}:
        blocks = [
            (0.75, 'data: {"error":{"code":"server_error","message":"Upstream failure","type":"server_error"}}\n\n')
        ]
        expected_ttft = None
        if case == "normalized_keepalive_error":
            blocks = [(offset, "event: codex.keepalive\n" + block) for offset, block in blocks]
            expected_first = None
    else:
        blocks = [
            (
                0.75,
                'event: response.failed\ndata: {"type":"response.failed","response":{"id":"resp_http_phase",'
                '"error":{"code":"stream_incomplete","message":"Upstream failure","type":"server_error"}}}\n\n',
            )
        ]
        expected_ttft = None

    class ScriptedContent:
        def __init__(self, response_blocks: list[tuple[float, str]]) -> None:
            self._blocks = response_blocks

        async def iter_chunked(self, _size):
            for offset, block in self._blocks:
                clock.step_to(started_at + offset)
                yield block.encode()

    class ScriptedResponse:
        status = 200
        headers = {"content-type": "text/event-stream"}

        def __init__(self, response_blocks: list[tuple[float, str]]) -> None:
            self.content = ScriptedContent(response_blocks)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    def scripted_post(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if case == "no_headers":
            raise proxy_client_module.aiohttp.SocketTimeoutError("Timeout on reading data from socket")
        if case == "retry" and calls == 1:
            return ScriptedResponse(
                [
                    (
                        0.75,
                        'event: response.failed\ndata: {"type":"response.failed","response":'
                        '{"id":"resp_http_phase_failed","error":{"code":"usage_limit_reached",'
                        '"message":"You have hit your ChatGPT usage limit. Try again later.",'
                        '"type":"server_error"}}}\n\n',
                    )
                ]
            )
        return ScriptedResponse(blocks)

    monkeypatch.setattr(get_http_client().session, "post", scripted_post)
    parsed_lines: list[str] = []
    parse = streaming_helpers_module.parse_sse_data_json

    def observed_parse(line: str):
        parsed_lines.append(line)
        return parse(line)

    monkeypatch.setattr(streaming_helpers_module, "parse_sse_data_json", observed_parse)

    def phase_samples() -> dict[tuple[str, str], float]:
        metric = request_log_module.proxy_phase_latency_seconds
        if metric is None:
            return {}
        return {
            (sample.name, sample.labels["phase"]): float(sample.value)
            for family in cast(Any, metric).collect()
            for sample in family.samples
            if sample.name.endswith(("_sum", "_count"))
            and sample.labels["transport"] == "http"
            and sample.labels["upstream_transport"] == "http"
            and sample.labels["model_class"] == _extract_model_class("gpt-5.4")
        }

    before_metrics = phase_samples()

    async def request():
        return await async_client.post(
            "/v1/responses"
            if case in {"empty", "no_headers", "oversized", "normalized_upstream_error", "normalized_keepalive_error"}
            else "/backend-api/codex/responses",
            json={"model": "gpt-5.4", "instructions": "hi", "input": [], "stream": True},
            headers={"user-agent": "codex_cli_rs/0.153.2", "x-request-id": "req_http_phase"},
        )

    response = await request()
    assert calls == (2 if case == "retry" else 1)
    assert await service.drain_persistence_tasks(timeout_seconds=5)
    async with SessionLocal() as session:
        statement = select(RequestLog).where(RequestLog.account_id.is_not(None)).order_by(RequestLog.latency_queue_ms)
        rows = (await session.execute(statement)).scalars().all()
    assert len(rows) == calls
    if case == "retry":
        failed = rows[0]
        assert failed.status == "error"
        assert failed.error_code == "usage_limit_reached"
        assert failed.latency_queue_ms == 500
        assert failed.latency_first_upstream_event_ms == 250
        assert failed.latency_response_created_ms is None
        assert failed.latency_first_token_ms is None
        assert failed.account_id != rows[1].account_id
    row = rows[-1]
    assert row.latency_queue_ms == (1250 if case == "retry" else 500)
    assert row.latency_first_token_ms == expected_ttft
    assert row.latency_first_upstream_event_ms == expected_first
    assert row.latency_response_created_ms == expected_created
    if case == "oversized":
        event = _extract_first_event(response.text.splitlines())
        assert event["response"]["error"]["code"] == "stream_event_too_large"
        # is_local synthetic failures must not stamp first-upstream phase (outside
        # SYNTHETIC_TRANSPORT_FAILURE_CODES; only is_local protects the metric).
        assert row.latency_first_upstream_event_ms is None
    if expected_ttft is not None:
        assert response is not None
        assert response.status_code == 200
        assert fast_delta not in parsed_lines, "Later token frames must bypass payload parsing"
        assert fast_delta in response.text
    after_metrics = phase_samples()
    if request_log_module.PROMETHEUS_AVAILABLE:
        for phase, expected in (("first_upstream_event", expected_first), ("response_created", expected_created)):
            observations = [expected] if expected is not None else []
            if case == "retry" and phase == "first_upstream_event":
                observations.append(250)
            count_key = ("codex_lb_proxy_phase_latency_seconds_count", phase)
            sum_key = ("codex_lb_proxy_phase_latency_seconds_sum", phase)
            assert after_metrics.get(count_key, 0) - before_metrics.get(count_key, 0) == len(observations)
            assert after_metrics.get(sum_key, 0) - before_metrics.get(sum_key, 0) == pytest.approx(
                sum(observations) / 1000
            )


@pytest.mark.asyncio
async def test_http_stream_tunnels_outbound_wss_through_configured_proxy(
    async_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Capture CONNECT before TLS. The origin is deliberately unresolvable.
    connections: list[bytes] = []

    async def proxy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            connections.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        for name in ("no_proxy", "NO_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.delenv(name, raising=False)
        for name in ("WSS_PROXY", "wss_proxy"):
            monkeypatch.setenv(name, f"http://127.0.0.1:{port}")
        settings = await proxy_module.get_settings_cache().get()
        monkeypatch.setattr(settings, "upstream_stream_transport", "websocket")
        stream = proxy_client_module.stream_responses(
            ResponsesRequest(model="gpt-5.2", instructions="", input="probe", stream=True),
            {"originator": "codex_cli_rs"},
            "test-bearer",
            "test-account",
            base_url="https://origin.invalid/backend-api",
            upstream_stream_transport_override=settings.upstream_stream_transport,
            suppress_live_usage=True,
        )
        async with asyncio.timeout(5):
            events = [event async for event in stream]
    assert len(connections) == 1
    assert connections[0].startswith(b"CONNECT origin.invalid:443 HTTP/1.1\r\n")
    assert b"test-bearer" not in connections[0]
    assert any("response.failed" in event for event in events)


def _encode_jwt(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"header.{body}.sig"


def _make_auth_json(account_id: str, email: str, *, plan_type: str = "plus") -> dict:
    payload = {
        "email": email,
        "chatgpt_account_id": account_id,
        "https://api.openai.com/auth": {"chatgpt_plan_type": plan_type},
    }
    return {
        "tokens": {
            "idToken": _encode_jwt(payload),
            "accessToken": "access-token",
            "refreshToken": "refresh-token",
            "accountId": account_id,
        },
    }


def _extract_first_event(lines: list[str]) -> dict:
    """Return the first standard SSE event payload, ignoring the synthetic
    ``response.created`` that ``_normalize_public_responses_stream`` may
    prepend when the upstream stream's first standard event is not
    ``response.created`` (see change
    ``normalize-v1-responses-openai-sdk-stream``). Callers that want to
    assert on the *original* first upstream event (e.g. ``response.failed``)
    should keep using this helper unchanged; callers that want to assert on
    the new synthetic created should use ``_extract_first_raw_event`` below.
    """
    for event in _iter_sse_events(lines):
        if event.get("type") == "response.created":
            response = event.get("response")
            if isinstance(response, dict) and response.get("status") == "in_progress" and response.get("output") == []:
                # Likely the synthesized created envelope — skip and return
                # whatever the upstream actually started with.
                continue
        return event
    raise AssertionError("No SSE data event found")


def _extract_first_raw_event(lines: list[str]) -> dict:
    """Return the literal first SSE data event, including any synthesized
    ``response.created`` the public-stream normalizer prepended."""
    for event in _iter_sse_events(lines):
        return event
    raise AssertionError("No SSE data event found")


def _iter_sse_events(lines: list[str]):
    for line in lines:
        if line.startswith("data: ") and not line.startswith("data: [DONE]"):
            event = json.loads(line[6:])
            if event.get("type") == "codex.keepalive":
                continue
            yield event


class _FakeUpstreamWebSocket:
    def __init__(self, messages: list[object]) -> None:
        self._messages = list(messages)
        self.sent_json: list[dict[str, object]] = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self.closed = True
        return False

    async def send_json(self, payload: dict[str, object]) -> None:
        self.sent_json.append(payload)

    async def receive(self):
        if self._messages:
            return self._messages.pop(0)
        return SimpleNamespace(type=proxy_client_module.aiohttp.WSMsgType.CLOSE, data=None, extra=None)

    async def close(self) -> None:
        self.closed = True

    def exception(self):
        return None


@pytest.fixture(autouse=True)
def _disable_http_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    app_settings = Settings(
        http_responses_session_bridge_enabled=False,
        proxy_request_budget_seconds=75.0,
        compact_request_budget_seconds=75.0,
        transcription_request_budget_seconds=120.0,
        stream_idle_timeout_seconds=300.0,
        proxy_response_create_limit=64,
    )
    dashboard_settings = DashboardSettings(
        id=1,
        sticky_threads_enabled=False,
        upstream_stream_transport="auto",
        prohibit_fast_mode=False,
        prefer_earlier_reset_accounts=False,
        routing_strategy="usage_weighted",
        openai_cache_affinity_max_age_seconds=300,
        import_without_overwrite=False,
        totp_required_on_login=False,
        api_key_auth_enabled=False,
        http_responses_session_bridge_prompt_cache_idle_ttl_seconds=3600,
        http_responses_session_bridge_gateway_safe_mode=False,
        sticky_reallocation_budget_threshold_pct=95.0,
    )

    class _SettingsCache:
        async def get(self) -> DashboardSettings:
            return dashboard_settings

    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _SettingsCache())
    monkeypatch.setattr(proxy_module, "get_settings", lambda: app_settings)


@pytest.mark.asyncio
async def test_v1_responses_health_write_failure_keeps_one_terminal(async_client, monkeypatch, caplog):
    auth_json = _make_auth_json("acc_post_terminal_health", "post-terminal-health@example.com")
    imported = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert imported.status_code == 200
    health_attempts = []

    async def fake_stream(*args, **kwargs):
        yield 'data: {"type":"response.created","response":{"id":"resp_health_failure"}}\n\n'
        yield 'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        raise proxy_client_module.ProxyResponseError(
            429,
            {"error": {"code": "usage_limit_reached", "message": "quota exhausted", "type": "rate_limit_error"}},
        )

    async def fail_health(self, account, error, code, **kwargs):
        health_attempts.append(code)
        raise RuntimeError("injected post-terminal health write failure")

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_handle_stream_error", fail_health)

    response = await async_client.post(
        "/v1/responses",
        json={"model": "gpt-5.1", "instructions": "hi", "input": "hello", "stream": True},
    )

    assert response.status_code == 200
    events = list(_iter_sse_events(response.text.splitlines()))
    terminals = [
        event
        for event in events
        if event.get("type") in {"response.failed", "response.completed", "response.incomplete", "error"}
    ]
    assert len(terminals) == 1
    assert terminals[0]["response"]["error"]["code"] == "usage_limit_reached"
    assert health_attempts == ["usage_limit_reached"]
    health_logs = [
        record for record in caplog.records if "Failed to write post-terminal stream health" in record.message
    ]
    assert len(health_logs) == 1
    assert health_logs[0].exc_info is not None


@pytest.mark.asyncio
async def test_proxy_responses_no_accounts(async_client):
    payload = {"model": "gpt-5.4", "instructions": "hi", "input": [], "stream": True}
    request_id = "req_stream_123"
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={"x-request-id": request_id},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.failed"
    assert event["response"]["object"] == "response"
    assert event["response"]["status"] == "failed"
    assert event["response"]["id"] == request_id
    assert event["response"]["error"]["code"] == "no_accounts"


@pytest.mark.parametrize(
    ("alias", "effort", "tier"),
    [
        ("gpt-6-astra-extra-high-fast", "high", "priority"),
        ("gpt-6-astra-medium", "medium", None),
    ],
)
@pytest.mark.asyncio
async def test_v1_responses_forwards_astra_alias_on_subscription_wire(async_client, monkeypatch, alias, effort, tier):
    account_id = "acc_astra_alias"
    auth_json = _make_auth_json(account_id, "astra-alias@example.com")
    imported = await async_client.post(
        "/api/accounts/import", files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    )
    assert imported.status_code == 200
    dashboard_settings = await proxy_module.get_settings_cache().get()
    dashboard_settings.upstream_stream_transport = "http"
    forwarded = []

    async def upstream(request: web.Request) -> web.Response:
        payload = await request.json()
        forwarded.append((request.method, request.path, request.headers.get("chatgpt-account-id"), payload))
        return web.Response(
            text='data: {"type":"response.completed","response":{"id":"resp_astra_alias",'
            '"object":"response","status":"completed","output":[]}}\n\n',
            content_type="text/event-stream",
        )

    async with stub_source_upstreams() as start:
        base_url = (await start(upstream)).removesuffix("/v1")
        monkeypatch.setattr(get_settings(), "upstream_base_url", base_url)
        response = await async_client.post("/v1/responses", json={"model": alias, "input": "hi", "stream": True})

    assert response.status_code == 200
    assert _extract_first_event(response.text.splitlines())["response"]["id"] == "resp_astra_alias"
    [(method, path, upstream_account_id, payload)] = forwarded
    assert (method, path, upstream_account_id) == ("POST", "/codex/responses", account_id)
    assert payload["model"] == "gpt-6-astra"
    assert payload["reasoning"]["effort"] == effort
    if tier is None:
        assert "service_tier" not in payload
    else:
        assert payload["service_tier"] == tier


@pytest.mark.asyncio
async def test_backend_responses_prohibits_fast_model_alias_priority_tier(async_client, monkeypatch):
    raw_account_id = "acc_prohibit_fast_mode"
    auth_json = _make_auth_json(raw_account_id, "prohibit-fast-mode@example.com")
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    response = await async_client.put("/api/settings", json={"prohibitFastMode": True})
    assert response.status_code == 200

    seen_payload: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, account_id, base_url, raise_for_status, kwargs
        seen_payload.update(payload.to_payload())
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_prohibit_fast_mode",'
            '"object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={"model": "gpt-5.6-sol-xhigh-fast", "instructions": "", "input": [], "stream": True},
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    assert seen_payload["model"] == "gpt-5.6-sol"
    assert seen_payload["reasoning"] == {"effort": "high"}
    assert "service_tier" not in seen_payload


@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.asyncio
async def test_responses_prohibit_explicit_priority_service_tier(async_client, monkeypatch, path: str):
    raw_account_id = f"acc_prohibit_explicit_{path.rsplit('/', 2)[-2]}"
    auth_json = _make_auth_json(raw_account_id, f"{raw_account_id}@example.com")
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200
    response = await async_client.put("/api/settings", json={"prohibitFastMode": True})
    assert response.status_code == 200

    seen_payload: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        del headers, access_token, account_id, kwargs
        seen_payload.update(payload.to_payload())
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_prohibit_explicit",'
            '"object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        path,
        json={
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "stream": True,
            "service_tier": "priority",
        },
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    assert "service_tier" not in seen_payload


@pytest.mark.parametrize(
    "path",
    ["/backend-api/codex/responses/compact", "/v1/responses/compact"],
)
@pytest.mark.asyncio
async def test_compact_responses_prohibits_explicit_priority_service_tier(async_client, monkeypatch, path: str):
    raw_account_id = f"acc_prohibit_compact_{path.rsplit('/', 3)[-3]}"
    auth_json = _make_auth_json(raw_account_id, f"{raw_account_id}@example.com")
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200
    response = await async_client.put("/api/settings", json={"prohibitFastMode": True})
    assert response.status_code == 200

    seen_payload: dict[str, object] = {}

    async def fake_compact(payload, headers, access_token, account_id, **kwargs):
        del headers, access_token, account_id, kwargs
        seen_payload.update(payload.to_payload())
        return CompactResponsePayload.model_validate(
            {
                "object": "response.compaction",
                "compaction_summary": {
                    "id": "cmp_prohibit_priority",
                    "encrypted_content": "summary",
                },
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            }
        )

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    response = await async_client.post(
        path,
        json={
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [],
            "service_tier": "priority",
        },
    )

    assert response.status_code == 200
    assert "service_tier" not in seen_payload


@pytest.mark.asyncio
async def test_chat_completions_conversion_prohibits_explicit_priority_service_tier(async_client, monkeypatch):
    raw_account_id = "acc_prohibit_chat_priority"
    auth_json = _make_auth_json(raw_account_id, "prohibit-chat-priority@example.com")
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200
    response = await async_client.put("/api/settings", json={"prohibitFastMode": True})
    assert response.status_code == 200

    seen_payload: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        del headers, access_token, account_id, kwargs
        seen_payload.update(payload.to_payload())
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_prohibit_chat",'
            '"object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/v1/chat/completions",
        json={
            "model": "gpt-5.6-sol",
            "messages": [{"role": "user", "content": "hello"}],
            "stream": True,
            "service_tier": "priority",
        },
    ) as response:
        assert response.status_code == 200
        _ = [line async for line in response.aiter_lines() if line]

    assert "service_tier" not in seen_payload


@pytest.mark.parametrize(("path", "stream"), [("/backend-api/codex/responses", True), ("/v1/responses", False)])
@pytest.mark.asyncio
async def test_responses_prohibits_enforced_fast_model_alias_priority_tier(
    async_client,
    monkeypatch,
    path: str,
    stream: bool,
):
    raw_account_id = f"acc_prohibit_enforced_fast_{stream}"
    auth_json = _make_auth_json(raw_account_id, f"prohibit-enforced-fast-{stream}@example.com")
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200

    response = await async_client.put(
        "/api/settings",
        json={"apiKeyAuthEnabled": True, "prohibitFastMode": True},
    )
    assert response.status_code == 200
    response = await async_client.post(
        "/api/api-keys/",
        json={"name": f"prohibit-enforced-fast-{stream}", "enforcedModel": "gpt-5.6-sol-xhigh-fast"},
    )
    assert response.status_code == 200
    api_key = response.json()["key"]

    seen_payload: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, account_id, base_url, raise_for_status, kwargs
        seen_payload.update(payload.to_payload())
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_prohibit_enforced_fast",'
            '"object":"response","status":"completed","output":[],"usage":'
            '{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    request_payload = {"model": "gpt-5.4", "input": "hello", "stream": stream}
    headers = {"Authorization": f"Bearer {api_key}"}
    if stream:
        async with async_client.stream("POST", path, json=request_payload, headers=headers) as response:
            assert response.status_code == 200
            _ = [line async for line in response.aiter_lines() if line]
    else:
        response = await async_client.post(path, json=request_payload, headers=headers)
        assert response.status_code == 200

    assert seen_payload["model"] == "gpt-5.6-sol"
    assert seen_payload["reasoning"] == {"effort": "high"}
    assert "service_tier" not in seen_payload


@pytest.mark.asyncio
async def test_backend_responses_preserves_responses_lite_tools_and_outputs(async_client, monkeypatch):
    raw_account_id = "acc_responses_lite_tools"
    auth_json = _make_auth_json(raw_account_id, "responses-lite-tools@example.com")
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    additional_tools = {
        "type": "additional_tools",
        "role": "developer",
        "tools": [{"type": "custom", "name": "shell"}],
    }
    custom_tool_call = {
        "type": "custom_tool_call",
        "call_id": "call_shell_1",
        "name": "shell",
        "input": "pwd",
    }
    custom_tool_output = {
        "type": "custom_tool_call_output",
        "call_id": "call_shell_1",
        "output": "/repo",
    }
    seen_payload: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, account_id, base_url, raise_for_status, kwargs
        seen_payload.update(payload.to_payload())
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_responses_lite_tools",'
            '"object":"response","status":"completed","usage":{"input_tokens":2,"output_tokens":1}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    request_payload = {
        "model": "gpt-5.6-sol",
        "instructions": "",
        "input": [
            additional_tools,
            {"type": "message", "role": "developer", "content": "use repository tools"},
            custom_tool_call,
            custom_tool_output,
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "inspect"}]},
        ],
        "reasoning": {"effort": "ultra"},
        "stream": True,
    }
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=request_payload,
        headers={"x-openai-internal-codex-responses-lite": "untrusted"},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    assert seen_payload["instructions"] == ""
    # The Lite client omitted top-level ``tools``; the proxy must not
    # synthesize ``"tools": []`` from the model default (issue #1184).
    assert "tools" not in seen_payload
    assert seen_payload["input"] == [
        additional_tools,
        {"type": "message", "role": "developer", "content": "use repository tools"},
        custom_tool_call,
        custom_tool_output,
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "inspect"}]},
    ]
    # Catalog-advertised ``ultra`` must be aliased to ``max`` on the wire,
    # exactly like the reference Codex client (codex-rs core/src/client.rs
    # ``reasoning_effort_for_request`` at rust-v0.144.1).
    reasoning = cast("dict[str, JsonValue]", seen_payload["reasoning"])
    assert reasoning["effort"] == "max"
    # This monkeypatch observes the validated request model before core egress;
    # Lite context is a wire-only finalization and must not leak back into it.
    assert "context" not in reasoning
    # The forwarded payload must keep signaling Responses Lite: the upstream
    # HTTP client derives the internal Lite header from the additional_tools
    # input prefix that survived the round trip.
    upstream_headers: dict[str, str] = {}
    proxy_client_module._apply_responses_lite_http_header(
        upstream_headers,
        cast("Mapping[str, JsonValue]", seen_payload),
    )
    assert upstream_headers == {proxy_client_module.CODEX_RESPONSES_LITE_HEADER: "true"}


@pytest.mark.asyncio
@pytest.mark.parametrize("requested_effort", ["persistent", "disabled"])
async def test_backend_responses_forwards_persistent_as_disabled_on_wire(async_client, monkeypatch, requested_effort):
    raw_account_id = f"acc_persistent_{requested_effort}"
    auth_json = _make_auth_json(raw_account_id, f"persistent-{requested_effort}@example.com")
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    resp = await async_client.post("/api/accounts/import", files=files)
    assert resp.status_code == 200

    seen_payload: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, account_id, base_url, raise_for_status, kwargs
        seen_payload.update(payload.to_payload())
        yield (
            f'data: {{"type":"response.completed","response":{{"id":"resp_persistent_{requested_effort}",'
            '"object":"response","status":"completed","usage":{"input_tokens":2,"output_tokens":1}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [{"role": "user", "content": "hi"}],
            "reasoning": {"effort": requested_effort},
            "stream": True,
        },
    ) as stream_resp:
        assert stream_resp.status_code == 200
        lines = [line async for line in stream_resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    reasoning = cast("dict[str, JsonValue]", seen_payload["reasoning"])
    assert reasoning["effort"] == "disabled"


@pytest.mark.asyncio
async def test_backend_responses_rejects_non_object_reasoning(async_client):
    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.6-sol",
            "instructions": "",
            "input": [
                {
                    "type": "additional_tools",
                    "role": "developer",
                    "tools": [{"type": "custom", "name": "shell"}],
                },
                {"role": "user", "content": "inspect"},
            ],
            "reasoning": ["invalid"],
            "stream": True,
        },
    )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "invalid_request_error"
    assert error["type"] == "invalid_request_error"
    assert error["param"] == "reasoning"


@pytest.mark.asyncio
async def test_backend_responses_forwards_explicit_empty_tools(async_client, monkeypatch):
    # An explicit client-sent ``"tools": []`` is a real request field and must
    # keep reaching upstream as ``[]`` (issue #1184 only suppresses the
    # synthesized default for clients that omitted the field).
    raw_account_id = "acc_responses_explicit_empty_tools"
    auth_json = _make_auth_json(raw_account_id, "responses-explicit-empty-tools@example.com")
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    seen_payload: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, account_id, base_url, raise_for_status, kwargs
        seen_payload.update(payload.to_payload())
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_explicit_empty_tools",'
            '"object":"response","status":"completed","usage":{"input_tokens":2,"output_tokens":1}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    request_payload = {
        "model": "gpt-5.6",
        "instructions": "hi",
        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]}],
        "tools": [],
        "stream": True,
    }
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=request_payload,
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    assert seen_payload["tools"] == []


@pytest.mark.asyncio
async def test_backend_responses_preserves_non_message_developer_directive(async_client, monkeypatch):
    raw_account_id = "acc_future_directive"
    auth_json = _make_auth_json(raw_account_id, "future-directive@example.com")
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    developer_directive = {
        "type": "future_directive",
        "role": "developer",
        "directive": {"mode": "strict", "budget": 3},
        "reasoning_content": "directive-level reasoning",
        "tool_calls": [{"id": "call_1", "name": "future_tool"}],
    }
    seen_payload: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, account_id, base_url, raise_for_status, kwargs
        seen_payload.update(payload.to_payload())
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_future_directive",'
            '"object":"response","status":"completed","usage":{"input_tokens":2,"output_tokens":1}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    request_payload = {
        "model": "gpt-5.6-sol",
        "input": [
            developer_directive,
            {"type": "message", "role": "developer", "content": "follow the directive"},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        ],
        "stream": True,
    }
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=request_payload,
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    # Plain developer messages stay in input alongside typed directives (which
    # remain byte-identical, including keys stripped from message items).
    assert seen_payload["instructions"] == ""
    assert seen_payload["input"] == [
        developer_directive,
        {"type": "message", "role": "developer", "content": "follow the directive"},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    ]


@pytest.mark.asyncio
async def test_backend_responses_chained_turn_keeps_developer_messages_in_input(async_client, monkeypatch):
    """Developer messages on HTTP Responses turns stay in input across previous_response_id chains (#2563)."""
    raw_account_id = "acc_http_chained_dev"
    auth_json = _make_auth_json(raw_account_id, "http-chained-dev@example.com")
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    seen_payloads: list[dict[str, object]] = []
    responses_iter = iter(["resp_http_turn_1", "resp_http_turn_2"])

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, account_id, base_url, raise_for_status, kwargs
        seen_payloads.append(cast(dict[str, object], payload.to_payload()))
        response_id = next(responses_iter)
        yield (
            f'data: {{"type":"response.completed","response":{{"id":"{response_id}",'
            '"object":"response","status":"completed","usage":{"input_tokens":5,"output_tokens":2}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    developer_msg = {
        "type": "message",
        "role": "developer",
        "content": [{"type": "input_text", "text": "AGENTS.md: always run tests."}],
    }
    first_payload = {
        "model": "gpt-5.4",
        "instructions": "Base instructions",
        "input": [
            developer_msg,
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "start"}]},
        ],
        "stream": True,
    }
    async with async_client.stream("POST", "/backend-api/codex/responses", json=first_payload) as resp:
        assert resp.status_code == 200
        _ = [line async for line in resp.aiter_lines() if line]

    second_payload = {
        "model": "gpt-5.4",
        "instructions": "",
        "previous_response_id": "resp_http_turn_1",
        "input": [{"type": "message", "role": "user", "content": [{"type": "input_text", "text": "next"}]}],
        "stream": True,
    }
    async with async_client.stream("POST", "/backend-api/codex/responses", json=second_payload) as resp:
        assert resp.status_code == 200
        _ = [line async for line in resp.aiter_lines() if line]

    assert len(seen_payloads) == 2
    assert seen_payloads[0]["instructions"] == "Base instructions"
    assert seen_payloads[0]["input"] == [
        developer_msg,
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "start"}]},
    ]
    assert seen_payloads[1]["previous_response_id"] == "resp_http_turn_1"
    assert seen_payloads[1]["instructions"] == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize("access_accepted", [True, False], ids=["access-accepted", "access-rejected"])
async def test_responses_preflight_retains_unexpired_access_after_refresh_failure(
    async_client, monkeypatch, path, access_accepted
):
    auth_manager_module._clear_refresh_singleflight_state()
    raw_account_id = "acc_preflight_refresh_invalidated"
    auth_json = _make_auth_json(raw_account_id, "preflight-refresh@example.com")
    access_token = _encode_jwt({"exp": int(time.time()) + 3600})
    auth_json["tokens"]["accessToken"] = access_token
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200

    async with SessionLocal() as session:
        account = (await session.execute(select(Account))).scalars().one()
        account.last_refresh = utcnow() - timedelta(days=9)
        before = (account.access_token_encrypted, account.refresh_token_encrypted, account.last_refresh)
        await session.commit()

    refresh_calls = 0
    dispatched_tokens: list[str] = []

    async def reject_refresh(_token: str, **_kwargs: object) -> TokenRefreshResult:
        nonlocal refresh_calls
        refresh_calls += 1
        raise RefreshError("refresh_token_invalidated", "Refresh token was revoked", True)

    async def accept_access(payload, headers, access_token, account_id, **kwargs):
        del payload, headers, kwargs
        assert account_id == raw_account_id
        dispatched_tokens.append(access_token)
        if not access_accepted:
            raise proxy_module.ProxyResponseError(
                401, {"error": {"code": "invalid_api_key", "message": "Access token rejected"}}
            )
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_retained_access",'
            '"object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)
    monkeypatch.setattr(proxy_module, "core_stream_responses", accept_access)

    response = await async_client.post(
        path,
        json={"model": "gpt-5.4", "instructions": "hi", "input": [], "stream": True},
    )

    assert response.status_code == 200
    assert refresh_calls == 1
    event = _extract_first_event(response.text.splitlines())
    assert event["type"] == ("response.completed" if access_accepted else "response.failed")
    assert dispatched_tokens == [access_token]
    async with SessionLocal() as session:
        account = (await session.execute(select(Account))).scalars().one()
        assert account.status == AccountStatus.REAUTH_REQUIRED
        assert account.deactivation_reason is not None
        assert "re-login required" in account.deactivation_reason
        assert (account.access_token_encrypted, account.refresh_token_encrypted, account.last_refresh) == before
        assert TokenEncryptor().decrypt(account.access_token_encrypted) == access_token


@pytest.mark.asyncio
async def test_proxy_responses_repeated_401_after_refresh_fails_over(async_client, monkeypatch):
    refreshed_credentials: dict[str, TokenRefreshResult] = {}
    for raw_account_id, email in (
        ("acc_stream_invalidated_a", "stream-invalidated-a@example.com"),
        ("acc_stream_invalidated_b", "stream-invalidated-b@example.com"),
    ):
        auth_json = _make_auth_json(raw_account_id, email)
        refresh_token = f"refresh-{raw_account_id}"
        auth_json["tokens"]["refreshToken"] = refresh_token
        refreshed_credentials[refresh_token] = TokenRefreshResult(
            access_token=f"refreshed-{raw_account_id}",
            refresh_token=refresh_token,
            id_token=auth_json["tokens"]["idToken"],
            account_id=raw_account_id,
            plan_type="plus",
            email=email,
        )
        files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
        response = await async_client.post("/api/accounts/import", files=files)
        assert response.status_code == 200

    captured_account_ids: list[str | None] = []
    invalidated_account_id: str | None = None

    refreshed_tokens: list[str] = []

    async def refresh(refresh_token: str, **_kwargs: object) -> TokenRefreshResult:
        refreshed_tokens.append(refresh_token)
        return refreshed_credentials[refresh_token]

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", refresh)

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, base_url, raise_for_status, kwargs
        nonlocal invalidated_account_id
        if invalidated_account_id is None:
            invalidated_account_id = account_id
        captured_account_ids.append(account_id)
        if account_id == invalidated_account_id:
            if len(captured_account_ids) == 2:
                assert access_token == f"refreshed-{account_id}"
            raise proxy_module.ProxyResponseError(
                401,
                {"error": {"code": "invalid_api_key", "message": "token invalidated"}},
            )
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_stream_failover",'
            '"object":"response","status":"completed","usage":{"input_tokens":2,"output_tokens":1}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={"model": "gpt-5.4", "instructions": "hi", "input": [], "stream": True},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    assert event["response"]["id"] == "resp_stream_failover"
    assert captured_account_ids[0] == invalidated_account_id
    assert refreshed_tokens == [f"refresh-{invalidated_account_id}"]
    assert captured_account_ids[:2] == [invalidated_account_id, invalidated_account_id]
    assert len(captured_account_ids) == 3
    assert captured_account_ids[2] != invalidated_account_id


@pytest.mark.asyncio
async def test_proxy_responses_revoked_token_event_retires_account_and_fails_over(async_client, monkeypatch):
    account_ids: list[str] = []
    for suffix in ("a", "b"):
        raw_account_id = f"acc_stream_token_revoked_{suffix}"
        email = f"stream-token-revoked-{suffix}@example.com"
        auth_json = _make_auth_json(raw_account_id, email)
        response = await async_client.post(
            "/api/accounts/import",
            files={"auth_json": (f"auth-{suffix}.json", json.dumps(auth_json), "application/json")},
        )
        assert response.status_code == 200
        account_ids.append(generate_unique_account_id(raw_account_id, email))

    captured_account_ids: list[str | None] = []
    captured_payloads: list[ResponsesRequest] = []
    revoked_upstream_account_id: str | None = None

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, base_url, raise_for_status, kwargs
        nonlocal revoked_upstream_account_id
        if revoked_upstream_account_id is None:
            revoked_upstream_account_id = account_id
        captured_account_ids.append(account_id)
        captured_payloads.append(payload)
        if account_id == revoked_upstream_account_id:
            yield (
                'data: {"type":"response.failed","sequence_number":2,'
                '"response":{"id":"resp_token_revoked","status":"failed",'
                '"error":{"code":"token_revoked","type":"authentication_error",'
                '"message":"Encountered invalidated oauth token for user, failing request"}}}\n\n'
            )
            return
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_token_revoked_failover",'
            '"object":"response","status":"completed","usage":{"input_tokens":2,"output_tokens":1}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.6-sol",
            "instructions": "hi",
            "input": [
                {"type": "message", "role": "user", "content": "first question"},
                {
                    "type": "reasoning",
                    "id": "rs_revoked_owner",
                    "encrypted_content": "opaque-state",
                    "summary": [],
                },
                {
                    "type": "message",
                    "id": "msg_revoked_owner",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": "prior answer"}],
                },
                {"type": "message", "role": "user", "content": "continue"},
            ],
            "stream": True,
            "prompt_cache_key": "stream-token-revoked-sticky",
        },
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    assert event["response"]["id"] == "resp_token_revoked_failover"
    assert captured_account_ids[0] == revoked_upstream_account_id
    assert captured_account_ids[1] != revoked_upstream_account_id
    initial_input = captured_payloads[0].input
    replay_input = captured_payloads[1].input
    assert isinstance(initial_input, list)
    assert isinstance(replay_input, list)
    assert any(isinstance(item, dict) and item.get("type") == "reasoning" for item in initial_input)
    assert all(not isinstance(item, dict) or item.get("type") != "reasoning" for item in replay_input)
    assert all(not isinstance(item, dict) or "id" not in item for item in replay_input)

    async with SessionLocal() as session:
        accounts = {account.id: account for account in (await session.execute(select(Account))).scalars().all()}
    revoked_account = next(
        account for account in accounts.values() if account.chatgpt_account_id == revoked_upstream_account_id
    )
    assert revoked_account.id in account_ids
    assert revoked_account.status == AccountStatus.REAUTH_REQUIRED
    assert revoked_account.deactivation_reason == "Authentication token revoked - re-login required"


@pytest.mark.asyncio
async def test_proxy_responses_visible_token_revocation_does_not_replay(async_client, monkeypatch):
    for account_id in ("acc_revoked_visible_a", "acc_revoked_visible_b"):
        auth = _make_auth_json(account_id, f"{account_id}@example.com")
        result = await async_client.post(
            "/api/accounts/import",
            files={"auth_json": ("auth.json", json.dumps(auth), "application/json")},
        )
        assert result.status_code == 200

    dispatches: list[str | None] = []

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        dispatches.append(account_id)
        yield 'data: {"type":"response.output_text.delta","delta":"visible"}\n\n'
        raise proxy_module.ProxyResponseError(
            401,
            {"error": {"code": "token_revoked", "type": "authentication_error", "message": "token revoked"}},
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={"model": "gpt-5.6-sol", "instructions": "hi", "input": [], "stream": True},
    ) as response:
        assert response.status_code == 200
        events = list(_iter_sse_events([line async for line in response.aiter_lines() if line]))

    assert any(event.get("type") == "response.output_text.delta" and event["delta"] == "visible" for event in events)
    assert events[-1]["type"] == "response.failed"
    assert events[-1]["response"]["error"]["code"] == "token_revoked"
    assert len(dispatches) == 1


@pytest.mark.asyncio
async def test_proxy_responses_http_401_token_revoked_after_refresh_invalidation_blocks_routing(
    async_client, monkeypatch
):
    account_ids: list[str] = []
    for suffix in ("a", "b"):
        raw_account_id = f"acc_http_revoked_refresh_{suffix}"
        email = f"http-revoked-refresh-{suffix}@example.com"
        auth_json = _make_auth_json(raw_account_id, email)
        response = await async_client.post(
            "/api/accounts/import",
            files={"auth_json": (f"auth-{suffix}.json", json.dumps(auth_json), "application/json")},
        )
        assert response.status_code == 200
        account_ids.append(generate_unique_account_id(raw_account_id, email))

    revoked_upstream_account_id: str | None = None
    dispatched_upstream_account_ids: list[str | None] = []

    async def reject_refresh(*args, **kwargs):
        del args, kwargs
        raise RefreshError("refresh_token_invalidated", "Refresh token was revoked", True)

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, base_url, raise_for_status, kwargs
        nonlocal revoked_upstream_account_id
        if revoked_upstream_account_id is None:
            revoked_upstream_account_id = account_id
        dispatched_upstream_account_ids.append(account_id)
        if account_id == revoked_upstream_account_id:
            async with SessionLocal() as session:
                db_account = (
                    await session.execute(select(Account).where(Account.chatgpt_account_id == account_id))
                ).scalar_one()
                db_account.status = AccountStatus.REAUTH_REQUIRED
                db_account.deactivation_reason = "Refresh token was revoked - re-login required"
                await session.commit()
            raise proxy_module.ProxyResponseError(
                401,
                {
                    "error": {
                        "code": "token_revoked",
                        "type": "authentication_error",
                        "message": "Encountered invalidated oauth token for user, failing request",
                    }
                },
            )
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_http_revoked_ok",'
            '"object":"response","status":"completed","usage":{"input_tokens":2,"output_tokens":1}}}\n\n'
        )

    monkeypatch.setattr(auth_manager_module, "refresh_access_token", reject_refresh)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={"model": "gpt-5.6-sol", "instructions": "hi", "input": "first", "stream": True},
    ) as resp:
        assert resp.status_code == 200
        events = list(_iter_sse_events([line async for line in resp.aiter_lines() if line]))
    assert events[-1]["type"] == "response.completed"

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={"model": "gpt-5.6-sol", "instructions": "hi", "input": "second", "stream": True},
    ) as resp2:
        assert resp2.status_code == 200
        events2 = list(_iter_sse_events([line async for line in resp2.aiter_lines() if line]))
    assert events2[-1]["type"] == "response.completed"
    assert dispatched_upstream_account_ids.count(revoked_upstream_account_id) == 1

    async with SessionLocal() as session:
        accounts = {account.id: account for account in (await session.execute(select(Account))).scalars().all()}
    revoked_account = next(
        account for account in accounts.values() if account.chatgpt_account_id == revoked_upstream_account_id
    )
    assert revoked_account.id in account_ids
    assert revoked_account.status == AccountStatus.REAUTH_REQUIRED
    assert revoked_account.deactivation_reason == "Authentication token revoked - re-login required"


@pytest.mark.asyncio
async def test_proxy_responses_hard_owner_token_revoked_preserves_auth_error(async_client, monkeypatch):
    raw_account_id = "acc_stream_token_revoked_owner"
    email = "stream-token-revoked-owner@example.com"
    auth_json = _make_auth_json(raw_account_id, email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth-owner.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200

    internal_account_id = generate_unique_account_id(raw_account_id, email)
    captured_account_ids: list[str | None] = []

    async def resolve_owner(self, *, previous_response_id, api_key, session_id, surface):
        del self, api_key, session_id, surface
        assert previous_response_id == "resp_revoked_hard_owner"
        return internal_account_id

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, base_url, raise_for_status, kwargs
        captured_account_ids.append(account_id)
        yield (
            'data: {"type":"response.failed","sequence_number":2,'
            '"response":{"id":"resp_revoked_hard_owner_failure","status":"failed",'
            '"error":{"code":"token_revoked","type":"authentication_error",'
            '"message":"Encountered invalidated oauth token for user, failing request"}}}\n\n'
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", resolve_owner)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.6-sol",
            "instructions": "continue",
            "input": [],
            "previous_response_id": "resp_revoked_hard_owner",
            "stream": True,
        },
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.failed"
    assert event["response"]["error"] == {
        "code": "token_revoked",
        "message": "Encountered invalidated oauth token for user, failing request",
        "type": "authentication_error",
    }
    assert captured_account_ids == [raw_account_id]

    async with SessionLocal() as session:
        account = await session.get(Account, internal_account_id)
    assert account is not None
    assert account.status == AccountStatus.REAUTH_REQUIRED
    assert account.deactivation_reason == "Authentication token revoked - re-login required"


@pytest.mark.asyncio
async def test_proxy_responses_skips_token_expired_reauth_account_with_future_exp_on_fresh_codex_http(
    async_client,
    monkeypatch,
):
    future_exp = int(time.time()) + 7 * 24 * 3600
    expired_raw_id = "acc_http_token_expired_reauth"
    expired_email = "http-token-expired-reauth@example.com"
    healthy_raw_id = "acc_http_token_expired_healthy"
    healthy_email = "http-token-expired-healthy@example.com"

    for raw_id, email in ((expired_raw_id, expired_email), (healthy_raw_id, healthy_email)):
        auth_json = _make_auth_json(raw_id, email, plan_type="pro")
        auth_json["tokens"]["accessToken"] = _encode_jwt({"exp": future_exp})
        response = await async_client.post(
            "/api/accounts/import",
            files={"auth_json": (f"auth-{raw_id}.json", json.dumps(auth_json), "application/json")},
        )
        assert response.status_code == 200

    expired_internal_id = generate_unique_account_id(expired_raw_id, expired_email)
    healthy_internal_id = generate_unique_account_id(healthy_raw_id, healthy_email)
    async with SessionLocal() as session:
        expired_account = await session.get(Account, expired_internal_id)
        assert expired_account is not None
        expired_account.status = AccountStatus.REAUTH_REQUIRED
        expired_account.deactivation_reason = "Authentication token expired - re-login required"
        await session.commit()

    dispatched_accounts: list[str | None] = []

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, base_url, raise_for_status, kwargs
        dispatched_accounts.append(account_id)
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_fresh_http_healthy",'
            '"object":"response","status":"completed","usage":{"input_tokens":2,"output_tokens":1}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"session_id": "sid-fresh-2442"},
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": "hello",
            "stream": True,
            "prompt_cache_key": "pcache-fresh-2442",
        },
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    assert event["response"]["id"] == "resp_fresh_http_healthy"
    assert dispatched_accounts == [healthy_raw_id]

    async with SessionLocal() as session:
        sticky_rows = (await session.execute(select(StickySession))).scalars().all()
    assert sticky_rows
    assert all(row.account_id == healthy_internal_id for row in sticky_rows)


@pytest.mark.asyncio
async def test_proxy_responses_401_token_expired_blocks_refresh_warning_account_across_requests(
    async_client,
    monkeypatch,
):
    future_exp = int(time.time()) + 7 * 24 * 3600
    reauth_raw_id = "acc_http_refresh_warn_then_expired"
    reauth_email = "http-refresh-warn-then-expired@example.com"
    healthy_raw_id = "acc_http_refresh_warn_healthy"
    healthy_email = "http-refresh-warn-healthy@example.com"

    for raw_id, email in ((reauth_raw_id, reauth_email), (healthy_raw_id, healthy_email)):
        auth_json = _make_auth_json(raw_id, email, plan_type="pro")
        auth_json["tokens"]["accessToken"] = _encode_jwt({"exp": future_exp})
        response = await async_client.post(
            "/api/accounts/import",
            files={"auth_json": (f"auth-{raw_id}.json", json.dumps(auth_json), "application/json")},
        )
        assert response.status_code == 200

    reauth_internal_id = generate_unique_account_id(reauth_raw_id, reauth_email)
    async with SessionLocal() as session:
        reauth_account = await session.get(Account, reauth_internal_id)
        assert reauth_account is not None
        reauth_account.status = AccountStatus.REAUTH_REQUIRED
        reauth_account.deactivation_reason = "Refresh token expired - re-login required"
        await session.commit()

    # Negative control: a refresh-token-only warning account with unexpired JWT exp
    # remains selectable when pinned/chosen and upstream accepts its access token.
    reject_first = False
    dispatched_accounts: list[str | None] = []

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, base_url, raise_for_status, kwargs
        dispatched_accounts.append(account_id)
        if reject_first and account_id == reauth_raw_id:
            raise proxy_module.ProxyResponseError(
                401,
                {
                    "error": {
                        "code": "token_expired",
                        "type": "authentication_error",
                        "message": "Provided authentication token is expired.",
                    }
                },
            )
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_refresh_warn_ok",'
            '"object":"response","status":"completed","usage":{"input_tokens":2,"output_tokens":1}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    # Pin via prompt_cache_key to reauth_internal_id first (negative control).
    async with SessionLocal() as session:
        session.add(
            StickySession(
                key="pcache-warn-first",
                kind=StickySessionKind.PROMPT_CACHE,
                account_id=reauth_internal_id,
            )
        )
        await session.commit()

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": "hello",
            "stream": True,
            "prompt_cache_key": "pcache-warn-first",
        },
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]
    assert _extract_first_event(lines)["type"] == "response.completed"
    assert dispatched_accounts == [reauth_raw_id]

    # Now upstream rejects the stored access token early with 401 token_expired.
    reject_first = True
    dispatched_accounts.clear()

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": "hello",
            "stream": True,
            "prompt_cache_key": "pcache-warn-first",
        },
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]
    assert _extract_first_event(lines)["type"] == "response.completed"
    assert dispatched_accounts == [reauth_raw_id, healthy_raw_id]

    async with SessionLocal() as session:
        updated_account = await session.get(Account, reauth_internal_id)
        assert updated_account is not None
        assert updated_account.status == AccountStatus.REAUTH_REQUIRED
        assert updated_account.deactivation_reason == "Authentication token expired - re-login required"

    # A later independent fresh request must never select the token_expired account again.
    dispatched_accounts.clear()
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        headers={"session_id": "sid-after-token-expired"},
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": "hello again",
            "stream": True,
            "prompt_cache_key": "pcache-after-token-expired",
        },
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]
    assert _extract_first_event(lines)["type"] == "response.completed"
    assert dispatched_accounts == [healthy_raw_id]


@pytest.mark.asyncio
async def test_proxy_responses_compaction_trigger_elides_required_tool_image_and_streams_item(
    async_client,
    monkeypatch,
):
    email = "compact-trigger@example.com"
    raw_account_id = "acc_compact_trigger"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    other_email = "compact-trigger-other@example.com"
    other_raw_account_id = "acc_compact_trigger_other"
    other_auth_json = _make_auth_json(other_raw_account_id, other_email)
    other_files = {"auth_json": ("auth.json", json.dumps(other_auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=other_files)
    assert response.status_code == 200

    async with SessionLocal() as session:
        accounts = {
            account.chatgpt_account_id: account
            for account in (await session.execute(select(Account))).scalars().all()
            if account.chatgpt_account_id in {raw_account_id, other_raw_account_id}
        }
        owner_account = accounts[raw_account_id]
        session.add(
            RequestLog(
                account_id=owner_account.id,
                session_id="sid_compact_trigger",
                request_id="resp_compact_anchor",
                request_kind="response_create",
                model="gpt-5.1",
                status="success",
            )
        )
        await session.commit()

    seen_payload: dict[str, object] = {}
    selection_preferred_ids: list[str | None] = []

    async def fake_select_account(self, deadline: float, **kwargs):
        del self, deadline
        preferred_account_id = cast(str | None, kwargs.get("preferred_account_id"))
        selection_preferred_ids.append(preferred_account_id)
        assert preferred_account_id == owner_account.id
        return proxy_module.AccountSelection(account=owner_account, error_message=None, error_code=None)

    async def fake_compact(payload, headers, access_token, account_id, **kwargs):
        del headers, access_token, kwargs
        wire_payload = payload.to_payload()
        seen_payload["payload"] = wire_payload
        seen_payload["input"] = wire_payload["input"]
        seen_payload["model"] = payload.model
        seen_payload["previous_response_id"] = getattr(payload, "previous_response_id", None)
        seen_payload["conversation"] = getattr(payload, "conversation", None)
        seen_payload["account_id"] = account_id
        return CompactResponsePayload.model_validate(
            {
                "object": "response.compaction",
                "compaction_summary": {
                    "id": "cmp_trigger_summary",
                    "encrypted_content": "ENCRYPTED_CONTEXT_COMPACTION_SUMMARY",
                    "summary_text": "condensed thread state",
                },
                "usage": {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15},
            }
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget_compatible", fake_select_account)
    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    payload = {
        "model": "gpt-5.1",
        "instructions": "compact this turn",
        "input": [
            {"role": "user", "content": "hello"},
            {
                "type": "custom_tool_call",
                "name": "view_image",
                "call_id": "call_route_image",
                "input": "{}",
            },
            {
                "type": "custom_tool_call_output",
                "call_id": "call_route_image",
                "output": [
                    {"type": "input_text", "text": "Image Size: 1512x982."},
                    {
                        "type": "input_image",
                        "image_url": "data:image/png;base64," + "A" * 500_000,
                    },
                ],
            },
            {"type": "compaction_trigger"},
        ],
        "previous_response_id": "resp_compact_anchor",
        "promptCacheKey": "compact-cache-affinity",
        "include": [],
        "stream": True,
    }
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={"session_id": "sid_compact_trigger"},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    events = list(_iter_sse_events(lines))
    assert [event["type"] for event in events] == [
        "response.created",
        "response.output_item.added",
        "response.output_item.done",
        "response.completed",
    ]
    assert [event["sequence_number"] for event in events] == [0, 1, 2, 3]
    assert selection_preferred_ids == [owner_account.id]
    assert seen_payload["model"] == "gpt-5.1"
    compact_input = cast(list[Mapping[str, object]], seen_payload["input"])
    assert compact_input[0] == {"role": "user", "content": "hello"}
    assert compact_input[1]["call_id"] == "call_route_image"
    assert compact_input[2]["call_id"] == "call_route_image"
    compact_input_json = json.dumps(compact_input)
    assert "Image Size: 1512x982." in compact_input_json
    assert "Omitted inline image bytes that were already observed before compaction" in compact_input_json
    assert "data:image/png;base64" not in compact_input_json
    assert compact_input[-1] == {"type": "compaction_trigger"}
    assert sum(1 for item in compact_input if item.get("type") == "compaction_trigger") == 1
    assert seen_payload["previous_response_id"] == "resp_compact_anchor"
    assert seen_payload["account_id"] == raw_account_id
    compact_payload = cast(Mapping[str, object], seen_payload["payload"])
    assert compact_payload["prompt_cache_key"] == "compact-cache-affinity"
    assert "include" not in compact_payload
    assert "stream" not in compact_payload
    assert events[1]["item"] == {
        "id": "cmp_trigger_summary",
        "type": "compaction",
        "status": "in_progress",
        "encrypted_content": "ENCRYPTED_CONTEXT_COMPACTION_SUMMARY",
    }
    terminal_item = {
        "id": "cmp_trigger_summary",
        "type": "compaction",
        "status": "completed",
        "encrypted_content": "ENCRYPTED_CONTEXT_COMPACTION_SUMMARY",
    }
    assert events[2]["item"] == terminal_item
    assert events[3]["response"]["output"] == [terminal_item]
    assert events[3]["response"]["usage"] == {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15}
    assert lines[-1] == "data: [DONE]"


@pytest.mark.asyncio
async def test_backend_responses_image_bypass_accepts_echoed_proxy_turn_state(async_client, monkeypatch):
    """Image requests bypass the bridge but keep proxy-issued turn markers usable."""
    email = "image-bypass-turn-state@example.com"
    raw_account_id = "acc_image_bypass_turn_state"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    # Under allow-bounded-inline-images-on-bridge (default ON), bounded inline
    # images ride the bridge; pin inline_images_enabled=False so this
    # bypass-contract test keeps exercising the image-bypass path.
    app_settings = Settings(
        _env_file=None,
        http_responses_session_bridge_enabled=True,
        http_responses_session_bridge_inline_images_enabled=False,
        proxy_request_budget_seconds=75.0,
        compact_request_budget_seconds=75.0,
        transcription_request_budget_seconds=120.0,
        stream_idle_timeout_seconds=300.0,
        proxy_response_create_limit=64,
    )
    dashboard_settings = DashboardSettings(
        id=1,
        sticky_threads_enabled=False,
        upstream_stream_transport="auto",
        http_downstream_transport_policy="always_websocket",
        prohibit_fast_mode=False,
        prefer_earlier_reset_accounts=False,
        routing_strategy="usage_weighted",
        openai_cache_affinity_max_age_seconds=300,
        import_without_overwrite=False,
        totp_required_on_login=False,
        api_key_auth_enabled=False,
        http_responses_session_bridge_prompt_cache_idle_ttl_seconds=3600,
        http_responses_session_bridge_gateway_safe_mode=False,
        sticky_reallocation_budget_threshold_pct=95.0,
    )

    class _SettingsCache:
        async def get(self) -> DashboardSettings:
            return dashboard_settings

    upstream_calls: list[tuple[str | None, str | None]] = []

    async def fake_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        **kwargs,
    ):
        del payload, access_token, base_url, raise_for_status
        upstream_calls.append((account_id, headers.get("x-codex-turn-state")))
        assert kwargs.get("upstream_stream_transport_override") == "http"
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_image_bypass",'
            '"object":"response","status":"completed","output":[],'
            '"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "get_settings", lambda: app_settings)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _SettingsCache())
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.1",
        "instructions": "Describe the image.",
        "input": [
            {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "What is shown?"},
                    {"type": "input_image", "image_url": "data:image/png;base64,AA=="},
                ],
            }
        ],
        "stream": True,
    }

    first = await async_client.post("/backend-api/codex/responses", json=payload)
    assert first.status_code == 200, first.text
    first_turn_state = first.headers.get("x-codex-turn-state")
    assert first_turn_state is not None
    assert first_turn_state.startswith("http_turn_")

    second = await async_client.post(
        "/backend-api/codex/responses",
        headers={"x-codex-turn-state": first_turn_state},
        json=payload,
    )
    assert second.status_code == 200, second.text
    assert second.headers.get("x-codex-turn-state") == first_turn_state
    assert upstream_calls == [
        (raw_account_id, None),
        (raw_account_id, first_turn_state),
    ]


@pytest.mark.asyncio
async def test_proxy_responses_compaction_trigger_preserves_conversation(async_client, monkeypatch):
    email = "compact-trigger-conversation@example.com"
    raw_account_id = "acc_compact_trigger_conversation"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async with SessionLocal() as session:
        owner_account = (
            await session.execute(select(Account).where(Account.chatgpt_account_id == raw_account_id))
        ).scalar_one()

    seen_payload: dict[str, object] = {}

    async def fake_select_account(self, deadline: float, **kwargs):
        del self, deadline, kwargs
        return proxy_module.AccountSelection(account=owner_account, error_message=None, error_code=None)

    async def fake_compact(payload, headers, access_token, account_id, **kwargs):
        del headers, access_token, kwargs
        seen_payload["payload"] = payload.model_dump(mode="json", exclude_none=True)
        seen_payload["conversation"] = getattr(payload, "conversation", None)
        seen_payload["account_id"] = account_id
        return CompactResponsePayload.model_validate(
            {
                "object": "response.compaction",
                "compaction_summary": {
                    "encrypted_content": "ENCRYPTED_CONTEXT_COMPACTION_SUMMARY",
                    "summary_text": "condensed thread state",
                },
            }
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget_compatible", fake_select_account)
    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    payload = {
        "model": "gpt-5.1",
        "input": [
            {"role": "user", "content": "hello"},
            {"type": "compaction_trigger"},
        ],
        "conversation": "conv_compact_anchor",
        "include": [],
        "stream": True,
    }
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={"session_id": "sid_compact_trigger_conversation"},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    events = list(_iter_sse_events(lines))
    assert [event["type"] for event in events] == [
        "response.created",
        "response.output_item.added",
        "response.output_item.done",
        "response.completed",
    ]
    assert [event["sequence_number"] for event in events] == [0, 1, 2, 3]
    assert seen_payload["conversation"] == "conv_compact_anchor"
    assert seen_payload["account_id"] == raw_account_id
    compact_payload = cast(Mapping[str, object], seen_payload["payload"])
    assert compact_payload["conversation"] == "conv_compact_anchor"
    assert "include" not in compact_payload
    assert "stream" not in compact_payload


@pytest.mark.asyncio
async def test_proxy_responses_compaction_trigger_rejects_untrimmable_input_before_admission(
    async_client,
    monkeypatch,
):
    async def unexpected_admission(*args, **kwargs):
        del args, kwargs
        pytest.fail("admission should not run for an untrimmable compaction trigger")

    async def unexpected_limits(*args, **kwargs):
        del args, kwargs
        pytest.fail("limit reservation should not run for an untrimmable compaction trigger")

    async def unexpected_compact(*args, **kwargs):
        del args, kwargs
        pytest.fail("compact should not run for an untrimmable compaction trigger")

    monkeypatch.setattr(proxy_api_module, "_opportunistic_admission_denial", unexpected_admission)
    monkeypatch.setattr(proxy_api_module, "_enforce_request_limits", unexpected_limits)
    monkeypatch.setattr(proxy_module.ProxyService, "compact_responses", unexpected_compact)

    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "compact this turn",
            "input": [
                {"role": "user", "content": "initial instructions"},
                {"role": "assistant", "content": "middle context " + "y" * 500_000},
                {"role": "user", "content": "latest request " + "x" * 500_000},
                {"type": "compaction_trigger"},
            ],
            "stream": True,
        },
    )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert error["code"] == "responses_compact_input_too_large"
    assert error["param"] == "input"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "input_items",
    [
        [{"type": "compaction_trigger"}, {"role": "user", "content": "hello"}],
        [{"role": "user", "content": "hello"}, {"type": "compaction_trigger"}, {"type": "compaction_trigger"}],
        [
            {"role": "user", "content": "hello"},
            {"type": "compaction_trigger"},
            {"role": "developer", "content": "still trailing"},
        ],
    ],
)
async def test_proxy_responses_rejects_malformed_compaction_trigger(async_client, monkeypatch, input_items):
    email = "compact-trigger-invalid@example.com"
    raw_account_id = "acc_compact_trigger_invalid"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_compact(*args, **kwargs):
        del args, kwargs
        pytest.fail("compact should not be called for malformed compaction_trigger placement")

    monkeypatch.setattr(proxy_module, "core_compact_responses", fake_compact)

    payload = {
        "model": "gpt-5.1",
        "instructions": "compact this turn",
        "input": input_items,
        "stream": True,
    }
    response = await async_client.post("/backend-api/codex/responses", json=payload)

    assert response.status_code == 400
    body = response.json()
    assert body["error"]["type"] == "invalid_request_error"
    assert body["error"]["code"] == "invalid_request_error"
    assert body["error"]["param"] == "input"


@pytest.mark.asyncio
async def test_proxy_responses_stream_surfaces_additional_quota_data_unavailable(async_client):
    email = "gated-unavailable@example.com"
    raw_account_id = "acc_gated_unavailable"
    auth_json = _make_auth_json(raw_account_id, email, plan_type="pro")
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    payload = {"model": "gpt-5.3-codex-spark", "instructions": "hi", "input": [], "stream": True}
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.failed"
    assert event["response"]["error"]["code"] == "additional_quota_data_unavailable"


@pytest.mark.asyncio
async def test_proxy_responses_routes_spark_when_fresh_quota_overrides_account_catalog(
    async_client,
    monkeypatch,
) -> None:
    email = "spark-account-catalog-omission@example.com"
    raw_account_id = "acc_spark_account_catalog_omission"
    account_id = generate_unique_account_id(raw_account_id, email)
    auth_json = _make_auth_json(raw_account_id, email, plan_type="pro")
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async with SessionLocal() as session:
        additional_usage = AdditionalUsageRepository(session)
        await additional_usage.add_entry(
            account_id=account_id,
            limit_name="GPT-5.3-Codex-Spark",
            metered_feature="codex_bengalfox",
            window="primary",
            used_percent=0.0,
            reset_at=None,
            window_minutes=300,
            recorded_at=utcnow(),
        )

    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            get_snapshot=lambda: SimpleNamespace(account_plans={account_id: "pro"}),
            account_ids_for_model=lambda _model: frozenset(),
            plan_types_for_model=lambda _model: frozenset({"pro"}),
        ),
    )

    seen_payload: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, selected_account_id, base_url=None, **kwargs):
        del headers, access_token, base_url, kwargs
        seen_payload.update(payload.to_payload())
        seen_payload["selected_account_id"] = selected_account_id
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_spark_catalog_omission",'
            '"object":"response","status":"completed","output":[],"usage":'
            '{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.3-codex-spark", "instructions": "hi", "input": [], "stream": True}
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    assert seen_payload["model"] == "gpt-5.3-codex-spark"
    assert seen_payload["selected_account_id"] == raw_account_id


@pytest.mark.asyncio
async def test_proxy_responses_spark_additional_quota_does_not_bypass_account_usage_limit(
    async_client,
    monkeypatch,
) -> None:
    email = "spark-account-usage-limited@example.com"
    raw_account_id = "acc_spark_account_usage_limited"
    account_id = generate_unique_account_id(raw_account_id, email)
    auth_json = _make_auth_json(raw_account_id, email, plan_type="pro")
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async with SessionLocal() as session:
        usage = UsageRepository(session)
        await usage.add_entry(
            account_id=account_id,
            window="primary",
            used_percent=10.0,
            reset_at=None,
            window_minutes=300,
            recorded_at=utcnow(),
        )
        additional_usage = AdditionalUsageRepository(session)
        await additional_usage.add_entry(
            account_id=account_id,
            limit_name="GPT-5.3-Codex-Spark",
            metered_feature="codex_bengalfox",
            window="primary",
            used_percent=1.0,
            reset_at=None,
            window_minutes=300,
            recorded_at=utcnow(),
        )

    changed = await async_client.put(
        f"/api/accounts/{account_id}/usage-limit",
        json={"enabled": True, "percent": 10.0},
    )
    assert changed.status_code == 200
    monkeypatch.setattr(
        "app.modules.proxy.load_balancer.get_model_registry",
        lambda: SimpleNamespace(
            get_snapshot=lambda: SimpleNamespace(account_plans={account_id: "pro"}),
            account_ids_for_model=lambda _model: frozenset(),
            plan_types_for_model=lambda _model: frozenset({"pro"}),
        ),
    )

    async def fail_stream(*args, **kwargs):
        del args, kwargs
        pytest.fail("account usage limit must reject before upstream dispatch")
        yield ""  # pragma: no cover

    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_stream)

    payload = {"model": "gpt-5.3-codex-spark", "instructions": "hi", "input": [], "stream": True}
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.failed"
    assert event["response"]["error"] == {
        "message": "All otherwise available accounts have reached their usage limit or lack current usage data",
        "type": "rate_limit_error",
        "code": "account_usage_limit_reached",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["probe", "seed"])
async def test_proxy_policy_change_at_final_selection_wait_prevents_dispatch(
    async_client,
    app_instance,
    monkeypatch,
    boundary,
) -> None:
    account_ids = []
    for suffix in ("owner", "healthy"):
        email, raw_id = f"final-{boundary}-{suffix}@example.com", f"final-{boundary}-{suffix}"
        imported = await async_client.post(
            "/api/accounts/import",
            files={"auth_json": ("auth.json", json.dumps(_make_auth_json(raw_id, email)), "application/json")},
        )
        assert imported.status_code == 200
        account_ids.append(generate_unique_account_id(raw_id, email))
    owner_id, healthy_id = account_ids
    async with SessionLocal() as session:
        for account_id in account_ids:
            await UsageRepository(session).add_entry(account_id, 10.0, window="primary", window_minutes=300)
        if boundary == "seed":
            await RequestLogsRepository(session).add_log(
                account_id=owner_id,
                request_id="resp_seed_owner",
                model="gpt-5.1",
                input_tokens=1,
                output_tokens=1,
                latency_ms=1,
                status="success",
                error_code=None,
                session_id="final-seed-process",
            )
    changed = await async_client.put(
        f"/api/accounts/{owner_id}/usage-limit",
        json={"enabled": True, "percent": 20.0},
    )
    assert changed.status_code == 200
    service = get_proxy_service_for_app(app_instance)
    balancer = service._load_balancer
    waiting, release = asyncio.Event(), asyncio.Event()
    base_lock = balancer._runtime_lock
    lock_held = False
    seed_key = None
    if boundary == "probe":
        balancer._runtime[owner_id] = RuntimeState(health_tier=HEALTH_TIER_PROBING, last_selected_at=0.0, version=17)
        original_persist = balancer._persist_selection_state

        class ObservedLock:
            async def __aenter__(self):
                if base_lock.locked():
                    waiting.set()
                await base_lock.acquire()

            async def __aexit__(self, *_args):
                base_lock.release()

        async def persist_then_hold_commit(*args, **kwargs):
            nonlocal lock_held
            result = await original_persist(*args, **kwargs)
            if not lock_held and balancer._runtime[owner_id].inflight_streams:
                await base_lock.acquire()
                lock_held = True
            return result

        monkeypatch.setattr(balancer, "_runtime_lock", ObservedLock())
        monkeypatch.setattr(balancer, "_persist_selection_state", persist_then_hold_commit)
    else:
        original_insert = StickySessionsRepository.insert_if_absent

        async def persist_seed_then_wait(self, key, account_id, kind):
            nonlocal seed_key
            result = await original_insert(self, key, account_id, kind)
            seed_key = key
            waiting.set()
            await release.wait()
            return result

        monkeypatch.setattr(StickySessionsRepository, "insert_if_absent", persist_seed_then_wait)

    sends = []

    async def upstream(payload, headers, access_token, account_id, **kwargs):
        sends.append(account_id)
        yield 'data: {"type":"response.completed","response":{"id":"resp_final_wait","status":"completed"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", upstream)
    payload = {"model": "gpt-5.1", "input": "hello", "stream": True}
    headers = {}
    if boundary == "seed":
        payload["previous_response_id"] = "resp_seed_owner"
        headers = {"session_id": "final-seed-process", "thread-id": "final-seed-thread"}
    task = asyncio.create_task(async_client.post("/backend-api/codex/responses", json=payload, headers=headers))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        changed = await async_client.put(
            f"/api/accounts/{owner_id}/usage-limit",
            json={"enabled": True, "percent": 10.0},
        )
        assert changed.status_code == 200
        if lock_held:
            base_lock.release()
            lock_held = False
        release.set()
        response = await asyncio.wait_for(task, timeout=5)
        if boundary == "probe":
            assert response.status_code == 200
            assert sends == ["final-probe-healthy"]
            assert balancer._runtime[owner_id].last_selected_at == 0.0
        else:
            assert response.status_code == 502
            assert sends == []
            assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
            assert seed_key is not None
            async with SessionLocal() as session:
                assert (
                    await StickySessionsRepository(session).get_account_id(
                        seed_key,
                        kind=StickySessionKind.CODEX_SESSION,
                    )
                    == owner_id
                )
        assert await balancer.account_pressure_snapshot(owner_id) == (0, 0, 0.0)
        assert await balancer.account_pressure_snapshot(healthy_id) == (0, 0, 0.0)
    finally:
        if lock_held:
            base_lock.release()
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_websocket_policy_rejection_settles_real_reservation(
    async_client,
    app_instance,
    monkeypatch,
) -> None:
    raw_id, email = "cancelled-policy-owner", "cancelled-policy-owner@example.com"
    imported = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(_make_auth_json(raw_id, email)), "application/json")},
    )
    assert imported.status_code == 200
    owner_id = generate_unique_account_id(raw_id, email)
    async with SessionLocal() as session:
        account = await session.get(Account, owner_id)
        assert account is not None
        await UsageRepository(session).add_entry(owner_id, 10.0, window="primary", window_minutes=300)
        keys = ApiKeysService(ApiKeysRepository(session))
        key = await keys.create_key(
            ApiKeyCreateData(
                name="cancelled policy rejection",
                allowed_models=None,
                limits=[LimitRuleInput(limit_type="total_tokens", limit_window="weekly", max_value=1_000_000)],
            )
        )
    changed = await async_client.put(
        f"/api/accounts/{owner_id}/usage-limit",
        json={"enabled": True, "percent": 20.0},
    )
    assert changed.status_code == 200
    service = get_proxy_service_for_app(app_instance)
    balancer = service._load_balancer
    cleanup_started, upstream_closed = asyncio.Event(), asyncio.Event()
    states = []
    sent_upstream, sent_downstream = [], []
    lock_held = False
    checks = 0
    original_prepare = service._prepare_websocket_response_create_request
    original_authorize = balancer.authorize_account_fresh
    original_release = balancer.release_account_lease
    request_text = json.dumps({"type": "response.create", "model": "gpt-5.1", "instructions": "hi", "input": "hello"})

    class Downstream:
        received = False

        async def receive(self):
            if not self.received:
                self.received = True
                return {"type": "websocket.receive", "text": request_text}
            await asyncio.Event().wait()

        async def send_text(self, text):
            sent_downstream.append(json.loads(text))

        async def close(self, **kwargs):
            pass

    class Upstream:
        async def send_text(self, text):
            sent_upstream.append(text)

        async def receive(self):
            await upstream_closed.wait()
            return SimpleNamespace(kind="close", text=None, data=None, close_code=1000, error=None)

        async def close(self):
            upstream_closed.set()

    upstream = Upstream()

    async def connect(*args, **kwargs):
        return account, upstream

    async def prepare(*args, **kwargs):
        prepared = await original_prepare(*args, **kwargs)
        assert prepared.request_state is not None
        states.append(prepared.request_state)
        return prepared

    async def authorize(account_id):
        nonlocal checks, lock_held
        checks += 1
        if checks == 2:
            await balancer._runtime_lock.acquire()
            lock_held = True
            changed = await async_client.put(
                f"/api/accounts/{owner_id}/usage-limit",
                json={"enabled": True, "percent": 10.0},
            )
            assert changed.status_code == 200
        return await original_authorize(account_id)

    async def release_lease(lease):
        if checks == 2 and lease is not None:
            cleanup_started.set()
        await original_release(lease)

    monkeypatch.setattr(service, "_connect_proxy_websocket", connect)
    monkeypatch.setattr(service, "_prepare_websocket_response_create_request", prepare)
    monkeypatch.setattr(service, "_start_request_state_api_key_reservation_heartbeat", lambda *args, **kwargs: None)
    monkeypatch.setattr(balancer, "authorize_account_fresh", authorize)
    monkeypatch.setattr(balancer, "release_account_lease", release_lease)
    task = asyncio.create_task(
        service.proxy_responses_websocket(
            cast(WebSocket, Downstream()),
            {},
            codex_session_affinity=False,
            openai_cache_affinity=False,
            api_key=key,
        )
    )
    try:
        try:
            await asyncio.wait_for(cleanup_started.wait(), timeout=5)
        except TimeoutError:
            if task.done():
                task.result()
            pytest.fail(f"rejection cleanup not reached: checks={checks}, events={sent_downstream}")
        state = states[0]
        reservation = state.api_key_reservation
        assert reservation is not None
        async with SessionLocal() as session:
            row = await session.get(ApiKeyUsageReservation, reservation.reservation_id)
            assert row is not None and row.status == "reserved"
            reserved = await session.scalar(select(ApiKeyLimit.current_value).where(ApiKeyLimit.api_key_id == key.id))
            assert reserved is not None and reserved > 0
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        balancer._runtime_lock.release()
        lock_held = False
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        assert await service.drain_persistence_tasks(timeout_seconds=5)
        assert sent_upstream == []
        assert state.api_key_reservation is None
        assert not state.response_create_gate_acquired
        assert await balancer.account_pressure_snapshot(owner_id) == (0, 0, 0.0)
        async with SessionLocal() as session:
            row = await session.get(ApiKeyUsageReservation, reservation.reservation_id)
            assert row is not None and row.status == "released"
            assert await session.scalar(select(ApiKeyLimit.current_value).where(ApiKeyLimit.api_key_id == key.id)) == 0
        terminals = [event for event in sent_downstream if event.get("type") == "response.failed"]
        assert len(terminals) == 1
        assert terminals[0]["response"]["error"]["code"] == "account_usage_limit_reached"
        assert terminals[0]["response"]["error"]["type"] == "rate_limit_error"
    finally:
        if lock_held:
            balancer._runtime_lock.release()
        upstream_closed.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await service.drain_persistence_tasks(timeout_seconds=5)


@pytest.mark.asyncio
async def test_proxy_responses_accepts_openai_style_payload_without_instructions(async_client):
    payload = {"model": "gpt-5.1", "input": "hi", "stream": True}
    request_id = "req_backend_openai_style_123"
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={"x-request-id": request_id},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.failed"
    assert event["response"]["id"] == request_id
    assert event["response"]["error"]["code"] == "no_accounts"


@pytest.mark.asyncio
async def test_proxy_responses_rejects_strict_function_tool_violation(async_client):
    payload = {
        "model": "gpt-5.2",
        "input": [{"role": "user", "content": "Weather in Seoul?"}],
        "tools": [
            {
                "type": "function",
                "name": "get_weather",
                "description": "x",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
                "strict": True,
            }
        ],
        "stream": True,
    }
    resp = await async_client.post("/backend-api/codex/responses", json=payload)

    assert resp.status_code == 400
    body = resp.json()
    assert body["error"]["code"] == "invalid_function_parameters"
    assert body["error"]["type"] == "invalid_request_error"
    assert body["error"]["param"] == "tools[0].parameters"
    assert "get_weather" in body["error"]["message"]


@pytest.mark.asyncio
async def test_proxy_responses_openai_shape_custom_client_gets_sdk_sse_contract(async_client, monkeypatch):
    email = "backend-openai-shape@example.com"
    raw_account_id = "acc_backend_openai_shape"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"codex.rate_limits","plan_type":"pro","rate_limits":{"allowed":true}}\n\n'
        yield (
            'data: {"type":"response.completed","sequence_number":1,'
            '"response":{"id":"resp_custom_client","object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "input": "hi", "stream": True}
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={"accept": "text/event-stream", "user-agent": "custom-client/1.0"},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event_types = [event["type"] for event in _iter_sse_events(lines)]
    assert event_types[0] == "response.created"
    assert "codex.rate_limits" not in event_types
    assert "response.completed" in event_types


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "native"),
    [
        ("/v1/responses", False),
        ("/v1/responses/", False),
        ("/backend-api/codex/responses", False),
        ("/backend-api/codex/responses/", False),
        ("/backend-api/codex/responses", True),
        ("/backend-api/codex/responses/", True),
    ],
    ids=["v1", "v1-slash", "backend-public", "backend-public-slash", "backend-native", "backend-native-slash"],
)
async def test_responses_routes_filter_vendor_events_only_for_public_contract(async_client, monkeypatch, route, native):
    auth_json = _make_auth_json("acc_vendor_events", "vendor-events@example.com")
    response = await async_client.post(
        "/api/accounts/import", files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    )
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"codex.rate_limits","plan_type":"pro","rate_limits":{"allowed":true}}\n\n'
        yield (
            'event: response.created\ndata: {"type":"response.created","sequence_number":0,'
            '"response":{"id":"resp_vendor","object":"response","status":"in_progress",'
            '"instructions":"Keep this string.","output":[]}}\n\n'
        )
        yield (
            'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","sequence_number":1,'
            '"item_id":"msg_vendor","output_index":0,"content_index":0,"delta":"Commit message"}\n\n'
        )
        yield 'event: responsesapi.websocket_timing\ndata: {"type":"responsesapi.websocket_timing","latency_ms":12}\n\n'
        yield (
            'event: response.completed\ndata: {"type":"response.completed","sequence_number":2,'
            '"response":{"id":"resp_vendor","object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    payload = {"model": "gpt-5.1", "input": "hi", "stream": True}
    if native:
        payload["instructions"] = "hi"
    async with async_client.stream(
        "POST",
        route,
        json=payload,
        headers={"accept": "text/event-stream", "user-agent": "codex-cli/1.0" if native else "custom-client/1.0"},
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        lines = [line async for line in resp.aiter_lines() if line]

    events = list(_iter_sse_events(lines))
    event_types = [event["type"] for event in events]
    if native:
        assert event_types == [
            "codex.rate_limits",
            "response.created",
            "response.output_text.delta",
            "responsesapi.websocket_timing",
            "response.completed",
        ]
    else:
        assert event_types == ["response.created", "response.output_text.delta", "response.completed"]
    created = next(event for event in events if event["type"] == "response.created")
    assert created["response"]["instructions"] == "Keep this string."
    delta = next(event for event in events if event["type"] == "response.output_text.delta")
    assert delta["delta"] == "Commit message"
    assert events[-1]["response"]["status"] == "completed"


@pytest.mark.asyncio
async def test_proxy_responses_null_instructions_gets_sdk_sse_contract(async_client, monkeypatch):
    email = "backend-openai-null-instructions@example.com"
    raw_account_id = "acc_backend_openai_null_instructions"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        assert payload.instructions == ""
        yield 'data: {"type":"codex.rate_limits","plan_type":"pro","rate_limits":{"allowed":true}}\n\n'
        yield (
            'data: {"type":"response.completed","sequence_number":1,'
            '"response":{"id":"resp_null_instructions","object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "instructions": None, "input": "hi", "stream": True}
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={"accept": "text/event-stream", "user-agent": "custom-client/1.0"},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event_types = [event["type"] for event in _iter_sse_events(lines)]
    assert event_types[0] == "response.created"
    assert "codex.rate_limits" not in event_types
    assert "response.completed" in event_types


@pytest.mark.asyncio
async def test_proxy_responses_instructionless_array_input_gets_sdk_sse_contract(async_client, monkeypatch):
    email = "backend-openai-array@example.com"
    raw_account_id = "acc_backend_openai_array"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"codex.rate_limits","plan_type":"pro","rate_limits":{"allowed":true}}\n\n'
        yield (
            'data: {"type":"response.completed","sequence_number":1,'
            '"response":{"id":"resp_openai_array","object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.1",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
        "stream": True,
    }
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={"accept": "text/event-stream", "user-agent": "custom-client/1.0"},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event_types = [event["type"] for event in _iter_sse_events(lines)]
    assert event_types[0] == "response.created"
    assert "codex.rate_limits" not in event_types
    assert "response.completed" in event_types


@pytest.mark.asyncio
async def test_proxy_responses_native_string_input_with_instructions_preserves_vendor_events(
    async_client,
    monkeypatch,
):
    email = "backend-native-string@example.com"
    raw_account_id = "acc_backend_native_string"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"codex.rate_limits","plan_type":"pro","rate_limits":{"allowed":true}}\n\n'
        yield (
            'data: {"type":"response.completed","sequence_number":1,'
            '"response":{"id":"resp_native_string","object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": "hello", "stream": True}
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={"accept": "text/event-stream", "user-agent": "codex-cli/1.0"},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event_types = [event["type"] for event in _iter_sse_events(lines)]
    assert event_types[0] == "codex.rate_limits"
    assert "response.created" not in event_types
    assert "response.completed" in event_types


@pytest.mark.asyncio
async def test_proxy_responses_native_conversation_preserves_vendor_events(async_client, monkeypatch):
    email = "backend-native-conversation@example.com"
    raw_account_id = "acc_backend_native_conversation"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"codex.rate_limits","plan_type":"pro","rate_limits":{"allowed":true}}\n\n'
        yield (
            'data: {"type":"response.completed","sequence_number":1,'
            '"response":{"id":"resp_native_conversation","object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.1",
        "conversation": "conv_native_continuation",
        "instructions": "continue",
        "input": "hello",
        "stream": True,
    }
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={"accept": "text/event-stream", "user-agent": "custom-client/1.0"},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event_types = [event["type"] for event in _iter_sse_events(lines)]
    assert event_types[0] == "codex.rate_limits"
    assert "response.created" not in event_types
    assert "response.completed" in event_types


@pytest.mark.asyncio
async def test_proxy_responses_native_openai_routing_headers_preserve_vendor_events(async_client, monkeypatch):
    email = "backend-native-openai-headers@example.com"
    raw_account_id = "acc_backend_native_openai_headers"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"codex.rate_limits","plan_type":"pro","rate_limits":{"allowed":true}}\n\n'
        yield (
            'data: {"type":"response.completed","sequence_number":1,'
            '"response":{"id":"resp_native_openai_headers","object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": "hello", "stream": True}
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={
            "accept": "text/event-stream",
            "openai-organization": "org_native_route",
            "openai-project": "proj_native_route",
            "openai-version": "2020-10-01",
            "user-agent": "custom-client/1.0",
        },
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event_types = [event["type"] for event in _iter_sse_events(lines)]
    assert event_types[0] == "codex.rate_limits"
    assert "response.created" not in event_types
    assert "response.completed" in event_types


@pytest.mark.asyncio
async def test_proxy_responses_native_codex_shape_preserves_vendor_events(async_client, monkeypatch):
    email = "backend-native-codex@example.com"
    raw_account_id = "acc_backend_native_codex"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"codex.rate_limits","plan_type":"pro","rate_limits":{"allowed":true}}\n\n'
        yield (
            'data: {"type":"response.completed","sequence_number":1,'
            '"response":{"id":"resp_native_codex","object":"response","status":"completed","output":[]}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
        "stream": True,
    }
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={"accept": "text/event-stream", "user-agent": "codex-cli/1.0"},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event_types = [event["type"] for event in _iter_sse_events(lines)]
    assert event_types[0] == "codex.rate_limits"
    assert "response.created" not in event_types
    assert "response.completed" in event_types


@pytest.mark.asyncio
@pytest.mark.parametrize("provenance", ["preframe-eof", "raw-eof", "core-eof", "raised"])
async def test_proxy_responses_native_codex_transport_terminal(async_client, monkeypatch, provenance):
    email = "backend-native-codex-incomplete@example.com"
    raw_account_id = "acc_backend_native_codex_incomplete"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    created = (
        'data: {"type":"response.created","sequence_number":0,'
        '"response":{"id":"resp_native_codex_incomplete","object":"response","status":"in_progress",'
        '"output":[]}}\n\n'
    )

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        if provenance == "preframe-eof":
            return
        yield created
        if provenance == "raised":
            raise proxy_client_module.ProxyResponseError(
                502,
                {"error": {"code": "stream_incomplete", "message": "Upstream closed stream without completion"}},
                failure_phase="upstream",
            )

    if provenance != "core-eof":
        monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "hello"}]}],
        "stream": True,
        "truncation": "disabled",
    }
    headers = {
        "accept": "text/event-stream",
        "originator": "codex_exec",
        "user-agent": "codex_exec/0.150.1 (Ubuntu 24.4.0; x86_64) dumb",
    }
    if provenance == "core-eof":
        from aiohttp import web

        from app.core.config.settings import get_settings

        hits = 0

        async def upstream(request: web.Request) -> web.StreamResponse:
            nonlocal hits
            hits += 1
            await request.read()
            stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await stream.prepare(request)
            await stream.write(created.encode())
            await stream.write_eof()
            return stream

        origin = web.Application()
        origin.router.add_post("/codex/responses", upstream)
        runner = web.AppRunner(origin)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            dashboard = await proxy_module.get_settings_cache().get()
            monkeypatch.setattr(dashboard, "upstream_stream_transport", "http")
            monkeypatch.setattr(proxy_client_module, "discover_native_egress_client", lambda: None)
            with monkeypatch.context() as origin_env:
                origin_env.setenv("CODEX_LB_UPSTREAM_BASE_URL", f"http://127.0.0.1:{runner.addresses[0][1]}")
                get_settings.cache_clear()
                with pytest.raises(proxy_client_module.ProxyResponseError) as exc_info:
                    await async_client.post("/backend-api/codex/responses", json=payload, headers=headers)
            assert hits == 1
            assert exc_info.value.payload["error"]["code"] == "stream_incomplete"
        finally:
            get_settings.cache_clear()
            await runner.cleanup()
        return

    if provenance in {"raw-eof", "preframe-eof"}:
        with pytest.raises(proxy_client_module.ProxyResponseError) as exc_info:
            await async_client.post("/backend-api/codex/responses", json=payload, headers=headers)
        assert exc_info.value.status_code == 502
        assert exc_info.value.payload["error"]["code"] == "stream_incomplete"
        return

    response = await async_client.post("/backend-api/codex/responses", json=payload, headers=headers)
    assert response.status_code == 200
    assert "_codex_lb_synthetic_transport_failure" not in response.text
    assert "_codex_lb_transport_retry_exhausted" not in response.text
    assert "[DONE]" not in response.text
    events = list(_iter_sse_events(response.text.splitlines()))
    (started,) = [event for event in events if event["type"] == "response.created"]
    (failed,) = [event for event in events if event["type"] == "response.failed"]
    assert started["response"]["id"] == "resp_native_codex_incomplete"
    assert failed["response"]["id"] == started["response"]["id"]
    assert failed["response"]["error"]["code"] == "stream_incomplete"
    assert failed["response"]["error"]["message"] == "Upstream closed stream without completion"


@pytest.mark.asyncio
async def test_v1_responses_routes(async_client):
    payload = {"model": "gpt-5.1", "instructions": "hi", "input": [], "stream": True}
    request_id = "req_v1_stream_123"
    async with async_client.stream(
        "POST",
        "/v1/responses",
        json=payload,
        headers={"x-request-id": request_id},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    created = _extract_first_raw_event(lines)
    assert created["type"] == "response.created"
    assert created["response"]["model"] == payload["model"]
    event = _extract_first_event(lines)
    assert event["type"] == "response.failed"
    assert event["response"]["object"] == "response"
    assert event["response"]["status"] == "failed"
    assert event["response"]["model"] == payload["model"]
    assert event["response"]["id"] == request_id
    assert event["response"]["error"]["code"] == "no_accounts"


@pytest.mark.asyncio
async def test_v1_responses_routes_under_root_path(app_instance):
    payload = {"model": "gpt-5.1", "instructions": "hi", "input": [], "stream": True}
    request_id = "req_v1_root_path_123"
    async with app_instance.router.lifespan_context(app_instance):
        transport = ASGITransport(app=app_instance, root_path="/api")
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            async with client.stream(
                "POST",
                "/v1/responses",
                json=payload,
                headers={"x-request-id": request_id},
            ) as resp:
                assert resp.status_code == 200
                lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.failed"
    assert event["response"]["object"] == "response"
    assert event["response"]["status"] == "failed"
    assert event["response"]["id"] == request_id
    assert event["response"]["error"]["code"] == "no_accounts"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses", "/v1/responses/"])
async def test_public_failure_preserves_model_from_in_progress_envelope(async_client, monkeypatch, route):
    auth_json = _make_auth_json("acc_observed_model", "observed-model@example.com")
    imported = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert imported.status_code == 200
    calls = 0

    async def fake_stream(*args, **kwargs):
        nonlocal calls
        calls += 1
        yield (
            'data: {"type":"response.in_progress","response":{"id":"resp_observed_model",'
            '"object":"response","status":"in_progress","model":"gpt-5.2","output":[]}}\n\n'
        )
        yield (
            'data: {"type":"response.failed","response":{"id":"resp_observed_model","object":"response",'
            '"status":"failed","error":{"code":"server_error","message":"stream failed","type":"server_error"}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    response = await async_client.post(
        route, json={"model": "gpt-5.1", "instructions": "hi", "input": [], "stream": True}
    )
    assert response.status_code == 200
    events = list(_iter_sse_events(response.text.splitlines()))
    (created,) = [event for event in events if event["type"] == "response.created"]
    (failed,) = [event for event in events if event["type"] == "response.failed"]
    assert created["response"]["model"] == failed["response"]["model"] == "gpt-5.2"
    assert failed["response"]["error"]["code"] == "server_error"
    assert not any(event["type"] == "response.completed" for event in events)
    assert calls == 1


@pytest.mark.asyncio
async def test_v1_responses_previous_response_not_found_without_http_bridge_returns_stream_incomplete(
    async_client,
    monkeypatch,
):
    email = "prev-http-fallback@example.com"
    raw_account_id = "acc_prev_http_fallback"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        error_payload = proxy_module.openai_error(
            "previous_response_not_found",
            "Previous response with id 'resp_prev_http_fallback' not found.",
            error_type="invalid_request_error",
        )
        error_payload["error"]["param"] = "previous_response_id"
        raise proxy_module.ProxyResponseError(400, error_payload)
        if False:
            yield ""

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "input": "continue",
            "previous_response_id": "resp_prev_http_fallback",
        },
        headers={"session_id": "sid_prev_http_fallback"},
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "stream_incomplete"
    assert response.json()["error"]["message"] == "Upstream websocket closed before response.completed"


@pytest.mark.asyncio
async def test_v1_responses_missing_previous_response_owner_fails_closed_before_account_switch(
    async_client,
    monkeypatch,
):
    for raw_account_id, email in (
        ("acc_prev_http_missing_owner_1", "prev-http-missing-owner-1@example.com"),
        ("acc_prev_http_missing_owner_2", "prev-http-missing-owner-2@example.com"),
    ):
        auth_json = _make_auth_json(raw_account_id, email)
        files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
        response = await async_client.post("/api/accounts/import", files=files)
        assert response.status_code == 200

    async def fake_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        **kwargs,
    ):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        raise AssertionError("missing previous_response_id owner must fail before upstream stream attempt")
        if False:
            yield ""

    async def fake_resolve_owner(self, *, previous_response_id, api_key, session_id, surface):
        del self, previous_response_id, api_key, session_id, surface
        return None

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", fake_resolve_owner)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "input": "continue",
            "previous_response_id": "resp_prev_http_missing_owner",
        },
        headers={"session_id": "sid_prev_http_missing_owner"},
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
    assert response.json()["error"]["message"] == "Previous response owner account is unavailable; retry later."


@pytest.mark.asyncio
async def test_v1_responses_streaming_missing_previous_response_owner_returns_http_error(
    async_client,
    monkeypatch,
):
    for raw_account_id, email in (
        ("acc_prev_http_stream_missing_owner_1", "prev-http-stream-missing-owner-1@example.com"),
        ("acc_prev_http_stream_missing_owner_2", "prev-http-stream-missing-owner-2@example.com"),
    ):
        auth_json = _make_auth_json(raw_account_id, email)
        files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
        response = await async_client.post("/api/accounts/import", files=files)
        assert response.status_code == 200

    async def fake_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        **kwargs,
    ):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        raise AssertionError("missing previous_response_id owner must fail before upstream stream attempt")
        if False:
            yield ""

    async def fake_resolve_owner(self, *, previous_response_id, api_key, session_id, surface):
        del self, previous_response_id, api_key, session_id, surface
        return None

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", fake_resolve_owner)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "input": "continue",
            "previous_response_id": "resp_prev_http_stream_missing_owner",
            "stream": True,
        },
        headers={"session_id": "sid_prev_http_stream_missing_owner"},
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
    assert response.json()["error"]["message"] == "Previous response owner account is unavailable; retry later."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "turn_state",
    [
        "turn_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "http_turn_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        "",
    ],
    ids=["client-turn-shape", "client-http-turn-shape", "blank-header"],
)
async def test_v1_responses_unresolved_synthetic_turn_state_uses_sole_candidate_but_blank_blocks(
    async_client,
    monkeypatch,
    turn_state: str,
):
    raw_account_id = "acc_prev_http_unresolved_turn"
    email = "prev-http-unresolved-turn@example.com"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    upstream_calls: list[str | None] = []

    async def fake_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        **kwargs,
    ):
        del payload, headers, access_token, base_url, raise_for_status, kwargs
        upstream_calls.append(account_id)
        yield 'data: {"type":"response.completed","response":{"id":"resp_crossed_turn_boundary"}}\n\n'

    previous_owner_lookup = AsyncMock(return_value=None)
    turn_state_owner_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_websocket_previous_response_owner",
        previous_owner_lookup,
    )
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_resolve_compact_turn_state_owner",
        turn_state_owner_lookup,
    )

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "input": "continue",
            "previous_response_id": "resp_prev_http_unresolved_turn",
        },
        headers={"x-codex-turn-state": turn_state},
    )

    previous_owner_lookup.assert_awaited()
    if turn_state:
        assert response.status_code == 200, response.text
        assert response.json()["id"] == "resp_crossed_turn_boundary"
        assert upstream_calls == [raw_account_id]
        turn_state_owner_lookup.assert_awaited_once()
        assert turn_state_owner_lookup.await_args is not None
        assert turn_state_owner_lookup.await_args.kwargs["fail_on_missing"] is False
    else:
        assert response.status_code == 502, response.text
        assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
        assert upstream_calls == []
        turn_state_owner_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_v1_responses_preserves_legacy_raw_owner_conflict(async_client, monkeypatch):
    from app.modules.proxy.sticky_repository import StickySessionsRepository

    raw_owner_id = "acc_prev_http_raw_owner"
    raw_owner_email = "prev-http-raw-owner@example.com"
    previous_owner_id = "acc_prev_http_previous_owner"
    previous_owner_email = "prev-http-previous-owner@example.com"
    for account_id, email in (
        (raw_owner_id, raw_owner_email),
        (previous_owner_id, previous_owner_email),
    ):
        auth_json = _make_auth_json(account_id, email)
        files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
        response = await async_client.post("/api/accounts/import", files=files)
        assert response.status_code == 200
    raw_owner_account_id = generate_unique_account_id(raw_owner_id, raw_owner_email)
    previous_owner_account_id = generate_unique_account_id(previous_owner_id, previous_owner_email)
    raw_session = "stream-legacy-raw-conflict"

    async with SessionLocal() as session:
        await StickySessionsRepository(session).upsert(
            raw_session,
            raw_owner_account_id,
            kind=StickySessionKind.CODEX_SESSION,
        )

    async def fake_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        **kwargs,
    ):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        raise AssertionError("legacy raw continuity conflict must fail before upstream stream attempt")
        if False:
            yield ""

    async def fake_resolve_owner(self, *, previous_response_id, api_key, session_id, surface):
        del self, previous_response_id, api_key, session_id, surface
        return previous_owner_account_id

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_websocket_previous_response_owner", fake_resolve_owner)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.1",
            "input": "continue",
            "previous_response_id": "resp_prev_http_raw_conflict",
            "stream": True,
        },
        headers={"session_id": raw_session},
    ) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.failed"
    assert event["response"]["error"]["code"] == "continuity_owner_conflict"


@pytest.mark.asyncio
async def test_v1_responses_preserves_turn_state_owner_proof(async_client, monkeypatch):
    from app.modules.proxy.sticky_repository import StickySessionsRepository

    owner_id = "acc_prev_http_turn_owner"
    owner_email = "prev-http-turn-owner@example.com"
    other_id = "acc_prev_http_other_owner"
    other_email = "prev-http-other-owner@example.com"
    for account_id, email in (
        (owner_id, owner_email),
        (other_id, other_email),
    ):
        auth_json = _make_auth_json(account_id, email)
        files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
        response = await async_client.post("/api/accounts/import", files=files)
        assert response.status_code == 200
    turn_state = "http_turn_state_owner_proof"
    async with SessionLocal() as session:
        owner_account_id = await session.scalar(select(Account.id).where(Account.email == owner_email))
        assert isinstance(owner_account_id, str)
        await StickySessionsRepository(session).upsert(
            turn_state,
            owner_account_id,
            kind=StickySessionKind.CODEX_SESSION,
        )

    selected_ids: list[str | None] = []

    async def fake_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        **kwargs,
    ):
        del payload, headers, access_token, base_url, raise_for_status, kwargs
        selected_ids.append(account_id)
        yield 'data: {"type":"response.created","response":{"id":"resp_turn_owner"}}\n\n'
        yield 'data: {"type":"response.completed","response":{"id":"resp_turn_owner"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async def fake_turn_state_owner(self, *, turn_state, api_key, fail_on_missing, allow_retired_owner_recovery=False):
        del self, turn_state, api_key, fail_on_missing, allow_retired_owner_recovery
        return owner_account_id

    monkeypatch.setattr(proxy_module.ProxyService, "_resolve_compact_turn_state_owner", fake_turn_state_owner)

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.1",
            "input": "continue",
            "conversation": "conv-turn-owner-proof",
            "stream": True,
        },
        headers={"x-codex-turn-state": turn_state},
    ) as response:
        assert response.status_code == 200
        lines = [line async for line in response.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.created"
    assert selected_ids == [owner_id]


@pytest.mark.asyncio
async def test_v1_responses_previous_response_owner_lookup_failure_without_http_bridge_returns_upstream_unavailable(
    async_client,
    monkeypatch,
):
    email = "prev-http-owner-lookup-failure@example.com"
    raw_account_id = "acc_prev_http_owner_lookup_failure"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fail_owner_lookup(self, *, response_id, api_key_id, session_id=None):
        del self, response_id, api_key_id, session_id
        raise RuntimeError("lookup unavailable")

    async def fail_stream(*args, **kwargs):
        del args, kwargs
        raise AssertionError("owner lookup failure must fail before upstream stream attempt")
        if False:
            yield ""

    monkeypatch.setattr(RequestLogsRepository, "find_latest_owner_record_for_response_id", fail_owner_lookup)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_stream)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "input": "continue",
            "previous_response_id": "resp_prev_owner_lookup_failure",
        },
        headers={"session_id": "sid_prev_owner_lookup_failure"},
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_unavailable"
    assert response.json()["error"]["message"] == "Previous response owner lookup failed; retry later."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delivery_point",
    [
        "created",
        "completed",
        "in_progress",
        "queued_json",
        "in_progress_json",
        "synthetic",
        "oversized",
        "normalized_error",
    ],
)
async def test_http_previous_response_owner_is_ready_before_persistence(
    app_instance, monkeypatch: pytest.MonkeyPatch, delivery_point: str
):
    """Real sockets expose the ID while its originating log cannot exist yet."""
    import uvicorn
    from aiohttp import web

    from app.core.config.settings import get_settings

    dashboard_settings = await proxy_module.get_settings_cache().get()
    dashboard_settings.upstream_stream_transport = "http"
    origin_accounts: list[str | None] = []
    finish_origin = asyncio.Event()
    persist_started = asyncio.Event()
    finish_persistence = asyncio.Event()
    background_json = delivery_point.endswith("_json")
    synthesized_id = delivery_point in {"synthetic", "oversized", "normalized_error"}
    anchor_id = "req_http_owner_unobserved" if synthesized_id else "resp_http_owner_before_persistence"
    original_persist = proxy_module.ProxyService._persist_request_log

    async def delayed_persist(self, **kwargs):
        if kwargs["request_id"] == anchor_id:
            persist_started.set()
            await finish_persistence.wait()
        await original_persist(self, **kwargs)

    async def upstream(request: web.Request) -> web.StreamResponse:
        payload = await request.json()
        origin_accounts.append(request.headers.get("chatgpt-account-id"))
        followup = payload.get("previous_response_id") is not None
        response_id = "resp_http_owner_followup" if followup else anchor_id
        if background_json and not followup:
            assert payload["stream"] is False
            assert payload["background"] is True
            return web.json_response(
                {"id": response_id, "object": "response", "status": delivery_point.removesuffix("_json"), "output": []}
            )
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        if synthesized_id:
            if delivery_point == "oversized":
                await response.write(b"data: " + b"x" * 2048 + b"\n\n")
            elif delivery_point == "normalized_error":
                await response.write(
                    (
                        "data: "
                        + json.dumps(
                            {
                                "type": "error",
                                "error": {
                                    "type": "server_error",
                                    "code": "upstream_error",
                                    "message": "origin failure",
                                },
                            }
                        )
                        + "\n\n"
                    ).encode()
                )
            await response.write_eof()
            return response
        if not followup:
            if delivery_point in {"created", "in_progress"}:
                if delivery_point == "in_progress":
                    await response.write(b'data: {"type":"response.output_text.delta","delta":"hello"}\n\n')
                event = {"type": f"response.{delivery_point}", "response": {"id": response_id, "status": "in_progress"}}
            else:
                # The supported no-created stream exposes its ID in a later terminal event.
                event = {"type": "response.output_text.delta", "delta": "hello"}
            await response.write(("data: " + json.dumps(event) + "\n\n").encode())
            if delivery_point in {"created", "in_progress"}:
                await finish_origin.wait()
        await response.write(
            (
                "data: "
                + json.dumps(
                    {
                        "type": "response.completed",
                        "response": {
                            "id": response_id,
                            "object": "response",
                            "status": "completed",
                            "output": [],
                            "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
                        },
                    }
                )
                + "\n\n"
            ).encode()
        )
        await response.write_eof()
        return response

    origin_app = web.Application()
    origin_app.router.add_post("/codex/responses", upstream)
    runner = web.AppRunner(origin_app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    origin_port = runner.addresses[0][1]
    monkeypatch.setenv("CODEX_LB_UPSTREAM_BASE_URL", f"http://127.0.0.1:{origin_port}")
    monkeypatch.setattr(proxy_client_module, "MAX_SSE_EVENT_BYTES", 1024)
    get_settings.cache_clear()
    monkeypatch.setattr(proxy_module, "get_settings", get_settings)
    monkeypatch.setattr(proxy_module.ProxyService, "_persist_request_log", delayed_persist)
    server = uvicorn.Server(uvicorn.Config(app_instance, host="127.0.0.1", port=0, log_level="warning"))
    serve_task = asyncio.create_task(server.serve())
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if serve_task.done():
                    await serve_task
                await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
            for number in range(2):
                auth = _make_auth_json(f"acc_http_owner_{number}", f"http-owner-{number}@example.com")
                imported = await client.post(
                    "/api/accounts/import", files={"auth_json": ("auth.json", json.dumps(auth), "application/json")}
                )
                assert imported.status_code == 200
            async with client.stream(
                "POST",
                "/backend-api/codex/responses" if background_json else "/v1/responses",
                json={
                    "model": "gpt-5.4",
                    "input": "start",
                    "stream": not background_json,
                    **({"background": True, "instructions": "hi"} if background_json else {}),
                },
                headers={
                    "session_id": "sid_http_owner_before_persistence",
                    "x-request-id": anchor_id if synthesized_id else "req_http_owner_start",
                },
            ) as first:
                try:
                    if synthesized_id:
                        await first.aread()
                        assert first.status_code == 200
                        failure = next(
                            event
                            for event in _iter_sse_events(first.text.splitlines())
                            if event["type"] == "response.failed"
                        )
                        assert failure["response"]["id"] == anchor_id
                        if delivery_point == "oversized":
                            assert failure["response"]["error"]["code"] == "stream_event_too_large"
                        await asyncio.wait_for(persist_started.wait(), 5)
                        attempts = len(origin_accounts)
                        followup = await client.post(
                            "/v1/responses",
                            json={"model": "gpt-5.4", "input": "continue", "previous_response_id": anchor_id},
                            headers={"session_id": "sid_http_owner_before_persistence"},
                        )
                        assert followup.status_code == 502
                        assert followup.json()["error"]["code"] == "previous_response_owner_unavailable"
                        assert len(origin_accounts) == attempts
                        return
                    assert first.status_code == 200
                    if background_json:
                        await first.aread()
                        assert first.json()["id"] == anchor_id
                        assert first.json()["status"] == delivery_point.removesuffix("_json")
                        await asyncio.wait_for(persist_started.wait(), 5)
                    else:
                        lines = first.aiter_lines()
                        async for line in lines:
                            if not line.startswith("data: "):
                                continue
                            event = json.loads(line[6:])
                            if event.get("type") == f"response.{delivery_point}":
                                if event.get("response", {}).get("id") == anchor_id:
                                    break
                        else:
                            pytest.fail("the upstream response ID was never delivered")
                        if delivery_point == "completed":
                            _ = [line async for line in lines]
                            await asyncio.wait_for(persist_started.wait(), 5)
                        else:
                            assert not persist_started.is_set()
                    async with SessionLocal() as session:
                        assert (
                            await session.execute(select(RequestLog).where(RequestLog.request_id == anchor_id))
                        ).scalar_one_or_none() is None
                    second = await client.post(
                        "/v1/responses",
                        json={"model": "gpt-5.4", "input": "continue", "previous_response_id": anchor_id},
                        headers={"session_id": "sid_http_owner_before_persistence"},
                    )
                    assert second.status_code == 200, second.text
                    assert second.json()["id"] == "resp_http_owner_followup"
                    assert len(origin_accounts) == 2
                    assert origin_accounts[0] in {"acc_http_owner_0", "acc_http_owner_1"}
                    assert origin_accounts[0] == origin_accounts[1]
                finally:
                    finish_origin.set()
                    finish_persistence.set()
    finally:
        finish_origin.set()
        finish_persistence.set()
        server.should_exit = True
        await asyncio.wait_for(serve_task, 10)
        await runner.cleanup()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_v1_responses_previous_response_followup_without_http_bridge_recovers_owner_from_request_logs(
    async_client,
    app_instance,
    monkeypatch,
):
    owner_email = "prev-http-owner-anchor@example.com"
    owner_raw_account_id = "acc_prev_http_owner_anchor"
    owner_auth_json = _make_auth_json(owner_raw_account_id, owner_email)
    owner_files = {"auth_json": ("auth.json", json.dumps(owner_auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=owner_files)
    assert response.status_code == 200

    other_email = "prev-http-other-anchor@example.com"
    other_raw_account_id = "acc_prev_http_other_anchor"
    other_auth_json = _make_auth_json(other_raw_account_id, other_email)
    other_files = {"auth_json": ("auth.json", json.dumps(other_auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=other_files)
    assert response.status_code == 200

    async with SessionLocal() as session:
        accounts = {
            account.chatgpt_account_id: account
            for account in (await session.execute(select(Account))).scalars().all()
            if account.chatgpt_account_id in {owner_raw_account_id, other_raw_account_id}
        }

    owner_account = accounts[owner_raw_account_id]
    other_account = accounts[other_raw_account_id]
    selection_preferred_ids: list[str | None] = []

    async def fake_select_account(self, deadline: float, **kwargs):
        del self, deadline
        preferred_account_id = cast(str | None, kwargs.get("preferred_account_id"))
        selection_preferred_ids.append(preferred_account_id)
        if not selection_preferred_ids[:-1]:
            return proxy_module.AccountSelection(account=owner_account, error_message=None, error_code=None)
        if preferred_account_id == owner_account.id:
            return proxy_module.AccountSelection(account=owner_account, error_message=None, error_code=None)
        return proxy_module.AccountSelection(account=other_account, error_message=None, error_code=None)

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del headers, access_token, base_url, raise_for_status, kwargs
        if payload.previous_response_id is None:
            assert account_id == owner_raw_account_id
            yield (
                'data: {"type":"response.completed","response":{"id":"resp_prev_http_anchor",'
                '"object":"response","status":"completed","usage":{"input_tokens":3,"output_tokens":1,"total_tokens":4}}}\n\n'
            )
            return
        if payload.previous_response_id == "resp_prev_http_anchor" and account_id == owner_raw_account_id:
            yield (
                'data: {"type":"response.completed","response":{"id":"resp_prev_http_followup",'
                '"object":"response","status":"completed","usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}}\n\n'
            )
            return
        error_payload = proxy_module.openai_error(
            "previous_response_not_found",
            "Previous response with id 'resp_prev_http_anchor' not found.",
            error_type="invalid_request_error",
        )
        error_payload["error"]["param"] = "previous_response_id"
        raise proxy_module.ProxyResponseError(400, error_payload)
        if False:
            yield ""

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", fake_select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    first_response = await async_client.post(
        "/v1/responses",
        json={"model": "gpt-5.1", "input": "start"},
        headers={"session_id": "sid_prev_http_anchor"},
    )

    assert first_response.status_code == 200
    assert first_response.json()["id"] == "resp_prev_http_anchor"
    async with SessionLocal() as session:
        persisted_log = (
            await session.execute(select(RequestLog).where(RequestLog.request_id == "resp_prev_http_anchor").limit(1))
        ).scalar_one_or_none()
    assert persisted_log is not None
    assert persisted_log.session_id == "sid_prev_http_anchor"

    app_instance.state.proxy_service._websocket_previous_response_account_index.clear()

    second_response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "input": "continue",
            "previous_response_id": "resp_prev_http_anchor",
        },
        headers={"session_id": "sid_prev_http_anchor"},
    )

    assert second_response.status_code == 200
    assert second_response.json()["id"] == "resp_prev_http_followup"
    assert selection_preferred_ids == [None, owner_account.id]


@pytest.mark.parametrize(
    ("request_json", "expected_transport"),
    [
        (
            {
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "hello",
            },
            "http",
        ),
        (
            {
                "model": "gpt-5.1",
                "instructions": "Return exactly OK.",
                "input": "continue",
                "previous_response_id": "resp_prior_turn",
            },
            "auto",
        ),
    ],
    ids=["single-shot-http", "sticky-websocket"],
)
@pytest.mark.asyncio
async def test_v1_responses_default_smart_policy_routes_http_downstream_by_sticky_signal(
    async_client,
    monkeypatch,
    request_json: dict[str, object],
    expected_transport: str,
):
    email = f"stream-http-smart-{expected_transport}@example.com"
    raw_account_id = f"acc_stream_http_smart_{expected_transport}"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    app_settings = Settings(
        http_responses_session_bridge_enabled=False,
        proxy_request_budget_seconds=75.0,
        compact_request_budget_seconds=75.0,
        transcription_request_budget_seconds=120.0,
        stream_idle_timeout_seconds=300.0,
        proxy_response_create_limit=64,
    )
    dashboard_settings = DashboardSettings(
        id=1,
        sticky_threads_enabled=False,
        upstream_stream_transport="auto",
        http_downstream_transport_policy="smart",
        prefer_earlier_reset_accounts=False,
        routing_strategy="usage_weighted",
        openai_cache_affinity_max_age_seconds=300,
        import_without_overwrite=False,
        totp_required_on_login=False,
        api_key_auth_enabled=False,
        http_responses_session_bridge_prompt_cache_idle_ttl_seconds=3600,
        http_responses_session_bridge_gateway_safe_mode=False,
        sticky_reallocation_budget_threshold_pct=95.0,
    )

    class _SettingsCache:
        async def get(self) -> DashboardSettings:
            return dashboard_settings

    captured: dict[str, object] = {}
    metric_calls: list[dict[str, object]] = []

    def _record_metric(**labels: object) -> None:
        metric_calls.append(dict(labels))

    monkeypatch.setattr(streaming_retry_module, "_record_upstream_transport_decision", _record_metric)

    async def fake_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        upstream_stream_transport_override=None,
    ):
        del payload, headers, access_token, account_id, base_url, raise_for_status
        captured["transport"] = upstream_stream_transport_override
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_http_smart","object":"response",'
            '"status":"completed","output":[],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "get_settings", lambda: app_settings)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _SettingsCache())
    monkeypatch.setattr(streaming_retry_module, "_resolve_stream_transport", lambda **_: "websocket")
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    response = await async_client.post("/v1/responses", json=request_json)

    assert response.status_code == 200
    assert response.json()["id"] == "resp_http_smart"
    assert captured["transport"] == expected_transport

    async with SessionLocal() as session:
        result = await session.execute(select(RequestLog).where(RequestLog.request_id == "resp_http_smart"))
        log = result.scalar_one()
    assert log.transport == "http"
    assert log.upstream_transport == expected_transport
    assert metric_calls == [
        {
            "downstream_transport": "http",
            "upstream_transport": expected_transport,
            "policy": "smart",
            "sticky": expected_transport == "auto",
            "status": "success",
        }
    ]


@pytest.mark.asyncio
async def test_v1_responses_upstream_transport_metric_counts_terminal_errors(
    async_client,
    monkeypatch,
):
    email = "stream-http-smart-error@example.com"
    raw_account_id = "acc_stream_http_smart_error"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    app_settings = Settings(
        http_responses_session_bridge_enabled=False,
        proxy_request_budget_seconds=75.0,
        compact_request_budget_seconds=75.0,
        transcription_request_budget_seconds=120.0,
        stream_idle_timeout_seconds=300.0,
        proxy_response_create_limit=64,
    )
    dashboard_settings = DashboardSettings(
        id=1,
        sticky_threads_enabled=False,
        upstream_stream_transport="auto",
        http_downstream_transport_policy="smart",
        prefer_earlier_reset_accounts=False,
        routing_strategy="usage_weighted",
        openai_cache_affinity_max_age_seconds=300,
        import_without_overwrite=False,
        totp_required_on_login=False,
        api_key_auth_enabled=False,
        http_responses_session_bridge_prompt_cache_idle_ttl_seconds=3600,
        http_responses_session_bridge_gateway_safe_mode=False,
        sticky_reallocation_budget_threshold_pct=95.0,
    )

    class _SettingsCache:
        async def get(self) -> DashboardSettings:
            return dashboard_settings

    metric_calls: list[dict[str, object]] = []

    def _record_metric(**labels: object) -> None:
        metric_calls.append(dict(labels))

    async def fake_stream(*_args, **_kwargs):
        if False:
            yield ""
        raise proxy_client_module.ProxyResponseError(
            500,
            {"error": {"code": "server_error", "message": "upstream exploded"}},
        )

    monkeypatch.setattr(proxy_module, "get_settings", lambda: app_settings)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _SettingsCache())
    monkeypatch.setattr(streaming_retry_module, "_resolve_stream_transport", lambda **_: "websocket")
    monkeypatch.setattr(streaming_retry_module, "_record_upstream_transport_decision", _record_metric)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    response = await async_client.post(
        "/v1/responses",
        json={"model": "gpt-5.1", "instructions": "Return exactly OK.", "input": "boom"},
    )

    assert response.status_code == 500
    async with SessionLocal() as session:
        result = await session.execute(
            select(RequestLog)
            .where(RequestLog.model == "gpt-5.1", RequestLog.status == "error")
            .order_by(RequestLog.requested_at.desc())
        )
        log = result.scalars().first()
    assert log is not None
    assert log.upstream_transport == "http"
    assert metric_calls == [
        {
            "downstream_transport": "http",
            "upstream_transport": "http",
            "policy": "smart",
            "sticky": False,
            "status": "error",
        }
    ]


@pytest.mark.asyncio
async def test_v1_responses_without_http_bridge_honors_explicit_websocket_upstream(
    async_client,
    monkeypatch,
):
    email = "stream-http-forced@example.com"
    raw_account_id = "acc_stream_http_forced"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    app_settings = Settings(
        http_responses_session_bridge_enabled=False,
        proxy_request_budget_seconds=75.0,
        compact_request_budget_seconds=75.0,
        transcription_request_budget_seconds=120.0,
        stream_idle_timeout_seconds=300.0,
        proxy_response_create_limit=64,
    )
    dashboard_settings = DashboardSettings(
        id=1,
        sticky_threads_enabled=False,
        upstream_stream_transport="websocket",
        prefer_earlier_reset_accounts=False,
        routing_strategy="usage_weighted",
        openai_cache_affinity_max_age_seconds=300,
        import_without_overwrite=False,
        totp_required_on_login=False,
        api_key_auth_enabled=False,
        http_responses_session_bridge_prompt_cache_idle_ttl_seconds=3600,
        http_responses_session_bridge_gateway_safe_mode=False,
        sticky_reallocation_budget_threshold_pct=95.0,
        http_downstream_transport_policy="smart",
    )

    class _SettingsCache:
        async def get(self) -> DashboardSettings:
            return dashboard_settings

    class _CoreProxySettings:
        upstream_base_url = "https://chatgpt.com/backend-api"
        upstream_connect_timeout_seconds = 8.0
        stream_idle_timeout_seconds = 45.0
        proxy_request_budget_seconds = 75.0
        trace_channels = frozenset()

    async def fail_open_upstream_websocket(**kwargs):
        del kwargs
        raise AssertionError("HTTP /v1/responses must not open upstream websocket")

    captured: dict[str, object] = {}

    async def fake_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        upstream_stream_transport_override=None,
    ):
        del headers, access_token, account_id, base_url, raise_for_status
        captured["transport"] = upstream_stream_transport_override
        captured["payload"] = payload.to_payload()
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_http_forced","object":"response",'
            '"status":"completed","output":[],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "get_settings", lambda: app_settings)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _SettingsCache())
    monkeypatch.setattr(proxy_client_module, "get_settings", lambda: _CoreProxySettings())
    monkeypatch.setattr(proxy_client_module, "_UPSTREAM_RESPONSE_CREATE_WARN_BYTES", 64, raising=False)
    monkeypatch.setattr(proxy_client_module, "_UPSTREAM_RESPONSE_CREATE_MAX_BYTES", 128, raising=False)
    monkeypatch.setattr(proxy_client_module, "_open_upstream_websocket", fail_open_upstream_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": [{"role": "user", "content": [{"type": "input_text", "text": "x" * 256}]}],
        },
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_http_forced"
    assert captured["transport"] == "websocket"
    assert cast(dict[str, object], captured["payload"])["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "x" * 256}]}
    ]


@pytest.mark.asyncio
async def test_v1_responses_without_http_bridge_http_upstream_preserves_historical_inline_artifacts(
    async_client,
    monkeypatch,
):
    email = "stream-http-inline@example.com"
    raw_account_id = "acc_stream_http_inline"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    app_settings = Settings(
        http_responses_session_bridge_enabled=False,
        proxy_request_budget_seconds=75.0,
        compact_request_budget_seconds=75.0,
        transcription_request_budget_seconds=120.0,
        stream_idle_timeout_seconds=300.0,
        proxy_response_create_limit=64,
    )
    dashboard_settings = DashboardSettings(
        id=1,
        sticky_threads_enabled=False,
        # The subject here is "the HTTP upstream does not slim", so the HTTP
        # upstream is pinned explicitly. Before #2363 this test reached it only
        # through the input_image transport pin, which no longer fires for a
        # small inline image.
        upstream_stream_transport="http",
        prefer_earlier_reset_accounts=False,
        routing_strategy="usage_weighted",
        openai_cache_affinity_max_age_seconds=300,
        import_without_overwrite=False,
        totp_required_on_login=False,
        api_key_auth_enabled=False,
        http_responses_session_bridge_prompt_cache_idle_ttl_seconds=3600,
        http_responses_session_bridge_gateway_safe_mode=False,
        sticky_reallocation_budget_threshold_pct=95.0,
    )

    class _SettingsCache:
        async def get(self) -> DashboardSettings:
            return dashboard_settings

    class _CoreProxySettings:
        upstream_base_url = "https://chatgpt.com/backend-api"
        upstream_connect_timeout_seconds = 8.0
        stream_idle_timeout_seconds = 45.0
        proxy_request_budget_seconds = 75.0
        trace_channels = frozenset()

    captured: dict[str, object] = {}

    async def fail_open_upstream_websocket(**kwargs):
        del kwargs
        raise AssertionError("HTTP /v1/responses must not open upstream websocket")

    async def fake_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        upstream_stream_transport_override=None,
    ):
        del headers, access_token, account_id, base_url, raise_for_status
        captured["transport"] = upstream_stream_transport_override
        captured["payload"] = payload.to_payload()
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_http_stream_inline","object":"response",'
            '"status":"completed","output":[],"usage":{"input_tokens":3,"output_tokens":1,"total_tokens":4}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "get_settings", lambda: app_settings)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _SettingsCache())
    monkeypatch.setattr(proxy_client_module, "get_settings", lambda: _CoreProxySettings())
    monkeypatch.setattr(proxy_client_module, "_UPSTREAM_RESPONSE_CREATE_WARN_BYTES", 64, raising=False)
    monkeypatch.setattr(proxy_client_module, "_UPSTREAM_RESPONSE_CREATE_MAX_BYTES", 640, raising=False)
    monkeypatch.setattr(proxy_client_module, "_open_upstream_websocket", fail_open_upstream_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "old turn"}]},
                {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "data:image/png;base64," + ("A" * 1200),
                },
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "input_image",
                            "image_url": "data:image/png;base64," + ("B" * 1200),
                        }
                    ],
                },
                {"role": "user", "content": [{"type": "input_text", "text": "latest turn"}]},
            ],
        },
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_http_stream_inline"
    assert captured["transport"] == "http"
    request_input = cast(dict[str, object], captured["payload"])["input"]
    assert isinstance(request_input, list)
    tool_input = cast(dict[str, object], request_input[1])
    assistant_input = cast(dict[str, object], request_input[2])
    assert tool_input["output"] == "data:image/png;base64," + ("A" * 1200)
    assert assistant_input["content"] == [
        {
            "type": "input_image",
            "image_url": "data:image/png;base64," + ("B" * 1200),
        }
    ]


@pytest.mark.asyncio
async def test_v1_responses_without_http_bridge_websocket_upstream_keeps_small_inline_images(
    async_client,
    monkeypatch,
):
    # Regression for #2363: an operator's explicit websocket pin is precedence
    # item 1, so a request carrying a small inline image must follow it instead
    # of being forced onto upstream HTTP, and its image must survive verbatim.
    email = "stream-ws-inline@example.com"
    raw_account_id = "acc_stream_ws_inline"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    app_settings = Settings(
        http_responses_session_bridge_enabled=False,
        proxy_request_budget_seconds=75.0,
        compact_request_budget_seconds=75.0,
        transcription_request_budget_seconds=120.0,
        stream_idle_timeout_seconds=300.0,
        proxy_response_create_limit=64,
    )
    dashboard_settings = DashboardSettings(
        id=1,
        sticky_threads_enabled=False,
        upstream_stream_transport="websocket",
        prefer_earlier_reset_accounts=False,
        routing_strategy="usage_weighted",
        openai_cache_affinity_max_age_seconds=300,
        import_without_overwrite=False,
        totp_required_on_login=False,
        api_key_auth_enabled=False,
        http_responses_session_bridge_prompt_cache_idle_ttl_seconds=3600,
        http_responses_session_bridge_gateway_safe_mode=False,
        sticky_reallocation_budget_threshold_pct=95.0,
        http_downstream_transport_policy="smart",
    )

    class _SettingsCache:
        async def get(self) -> DashboardSettings:
            return dashboard_settings

    class _CoreProxySettings:
        upstream_base_url = "https://chatgpt.com/backend-api"
        upstream_connect_timeout_seconds = 8.0
        stream_idle_timeout_seconds = 45.0
        proxy_request_budget_seconds = 75.0
        trace_channels = frozenset()

    captured: dict[str, object] = {}

    async def fail_open_upstream_websocket(**kwargs):
        del kwargs
        raise AssertionError("HTTP /v1/responses must not open upstream websocket")

    async def fake_stream(
        payload,
        headers,
        access_token,
        account_id,
        base_url=None,
        raise_for_status=False,
        upstream_stream_transport_override=None,
    ):
        del headers, access_token, account_id, base_url, raise_for_status
        captured["transport"] = upstream_stream_transport_override
        captured["payload"] = payload.to_payload()
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_ws_stream_inline","object":"response",'
            '"status":"completed","output":[],"usage":{"input_tokens":3,"output_tokens":1,"total_tokens":4}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "get_settings", lambda: app_settings)
    monkeypatch.setattr(proxy_module, "get_settings_cache", lambda: _SettingsCache())
    monkeypatch.setattr(proxy_client_module, "get_settings", lambda: _CoreProxySettings())
    monkeypatch.setattr(proxy_client_module, "_open_upstream_websocket", fail_open_upstream_websocket)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    inline_image = "data:image/png;base64," + ("B" * 1200)
    response = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.1",
            "instructions": "Return exactly OK.",
            "input": [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "describe this"},
                        {"type": "input_image", "image_url": inline_image},
                    ],
                }
            ],
        },
    )

    assert response.status_code == 200
    assert response.json()["id"] == "resp_ws_stream_inline"
    assert captured["transport"] == "websocket"
    request_input = cast(dict[str, object], captured["payload"])["input"]
    assert isinstance(request_input, list)
    assert cast(dict[str, object], request_input[0])["content"] == [
        {"type": "input_text", "text": "describe this"},
        {"type": "input_image", "image_url": inline_image},
    ]


@pytest.mark.asyncio
async def test_v1_responses_accepts_messages(async_client):
    payload = {
        "model": "gpt-5.1",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }
    request_id = "req_v1_messages_123"
    async with async_client.stream(
        "POST",
        "/v1/responses",
        json=payload,
        headers={"x-request-id": request_id},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.failed"
    assert event["response"]["object"] == "response"
    assert event["response"]["status"] == "failed"
    assert event["response"]["id"] == request_id
    assert event["response"]["error"]["code"] == "no_accounts"


@pytest.mark.asyncio
async def test_v1_responses_without_instructions(async_client):
    payload = {"model": "gpt-5.1", "input": [{"role": "user", "content": "hi"}], "stream": True}
    request_id = "req_v1_no_instructions_123"
    async with async_client.stream(
        "POST",
        "/v1/responses",
        json=payload,
        headers={"x-request-id": request_id},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.failed"
    assert event["response"]["object"] == "response"
    assert event["response"]["status"] == "failed"
    assert event["response"]["id"] == request_id
    assert event["response"]["error"]["code"] == "no_accounts"


@pytest.mark.asyncio
async def test_v1_responses_non_streaming_failed_returns_error(async_client):
    payload = {"model": "gpt-5.1", "input": "hi"}
    resp = await async_client.post("/v1/responses", json=payload)

    assert resp.status_code == 503
    body = resp.json()
    assert body["error"]["code"] == "no_accounts"


@pytest.mark.asyncio
async def test_proxy_responses_streams_upstream(async_client, monkeypatch):
    email = "streamer@example.com"
    raw_account_id = "acc_live"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    expected_account_id = generate_unique_account_id(raw_account_id, email)
    seen = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        seen["access_token"] = access_token
        seen["account_id"] = account_id
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_1","usage":'
            '{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": [], "stream": True}
    request_id = "req_stream_123"
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={"x-request-id": request_id},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    assert seen["access_token"] == "access-token"
    assert seen["account_id"] == raw_account_id

    async with SessionLocal() as session:
        result = await session.execute(
            select(RequestLog)
            .where(RequestLog.account_id == expected_account_id)
            .order_by(RequestLog.requested_at.desc())
        )
        log = result.scalars().first()
        assert log is not None
        assert log.request_id == "resp_1"
        assert log.archive_request_id == request_id
        assert log.transport == "http"


@pytest.mark.asyncio
async def test_backend_responses_terminal_disconnect_finalizes_settlement_and_success(
    async_client,
    app_instance,
    monkeypatch,
):
    email = "terminal-disconnect@example.com"
    raw_account_id = "acc_terminal_disconnect"
    expected_account_id = generate_unique_account_id(raw_account_id, email)
    auth_json = _make_auth_json(raw_account_id, email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200

    reservation = ApiKeyUsageReservationData(
        reservation_id="resv_terminal_disconnect",
        key_id="key_terminal_disconnect",
        model="gpt-5.1",
    )
    stream_closed = asyncio.Event()
    settle_calls: list[dict[str, object]] = []
    success_account_ids: list[str] = []

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        try:
            yield (
                'data: {"type":"response.completed","response":{"id":"resp_terminal_disconnect",'
                '"object":"response","status":"completed","output":[],"usage":'
                '{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
            )
            await asyncio.Event().wait()
        finally:
            stream_closed.set()

    async def fake_enforce_request_limits(*_args: object, **_kwargs: object):
        return reservation

    async def fake_settle_stream_api_key_usage(self, api_key, api_key_reservation, settlement, request_id, **kwargs):
        del self, api_key
        settle_calls.append(
            {
                "reservation": api_key_reservation,
                "status": settlement.status,
                "request_id": request_id,
                "input_tokens": settlement.input_tokens,
                "output_tokens": settlement.output_tokens,
                "wait_for_settlement": kwargs.get("wait_for_settlement", False),
            }
        )
        return True

    async def fake_record_success(self, account):
        del self
        success_account_ids.append(account.id)

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_api_module, "_enforce_request_limits", fake_enforce_request_limits)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_settle_stream_api_key_usage",
        fake_settle_stream_api_key_usage,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "record_success", fake_record_success)

    request_id = "req_terminal_disconnect"
    request_body = json.dumps(
        {"model": "gpt-5.1", "instructions": "hi", "input": [], "stream": True},
        separators=(",", ":"),
    ).encode("utf-8")
    request_sent = False
    disconnect_allowed = asyncio.Event()
    first_terminal_sent = asyncio.Event()
    response_started: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": request_body, "more_body": False}
        await disconnect_allowed.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.start":
            response_started.append(message)
            return
        body = message.get("body")
        if (
            message["type"] == "http.response.body"
            and isinstance(body, bytes)
            and b'"type":"response.completed"' in body
        ):
            first_terminal_sent.set()
            disconnect_allowed.set()

    await app_instance(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/backend-api/codex/responses",
            "raw_path": b"/backend-api/codex/responses",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"x-request-id", request_id.encode("ascii")),
            ],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        },
        receive,
        send,
    )
    assert response_started and response_started[0]["status"] == 200
    assert first_terminal_sent.is_set() is True

    await asyncio.wait_for(stream_closed.wait(), timeout=1.0)
    await app_instance.state.proxy_service.drain_persistence_tasks(timeout_seconds=5)

    assert settle_calls == [
        {
            "reservation": reservation,
            "status": "success",
            "request_id": request_id,
            "input_tokens": 1,
            "output_tokens": 1,
            "wait_for_settlement": False,
        }
    ]
    assert success_account_ids == [expected_account_id]

    async with SessionLocal() as session:
        result = await session.execute(select(RequestLog).where(RequestLog.request_id == "resp_terminal_disconnect"))
        log = result.scalars().one()
        assert log.archive_request_id == request_id
        assert log.account_id == expected_account_id
        assert log.status == "success"


@pytest.mark.asyncio
async def test_backend_responses_post_refresh_terminal_disconnect_finalizes_settlement(
    async_client,
    app_instance,
    monkeypatch,
):
    email = "post-refresh-terminal-disconnect@example.com"
    raw_account_id = "acc_post_refresh_terminal_disconnect"
    expected_account_id = generate_unique_account_id(raw_account_id, email)
    auth_json = _make_auth_json(raw_account_id, email)
    response = await async_client.post(
        "/api/accounts/import",
        files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")},
    )
    assert response.status_code == 200

    reservation = ApiKeyUsageReservationData(
        reservation_id="resv_post_refresh_terminal_disconnect",
        key_id="key_post_refresh_terminal_disconnect",
        model="gpt-5.1",
    )
    stream_calls: list[int] = []
    stream_closed = asyncio.Event()
    settle_calls: list[dict[str, object]] = []
    success_account_ids: list[str] = []

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **kwargs):
        del payload, headers, access_token, account_id, base_url, raise_for_status, kwargs
        stream_calls.append(len(stream_calls) + 1)
        if len(stream_calls) == 1:
            raise proxy_module.ProxyResponseError(
                401,
                {"error": {"code": "invalid_api_key", "message": "token invalidated"}},
            )
        try:
            yield (
                'data: {"type":"response.completed","response":{"id":"resp_post_refresh_disconnect",'
                '"object":"response","status":"completed","output":[],"usage":'
                '{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
            )
            await asyncio.Event().wait()
        finally:
            stream_closed.set()

    async def fake_ensure_fresh(self, account, **kwargs):
        del self, kwargs
        return account

    async def fake_enforce_request_limits(*_args: object, **_kwargs: object):
        return reservation

    async def fake_settle_stream_api_key_usage(self, api_key, api_key_reservation, settlement, request_id, **kwargs):
        del self, api_key
        settle_calls.append(
            {
                "reservation": api_key_reservation,
                "status": settlement.status,
                "request_id": request_id,
                "input_tokens": settlement.input_tokens,
                "output_tokens": settlement.output_tokens,
                "wait_for_settlement": kwargs.get("wait_for_settlement", False),
            }
        )
        return True

    async def fake_record_success(self, account):
        del self
        success_account_ids.append(account.id)

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fake_ensure_fresh)
    monkeypatch.setattr(proxy_api_module, "_enforce_request_limits", fake_enforce_request_limits)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_settle_stream_api_key_usage",
        fake_settle_stream_api_key_usage,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "record_success", fake_record_success)

    request_id = "req_post_refresh_terminal_disconnect"
    request_body = json.dumps(
        {"model": "gpt-5.1", "instructions": "hi", "input": [], "stream": True},
        separators=(",", ":"),
    ).encode("utf-8")
    request_sent = False
    disconnect_allowed = asyncio.Event()
    first_terminal_sent = asyncio.Event()
    response_started: list[dict[str, object]] = []

    async def receive() -> dict[str, object]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": request_body, "more_body": False}
        await disconnect_allowed.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.start":
            response_started.append(message)
            return
        body = message.get("body")
        if (
            message["type"] == "http.response.body"
            and isinstance(body, bytes)
            and b'"type":"response.completed"' in body
        ):
            first_terminal_sent.set()
            disconnect_allowed.set()

    await app_instance(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/backend-api/codex/responses",
            "raw_path": b"/backend-api/codex/responses",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"x-request-id", request_id.encode("ascii")),
            ],
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        },
        receive,
        send,
    )
    assert response_started and response_started[0]["status"] == 200
    assert stream_calls == [1, 2]
    assert first_terminal_sent.is_set() is True

    await asyncio.wait_for(stream_closed.wait(), timeout=1.0)
    await app_instance.state.proxy_service.drain_persistence_tasks(timeout_seconds=5)

    assert settle_calls == [
        {
            "reservation": reservation,
            "status": "success",
            "request_id": request_id,
            "input_tokens": 1,
            "output_tokens": 1,
            "wait_for_settlement": True,
        }
    ]
    assert success_account_ids == [expected_account_id]

    async with SessionLocal() as session:
        result = await session.execute(
            select(RequestLog).where(RequestLog.request_id == "resp_post_refresh_disconnect")
        )
        log = result.scalars().one()
        assert log.archive_request_id == request_id
        assert log.account_id == expected_account_id
        assert log.status == "success"


@pytest.mark.asyncio
async def test_proxy_responses_forwards_native_codex_headers(async_client, monkeypatch):
    email = "stream-headers@example.com"
    raw_account_id = "acc_stream_headers"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    seen_headers: dict[str, str] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        del payload, access_token, account_id, base_url, raise_for_status
        seen_headers.update(headers)
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.4", "instructions": "hi", "input": [], "stream": True}
    native_headers = {
        "originator": "Codex Desktop",
        "session_id": "sid-native",
        "x-codex-turn-metadata": '{"turn_id":"turn_123","sandbox":"none"}',
        "x-codex-beta-features": "js_repl,multi_agent",
        "x-request-id": "req_native_headers_123",
    }

    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers=native_headers,
    ) as resp:
        assert resp.status_code == 200
        _ = [line async for line in resp.aiter_lines() if line]

    assert seen_headers["originator"] == native_headers["originator"]
    assert seen_headers["session_id"] == native_headers["session_id"]
    assert seen_headers["x-codex-turn-metadata"] == native_headers["x-codex-turn-metadata"]
    assert seen_headers["x-codex-beta-features"] == native_headers["x-codex-beta-features"]
    assert seen_headers["x-request-id"] == native_headers["x-request-id"]


@pytest.mark.asyncio
async def test_v1_responses_stream_preserves_done_text_events(async_client, monkeypatch):
    email = "done-filter@example.com"
    raw_account_id = "acc_done_filter"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"response.output_text.delta","delta":"Hey there! "}\n\n'
        yield 'data: {"type":"response.output_text.delta","delta":"What are we tackling?"}\n\n'
        yield 'data: {"type":"response.output_text.done","text":"Hey there! What are we tackling?"}\n\n'
        yield (
            'data: {"type":"response.content_part.done","part":{"type":"output_text",'
            '"text":"Hey there! What are we tackling?"}}\n\n'
        )
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.2", "input": "hi", "stream": True}
    async with async_client.stream("POST", "/v1/responses", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event_types: list[str] = []
    for line in lines:
        if not line.startswith("data: "):
            continue
        if line.startswith("data: [DONE]"):
            continue
        data = json.loads(line[6:])
        event_type = data.get("type")
        if isinstance(event_type, str):
            event_types.append(event_type)

    assert "response.output_text.delta" in event_types
    assert "response.completed" in event_types
    assert "response.output_text.done" in event_types
    assert "response.content_part.done" in event_types


@pytest.mark.asyncio
async def test_v1_responses_stream_keeps_non_text_content_part_done_events(async_client, monkeypatch):
    email = "done-filter-non-text@example.com"
    raw_account_id = "acc_done_filter_non_text"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"response.output_text.delta","delta":"First line"}\n\n'
        yield (
            'data: {"type":"response.content_part.done","part":{"type":"output_image",'
            '"image_url":"https://example.com/a.png"}}\n\n'
        )
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.2", "input": "hi", "stream": True}
    async with async_client.stream("POST", "/v1/responses", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    content_part_events: list[dict[str, object]] = []
    for line in lines:
        if not line.startswith("data: "):
            continue
        raw_payload = line[6:]
        if raw_payload == "[DONE]":
            continue
        data = json.loads(raw_payload)
        if data.get("type") == "response.content_part.done":
            content_part_events.append(data)

    assert content_part_events
    assert content_part_events[0]["part"] == {"type": "output_image", "image_url": "https://example.com/a.png"}


@pytest.mark.asyncio
async def test_backend_responses_stream_preserves_done_text_events(async_client, monkeypatch):
    email = "done-preserve@example.com"
    raw_account_id = "acc_done_preserve"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"response.output_text.delta","delta":"Hey there! "}\n\n'
        yield 'data: {"type":"response.output_text.delta","delta":"What are we tackling?"}\n\n'
        yield 'data: {"type":"response.output_text.done","text":"Hey there! What are we tackling?"}\n\n'
        yield (
            'data: {"type":"response.content_part.done","part":{"type":"output_text",'
            '"text":"Hey there! What are we tackling?"}}\n\n'
        )
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.2", "instructions": "hi", "input": [], "stream": True}
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event_types: list[str] = []
    for line in lines:
        if not line.startswith("data: "):
            continue
        raw_payload = line[6:]
        if raw_payload == "[DONE]":
            continue
        data = json.loads(raw_payload)
        event_type = data.get("type")
        if isinstance(event_type, str):
            event_types.append(event_type)

    assert "response.output_text.delta" in event_types
    assert "response.output_text.done" in event_types
    assert "response.content_part.done" in event_types
    assert "response.completed" in event_types


@pytest.mark.asyncio
async def test_v1_responses_sanitizes_interleaved_reasoning_fields(async_client, monkeypatch):
    email = "reasoning-sanitize@example.com"
    raw_account_id = "acc_reasoning_sanitize"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    seen_input: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        seen_input["input"] = payload.input
        yield 'data: {"type":"response.completed","response":{"id":"resp_reasoning_sanitize"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.1",
        "input": [
            {
                "role": "user",
                "reasoning_content": "drop",
                "tool_calls": [{"id": "call_1", "type": "function"}],
                "function_call": {"name": "noop", "arguments": "{}"},
                "content": [
                    {"type": "input_text", "text": "hello"},
                    {"type": "reasoning", "reasoning_details": {"tokens": 4}},
                    {"type": "input_text", "text": "world", "reasoning_content": "drop"},
                ],
            }
        ],
        "stream": True,
    }
    async with async_client.stream("POST", "/v1/responses", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    assert seen_input["input"] == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "hello"},
                {"type": "input_text", "text": "world"},
            ],
        }
    ]


@pytest.mark.asyncio
async def test_backend_responses_preserves_non_streaming_json_contract(async_client, monkeypatch):
    email = "stream-force@example.com"
    raw_account_id = "acc_stream_force"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    observed_stream: dict[str, bool | None] = {"value": None}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        observed_stream["value"] = payload.stream
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": [], "stream": False}
    resp = await async_client.post("/backend-api/codex/responses", json=payload)

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.json()["id"] == "resp_1"
    assert observed_stream["value"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "output", "accepted"),
    [
        pytest.param("queued", [], True, id="queued"),
        pytest.param("in_progress", [], True, id="in-progress"),
        pytest.param("queued", ["not-an-object"], False, id="malformed-output"),
    ],
)
async def test_background_json_completion_is_not_truncated(
    async_client,
    monkeypatch,
    status: str,
    output: list[JsonValue],
    accepted: bool,
) -> None:
    email = f"background-json-{status}@example.com"
    raw_account_id = f"acc_background_json_{status}"
    expected_account_id = generate_unique_account_id(raw_account_id, email)
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    imported = await async_client.post("/api/accounts/import", files=files)
    assert imported.status_code == 200

    request_log_calls: list[dict[str, object]] = []
    error_account_ids: list[str] = []
    success_account_ids: list[str] = []

    async def fake_stream(
        payload: ResponsesRequest,
        *_args: object,
        **_kwargs: object,
    ) -> AsyncIterator[str]:
        assert payload.stream is False
        event_payload: dict[str, JsonValue] = {
            "type": f"response.{status}",
            "response": {
                "id": f"resp_background_json_{status}",
                "object": "response",
                "status": status,
                "output": output,
            },
        }
        yield proxy_module.format_sse_event(event_payload)

    async def fake_write_request_log(
        _self: object,
        **kwargs: object,
    ) -> None:
        request_log_calls.append(dict(kwargs))

    async def fake_record_error(_self: object, account: Account) -> None:
        error_account_ids.append(account.id)

    async def fake_record_success(_self: object, account: Account) -> None:
        success_account_ids.append(account.id)

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)
    monkeypatch.setattr(proxy_module.LoadBalancer, "record_error", fake_record_error)
    monkeypatch.setattr(proxy_module.LoadBalancer, "record_success", fake_record_success)

    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [],
            "stream": False,
            "background": True,
        },
    )

    assert response.headers["content-type"].startswith("application/json")
    assert len(request_log_calls) == 1
    if accepted:
        assert response.status_code == 200
        assert response.json()["id"] == f"resp_background_json_{status}"
        assert response.json()["status"] == status
        assert request_log_calls[0]["status"] == "success"
        assert request_log_calls[0]["error_code"] is None
        assert request_log_calls[0]["request_id"] == f"resp_background_json_{status}"
        assert request_log_calls[0]["archive_request_id"] != request_log_calls[0]["request_id"]
        assert error_account_ids == []
        assert success_account_ids == [expected_account_id]
    else:
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_output_item"
        assert request_log_calls[0]["status"] == "error"
        assert request_log_calls[0]["error_code"] == "stream_incomplete"
        assert error_account_ids == [expected_account_id]
        assert success_account_ids == []


@pytest.mark.asyncio
async def test_background_json_ack_usage_is_finalized(async_client, monkeypatch) -> None:
    email = "background-json-usage@example.com"
    raw_account_id = "acc_background_json_usage"
    expected_account_id = generate_unique_account_id(raw_account_id, email)
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    imported = await async_client.post("/api/accounts/import", files=files)
    assert imported.status_code == 200

    reservation = ApiKeyUsageReservationData(
        reservation_id="resv_background_json_usage",
        key_id="key_background_json_usage",
        model="gpt-5.4",
    )
    request_log_calls: list[dict[str, object]] = []
    settle_calls: list[dict[str, object]] = []
    success_account_ids: list[str] = []

    async def fake_stream(
        payload: ResponsesRequest,
        *_args: object,
        **_kwargs: object,
    ) -> AsyncIterator[str]:
        assert payload.stream is False
        yield proxy_module.format_sse_event(
            {
                "type": "response.queued",
                "response": {
                    "id": "resp_background_json_usage",
                    "object": "response",
                    "status": "queued",
                    "output": [],
                    "usage": {
                        "input_tokens": 12,
                        "output_tokens": 3,
                        "total_tokens": 15,
                        "input_tokens_details": {"cached_tokens": 2},
                        "output_tokens_details": {"reasoning_tokens": 1},
                    },
                },
            }
        )

    async def fake_enforce_request_limits(*_args: object, **_kwargs: object) -> ApiKeyUsageReservationData:
        return reservation

    async def fake_write_request_log(
        _self: object,
        **kwargs: object,
    ) -> None:
        request_log_calls.append(dict(kwargs))

    async def fake_settle_stream_api_key_usage(
        _self: object,
        _api_key: object,
        api_key_reservation: ApiKeyUsageReservationData | None,
        settlement: proxy_module._StreamSettlement,
        request_id: str,
        **kwargs: object,
    ) -> bool:
        settle_calls.append(
            {
                "reservation": api_key_reservation,
                "status": settlement.status,
                "request_id": request_id,
                "input_tokens": settlement.input_tokens,
                "output_tokens": settlement.output_tokens,
                "cached_input_tokens": settlement.cached_input_tokens,
                "wait_for_settlement": kwargs.get("wait_for_settlement", False),
            }
        )
        return True

    async def fake_record_success(_self: object, account: Account) -> None:
        success_account_ids.append(account.id)

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_api_module, "_enforce_request_limits", fake_enforce_request_limits)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)
    monkeypatch.setattr(
        proxy_module.ProxyService,
        "_settle_stream_api_key_usage",
        fake_settle_stream_api_key_usage,
    )
    monkeypatch.setattr(proxy_module.LoadBalancer, "record_success", fake_record_success)

    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [],
            "stream": False,
            "background": True,
        },
    )

    assert response.status_code == 200
    assert response.json()["usage"] == {
        "input_tokens": 12,
        "output_tokens": 3,
        "total_tokens": 15,
        "input_tokens_details": {"cached_tokens": 2},
        "output_tokens_details": {"reasoning_tokens": 1},
    }
    assert len(request_log_calls) == 1
    request_log = request_log_calls[0]
    assert request_log["status"] == "success"
    assert request_log["request_id"] == "resp_background_json_usage"
    assert request_log["input_tokens"] == 12
    assert request_log["output_tokens"] == 3
    assert request_log["cached_input_tokens"] == 2
    assert request_log["reasoning_tokens"] == 1
    assert settle_calls == [
        {
            "reservation": reservation,
            "status": "success",
            "request_id": request_log_calls[0]["archive_request_id"],
            "input_tokens": 12,
            "output_tokens": 3,
            "cached_input_tokens": 2,
            "wait_for_settlement": False,
        }
    ]
    assert success_account_ids == [expected_account_id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "response_body"),
    [
        pytest.param(
            "queued",
            {"id": "resp_missing_object", "status": "queued", "output": []},
            id="missing-object",
        ),
        pytest.param(
            "in_progress",
            {"id": "", "object": "response", "status": "in_progress", "output": []},
            id="empty-id",
        ),
    ],
)
async def test_background_json_malformed_ack_returns_contract_error(
    async_client,
    monkeypatch,
    status: str,
    response_body: dict[str, JsonValue],
) -> None:
    email = f"background-json-malformed-{status}@example.com"
    raw_account_id = f"acc_background_json_malformed_{status}"
    expected_account_id = generate_unique_account_id(raw_account_id, email)
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    imported = await async_client.post("/api/accounts/import", files=files)
    assert imported.status_code == 200

    request_log_calls: list[dict[str, object]] = []
    error_account_ids: list[str] = []
    success_account_ids: list[str] = []

    async def fake_stream(
        payload: ResponsesRequest,
        *_args: object,
        **_kwargs: object,
    ) -> AsyncIterator[str]:
        assert payload.stream is False
        yield proxy_module.format_sse_event(
            {
                "type": f"response.{status}",
                "response": response_body,
            }
        )

    async def fake_write_request_log(
        _self: object,
        **kwargs: object,
    ) -> None:
        request_log_calls.append(dict(kwargs))

    async def fake_record_error(_self: object, account: Account) -> None:
        error_account_ids.append(account.id)

    async def fake_record_success(_self: object, account: Account) -> None:
        success_account_ids.append(account.id)

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    monkeypatch.setattr(proxy_module.ProxyService, "_write_request_log", fake_write_request_log)
    monkeypatch.setattr(proxy_module.LoadBalancer, "record_error", fake_record_error)
    monkeypatch.setattr(proxy_module.LoadBalancer, "record_success", fake_record_success)

    response = await async_client.post(
        "/backend-api/codex/responses",
        json={
            "model": "gpt-5.4",
            "instructions": "hi",
            "input": [],
            "stream": False,
            "background": True,
        },
    )

    assert response.headers["content-type"].startswith("application/json")
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "invalid_json"
    assert len(request_log_calls) == 1
    assert request_log_calls[0]["status"] == "error"
    assert request_log_calls[0]["error_code"] == "stream_incomplete"
    assert error_account_ids == [expected_account_id]
    assert success_account_ids == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_type", ["web_search", "web_search_preview"])
async def test_proxy_responses_accepts_builtin_tools(async_client, monkeypatch, tool_type):
    email = "tools@example.com"
    raw_account_id = "acc_tools"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    seen: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        seen["payload"] = payload
        yield 'data: {"type":"response.completed","response":{"id":"resp_tools"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": [],
        "tools": [{"type": tool_type}],
        "stream": True,
    }
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    assert getattr(seen.get("payload"), "tools", None) == [{"type": "web_search"}]


@pytest.mark.asyncio
async def test_v1_responses_streams_event_sequence(async_client, monkeypatch):
    email = "stream-seq@example.com"
    raw_account_id = "acc_stream_seq"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"response.created","response":{"id":"resp_1"}}\n\n'
        yield 'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        yield 'data: {"type":"response.function_call_arguments.delta","delta":"{}"}\n\n'
        yield 'data: {"type":"response.refusal.delta","delta":"no"}\n\n'
        yield 'data: {"type":"response.completed","response":{"id":"resp_1"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": [], "stream": True}
    async with async_client.stream("POST", "/v1/responses", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    assert any("response.output_text.delta" in line for line in lines)
    assert any("response.function_call_arguments.delta" in line for line in lines)
    assert any("response.refusal.delta" in line for line in lines)


@pytest.mark.asyncio
async def test_proxy_responses_stream_large_event_line(async_client, monkeypatch):
    email = "stream-large@example.com"
    raw_account_id = "acc_stream_large"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        delta = "A" * (200 * 1024)
        yield f'data: {{"type":"response.output_text.delta","delta":"{delta}"}}\n\n'
        yield 'data: {"type":"response.completed","response":{"id":"resp_large"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "instructions": "hi", "input": [], "stream": True}
    request_id = "req_stream_large_123"
    async with async_client.stream(
        "POST",
        "/backend-api/codex/responses",
        json=payload,
        headers={"x-request-id": request_id},
    ) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    assert any("response.output_text.delta" in line for line in lines)
    assert any("response.completed" in line for line in lines)
    assert not any("stream_event_too_large" in line for line in lines)


@pytest.mark.asyncio
async def test_v1_responses_non_streaming_returns_response(async_client, monkeypatch):
    email = "responses-nonstream@example.com"
    raw_account_id = "acc_responses_nonstream"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    observed_stream: dict[str, bool | None] = {"value": None}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        observed_stream["value"] = payload.stream
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_1","object":"response",'
            '"status":"completed","output":[],"usage":{"input_tokens":1,"output_tokens":2,"total_tokens":3}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "input": [{"role": "user", "content": "hi"}], "stream": False}
    resp = await async_client.post("/v1/responses", json=payload)

    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == "resp_1"
    assert body["object"] == "response"
    assert body["status"] == "completed"
    assert observed_stream["value"] is True


@pytest.mark.asyncio
async def test_v1_responses_non_streaming_reconstructs_reasoning_output(async_client, monkeypatch):
    email = "responses-reasoning-output@example.com"
    raw_account_id = "acc_responses_reasoning_output"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield (
            'data: {"type":"response.output_item.done","output_index":0,"item":{"id":"rs_1",'
            '"type":"reasoning","summary":[{"type":"summary_text",'
            '"text":"Need more steps\\n\\n<!-- -->"}],'
            '"reasoning_details":{"tokens":4}}}\n\n'
        )
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_reasoning_1","object":"response",'
            '"status":"completed","output":[],"usage":{"input_tokens":1,"output_tokens":2,"total_tokens":3}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "input": [{"role": "user", "content": "hi"}], "stream": False}
    resp = await async_client.post("/v1/responses", json=payload)

    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == "resp_reasoning_1"
    assert body["output"] == [
        {
            "id": "rs_1",
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": "Need more steps"}],
            "reasoning_details": {"tokens": 4},
        }
    ]


@pytest.mark.asyncio
async def test_backend_codex_responses_strips_blank_html_comment_from_reasoning_summary(async_client, monkeypatch):
    email = "responses-reasoning-summary-comment@example.com"
    raw_account_id = "acc_responses_reasoning_summary_comment"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield (
            'data: {"type":"response.output_item.done","output_index":0,"item":{"id":"rs_1",'
            '"type":"reasoning","summary":[{"type":"summary_text",'
            '"text":"**Planning fix**\\n\\n<!-- -->"}]}}\n\n'
        )
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_reasoning_comment_1",'
            '"object":"response","status":"completed","output":[],'
            '"usage":{"input_tokens":1,"output_tokens":2,"total_tokens":3}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "input": [{"role": "user", "content": "hi"}], "stream": True}
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as resp:
        assert resp.status_code == 200
        body = "\n".join([line async for line in resp.aiter_lines() if line])

    assert "<!-- -->" not in body
    assert "**Planning fix**" in body


@pytest.mark.asyncio
async def test_backend_codex_responses_strips_split_blank_comment_from_reasoning_delta(async_client, monkeypatch):
    email = "responses-reasoning-delta-comment@example.com"
    raw_account_id = "acc_responses_reasoning_delta_comment"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield (
            'data: {"type":"response.reasoning_summary_text.delta","item_id":"rs_split",'
            '"output_index":0,"summary_index":0,"delta":"**Planning fix**\\n\\n<!"}\n\n'
        )
        yield ('data: {"type":"codex.rate_limits","plan_type":"pro","rate_limits":{"allowed":true}}\n\n')
        yield (
            'data: {"type":"response.reasoning_summary_text.delta","item_id":"rs_split",'
            '"output_index":0,"summary_index":0,"delta":"-- -->"}\n\n'
        )
        yield (
            'data: {"type":"response.reasoning_summary_text.done","item_id":"rs_split",'
            '"output_index":0,"summary_index":0,"text":"**Planning fix**\\n\\n<!-- -->"}\n\n'
        )
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_reasoning_delta_comment_1",'
            '"object":"response","status":"completed","output":[],"usage":{}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "input": [{"role": "user", "content": "hi"}], "stream": True}
    async with async_client.stream("POST", "/backend-api/codex/responses", json=payload) as resp:
        assert resp.status_code == 200
        body = "\n".join([line async for line in resp.aiter_lines() if line])

    assert "<!-- -->" not in body
    assert "**Planning fix**" in body
    assert "response.reasoning_summary_text.delta" in body


@pytest.mark.asyncio
async def test_v1_responses_non_streaming_preserves_sse_error_payload(async_client, monkeypatch):
    email = "responses-error-event@example.com"
    raw_account_id = "acc_responses_error_event"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield (
            'data: {"type":"error","error":{"message":"No active accounts available",'
            '"type":"server_error","code":"no_accounts"}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "input": "hi", "stream": False}
    resp = await async_client.post("/v1/responses", json=payload)

    assert resp.status_code == 503
    body = resp.json()
    assert body["error"]["code"] == "no_accounts"
    assert body["error"]["type"] == "server_error"
    assert body["error"]["message"] == "No active accounts available"


@pytest.mark.asyncio
async def test_v1_responses_non_streaming_failed_without_status_returns_error(async_client, monkeypatch):
    email = "responses-error-no-status@example.com"
    raw_account_id = "acc_responses_error_no_status"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield (
            'data: {"type":"response.failed","response":{"error":{"message":"No active accounts available",'
            '"type":"server_error","code":"no_accounts"}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {"model": "gpt-5.1", "input": "hi", "stream": False}
    resp = await async_client.post("/v1/responses", json=payload)

    assert resp.status_code == 503
    body = resp.json()
    assert body["error"]["code"] == "no_accounts"
    assert body["error"]["type"] == "server_error"


@pytest.mark.asyncio
async def test_v1_responses_invalid_messages_returns_openai_400(async_client):
    payload = {
        "model": "gpt-5.2",
        "messages": [
            {
                "role": "system",
                "content": [{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}],
            },
            {"role": "user", "content": "hi"},
        ],
    }
    resp = await async_client.post("/v1/responses", json=payload)

    assert resp.status_code == 400
    body = resp.json()
    assert body["error"]["type"] == "invalid_request_error"
    assert body["error"]["code"] == "invalid_request_error"
    assert body["error"]["param"] == "messages"


@pytest.mark.asyncio
async def test_v1_responses_compact_invalid_messages_returns_openai_400(async_client):
    payload = {
        "model": "gpt-5.2",
        "messages": [
            {
                "role": "developer",
                "content": [{"type": "file", "file": {"file_url": "https://example.com/a.pdf"}}],
            },
            {"role": "user", "content": "hi"},
        ],
    }
    resp = await async_client.post("/v1/responses/compact", json=payload)

    assert resp.status_code == 400
    body = resp.json()
    assert body["error"]["type"] == "invalid_request_error"
    assert body["error"]["code"] == "invalid_request_error"
    assert body["error"]["param"] == "messages"


@pytest.mark.asyncio
async def test_v1_responses_rejects_duplicate_top_level_compaction_trigger(async_client, monkeypatch):
    async def fail_stream(*args, **kwargs):
        del args, kwargs
        pytest.fail("malformed top-level compaction_trigger must fail before upstream streaming")

    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_stream)

    resp = await async_client.post(
        "/v1/responses",
        json={
            "model": "gpt-5.2",
            "input": [
                {"role": "user", "content": "hello"},
                {"type": "compaction_trigger"},
                {"type": "compaction_trigger"},
            ],
            "stream": True,
        },
    )

    assert resp.status_code == 400
    body = resp.json()
    assert body["error"]["type"] == "invalid_request_error"
    assert body["error"]["code"] == "invalid_request_error"
    assert body["error"]["param"] == "input"


@pytest.mark.asyncio
async def test_v1_chat_completions_invalid_tool_calls_returns_openai_400(async_client):
    payload = {
        "model": "gpt-5.2",
        "messages": [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "call_1", "type": "function", "function": {"arguments": "{}"}}],
            },
            {"role": "user", "content": "continue"},
        ],
    }
    resp = await async_client.post("/v1/chat/completions", json=payload)

    assert resp.status_code == 400
    body = resp.json()
    assert body["error"]["type"] == "invalid_request_error"
    assert body["error"]["code"] == "invalid_request_error"


@pytest.mark.asyncio
async def test_v1_responses_normalizes_assistant_input_text(async_client, monkeypatch):
    email = "assistant-normalize@example.com"
    raw_account_id = "acc_assistant_normalize"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    seen_input: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        seen_input["input"] = payload.input
        yield 'data: {"type":"response.completed","response":{"id":"resp_assistant_normalize"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.1",
        "input": [
            {"role": "assistant", "content": [{"type": "input_text", "text": "Prior answer"}]},
            {"role": "user", "content": [{"type": "input_text", "text": "Continue"}]},
        ],
        "stream": True,
    }
    async with async_client.stream("POST", "/v1/responses", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    assert seen_input["input"] == [
        {"role": "assistant", "content": [{"type": "output_text", "text": "Prior answer"}]},
        {"role": "user", "content": [{"type": "input_text", "text": "Continue"}]},
    ]


@pytest.mark.asyncio
async def test_v1_responses_normalizes_tool_messages(async_client, monkeypatch):
    email = "tool-normalize@example.com"
    raw_account_id = "acc_tool_normalize"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    seen_input: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        seen_input["input"] = payload.input
        yield 'data: {"type":"response.completed","response":{"id":"resp_tool_normalize"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    payload = {
        "model": "gpt-5.1",
        "messages": [
            {"role": "assistant", "content": "Running tool."},
            {"role": "tool", "tool_call_id": "call_1", "content": '{"ok":true}'},
            {"role": "user", "content": "continue"},
        ],
        "stream": True,
    }
    async with async_client.stream("POST", "/v1/responses", json=payload) as resp:
        assert resp.status_code == 200
        lines = [line async for line in resp.aiter_lines() if line]

    event = _extract_first_event(lines)
    assert event["type"] == "response.completed"
    assert seen_input["input"] == [
        {"role": "assistant", "content": [{"type": "output_text", "text": "Running tool."}]},
        {"type": "function_call_output", "call_id": "call_1", "output": '{"ok":true}'},
        {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("terminal_includes_output", [False, True])
async def test_public_responses_preserves_tool_search_output(
    async_client, monkeypatch, stream: bool, terminal_includes_output: bool
):
    auth_json = _make_auth_json("acc_tool_search_output", "tool-search@example.com")
    response = await async_client.post(
        "/api/accounts/import", files={"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    )
    assert response.status_code == 200
    loaded_tool = {
        "type": "function",
        "name": "calculate_total",
        "defer_loading": True,
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {"a": {"type": "integer"}},
            "required": ["a"],
            "additionalProperties": False,
        },
    }
    items = [
        {
            "type": "tool_search_call",
            "id": "tsc_search",
            "call_id": "call_search",
            "execution": "server",
            "status": "completed",
            "arguments": {"query": "calculate total"},
        },
        {
            "type": "tool_search_output",
            "id": "tso_loaded",
            "call_id": "call_search",
            "execution": "server",
            "status": "completed",
            "tools": [loaded_tool],
        },
        {
            "type": "function_call",
            "id": "fc_loaded",
            "call_id": "call_function",
            "name": "calculate_total",
            "arguments": '{"a":23}',
            "status": "completed",
        },
    ]
    # This recognized item must not make arbitrary unknown output types pass through.
    unknown_item = {"type": "unknown_result", "id": "unknown_item", "payload": {"value": "opaque"}}
    upstream_items = [*items, unknown_item]

    async def fake_stream(payload, headers, access_token, account_id, **kwargs):
        del payload, headers, access_token, account_id, kwargs
        yield (
            "data: "
            + json.dumps(
                {
                    "type": "response.created",
                    "response": {"id": "resp_search", "object": "response", "status": "in_progress", "output": []},
                }
            )
            + "\n\n"
        )
        for index, item in enumerate(upstream_items):
            for event_type in ("response.output_item.added", "response.output_item.done"):
                yield "data: " + json.dumps({"type": event_type, "output_index": index, "item": item}) + "\n\n"
        yield (
            "data: "
            + json.dumps(
                {
                    "type": "response.completed",
                    "response": {
                        "id": "resp_search",
                        "object": "response",
                        "status": "completed",
                        "output": upstream_items if terminal_includes_output else [],
                        "usage": {"input_tokens": 3, "output_tokens": 5},
                    },
                }
            )
            + "\n\n"
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    response = await async_client.post(
        "/v1/responses", json={"model": "gpt-5.4", "instructions": "", "input": "Discover the tool.", "stream": stream}
    )
    assert response.status_code == 200
    if stream:
        events = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: ") and line != "data: [DONE]"
        ]
        for event_type in ("response.output_item.added", "response.output_item.done"):
            assert [event["item"] for event in events if event.get("type") == event_type] == items
        completed = next(event["response"] for event in events if event.get("type") == "response.completed")
    else:
        assert response.headers["content-type"].startswith("application/json")
        completed = response.json()
    assert completed["output"] == items


@pytest.mark.asyncio
async def test_v1_responses_stream_is_delivery_traced(async_client, monkeypatch, caplog):
    """The real ``/v1/responses`` stream goes through ``DeliveryTracedStreamingResponse`` and logs one line."""
    email = "delivery-trace@example.com"
    raw_account_id = "acc_delivery_trace"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"response.created","response":{"id":"resp_trace","status":"in_progress","output":[]}}\n\n'
        yield 'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_trace","usage":'
            '{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    traced: list[DeliveryTracedStreamingResponse] = []

    class _Recording(DeliveryTracedStreamingResponse):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            traced.append(self)

    monkeypatch.setattr(proxy_api_module, "DeliveryTracedStreamingResponse", _Recording)

    with caplog.at_level(logging.DEBUG, logger=downstream_delivery_module.__name__):
        async with async_client.stream(
            "POST",
            "/v1/responses",
            json={"model": "gpt-5.1", "input": "hi", "stream": True},
            headers={"x-request-id": "req_delivery_trace"},
        ) as resp:
            assert resp.status_code == 200
            lines = [line async for line in resp.aiter_lines() if line]

    assert "event: response.completed" in lines
    assert [item.outcome for item in traced] == [OUTCOME_TERMINAL_WRITTEN]
    messages = [record.getMessage() for record in caplog.records if record.name == downstream_delivery_module.__name__]
    assert len(messages) == 1
    assert messages[0].startswith(
        "responses_stream_terminal_delivery request_id=req_delivery_trace surface=responses "
        "outcome=terminal_written terminal=response.completed chunks="
    )


@pytest.mark.asyncio
async def test_v1_responses_disconnect_stamp_reaches_traced_response_through_real_middleware_stack(
    app_instance, async_client, monkeypatch, caplog
):
    """The server-created ``scope["state"]`` dict reaches the traced response by identity.

    Drives the real ASGI app (full ``app.main`` middleware stack) with a hand-built
    scope and stamps the disconnect into the *outer* ``state`` dict right after
    the first SSE chunk was handed over, the way the protocol does in
    ``connection_lost``. If any middleware replaced ``state`` with a copy the
    stamp would be invisible and the outcome would degrade to ``terminal_written``.
    """
    email = "delivery-trace-stamp@example.com"
    raw_account_id = "acc_delivery_trace_stamp"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        yield 'data: {"type":"response.created","response":{"id":"resp_stamp","status":"in_progress","output":[]}}\n\n'
        yield 'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_stamp","usage":'
            '{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)
    traced: list[DeliveryTracedStreamingResponse] = []

    class _Recording(DeliveryTracedStreamingResponse):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            traced.append(self)

    monkeypatch.setattr(proxy_api_module, "DeliveryTracedStreamingResponse", _Recording)

    body = json.dumps({"model": "gpt-5.1", "input": "hi", "stream": True}).encode("utf-8")
    outer_state: dict[str, object] = {}
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/responses",
        "raw_path": b"/v1/responses",
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"x-request-id", b"req_delivery_trace_stamp"),
        ],
        "client": ("127.0.0.1", 40000),
        "server": ("testserver", 80),
        "state": outer_state,
    }
    request_messages: Iterator[dict[str, object]] = iter([{"type": "http.request", "body": body, "more_body": False}])
    sent: list[dict[str, object]] = []
    body_chunks = 0

    async def receive() -> dict[str, object]:
        try:
            return next(request_messages)
        except StopIteration:
            await asyncio.Event().wait()  # the peer never sends http.disconnect on its own
            return {"type": "http.disconnect"}

    async def send(message: dict[str, object]) -> None:
        nonlocal body_chunks
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            body_chunks += 1
            if body_chunks == 1:
                # The peer went away right after the first frame; the protocol
                # stamps the dict *it* created, not whatever the app sees.
                outer_state[HTTP_DISCONNECTED_STATE] = "eof"

    with caplog.at_level(logging.DEBUG, logger=downstream_delivery_module.__name__):
        await app_instance(scope, receive, send)

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 200
    forwarded = b"".join(cast(bytes, m["body"]) for m in sent if m["type"] == "http.response.body")
    assert b"event: response.completed" in forwarded  # bytes are still forwarded, nothing is synthesized
    assert [item.outcome for item in traced] == [OUTCOME_TERMINAL_AFTER_DISCONNECT]
    records = [record for record in caplog.records if record.name == downstream_delivery_module.__name__]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert (
        "request_id=req_delivery_trace_stamp surface=responses outcome=terminal_after_disconnect "
        "terminal=response.completed"
    ) in records[0].getMessage()


@pytest.mark.asyncio
async def test_v1_responses_logs_configuration_update_effort(async_client, monkeypatch):
    email = "configuration-update-effort@example.com"
    raw_account_id = "acc_configuration_update_effort"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    seen: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        seen["input"] = payload.input
        seen["effort"] = payload.reasoning.effort if payload.reasoning else None
        yield 'data: {"type":"response.completed","response":{"id":"resp_config_update"}}\n\n'

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    request_input = [
        {"role": "user", "content": [{"type": "input_text", "text": "start"}]},
        {"type": "configuration_update", "reasoning": {"effort": "high"}},
        {"role": "user", "content": [{"type": "input_text", "text": "continue"}]},
    ]
    payload = {
        "model": "gpt-5.1",
        "instructions": "hi",
        "input": request_input,
        "reasoning": {"effort": "low"},
        "stream": True,
    }
    async with async_client.stream("POST", "/v1/responses", json=payload) as resp:
        assert resp.status_code == 200
        _ = [line async for line in resp.aiter_lines() if line]

    # The update item is forwarded verbatim and the request-level field keeps
    # the value the client sent at conversation start.
    assert seen["input"] == request_input
    assert seen["effort"] == "low"

    async with SessionLocal() as session:
        result = await session.execute(select(RequestLog).order_by(RequestLog.requested_at.desc()))
        latest_log = result.scalars().first()
    assert latest_log is not None
    assert latest_log.reasoning_effort == "high"


@pytest.mark.asyncio
async def test_responses_unrestricted_persistent_configuration_update_forwards_disabled_on_wire(
    async_client, monkeypatch
):
    email = "persistent-config-update@example.com"
    raw_account_id = "acc_persistent_config_update"
    auth_json = _make_auth_json(raw_account_id, email)
    files = {"auth_json": ("auth.json", json.dumps(auth_json), "application/json")}
    response = await async_client.post("/api/accounts/import", files=files)
    assert response.status_code == 200

    seen_payload: dict[str, object] = {}

    async def fake_stream(payload, headers, access_token, account_id, base_url=None, raise_for_status=False, **_kw):
        seen_payload["input"] = payload.input
        seen_payload["to_payload"] = payload.to_payload()
        seen_payload["client_update_effort"] = payload._codex_lb_configuration_update_effort
        yield (
            'data: {"type":"response.completed","response":'
            '{"id":"resp_persistent_cfg_update","usage":{"input_tokens":2,"output_tokens":1}}}\n\n'
        )

    monkeypatch.setattr(proxy_module, "core_stream_responses", fake_stream)

    async with async_client.stream(
        "POST",
        "/v1/responses",
        json={
            "model": "gpt-5.6-sol",
            "instructions": "hi",
            "reasoning": {"effort": "persistent"},
            "input": [
                {"role": "user", "content": [{"type": "input_text", "text": "start"}]},
                {"type": "configuration_update", "reasoning": {"effort": "disabled"}},
                {"type": "configuration_update", "reasoning": {"effort": "persistent"}},
            ],
            "stream": True,
        },
    ) as resp:
        assert resp.status_code == 200
        _ = [line async for line in resp.aiter_lines() if line]

    wire_payload = cast("dict[str, object]", seen_payload["to_payload"])
    assert wire_payload["reasoning"] == {"effort": "disabled"}
    assert wire_payload["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "start"}]},
        {"type": "configuration_update", "reasoning": {"effort": "disabled"}},
        {"type": "configuration_update", "reasoning": {"effort": "disabled"}},
    ]
    assert seen_payload["input"] == wire_payload["input"]
    assert seen_payload["client_update_effort"] == "persistent"

    async with SessionLocal() as session:
        result = await session.execute(select(RequestLog).order_by(RequestLog.requested_at.desc()))
        latest_log = result.scalars().first()
    assert latest_log is not None
    assert latest_log.reasoning_effort == "disabled"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("code", ["usage_limit_reached", "no_accounts"])
async def test_selector_refusal_proves_no_upstream_attempt(async_client, monkeypatch, path, stream, code):
    async def select_none(*args, **kwargs):
        return proxy_module.AccountSelection(account=None, error_message="No eligible account", error_code=code)

    async def never_dispatch(*args, **kwargs):
        raise AssertionError("initial selector refusal dispatched upstream")
        yield ""

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", select_none)
    monkeypatch.setattr(proxy_module.ProxyService, "_stream_once", never_dispatch)
    response = await async_client.post(path, json={"model": "gpt-5.4", "input": [], "stream": stream})
    assert response.status_code == (429 if code == "usage_limit_reached" else 200 if stream else 503)
    assert response.headers.get("X-Codex-LB-No-Upstream-Attempt") == "1"
    if response.status_code == 200:
        event = _extract_first_event([line for line in response.text.splitlines() if line])
        assert event["response"]["error"]["code"] == code
    else:
        assert response.json()["error"]["code"] == code


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.usage_refresh_request_path
@pytest.mark.parametrize("suppressed", [False, True])
async def test_selector_refusal_after_requesting_quota(async_client, monkeypatch, path, stream, suppressed):
    from app.modules.usage import updater

    account_id = "selector-quota"
    fetches = []

    async def refresh(account_id, **kwargs):
        fetches.append(account_id)

    monkeypatch.setattr(updater, "_run_requested_refresh", refresh)
    monkeypatch.setattr(updater, "_is_usage_refresh_in_cooldown", lambda account: suppressed)
    monkeypatch.setattr(updater, "_usage_request_refresh_deadlines", {})

    async def select_none(*args, **kwargs):
        pending = updater.UsageUpdater.request_refresh(account_id)
        if pending is not None:
            await asyncio.create_task(pending)
        return proxy_module.AccountSelection(
            account=None, error_message="No eligible account", error_code="no_accounts"
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", select_none)
    response = await async_client.post(path, json={"model": "gpt-5.4", "input": [], "stream": stream})
    assert response.status_code == (200 if stream else 503)
    assert fetches == ([] if suppressed else [account_id])
    assert response.headers.get("X-Codex-LB-No-Upstream-Attempt") == ("1" if suppressed else None)


async def _marker_account(async_client):
    account_id = "selector_marker_account"
    auth = _make_auth_json(account_id, "selector-marker@example.com")
    response = await async_client.post(
        "/api/accounts/import", files={"auth_json": ("auth.json", json.dumps(auth), "application/json")}
    )
    assert response.status_code == 200
    async with SessionLocal() as session:
        account = await session.get(Account, generate_unique_account_id(account_id, "selector-marker@example.com"))
        assert account is not None
        return account


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("code", ["usage_limit_reached", "no_accounts"])
async def test_later_selector_refusal_does_not_prove_no_upstream(async_client, monkeypatch, path, stream, code):
    from app.core.errors import openai_error

    account = await _marker_account(async_client)
    selections = 0
    attempts = 0

    async def select_then_refuse(*args, **kwargs):
        nonlocal selections
        selections += 1
        if selections == 1:
            return proxy_module.AccountSelection(account=account, error_message=None, error_code=None)
        return proxy_module.AccountSelection(account=None, error_message="No eligible replacement", error_code=code)

    async def reject_upstream(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise proxy_client_module.ProxyResponseError(429, openai_error("usage_limit_reached", "Upstream quota"))
        yield ""

    async def fresh(self, account, **kwargs):
        return account

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", select_then_refuse)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh", fresh)
    monkeypatch.setattr(proxy_module, "core_stream_responses", reject_upstream)
    response = await async_client.post(path, json={"model": "gpt-5.4", "input": [], "stream": stream})
    assert attempts == 1
    assert selections >= 2
    assert "X-Codex-LB-No-Upstream-Attempt" not in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("kind", ["quota", "timeout", "spoofed_no_accounts"])
async def test_upstream_failure_cannot_supply_selector_proof(async_client, monkeypatch, path, stream, kind):
    from app.core.errors import openai_error

    await _marker_account(async_client)
    attempts = 0

    async def fail_upstream(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if kind == "spoofed_no_accounts":
            # A provider-supplied error frame is ordinary wire text, never local typed provenance.
            yield (
                'data: {"type":"response.failed","response":{"error":{"type":"server_error",'
                '"code":"no_accounts","message":"No accounts","no_upstream_attempt":true}}}\n\n'
            )
            return
        code = "usage_limit_reached" if kind == "quota" else "upstream_request_timeout"
        raise proxy_client_module.ProxyResponseError(
            429 if kind == "quota" else 504, openai_error(code, "Upstream failure")
        )
        yield ""

    async def fresh(self, account, **kwargs):
        return account

    monkeypatch.setattr(proxy_module, "_STREAM_MAX_ACCOUNT_ATTEMPTS", 1)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh", fresh)
    monkeypatch.setattr(proxy_module, "core_stream_responses", fail_upstream)
    response = await async_client.post(
        path,
        json={"model": "gpt-5.4", "input": [], "stream": stream},
        headers={"X-Codex-LB-No-Upstream-Attempt": "1"},
    )
    assert attempts >= 1
    assert "X-Codex-LB-No-Upstream-Attempt" not in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
async def test_active_bridge_does_not_publish_raw_selector_proof(async_client, monkeypatch, stream):
    from app.core.errors import openai_error
    from app.modules.proxy.selection_errors import UnattemptedSelectorError, UnattemptedSelectorEvent

    async def active_bridge(*args, **kwargs):
        return True

    async def bridge_fallback(*args, **kwargs):
        if stream:
            yield UnattemptedSelectorEvent(
                'data: {"type":"response.failed","response":{"error":{"type":"server_error",'
                '"code":"no_accounts","message":"Nested raw refusal"}}}\n\n'
            )
        else:
            raise UnattemptedSelectorError(503, openai_error("no_accounts", "Nested raw refusal"))

    monkeypatch.setattr(proxy_api_module, "_http_bridge_active_for_request", active_bridge)
    monkeypatch.setattr(proxy_module.ProxyService, "stream_http_responses", bridge_fallback)
    response = await async_client.post("/v1/responses", json={"model": "gpt-5.4", "input": [], "stream": stream})
    assert "X-Codex-LB-No-Upstream-Attempt" not in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize("stream", [True, False])
async def test_refresh_then_selector_refusal_does_not_prove_no_upstream(async_client, monkeypatch, path, stream):
    from app.core.auth.refresh import RefreshError

    account = await _marker_account(async_client)
    selections = 0
    refresh_attempts = 0

    async def select_then_refuse(*args, **kwargs):
        nonlocal selections
        selections += 1
        if selections == 1:
            return proxy_module.AccountSelection(account=account, error_message=None, error_code=None)
        return proxy_module.AccountSelection(
            account=None, error_message="No eligible replacement", error_code="usage_limit_reached"
        )

    async def refresh_conflict(*args, **kwargs):
        nonlocal refresh_attempts
        refresh_attempts += 1
        # A rotating-token exchange can have succeeded before persistence loses a race.
        raise RefreshError("token_persist_conflict", "Synthetic post-exchange conflict", False)

    async def never_dispatch(*args, **kwargs):
        raise AssertionError("refresh failure must not dispatch a Responses generation")
        yield ""

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", select_then_refuse)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh", refresh_conflict)
    monkeypatch.setattr(proxy_module.ProxyService, "_stream_once", never_dispatch)
    response = await async_client.post(path, json={"model": "gpt-5.4", "input": [], "stream": stream})
    assert response.status_code == 429
    assert refresh_attempts == 1
    assert selections == 2
    assert "X-Codex-LB-No-Upstream-Attempt" not in response.headers
