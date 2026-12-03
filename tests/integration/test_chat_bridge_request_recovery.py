"""Same-request Chat recovery through the real HTTP bridge and account selector."""

import asyncio
import json
import time
from contextlib import suppress
from dataclasses import replace

import pytest
from sqlalchemy import select, update

from app.core.openai import model_registry
from app.db.models import Account, AccountStatus, ApiKeyUsageReservation
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.proxy import api as proxy_api
from app.modules.proxy import service as proxy_module
from app.modules.usage.repository import UsageRepository
from tests.integration.test_chat_lite_bridge import (
    _DISPATCH_HEADER,
    _MODEL,
    _assert_frame,
    _chat_sse_objects,
    _install_bridge,
    _local_dial_failure,
    _post_chat,
)
from tests.integration.test_http_responses_bridge import (
    _cleanup_http_bridge_sessions,  # noqa: F401
    _FakeBridgeUpstreamWebSocket,
    _FakeUpstreamMessage,
    _import_account,
    _PrecreatedCloseUpstreamWebSocket,
    _PromotionUpstreamWebSocket,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class _QuotaRejected(_FakeBridgeUpstreamWebSocket):
    code = "usage_limit_reached"
    message = "The usage limit has been reached"

    async def send_text(self, text: str) -> None:
        self.sent_text.append(text)
        await self._messages.put(
            _FakeUpstreamMessage(
                "text",
                text=json.dumps(
                    {
                        "type": "error",
                        "status": 429,
                        "error": {
                            "type": self.code,
                            "code": self.code,
                            "message": self.message,
                            "resets_in_seconds": 3600,
                        },
                    }
                ),
            )
        )


class _ToolCompletionThenQuota(_QuotaRejected):
    async def send_text(self, text: str) -> None:
        if self.sent_text:
            await super().send_text(text)
            return
        await _FakeBridgeUpstreamWebSocket.send_text(self, text)
        created = self._messages.get_nowait()
        completed_text = self._messages.get_nowait().text
        assert completed_text is not None
        completed = json.loads(completed_text)
        tool_call = {
            "type": "function_call",
            "id": "fc_fixture",
            "call_id": "call_fixture",
            "name": "lookup_fixture",
            "arguments": "{}",
            "status": "completed",
        }
        completed["response"]["output"] = [tool_call]
        self._messages.put_nowait(created)
        for event in (
            {"type": "response.output_item.added", "output_index": 0, "item": tool_call},
            {"type": "response.output_item.done", "output_index": 0, "item": tool_call},
            completed,
        ):
            self._messages.put_nowait(_FakeUpstreamMessage("text", text=json.dumps(event)))


async def _install_pool(async_client, monkeypatch, size, rejected, *, first_socket=None):
    await _install_bridge(async_client, monkeypatch, [])
    account_ids = list(model_registry.get_model_registry().account_ids_for_model(_MODEL) or ())
    assert len(account_ids) == 1
    for index in range(1, size):
        account_ids.append(await _import_account(async_client, f"quota-{index}", f"quota-{index}@example.com"))
    registry = model_registry.ModelRegistry()
    base = next(iter(registry.get_models_for_metadata().values()))
    capable = replace(base, slug=_MODEL, raw={"use_responses_lite": True})
    await registry.update(
        {"plus": [capable]},
        per_account_results={account_id: ("plus", [capable]) for account_id in account_ids},
        active_account_plans=dict.fromkeys(account_ids, "plus"),
    )
    monkeypatch.setattr(model_registry, "_model_registry", registry)
    attempts = []

    async def connect(headers, access_token, account_id_header, **kwargs):
        assert account_id_header in {"acc_chat_lite_bridge", *(f"quota-{i}" for i in range(1, size))}
        index = len(attempts)
        socket = _QuotaRejected() if index < rejected else _PromotionUpstreamWebSocket()
        if index == 0 and first_socket is not None:
            socket = first_socket
        attempts.append((account_id_header, socket))
        return socket

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    return attempts


@pytest.mark.parametrize("outcome", ["alternative", "exhausted", "unsafe"])
@pytest.mark.parametrize("preference", [None, "preserve-serial"])
async def test_chat_quota_continuity(async_client, app_instance, monkeypatch, outcome, preference):
    owner = _ToolCompletionThenQuota("resp_tool_owner")
    attempts = await _install_pool(async_client, monkeypatch, 2, 2 if outcome == "exhausted" else 1, first_socket=owner)

    key_id, headers = await _chat_key(async_client)
    initial = await _post_chat(async_client, preference, stream=True, headers=headers)
    assert initial.status_code == 200, initial.text
    assert "call_fixture" in initial.text
    assert "data: [DONE]" in initial.text
    assert await _reservation_statuses(key_id) == ["finalized"]

    service = get_proxy_service_for_app(app_instance)
    handle_stream_error = service._handle_stream_error
    health_writes = []
    health_written = asyncio.Event()

    async def observe_health(account, error, code):
        health_writes.append((account.id, code, sorted(await _reservation_statuses(key_id))))
        await handle_stream_error(account, error, code)
        health_written.set()

    monkeypatch.setattr(service, "_handle_stream_error", observe_health)
    response = await _post_chat(
        async_client, preference, stream=True, headers=headers, continuation=outcome != "unsafe"
    )

    assert len(owner.sent_text) == 2
    if outcome == "alternative":
        assert response.status_code == 200, response.text
        assert not any("error" in event for event in _chat_sse_objects(response))
        assert "data: [DONE]" in response.text
        assert len(attempts) == 2 and attempts[0][0] != attempts[1][0]
        (replay,) = attempts[1][1].sent_text
        frame = json.loads(replay)
        assert "previous_response_id" not in frame
        assert [item["type"] for item in frame["input"] if item.get("call_id") == "call_fixture"] == [
            "function_call",
            "function_call_output",
        ]
        assert frame["input"][-1]["content"][0]["text"] == "Continue."
        await asyncio.wait_for(health_written.wait(), timeout=3.0)
        assert len(health_writes) == 1 and health_writes[0][1:] == (
            "usage_limit_reached",
            ["finalized", "finalized"],
        )
    elif outcome == "exhausted":
        assert response.status_code == 429, response.text
        error = response.json()["error"]
        assert error["code"] == "usage_limit_reached"
        assert "pool" in error["message"].lower()
        assert error.get("resets_at") or response.headers.get("retry-after")
        assert len(attempts) == 2 and attempts[0][0] != attempts[1][0]
        assert len(attempts[1][1].sent_text) == 1
    else:
        assert response.status_code == 429, response.text
        assert response.json()["error"]["code"] == "account_quota_continuity_blocked"
        assert len(attempts) == 1


@pytest.mark.parametrize("eligible", ["exhausted", "unknown"])
@pytest.mark.parametrize("committed", [False, True], ids=["startup", "committed"])
async def test_unsafe_quota_continuation_checks_pool_without_dispatch(async_client, monkeypatch, eligible, committed):
    response_started = asyncio.Event()

    class Owner(_ToolCompletionThenQuota):
        async def send_text(self, text: str) -> None:
            if committed and self.sent_text:
                await asyncio.wait_for(response_started.wait(), timeout=5)
            await super().send_text(text)

    owner = Owner("resp_tool_owner")
    attempts = await _install_pool(async_client, monkeypatch, 2, 1, first_socket=owner)
    _, headers = await _chat_key(async_client)
    initial = await _post_chat(async_client, "preserve-serial", stream=True, headers=headers)
    assert initial.status_code == 200 and "call_fixture" in initial.text
    if committed:
        monkeypatch.setattr(proxy_api, "_CHAT_COMPLETIONS_STARTUP_ERROR_PROBE_SECONDS", 0.001)
        transport = async_client._transport
        app = transport.app

        async def observe_start(scope, receive, send):
            async def capture(event):
                await send(event)
                if event["type"] == "http.response.start" and scope["path"] == "/v1/chat/completions":
                    response_started.set()

            await app(scope, receive, capture)

        monkeypatch.setattr(transport, "app", observe_start)
    reset = int(time.time()) + 1800
    async with SessionLocal() as session:
        spare = await session.scalar(select(Account.id).where(Account.email == "quota-1@example.com"))
        assert spare is not None
        await session.execute(update(Account).where(Account.id == spare).values(status=AccountStatus.QUOTA_EXCEEDED))
        if eligible == "exhausted":
            await UsageRepository(session).add_entry(
                account_id=spare, used_percent=100.0, window="primary", reset_at=reset, window_minutes=300
            )
        await session.commit()

    response = await _post_chat(async_client, "preserve-serial", stream=True, headers=headers, continuation=False)

    assert len(attempts) == 1 and len(owner.sent_text) == 2
    assert response.status_code == (200 if committed else 429), response.text
    if committed:
        (error,) = [event["error"] for event in _chat_sse_objects(response) if "error" in event]
    else:
        error = response.json()["error"]
    if eligible == "exhausted":
        assert error["code"] == "usage_limit_reached", response.text
        assert error["resets_at"] == reset
    else:
        assert error["code"] == "account_quota_continuity_blocked", response.text


@pytest.mark.parametrize("rejected", [2, 3])
@pytest.mark.parametrize("preference", [None, "preserve-serial"])
async def test_streaming_chat_walks_explicit_quota_rejections(async_client, monkeypatch, rejected, preference):
    attempts = await _install_pool(async_client, monkeypatch, rejected + 1, rejected)

    response = await _post_chat(async_client, preference, stream=True)

    events = _chat_sse_objects(response)
    assert not any("error" in event for event in events)
    assert any(event["choices"][0]["delta"].get("content") == "OK" for event in events if event.get("choices"))
    assert "data: [DONE]" in response.text
    assert len(attempts) == rejected + 1
    assert len({account for account, _ in attempts}) == rejected + 1
    for _, socket in attempts:
        (frame,) = socket.sent_text
        _assert_frame(frame, expect_lite=bool(preference))


async def test_streaming_chat_proves_pool_exhaustion_from_rejections(async_client, monkeypatch):
    attempts = await _install_pool(async_client, monkeypatch, 3, 3)

    response = await _post_chat(async_client, "preserve-serial", stream=True, headers=_DISPATCH_HEADER)

    assert response.status_code == 429, response.text
    error = response.json()["error"]
    assert error["code"] == "usage_limit_reached"
    assert "pool" in error["message"].lower()
    assert error.get("resets_at") or response.headers.get("retry-after")
    assert "codex_lb_dispatch" not in error
    assert len(attempts) == 3
    assert len({account for account, _ in attempts}) == 3
    assert [len(socket.sent_text) for _, socket in attempts] == [1, 1, 1]


@pytest.mark.parametrize("preference", [None, "preserve-serial"])
async def test_streaming_chat_reconnects_after_consecutive_unsent_dial_failures(async_client, monkeypatch, preference):
    upstream = _PromotionUpstreamWebSocket()
    dials = await _install_bridge(async_client, monkeypatch, [_local_dial_failure(), _local_dial_failure(), upstream])

    response = await _post_chat(async_client, preference, stream=True, headers=_DISPATCH_HEADER)

    assert "data: [DONE]" in response.text
    assert not any("error" in event for event in _chat_sse_objects(response))
    assert len(dials) == 3 and len(set(dials)) == 1
    (frame,) = upstream.sent_text
    _assert_frame(frame, expect_lite=bool(preference))


async def _chat_key(async_client, *, assigned_ids=None):
    assert (await async_client.put("/api/settings", json={"apiKeyAuthEnabled": True})).status_code == 200
    result = await async_client.post(
        "/api/api-keys/",
        json={
            "name": "chat-bridge-recovery-fixture",
            "limits": [{"limitType": "total_tokens", "limitWindow": "weekly", "maxValue": 1_000_000}],
            **({"assignedAccountIds": assigned_ids} if assigned_ids is not None else {}),
        },
    )
    assert result.status_code == 200, result.text
    key = result.json()
    return key["id"], {**_DISPATCH_HEADER, "Authorization": "Bearer " + key["key"]}


async def _reservation_statuses(key_id):
    async with SessionLocal() as session:
        return (
            await session.scalars(
                select(ApiKeyUsageReservation.status).where(ApiKeyUsageReservation.api_key_id == key_id)
            )
        ).all()


@pytest.mark.parametrize("preference", [None, "preserve-serial"])
async def test_chat_transport_close_after_send_is_not_replayed(async_client, monkeypatch, preference):
    attempted = _PrecreatedCloseUpstreamWebSocket(close_code=1000)
    spare = _PromotionUpstreamWebSocket()
    dials = await _install_bridge(async_client, monkeypatch, [attempted, spare])

    response = await _post_chat(async_client, preference, stream=True, headers=_DISPATCH_HEADER)

    assert response.status_code == 502, response.text
    assert response.json()["error"]["codex_lb_dispatch"] == {
        "version": 1,
        "state": "unconfirmed",
        "retryable": False,
    }
    assert len(dials) == len(attempted.sent_text) == 1
    assert not spare.sent_text


async def test_chat_cancellation_during_startup_reconnect_releases_key(async_client, app_instance, monkeypatch):
    await _install_bridge(async_client, monkeypatch, [])
    key_id, headers = await _chat_key(async_client)
    dialing_again = asyncio.Event()
    dials = []

    async def connect(_headers, _access_token, account_id_header, **kwargs):
        dials.append(account_id_header)
        if len(dials) == 1:
            raise _local_dial_failure()
        dialing_again.set()
        await asyncio.Future()

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    request = asyncio.create_task(_post_chat(async_client, "preserve-serial", stream=True, headers=headers))
    try:
        await asyncio.wait_for(dialing_again.wait(), 5)
        assert await _reservation_statuses(key_id) == ["reserved"]
    finally:
        request.cancel()
        with suppress(asyncio.CancelledError):
            await request
    assert len(dials) == 2
    assert await _reservation_statuses(key_id) == ["released"]
    service = get_proxy_service_for_app(app_instance)
    assert not service._http_bridge_inflight_sessions


async def test_chat_quota_respects_single_account_policy(async_client, monkeypatch):
    from app.modules.proxy._service.http_bridge import streaming

    attempts = await _install_pool(async_client, monkeypatch, 3, 1)
    selected = min(model_registry.get_model_registry().account_ids_for_model(_MODEL))
    original = streaming._service_get_settings
    settings = original()
    # Route policy is read from the shared dashboard snapshot, not the request.
    from tests.integration.test_http_responses_bridge import _install_proxy_settings, _make_dashboard_settings

    dashboard = _make_dashboard_settings()
    dashboard.http_downstream_transport_policy = "smart"
    dashboard.routing_strategy = "single_account"
    dashboard.single_account_id = selected
    _install_proxy_settings(monkeypatch, app_settings=settings, dashboard_settings=dashboard)

    response = await _post_chat(async_client, None, stream=True)

    assert response.status_code in (429, 503), response.text
    assert "pool" not in response.json()["error"]["message"].lower()
    assert len(attempts) == 1
    assert len(attempts[0][1].sent_text) == 1


async def test_chat_quota_proof_never_includes_accounts_outside_key_scope(async_client, monkeypatch):
    attempts = await _install_pool(async_client, monkeypatch, 3, 1)
    scoped_id = min(model_registry.get_model_registry().account_ids_for_model(_MODEL))
    key_id, headers = await _chat_key(async_client, assigned_ids=[scoped_id])

    response = await _post_chat(async_client, "preserve-serial", stream=True, headers=headers)

    assert response.status_code == 429, response.text
    assert response.json()["error"]["code"] == "usage_limit_reached"
    assert "pool" in response.json()["error"]["message"].lower()
    assert len(attempts) == 1
    assert await _reservation_statuses(key_id) == ["released"]


@pytest.mark.parametrize("preference", [None, "preserve-serial"])
async def test_chat_fenced_expiration_before_send_replaces_socket(async_client, app_instance, monkeypatch, preference):
    from app.modules.proxy._service.http_bridge import request_submit
    from tests.integration.test_http_bridge_inline_images import _ExpiringBridgeUpstream

    expired = _ExpiringBridgeUpstream()
    successor = _PromotionUpstreamWebSocket()
    dials = await _install_bridge(async_client, monkeypatch, [expired, successor])
    service = get_proxy_service_for_app(app_instance)
    fenced = asyncio.Event()
    process = service._process_http_bridge_upstream_text
    send = request_submit._send_http_bridge_request_text_with_archive_id

    async def observe_terminal(session, text, **kwargs):
        await process(session, text, **kwargs)
        if session.upstream is expired:
            fenced.set()

    async def expire_at_send(session, state, text, **kwargs):
        if session.upstream is expired:
            expired.expire("error")
            await asyncio.wait_for(fenced.wait(), 5)
        await send(session, state, text, **kwargs)

    monkeypatch.setattr(service, "_process_http_bridge_upstream_text", observe_terminal)
    monkeypatch.setattr(request_submit, "_send_http_bridge_request_text_with_archive_id", expire_at_send)

    response = await _post_chat(async_client, preference, stream=True, headers=_DISPATCH_HEADER)

    assert not any("error" in event for event in _chat_sse_objects(response))
    assert "data: [DONE]" in response.text
    assert len(dials) == 2 and len(set(dials)) == 1
    assert not expired.sent_text
    (frame,) = successor.sent_text
    _assert_frame(frame, expect_lite=bool(preference))


async def test_chat_no_accounts_does_not_claim_quota(async_client, monkeypatch):
    from tests.integration.test_http_responses_bridge import (
        _install_proxy_settings,
        _make_app_settings,
        _make_dashboard_settings,
    )

    _install_proxy_settings(
        monkeypatch, app_settings=_make_app_settings(enabled=True), dashboard_settings=_make_dashboard_settings()
    )

    async def no_dial(*args, **kwargs):
        pytest.fail("no eligible account may be dispatched")

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", no_dial)
    response = await _post_chat(async_client, None, stream=True)

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "no_accounts"


@pytest.mark.parametrize("code", ["rate_limit_exceeded", "overloaded"])
async def test_chat_rate_or_model_capacity_response_does_not_walk_quota_pool(async_client, monkeypatch, code):
    socket = _QuotaRejected()
    socket.code = code
    socket.message = "The model is currently overloaded" if code == "overloaded" else "Too many requests"
    await _install_pool(async_client, monkeypatch, 4, 0)
    sends = []

    async def connect(headers, token, account_id_header, **kwargs):
        sends.append(account_id_header)
        return socket

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    response = await _post_chat(async_client, None, stream=True)

    assert "pool usage limit" not in response.text.lower()
    assert len(sends) <= 2
    assert len(socket.sent_text) <= 2


async def test_chat_reports_timeout_when_deadline_precedes_backoff(async_client, monkeypatch):
    from app.modules.proxy._service.http_bridge import chat_recovery

    dials = await _install_bridge(async_client, monkeypatch, [_local_dial_failure()])
    monkeypatch.setattr(chat_recovery, "_CHAT_RECONNECT_DELAYS", (60.0,))
    from app.modules.proxy._service.http_bridge import streaming

    monkeypatch.setattr(streaming, "_http_bridge_request_budget_seconds", lambda _settings: 1.0)
    response = await _post_chat(async_client, None, stream=True)

    assert response.status_code == 504, response.text
    assert response.json()["error"]["code"] == "upstream_request_timeout"
    assert len(dials) == 1


async def test_chat_quota_health_is_applied_only_after_key_reservation_settles(async_client, app_instance, monkeypatch):
    attempts = await _install_pool(async_client, monkeypatch, 4, 3)
    key_id, headers = await _chat_key(async_client)
    service = get_proxy_service_for_app(app_instance)
    original = service._handle_stream_error
    health_writes = []

    async def observe_health(account, error, code):
        health_writes.append((account.id, code, await _reservation_statuses(key_id)))
        await original(account, error, code)

    monkeypatch.setattr(service, "_handle_stream_error", observe_health)
    response = await _post_chat(async_client, "preserve-serial", stream=True, headers=headers)

    assert "data: [DONE]" in response.text
    assert not any("error" in event for event in _chat_sse_objects(response))
    assert len(attempts) == 4
    async with asyncio.timeout(3):
        while len(health_writes) < 3:
            await asyncio.sleep(0.01)
    assert len(health_writes) == len({entry[0] for entry in health_writes}) == 3
    assert all(code == "usage_limit_reached" and statuses == ["finalized"] for _, code, statuses in health_writes)
    assert await _reservation_statuses(key_id) == ["finalized"]


async def test_chat_pool_quota_after_headers_keeps_reset_hint(async_client, monkeypatch):
    from app.modules.proxy import api as proxy_api

    attempts = await _install_pool(async_client, monkeypatch, 2, 2)
    connect = proxy_module.connect_responses_websocket
    monkeypatch.setattr(proxy_api, "_CHAT_COMPLETIONS_STARTUP_ERROR_PROBE_SECONDS", 0.005)

    async def delayed_connect(*args, **kwargs):
        await asyncio.sleep(0.04)
        return await connect(*args, **kwargs)

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", delayed_connect)
    response = await _post_chat(async_client, None, stream=True)

    (error,) = [event["error"] for event in _chat_sse_objects(response) if "error" in event]
    assert error["code"] == "usage_limit_reached"
    assert error["resets_at"] > 0
    assert len(attempts) == 2


async def test_chat_quota_walk_budget_is_not_reported_as_pool_exhaustion(async_client, monkeypatch):
    from app.modules.proxy._service.http_bridge import chat_recovery

    attempts = await _install_pool(async_client, monkeypatch, 3, 3)
    monkeypatch.setattr(chat_recovery, "_CHAT_QUOTA_ACCOUNT_LIMIT", 1)
    response = await _post_chat(async_client, None, stream=True)

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "quota_account_budget"
    assert len(attempts) == 2
    assert len({account for account, _ in attempts}) == 2


async def test_chat_session_header_prevents_quota_rotation(async_client, monkeypatch):
    attempts = await _install_pool(async_client, monkeypatch, 3, 1)

    response = await _post_chat(async_client, None, stream=True, headers={"session_id": "fixture-bound-session"})

    assert "pool usage limit" not in response.text.lower()
    assert "usage_limit_reached" in response.text
    assert len(attempts) == 1
    assert len(attempts[0][1].sent_text) == 1


async def test_chat_expiration_after_send_does_not_authorize_replay(async_client, monkeypatch):
    from tests.integration.test_http_bridge_inline_images import _ExpiringBridgeUpstream

    class ExpireOnSend(_ExpiringBridgeUpstream):
        async def send_text(self, text: str) -> None:
            self.sent_text.append(text)
            self.expire("error")

    expired, spare = ExpireOnSend(), _PromotionUpstreamWebSocket()
    dials = await _install_bridge(async_client, monkeypatch, [expired, spare])

    response = await _post_chat(async_client, None, stream=True, headers=_DISPATCH_HEADER)

    assert "websocket_connection_limit_reached" in response.text
    assert len(dials) == len(expired.sent_text) == 1
    assert not spare.sent_text


async def test_chat_replacement_dial_exhaustion_keeps_prior_dispatch_evidence(async_client, monkeypatch):
    attempts = await _install_pool(async_client, monkeypatch, 2, 1)
    first_connect = proxy_module.connect_responses_websocket
    key_id, headers = await _chat_key(async_client)
    dials = []

    async def connect(headers, token, account, **kwargs):
        dials.append(account)
        if not attempts:
            return await first_connect(headers, token, account, **kwargs)
        raise _local_dial_failure()

    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    response = await _post_chat(async_client, None, stream=True, headers=headers, path="/v1/chat/completions/")

    assert response.status_code == 502, response.text
    error = response.json()["error"]
    assert error["code"] == "upstream_unavailable"
    assert "reconnect budget" in error["message"]
    assert error["codex_lb_dispatch"] == {"version": 1, "state": "unconfirmed", "retryable": False}
    assert len(dials) == 5 and len(set(dials[1:])) == 1 and dials[0] not in dials[1:]
    assert len(attempts) == 1 and len(attempts[0][1].sent_text) == 1
    assert await _reservation_statuses(key_id) == ["released"]
