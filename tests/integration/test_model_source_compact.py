"""Explicit compact routing through the public API and a loopback source."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from aiohttp import web

from app.core.openai.exceptions import ClientPayloadError
from app.core.openai.model_registry import get_model_registry
from app.core.openai.requests import ResponsesCompactRequest
from app.modules.proxy import api as proxy_api
from tests.integration.model_source_helpers import _create_model_source, _enable_api_key_auth, stub_source_upstreams

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses/compact", "/backend-api/codex/responses/compact"])
@pytest.mark.parametrize("metadata", [None, '{"supports_compaction": false}', '{"supports_compaction": "true"}'])
async def test_compact_refuses_source_without_declared_model_support(async_client, monkeypatch, route, metadata):
    async def unexpected_subscription_admission(*args, **kwargs):
        pytest.fail("unsupported compact reached subscription admission")

    def unexpected_source_admission(*args, **kwargs):
        pytest.fail("unsupported compact reached source admission")

    async def unexpected_api_key_reservation(*args, **kwargs):
        pytest.fail("unsupported compact reserved API-key usage")

    monkeypatch.setattr(proxy_api, "_opportunistic_admission_denial", unexpected_subscription_admission)
    monkeypatch.setattr(proxy_api, "try_claim_source_admission", unexpected_source_admission)
    monkeypatch.setattr(proxy_api, "_enforce_request_limits", unexpected_api_key_reservation)

    async def unexpected_upstream(_request):
        pytest.fail("unsupported compact reached the upstream")

    async with stub_source_upstreams() as start:
        base = await start(unexpected_upstream)
        await _create_model_source(
            async_client,
            name="no-compact",
            model="external-compact-model",
            base_url=base,
            supports_responses=True,
            raw_metadata_json=metadata,
        )
        response = await async_client.post(
            route,
            json={"model": "external-compact-model", "instructions": "Compact", "input": []},
        )

    assert response.status_code == 400, response.text
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert response.json()["error"]["code"] == "compaction_unsupported"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses/compact", "/backend-api/codex/responses/compact"])
async def test_compact_routes_to_registered_source_without_subscription_accounts(async_client, route):
    received = []

    async def compact(request):
        received.append((request.path, request.headers.get("Authorization"), await request.json()))
        return web.json_response(
            {
                "id": "cmp_source",
                "object": "response.compaction",
                "output": [{"type": "compaction", "encrypted_content": "source-opaque-state"}],
                "usage": {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15},
            }
        )

    async with stub_source_upstreams() as start:
        base = await start(compact)
        await _create_model_source(
            async_client,
            name="compact-fixture",
            model="external-compact-model",
            base_url=base,
            supports_responses=True,
            raw_metadata_json='{"supports_compaction": true}',
            supports_streaming=False,
        )
        response = await async_client.post(
            route,
            json={
                "model": "external-compact-model",
                "instructions": "Compact this conversation",
                "input": [{"role": "user", "content": "Remember the number 42"}],
            },
        )

    assert response.status_code == 200, response.text
    assert len(received) == 1
    assert received[0][0] == "/v1/responses/compact"
    assert received[0][1] == "Bearer token-compact-fixture"
    assert received[0][2]["model"] == "external-compact-model"
    assert "Remember the number 42" in str(received[0][2]["input"])
    assert response.json()["output"][0]["encrypted_content"] == "source-opaque-state"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses/compact", "/backend-api/codex/responses/compact"])
async def test_compact_rejects_non_compact_source_response(async_client, route):
    async def invalid_compact(_request):
        return web.json_response({"id": "resp_wrong", "object": "response", "output": []})

    async with stub_source_upstreams() as start:
        base = await start(invalid_compact)
        await _create_model_source(
            async_client,
            name="invalid-compact-fixture",
            model="external-compact-model",
            base_url=base,
            supports_responses=True,
            raw_metadata_json='{"supports_compaction": true}',
        )
        response = await async_client.post(
            route,
            json={"model": "external-compact-model", "instructions": "Compact", "input": []},
        )

    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "invalid_upstream_response"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses/compact", "/backend-api/codex/responses/compact"])
@pytest.mark.parametrize("supports_search_tool", [False, True], ids=["search-unsupported", "search-supported"])
async def test_compact_preserves_source_history_and_public_output_contract(async_client, route, supports_search_tool):
    received = []
    history = [
        {"type": "compaction", "id": "cmp_prior", "encrypted_content": "prior-source-state"},
        {
            "type": "reasoning",
            "id": "rs_prior",
            "summary": [{"type": "summary_text", "text": "Prior reasoning summary"}],
            "encrypted_content": "prior-reasoning-state",
        },
        {"type": "web_search_call", "id": "ws_prior", "status": "completed"},
        {"type": "function_call", "call_id": "call_1", "name": "lookup", "namespace": "tools", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_1", "output": "42"},
    ]
    definitions = [
        {"type": "function", "name": "lookup", "parameters": {"type": "object"}},
        {"type": "web_search"},
    ]
    tool_choice = {"type": "web_search"}
    include = ["web_search_call.action.sources", "reasoning.encrypted_content"]
    source_output = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Retained input"}]},
        {"type": "compaction", "id": "cmp_next", "encrypted_content": "next-source-state"},
    ]

    async def compact(request):
        received.append(await request.json())
        return web.json_response({"id": "cmp_result", "object": "response.compaction", "output": source_output})

    async with stub_source_upstreams() as start:
        base = await start(compact)
        await _create_model_source(
            async_client,
            name="history",
            model="external-compact-model",
            base_url=base,
            supports_responses=True,
            raw_metadata_json=json.dumps({"supports_compaction": True, "supports_search_tool": supports_search_tool}),
        )
        response = await async_client.post(
            route,
            json={
                "model": "external-compact-model",
                "instructions": "Compact",
                "input": history,
                "tools": definitions,
                "tool_choice": tool_choice,
                "include": include,
                "reasoning": {"effort": "ultra", "summary": "auto"},
                "client_metadata": {"private": "client-telemetry"},
            },
        )

    assert response.status_code == 200, response.text
    assert received[0]["input"] == history
    if supports_search_tool:
        assert received[0]["tools"] == definitions
        assert received[0]["tool_choice"] == tool_choice
        assert received[0]["include"] == include
    else:
        assert received[0]["tools"] == definitions[:1]
        assert "tool_choice" not in received[0]
        assert received[0]["include"] == ["reasoning.encrypted_content"]
    assert received[0]["reasoning"] == {"effort": "max", "summary": "auto"}
    assert "client_metadata" not in received[0]
    assert "store" not in received[0]
    assert "stream" not in received[0]
    expected_output = source_output if route.startswith("/v1/") else [source_output[1]]
    assert response.json()["output"] == expected_output


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", ["source", "model"])
@pytest.mark.parametrize("route", ["/v1/responses/compact", "/backend-api/codex/responses/compact"])
async def test_compact_refuses_disabled_source_ownership(async_client, route, disabled):
    received = []

    async def unexpected_source(request):
        received.append(request.path)
        return web.json_response({"object": "response.compaction", "output": []})

    async with stub_source_upstreams() as start:
        base = await start(unexpected_source)
        source_id = await _create_model_source(
            async_client,
            name="disabled",
            model="external-compact-model",
            base_url=base,
            supports_responses=True,
            raw_metadata_json='{"supports_compaction": true}',
        )
        change = (
            {"isEnabled": False}
            if disabled == "source"
            else {"models": [{"model": "external-compact-model", "isEnabled": False}]}
        )
        updated = await async_client.patch(f"/api/model-sources/{source_id}", json=change)
        assert updated.status_code == 200, updated.text
        response = await async_client.post(
            route, json={"model": "external-compact-model", "instructions": "Compact", "input": []}
        )

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "model_source_disabled"
    assert received == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses/compact", "/backend-api/codex/responses/compact"])
async def test_compact_uses_enforced_model_and_assigned_source(async_client, route):
    received = []

    async def compact(request):
        received.append((request.headers["Authorization"], await request.json()))
        return web.json_response(
            {"object": "response.compaction", "output": [{"type": "compaction", "encrypted_content": "state"}]}
        )

    async with stub_source_upstreams() as start:
        base = await start(compact)
        await _create_model_source(
            async_client,
            name="unassigned",
            model="external-compact-model",
            base_url=base,
            supports_responses=True,
            raw_metadata_json='{"supports_compaction": true}',
        )
        assigned_id = await _create_model_source(
            async_client,
            name="assigned",
            model="external-compact-model",
            base_url=base,
            supports_responses=True,
            raw_metadata_json='{"supports_compaction": true}',
        )
        await _enable_api_key_auth(async_client)
        created = await async_client.post(
            "/api/api-keys/",
            json={"name": "scoped", "assignedSourceIds": [assigned_id], "enforcedModel": "external-compact-model"},
        )
        assert created.status_code == 200, created.text
        response = await async_client.post(
            route,
            headers={"Authorization": f"Bearer {created.json()['key']}"},
            json={"model": "client-model", "instructions": "Compact", "input": []},
        )

    assert response.status_code == 200, response.text
    assert received[0][0] == "Bearer token-assigned"
    assert received[0][1]["model"] == "external-compact-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses/compact", "/backend-api/codex/responses/compact"])
async def test_compact_retains_enforced_tier_in_source_request_log(async_client, route):
    registry = get_model_registry()
    model = replace(registry.get_models_for_metadata()["gpt-5.6-sol"], raw={"service_tiers": [{"slug": "default"}]})
    await registry.update(
        {"pro": [model]},
        per_account_results={"fixture-account": ("pro", [model])},
        active_account_plans={"fixture-account": "pro"},
    )
    received = []

    async def compact(request):
        received.append(await request.json())
        return web.json_response(
            {
                "id": "cmp_tier",
                "object": "response.compaction",
                "output": [{"type": "compaction", "encrypted_content": "state"}],
                "usage": {"input_tokens": 12, "output_tokens": 3, "total_tokens": 15},
            }
        )

    async with stub_source_upstreams() as start:
        base = await start(compact)
        source_id = await _create_model_source(
            async_client,
            name="tier",
            model="gpt-5.6-sol",
            base_url=base,
            supports_responses=True,
            raw_metadata_json='{"supports_compaction": true}',
        )
        await _enable_api_key_auth(async_client)
        created = await async_client.post(
            "/api/api-keys/",
            json={"name": "tier", "assignedSourceIds": [source_id], "enforcedServiceTier": "priority"},
        )
        assert created.status_code == 200, created.text
        response = await async_client.post(
            route,
            headers={"Authorization": f"Bearer {created.json()['key']}"},
            json={"model": "gpt-5.6-sol", "instructions": "Compact", "input": []},
        )

    assert response.status_code == 200, response.text
    logs = await async_client.get("/api/request-logs")
    assert logs.status_code == 200, logs.text
    row = next(row for row in logs.json()["requests"] if row["requestId"] == "cmp_tier")
    assert [payload["service_tier"] for payload in received] == ["priority"]
    assert row["requestedServiceTier"] == "priority"
    assert row["serviceTier"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses/compact", "/backend-api/codex/responses/compact"])
@pytest.mark.parametrize(("effort", "wire_effort"), [("low", "low"), ("ultra", "max")])
async def test_compact_normalizes_reasoning_alias_under_allowlist(async_client, route, effort, wire_effort):
    received = []

    async def compact(request):
        received.append(await request.json())
        return web.json_response(
            {"object": "response.compaction", "output": [{"type": "compaction", "encrypted_content": "state"}]}
        )

    async with stub_source_upstreams() as start:
        base = await start(compact)
        source_id = await _create_model_source(
            async_client,
            name="alias",
            model="external-alias-model",
            base_url=base,
            supports_responses=True,
            raw_metadata_json='{"supports_compaction": true}',
        )
        await _enable_api_key_auth(async_client)
        created = await async_client.post(
            "/api/api-keys/",
            json={
                "name": "alias-allowlist",
                "assignedSourceIds": [source_id],
                "allowedReasoningEfforts": [effort],
            },
        )
        assert created.status_code == 200, created.text
        response = await async_client.post(
            route,
            headers={"Authorization": f"Bearer {created.json()['key']}"},
            json={
                "model": "external-alias-model",
                "instructions": "Compact",
                "input": [],
                "reasoningEffort": effort,
            },
        )

    assert response.status_code == 200, response.text
    assert "reasoningEffort" not in received[0]
    assert "reasoning_effort" not in received[0]
    assert received[0]["reasoning"] == {"effort": wire_effort}


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses/compact", "/backend-api/codex/responses/compact"])
async def test_compact_applies_source_request_overrides(async_client, route):
    received = []

    async def compact(request):
        received.append(await request.json())
        return web.json_response(
            {"object": "response.compaction", "output": [{"type": "compaction", "encrypted_content": "state"}]}
        )

    async with stub_source_upstreams() as start:
        base = await start(compact)
        source_id = await _create_model_source(
            async_client,
            name="overrides",
            model="external-override-model",
            base_url=base,
            supports_responses=True,
            raw_metadata_json=json.dumps(
                {
                    "supports_compaction": True,
                    "source_request_overrides": {
                        "options": {"num_ctx": 32768},
                        "tools": [{"type": "web_search"}],
                        "tool_choice": {"type": "web_search"},
                    },
                }
            ),
        )
        await _enable_api_key_auth(async_client)
        created = await async_client.post(
            "/api/api-keys/",
            json={"name": "overrides", "assignedSourceIds": [source_id]},
        )
        assert created.status_code == 200, created.text
        response = await async_client.post(
            route,
            headers={"Authorization": f"Bearer {created.json()['key']}"},
            json={"model": "external-override-model", "instructions": "Compact", "input": []},
        )

    assert response.status_code == 200, response.text
    assert received[0]["options"] == {"num_ctx": 32768}
    assert "tools" not in received[0]
    assert "tool_choice" not in received[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses/compact", "/backend-api/codex/responses/compact"])
@pytest.mark.parametrize(
    "capability_metadata",
    [
        {"supports_compaction": True, "supports_search_tool": True},
        {"supports_compaction": True, "experimental_supported_tools": ["web_search_preview"]},
    ],
    ids=["supports-search-tool", "experimental-web-search-preview"],
)
async def test_compact_normalizes_and_retains_supported_web_search_preview_alias(
    async_client, route, capability_metadata
):
    received = []

    async def compact(request):
        received.append(await request.json())
        return web.json_response(
            {"object": "response.compaction", "output": [{"type": "compaction", "encrypted_content": "state"}]}
        )

    async with stub_source_upstreams() as start:
        base = await start(compact)
        await _create_model_source(
            async_client,
            name="search-alias",
            model="external-compact-model",
            base_url=base,
            supports_responses=True,
            raw_metadata_json=json.dumps(capability_metadata),
        )
        response = await async_client.post(
            route,
            json={
                "model": "external-compact-model",
                "instructions": "Compact",
                "input": [],
                "tools": [{"type": "web_search_preview"}, {"type": "file_search"}],
                "tool_choice": {"type": "web_search_preview"},
                "include": ["web_search_call.action.sources", "file_search_call.results"],
            },
        )

    assert response.status_code == 200, response.text
    assert received[0]["tools"] == [{"type": "web_search"}]
    assert received[0]["tool_choice"] == {"type": "web_search"}
    assert received[0]["include"] == ["web_search_call.action.sources"]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses/compact", "/backend-api/codex/responses/compact"])
@pytest.mark.parametrize("enabled", [True, False], ids=["enabled-source", "disabled-source"])
async def test_compact_unpinned_input_file_follows_source_selection(async_client, route, enabled):
    received = []

    async def compact(request):
        received.append(await request.json())
        return web.json_response(
            {"object": "response.compaction", "output": [{"type": "compaction", "encrypted_content": "state"}]}
        )

    async with stub_source_upstreams() as start:
        base = await start(compact)
        source_id = await _create_model_source(
            async_client,
            name="unpinned-file",
            model="external-compact-model",
            base_url=base,
            supports_responses=True,
            raw_metadata_json='{"supports_compaction": true}',
        )
        if not enabled:
            updated = await async_client.patch(f"/api/model-sources/{source_id}", json={"isEnabled": False})
            assert updated.status_code == 200, updated.text
        response = await async_client.post(
            route,
            json={
                "model": "external-compact-model",
                "instructions": "Compact",
                "input": [{"role": "user", "content": [{"type": "input_file", "file_id": "file_unpinned_external"}]}],
            },
        )

    if enabled:
        assert response.status_code == 200, response.text
        assert len(received) == 1
        assert received[0]["input"][0]["content"][0]["file_id"] == "file_unpinned_external"
    else:
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "model_source_disabled"
        assert received == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/v1/responses/compact", "/backend-api/codex/responses/compact"])
@pytest.mark.parametrize("enabled", [True, False], ids=["enabled-source", "disabled-source"])
async def test_compact_source_forwards_compaction_item_beyond_native_token_limit(async_client, route, enabled):
    received = []
    oversized_item = {"type": "compaction", "encrypted_content": "A" * 400_001}
    body = {
        "model": "external-compact-model",
        "instructions": "Compact",
        "input": [oversized_item],
    }
    with pytest.raises(ClientPayloadError):
        ResponsesCompactRequest.model_validate(body).to_payload()

    async def compact(request):
        received.append(await request.json())
        return web.json_response(
            {"object": "response.compaction", "output": [{"type": "compaction", "encrypted_content": "state"}]}
        )

    async with stub_source_upstreams() as start:
        base = await start(compact)
        source_id = await _create_model_source(
            async_client,
            name="oversized-compact-source",
            model="external-compact-model",
            base_url=base,
            supports_responses=True,
            raw_metadata_json='{"supports_compaction": true}',
        )
        if not enabled:
            updated = await async_client.patch(f"/api/model-sources/{source_id}", json={"isEnabled": False})
            assert updated.status_code == 200, updated.text
        response = await async_client.post(route, json=body)

    if enabled:
        assert response.status_code == 200, response.text
        assert len(received) == 1
        assert received[0]["input"] == [oversized_item]
    else:
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "model_source_disabled"
        assert received == []
