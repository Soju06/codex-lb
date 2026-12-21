from __future__ import annotations

import json
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update

import app.modules.proxy.service as proxy_module
from app.core.utils.time import to_utc_naive, utcnow
from app.db.models import Account, HttpBridgeSessionRecord
from app.db.session import SessionLocal
from app.dependencies import get_proxy_service_for_app
from app.modules.proxy.durable_bridge_runtime import http_bridge_owner_process_epoch
from tests.integration.test_http_responses_bridge import (
    _FakeBridgeUpstreamWebSocket,
    _get_account,
    _import_account,
    _install_bridge_settings,
)
from tests.integration.test_model_source_routing import _create_model_source, _set_source_enabled
from tests.integration.test_proxy_responses import _disable_http_bridge, _make_auth_json  # noqa: F401

pytestmark = pytest.mark.integration

_RESPONSE_PATHS = [
    "/backend-api/codex/responses",
    "/backend-api/codex/responses/",
    "/v1/responses",
    "/v1/responses/",
]
_MODEL = "source-continuity-regression-model"


async def _create_source(client: AsyncClient, enabled: bool) -> None:
    source_id = await _create_model_source(
        client,
        name="continuity-regression-source",
        model=_MODEL,
        base_url="http://127.0.0.1:1/v1",
        supports_responses=True,
    )
    if not enabled:
        await _set_source_enabled(client, source_id, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _RESPONSE_PATHS)
@pytest.mark.parametrize("turn_state", ["turn_registered_owner", "http_turn_registered_owner"])
@pytest.mark.parametrize("source_state", ["missing", "disabled", "enabled"])
async def test_registered_synthetic_turn_keeps_subscription_owner_without_previous_response(
    async_client, app_instance, monkeypatch, path, turn_state, source_state
):
    if source_state != "missing":
        await _create_source(async_client, enabled=source_state == "enabled")
    for raw_id in ("acc_continuity_owner", "acc_continuity_other"):
        auth = _make_auth_json(raw_id, f"{raw_id}@example.com")
        imported = await async_client.post(
            "/api/accounts/import",
            files={"auth_json": ("auth.json", json.dumps(auth), "application/json")},
        )
        assert imported.status_code == 200
    async with SessionLocal() as session:
        accounts = {account.chatgpt_account_id: account for account in (await session.scalars(select(Account))).all()}
    owner = accounts["acc_continuity_owner"]
    other = accounts["acc_continuity_other"]
    service = get_proxy_service_for_app(app_instance)
    claim = await service._durable_bridge.claim_live_session(
        session_key_kind="prompt_cache",
        session_key_value="registered-synthetic-owner",
        api_key_id=None,
        instance_id="continuity-regression-instance",
        owner_process_epoch="continuity-regression-process",
        lease_ttl_seconds=60.0,
        account_id=owner.id,
        model=_MODEL,
        service_tier=None,
        latest_turn_state=turn_state,
        latest_response_id=None,
        allow_takeover=True,
    )
    await service._durable_bridge.register_turn_state(
        session_id=claim.session_id,
        api_key_id=None,
        instance_id="continuity-regression-instance",
        owner_epoch=claim.owner_epoch,
        turn_state=turn_state,
        lease_ttl_seconds=60.0,
    )
    sent_accounts: list[str | None] = []

    async def select_account(self, deadline, **kwargs):
        # Without continuity proof, ordinary selection prefers the other account.
        account = owner if kwargs.get("preferred_account_id") == owner.id else other
        return proxy_module.AccountSelection(account=account, error_message=None, error_code=None)

    async def ensure_fresh(self, account, **kwargs):
        return account

    async def stream(payload, headers, access_token, account_id, **kwargs):
        sent_accounts.append(account_id)
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_registered_owner",'
            '"object":"response","status":"completed","output":[],"usage":'
            '{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
        )

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget_compatible", select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module, "core_stream_responses", stream)

    response = await async_client.post(
        path,
        headers={"x-codex-turn-state": turn_state},
        json={"model": _MODEL, "input": "continue", "stream": True},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert '"response.completed"' in response.text
    assert sent_accounts == ["acc_continuity_owner"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lookup_state",
    ["latest-only", "retired", "ownerless", "other-key", "conflict", "same-owner", "scoped-pair", "retired-pair"],
)
async def test_http_bridge_turn_state_recovery_precedes_model_sources(
    async_client, app_instance, monkeypatch, lookup_state
):
    _install_bridge_settings(monkeypatch, enabled=True)
    await _create_source(async_client, enabled=True)
    owner_id = await _import_account(async_client, "acc_bridge_owner", "bridge-owner@example.com")
    other_id = await _import_account(async_client, "acc_bridge_fresh", "bridge-fresh@example.com")
    owner = await _get_account(owner_id)
    other = await _get_account(other_id)
    service = get_proxy_service_for_app(app_instance)
    turn_state = "opaque-upstream-turn-state"
    claim = await service._durable_bridge.claim_live_session(
        session_key_kind="prompt_cache",
        session_key_value="opaque-bridge-owner",
        api_key_id="different-api-key" if lookup_state == "other-key" else None,
        instance_id="instance-a",
        owner_process_epoch=http_bridge_owner_process_epoch(),
        lease_ttl_seconds=60.0,
        account_id=owner_id,
        model=_MODEL,
        service_tier=None,
        latest_turn_state=turn_state,
        latest_response_id=None,
        allow_takeover=True,
    )
    if lookup_state in {"conflict", "same-owner", "scoped-pair", "retired-pair"}:
        duplicate = await service._durable_bridge.claim_live_session(
            session_key_kind="prompt_cache",
            session_key_value="opaque-bridge-duplicate",
            api_key_id="different-api-key" if lookup_state == "scoped-pair" else None,
            instance_id="instance-a",
            owner_process_epoch=http_bridge_owner_process_epoch(),
            lease_ttl_seconds=60.0,
            account_id=owner_id if lookup_state == "same-owner" else other_id,
            model=_MODEL,
            service_tier=None,
            latest_turn_state=turn_state,
            latest_response_id=None,
            allow_takeover=True,
        )
        if lookup_state == "retired-pair":
            async with SessionLocal() as session:
                await session.execute(
                    update(HttpBridgeSessionRecord)
                    .where(HttpBridgeSessionRecord.id == duplicate.session_id)
                    .values(
                        continuity_abandonment_scope="request_path",
                        last_seen_at=to_utc_naive(utcnow()) + timedelta(minutes=1),
                    )
                )
                await session.commit()
    if lookup_state in {"retired", "ownerless"}:
        await service._durable_bridge.register_turn_state(
            session_id=claim.session_id,
            api_key_id=None,
            instance_id="instance-a",
            owner_epoch=claim.owner_epoch,
            turn_state=turn_state,
            lease_ttl_seconds=60.0,
        )
        updates = (
            {"continuity_abandoned_at": to_utc_naive(utcnow())} if lookup_state == "retired" else {"account_id": None}
        )
        async with SessionLocal() as session:
            await session.execute(
                update(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.id == claim.session_id).values(**updates)
            )
            await session.commit()
    else:
        assert await service._durable_bridge.lookup_turn_state_target(turn_state=turn_state, api_key_id=None) is None

    async def select_account(self, deadline, **kwargs):
        account = owner if kwargs.get("preferred_account_id") == owner_id else other
        return proxy_module.AccountSelection(account=account, error_message=None, error_code=None)

    async def ensure_fresh(self, account, **kwargs):
        return account

    connected_accounts: list[str | None] = []
    upstream = _FakeBridgeUpstreamWebSocket("resp_recovered_turn_state")

    async def connect(headers, access_token, account_id_header, **kwargs):
        connected_accounts.append(account_id_header)
        return upstream

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget_compatible", select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)

    response = await async_client.post(
        "/v1/responses",
        headers={"x-codex-turn-state": turn_state},
        json={"model": _MODEL, "input": "continue", "stream": True},
    )

    if lookup_state in {"conflict", "ownerless"}:
        assert response.status_code == 502
        expected_error = (
            "continuity_owner_conflict" if lookup_state == "conflict" else "previous_response_owner_unavailable"
        )
        assert response.json()["error"]["code"] == expected_error
        assert connected_accounts == []
    else:
        assert response.status_code == 200, response.text
        assert '"response.completed"' in response.text
        assert '"resp_recovered_turn_state_1"' in response.text
        expected = other if lookup_state in {"retired", "other-key"} else owner
        assert connected_accounts == [expected.chatgpt_account_id]
        assert len(upstream.sent_text) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_present", "lookup_state"),
    [
        (True, "retired"),
        (True, "latest-retired"),
        (True, "ownerless"),
        (True, "missing"),
        (False, "retired"),
        (False, "ownerless"),
        (False, "missing"),
    ],
)
async def test_forced_http_turn_state_retains_retirement_recovery_and_fails_closed_without_retirement(
    async_client, app_instance, monkeypatch, source_present, lookup_state
):
    _install_bridge_settings(monkeypatch, enabled=True)
    dashboard_settings = await proxy_module.get_settings_cache().get()
    dashboard_settings.upstream_stream_transport = "http"
    if source_present:
        await _create_source(async_client, enabled=True)
    owner_id = await _import_account(async_client, "acc_http_owner", "http-owner@example.com")
    other_id = await _import_account(async_client, "acc_http_fresh", "http-fresh@example.com")
    owner = await _get_account(owner_id)
    other = await _get_account(other_id)
    service = get_proxy_service_for_app(app_instance)
    turn_state = f"opaque-http-turn-state-{lookup_state}"
    if lookup_state != "missing":
        claim = await service._durable_bridge.claim_live_session(
            session_key_kind="prompt_cache",
            session_key_value=f"opaque-http-bridge-{lookup_state}",
            api_key_id=None,
            instance_id="instance-a",
            owner_process_epoch=http_bridge_owner_process_epoch(),
            lease_ttl_seconds=60.0,
            account_id=owner_id,
            model=_MODEL,
            service_tier=None,
            latest_turn_state=turn_state,
            latest_response_id=None,
            allow_takeover=True,
        )
        if lookup_state != "latest-retired":
            await service._durable_bridge.register_turn_state(
                session_id=claim.session_id,
                api_key_id=None,
                instance_id="instance-a",
                owner_epoch=claim.owner_epoch,
                turn_state=turn_state,
                lease_ttl_seconds=60.0,
            )
        updates = (
            {"continuity_abandoned_at": to_utc_naive(utcnow())}
            if lookup_state in {"retired", "latest-retired"}
            else {"account_id": None}
        )
        async with SessionLocal() as session:
            await session.execute(
                update(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.id == claim.session_id).values(**updates)
            )
            await session.commit()

    async def select_account(self, deadline, **kwargs):
        account = owner if kwargs.get("preferred_account_id") == owner_id else other
        return proxy_module.AccountSelection(account=account, error_message=None, error_code=None)

    async def ensure_fresh(self, account, **kwargs):
        return account

    sent_accounts: list[str | None] = []

    async def stream(payload, headers, access_token, account_id, **kwargs):
        sent_accounts.append(account_id)
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_http_recovered_turn_state",'
            '"object":"response","status":"completed","output":[],"usage":'
            '{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
        )

    async def fail_ws_connect(*args, **kwargs):
        raise AssertionError("forced HTTP path must not open a websocket bridge connection")

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget_compatible", select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module, "core_stream_responses", stream)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", fail_ws_connect)

    response = await async_client.post(
        "/v1/responses",
        headers={"x-codex-turn-state": turn_state},
        json={"model": _MODEL, "input": "continue", "stream": True},
    )

    if lookup_state in {"ownerless", "missing"}:
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "turn_state_owner_unavailable"
        assert sent_accounts == []
    else:
        assert response.status_code == 200, response.text
        assert '"response.completed"' in response.text
        assert '"resp_http_recovered_turn_state"' in response.text
        assert sent_accounts == [other.chatgpt_account_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/responses", "/backend-api/codex/responses"])
@pytest.mark.parametrize("turn_state", ["turn_registered_owner", "http_turn_registered_owner"])
@pytest.mark.parametrize("transport", ["http", "auto"], ids=["forced-http", "bridge"])
@pytest.mark.parametrize(
    ("source_present", "lookup_state"),
    [
        (True, "ownerless"),
        (True, "latest-ownerless"),
        (True, "retired"),
        (True, "unregistered"),
        (False, "ownerless"),
        (False, "retired"),
        (False, "unregistered"),
    ],
)
async def test_synthetic_turn_state_ownerless_durable_fails_closed_while_unregistered_keeps_fallback(
    async_client,
    app_instance,
    monkeypatch,
    path,
    turn_state,
    transport,
    source_present,
    lookup_state,
):
    import app.modules.proxy.api as proxy_api_module
    from app.modules.model_sources.forwarding import SourceResponsesStream, SourceUsage, SourceUsageHolder

    _install_bridge_settings(monkeypatch, enabled=True)
    dashboard_settings = await proxy_module.get_settings_cache().get()
    dashboard_settings.upstream_stream_transport = transport
    if source_present:
        await _create_source(async_client, enabled=True)
    owner_id = await _import_account(async_client, "acc_synth_owner", "synth-owner@example.com")
    other_id = await _import_account(async_client, "acc_synth_other", "synth-other@example.com")
    owner = await _get_account(owner_id)
    other = await _get_account(other_id)
    service = get_proxy_service_for_app(app_instance)

    if lookup_state != "unregistered":
        claim = await service._durable_bridge.claim_live_session(
            session_key_kind="prompt_cache",
            session_key_value=f"synth-bridge-{transport}-{lookup_state}-{turn_state}",
            api_key_id=None,
            instance_id="instance-a",
            owner_process_epoch=http_bridge_owner_process_epoch(),
            lease_ttl_seconds=60.0,
            account_id=owner_id,
            model=_MODEL,
            service_tier=None,
            latest_turn_state=turn_state,
            latest_response_id=None,
            allow_takeover=True,
        )
        if lookup_state != "latest-ownerless":
            await service._durable_bridge.register_turn_state(
                session_id=claim.session_id,
                api_key_id=None,
                instance_id="instance-a",
                owner_epoch=claim.owner_epoch,
                turn_state=turn_state,
                lease_ttl_seconds=60.0,
            )
        updates = (
            {"continuity_abandoned_at": to_utc_naive(utcnow())} if lookup_state == "retired" else {"account_id": None}
        )
        async with SessionLocal() as session:
            await session.execute(
                update(HttpBridgeSessionRecord).where(HttpBridgeSessionRecord.id == claim.session_id).values(**updates)
            )
            await session.commit()

    async def select_account(self, deadline, **kwargs):
        account = owner if kwargs.get("preferred_account_id") == owner_id else other
        return proxy_module.AccountSelection(account=account, error_message=None, error_code=None)

    async def ensure_fresh(self, account, **kwargs):
        return account

    sent_accounts: list[str | None] = []
    source_calls: list[str] = []
    connected_accounts: list[str | None] = []
    upstream = _FakeBridgeUpstreamWebSocket("resp_synth_bridge_recovered")

    async def stream(payload, headers, access_token, account_id, **kwargs):
        del payload, headers, access_token, kwargs
        sent_accounts.append(account_id)
        yield (
            'data: {"type":"response.completed","response":{"id":"resp_synth_http_recovered",'
            '"object":"response","status":"completed","output":[],"usage":'
            '{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
        )

    async def connect(headers, access_token, account_id_header, **kwargs):
        del headers, access_token, kwargs
        connected_accounts.append(account_id_header)
        return upstream

    async def fake_source_stream(source, payload, **kwargs):
        del source, payload, kwargs
        source_calls.append("source")
        usage_holder = SourceUsageHolder()

        async def _events():
            usage_holder.usage = SourceUsage(input_tokens=1, output_tokens=1, cached_input_tokens=0)
            yield (
                b'data: {"type":"response.completed","response":{"id":"resp_synth_source",'
                b'"object":"response","status":"completed","output":[],"usage":'
                b'{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}\n\n'
            )

        return SourceResponsesStream(body=_events(), usage_holder=usage_holder, upstream_status_code=200)

    monkeypatch.setattr(proxy_module.ProxyService, "_select_account_with_budget_compatible", select_account)
    monkeypatch.setattr(proxy_module.ProxyService, "_ensure_fresh_with_budget", ensure_fresh)
    monkeypatch.setattr(proxy_module, "core_stream_responses", stream)
    monkeypatch.setattr(proxy_module, "connect_responses_websocket", connect)
    monkeypatch.setattr(proxy_api_module, "stream_source_responses", fake_source_stream)

    body = {"model": _MODEL, "input": "continue", "stream": True}
    if path.startswith("/backend-api"):
        body["instructions"] = "continue"
    response = await async_client.post(
        path,
        headers={"x-codex-turn-state": turn_state},
        json=body,
    )

    if lookup_state in {"ownerless", "latest-ownerless"}:
        assert response.status_code == 502, response.text
        expected_code = "turn_state_owner_unavailable" if transport == "http" else "previous_response_owner_unavailable"
        assert response.json()["error"]["code"] == expected_code
        assert sent_accounts == []
        assert connected_accounts == []
        assert source_calls == []
    elif lookup_state == "unregistered" and source_present:
        assert response.status_code == 200, response.text
        assert '"resp_synth_source"' in response.text
        assert source_calls == ["source"]
        assert sent_accounts == []
        assert connected_accounts == []
    else:
        assert response.status_code == 200, response.text
        assert '"response.completed"' in response.text
        assert source_calls == []
        if transport == "http":
            assert sent_accounts == [other.chatgpt_account_id]
        else:
            assert connected_accounts == [other.chatgpt_account_id]
