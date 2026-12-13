from __future__ import annotations

from copy import deepcopy

import pytest
from sqlalchemy import select as sa_select
from sqlalchemy import update

import app.modules.proxy.service as proxy_module
from app.db.models import Account, AccountStatus, HttpBridgeSessionRecord
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.proxy._service.http_bridge import streaming as bridge_streaming
from app.modules.proxy.load_balancer import CONTINUITY_OWNER_POLICY_CONFLICT, AccountSelection
from tests.integration.test_http_native_anchor_recovery import NativeToolUpstream, native_output
from tests.integration.test_http_responses_bridge import (
    _TEST_SYNC_TIMEOUT_SECONDS,
    _cleanup_http_bridge_sessions,  # noqa: F401
    _collect_sse_events,
    _FakeBridgeUpstreamWebSocket,
    _get_account,
    _import_account,
    _install_bridge_settings,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(30)]


@pytest.mark.parametrize("route", ["/backend-api/codex/responses", "/v1/responses"])
@pytest.mark.parametrize("quarantined", [False, True])
@pytest.mark.asyncio
async def test_native_full_resend_does_not_fallback_from_unavailable_owner(
    async_client, app_instance, monkeypatch, route, quarantined
) -> None:
    """An eligible alternate must not receive opaque history proved for another owner."""
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(async_client, "native_fenced_owner", "native-fenced-owner@example.com")
    owner = await _get_account(owner_id)
    output = native_output(with_commentary=True)
    first = NativeToolUpstream(output)
    alternate_upstream = _FakeBridgeUpstreamWebSocket("resp_alternate_control")
    connected_accounts: list[str] = []

    async def fresh(self, account, **kwargs):
        return account

    async def connect(headers, access_token, account_id_header, **kwargs):
        connected_accounts.append(account_id_header)
        return first if len(connected_accounts) == 1 else alternate_upstream

    # Account selection and owner fallback remain real. Only transport and
    # token refresh are replaced, so a forbidden alternate selection is visible.
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    history = [{"role": "user", "content": "Keep all context and run the check."}]
    body = {
        "model": "gpt-5.1",
        "input": history,
        "instructions": "Preserve the conversation.",
        "prompt_cache_key": "native-owner-fence-cache",
        "stream": True,
    }
    headers = {"x-codex-session-id": "native-owner-fence-session"}
    events = await _collect_sse_events(async_client, route, json_body=body, headers=headers)
    assert events[-1]["response"]["id"] == "resp_native_anchor"
    service = get_proxy_service_for_app(app_instance)
    original_session = next(iter(service._http_bridge_sessions.values()))
    await service._close_http_bridge_session(original_session)

    alternate_id = await _import_account(async_client, "native_fenced_alternate", "native-fenced-alt@example.com")
    alternate = await _get_account(alternate_id)
    paused = await async_client.post(f"/api/accounts/{owner_id}/pause")
    assert paused.status_code == 200

    # Positive control: an unrelated request can use the alternate through the
    # same real selector. The negative result cannot be explained by an empty pool.
    control_events = await _collect_sse_events(
        async_client,
        route,
        json_body={"model": "gpt-5.1", "input": "A separate new conversation.", "stream": True},
        headers={"x-codex-session-id": "alternate-positive-control"},
    )
    assert control_events[-1]["type"] == "response.completed"
    assert connected_accounts == [owner.chatgpt_account_id, alternate.chatgpt_account_id]
    alternate_sends = len(alternate_upstream.sent_text)

    if quarantined:
        monkeypatch.setattr(bridge_streaming, "_http_bridge_session_key_quarantined", lambda *_args: True)

    full_history = [
        *history,
        *deepcopy(output),
        {
            "type": "custom_tool_call_output",
            "call_id": "call_native",
            "output": "The check completed.",
            "internal_chat_message_metadata_passthrough": {"turn_id": "turn_native", "create_time": 1792706041.0},
        },
    ]
    lookup = await service._durable_bridge.lookup_request_targets(
        session_key_kind=original_session.key.affinity_kind,
        session_key_value=original_session.key.affinity_key,
        api_key_id=None,
        turn_state=None,
        session_header=headers["x-codex-session-id"],
        previous_response_id=None,
    )
    # This exercises the newly accepted owner-bound shape; an already-invalid
    # history refusing fallback would not establish the ownership guarantee.
    proof = bridge_streaming._verify_durable_full_resend(
        proxy_module.ResponsesRequest.model_validate({**body, "input": full_history}), lookup
    )
    assert proof is not None
    response = await async_client.post(route, json={**body, "input": full_history}, headers=headers)
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "previous_response_owner_unavailable"
    assert connected_accounts == [owner.chatgpt_account_id, alternate.chatgpt_account_id]
    assert len(alternate_upstream.sent_text) == alternate_sends


@pytest.mark.asyncio
async def test_native_full_resend_does_not_retire_policy_excluded_owner(
    async_client, app_instance, monkeypatch
) -> None:
    """An owner-bound-only native tool resend must stay pinned even on policy conflict."""
    import asyncio
    import time

    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(async_client, "native_policy_owner", "native-policy-owner@example.com")
    healthy_id = await _import_account(async_client, "native_policy_healthy", "native-policy-healthy@example.com")
    owner = await _get_account(owner_id)
    healthy = await _get_account(healthy_id)
    output = native_output(with_commentary=True)
    first = NativeToolUpstream(output)
    alternate = _FakeBridgeUpstreamWebSocket("resp_native_policy_alt")
    served: list[str] = []

    async def select(self, deadline, **kwargs):
        del self, deadline
        preferred = kwargs.get("preferred_account_id")
        if preferred == owner.id:
            return AccountSelection(
                account=None,
                error_message="Required continuity owner is outside the eligible account policy",
                error_code=CONTINUITY_OWNER_POLICY_CONFLICT,
            )
        account = owner if not served else healthy
        served.append(account.id)
        return AccountSelection(account=account, error_message=None, error_code=None)

    async def fresh(self, target, **kwargs):
        return target

    async def connect(headers, access_token, account_id_header, **kwargs):
        del headers, access_token, account_id_header, kwargs
        return first if len(served) == 1 else alternate

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget", select)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)

    headers = {"session_id": "native-policy-session", "thread-id": "native-policy-thread"}
    history = [{"role": "user", "content": "Run the native check."}]
    body = {
        "model": "gpt-5.1",
        "instructions": "Keep context.",
        "input": history,
        "prompt_cache_key": "native-policy-cache",
    }
    first_resp = await asyncio.wait_for(
        async_client.post("/backend-api/codex/responses", headers=headers, json=body),
        timeout=_TEST_SYNC_TIMEOUT_SECONDS,
    )
    assert first_resp.status_code == 200

    service = get_proxy_service_for_app(app_instance)
    deadline = time.monotonic() + _TEST_SYNC_TIMEOUT_SECONDS
    owned: list[HttpBridgeSessionRecord] = []
    while time.monotonic() < deadline:
        async with SessionLocal() as session:
            owned = list(
                (
                    await session.execute(
                        sa_select(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.account_id == owner.id)
                    )
                )
                .scalars()
                .all()
            )
        if owned:
            break
        await asyncio.sleep(0.05)
    assert owned
    async with service._http_bridge_lock:
        removed_sessions = list(service._http_bridge_sessions.values())
        service._http_bridge_sessions.clear()

    try:
        async with SessionLocal() as session:
            await session.execute(
                update(Account)
                .where(Account.id == owner.id)
                .values(status=AccountStatus.RATE_LIMITED, reset_at=int(time.time()) + 6 * 3600)
            )
            await session.commit()

        owner_bound_history = [
            *history,
            *deepcopy(output),
            {
                "type": "custom_tool_call_output",
                "call_id": "call_native",
                "output": "done",
                "internal_chat_message_metadata_passthrough": {"turn_id": "turn_native", "create_time": 1792706041.0},
            },
        ]
        blocked = await async_client.post(
            "/backend-api/codex/responses",
            headers=headers,
            json={**body, "input": owner_bound_history},
        )
        assert blocked.status_code == 503
        assert blocked.json()["error"]["code"] == CONTINUITY_OWNER_POLICY_CONFLICT
        assert served == [owner.id]
        assert alternate.sent_text == []
    finally:
        for removed_session in removed_sessions:
            await service._close_http_bridge_session(removed_session)


@pytest.mark.asyncio
async def test_native_full_resend_cooldown_suppression_does_not_fallback_to_raw_http(
    async_client, app_instance, monkeypatch
) -> None:
    """Submit-time cooldown suppression must not push an owner-bound resend onto raw HTTP."""
    _install_bridge_settings(monkeypatch, enabled=True)
    owner_id = await _import_account(async_client, "native_cooldown_owner", "native-cooldown-owner@example.com")
    owner = await _get_account(owner_id)
    output = native_output(with_commentary=True)
    first = NativeToolUpstream(output)
    second = _FakeBridgeUpstreamWebSocket("resp_native_cooldown_second")
    connected_accounts: list[str] = []
    raw_http_calls: list[dict[str, object]] = []

    async def fresh(self, account, **kwargs):
        return account

    async def connect(headers, access_token, account_id_header, **kwargs):
        del headers, access_token, kwargs
        connected_accounts.append(account_id_header)
        return first if len(connected_accounts) == 1 else second

    async def forbidden_raw_http_fallback(self, *args, **kwargs):
        del self, args
        raw_http_calls.append(dict(kwargs))
        raise AssertionError("owner-bound full resend must not fall back to raw HTTP on cooldown suppression")
        yield ""

    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    monkeypatch.setattr(proxy_module.ProxyService, "_stream_with_retry", forbidden_raw_http_fallback)

    headers = {"x-codex-session-id": "native-cooldown-fence-session"}
    history = [{"role": "user", "content": "Run the native check."}]
    body = {
        "model": "gpt-5.1",
        "instructions": "Keep context.",
        "input": history,
        "prompt_cache_key": "native-cooldown-cache",
        "stream": True,
    }
    events = await _collect_sse_events(async_client, "/backend-api/codex/responses", json_body=body, headers=headers)
    assert events[-1]["response"]["id"] == "resp_native_anchor"

    await _import_account(async_client, "native_cooldown_alternate", "native-cooldown-alt@example.com")
    service = get_proxy_service_for_app(app_instance)
    original_session = next(iter(service._http_bridge_sessions.values()))
    await service._close_http_bridge_session(original_session)
    # Open the retry circuit cooldown on the hard session key without arming
    # poison quarantine so session creation still succeeds before submit hits
    # cooldown suppression.
    await service._record_http_bridge_retry_circuit_failure(original_session, detail="clean_close")
    await service._record_http_bridge_retry_circuit_failure(original_session, detail="clean_close")

    owner_bound_history = [
        *history,
        *deepcopy(output),
        {
            "type": "custom_tool_call_output",
            "call_id": "call_native",
            "output": "done",
            "internal_chat_message_metadata_passthrough": {"turn_id": "turn_native", "create_time": 1792706041.0},
        },
    ]
    lookup = await service._durable_bridge.lookup_request_targets(
        session_key_kind=original_session.key.affinity_kind,
        session_key_value=original_session.key.affinity_key,
        api_key_id=None,
        turn_state=None,
        session_header=headers["x-codex-session-id"],
        previous_response_id=None,
    )
    proof = bridge_streaming._verify_durable_full_resend(
        proxy_module.ResponsesRequest.model_validate({**body, "input": owner_bound_history}), lookup
    )
    assert proof is not None

    suppressed = await async_client.post(
        "/backend-api/codex/responses",
        headers=headers,
        json={**body, "input": owner_bound_history},
    )
    assert suppressed.status_code == 503
    assert suppressed.json()["error"]["code"] == "upstream_request_timeout"
    assert connected_accounts == [owner.chatgpt_account_id, owner.chatgpt_account_id]
    assert second.sent_text == []
    assert raw_http_calls == []
